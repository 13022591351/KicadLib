"""GUI/CLI shared production workflow. All design exporters belong to KiCad."""
import math

from .boards import check_models, load_saved_board, manufacturing_layers
from .config import (
    ExportOptions, VERSION, has_outputs, load_last_check, pcba_enabled, planned_export_steps,
)
from .dependencies import check_dependencies
from .errors import ExportError
from .exports import ExportJobs
from .git_status import log_git_diff
from .inputs import InputGuard
from .native import Native, english_environment, pdf_merge_tool
from .pdf_fonts import pdf_font_library
from .pdf_outlines import pdf_outline_library
from .progress import NULL_SINK, prepare
from .publication import previous_release, publish, recover_publication
from .release import load_notes, write_notes
from .viewer2 import check_viewer2_step
from .workspace import project_workspace


def export_project(project, options, notes=None, log=print, board=None, report=None, heartbeat=None,
                   step_timeout=1800, persist=None, editor_content=None, tools=None, sink=None):
    sink = sink or NULL_SINK
    raw_opts = options.to_dict() if isinstance(options, ExportOptions) else options
    if not isinstance(raw_opts, dict):
        raise ExportError('Export options must be a dictionary or ExportOptions.')
    options = ExportOptions.from_dict(raw_opts).to_dict()
    steps = planned_export_steps(options)
    total_steps = len(steps)
    step_index = {key: idx for idx, (key, _) in enumerate(steps, start=1)}

    def advance(step_key, fallback_label):
        idx = step_index.get(step_key)
        label = dict(steps).get(step_key, fallback_label)
        sink.on_stage(label, step=idx, total=total_steps)

    advance('prepare', 'Preparing inputs')
    log('Preparing: Export requested; validating saved inputs.')
    if heartbeat:
        heartbeat()
    if not math.isfinite(step_timeout) or step_timeout <= 0:
        raise ExportError('STEP timeout must be greater than zero seconds.')
    if not has_outputs(options):
        raise ExportError('Select at least one export output.')
    if tools is None:
        tools = check_dependencies(heartbeat=heartbeat, log=log)
    if options['pcb_pdf'] or pcba_enabled(options) or options['approval_package']:
        pdf_merge_tool()
    if (options['pcb_pdf'] or pcba_enabled(options) or options['schematic_pdf']
            or (options['smt_package'] and options['fab_pdf']) or options['approval_package']):
        if options['pdf_text_outlines']:
            pdf_outline_library()
        else:
            pdf_font_library()
    viewer2_ctx = None
    if (options['step_lite'] or options['step_full']) and options['step_use_viewer2']:
        viewer2_ctx = check_viewer2_step(
            project_vars=project.variables, heartbeat=heartbeat, log=log,
        )
    import pcbnew
    output = project.file.parent / 'Export'
    if output.is_symlink() or (output.exists() and not output.is_dir()):
        raise ExportError(f'Export directory must be a directory, not a file or symlink: {output}')
    target = project.release_dir
    if target.is_symlink():
        raise ExportError(f'Release target must not be a symlink: {target}')
    report = report if report is not None else {}
    report.update(schema_version=1, success=False, project=project.name,
                  pcb_revision=project.pcb_revision, schematic_revision=project.sch_revision,
                  plugin_version=VERSION, kicad_version=tools['kicad_version'],
                  git_commit=project.commit, options=dict(options), warnings=[], outputs=[])
    warnings = report['warnings']

    def warn(message):
        warnings.append(message)
        sink.on_warning(message)
        log('WARNING: ' + message)

    missing_mpns = []

    def warn_mpn(message):
        warn(message)
        missing_mpns.append(message)

    def workspace_log(message):
        if message.startswith('WARNING: '):
            warn(message.removeprefix('WARNING: '))
        else:
            log(message)

    with project_workspace(project.file, workspace_log) as work:
        if persist:
            prepare('Saving export preferences', persist, log, heartbeat, sink=sink)
        report['last_check_success_at'] = load_last_check(project.file.parent)
        if not report['last_check_success_at']:
            warn('No successful ERC/DRC check time recorded. Continuing export without running checks.')
        prepare('Recovering interrupted publication',
                lambda: recover_publication(target, workspace_log), log, heartbeat, sink=sink)
        # Fail fast if a previous backup directory could not be cleared, instead
        # of running the entire export only to fail at final publication.
        backup = previous_release(target)
        if backup.exists():
            raise ExportError(f'Cannot replace release while its previous backup remains: {backup}')
        guard = prepare('Fingerprinting source inputs',
                        lambda: InputGuard(project, heartbeat), log, heartbeat, sink=sink)
        # Refresh metadata inside the guarded interval, not from a stale dialog.
        project = prepare('Reading project metadata', lambda: type(project).open(
            project.file, project.board, project.schematic, heartbeat=heartbeat), log, heartbeat, sink=sink)
        if project.release_dir != target:
            raise ExportError('Project revision changed; reopen export and retry.')
        guard.project = project
        prepare('Verifying source inputs', guard.verify, log, heartbeat, sink=sink)
        if notes is None:
            notes = load_notes(project.file.parent)
        report.update(pcb_revision=project.pcb_revision, schematic_revision=project.sch_revision,
                      git_commit=project.commit, step_timeout_seconds=step_timeout)
        release = work / 'release'
        release.mkdir()
        git_entries = prepare('Reading Git changes', lambda: log_git_diff(
            project.file.parent, log, heartbeat=heartbeat), log, heartbeat, sink=sink)
        report['git_diff'] = git_entries
        sink.on_git_diff(git_entries)
        board = load_saved_board(project, board, editor_content=editor_content,
                                 log=log, heartbeat=heartbeat, sink=sink)
        log(f'Export-Toolkit {VERSION}; KiCad {tools["kicad_version"]}')
        log(f'Project: {project.name}; PCB Rev: {project.pcb_revision}; SCH Rev: {project.sch_revision}')
        environment = prepare('Copying private KiCad settings',
                              lambda: english_environment(work / 'kicad-config'), log, heartbeat, sink=sink)
        native = Native(tools['kicad_cli'], project, log,
                        env=environment, heartbeat=heartbeat,
                        step_timeout=step_timeout)
        log('Exporting saved inputs with existing zone fills. No checks, refill or PCB save.')
        if options['step_lite'] or options['step_full']:
            check_models(board, project, warn=warn)
        outline = [pcbnew.Edge_Cuts]
        if options['pcb_package'] or options['pcb_pdf'] or options['approval_package']:
            outline = manufacturing_layers(board, options['alternative_edge'], options['vcut'])
        jobs = ExportJobs(project, options, board, native, work, release, tools['sevenzip'],
                          log, warn_mpn, heartbeat, viewer2_ctx)
        if hasattr(jobs, 'warn'):
            jobs.warn = warn
        if options['pcb_package']:
            advance('pcb_package', 'PCB fabrication package')
            jobs.export_pcb_package(outline)
        if options['smt_package']:
            advance('smt_package', 'SMT package (BOM/POS)')
            jobs.export_smt_package()
            if options['strict'] and missing_mpns:
                raise ExportError('\n'.join(missing_mpns))
        if options['pcb_pdf']:
            advance('pcb_pdf', 'PCB PDF & drill maps')
            jobs.export_pcb_pdf(outline)
        if pcba_enabled(options):
            advance('pcba_pdf', 'PCBA PDF')
            jobs.export_pcba_pdf()
        if options['schematic_pdf']:
            advance('schematic_pdf', 'Schematic PDF')
            jobs.export_schematic_pdf()
        if options['approval_package']:
            advance('approval_package', 'Approval review package')
            jobs.export_approval_package(outline)
            if options['strict'] and missing_mpns:
                raise ExportError('\n'.join(missing_mpns))
        for kind in ('lite', 'full'):
            if options['step_' + kind]:
                advance('step_' + kind, f'STEP {kind}')
                jobs.export_step(kind)
        advance('publish', 'Publishing release')
        outputs = write_notes(
            release, project, notes, VERSION, tools['kicad_version'],
            report['last_check_success_at'], heartbeat=heartbeat,
        )
        prepare('Verifying source inputs after export', guard.verify, log, heartbeat, sink=sink)
        log('All selected exports completed. Publishing the complete release.')
        if heartbeat:
            heartbeat()
        publish(release, target, workspace_log)
        report.update(success=True, release_directory=str(target), outputs=outputs)
        log(f'Published: {target}')
        return target


__all__ = ['export_project']
