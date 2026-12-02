"""Share exact filled paths in outlined schematic PDFs, without rasterization.

This deliberately accepts only the simple graphics streams written by our
vector outlining backends, not arbitrary PDF syntax. Unsupported input is retained.
"""
from collections import Counter
from decimal import Decimal, InvalidOperation
import hashlib
import math
import os
from pathlib import Path
import re
import tempfile

from .errors import ExportError
from .pdf_fonts import pdf_font_library

NUMBER = re.compile(rb'[-+]?(?:\d*\.\d+|\d+\.?\d*)\Z')
# Delimiter-aware PDF graphics tokenizer: splits adjacent operators/names/brackets
# such as S/Alp0, f/Alp0, [3 2] without misreading them as single tokens.
TOKEN = re.compile(rb'/[^\s()<>\[\]{}/%]+|\[|\]|[^\s()<>\[\]{}/%]+')
NAME = re.compile(rb'/[^\s()<>\[\]{}/%]+\Z')
CALL_TRANSLATED = re.compile(
    rb'q\s+1\s+0\s+0\s+1\s+([-+]?(?:\d*\.\d+|\d+\.?\d*))\s+([-+]?(?:\d*\.\d+|\d+\.?\d*))\s+cm\s+'
    rb'/(ETPath\d+)\s+Do\s+Q(?=$|[\s()<>\[\]{}/%])'
)
CALL_DIRECT = re.compile(rb'/(ETPath\d+)\s+Do(?=$|[\s()<>\[\]{}/%])')
ARITY = {b'm': 2, b'l': 2, b'c': 6, b'h': 0}
PATH_OPS = set(ARITY) | {b'v', b'y', b're'}
PAINT = {b'f', b'f*', b'F', b'S', b's', b'B', b'B*', b'b', b'b*', b'n'}
OTHER_OPS = set(b'q Q cm w J j M d ri i gs CS cs SC SCN sc scn G g RG rg K k W W* Do'.split())


class UnsupportedPaths(Exception):
    """Optimization is optional; preserve unsupported graphics unchanged."""


def _path_library():
    library = pdf_font_library()
    required = (
        ('Document', ('xref_object', 'get_new_xref', 'update_object', 'update_stream')),
        ('Page', ('read_contents', 'set_contents', 'get_xobjects', 'get_fonts',
                  'get_text', 'get_links', 'annots')),
    )
    for cls_name, methods in required:
        cls = getattr(library, cls_name, None)
        if cls is None or not all(hasattr(cls, method) for method in methods):
            raise UnsupportedPaths('PyMuPDF build lacks Form XObject editing APIs')
    return library


def _dec_bytes(value):
    """Format a Decimal canonically for PDF without scientific notation or -0."""
    if value == 0:
        return b'0'
    text = format(value.normalize(), 'f')
    if '.' in text:
        text = text.rstrip('0').rstrip('.')
    return b'0' if text in ('', '-0') else text.encode('ascii')


def _translate_path(instructions, dx, dy):
    """Translate every (x, y) coordinate pair in a normalized m/l/c/h/f path exactly."""
    tokens = instructions.split()
    out = []
    nums = []
    for tok in tokens:
        if NUMBER.fullmatch(tok):
            nums.append(tok)
        else:
            if nums:
                for i in range(0, len(nums), 2):
                    x = Decimal(nums[i].decode('ascii')) + dx
                    y = Decimal(nums[i + 1].decode('ascii')) + dy
                    out.append(_dec_bytes(x))
                    out.append(_dec_bytes(y))
                nums = []
            out.append(tok)
    return b' '.join(out)


def _normalize_origin(instructions):
    """Return (origin_relative_instructions, dx_bytes_or_None, dy_bytes_or_None)."""
    tokens = instructions.split()
    try:
        x0 = Decimal(tokens[0].decode('ascii'))
        y0 = Decimal(tokens[1].decode('ascii'))
    except (IndexError, InvalidOperation) as exc:
        raise UnsupportedPaths('malformed path origin') from exc
    if x0 == 0 and y0 == 0:
        return _translate_path(instructions, Decimal(0), Decimal(0)), None, None
    return _translate_path(instructions, -x0, -y0), _dec_bytes(x0), _dec_bytes(y0)


