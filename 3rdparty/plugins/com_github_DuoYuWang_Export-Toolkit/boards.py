"""Native board inspection, detached loading and plot layer selection."""
from contextlib import contextmanager
import hashlib
from pathlib import Path
import re

from .errors import ExportError
from .fs_utils import require_file
from .progress import prepare
from .project import top_level_sections

AUTO_FAB_LAYERS = ('F.Cavity', 'B.Cavity', 'F.Stiffener', 'B.Stiffener')
_SAFE_SUFFIX = re.compile(r'[^A-Za-z0-9_-]+')


def _reset_common_plot_options(options):
    """Reset persisted .kicad_pcb plot parameters to deterministic production defaults."""
    options.SetPlotFrameRef(False)
    options.SetNegative(False)
    options.SetPlotReference(True)
    options.SetPlotValue(True)
    options.SetPlotFPText(True)
    options.SetPlotPadNumbers(False)
    options.SetFineScaleAdjustX(1.0)
    options.SetFineScaleAdjustY(1.0)
    options.SetWidthAdjust(0)
    options.SetSkipPlotNPTH_Pads(False)
    options.SetCreateGerberJobFile(False)
    options.SetDisableGerberMacros(False)


@contextmanager
def temporary_visible_layers(board, layers):
    """Change only the detached board's in-memory plot bounds, never .kicad_prl."""
    import pcbnew
    previous = pcbnew.LSET(board.GetVisibleLayers())
    visible = pcbnew.LSET()
    for layer in layers:
        visible.AddLayer(layer)
    try:
        board.SetVisibleLayers(visible)
        yield
    finally:
        board.SetVisibleLayers(previous)


def plot_fab_pdf(board, destination, layer, mirror=False):
    """Native inspection PDF on a detached board, without project-file writes."""
    import pcbnew
    with temporary_visible_layers(board, [layer, pcbnew.Edge_Cuts]):
        controller = pcbnew.PLOT_CONTROLLER(board)
        options = controller.GetPlotOptions()
        _reset_common_plot_options(options)
        options.SetOutputDirectory(str(destination.parent))
        options.SetFormat(pcbnew.PLOT_FORMAT_PDF)
        options.SetScale(0)
        options.SetScaleSelection(0)
        options.SetAutoScale(True)
        options.SetMirror(mirror)
        options.SetBlackAndWhite(True)
        options.SetDrillMarksType(2)
        options.SetCrossoutDNPFPsOnFabLayers(True)
        options.SetHideDNPFPsOnFabLayers(False)
        options.SetSketchDNPFPsOnFabLayers(False)
        options.SetSketchPadsOnFabLayers(False)
        options.SetPlotOnAllLayersSequence(pcbnew.LSEQ())
        controller.SetLayer(layer)
        sequence = pcbnew.LSEQ()
        for selected in (layer, pcbnew.Edge_Cuts):
            sequence.push_back(selected)
        try:
            if not controller.OpenPlotfile('inspection', pcbnew.PLOT_FORMAT_PDF):
                raise ExportError('KiCad could not open the Fab PDF.')
            generated = Path(controller.GetPlotFileName())
            if not controller.PlotLayers(sequence):
                raise ExportError('KiCad could not plot the Fab PDF.')
        finally:
            controller.ClosePlot()
        require_file(generated)
        generated.rename(destination)


def layer_names(board):
    names = {}
    for layer in board.GetEnabledLayers().Seq():
        alias = (board.GetLayerName(layer) or '').strip()
        if alias and alias not in names:
            names[alias] = layer
    return names


def _duplicate_aliases(board):
    grouped = {}
    for layer in board.GetEnabledLayers().Seq():
        alias = (board.GetLayerName(layer) or '').strip()
        if alias:
            grouped.setdefault(alias, []).append(layer)
    return {alias: lids for alias, lids in grouped.items() if len(lids) > 1}


def plot_layer_name(board, layer):
    """Return user-edited alias for User.* layers; standard name for standard fabrication layers."""
    import pcbnew
    standard = pcbnew.BOARD.GetStandardLayerName(layer)
    if standard.startswith('User.'):
        alias = (board.GetLayerName(layer) or '').strip()
        if alias:
            return alias
    return standard


def drawing_items(board):
    yield from board.GetDrawings()
    for footprint in board.GetFootprints():
        yield from footprint.GraphicalItems()


