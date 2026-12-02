"""Pure-Python BIFF8 (.xls) spreadsheet writer and reader using only stdlib.

Produces Excel 97-2003 OLE2 Compound File Binary (CFB v3, 512-byte sectors)
workbooks containing a single worksheet with full UTF-16LE Unicode support,
numeric cells, integer/fixed-decimal formats, bold headers, and auto-sized
column widths. Zero third-party dependencies are required inside KiCad's Python.
"""
import math
from pathlib import Path
import struct
import unicodedata

from .errors import ExportError
from .fs_utils import atomic_write_bytes

OLE_MAGIC = b'\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1'
SECTOR_SIZE = 512
MIN_STREAM_SIZE = 4096  # Avoid MiniFAT completely by keeping Workbook >= 4096 B.
FREESECT = 0xFFFFFFFF
ENDOFCHAIN = 0xFFFFFFFE
FATSECT = 0xFFFFFFFD
DIFSECT = 0xFFFFFFFC
NOSTREAM = 0xFFFFFFFF

MAX_BIFF_PAYLOAD = 8224
MAX_ROWS = 65536
MAX_COLS = 256
MAX_CELL_CHARS = 32767
INVALID_SHEET_CHARS = set('[]:*?/\\')

# Cell XF indices defined in write_xls()
XF_DEFAULT = 15
XF_HEADER = 16
XF_INT = 17
XF_FLOAT4 = 18


def _record(rec_id, payload=b''):
    return struct.pack('<HH', rec_id, len(payload)) + payload


def _encode_unicode_8(text):
    """BIFF8 ShortXLUnicodeString (1-byte UTF-16 code-unit cch + 1-byte flags + chars)."""
    try:
        if all(ord(ch) <= 0xFF for ch in text):
            raw = text.encode('latin-1')
            cch = len(raw)
            flags = 0
        else:
            raw = text.encode('utf-16le')
            cch = len(raw) // 2
            flags = 1
    except UnicodeEncodeError as exc:
        raise ExportError(f'Invalid Unicode text in BIFF8 short string: {exc}') from exc
    if cch > 255:
        raise ExportError(f'BIFF8 short string exceeds 255 UTF-16 code units ({cch} units).')
    return struct.pack('<BB', cch, flags) + raw


def _encode_unicode_16(text):
    """BIFF8 XLUnicodeString (2-byte UTF-16 code-unit cch + 1-byte flags + chars)."""
    try:
        if all(ord(ch) <= 0xFF for ch in text):
            raw = text.encode('latin-1')
            cch = len(raw)
            flags = 0
        else:
            raw = text.encode('utf-16le')
            cch = len(raw) // 2
            flags = 1
    except UnicodeEncodeError as exc:
        raise ExportError(f'Invalid Unicode text in BIFF8 string: {exc}') from exc
    if cch > 65535:
        raise ExportError(f'BIFF8 string exceeds 65535 UTF-16 code units ({cch} units).')
    return struct.pack('<HB', cch, flags) + raw


def _sanitize_sheet_name(name):
    cleaned = ''.join('_' if ch in INVALID_SHEET_CHARS else ch for ch in str(name).strip())
    cleaned = cleaned.strip("'")[:31].strip("'")
    try:
        while cleaned and len(cleaned.encode('utf-16le')) // 2 > 31:
            cleaned = cleaned[:-1].strip("'")
    except UnicodeEncodeError as exc:
        raise ExportError(f'Invalid Unicode text in XLS worksheet name: {exc}') from exc
    return cleaned or 'Sheet1'


def _display_width(text):
    width = 0
    for ch in text:
        width += 2 if unicodedata.east_asian_width(ch) in ('W', 'F') else 1
    return width


def _font_record(height_twips=200, bold=False, name='Arial', *, charset=0):
    weight = 700 if bold else 400
    header = struct.pack('<HHHHHBBBB', height_twips, 0, 0x7FFF, weight, 0, 0, 0, charset, 0)
    return _record(0x0031, header + _encode_unicode_8(name))


def _xf_record(font_idx, fmt_idx, *, is_style=False, used_attrib=0x00,
               halign=0, valign=2, wrap=False, border=0, fill_icv=None):
    """Encode a 20-byte BIFF8 XF (0x00E0) record.

    halign: 0=General, 1=Left, 2=Center, 3=Right
    valign: 0=Top, 1=Center, 2=Bottom
    border: 16-bit mask of 4-bit line styles (bits 0..3 left, 4..7 right, 8..11 top, 12..15 bottom; 1=thin)
    fill_icv: BIFF8 palette color index (8..63) for solid fill, or None for no fill
    """
    flags = 0xFFF5 if is_style else 0x0001
    align = (halign & 0x07) | (0x08 if wrap else 0) | ((valign & 0x07) << 4)
    b_l = border & 0x0F
    b_r = (border >> 4) & 0x0F
    b_t = (border >> 8) & 0x0F
    b_b = (border >> 12) & 0x0F
    border_colors_lr = (0x08 if b_l else 0) | ((0x08 if b_r else 0) << 7)
    border_colors_tb_fill = (
        (0x08 if b_t else 0)
        | ((0x08 if b_b else 0) << 7)
        | ((1 << 26) if fill_icv is not None else 0)
    )
    fill_colors = ((fill_icv & 0x7F) | (0x41 << 7)) if fill_icv is not None else 0x20C0
    return _record(0x00E0, struct.pack(
        '<HHHBBBBHHIH',
        font_idx, fmt_idx, flags, align, 0, 0, used_attrib,
        border, border_colors_lr, border_colors_tb_fill, fill_colors,
    ))


