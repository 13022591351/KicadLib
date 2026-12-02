"""Individual native exports and the shared release naming/STEP conventions."""
from dataclasses import dataclass, field
from pathlib import Path
import shutil
from typing import Callable, Optional

from .approval import write_approval_tables
from .boards import (
    AUTO_FAB_LAYERS, _duplicate_aliases, layer_names, occupied_layers,
    plot_fab_pdf, plot_gerbers, write_drills_and_job,
)
from .config import DEFAULTS, pcba_enabled
from .errors import ExportError
from .fs_utils import require_file
from .native import Native, archive, merge_pdfs, pdf_info
from .pdf_fonts import deduplicate_pdf_fonts
from .pdf_outlines import outline_pdf_text
from .pdf_paths import reuse_pdf_paths
from .project import Project
from .tables import adapt_tables, build_bom_pos_rows
from .viewer2 import export_step_via_viewer2
from .worksheets import document_worksheet, numbered_worksheet, prepare_worksheet

OUTPUT_NAMES = {
    'pcb_package': ('PCB', 'pcb_revision', '7z'),
    'smt_package': ('SMT', 'sch_revision', '7z'),
    'approval_package': ('Approval', 'sch_revision', '7z'),
    'pcb_pdf': ('PCB', 'pcb_revision', 'pdf'),
    'pcba_pdf': ('PCBA', 'sch_revision', 'pdf'),
    'schematic_pdf': ('SCH', 'sch_revision', 'pdf'),
    'fab_front': ('FFab', 'sch_revision', 'pdf'),
    'fab_back': ('BFab', 'sch_revision', 'pdf'),
    'step_lite': ('CAD-lite', 'sch_revision', 'step'),
    'step_full': ('CAD-full', 'sch_revision', 'step'),
    'bom': ('BOM', 'sch_revision', 'xls'),
    'pos': ('POS', 'sch_revision', 'xls'),
    'net': ('NET', 'pcb_revision', 'ipc'),
}
STEP_COMMON = ('--force', '--no-dnp', '--no-unspecified', '--subst-models',
               '--drill-origin', '--min-distance', '0.001mm')
STEP_FULL = ('--include-tracks', '--include-pads', '--include-zones', '--include-inner-copper',
             '--cut-vias-in-body', '--include-silkscreen', '--include-soldermask')


def output_name(project, kind):
    label, revision, extension = OUTPUT_NAMES[kind]
    return f'{project.name}-{label}-{getattr(project, revision)}.{extension}'


def planned_output_names(project, options):
    """Return ordered list of top-level deliverable filenames for the selected options."""
    selected = []
    for kind in ('pcb_package', 'smt_package', 'approval_package', 'pcb_pdf'):
        if options.get(kind):
            selected.append(output_name(project, kind))
    if pcba_enabled(options):
        selected.append(output_name(project, 'pcba_pdf'))
    for kind in ('schematic_pdf', 'step_lite', 'step_full'):
        if options.get(kind):
            selected.append(output_name(project, kind))
    if selected:
        selected.append('RELEASE_NOTES.md')
    return selected


