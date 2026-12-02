"""Native drill drawings, rendered on their own boards to avoid phantom holes."""
import json
import math
from pathlib import Path
import tempfile

from .boards import temporary_outline
from .errors import ExportError

SUPPORTED_DXF_ENTITIES = frozenset({'LINE', 'CIRCLE', 'ARC', 'LWPOLYLINE', 'POLYLINE',
                                    'VERTEX', 'SEQEND', 'POINT', 'TEXT', 'MTEXT'})


def native_maps(board, directory, outline):
    """DXF preserves KiCad's hole symbols and stroked drill table as vectors."""
    import pcbnew
    directory.mkdir()
    with temporary_outline(board, outline):
        writer = pcbnew.EXCELLON_WRITER(board)
        # Absolute coordinates keep the map aligned with the PCB drawing.
        writer.SetOptions(False, False, pcbnew.VECTOR2I(0, 0), False)
        writer.SetFormat(True)
        writer.SetRouteModeForOvalHoles(True)
        writer.SetMapFileFormat(pcbnew.PLOT_FORMAT_DXF)
        if not writer.CreateDrillandMapFilesSet(str(directory), False, True):
            raise ExportError('KiCad could not generate drill map drawings.')
    prefix = Path(board.GetFileName()).stem + '-'
    maps = []
    for path in directory.glob('*-drl_map.dxf'):
        label = path.name.removeprefix(prefix).removesuffix('-drl_map.dxf')
        maps.append((label, path))
    maps.sort(key=lambda item: (0 if item[0] == 'PTH' else 1 if item[0] == 'NPTH' else 2, item[0]))
    if not maps:
        raise ExportError('KiCad did not produce any drill map drawings.')
    return maps


def dxf_entities(path):
    """Read vector entities emitted by KiCad's native DXF drill map exporter.

    Unexpected entities fail explicitly rather than silently omitting drill data.
    """
    lines = path.read_text(encoding='utf-8-sig').splitlines()
    if len(lines) % 2:
        raise ExportError(f'Incomplete native drill map: {path.name}')
    try:
        pairs = [(int(code), value.strip()) for code, value in zip(lines[::2], lines[1::2])]
        unit = pairs.index((9, '$INSUNITS'))
        if pairs[unit + 1] != (70, '4'):
            raise ExportError('Native drill map must use millimeters.')
        start = pairs.index((2, 'ENTITIES')) + 1
        end = pairs.index((0, 'ENDSEC'), start)
    except (ValueError, IndexError) as exc:
        raise ExportError(f'Invalid native drill map: {path.name}') from exc

    entities = []
    polyline = None
    vertex = None
    lwpoly = None
    in_seqend = False

    def flush_lwpoly():
        nonlocal lwpoly
        if lwpoly is not None:
            entities.append(lwpoly)
            lwpoly = None

    for code, value in pairs[start:end]:
        if code == 0:
            in_seqend = False
            if value not in SUPPORTED_DXF_ENTITIES:
                raise ExportError(f'Unsupported native drill map entity: {value} in {path.name}')
            flush_lwpoly()
            if value == 'POLYLINE':
                if polyline is not None:
                    raise ExportError(f'Unterminated POLYLINE in {path.name}')
                polyline = {'kind': 'POLYLINE', 'vertices': [], 70: '0'}
                vertex = None
            elif value == 'VERTEX':
                if polyline is None:
                    raise ExportError(f'Unexpected VERTEX outside POLYLINE in {path.name}')
                vertex = {}
                polyline['vertices'].append(vertex)
            elif value == 'SEQEND':
                if polyline is None:
                    raise ExportError('Unexpected DXF SEQEND without POLYLINE.')
                entities.append(polyline)
                polyline = None
                vertex = None
                in_seqend = True
            elif value == 'LWPOLYLINE':
                if polyline is not None:
                    raise ExportError(f'Unterminated POLYLINE in {path.name}')
                lwpoly = {'kind': 'POLYLINE', 'vertices': [], 70: '0'}
            else:
                if polyline is not None:
                    raise ExportError(f'Unterminated POLYLINE in {path.name}')
                entities.append({'kind': value})
        elif in_seqend:
            continue
        elif vertex is not None:
            vertex[code] = value
        elif polyline is not None:
            polyline[code] = value
        elif lwpoly is not None:
            if code == 10:
                lwpoly['vertices'].append({10: value})
            elif code in (20, 42) and lwpoly['vertices']:
                lwpoly['vertices'][-1][code] = value
            else:
                lwpoly[code] = value
        elif entities:
            entities[-1][code] = value

    flush_lwpoly()
    if polyline is not None:
        raise ExportError(f'Unterminated POLYLINE in {path.name}')
    return entities


def _add_bulge_segment(board, point_fn, x1, y1, x2, y2, bulge):
    import pcbnew
    shape = pcbnew.PCB_SHAPE(board)
    shape.SetLayer(pcbnew.User_1)
    shape.SetWidth(pcbnew.FromMM(0.15))
    shape.SetFilled(False)
    dx, dy = x2 - x1, y2 - y1
    chord = math.hypot(dx, dy)
    if chord < 1e-9:
        return
    if abs(bulge) < 1e-9:
        shape.SetShape(pcbnew.SHAPE_T_SEGMENT)
        shape.SetStart(point_fn(x1, y1))
        shape.SetEnd(point_fn(x2, y2))
    else:
        # DXF bulge = tan(theta / 4). Positive bulge curves CCW from p1 to p2
        # in DXF's Y-up coordinate space.
        mx, my = (x1 + x2) / 2.0, (y1 + y2) / 2.0
        # Normal perpendicular to chord pointing to arc midpoint (right of p1->p2 for bulge > 0)
        nx, ny = dy / chord, -dx / chord
        sagitta = bulge * (chord / 2.0)
        mid_x, mid_y = mx + nx * sagitta, my + ny * sagitta
        shape.SetShape(pcbnew.SHAPE_T_ARC)
        shape.SetArcGeometry(point_fn(x1, y1), point_fn(mid_x, mid_y), point_fn(x2, y2))
    board.Add(shape)


