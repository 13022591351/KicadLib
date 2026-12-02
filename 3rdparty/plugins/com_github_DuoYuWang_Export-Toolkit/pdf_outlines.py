"""Optional vector text outlines for completed native KiCad PDF exports."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from .errors import ExportError
from .process import run_process
from .pdf_fonts import pdf_font_library

METADATA_KEYS = ('title', 'author', 'subject', 'keywords', 'creator', 'producer',
                 'creationDate', 'modDate', 'trapped')
PAGE_SIZE_TOLERANCE = 0.05  # PDF points; vector serialization rounds dimensions.
DASH_OPERATOR = re.compile(rb'\[\s*[\d.+\s]+\]\s+[-+\d.]+\s+d(?=$|[\s/\[\]()<>%])')


def _ghostscript_executable():
    configured = os.environ.get('EXPORT_TOOLKIT_GS')
    if configured is not None:
        configured = configured.strip()
        if not configured:
            return None
        resolved = shutil.which(os.path.expanduser(configured))
        if resolved is None:
            raise ExportError(f'Configured Ghostscript executable not found: {configured}')
        return resolved
    return shutil.which('gs')


def pdf_outline_library():
    """Check vector conversion APIs before starting any selected PDF export."""
    library = pdf_font_library()
    for name, methods in (
            ('Document', ('convert_to_pdf', 'insert_pdf', 'get_toc', 'set_toc', 'set_metadata')),
            ('Page', ('get_svg_image', 'get_fonts', 'get_text', 'get_links', 'annots'))):
        cls = getattr(library, name, None)
        if cls is None or not all(hasattr(cls, method) for method in methods):
            raise ExportError('PDF text outlines require a PyMuPDF version with SVG vector '
                              'export and PDF conversion support. Update PyMuPDF in '
                              "KiCad's Python environment.")
    return library


def _page_sizes(document, heartbeat):
    sizes = []
    for page in document:
        if heartbeat:
            heartbeat()
        sizes.append((page.rect.width, page.rect.height))
    return sizes


def _check_page_sizes(document, expected, heartbeat):
    actual = _page_sizes(document, heartbeat)
    if len(actual) != len(expected) or any(
            abs(a - b) > PAGE_SIZE_TOLERANCE
            for size, wanted in zip(actual, expected) for a, b in zip(size, wanted)):
        raise ExportError('PDF page count or displayed paper size changed during text outlining.')


def _flatten_alpha_images(library, document, page):
    """Composite RGBA (SMask) images over white before MuPDF SVG fallback conversion."""
    if not hasattr(page, 'replace_image'):
        return
    flattened = set()
    for info in page.get_images(full=True):
        xref, smask = info[0], info[1]
        if not smask or xref in flattened:
            continue
        flattened.add(xref)
        try:
            base = library.Pixmap(document, xref)
            if base.colorspace is None:
                continue
            if base.colorspace.n != 3:
                base = library.Pixmap(library.csRGB, base)
            mask = library.Pixmap(document, smask)
            rgba = library.Pixmap(base, mask)
            samples = rgba.samples
            rgb = bytearray((len(samples) // 4) * 3)
            out_i = 0
            for in_i in range(0, len(samples), 4):
                a = samples[in_i + 3]
                inv = 255 - a
                rgb[out_i] = (samples[in_i] * a + 255 * inv) // 255
                rgb[out_i + 1] = (samples[in_i + 1] * a + 255 * inv) // 255
                rgb[out_i + 2] = (samples[in_i + 2] * a + 255 * inv) // 255
                out_i += 3
            opaque = library.Pixmap(library.csRGB, rgba.width, rgba.height, bytes(rgb), False)
            page.replace_image(xref, pixmap=opaque)
        except Exception:
            continue


def _outline_with_ghostscript(gs, library, path, metadata, temporary, heartbeat):
    """Losslessly outline fonts via Ghostscript, preserving dashes and RGBA PNG transparency."""
    gs_temp = None
    try:
        fd, name = tempfile.mkstemp(prefix='.' + path.name + '.gs-', suffix='.pdf', dir=path.parent)
        gs_temp = Path(name)
        os.close(fd)
        gs_output = str(gs_temp).replace('%', '%%')
        args = [
            gs, '-q', '-dNOPAUSE', '-dBATCH', '-dSAFER',
            '-sDEVICE=pdfwrite', '-dNoOutputFonts', '-dPreserveAnnots=false',
            '-dCompatibilityLevel=1.5', f'-sOutputFile={gs_output}', '--', str(path),
        ]
        result = run_process(args, heartbeat=heartbeat, text=True, timeout=600)
        if result.returncode:
            detail = (result.stdout + result.stderr).strip()
            raise ExportError(f'Ghostscript outlining failed ({result.returncode}): {detail}')
        with library.open(gs_temp) as outlined:
            if not outlined.is_pdf or outlined.is_encrypted or not len(outlined):
                raise ExportError(f'Ghostscript produced an invalid PDF: {path.name}')
            outlined.set_toc([])
            outlined.set_metadata(metadata)
            if heartbeat:
                heartbeat()
            outlined.save(temporary, garbage=4, deflate=True)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ExportError(f'Cannot run Ghostscript to outline {path.name}: {exc}') from exc
    finally:
        if gs_temp is not None:
            gs_temp.unlink(missing_ok=True)


def _outline_with_mupdf_svg(library, original, path, sizes, metadata, temporary, log, heartbeat):
    """Fallback SVG vector round-trip when Ghostscript is not installed."""
    warned_dashes = False
    with library.open() as converted:
        for index, page in enumerate(original, 1):
            if heartbeat:
                heartbeat()
            log(f'PDF outlines: {path.name}: page {index}/{len(original)}.')
            if not warned_dashes and DASH_OPERATOR.search(page.read_contents()):
                warned_dashes = True
                log(f'WARNING: PDF outlines: {path.name}: Ghostscript (gs) not installed; '
                    'MuPDF SVG fallback may convert dashed strokes to solid lines.')
            _flatten_alpha_images(library, original, page)
            svg = page.get_svg_image(text_as_path=True)
            if heartbeat:
                heartbeat()
            with library.open(stream=svg.encode('utf-8'), filetype='svg') as vector:
                pdf_bytes = vector.convert_to_pdf()
            del svg
            with library.open(stream=pdf_bytes, filetype='pdf') as single:
                _check_page_sizes(single, [sizes[index - 1]], heartbeat)
                converted.insert_pdf(single)
            del pdf_bytes
        converted.set_metadata(metadata)
        if heartbeat:
            heartbeat()
        converted.save(temporary, garbage=4, deflate=True)


def outline_pdf_text(path, log=print, *, heartbeat=None):
    """Replace a staged PDF only after every vector page has been validated.

    Prefers Ghostscript (-dNoOutputFonts) to preserve dashed strokes, line widths
    and RGBA PNG transparency losslessly; falls back to PyMuPDF SVG outlining
    with white-composited RGBA flattening when Ghostscript is unavailable.
    """
    library = pdf_outline_library()
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ExportError(f'PDF text outlining requires a regular file: {path}')
    before = path.stat().st_size
    mode = path.stat().st_mode & 0o777
    temporary = None
    try:
        with library.open(path) as original:
            if not original.is_pdf or original.is_encrypted or not len(original):
                raise ExportError(f'Cannot outline a non-PDF, encrypted or empty document: {path}')
            sizes = _page_sizes(original, heartbeat)
            has_fonts = False
            has_interactive = False
            for page in original:
                if heartbeat:
                    heartbeat()
                if page.get_fonts(full=True):
                    has_fonts = True
                if page.get_links() or list(page.annots()):
                    has_interactive = True
            if not has_fonts and not original.get_toc() and not has_interactive:
                log(f'PDF outlines: {path.name}: no fonts, bookmarks or annotations; original retained.')
                return {'before_bytes': before, 'after_bytes': before, 'outlined': False,
                        'pages': len(original)}
            if original.is_repaired:
                log(f'PDF outlines: {path.name}: reader reconstructed the input index; '
                    'the converted PDF will be checked before replacement.')
            metadata = {key: value for key, value in original.metadata.items()
                        if key in METADATA_KEYS}
            gs = _ghostscript_executable()
            backend = 'Ghostscript' if gs else 'MuPDF SVG'
            log(f'PDF outlines: {path.name}: converting {len(original)} page(s) via {backend}; '
                'text search/copy, bookmarks, page links and property popups will be removed.')
            fd, name = tempfile.mkstemp(prefix='.' + path.name + '.outlines-',
                                        suffix='.pdf', dir=path.parent)
            temporary = Path(name)
            os.close(fd)
            if gs:
                _outline_with_ghostscript(gs, library, path, metadata, temporary, heartbeat)
            else:
                _outline_with_mupdf_svg(library, original, path, sizes, metadata, temporary, log, heartbeat)
        with library.open(temporary) as checked:
            if not checked.is_pdf or checked.is_repaired or checked.is_encrypted:
                raise ExportError(f'Invalid PDF after text outlining: {path.name}')
            _check_page_sizes(checked, sizes, heartbeat)
            if checked.get_toc() or any(checked.metadata.get(k) != v
                                        for k, v in metadata.items()):
                raise ExportError(f'PDF bookmarks remain or document information changed: {path.name}')
            for page in checked:
                if heartbeat:
                    heartbeat()
                if page.get_fonts(full=True) or page.get_text().strip():
                    raise ExportError(f'PDF still contains fonts or text after outlining: {path.name}')
                if page.get_links() or list(page.annots()):
                    raise ExportError(f'PDF still contains links or annotations after outlining: {path.name}')
        after = temporary.stat().st_size
        temporary.chmod(mode)
        if heartbeat:
            heartbeat()
        os.replace(temporary, path)
        temporary = None
        log(f'PDF outlines: {path.name}: completed; '
            f'{before / 1024**2:.2f} -> {after / 1024**2:.2f} MiB.')
        return {'before_bytes': before, 'after_bytes': after, 'outlined': True, 'pages': len(sizes)}
    except ExportError:
        raise
    except Exception as exc:
        raise ExportError(f'Cannot outline PDF text in {path.name}: {exc}') from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
