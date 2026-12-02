"""Cancellable subprocess runner with line-buffered streaming and process-group teardown."""
import codecs
import os
import selectors
import signal
import subprocess
import time


def _terminate_process_group(process):
    """Forcefully terminate the process group and reap the child even on repeated interrupts."""
    def group_alive():
        if process.poll() is None:
            return True
        try:
            os.killpg(process.pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False

    def signal_group(sig):
        try:
            os.killpg(process.pid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            if process.poll() is None:
                try:
                    process.send_signal(sig)
                except (ProcessLookupError, OSError):
                    pass

    signal_group(signal.SIGTERM)
    deadline = time.monotonic() + 2.0
    while group_alive() and time.monotonic() < deadline:
        try:
            if process.poll() is None:
                process.wait(timeout=max(0.05, deadline - time.monotonic()))
            else:
                time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
        except subprocess.TimeoutExpired:
            break
        except KeyboardInterrupt:
            break  # Escalate immediately to SIGKILL on repeated Ctrl-C.
    if group_alive():
        signal_group(signal.SIGKILL)
    while process.poll() is None:
        try:
            process.wait(timeout=0.5)
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            signal_group(signal.SIGKILL)
    kill_deadline = time.monotonic() + 0.5
    while group_alive() and time.monotonic() < kill_deadline:
        try:
            time.sleep(0.02)
        except KeyboardInterrupt:
            signal_group(signal.SIGKILL)
            break


def run_process(args, *, heartbeat=None, on_output=None, on_status=None, **kwargs):
    """Drain both pipes while yielding to GUI cancellation and enforcing limits."""
    kwargs.pop('capture_output', None)
    timeout = kwargs.pop('timeout', None)
    text_mode = kwargs.pop('text', False)
    encoding = kwargs.pop('encoding', 'utf-8')
    errors = kwargs.pop('errors', 'replace')
    kwargs.setdefault('stdin', subprocess.DEVNULL)
    started = time.monotonic()
    last_output = started
    next_status = started + 30
    captured = {'stdout': [], 'stderr': []}
    decoders = {name: codecs.getincrementaldecoder(encoding)(errors=errors) for name in captured}
    line_buffers = {name: '' for name in captured}

    def emit_lines(stream_name, chunk, *, final=False):
        if not on_output:
            return
        buf = line_buffers[stream_name] + chunk
        if final:
            line_buffers[stream_name] = ''
            if buf:
                on_output(buf)
            return
        if '\n' in buf:
            complete, rest = buf.rsplit('\n', 1)
            line_buffers[stream_name] = rest
            if complete:
                on_output(complete + '\n')
        else:
            line_buffers[stream_name] = buf

    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          start_new_session=True, **kwargs) as process:
        selector = None
        try:
            selector = selectors.DefaultSelector()
            for name in captured:
                pipe = getattr(process, name)
                os.set_blocking(pipe.fileno(), False)
                selector.register(pipe, selectors.EVENT_READ, name)
            while selector.get_map() or process.poll() is None:
                if heartbeat:
                    heartbeat()
                now = time.monotonic()
                if timeout is not None and now - started >= timeout:
                    out_val = b''.join(captured['stdout'])
                    err_val = b''.join(captured['stderr'])
                    if text_mode:
                        out_val = out_val.decode(encoding, errors=errors)
                        err_val = err_val.decode(encoding, errors=errors)
                    raise subprocess.TimeoutExpired(args, timeout, out_val, err_val)
                for key, _ in selector.select(timeout=0.1):
                    try:
                        data = os.read(key.fileobj.fileno(), 65536)
                    except BlockingIOError:
                        continue
                    if not data:
                        selector.unregister(key.fileobj)
                        key.fileobj.close()
                        decoded = decoders[key.data].decode(b'', final=True)
                        emit_lines(key.data, decoded, final=True)
                    else:
                        captured[key.data].append(data)
                        decoded = decoders[key.data].decode(data)
                        last_output = time.monotonic()
                        if decoded:
                            emit_lines(key.data, decoded, final=False)
                if on_status and now >= next_status:
                    on_status(now - started, now - last_output)
                    next_status = now + 30
            values = [b''.join(captured[name]) for name in ('stdout', 'stderr')]
            if text_mode:
                values = [value.decode(encoding, errors=errors) for value in values]
            return subprocess.CompletedProcess(args, process.wait(), *values)
        except BaseException:
            _terminate_process_group(process)
            raise
        finally:
            if selector is not None:
                selector.close()