# Standard Excel BIFF8 56-entry color palette (indices 8..63); index 56 (slot 48)
# is customized to soft print-friendly header gray #F0F0F0.
_STANDARD_PALETTE = [
    (0x00, 0x00, 0x00), (0xFF, 0xFF, 0xFF), (0xFF, 0x00, 0x00), (0x00, 0xFF, 0x00),
    (0x00, 0x00, 0xFF), (0xFF, 0xFF, 0x00), (0xFF, 0x00, 0xFF), (0x00, 0xFF, 0xFF),
    (0x80, 0x00, 0x00), (0x00, 0x80, 0x00), (0x00, 0x00, 0x80), (0x80, 0x80, 0x00),
    (0x80, 0x00, 0x80), (0x00, 0x80, 0x80), (0xC0, 0xC0, 0xC0), (0x80, 0x80, 0x80),
    (0x99, 0x99, 0xFF), (0x99, 0x33, 0x66), (0xFF, 0xFF, 0xCC), (0xCC, 0xFF, 0xFF),
    (0x66, 0x00, 0x66), (0xFF, 0x80, 0x80), (0x00, 0x66, 0xCC), (0xCC, 0xCC, 0xFF),
    (0x00, 0x00, 0x80), (0xFF, 0x00, 0xFF), (0xFF, 0xFF, 0x00), (0x00, 0xFF, 0xFF),
    (0x80, 0x00, 0x80), (0x80, 0x00, 0x00), (0x00, 0x80, 0x80), (0x00, 0x00, 0xFF),
    (0x00, 0xCC, 0xFF), (0xCC, 0xFF, 0xFF), (0xCC, 0xFF, 0xCC), (0xFF, 0xFF, 0x99),
    (0x99, 0xCC, 0xFF), (0xFF, 0x99, 0xCC), (0xCC, 0x99, 0xFF), (0xFF, 0xCC, 0x99),
    (0x33, 0x66, 0xFF), (0x33, 0xCC, 0xCC), (0x99, 0xCC, 0x00), (0xFF, 0xCC, 0x00),
    (0xFF, 0x99, 0x00), (0xFF, 0x66, 0x00), (0x66, 0x66, 0x99), (0x96, 0x96, 0x96),
    (0xF0, 0xF0, 0xF0), (0x33, 0x99, 0x66), (0x00, 0x33, 0x00), (0x33, 0x33, 0x00),
    (0x99, 0x33, 0x00), (0x99, 0x33, 0x66), (0x33, 0x33, 0x99), (0x33, 0x33, 0x33),
]
ICV_SOFT_GRAY = 56  # Palette index 48 + 8 -> #F0F0F0


def _palette_record(colors=_STANDARD_PALETTE):
    payload = bytearray(struct.pack('<H', len(colors)))
    for r, g, b in colors:
        payload.extend(struct.pack('<BBBB', r, g, b, 0))
    return _record(0x0092, bytes(payload))


def _builtin_name_record(code_byte, row1, row2, col1, col2, *, sheet_index_1based=1):
    """Encode a BIFF8 built-in NAME (0x0018) record (0x06=Print_Area, 0x07=Print_Titles)."""
    rgce = struct.pack('<BHHHHH', 0x3B, 0, row1, row2, col1, col2)
    header = struct.pack(
        '<HBBHHHBBBB',
        0x0020,  # fBuiltin
        0,       # chKey
        1,       # cch (1-byte built-in name)
        len(rgce),
        0,       # ixals
        sheet_index_1based,
        0, 0, 0, 0,
    )
    return _record(0x0018, header + bytes([0x00, code_byte]) + rgce)


def _merged_cells_records(merges):
    """Encode one or more BIFF8 MERGEDCELLS (0x00E5) records (<= 1027 ranges each)."""
    out = bytearray()
    for start in range(0, len(merges), 1027):
        chunk = merges[start:start + 1027]
        buf = bytearray(struct.pack('<H', len(chunk)))
        for r1, r2, c1, c2 in chunk:
            buf.extend(struct.pack('<HHHH', r1, r2, c1, c2))
        out.extend(_record(0x00E5, bytes(buf)))
    return bytes(out)