@dataclass
class ExportJobs:
    """The shared inputs for a single export run; no project files are copied."""
    project: Project
    options: dict
    board: object
    native: Native
    work: Path
    release: Path
    sevenzip: str
    log: Callable
    warn_mpn: Callable
    heartbeat: Optional[Callable] = None
    viewer2_ctx: Optional[tuple] = None
    warn: Optional[Callable] = None
    _bom_pos_rows: Optional[tuple] = field(default=None, init=False, repr=False)
    _missing_mpns: list = field(default_factory=list, init=False, repr=False)

    def path(self, kind, directory=None):
        return (self.release if directory is None else directory) / output_name(self.project, kind)

    def pack(self, source, kind):
        archive(self.sevenzip, source, self.path(kind), self.log, heartbeat=self.heartbeat)

    def _record_missing_mpn(self, message):
        self._missing_mpns.append(message)
        self.warn_mpn(message)

    def _raise_if_strict_mpn(self):
        if self.options.get('strict') and self._missing_mpns:
            raise ExportError('\n'.join(self._missing_mpns))

    def _export_native_pos(self):
        raw_pos = self.work / 'native-pos.csv'
        if not raw_pos.is_file():
            self.native.run(['pcb', 'export', 'pos'], [
                '--output', raw_pos, '--side', 'both', '--format', 'csv', '--units', 'mm',
                '--use-drill-file-origin', '--exclude-dnp', self.project.board])
        return raw_pos

    def _ensure_bom_pos_rows(self):
        if self._bom_pos_rows is None:
            self._missing_mpns.clear()
            raw_pos = self._export_native_pos()
            self._bom_pos_rows = build_bom_pos_rows(self.board, raw_pos, self._record_missing_mpn)
        return self._bom_pos_rows

    def optimize_pdf(self, path, *, schematic=False):
        if self.options.get('pdf_text_outlines', DEFAULTS['pdf_text_outlines']):
            outline_pdf_text(path, self.log, heartbeat=self.heartbeat)
            if schematic:
                reuse_pdf_paths(path, self.log, heartbeat=self.heartbeat)
        else:
            deduplicate_pdf_fonts(path, self.log, heartbeat=self.heartbeat)

    def export_pcb_package(self, outline):
        directory = self.work / 'fabrication'
        directory.mkdir()
        layers = gerber_layers(self.board, self.options)
        self.log('KiCad: plotting Gerbers, drills, drill maps and Gerber job.')
        gerbers = plot_gerbers(self.board, directory, layers, outline, self.heartbeat)
        write_drills_and_job(self.board, directory, outline, gerbers)
        netlist = self.path('net', directory)
        self.native.run(['pcb', 'export', 'ipcd356'], ['--output', netlist, self.project.board])
        require_file(netlist)
        self.pack(directory, 'pcb_package')

    def export_smt_package(self):
        directory = self.work / 'assembly'
        directory.mkdir()
        self._missing_mpns.clear()
        raw_pos = self._export_native_pos()
        self._bom_pos_rows = adapt_tables(
            self.board, raw_pos, self.path('bom', directory), self.path('pos', directory),
            self._record_missing_mpn,
        )
        self._raise_if_strict_mpn()
        if self.options.get('fab_pdf'):
            self.export_fab_pdfs(directory)
        self.pack(directory, 'smt_package')

    def export_approval_package(self, outline):
        directory = self.work / 'approval'
        directory.mkdir()

        bom_rows, pos_rows = self._ensure_bom_pos_rows()
        self._raise_if_strict_mpn()

        pcb_dst = self.path('pcb_pdf', directory)
        pcb_src = self.path('pcb_pdf')
        if pcb_src.is_file():
            shutil.copy2(pcb_src, pcb_dst)
        else:
            self.export_pcb_pdf(outline, destination=pcb_dst)

        sch_dst = self.path('schematic_pdf', directory)
        sch_src = self.path('schematic_pdf')
        if sch_src.is_file():
            shutil.copy2(sch_src, sch_dst)
        else:
            self.export_schematic_pdf(destination=sch_dst)

        pcba_dst = self.path('pcba_pdf', directory)
        pcba_src = self.path('pcba_pdf')
        if pcba_src.is_file():
            shutil.copy2(pcba_src, pcba_dst)
        elif self.options.get('pcba_comment', '').strip():
            self.export_pcba_pdf(destination=pcba_dst)
        else:
            notify = self.warn or (lambda msg: self.log('WARNING: ' + msg))
            notify('Approval package: PCBA PDF omitted because Comment 1 (pcba_comment) is blank.')

        write_approval_tables(
            bom_rows, pos_rows,
            self.path('bom', directory), self.path('pos', directory),
            self.project,
        )
        self.pack(directory, 'approval_package')

    def export_fab_pdfs(self, directory):
        import pcbnew
        for kind, layer, mirror in [('fab_front', pcbnew.F_Fab, False), ('fab_back', pcbnew.B_Fab, True)]:
            if self.heartbeat:
                self.heartbeat()
            self.log('KiCad: plotting ' + kind + ' PDF (in-memory visibility).')
            plot_fab_pdf(self.board, self.path(kind, directory), layer, mirror)
            self.optimize_pdf(self.path(kind, directory))

    def export_pcb_pdf(self, outline, *, destination=None):
        import pcbnew
        from .drill_maps import native_maps, map_board, save_map_board
        destination = self.path('pcb_pdf') if destination is None else Path(destination)
        enabled_set = set(self.board.GetEnabledLayers().Seq())
        layers = [pcbnew.BOARD.GetStandardLayerName(i) for i in self.board.GetEnabledLayers().CuStack()]
        for layer_id in (pcbnew.F_SilkS, pcbnew.B_SilkS, pcbnew.F_Paste, pcbnew.B_Paste,
                         pcbnew.F_Mask, pcbnew.B_Mask, pcbnew.F_Fab, pcbnew.B_Fab):
            if layer_id in enabled_set:
                layers.append(pcbnew.BOARD.GetStandardLayerName(layer_id))
        self.log('KiCad: generating drill map drawings for the PCB document.')
        maps = native_maps(self.board, self.work / 'drill-maps', outline)
        worksheet = document_worksheet(self.project, self.work, self.native.executable,
                                       heartbeat=self.heartbeat)
        total = len(layers) + len(maps)
        layer_pdf = self.work / 'pcb-layers.pdf'
        self.native.pdf(self.project.board, layer_pdf, layers,
                        worksheet=numbered_worksheet(worksheet, self.work, total),
                        common_layers=[pcbnew.BOARD.GetStandardLayerName(i) for i in outline])
        count = pdf_info(layer_pdf, kind='PCB PDF', heartbeat=self.heartbeat)
        if count != len(layers):
            raise ExportError(f'Expected {len(layers)} PCB layer pages; KiCad produced {count}.')
        pages = [layer_pdf]
        for page, (label, dxf) in enumerate(maps, len(layers) + 1):
            drawing = map_board(self.board, dxf, label)
            document = save_map_board(drawing, self.project, self.work / f'drill-page-{page}')
            pdf = document.parent / 'drill.pdf'
            self.log(f'KiCad: drill map {label}, sheet {page}/{total}, scale 1:1, original PCB coordinates.')
            self.native.pdf(document, pdf, ['User.1'], common_layers=[],
                            worksheet=numbered_worksheet(worksheet, self.work, total, page))
            if pdf_info(pdf, kind='PCB PDF', heartbeat=self.heartbeat) != 1:
                raise ExportError(f'Expected one PDF page for the {label} drill map.')
            pages.append(pdf)
        merge_pdfs(pages, destination, kind='PCB PDF', heartbeat=self.heartbeat)
        if pdf_info(destination, kind='PCB PDF', heartbeat=self.heartbeat) != total:
            raise ExportError('Assembled PCB PDF page count does not match the drawing sheets.')
        self.optimize_pdf(destination)
        self.log(f'PCB PDF assembled: {total} sheets with matching drawing sheets and continuous numbering.')

    def export_schematic_pdf(self, *, destination=None):
        destination = self.path('schematic_pdf') if destination is None else Path(destination)
        args = ['--output', destination, '--no-background-color']
        worksheet = prepare_worksheet(self.project, 'sch', self.work, heartbeat=self.heartbeat)
        if worksheet:
            args += ['--drawing-sheet', worksheet]
        self.native.run(['sch', 'export', 'pdf'], [*args, *self.native.definitions(), self.project.schematic])
        require_file(destination)
        self.optimize_pdf(destination, schematic=True)

    def export_pcba_pdf(self, *, destination=None):
        """Two composite pages, with export-only SCH Revision and Comment 1."""
        directory = self.work / 'pcba'
        directory.mkdir(exist_ok=True)
        worksheet = document_worksheet(self.project, directory, self.native.executable,
                                       heartbeat=self.heartbeat)
        pages = []
        for number, side in enumerate(('F', 'B'), start=1):
            pdf = directory / f'{side}.pdf'
            self.log(f'KiCad: PCBA {side} page {number}/2, scale 1:1, original PCB coordinates.')
            # KiCad labels a composite plot using its first layer. Keep Fab
            # first for the drawing-sheet layer identity; retain silk overlay.
            self.native.pdf(self.project.board, pdf,
                            [f'{side}.Fab', f'{side}.SilkS', 'Edge.Cuts', 'Dwgs.User'],
                            common_layers=[], single_page=True,
                            worksheet=numbered_worksheet(worksheet, directory, 2, number,
                                                         comment1=self.options['pcba_comment'],
                                                         revision=self.project.sch_revision))
            if pdf_info(pdf, kind='PCBA PDF', heartbeat=self.heartbeat) != 1:
                raise ExportError(f'Expected one composite PCBA {side} page.')
            pages.append(pdf)
        destination = self.path('pcba_pdf') if destination is None else Path(destination)
        merge_pdfs(pages, destination, kind='PCBA PDF', heartbeat=self.heartbeat)
        if pdf_info(destination, kind='PCBA PDF', heartbeat=self.heartbeat) != 2:
            raise ExportError('Expected exactly two PCBA PDF pages.')
        self.optimize_pdf(destination)
        self.log('PCBA PDF assembled: 2 framed, black-and-white sheets at 1:1.')

    def export_step(self, kind):
        destination = self.path('step_' + kind)
        if self.options.get('step_use_viewer2'):
            project_vars = dict(getattr(self.project, 'variables', None) or {})
            text_vars = (self.project.data.get('text_variables')
                         if isinstance(getattr(self.project, 'data', None), dict) else None)
            if isinstance(text_vars, dict):
                for key, val in text_vars.items():
                    if val is not None:
                        project_vars[str(key)] = str(val)
            if getattr(self.project, 'file', None) is not None:
                project_vars['KIPRJMOD'] = str(self.project.file.parent)
            raw_timeout = getattr(self.native, 'step_timeout', 1800)
            step_timeout = raw_timeout if isinstance(raw_timeout, (int, float)) else 1800
            export_step_via_viewer2(
                self.project.board, destination, kind,
                project_vars=project_vars,
                prechecked=self.viewer2_ctx,
                log=self.log, heartbeat=self.heartbeat,
                timeout=step_timeout,
            )
            return
        args = ['--output', destination, *STEP_COMMON]
        if kind == 'full':
            args += STEP_FULL
        self.native.run(['pcb', 'export', 'step'], [*args, self.project.board])
        require_file(destination)


