"""Visible, timed preparation steps and structured progress events."""
import time


class ProgressSink:
    """Optional structured event observer for GUI progress bars and summary badges.

    All methods default to no-ops so headless CLI and tests require no boilerplate.
    """

    def on_stage(self, label, *, step=None, total=None):
        pass

    def on_check(self, kind, errors, warnings, excluded=0):
        pass

    def on_git_diff(self, entries):
        pass

    def on_warning(self, message):
        pass


NULL_SINK = ProgressSink()


def prepare(label, action, log=print, heartbeat=None, *, sink=None):
    if sink is not None:
        sink.on_stage(label)
    log(f'Preparing: {label}...')
    if heartbeat:
        heartbeat()
    started = time.monotonic()
    result = action()
    log(f'Preparing: {label} completed in {time.monotonic() - started:.2f}s.')
    if heartbeat:
        heartbeat()
    return result