def occupied_layers(board):
    """Return all layer IDs containing drawings, zones, footprint zones, visible fields, or pads."""
    layers = {item.GetLayer() for item in drawing_items(board)}
    for zone in board.Zones():
        if zone.GetNumCorners() > 0:
            layers.update(zone.GetLayerSet().Seq())
    for footprint in board.GetFootprints():
        for zone in footprint.Zones():
            if zone.GetNumCorners() > 0:
                layers.update(zone.GetLayerSet().Seq())
        for field in footprint.GetFields():
            if field.IsVisible() and field.GetShownText(True).strip():
                layers.add(field.GetLayer())
        for pad in footprint.Pads():
            layers.update(pad.GetLayerSet().Seq())
    return layers


def _layers_by_alias(board):
    grouped = {}
    for layer in board.GetEnabledLayers().Seq():
        alias = (board.GetLayerName(layer) or '').strip()
        if alias:
            grouped.setdefault(alias, []).append(layer)
    return grouped


def inspect_board_layers(board):
    """Summarize enabled custom/fabrication layers for GUI hints and layer picking."""
    import pcbnew
    enabled = list(board.GetEnabledLayers().Seq())
    standard_default = {
        *board.GetEnabledLayers().CuStack(),
        pcbnew.F_SilkS, pcbnew.B_SilkS, pcbnew.F_Mask, pcbnew.B_Mask,
        pcbnew.F_Paste, pcbnew.B_Paste, pcbnew.Edge_Cuts,
    }
    by_alias = _layers_by_alias(board)
    duplicates = {alias: lids for alias, lids in by_alias.items() if len(lids) > 1}
    occupied = occupied_layers(board)
    drawn = {item.GetLayer() for item in drawing_items(board)}
    auto_fab = [
        fab for fab in AUTO_FAB_LAYERS
        if any(lid in occupied and lid in enabled for lid in by_alias.get(fab, ()))
    ]
    pickable = []
    for lid in enabled:
        if lid in standard_default:
            continue
        std_name = pcbnew.BOARD.GetStandardLayerName(lid)
        display_name = plot_layer_name(board, lid)
        pickable.append((display_name, std_name, lid in occupied))
    return {
        'auto_fab': auto_fab,
        'pickable': pickable,
        'duplicate_aliases': sorted(duplicates),
        'has_fab_edge': any(lid in drawn for lid in by_alias.get('Fab.EdgeCuts', ())),
        'has_fab_vcut': any(lid in drawn for lid in by_alias.get('Fab.VCut', ())),
    }


def manufacturing_layers(board, alternative=False, vcut=False):
    import pcbnew
    names = layer_names(board)
    duplicates = _duplicate_aliases(board)
    for enabled, name in ((alternative, 'Fab.EdgeCuts'), (vcut, 'Fab.VCut')):
        if not enabled:
            continue
        if name in duplicates:
            raise ExportError(f'Multiple enabled layers share the alias: {name}')
        if name not in names:
            raise ExportError(f'Enabled custom layer not found: {name}')
        if not any(item.GetLayer() == names[name] for item in drawing_items(board)):
            raise ExportError(f'Enabled custom layer is empty: {name}')
    layers = [names['Fab.EdgeCuts'] if alternative else pcbnew.Edge_Cuts]
    if vcut:
        layers.append(names['Fab.VCut'])
    return layers


def _step_model_exists(path):
    if path.suffix.lower() not in ('.wrl', '.vrml'):
        return path.is_file()
    step_exts = {'.step', '.stp', '.igs', '.iges'}
    if any(path.with_suffix(ext).is_file() for ext in ('.step', '.stp', '.igs', '.iges',
                                                       '.STEP', '.STP', '.IGS', '.IGES')):
        return True
    parent = path.parent
    if parent.is_dir():
        stem = path.stem
        try:
            for entry in parent.iterdir():
                if entry.stem == stem and entry.suffix.lower() in step_exts and entry.is_file():
                    return True
        except OSError:
            pass
    return False


