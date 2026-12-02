"""Project-local options, typed defaults and presets shared by GUI and CLI."""
from dataclasses import asdict, dataclass, fields
import json
from pathlib import Path

from .errors import ExportError
from .fs_utils import atomic_write_text

VERSION = '0.2.0'
OPTIONS_FILE = 'export-toolkit-options.json'
LAST_CHECK_SUCCESS = 'last_check_success_at'


@dataclass
class ExportOptions:
    pcb_package: bool = True
    smt_package: bool = True
    approval_package: bool = False
    schematic_pdf: bool = True
    pcb_pdf: bool = True
    pcba_pdf: bool = False
    pcba_comment: str = ''
    fab_pdf: bool = True
    step_lite: bool = False
    step_full: bool = False
    step_use_viewer2: bool = False
    alternative_edge: bool = False
    vcut: bool = False
    all_active_layers: bool = False
    extra_layers: str = ''
    pdf_text_outlines: bool = True
    font_name: str = 'Sarasa Fixed SC'
    font_replace_all: bool = False
    strict: bool = False
    open_output: bool = True

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, data):
        defaults = cls().to_dict()
        values = defaults.copy()
        for key, default in defaults.items():
            if key in data:
                if type(data[key]) is not type(default):
                    raise ExportError(f'Invalid option type: {key}')
                values[key] = data[key]
        return cls(**values)


DEFAULTS = ExportOptions().to_dict()
OUTPUT_OPTIONS = ('pcb_package', 'smt_package', 'approval_package', 'schematic_pdf',
                  'pcb_pdf', 'pcba_pdf', 'step_lite', 'step_full')

# Single source of truth for GUI tooltips and CLI option help text.
OPTION_HELP = {
    'pcb_package': 'Gerbers, Excellon drills, drill maps, Gerber job and IPC-D-356 netlist (.7z).',
    'smt_package': 'Grouped BOM (.xls), POS (.xls) and optional F.Fab/B.Fab inspection PDFs (.7z).',
    'approval_package': (
        'Sign-off archive (.7z) with PCB/SCH PDFs, PCBA PDF (when Comment 1 is filled) '
        'and A4 print-formatted BOM/POS (.xls).'
    ),
    'schematic_pdf': 'All schematic pages with drawing sheets, original colors and transparent background.',
    'pcb_pdf': 'Black-and-white 1:1 PCB layers plus framed PTH/NPTH drill maps with continuous page numbering.',
    'pcba_pdf': 'Two framed 1:1 composite pages (F.Fab+F.SilkS, B.Fab+B.SilkS); requires nonblank Comment 1.',
    'pcba_comment': 'Replaces ${COMMENT1} in the PCBA PDF drawing sheet (required to include PCBA PDF standalone or inside Approval).',
    'fab_pdf': 'F.Fab and mirrored B.Fab inspection PDFs (auto-scaled, no drawing sheet) inside SMT archive.',
    'step_lite': '3D STEP model with board body and populated components.',
    'step_full': '3D STEP model with board, components, copper, via holes, silkscreen and solder mask.',
    'step_use_viewer2': (
        'Export STEP via sibling 3D-Viewer2 plugin (inherits --no-dnp, --no-unspecified and '
        '--drill-origin, plus Rigid-Flex bends, cavities, stiffeners and external STEP models '
        'from viewer2-config.json; Full adds copper pads, traces and pours).'
    ),
    'alternative_edge': 'Replace Edge.Cuts with Fab.EdgeCuts for Gerbers, drill maps and PCB PDF.',
    'vcut': 'Overlay Fab.VCut on Gerbers, drill maps and PCB PDF (excluded from Gerber job size).',
    'all_active_layers': 'Plot every enabled board layer into the Gerber archive.',
    'extra_layers': 'Comma-separated additional Gerber layer names or aliases (e.g. Fab.VCut, User.Drawings).',
    'pdf_text_outlines': 'Convert all PDF text to vector outlines (prefers Ghostscript to preserve dashes and '
                         'RGBA transparency; falls back to PyMuPDF SVG). Removes text copy, bookmarks and links.',
    'font_name': 'Preference for the GUI Board Tools font action only; Export never modifies design fonts.',
    'font_replace_all': 'Preference for the GUI Board Tools font action only; Export never modifies design fonts.',
    'strict': 'Fail export if any populated BOM component is missing an MPN field.',
    'open_output': 'Open the published release folder in the system file manager after a GUI export.',
}

