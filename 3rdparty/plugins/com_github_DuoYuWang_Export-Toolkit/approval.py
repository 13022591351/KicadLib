"""Print-ready Approval BOM and POS (.xls) workbooks for A4 sign-off printing."""
from datetime import datetime
import math
import unicodedata

from .tables import BOM_FIELDS, POS_FIELDS
from .xls_writer import ICV_SOFT_GRAY, write_styled_xls

# 0.8 cm row-height quantum: 0.8 / 2.54 * 72 pt = 22.677 pt -> 454 twips (22.70 pt = 0.8008 cm).
ROW_UNIT_CM = 0.8
ROW_UNIT_TWIPS = 454
ROW_UNIT_PT = ROW_UNIT_TWIPS / 20.0

# Cap any single row to 18 * 0.8 cm = 14.4 cm = 408.6 pt (8172 twips), which stays
# safely below BOTH Microsoft Excel's hard 409.5 pt row-height limit AND a single
# A4 printable page body so no row is ever clipped or split across pages.
MAX_ROW_UNITS = 18
LINE_HEIGHT_PT = 14.0
VERTICAL_PAD_PT = 6.0
MAX_LINES_PER_ROW = int((MAX_ROW_UNITS * ROW_UNIT_PT - VERTICAL_PAD_PT) // LINE_HEIGHT_PT)

# Exact column widths from the reference approval template (Excel character units,
# matching 2/5/5/3/6/3/3/6/5 cm for BOM and 2.5/2.5/5/5/2.5/2.5 cm for POS).
BOM_COL_WIDTHS = (9.30, 23.26, 23.26, 13.95, 27.91, 13.95, 13.95, 27.91, 23.26)
POS_COL_WIDTHS = (11.62, 11.62, 23.26, 23.26, 11.62, 11.62)

# Balanced A4 engineering print margins (inches): left, right, top, bottom, header, footer.
APPROVAL_MARGINS = (0.4, 0.4, 0.5, 0.65, 0.2, 0.25)
APPROVAL_FOOTER = '&C第 &P 页 / 共 &N 页'
APPROVAL_FONT = 'Noto Sans CJK SC'
HEADER_ROW_COUNT = 5

# Font indices in write_styled_xls: 0..3 = Normal 11pt, 5 = 10pt bold, 6 = 16pt bold, 7 = 10pt regular
_EXTRA_FONTS = (
    (10, True, APPROVAL_FONT, 134),   # 5
    (16, True, APPROVAL_FONT, 134),   # 6
    (10, False, APPROVAL_FONT, 134),  # 7
)

# Cell XF indices (15..)
_XF_BLANK = 15
_XF_TITLE = 16
_XF_LABEL = 17
_XF_META_VAL = 18
_XF_SIG_BOX = 19
_XF_TBL_HDR = 20
_XF_DATA_CENTER = 21
_XF_DATA_LEFT = 22
_XF_DATA_INT = 23
_XF_DATA_FLOAT4 = 24

_THIN_ALL = 0x1111

_CELL_XFS = (
    # 15: blank spacer (no border)
    {'font_idx': 7, 'fmt_idx': 0, 'halign': 0, 'valign': 1, 'wrap': False, 'border': 0},
    # 16: merged document title (16pt bold, centered)
    {'font_idx': 6, 'fmt_idx': 0, 'halign': 2, 'valign': 1, 'wrap': True, 'border': 0},
    # 17: metadata / sign-off label (10pt bold, centered, soft gray fill, thin borders)
    {'font_idx': 5, 'fmt_idx': 0, 'halign': 2, 'valign': 1, 'wrap': False,
     'border': _THIN_ALL, 'fill_icv': ICV_SOFT_GRAY},
    # 18: metadata value (10pt bold, centered, thin borders)
    {'font_idx': 5, 'fmt_idx': 0, 'halign': 2, 'valign': 1, 'wrap': False, 'border': _THIN_ALL},
    # 19: signature box (10pt regular, centered, thin borders)
    {'font_idx': 7, 'fmt_idx': 0, 'halign': 2, 'valign': 1, 'wrap': False, 'border': _THIN_ALL},
    # 20: table column header (10pt bold, centered, wrap, soft gray fill, thin borders)
    {'font_idx': 5, 'fmt_idx': 0, 'halign': 2, 'valign': 1, 'wrap': True,
     'border': _THIN_ALL, 'fill_icv': ICV_SOFT_GRAY},
    # 21: centered text data cell (10pt, wrap, thin borders)
    {'font_idx': 7, 'fmt_idx': 0, 'halign': 2, 'valign': 1, 'wrap': True, 'border': _THIN_ALL},
    # 22: left-aligned text data cell (10pt, wrap, thin borders)
    {'font_idx': 7, 'fmt_idx': 0, 'halign': 1, 'valign': 1, 'wrap': True, 'border': _THIN_ALL},
    # 23: integer data cell (10pt, '0', centered, thin borders)
    {'font_idx': 7, 'fmt_idx': 1, 'halign': 2, 'valign': 1, 'wrap': False, 'border': _THIN_ALL},
    # 24: float4 data cell (10pt, '0.0000', centered, thin borders)
    {'font_idx': 7, 'fmt_idx': 164, 'halign': 2, 'valign': 1, 'wrap': False, 'border': _THIN_ALL},
)

_WIDE_UPPER = frozenset('MWQGDHNU@%')
_NARROW_CHARS = frozenset("ilI1,.:;'!| /-()")
_WRAP_BREAK_AFTER = frozenset(' ,-;/')


def _char_display_width(ch):
    if unicodedata.east_asian_width(ch) in ('W', 'F'):
        return 2.0
    if ch in _WIDE_UPPER:
        return 1.22
    if 'A' <= ch <= 'Z':
        return 1.10
    if ch in _NARROW_CHARS:
        return 0.65
    return 0.95


def _line_capacity(col_width):
    """Conservative usable character width inside a column for 10pt CJK/Latin wrap."""
    return max(4.0, (float(col_width) - 1.2) * 0.96)


def _tokenize_for_wrap(paragraph):
    """Split a paragraph into wrappable tokens preserving spaces/delimiters."""
    tokens = []
    buf = []
    for ch in paragraph:
        if unicodedata.east_asian_width(ch) in ('W', 'F'):
            if buf:
                tokens.append(''.join(buf))
                buf = []
            tokens.append(ch)
        elif ch in _WRAP_BREAK_AFTER:
            buf.append(ch)
            tokens.append(''.join(buf))
            buf = []
        else:
            buf.append(ch)
    if buf:
        tokens.append(''.join(buf))
    return tokens


def wrapped_line_count(text, col_width):
    """Conservatively count wrapped visual lines for `text` inside `col_width`."""
    if not text:
        return 1
    capacity = _line_capacity(col_width)
    total_lines = 0
    for paragraph in str(text).split('\n'):
        if not paragraph:
            total_lines += 1
            continue
        lines = 1
        current = 0.0
        for token in _tokenize_for_wrap(paragraph):
            tok_w = sum(_char_display_width(ch) for ch in token)
            if current > 0.0 and current + tok_w > capacity:
                lines += 1
                current = 0.0
            if tok_w <= capacity:
                current += tok_w
            else:
                # Indivisible token wider than column: break across lines by char width.
                for ch in token:
                    cw = _char_display_width(ch)
                    if current > 0.0 and current + cw > capacity:
                        lines += 1
                        current = cw
                    else:
                        current += cw
        total_lines += lines
    return max(1, total_lines)


def row_height_units(texts, col_widths):
    """Return integer multiple of 0.8 cm needed so all cells display without clipping."""
    max_lines = max((wrapped_line_count(t, w) for t, w in zip(texts, col_widths)), default=1)
    required_pt = max_lines * LINE_HEIGHT_PT + VERTICAL_PAD_PT
    return max(1, math.ceil(required_pt / ROW_UNIT_PT))


def _split_text_to_fit(text, col_width, max_lines=MAX_LINES_PER_ROW, *, comma_list=False):
    """Split an oversized text value into chunks each wrapping within `max_lines`."""
    text = '' if text is None else str(text)
    if wrapped_line_count(text, col_width) <= max_lines:
        return [text]

    # Prefer splitting comma-separated designator lists cleanly at comma boundaries.
    if comma_list and ', ' in text and '\n' not in text:
        items = [part.strip() for part in text.split(',') if part.strip()]
        chunks = []
        current = []
        for item in items:
            candidate = ', '.join((*current, item))
            if current and wrapped_line_count(candidate, col_width) > max_lines:
                chunks.append(', '.join(current))
                current = [item]
            else:
                current.append(item)
        if current:
            chunks.append(', '.join(current))
        if all(wrapped_line_count(c, col_width) <= max_lines for c in chunks):
            return chunks

    # Generic fallback: split by wrappable tokens (or characters for unbroken strings).
    chunks = []
    cur = []
    for paragraph in text.split('\n'):
        tokens = _tokenize_for_wrap(paragraph) or ['']
        for idx, tok in enumerate(tokens):
            prefix = '\n' if (cur and idx == 0) else ''
            candidate = ''.join(cur) + prefix + tok
            if cur and wrapped_line_count(candidate, col_width) > max_lines:
                chunks.append(''.join(cur).rstrip())
                cur = [tok.lstrip()]
            else:
                cur.append(prefix + tok)
            # If a single token itself exceeds max_lines, slice by characters.
            while wrapped_line_count(''.join(cur), col_width) > max_lines and len(''.join(cur)) > 1:
                whole = ''.join(cur)
                lo, hi = 1, len(whole)
                while lo < hi:
                    mid = (lo + hi + 1) // 2
                    if wrapped_line_count(whole[:mid], col_width) <= max_lines:
                        lo = mid
                    else:
                        hi = mid - 1
                chunks.append(whole[:lo])
                cur = [whole[lo:]]
    if cur:
        chunks.append(''.join(cur).rstrip())
    return chunks or ['']


def _expand_bom_rows(bom_rows):
    """Expand BOM rows so every resulting row fits within MAX_ROW_UNITS (zero cross-page splits)."""
    expanded = []
    for row in bom_rows:
        display_texts = [
            '' if row.get(field) is None else str(row.get(field)) for field in BOM_FIELDS
        ]
        units = row_height_units(display_texts, BOM_COL_WIDTHS)
        if units <= MAX_ROW_UNITS:
            expanded.append((row, units))
            continue

        # Split any column(s) that exceed MAX_LINES_PER_ROW (typically Designator).
        per_field_chunks = {}
        max_chunks = 1
        for field, width in zip(BOM_FIELDS, BOM_COL_WIDTHS):
            if field in ('Index', 'Quantity'):
                continue
            val = '' if row.get(field) is None else str(row.get(field))
            if wrapped_line_count(val, width) > MAX_LINES_PER_ROW:
                chunks = _split_text_to_fit(
                    val, width, MAX_LINES_PER_ROW, comma_list=(field == 'Designator'),
                )
                per_field_chunks[field] = chunks
                max_chunks = max(max_chunks, len(chunks))

        orig_index = row.get('Index', '')
        for chunk_idx in range(max_chunks):
            part = dict(row)
            if chunk_idx > 0:
                part['Index'] = f'{orig_index} (续)'
                part['Quantity'] = '续'
            for field, chunks in per_field_chunks.items():
                part[field] = chunks[chunk_idx] if chunk_idx < len(chunks) else ''
            part_texts = [
                '' if part.get(field) is None else str(part.get(field)) for field in BOM_FIELDS
            ]
            part_units = min(MAX_ROW_UNITS, row_height_units(part_texts, BOM_COL_WIDTHS))
            expanded.append((part, part_units))
    return expanded


def approval_date_text(project, date_text=None):
    """Resolve the approval header date: explicit override -> PCB title_block date -> today."""
    if date_text and str(date_text).strip():
        return str(date_text).strip()
    pcb_date = getattr(project, 'pcb_date', '') or ''
    if pcb_date:
        return pcb_date
    return datetime.now().strftime('%Y%m%d')


def _build_header_rows(num_cols, title_col_end, title, revision, date_text, headers):
    """Build the 5-row approval title/sign-off/header block shared by BOM and POS."""
    sig_label_col = num_cols - 2
    sig_val_col = num_cols - 1

    rows = []
    for r in range(4):
        cells = [('', _XF_BLANK) for _ in range(num_cols)]
        if r < 3:
            for c in range(2, title_col_end + 1):
                cells[c] = (title if (r == 0 and c == 2) else '', _XF_TITLE)
        if r == 0:
            cells[0] = ('版本：', _XF_LABEL)
            cells[1] = (revision, _XF_META_VAL)
            cells[sig_label_col] = ('设计：', _XF_LABEL)
            cells[sig_val_col] = ('', _XF_SIG_BOX)
        elif r == 1:
            cells[0] = ('日期：', _XF_LABEL)
            cells[1] = (date_text, _XF_META_VAL)
            cells[sig_label_col] = ('校核：', _XF_LABEL)
            cells[sig_val_col] = ('', _XF_SIG_BOX)
        elif r == 2:
            cells[sig_label_col] = ('批准：', _XF_LABEL)
            cells[sig_val_col] = ('', _XF_SIG_BOX)
        rows.append(cells)

    # Row 5: table column headers
    rows.append([(name, _XF_TBL_HDR) for name in headers])
    heights = [ROW_UNIT_TWIPS] * HEADER_ROW_COUNT
    merges = [(0, 2, 2, title_col_end)]
    return rows, heights, merges


def write_approval_bom(path, bom_rows, project, *, date_text=None):
    """Write print-ready A4 Landscape Approval BOM (.xls)."""
    rev = project.sch_revision
    date_str = approval_date_text(project, date_text)
    title = f'{project.name}-{rev}(BOM)'
    sheet_rows, row_heights, merges = _build_header_rows(
        len(BOM_FIELDS), 6, title, rev, date_str, BOM_FIELDS,
    )

    for row, units in _expand_bom_rows(bom_rows):
        cells = []
        for field in BOM_FIELDS:
            val = row.get(field, '')
            if field in ('Index', 'Quantity'):
                if isinstance(val, int) and not isinstance(val, bool):
                    cells.append((val, _XF_DATA_INT))
                else:
                    cells.append(('' if val is None else str(val), _XF_DATA_CENTER))
            else:
                cells.append(('' if val is None else str(val), _XF_DATA_LEFT))
        sheet_rows.append(cells)
        row_heights.append(units * ROW_UNIT_TWIPS)

    last_row = len(sheet_rows) - 1
    write_styled_xls(
        path,
        'BOM',
        sheet_rows,
        BOM_COL_WIDTHS,
        row_heights,
        normal_font=(11, False, APPROVAL_FONT, 134),
        extra_fonts=_EXTRA_FONTS,
        cell_xfs=_CELL_XFS,
        merges=merges,
        print_area=(0, last_row, 0, len(BOM_FIELDS) - 1),
        print_title_rows=(0, HEADER_ROW_COUNT - 1),
        landscape=True,
        paper_size=9,
        fit_width=1,
        fit_height=0,
        margins=APPROVAL_MARGINS,
        hcenter=True,
        vcenter=False,
        footer_text=APPROVAL_FOOTER,
    )


def write_approval_pos(path, pos_rows, project, *, date_text=None):
    """Write print-ready A4 Portrait Approval POS (.xls)."""
    rev = project.sch_revision
    date_str = approval_date_text(project, date_text)
    title = f'{project.name}-{rev}(POS)'
    sheet_rows, row_heights, merges = _build_header_rows(
        len(POS_FIELDS), 3, title, rev, date_str, POS_FIELDS,
    )

    for row in pos_rows:
        display_texts = []
        cells = []
        for field in POS_FIELDS:
            val = row.get(field, '')
            if field == 'Index' and isinstance(val, int) and not isinstance(val, bool):
                cells.append((val, _XF_DATA_INT))
                display_texts.append(str(val))
            elif field in ('Mid X', 'Mid Y', 'Rotation') and isinstance(val, (int, float)) and not isinstance(val, bool):
                fval = float(val)
                cells.append((fval, _XF_DATA_FLOAT4))
                display_texts.append(f'{fval:.4f}')
            else:
                text = '' if val is None else str(val)
                cells.append((text, _XF_DATA_CENTER))
                display_texts.append(text)
        units = min(MAX_ROW_UNITS, row_height_units(display_texts, POS_COL_WIDTHS))
        sheet_rows.append(cells)
        row_heights.append(units * ROW_UNIT_TWIPS)

    last_row = len(sheet_rows) - 1
    write_styled_xls(
        path,
        'POS',
        sheet_rows,
        POS_COL_WIDTHS,
        row_heights,
        normal_font=(11, False, APPROVAL_FONT, 134),
        extra_fonts=_EXTRA_FONTS,
        cell_xfs=_CELL_XFS,
        merges=merges,
        print_area=(0, last_row, 0, len(POS_FIELDS) - 1),
        print_title_rows=(0, HEADER_ROW_COUNT - 1),
        landscape=False,
        paper_size=9,
        fit_width=1,
        fit_height=0,
        margins=APPROVAL_MARGINS,
        hcenter=True,
        vcenter=False,
        footer_text=APPROVAL_FOOTER,
    )


def write_approval_tables(bom_rows, pos_rows, bom_path, pos_path, project, *, date_text=None):
    """Write both Approval BOM and Approval POS .xls files."""
    write_approval_bom(bom_path, bom_rows, project, date_text=date_text)
    write_approval_pos(pos_path, pos_rows, project, date_text=date_text)


__all__ = [
    'APPROVAL_FOOTER',
    'APPROVAL_MARGINS',
    'BOM_COL_WIDTHS',
    'HEADER_ROW_COUNT',
    'MAX_LINES_PER_ROW',
    'MAX_ROW_UNITS',
    'POS_COL_WIDTHS',
    'ROW_UNIT_CM',
    'ROW_UNIT_PT',
    'ROW_UNIT_TWIPS',
    'approval_date_text',
    'row_height_units',
    'wrapped_line_count',
    'write_approval_bom',
    'write_approval_pos',
    'write_approval_tables',
]