def map_board(source, path, label):
    """Make a drawing-only board; no pads/vias can leak into another hole set."""
    import pcbnew
    # BOARD() wraps CreateEmptyBoard(), which returns null inside PCB Editor.
    # Use the file-format reader directly: pcbnew.LoadBoard() also switches
    # the editor's global drawing sheet/project state to the seed's defaults.
    # Keep the seed in this export's workspace, never in the source project.
    seed = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', suffix='.kicad_pcb',
                                         prefix='drill-seed-', dir=path.parent,
                                         encoding='utf-8', delete=False) as stream:
            seed = Path(stream.name)
            stream.write('(kicad_pcb (version 20260206) (generator "pcbnew"))\n')
        reader = pcbnew.PCB_IO_KICAD_SEXPR()
        board = reader.LoadBoard(str(seed), None)
    finally:
        if seed is not None:
            seed.unlink(missing_ok=True)
    if not board:
        raise ExportError('KiCad could not load the temporary drill drawing board.')
    board.SetPageSettings(source.GetPageSettings())
    board.SetTitleBlock(source.GetTitleBlock())
    enabled = board.GetEnabledLayers()
    enabled.AddLayer(pcbnew.User_1)
    board.SetEnabledLayers(enabled)
    board.SetLayerName(pcbnew.User_1, 'Drill.' + label)

    def point(x, y):
        return pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(-y))

    for entity in dxf_entities(path):
        kind = entity['kind']
        try:
            if kind == 'POLYLINE':
                verts = entity.get('vertices', [])
                if len(verts) < 2:
                    continue
                closed = bool(int(entity.get(70, '0')) & 1)
                count = len(verts) if closed else len(verts) - 1
                for idx in range(count):
                    v1 = verts[idx]
                    v2 = verts[(idx + 1) % len(verts)]
                    _add_bulge_segment(
                        board, point,
                        float(v1[10]), float(v1[20]),
                        float(v2[10]), float(v2[20]),
                        float(v1.get(42, '0')),
                    )
                continue
            if kind in ('TEXT', 'MTEXT'):
                text_str = entity.get(1, '')
                if not text_str:
                    continue
                x, y = float(entity[10]), float(entity[20])
                height = max(0.2, float(entity.get(40, '1.0')))
                angle = float(entity.get(50, '0.0'))
                item = pcbnew.PCB_TEXT(board)
                item.SetLayer(pcbnew.User_1)
                item.SetText(text_str)
                item.SetPosition(point(x, y))
                item.SetTextSize(pcbnew.VECTOR2I(pcbnew.FromMM(height), pcbnew.FromMM(height)))
                item.SetTextThickness(pcbnew.FromMM(max(0.1, height * 0.15)))
                item.SetTextAngleDegrees(angle)
                board.Add(item)
                continue

            shape = pcbnew.PCB_SHAPE(board)
            shape.SetLayer(pcbnew.User_1)
            shape.SetWidth(pcbnew.FromMM(0.15))
            shape.SetFilled(False)
            x, y = float(entity[10]), float(entity[20])
            if kind == 'LINE':
                shape.SetShape(pcbnew.SHAPE_T_SEGMENT)
                shape.SetStart(point(x, y))
                shape.SetEnd(point(float(entity[11]), float(entity[21])))
            elif kind == 'CIRCLE':
                shape.SetShape(pcbnew.SHAPE_T_CIRCLE)
                shape.SetCenter(point(x, y))
                shape.SetEnd(point(x + float(entity[40]), y))
            elif kind == 'POINT':
                shape.SetShape(pcbnew.SHAPE_T_CIRCLE)
                shape.SetCenter(point(x, y))
                shape.SetEnd(point(x + 0.05, y))
            else:  # ARC
                radius = float(entity[40])
                start, end = float(entity[50]), float(entity[51])
                sweep = (end - start) % 360.0
                if sweep < 1e-6 or abs(sweep - 360.0) < 1e-6:
                    shape.SetShape(pcbnew.SHAPE_T_CIRCLE)
                    shape.SetCenter(point(x, y))
                    shape.SetEnd(point(x + radius, y))
                else:
                    shape.SetShape(pcbnew.SHAPE_T_ARC)
                    def polar(angle):
                        rad = math.radians(angle)
                        return point(x + radius * math.cos(rad), y + radius * math.sin(rad))
                    shape.SetArcGeometry(polar(start), polar(start + sweep / 2), polar(start + sweep))
            board.Add(shape)
        except (KeyError, ValueError) as exc:
            raise ExportError(f'Invalid drill map geometry in {path.name}') from exc
    return board


def save_map_board(board, project, directory):
    import pcbnew
    directory.mkdir()
    destination = directory / project.board.name
    # Serialize only the drawing board; do not load/switch/save editor projects.
    pcbnew.PCB_IO_KICAD_SEXPR().SaveBoard(str(destination), board)
    # Preserve title-block/project variables, not the PCB or schematic contents.
    raw_data = getattr(project, 'data', None)
    text_vars = raw_data.get('text_variables') if isinstance(raw_data, dict) else None
    data = {'text_variables': text_vars if isinstance(text_vars, dict) else {}}
    destination.with_suffix('.kicad_pro').write_text(json.dumps(data), encoding='utf-8')
    return destination
