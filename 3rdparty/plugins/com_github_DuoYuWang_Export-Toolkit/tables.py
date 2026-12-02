"""Generate manufacturing tables (BOM / POS .xls) from KiCad's PCB footprint data."""
import csv
from collections import Counter
import re

from .errors import ExportError
from .placement import PlacementRules, footprint_field_text, has_pos_layer
from .xls_writer import read_xls, write_xls

BOM_FIELDS = ['Index', 'Designator', 'Value', 'Description', 'Footprint', 'Quantity',
              'Manufacturer', 'Manufacturer Part Number', 'MPN replace']
POS_FIELDS = ['Index', 'Designator', 'Mid X', 'Mid Y', 'Rotation', 'Layer']

_REF_PARTS = re.compile(r'(\d+)')


def _ref_sort_key(ref):
    text = ref.strip().upper()
    return tuple((0, int(part)) if part.isdigit() else (1, part)
                 for part in _REF_PARTS.split(text) if part)


def read_csv(path):
    with open(path, newline='', encoding='utf-8-sig') as stream:
        return list(csv.DictReader(stream))


def build_bom_pos_rows(board, native_pos, warn=print):
    """Build filtered, validated BOM and POS row lists from the saved board and native POS."""
    import pcbnew
    fps = sorted(
        board.GetFootprints(),
        key=lambda fp: (
            _ref_sort_key(fp.GetReference()),
            fp.GetReference().upper(),
            0 if fp.GetLayer() in (pcbnew.F_Cu, pcbnew.B_Cu) else 1,
        ),
    )

    # Determine BOM-eligible footprints after filtering DNP / excluded / wildcards.
    bom_fps = []
    for fp in fps:
        ref = fp.GetReference().strip()
        if fp.IsDNP() or '**' in ref or (fp.GetAttributes() & pcbnew.FP_EXCLUDE_FROM_BOM):
            continue
        bom_fps.append(fp)

    # Native POS export determines KiCad's eligible references (DNP / POS flags).
    native_refs = Counter(
        r.get('Ref', r.get('Reference', r.get('Designator', ''))).strip().upper()
        for r in read_csv(native_pos)
    )
    pos_fps = []
    remaining_native = native_refs.copy()
    for fp in fps:
        ref = fp.GetReference().strip()
        ref_key = ref.upper()
        if (not remaining_native[ref_key] or fp.IsDNP()
                or (fp.GetAttributes() & pcbnew.FP_EXCLUDE_FROM_POS_FILES)
                or '**' in ref or not has_pos_layer(fp)):
            continue
        remaining_native[ref_key] -= 1
        pos_fps.append(fp)

    # Reject empty, unannotated, or duplicate reference designators across exported
    # footprints (BOM ∪ POS) so BOM and POS never mangle or swap component identities.
    exported_by_id = {}
    for fp in (*bom_fps, *pos_fps):
        exported_by_id[id(fp)] = fp
    seen_refs = {}
    duplicates = set()
    unannotated = set()
    for fp in exported_by_id.values():
        ref = fp.GetReference().strip()
        if not ref:
            raise ExportError(
                'Exported footprint has an empty reference designator. '
                'Annotate every populated component or mark non-component footprints Exclude from BOM/POS.'
            )
        ref_key = ref.upper()
        if ref_key.endswith('?'):
            unannotated.add(ref_key)
            continue
        if ref_key in seen_refs:
            duplicates.add(ref_key)
        else:
            seen_refs[ref_key] = fp
    if unannotated:
        ordered = ', '.join(sorted(unannotated, key=_ref_sort_key))
        raise ExportError(
            f'Unannotated exported reference designator(s): {ordered}. '
            'Annotate all populated components before exporting.'
        )
    if duplicates:
        ordered = ', '.join(sorted(duplicates, key=_ref_sort_key))
        raise ExportError(f'Duplicate exported reference designator(s): {ordered}. '
                          'Ensure every populated footprint has a unique reference.')

    metadata = {}
    for fp in bom_fps:
        ref = fp.GetReference().strip()
        values = {
            'Manufacturer': footprint_field_text(fp, 'Manufacturer'),
            'Manufacturer Part Number': footprint_field_text(fp, 'MPN'),
            'MPN replace': footprint_field_text(fp, 'MPN2'),
            'Description': footprint_field_text(fp, 'Description'),
        }
        if not values['Manufacturer Part Number']:
            warn(f'{ref}: missing MPN.')
        metadata[id(fp)] = values

    grouped = {}
    for fp in bom_fps:
        values = metadata[id(fp)]
        library = str(fp.GetFPID().GetLibNickname()).strip()
        item = str(fp.GetFPID().GetLibItemName()).strip()
        value = footprint_field_text(fp, 'Value') if fp.HasField('Value') else fp.GetValue().strip()
        ref_out = fp.GetReference().strip().upper()
        # Hide the library prefix in the BOM, but retain it in the grouping
        # identity so distinct libraries do not unexpectedly merge components.
        key = (value, library, item, *values.values())
        if key in grouped:
            grouped[key]['Designator'] += ', ' + ref_out
            grouped[key]['Quantity'] += 1
        else:
            grouped[key] = dict(Designator=ref_out, Value=value, Footprint=item,
                                Quantity=1, **values)

    # Number final BOM groups, not individual references or the header row.
    bom_rows = list(grouped.values())
    for index, row in enumerate(bom_rows, start=1):
        row['Index'] = index

    rules, pos_rows = PlacementRules(), []
    origin = board.GetDesignSettings().GetAuxOrigin()
    for fp in pos_fps:
        placement = rules.calculate(fp, origin)
        pos_rows.append(dict(
            Index=len(pos_rows) + 1,
            Designator=fp.GetReference().strip().upper(),
            **placement,
        ))
    return bom_rows, pos_rows


def adapt_tables(board, native_pos, bom_path, pos_path, warn=print):
    bom_rows, pos_rows = build_bom_pos_rows(board, native_pos, warn=warn)
    write_xls(
        bom_path, 'BOM', BOM_FIELDS, bom_rows,
        number_formats={'Index': 'int', 'Quantity': 'int'},
    )
    write_xls(
        pos_path, 'POS', POS_FIELDS, pos_rows,
        number_formats={'Index': 'int', 'Mid X': 'float4', 'Mid Y': 'float4', 'Rotation': 'float4'},
    )
    return bom_rows, pos_rows


__all__ = ['BOM_FIELDS', 'POS_FIELDS', 'adapt_tables', 'build_bom_pos_rows', 'read_csv', 'read_xls']