def filled_paths(stream, heartbeat=None):
    """Yield (start, end, normalized instructions), in a single linear scan."""
    if any(c in stream for c in (b'(', b')', b'<', b'>', b'%', b'\x00')):
        raise UnsupportedPaths('complex PDF syntax')
    start, valid, numbers = None, True, []
    for index, token in enumerate(TOKEN.finditer(stream)):
        if heartbeat and index % 4096 == 0:
            heartbeat()
        value = token[0]
        if NUMBER.fullmatch(value):
            numbers.append(token.start())
            continue
        if value in PATH_OPS:
            if start is None:
                start = numbers[0] if numbers else token.start()
                valid = value == b'm'
            valid = valid and len(numbers) == ARITY.get(value, -1)
        elif value in PAINT:
            if start is not None and valid and not numbers and value in (b'f', b'f*'):
                if token.end() - start >= 128:
                    yield start, token.end(), b' '.join(TOKEN.findall(stream[start:token.end()]))
            start, valid = None, True
        elif value in OTHER_OPS or NAME.fullmatch(value) or value in (b'[', b']'):
            # Do not extract any suffix of a clipped/unsupported path.
            if start is not None:
                valid = False
        else:
            raise UnsupportedPaths(f'unsupported graphics token {value[:32]!r}')
        numbers = []


def content_hash(stream):
    """Exact token-sequence SHA-256 with canonical numeric spelling (no rounding)."""
    digest = hashlib.sha256()
    for tok in TOKEN.findall(stream):
        if NUMBER.fullmatch(tok):
            try:
                tok = _dec_bytes(Decimal(tok.decode('ascii')))
            except InvalidOperation:
                pass
        digest.update(tok)
        digest.update(b' ')
    return digest.digest()


def dictionary(document, xref, key):
    kind, value = document.xref_get_key(xref, key)
    if kind == 'xref':
        value = document.xref_object(int(value.split()[0]))
    stripped = value.strip()
    if not stripped.startswith('<<') or not stripped.endswith('>>'):
        raise UnsupportedPaths(f'missing direct {key} dictionary')
    return stripped


def validate_candidate(library, candidate, expected, metadata, heartbeat):
    with library.open(candidate) as checked:
        if checked.is_repaired or checked.is_encrypted or len(checked) != len(expected):
            raise ExportError('Invalid PDF after schematic path reuse.')
        if checked.metadata != metadata or checked.get_toc():
            raise ExportError('PDF document information changed during schematic path reuse.')
        for page, (geometry, digest) in zip(checked, expected):
            if heartbeat:
                heartbeat()
            actual = (tuple(page.mediabox), tuple(page.cropbox), page.rotation)
            if actual != geometry or page.get_fonts() or page.get_text().strip():
                raise ExportError('PDF page geometry or text changed during schematic path reuse.')
            forms = {name: checked.xref_stream(xref)
                     for xref, name, _, _ in page.get_xobjects()}

            def expand_translated(match):
                dx = Decimal(match[1].decode('ascii'))
                dy = Decimal(match[2].decode('ascii'))
                name = match[3].decode('ascii')
                return _translate_path(forms[name], dx, dy)

            expanded = CALL_TRANSLATED.sub(expand_translated, page.read_contents())
            expanded = CALL_DIRECT.sub(lambda m: forms[m[1].decode('ascii')], expanded)
            if content_hash(expanded) != digest:
                raise ExportError('PDF drawing instructions changed during schematic path reuse.')