def check_models(board, project, warn=print):
    import pcbnew
    for fp in board.GetFootprints():
        # Both STEP presets exclude DNP and unspecified footprint types.
        if fp.IsDNP() or not fp.GetAttributes() & (pcbnew.FP_SMD | pcbnew.FP_THROUGH_HOLE):
            continue
        # SWIG vector iteration yields model copies; indexed access is mutable.
        for index in range(len(fp.Models())):
            model = fp.Models()[index]
            if hasattr(model, 'm_Show') and not model.m_Show:
                continue
            original = model.m_Filename
            if not original or original.startswith('kicad-embed://'):
                continue
            path = project.expand_path(original)
            if not _step_model_exists(path):
                warn(f'{fp.GetReference()}: STEP-compatible 3D model not found: {original}')


def board_content(board, heartbeat=None):
    """Compare native serializations in memory; KiCad's zone order can vary."""
    import pcbnew
    formatter = pcbnew.STRING_FORMATTER()
    pcbnew.PCB_IO_KICAD_SEXPR().FormatBoardToFormatter(formatter, board)
    return sorted(hashlib.sha256(section.encode('utf-8')).digest()
                  for _, section in top_level_sections(formatter.GetString(), heartbeat))


def _inject_project_properties(board, project):
    """Populate project and Git text variables on a detached board for native plotting and BOM."""
    props = board.GetProperties()
    commit = getattr(project, 'commit', '') or ''
    builtins = {
        'PROJECTNAME': project.name,
        'KIPRJMOD': str(project.file.parent),
        'VCSHASH': commit or 'no hash',
        'VCSSHORTHASH': commit[:8] or 'no hash',
    }
    for key, val in builtins.items():
        props[key] = str(val)
    text_vars = project.data.get('text_variables') if isinstance(getattr(project, 'data', None), dict) else None
    if isinstance(text_vars, dict):
        for key, val in text_vars.items():
            key_str = str(key)
            if val is not None and key_str not in props:
                props[key_str] = str(val)


def load_saved_board(project, editor_board=None, *, editor_content=None, log=print, heartbeat=None, sink=None):
    """Load a genuinely detached saved board and reject unsaved/stale editor contents."""
    import pcbnew
    # Always read directly from disk via PCB_IO_KICAD_SEXPR().LoadBoard so we
    # never receive or mutate the live open PCB Editor board instance.
    disk_board = prepare(
        'Loading saved PCB',
        lambda: pcbnew.PCB_IO_KICAD_SEXPR().LoadBoard(str(project.board), None),
        log, heartbeat, sink=sink,
    )
    if not disk_board:
        raise ExportError(f'Cannot load board: {project.board}')
    if not disk_board.GetFileName():
        disk_board.SetFileName(str(project.board))
    if editor_board is not None:
        if editor_content is None:
            editor_content = prepare('Reading editor PCB content',
                                     lambda: board_content(editor_board, heartbeat),
                                     log, heartbeat, sink=sink)
        saved_content = prepare('Comparing saved PCB content',
                                lambda: board_content(disk_board, heartbeat),
                                log, heartbeat, sink=sink)
        if editor_content != saved_content:
            raise ExportError('The PCB editor differs from the saved PCB. '
                              'Save your changes or reload an externally updated PCB before exporting.')
    raw_revision = disk_board.GetTitleBlock().GetRevision().strip()
    if raw_revision != project.pcb_revision and '${' not in raw_revision:
        raise ExportError('Save the PCB Revision and reopen Export-Toolkit before exporting.')
    # Inject project text_variables, PROJECTNAME, KIPRJMOD, and VCSHASH AFTER
    # FormatBoardToFormatter content comparison (which serializes GetProperties).
    _inject_project_properties(disk_board, project)
    return disk_board


def _gerber_suffix(board, layer):
    import pcbnew
    name = plot_layer_name(board, layer)
    suffix = _SAFE_SUFFIX.sub('_', name).strip('_')
    if not suffix:
        suffix = _SAFE_SUFFIX.sub('_', pcbnew.BOARD.GetStandardLayerName(layer)).strip('_')
    return name, suffix