# One-click deliverable presets following the hardware release hierarchy:
#   PCB      -> bare-board fabrication (Gerbers/drills + PCB PDF)
#   SMT      -> pick-and-place assembly (BOM/POS .xls + Fab PDFs)
#   PCBA     -> PCB + SMT (+ PCBA PDF when Comment 1 is filled)
#   SCH      -> schematic PDF only
#   Approval -> sign-off review archive (PCB/SCH/PCBA PDFs + A4 print BOM/POS .xls)
#   CAD      -> 3D STEP models (both Lite & Full) for mechanical/enclosure handoff
#   Full     -> PCBA + Schematic PDF + Approval + 3D STEP (Lite & Full)
PRESETS = (
    ('pcb', 'PCB',
     'Bare-board fabrication: PCB package (.7z) and PCB PDF with drill maps.',
     {'pcb_package': True, 'pcb_pdf': True,
      'smt_package': False, 'fab_pdf': False, 'pcba_pdf': False,
      'schematic_pdf': False, 'approval_package': False, 'step_lite': False, 'step_full': False}),
    ('smt', 'SMT',
     'SMT assembly data: BOM (.xls), POS (.xls) and F.Fab/B.Fab helper PDFs.',
     {'pcb_package': False, 'pcb_pdf': False,
      'smt_package': True, 'fab_pdf': True, 'pcba_pdf': False,
      'schematic_pdf': False, 'approval_package': False, 'step_lite': False, 'step_full': False}),
    ('pcba', 'PCBA',
     'PCB + SMT complete manufacturing set (includes PCBA PDF when Comment 1 is filled).',
     {'pcb_package': True, 'pcb_pdf': True,
      'smt_package': True, 'fab_pdf': True, 'pcba_pdf': True,
      'schematic_pdf': False, 'approval_package': False, 'step_lite': False, 'step_full': False}),
    ('sch', 'SCH',
     'Schematic PDF only (all sheets with drawing frames).',
     {'pcb_package': False, 'pcb_pdf': False,
      'smt_package': False, 'fab_pdf': False, 'pcba_pdf': False,
      'schematic_pdf': True, 'approval_package': False, 'step_lite': False, 'step_full': False}),
    ('approval', 'Approval',
     'Sign-off review package (.7z): PCB/SCH/PCBA PDFs and A4 print-formatted BOM/POS (.xls).',
     {'pcb_package': False, 'pcb_pdf': False,
      'smt_package': False, 'fab_pdf': False, 'pcba_pdf': False,
      'schematic_pdf': False, 'approval_package': True, 'step_lite': False, 'step_full': False}),
    ('cad', 'CAD',
     '3D CAD handoff: both STEP Lite and STEP Full models (native or via 3D-Viewer2).',
     {'pcb_package': False, 'pcb_pdf': False,
      'smt_package': False, 'fab_pdf': False, 'pcba_pdf': False,
      'schematic_pdf': False, 'approval_package': False, 'step_lite': True, 'step_full': True}),
    ('full', 'Full',
     'Full release archive: PCBA + Schematic PDF + Approval + 3D STEP (Lite & Full).',
     {'pcb_package': True, 'pcb_pdf': True,
      'smt_package': True, 'fab_pdf': True, 'pcba_pdf': True,
      'schematic_pdf': True, 'approval_package': True, 'step_lite': True, 'step_full': True}),
)


def _as_mapping(options):
    return options.to_dict() if isinstance(options, ExportOptions) else options


def pcba_enabled(options):
    opts = _as_mapping(options)
    return bool(opts.get('pcba_pdf', False) and opts.get('pcba_comment', '').strip())


def has_outputs(options):
    opts = _as_mapping(options)
    return any(opts[key] for key in OUTPUT_OPTIONS if key != 'pcba_pdf') or pcba_enabled(opts)


def planned_export_steps(options):
    """Return ordered (step_key, display_label) tuples for deterministic progress reporting."""
    opts = _as_mapping(options)
    steps = [('prepare', 'Preparing inputs')]
    if opts.get('pcb_package'):
        steps.append(('pcb_package', 'PCB fabrication package'))
    if opts.get('smt_package'):
        steps.append(('smt_package', 'SMT package (BOM/POS)'))
    if opts.get('pcb_pdf'):
        steps.append(('pcb_pdf', 'PCB PDF & drill maps'))
    if pcba_enabled(opts):
        steps.append(('pcba_pdf', 'PCBA PDF'))
    if opts.get('schematic_pdf'):
        steps.append(('schematic_pdf', 'Schematic PDF'))
    if opts.get('approval_package'):
        steps.append(('approval_package', 'Approval review package'))
    if opts.get('step_lite'):
        steps.append(('step_lite', 'STEP lite'))
    if opts.get('step_full'):
        steps.append(('step_full', 'STEP full'))
    steps.append(('publish', 'Publishing release'))
    return steps


def load_options(directory, path=None, *, require_exists=False):
    path = Path(path).expanduser() if path else Path(directory) / OPTIONS_FILE
    if not path.exists():
        if require_exists:
            raise ExportError(f'Options file not found: {path}')
        return DEFAULTS.copy()
    try:
        stored = json.loads(path.read_text(encoding='utf-8-sig'))
    except (ValueError, OSError) as exc:
        raise ExportError(f'Cannot read options {path}: {exc}') from exc
    if not isinstance(stored, dict):
        raise ExportError(f'Options must be a JSON object: {path}')
    return ExportOptions.from_dict(stored).to_dict()


def load_last_check(directory, path=None):
    path = Path(path).expanduser() if path else Path(directory) / OPTIONS_FILE
    try:
        data = json.loads(path.read_text(encoding='utf-8-sig'))
        value = data.get(LAST_CHECK_SUCCESS) if isinstance(data, dict) else None
        return value if isinstance(value, str) and value else None
    except (OSError, ValueError):
        return None


def last_check_label(value):
    return 'Last successful ERC/DRC: ' + (value or 'Not recorded')


def save_options(directory, options, path=None, *, last_check_success_at=None):
    """Preserve history by default; an explicit empty string clears it."""
    path = Path(path).expanduser() if path else Path(directory) / OPTIONS_FILE
    opts = _as_mapping(options)
    last_check = (load_last_check(directory, path) if last_check_success_at is None
                  else last_check_success_at)
    data = {field.name: opts[field.name] for field in fields(ExportOptions)}
    if last_check:
        data[LAST_CHECK_SUCCESS] = last_check
    payload = json.dumps(data, indent=2, ensure_ascii=False) + '\n'
    atomic_write_text(path, payload, prefix=f'.{path.name}.')