def reuse_pdf_paths(path, log=print, *, heartbeat=None):
    """Atomically keep a smaller validated candidate; never modify design files."""
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ExportError(f'Schematic path reuse requires a regular PDF: {path}')
    before = path.stat().st_size
    result = dict(before_bytes=before, after_bytes=before, reused=False,
                  shared_paths=0, references=0)
    temporary = None
    try:
        library = _path_library()
        with library.open(path) as document:
            if not document.is_pdf or document.is_encrypted or document.is_repaired or not len(document):
                raise UnsupportedPaths('not a clean, unencrypted PDF')
            if document.get_toc():
                raise UnsupportedPaths('document is not outlined')
            counts, translated_counts, expected = Counter(), Counter(), []
            for index, page in enumerate(document, 1):
                log(f'PDF path reuse: {path.name}: scanning page {index}/{len(document)}.')
                if page.get_fonts() or page.get_xobjects() or page.get_links() or list(page.annots()):
                    raise UnsupportedPaths('fonts, existing Forms or annotations')
                # Fail closed for inherited/unusual resource layouts.
                dictionary(document, page.xref, 'Resources')
                kind, _ = document.xref_get_key(page.xref, 'Resources/XObject')
                if kind != 'null':
                    existing_xobj = dictionary(document, page.xref, 'Resources/XObject')
                    if re.search(r'/ETPath\d+', existing_xobj):
                        raise UnsupportedPaths('reserved resource name already in use')
                stream = page.read_contents()
                if re.search(rb'/ETPath\d+', stream):
                    raise UnsupportedPaths('reserved resource name already in use')
                expected.append(((tuple(page.mediabox), tuple(page.cropbox), page.rotation),
                                 content_hash(stream)))
                for _, _, raw_path in filled_paths(stream, heartbeat):
                    canonical, dx, _ = _normalize_origin(raw_path)
                    counts[canonical] += 1
                    if dx is not None:
                        translated_counts[canonical] += 1
            chosen = []
            for p, n in counts.items():
                if n < 3:
                    continue
                call_overhead = 48 if translated_counts[p] else 24
                if (len(p) - call_overhead) * (n - 1) > 300:
                    chosen.append(p)
            if not chosen:
                log(f'PDF path reuse: {path.name}: no reusable paths; original retained.')
                return result
            forms = {}
            for index, instructions in enumerate(chosen):
                if heartbeat:
                    heartbeat()
                coordinates = [float(t) for t in instructions.split() if NUMBER.fullmatch(t)]
                if not all(math.isfinite(v) and abs(v) < 1e7 for v in coordinates):
                    raise UnsupportedPaths('out-of-range path coordinates')
                xs, ys = coordinates[0::2], coordinates[1::2]
                # All control points lie inside this box, so it cannot clip
                # the filled Bezier curves. The added box is not artwork.
                bbox = (math.floor(min(xs)) - 1, math.floor(min(ys)) - 1,
                        math.ceil(max(xs)) + 1, math.ceil(max(ys)) + 1)
                xref = document.get_new_xref()
                document.update_object(xref, '<< /Type /XObject /Subtype /Form /FormType 1 '
                                       '/BBox [' + ' '.join(map(str, bbox)) + '] /Resources << >> >>')
                document.update_stream(xref, instructions)
                forms[instructions] = (f'ETPath{index}', xref)
            reference_count = 0
            for index, page in enumerate(document, 1):
                log(f'PDF path reuse: {path.name}: sharing page {index}/{len(document)}.')
                original = page.read_contents()
                parts, end, used = [], 0, {}
                for start, stop, raw_path in filled_paths(original, heartbeat):
                    canonical, dx, dy = _normalize_origin(raw_path)
                    if canonical not in forms:
                        continue
                    name, xref = forms[canonical]
                    used[name] = xref
                    if dx is None:
                        call = f'/{name} Do'.encode('ascii')
                    else:
                        call = b'q 1 0 0 1 ' + dx + b' ' + dy + b' cm /' + name.encode('ascii') + b' Do Q'
                    parts.extend((original[end:start], call))
                    end = stop
                    reference_count += 1
                if not used:
                    continue
                parts.append(original[end:])
                resources = dictionary(document, page.xref, 'Resources')
                document.xref_set_key(page.xref, 'Resources', resources)
                kind, _ = document.xref_get_key(page.xref, 'Resources/XObject')
                # Preserve image resources; original Form objects were excluded.
                objects = ('<< >>' if kind == 'null' else
                           dictionary(document, page.xref, 'Resources/XObject'))
                additions = ' '.join(f'/{name} {xref} 0 R' for name, xref in used.items())
                prefix = objects[:-2].rstrip()
                document.xref_set_key(page.xref, 'Resources/XObject', f'{prefix} {additions} >>')
                xref = document.get_new_xref()
                document.update_object(xref, '<< >>')
                document.update_stream(xref, b''.join(parts))
                page.set_contents(xref)
            metadata = document.metadata
            if heartbeat:
                heartbeat()
            fd, name = tempfile.mkstemp(prefix='.' + path.name + '.paths-', suffix='.pdf', dir=path.parent)
            temporary = Path(name)
            os.close(fd)
            document.save(temporary, garbage=4, deflate=True)
        validate_candidate(library, temporary, expected, metadata, heartbeat)
        after = temporary.stat().st_size
        if after >= before:
            log(f'PDF path reuse: {path.name}: no size reduction; original retained.')
            return result
        temporary.chmod(path.stat().st_mode & 0o777)
        if heartbeat:
            heartbeat()
        os.replace(temporary, path)
        temporary = None
        result.update(after_bytes=after, reused=True, shared_paths=len(forms),
                      references=reference_count)
        log(f'PDF path reuse: {path.name}: {len(forms)} shared paths, '
            f'{result["references"]} references; {before / 1024**2:.2f} -> {after / 1024**2:.2f} MiB.')
        return result
    except UnsupportedPaths as exc:
        log(f'PDF path reuse: {path.name}: {exc}; original retained.')
        return result
    except ExportError:
        raise
    except Exception as exc:
        raise ExportError(f'Cannot reuse schematic PDF paths in {path.name}: {exc}') from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