def _build_sst_records(strings, total_refs):
    """Encode BIFF8 SST (0x00FC) + CONTINUE (0x003C) respecting the 8224B limit."""
    out = bytearray()
    rec_id = 0x00FC
    buf = bytearray(struct.pack('<II', total_refs, len(strings)))

    def flush():
        nonlocal rec_id, buf
        out.extend(_record(rec_id, bytes(buf)))
        rec_id = 0x003C
        buf = bytearray()

    for text in strings:
        is_wide = any(ord(ch) > 0xFF for ch in text)
        char_width = 2 if is_wide else 1
        flags = 1 if is_wide else 0
        try:
            raw_chars = text.encode('utf-16le') if is_wide else text.encode('latin-1')
        except UnicodeEncodeError as exc:
            raise ExportError(f'Invalid Unicode text in spreadsheet cell: {exc}') from exc
        u16_units = len(raw_chars) // char_width
        if u16_units > MAX_CELL_CHARS:
            raise ExportError(
                f'Spreadsheet cell text exceeds Excel 32767 UTF-16 code-unit limit ({u16_units} units).'
            )
        header = struct.pack('<HB', u16_units, flags)

        # If the full string fits in a single record, keep it unsplit (start a
        # new CONTINUE record if needed rather than splitting mid-string).
        if len(header) + len(raw_chars) <= MAX_BIFF_PAYLOAD:
            if len(buf) + len(header) + len(raw_chars) > MAX_BIFF_PAYLOAD:
                flush()
            buf.extend(header)
            buf.extend(raw_chars)
            continue

        # Long string (> 8221 bytes): reserve at least 4 bytes for wide strings so
        # a leading 4-byte UTF-16LE surrogate pair never starts on a 2-byte boundary.
        min_initial = 4 if is_wide else 1
        if len(buf) + len(header) + min_initial > MAX_BIFF_PAYLOAD:
            flush()
        buf.extend(header)
        offset = 0
        while offset < len(raw_chars):
            avail = MAX_BIFF_PAYLOAD - len(buf)
            min_step = 4 if (is_wide and offset + 4 <= len(raw_chars)) else char_width
            if avail < min_step:
                flush()
                buf.append(flags)
                avail = MAX_BIFF_PAYLOAD - len(buf)
            take = min(len(raw_chars) - offset, (avail // char_width) * char_width)
            if is_wide and offset + take < len(raw_chars) and take > 2:
                last_unit = struct.unpack_from('<H', raw_chars, offset + take - 2)[0]
                if 0xD800 <= last_unit <= 0xDBFF:
                    take -= 2
            buf.extend(raw_chars[offset:offset + take])
            offset += take

    flush()
    return bytes(out)


def _pack_ole2(workbook_bytes):
    """Wrap a BIFF8 Workbook stream in a valid OLE2 CFB v3 container."""
    # Ensure stream >= 4096 bytes so no MiniFAT is ever needed.
    stream_size = max(MIN_STREAM_SIZE, len(workbook_bytes))
    wb_padded_len = ((stream_size + SECTOR_SIZE - 1) // SECTOR_SIZE) * SECTOR_SIZE
    wb_padded = workbook_bytes.ljust(wb_padded_len, b'\x00')
    wb_sectors = wb_padded_len // SECTOR_SIZE

    # Fixed-point calculation for FAT and DIFAT sector counts.
    fat_sectors = 1
    while True:
        difat_sectors = max(0, (fat_sectors - 109 + 126) // 127)
        total_sectors = 1 + wb_sectors + fat_sectors + difat_sectors
        needed_fat = (total_sectors + 127) // 128
        if needed_fat == fat_sectors:
            break
        fat_sectors = needed_fat

    dir_sector = 0
    wb_start = 1
    fat_start = wb_start + wb_sectors
    difat_start = fat_start + fat_sectors

    # Build FAT table
    fat = [FREESECT] * (fat_sectors * 128)
    fat[dir_sector] = ENDOFCHAIN
    for i in range(wb_sectors):
        fat[wb_start + i] = (wb_start + i + 1) if i + 1 < wb_sectors else ENDOFCHAIN
    for i in range(fat_sectors):
        fat[fat_start + i] = FATSECT
    for i in range(difat_sectors):
        fat[difat_start + i] = DIFSECT

    # Build Directory sector (4 entries of 128 bytes each)
    def dir_entry(name, obj_type, child_id, start_sect, size):
        if obj_type == 0:
            return b'\x00' * 68 + struct.pack('<3I', NOSTREAM, NOSTREAM, NOSTREAM) + b'\x00' * 48
        encoded = (name + '\x00').encode('utf-16le')
        name_field = encoded.ljust(64, b'\x00')
        return struct.pack(
            '<64sHBBIII16sIQQIII',
            name_field, len(encoded), obj_type, 1,  # Black node
            NOSTREAM, NOSTREAM, child_id,
            b'\x00' * 16, 0, 0, 0,
            start_sect, size, 0,
        )

    directory_sector = (
        dir_entry('Root Entry', 5, 1, ENDOFCHAIN, 0)
        + dir_entry('Workbook', 2, NOSTREAM, wb_start, stream_size)
        + dir_entry('', 0, NOSTREAM, 0, 0)
        + dir_entry('', 0, NOSTREAM, 0, 0)
    )

    # Build DIFAT chain (header holds first 109 FAT sector IDs)
    fat_ids = [fat_start + i for i in range(fat_sectors)]
    header_difat = fat_ids[:109] + [FREESECT] * max(0, 109 - len(fat_ids))
    extra_difat = fat_ids[109:]
    difat_bytes = bytearray()
    for idx in range(difat_sectors):
        chunk = extra_difat[idx * 127:(idx + 1) * 127]
        chunk += [FREESECT] * (127 - len(chunk))
        next_sect = (difat_start + idx + 1) if idx + 1 < difat_sectors else ENDOFCHAIN
        difat_bytes.extend(struct.pack('<128I', *chunk, next_sect))

    header = struct.pack(
        '<8s16sHHHHH6sIIIIIIIII109I',
        OLE_MAGIC,
        b'\x00' * 16,
        0x003E,  # Minor version
        0x0003,  # Major version 3
        0xFFFE,  # Little-endian
        9,       # Sector shift (512B)
        6,       # Mini sector shift (64B)
        b'\x00' * 6,
        0,       # Num directory sectors (0 for v3)
        fat_sectors,
        dir_sector,
        0,       # Transaction signature
        MIN_STREAM_SIZE,
        ENDOFCHAIN,  # First MiniFAT sector
        0,           # Num MiniFAT sectors
        difat_start if difat_sectors else ENDOFCHAIN,
        difat_sectors,
        *header_difat,
    )
    fat_bytes = struct.pack(f'<{len(fat)}I', *fat)
    return header + directory_sector + wb_padded + fat_bytes + bytes(difat_bytes)


def write_xls(path, sheet_name, fields, rows, *, number_formats=None):
    """Write a table of dictionaries to a BIFF8 .xls file atomically."""
    path = Path(path)
    fields = list(fields)
    rows = list(rows)
    number_formats = number_formats or {}
    if not fields:
        raise ExportError('Cannot write an XLS worksheet with no columns.')
    if len(fields) > MAX_COLS:
        raise ExportError(f'Too many XLS columns ({len(fields)} > {MAX_COLS}).')
    if len(rows) + 1 > MAX_ROWS:
        raise ExportError(f'Too many XLS rows ({len(rows) + 1} > {MAX_ROWS}).')

    safe_sheet = _sanitize_sheet_name(sheet_name)
    sst_list = []
    sst_index = {}
    sst_refs = 0

    def intern(text):
        nonlocal sst_refs
        sst_refs += 1
        idx = sst_index.get(text)
        if idx is None:
            idx = len(sst_list)
            sst_index[text] = idx
            sst_list.append(text)
        return idx

    # Build worksheet cells and column widths
    col_widths = [_display_width(str(col)) for col in fields]
    sheet_records = bytearray()

    # Header row (row 0)
    for col_idx, col_name in enumerate(fields):
        text = str(col_name)
        sheet_records.extend(_record(0x00FD, struct.pack('<HHHI', 0, col_idx, XF_HEADER, intern(text))))

    # Data rows (rows 1..N)
    for row_idx, row in enumerate(rows, start=1):
        for col_idx, col_name in enumerate(fields):
            val = row.get(col_name, '')
            fmt_kind = number_formats.get(col_name)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                fval = float(val)
                if not math.isfinite(fval):
                    raise ExportError(f'Non-finite numeric value in {col_name}: {val!r}')
                if fmt_kind == 'int':
                    xf = XF_INT
                    width_text = str(int(round(fval)))
                elif fmt_kind == 'float4':
                    xf = XF_FLOAT4
                    width_text = f'{fval:.4f}'
                else:
                    xf = XF_DEFAULT
                    width_text = str(val)
                col_widths[col_idx] = max(col_widths[col_idx], _display_width(width_text))
                sheet_records.extend(_record(0x0203, struct.pack('<HHHd', row_idx, col_idx, xf, fval)))
            else:
                text = '' if val is None else str(val)
                if text == '':
                    sheet_records.extend(_record(0x0201, struct.pack('<HHH', row_idx, col_idx, XF_DEFAULT)))
                else:
                    col_widths[col_idx] = max(col_widths[col_idx], _display_width(text))
                    sheet_records.extend(_record(0x00FD, struct.pack(
                        '<HHHI', row_idx, col_idx, XF_DEFAULT, intern(text),
                    )))

    # Assemble Workbook Globals
    globals_head = bytearray()
    # BOF (Workbook Globals)
    globals_head.extend(_record(0x0809, struct.pack('<HHHHII', 0x0600, 0x0005, 0x0DBB, 0x07CC, 0, 6)))
    # CODEPAGE (UTF-16LE = 1200)
    globals_head.extend(_record(0x0042, struct.pack('<H', 0x04B0)))
    # WINDOW1
    globals_head.extend(_record(0x003D, struct.pack('<HHHHHHHHH', 0x00F0, 0x0078, 0x3A98, 0x2328, 0x0038, 0, 0, 1, 0x0258)))
    # DATEMODE (1900)
    globals_head.extend(_record(0x0022, struct.pack('<H', 0)))
    # 5 FONT records (indices 0, 1, 2, 3, and 5 — BIFF8 skips index 4)
    for _ in range(4):
        globals_head.extend(_font_record(200, bold=False))
    globals_head.extend(_font_record(200, bold=True))
    # Custom NUMBER FORMAT 164 = "0.0000"
    globals_head.extend(_record(0x041E, struct.pack('<H', 164) + _encode_unicode_16('0.0000')))
    # 15 Style XFs (0..14)
    for _ in range(15):
        globals_head.extend(_xf_record(0, 0, is_style=True))
    # Cell XFs (15..18)
    globals_head.extend(_xf_record(0, 0, is_style=False, used_attrib=0x00))    # 15: default
    globals_head.extend(_xf_record(5, 0, is_style=False, used_attrib=0x08))    # 16: bold header
    globals_head.extend(_xf_record(0, 1, is_style=False, used_attrib=0x04))    # 17: integer '0'
    globals_head.extend(_xf_record(0, 164, is_style=False, used_attrib=0x04))  # 18: float '0.0000'
    # STYLE (built-in Normal)
    globals_head.extend(_record(0x0293, struct.pack('<HBB', 0x8000, 0x00, 0xFF)))

    sst_bytes = _build_sst_records(sst_list, sst_refs)
    eof_record = _record(0x000A)
    boundsheet_tail = struct.pack('<BB', 0x00, 0x00) + _encode_unicode_8(safe_sheet)
    boundsheet_len = 4 + 4 + len(boundsheet_tail)  # rec hdr (4) + bof_pos (4) + tail
    sheet_bof_offset = len(globals_head) + boundsheet_len + len(sst_bytes) + len(eof_record)
    boundsheet_record = _record(0x0085, struct.pack('<I', sheet_bof_offset) + boundsheet_tail)

    # Assemble Worksheet substream
    worksheet = bytearray()
    worksheet.extend(_record(0x0809, struct.pack('<HHHHII', 0x0600, 0x0010, 0x0DBB, 0x07CC, 0, 6)))
    worksheet.extend(_record(0x0200, struct.pack('<IIHHH', 0, len(rows) + 1, 0, len(fields), 0)))
    for col_idx, width in enumerate(col_widths):
        clamped = min(60, max(8, width))
        worksheet.extend(_record(0x007D, struct.pack('<HHHHHH', col_idx, col_idx, clamped * 256 + 512, XF_DEFAULT, 0, 0)))
    worksheet.extend(sheet_records)
    worksheet.extend(_record(0x023E, struct.pack('<HHHHHHHI', 0x06B6, 0, 0, 0x0040, 0, 0, 0, 0)))
    worksheet.extend(eof_record)

    workbook_bytes = bytes(globals_head) + boundsheet_record + sst_bytes + eof_record + bytes(worksheet)
    ole_bytes = _pack_ole2(workbook_bytes)
    atomic_write_bytes(path, ole_bytes, prefix=f'.{path.name}.', suffix='.xls')


def write_styled_xls(
    path,
    sheet_name,
    rows,
    col_widths,
    row_heights_twips,
    *,
    normal_font=(11, False, 'Noto Sans CJK SC', 134),
    extra_fonts=(),
    cell_xfs=(),
    custom_formats=((164, '0.0000'),),
    merges=(),
    print_area=None,
    print_title_rows=None,
    landscape=False,
    paper_size=9,
    fit_width=1,
    fit_height=0,
    margins=(0.4, 0.4, 0.5, 0.65, 0.2, 0.25),
    hcenter=True,
    vcenter=False,
    header_text='',
    footer_text='',
):
    """Write a formatted, print-ready BIFF8 .xls worksheet atomically.

    `rows` is a sequence of row sequences; each cell entry is `(value, xf_idx)`.
    `extra_fonts` populates BIFF8 font indices starting at 5 (BIFF8 reserves/skips index 4).
    `cell_xfs` populates cell XF indices starting at 15 (0..14 are style XFs).
    """
    path = Path(path)
    col_widths = list(col_widths)
    row_heights_twips = list(row_heights_twips)
    num_cols = len(col_widths)
    num_rows = len(rows)
    if num_cols <= 0:
        raise ExportError('Cannot write an XLS worksheet with no columns.')
    if num_cols > MAX_COLS:
        raise ExportError(f'Too many XLS columns ({num_cols} > {MAX_COLS}).')
    if num_rows > MAX_ROWS:
        raise ExportError(f'Too many XLS rows ({num_rows} > {MAX_ROWS}).')
    if len(row_heights_twips) != num_rows:
        raise ExportError('Row heights list must match row count.')
    if not cell_xfs:
        raise ExportError('At least one cell XF style is required.')
    for label, hf_text in (('header', header_text), ('footer', footer_text)):
        if hf_text:
            try:
                hf_units = len(str(hf_text).encode('utf-16le')) // 2
            except UnicodeEncodeError as exc:
                raise ExportError(f'Invalid Unicode in XLS {label} text: {exc}') from exc
            if hf_units > 255:
                raise ExportError(
                    f'XLS {label} text exceeds 255 UTF-16 code units ({hf_units} units).'
                )
    if print_area is not None:
        r1, r2, c1, c2 = print_area
        if not (0 <= r1 <= r2 < MAX_ROWS and 0 <= c1 <= c2 < MAX_COLS):
            raise ExportError(f'Invalid XLS print_area bounds: {print_area!r}')
    if print_title_rows is not None:
        tr1, tr2 = print_title_rows
        if not (0 <= tr1 <= tr2 < MAX_ROWS):
            raise ExportError(f'Invalid XLS print_title_rows bounds: {print_title_rows!r}')

    safe_sheet = _sanitize_sheet_name(sheet_name)
    sst_list = []
    sst_index = {}
    sst_refs = 0

    def intern(text):
        nonlocal sst_refs
        sst_refs += 1
        idx = sst_index.get(text)
        if idx is None:
            idx = len(sst_list)
            sst_index[text] = idx
            sst_list.append(text)
        return idx

    # Build ROW + cell records
    row_records = bytearray()
    cell_records = bytearray()
    for r_idx, (row, height_twips) in enumerate(zip(rows, row_heights_twips)):
        clamped_twips = max(20, min(8190, int(height_twips)))
        row_records.extend(_record(0x0208, struct.pack(
            '<HHHHHHHH', r_idx, 0, num_cols, clamped_twips, 0, 0, 0x0140, XF_DEFAULT,
        )))
        if len(row) > num_cols:
            raise ExportError(f'Row {r_idx + 1} exceeds column count ({len(row)} > {num_cols}).')
        for c_idx, (val, xf_idx) in enumerate(row):
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                fval = float(val)
                if not math.isfinite(fval):
                    raise ExportError(f'Non-finite numeric value at ({r_idx + 1}, {c_idx + 1}): {val!r}')
                cell_records.extend(_record(0x0203, struct.pack('<HHHd', r_idx, c_idx, xf_idx, fval)))
            else:
                text = '' if val is None else str(val)
                if text == '':
                    cell_records.extend(_record(0x0201, struct.pack('<HHH', r_idx, c_idx, xf_idx)))
                else:
                    cell_records.extend(_record(0x00FD, struct.pack(
                        '<HHHI', r_idx, c_idx, xf_idx, intern(text),
                    )))

    # Assemble Workbook Globals
    globals_head = bytearray()
    globals_head.extend(_record(0x0809, struct.pack('<HHHHII', 0x0600, 0x0005, 0x0DBB, 0x07CC, 0, 6)))
    globals_head.extend(_record(0x0042, struct.pack('<H', 0x04B0)))
    globals_head.extend(_record(0x003D, struct.pack(
        '<HHHHHHHHH', 0x00F0, 0x0078, 0x3A98, 0x2328, 0x0038, 0, 0, 1, 0x0258,
    )))
    globals_head.extend(_record(0x0022, struct.pack('<H', 0)))

    # 4 default font records (indices 0..3) + extra fonts (indices 5, 6, ...)
    norm_pt, norm_bold, norm_name, norm_cs = normal_font
    for _ in range(4):
        globals_head.extend(_font_record(int(round(norm_pt * 20)), bold=norm_bold, name=norm_name, charset=norm_cs))
    for pt, bold, name, cs in extra_fonts:
        globals_head.extend(_font_record(int(round(pt * 20)), bold=bold, name=name, charset=cs))

    # Custom number formats
    for fmt_id, fmt_code in custom_formats:
        globals_head.extend(_record(0x041E, struct.pack('<H', fmt_id) + _encode_unicode_16(fmt_code)))

    # 15 Style XFs (0..14)
    for _ in range(15):
        globals_head.extend(_xf_record(0, 0, is_style=True))
    # Cell XFs (15..)
    for spec in cell_xfs:
        globals_head.extend(_xf_record(
            spec.get('font_idx', 0),
            spec.get('fmt_idx', 0),
            is_style=False,
            used_attrib=spec.get('used_attrib', 0xFC),
            halign=spec.get('halign', 0),
            valign=spec.get('valign', 1),
            wrap=spec.get('wrap', False),
            border=spec.get('border', 0),
            fill_icv=spec.get('fill_icv', None),
        ))
    globals_head.extend(_record(0x0293, struct.pack('<HBB', 0x8000, 0x00, 0xFF)))
    globals_head.extend(_palette_record())

    # Post-BOUNDSHEET globals: SUPBOOK, EXTERNSHEET, built-in NAMEs, SST
    post_bs = bytearray()
    if print_area is not None or print_title_rows is not None:
        post_bs.extend(_record(0x01AE, struct.pack('<HH', 1, 0x0401)))
        post_bs.extend(_record(0x0017, struct.pack('<HHHH', 1, 0, 0, 0)))
        if print_area is not None:
            r1, r2, c1, c2 = print_area
            post_bs.extend(_builtin_name_record(0x06, r1, r2, c1, c2, sheet_index_1based=1))
        if print_title_rows is not None:
            tr1, tr2 = print_title_rows
            post_bs.extend(_builtin_name_record(0x07, tr1, tr2, 0, 255, sheet_index_1based=1))

    sst_bytes = _build_sst_records(sst_list, sst_refs)
    eof_record = _record(0x000A)
    boundsheet_tail = struct.pack('<BB', 0x00, 0x00) + _encode_unicode_8(safe_sheet)
    boundsheet_len = 4 + 4 + len(boundsheet_tail)
    sheet_bof_offset = len(globals_head) + boundsheet_len + len(post_bs) + len(sst_bytes) + len(eof_record)
    boundsheet_record = _record(0x0085, struct.pack('<I', sheet_bof_offset) + boundsheet_tail)

    # Assemble Worksheet substream
    left_m, right_m, top_m, bottom_m, header_m, footer_m = margins
    fit_flag = 0x0100 if (fit_width or fit_height) else 0x0000
    setup_grbit = 0x0000 if landscape else 0x0002

    worksheet = bytearray()
    worksheet.extend(_record(0x0809, struct.pack('<HHHHII', 0x0600, 0x0010, 0x0DBB, 0x07CC, 0, 6)))
    worksheet.extend(_record(0x0081, struct.pack('<H', 0x04C1 | fit_flag)))  # WSBOOL
    worksheet.extend(_record(0x0014, _encode_unicode_16(header_text) if header_text else b''))
    worksheet.extend(_record(0x0015, _encode_unicode_16(footer_text) if footer_text else b''))
    worksheet.extend(_record(0x0083, struct.pack('<H', 1 if hcenter else 0)))
    worksheet.extend(_record(0x0084, struct.pack('<H', 1 if vcenter else 0)))
    worksheet.extend(_record(0x0026, struct.pack('<d', float(left_m))))
    worksheet.extend(_record(0x0027, struct.pack('<d', float(right_m))))
    worksheet.extend(_record(0x0028, struct.pack('<d', float(top_m))))
    worksheet.extend(_record(0x0029, struct.pack('<d', float(bottom_m))))
    worksheet.extend(_record(0x00A1, struct.pack(
        '<HHHHHHHHddH',
        paper_size, 100, 1, fit_width, fit_height, setup_grbit,
        300, 300, float(header_m), float(footer_m), 1,
    )))
    worksheet.extend(_record(0x0055, struct.pack('<H', 8)))  # DEFCOLWIDTH
    for c_idx, width in enumerate(col_widths):
        width_units = max(256, min(0xFF00, int(math.ceil(float(width) * 256.0))))
        worksheet.extend(_record(0x007D, struct.pack('<HHHHHH', c_idx, c_idx, width_units, XF_DEFAULT, 0x0002, 0)))
    worksheet.extend(_record(0x0200, struct.pack('<IIHHH', 0, num_rows, 0, num_cols, 0)))
    worksheet.extend(row_records)
    worksheet.extend(cell_records)
    if merges:
        worksheet.extend(_merged_cells_records(merges))
    worksheet.extend(_record(0x023E, struct.pack('<HHHHHHHI', 0x06B6, 0, 0, 0x0040, 0, 0, 0, 0)))
    worksheet.extend(eof_record)

    workbook_bytes = (
        bytes(globals_head) + boundsheet_record + bytes(post_bs)
        + sst_bytes + eof_record + bytes(worksheet)
    )
    ole_bytes = _pack_ole2(workbook_bytes)
    atomic_write_bytes(path, ole_bytes, prefix=f'.{path.name}.', suffix='.xls')


def _extract_ole2_workbook(data):
    """Extract the 'Workbook' (or 'Book') stream from an OLE2 CFB v3/v4 file."""
    if len(data) < 512 or data[:8] != OLE_MAGIC:
        raise ExportError('Invalid XLS file: missing OLE2 compound document header.')
    sector_shift = struct.unpack_from('<H', data, 30)[0]
    sector_size = 1 << sector_shift
    first_dir = struct.unpack_from('<I', data, 48)[0]
    first_difat = struct.unpack_from('<I', data, 68)[0]
    num_difat = struct.unpack_from('<I', data, 72)[0]
    num_fat = struct.unpack_from('<I', data, 44)[0]

    def read_sector(sid):
        offset = 512 + sid * sector_size
        return data[offset:offset + sector_size]

    # Collect FAT sector IDs from header + DIFAT chain
    fat_sids = list(struct.unpack_from('<109I', data, 76))
    difat_sid = first_difat
    for _ in range(num_difat):
        if difat_sid in (ENDOFCHAIN, FREESECT):
            break
        entries = struct.unpack(f'<{sector_size // 4}I', read_sector(difat_sid))
        fat_sids.extend(entries[:-1])
        difat_sid = entries[-1]
    fat_sids = [sid for sid in fat_sids[:num_fat] if sid not in (FREESECT, ENDOFCHAIN)]

    fat = []
    for sid in fat_sids:
        fat.extend(struct.unpack(f'<{sector_size // 4}I', read_sector(sid)))

    def read_chain(start_sid, size=None):
        chunks = []
        sid = start_sid
        visited = set()
        while sid not in (ENDOFCHAIN, FREESECT) and sid < len(fat):
            if sid in visited:
                raise ExportError('Invalid XLS file: cyclic FAT chain.')
            visited.add(sid)
            chunks.append(read_sector(sid))
            sid = fat[sid]
        raw = b''.join(chunks)
        return raw[:size] if size is not None else raw

    dir_bytes = read_chain(first_dir)
    for pos in range(0, len(dir_bytes), 128):
        entry = dir_bytes[pos:pos + 128]
        if len(entry) < 128:
            break
        name_len = struct.unpack_from('<H', entry, 64)[0]
        obj_type = entry[66]
        if obj_type != 2 or name_len < 2 or name_len > 64:
            continue
        name = entry[:name_len - 2].decode('utf-16le', errors='replace')
        if name.lower() in ('workbook', 'book'):
            start_sid = struct.unpack_from('<I', entry, 116)[0]
            stream_size = struct.unpack_from('<I', entry, 120)[0]
            return read_chain(start_sid, stream_size)
    raise ExportError('Invalid XLS file: missing Workbook stream.')


def _iter_biff_records(stream, start=0):
    pos = start
    while pos + 4 <= len(stream):
        rec_id, rec_len = struct.unpack_from('<HH', stream, pos)
        pos += 4
        if pos + rec_len > len(stream):
            raise ExportError('Truncated BIFF8 record.')
        payload = stream[pos:pos + rec_len]
        pos += rec_len
        yield rec_id, payload
        if rec_id == 0x000A:
            break


def _parse_sst(records):
    """Parse SST + trailing CONTINUE payloads (supporting cross-record strings)."""
    if not records or len(records[0]) < 8:
        raise ExportError('Invalid or truncated BIFF8 SST header.')
    chunks = [records[0][8:]] + [rec for rec in records[1:]]
    count = struct.unpack_from('<I', records[0], 4)[0]
    chunk_idx = 0
    pos = 0

    def ensure_bytes(n):
        nonlocal chunk_idx, pos
        out = bytearray()
        while len(out) < n:
            while chunk_idx < len(chunks) and pos >= len(chunks[chunk_idx]):
                chunk_idx += 1
                pos = 0
            if chunk_idx >= len(chunks):
                raise ExportError('Truncated BIFF8 SST record.')
            avail = len(chunks[chunk_idx]) - pos
            step = min(n - len(out), avail)
            out.extend(chunks[chunk_idx][pos:pos + step])
            pos += step
        return bytes(out)

    strings = []
    for _ in range(count):
        cch, flags = struct.unpack('<HB', ensure_bytes(3))
        is_wide = bool(flags & 0x01)
        has_ext = bool(flags & 0x04)
        has_rich = bool(flags & 0x08)
        rt_runs = struct.unpack('<H', ensure_bytes(2))[0] if has_rich else 0
        ext_len = struct.unpack('<I', ensure_bytes(4))[0] if has_ext else 0

        utf16_bytes = bytearray()
        remaining = cch
        while remaining > 0:
            if chunk_idx < len(chunks) and pos >= len(chunks[chunk_idx]):
                chunk_idx += 1
                pos = 0
                if chunk_idx >= len(chunks) or len(chunks[chunk_idx]) == 0:
                    raise ExportError('Truncated BIFF8 SST continuation record.')
                cont_flags = chunks[chunk_idx][pos]
                pos += 1
                is_wide = bool(cont_flags & 0x01)
            if chunk_idx >= len(chunks):
                raise ExportError('Truncated BIFF8 SST string record.')
            char_w = 2 if is_wide else 1
            avail_chars = (len(chunks[chunk_idx]) - pos) // char_w
            if avail_chars <= 0:
                raise ExportError('Truncated BIFF8 SST string record.')
            take = min(remaining, avail_chars)
            raw = chunks[chunk_idx][pos:pos + take * char_w]
            pos += take * char_w
            if is_wide:
                utf16_bytes.extend(raw)
            else:
                utf16_bytes.extend(raw.decode('latin-1').encode('utf-16le'))
            remaining -= take
        try:
            strings.append(bytes(utf16_bytes).decode('utf-16le'))
        except UnicodeDecodeError as exc:
            raise ExportError(f'Invalid UTF-16 string in BIFF8 SST: {exc}') from exc
        skip = rt_runs * 4 + ext_len
        if skip > 0:
            ensure_bytes(skip)
    return strings


def read_xls_rows(path):
    """Read the first worksheet of a BIFF8 .xls file, returning (sheet_name, rows)."""
    stream = _extract_ole2_workbook(Path(path).read_bytes())
    sheets = []
    xf_formats = []
    sst = []

    records = list(_iter_biff_records(stream, 0))
    idx = 0
    while idx < len(records):
        rec_id, payload = records[idx]
        if rec_id == 0x0085:
            bof_off = struct.unpack_from('<I', payload, 0)[0]
            cch, flags = struct.unpack_from('<BB', payload, 6)
            raw_name = payload[8:8 + cch * (2 if flags & 1 else 1)]
            name = raw_name.decode('utf-16le' if flags & 1 else 'latin-1')
            sheets.append((name, bof_off))
        elif rec_id == 0x00E0:
            xf_formats.append(struct.unpack_from('<H', payload, 2)[0])
        elif rec_id == 0x00FC:
            sst_chunks = [payload]
            while idx + 1 < len(records) and records[idx + 1][0] == 0x003C:
                idx += 1
                sst_chunks.append(records[idx][1])
            sst = _parse_sst(sst_chunks)
        idx += 1

    if not sheets:
        raise ExportError(f'XLS workbook contains no worksheets: {path}')
    sheet_name, bof_off = sheets[0]
    cells = {}
    max_row, max_col = -1, -1
    for rec_id, payload in _iter_biff_records(stream, bof_off):
        if rec_id == 0x00FD:  # LABELSST
            row, col, _, sst_idx = struct.unpack_from('<HHHI', payload, 0)
            if sst_idx >= len(sst):
                raise ExportError(f'Invalid XLS LABELSST index: {sst_idx}')
            cells[(row, col)] = sst[sst_idx]
            max_row, max_col = max(max_row, row), max(max_col, col)
        elif rec_id == 0x0203:  # NUMBER
            row, col, xf_idx, fval = struct.unpack_from('<HHHd', payload, 0)
            fmt_idx = xf_formats[xf_idx] if xf_idx < len(xf_formats) else 0
            val = int(round(fval)) if fmt_idx == 1 and float(fval).is_integer() else fval
            cells[(row, col)] = val
            max_row, max_col = max(max_row, row), max(max_col, col)
        elif rec_id == 0x0201:  # BLANK
            row, col, _ = struct.unpack_from('<HHH', payload, 0)
            cells[(row, col)] = ''
            max_row, max_col = max(max_row, row), max(max_col, col)

    if max_row < 0 or max_col < 0:
        return sheet_name, []
    rows = [[cells.get((r, c), '') for c in range(max_col + 1)] for r in range(max_row + 1)]
    return sheet_name, rows


def read_xls(path):
    """Read the first worksheet as a list of dicts keyed by the header row."""
    _, rows = read_xls_rows(path)
    if not rows:
        return []
    headers = [str(cell) for cell in rows[0]]
    return [dict(zip(headers, row)) for row in rows[1:]]