KICAD_LAYER_ALIASES = {
    'Dwgs.User': 'User.Drawings',
    'Cmts.User': 'User.Comments',
    'Eco1.User': 'User.Eco1',
    'Eco2.User': 'User.Eco2',
    'F.SilkS': 'F.Silkscreen',
    'B.SilkS': 'B.Silkscreen',
    'F.CrtYd': 'F.Courtyard',
    'B.CrtYd': 'B.Courtyard',
    'F.Adhes': 'F.Adhesive',
    'B.Adhes': 'B.Adhesive',
}


def gerber_layers(board, options):
    import pcbnew
    enabled = list(board.GetEnabledLayers().Seq())
    standard = [*board.GetEnabledLayers().CuStack(), pcbnew.F_SilkS, pcbnew.B_SilkS,
                pcbnew.F_Mask, pcbnew.B_Mask, pcbnew.F_Paste, pcbnew.B_Paste, pcbnew.Edge_Cuts]
    all_active = bool(options.get('all_active_layers'))
    layers = list(enabled) if all_active else [i for i in standard if i in enabled]
    custom = layer_names(board)
    duplicates = _duplicate_aliases(board)
    # Automatically include non-empty Cavity / Stiffener fabrication layers (drawings, zones, pads, fields)
    non_empty_layers = occupied_layers(board)
    for fab_layer in AUTO_FAB_LAYERS:
        if fab_layer in duplicates:
            raise ExportError(f'Multiple enabled layers share the alias: {fab_layer}')
        lid = custom.get(fab_layer)
        if lid is not None and lid in enabled and lid in non_empty_layers and lid not in layers:
            layers.append(lid)
    if all_active:
        return list(dict.fromkeys(layers))
    for name in options.get('extra_layers', '').split(','):
        name = name.strip()
        if not name:
            continue
        canonical = KICAD_LAYER_ALIASES.get(name, name)
        if name in duplicates or canonical in duplicates:
            raise ExportError(f'Multiple enabled layers share the alias: {name}')
        match = custom.get(name)
        if match is None and canonical != name:
            match = custom.get(canonical)
        if match is None:
            match = next((i for i in enabled if pcbnew.BOARD.GetStandardLayerName(i) in (name, canonical)), None)
        if match is None:
            for probe in (name, canonical):
                candidate = board.GetLayerID(probe)
                if candidate != pcbnew.UNDEFINED_LAYER and candidate in enabled:
                    match = candidate
                    break
        if match is None:
            raise ExportError(f'Additional layer not found: {name}')
        if match not in layers:
            layers.append(match)
    return list(dict.fromkeys(layers))