def plot_gerbers(board, directory, layers, outline, heartbeat=None):
    """Plot Gerbers using KiCad; select the outline without editing the PCB."""
    import pcbnew

    # Detect colliding sanitized layer names before plotting to prevent silent overwrites.
    planned_names = {}
    for layer in layers:
        name, suffix = _gerber_suffix(board, layer)
        standard = pcbnew.BOARD.GetStandardLayerName(layer)
        # Protel extensions distinguish standard layers; User.* layers all share .gbr.
        collision_key = ('user', suffix.casefold()) if standard.startswith('User.') else ('std', layer)
        if collision_key in planned_names:
            prev_layer, prev_name = planned_names[collision_key]
            raise ExportError(
                f'Colliding Gerber output name {suffix!r} for layers '
                f'{prev_name!r} ({pcbnew.BOARD.GetStandardLayerName(prev_layer)}) and '
                f'{name!r} ({standard}). Rename one of the custom layers.')
        planned_names[collision_key] = (layer, name)

    controller = pcbnew.PLOT_CONTROLLER(board)
    options = controller.GetPlotOptions()
    _reset_common_plot_options(options)
    options.SetOutputDirectory(str(directory))
    options.SetAutoScale(False)
    options.SetScale(1)
    options.SetMirror(False)
    options.SetUseGerberProtelExtensions(True)
    options.SetUseGerberX2format(False)
    options.SetIncludeGerberNetlistInfo(False)
    options.SetUseAuxOrigin(True)
    options.SetSubtractMaskFromSilk(True)
    options.SetGerberPrecision(6)
    options.SetDrillMarksType(0)
    options.SetPlotOnAllLayersSequence(pcbnew.LSEQ())
    files = {}
    seen_paths = {}
    try:
        for layer in layers:
            if heartbeat:
                heartbeat()
            controller.SetLayer(layer)
            name, suffix = _gerber_suffix(board, layer)
            if not controller.OpenPlotfile(suffix, pcbnew.PLOT_FORMAT_GERBER, name):
                raise ExportError(f'KiCad could not open the {name} Gerber.')
            target_path = Path(controller.GetPlotFileName())
            if target_path in seen_paths:
                raise ExportError(
                    f'Colliding Gerber file {target_path.name} for layers '
                    f'{seen_paths[target_path]!r} and {name!r}.')
            seen_paths[target_path] = name
            sequence = pcbnew.LSEQ()
            for selected in outline if layer == pcbnew.Edge_Cuts else [layer]:
                sequence.push_back(selected)
            if not controller.PlotLayers(sequence):
                raise ExportError(f'KiCad could not plot the {name} Gerber.')
            files[layer] = target_path
            controller.ClosePlot()
    finally:
        controller.ClosePlot()
    for path in files.values():
        require_file(path)
    return files


@contextmanager
def temporary_outline(board, outline):
    """Native drill maps/job metadata need the selected outline as Edge.Cuts.

    Change only layer assignments in the loaded board, then restore them. This
    board is never saved and the project files remain at their original paths.
    """
    import pcbnew
    changed = []
    try:
        for item in drawing_items(board):
            layer = item.GetLayer()
            target = layer
            if layer == pcbnew.Edge_Cuts and layer not in outline:
                target = pcbnew.Dwgs_User
            elif layer in outline:
                target = pcbnew.Edge_Cuts
            if target != layer:
                changed.append((item, layer))
                item.SetLayer(target)
        yield
    finally:
        for item, layer in reversed(changed):
            item.SetLayer(layer)


def write_drills_and_job(board, directory, outline, gerbers):
    """Write native PTH/NPTH drills, Gerber drill maps and Gerber job metadata."""
    import pcbnew
    with temporary_outline(board, outline):
        writer = pcbnew.EXCELLON_WRITER(board)
        writer.SetOptions(False, False, board.GetDesignSettings().GetAuxOrigin(), False)
        writer.SetFormat(True)
        writer.SetRouteModeForOvalHoles(True)
        writer.SetMapFileFormat(pcbnew.PLOT_FORMAT_GERBER)
        if not writer.CreateDrillandMapFilesSet(str(directory), True, True):
            raise ExportError('KiCad could not write drill files and maps.')
    # Compute Gerber job board dimensions from perimeter outline only (excluding V-Cut guides).
    perimeter = outline[:1] if outline else [pcbnew.Edge_Cuts]
    with temporary_outline(board, perimeter):
        job = pcbnew.GERBER_JOBFILE_WRITER(board)
        for layer, path in gerbers.items():
            job.AddGbrFile(layer, path.name)
        destination = directory / (Path(board.GetFileName()).stem + '-job.gbrjob')
        if not job.CreateJobFile(str(destination)):
            raise ExportError('KiCad could not write the Gerber job file.')
        require_file(destination)
