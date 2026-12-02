"""Read-only native ERC/parity/DRC; persist only the last successful check time."""
import json
import re
from datetime import datetime
from pathlib import Path

from .boards import load_saved_board
from .config import load_options, save_options
from .dependencies import check_dependencies
from .errors import ExportError
from .fs_utils import require_file
from .git_status import log_git_diff
from .inputs import InputGuard
from .native import Native, english_environment
from .progress import NULL_SINK, prepare
from .workspace import project_workspace


def now():
    return datetime.now().astimezone().isoformat(timespec='seconds')


def report_issues(data, kind):
    if not isinstance(data, dict):
        raise ExportError(f'KiCad produced a malformed {kind.upper()} JSON report: expected object.')
    if kind == 'erc':
        sheets = data.get('sheets')
        if not isinstance(sheets, list):
            raise ExportError('KiCad ERC JSON report is missing "sheets".')
        issues = []
        for sheet in sheets:
            if not isinstance(sheet, dict) or not isinstance(sheet.get('violations'), list):
                raise ExportError('KiCad ERC JSON report has malformed sheet entry.')
            issues.extend(sheet['violations'])
        return issues
    if kind == 'sync':
        parity = data.get('schematic_parity')
        if not isinstance(parity, list):
            raise ExportError('KiCad DRC JSON report is missing "schematic_parity".')
        return parity
    issues = []
    for section in ('violations', 'unconnected_items'):
        entries = data.get(section)
        if not isinstance(entries, list):
            raise ExportError(f'KiCad DRC JSON report is missing "{section}".')
        issues.extend(entries)
    return issues


def check_result(path, kind, report, log, *, sink=None):
    sink = sink or NULL_SINK
    require_file(path)
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    except (OSError, json.JSONDecodeError) as exc:
        raise ExportError(f'KiCad produced an invalid {kind.upper()} JSON report: {exc}') from exc
    issues = report_issues(data, kind)
    for item in issues:
        if not isinstance(item, dict):
            raise ExportError(f'KiCad produced a malformed {kind.upper()} issue entry.')
    # KiCad keeps the original severity on excluded findings and marks them
    # separately. Do not count those as active errors or warnings.
    active = [item for item in issues if not item.get('excluded', False)]
    errors = [item for item in active if item.get('severity') == 'error']
    warnings = [item for item in active if item.get('severity') == 'warning']
    excluded_count = len(issues) - len(active)
    report.setdefault('checks', {})[kind] = {
        'errors': len(errors),
        'warnings': len(warnings),
        'excluded': excluded_count,
        'issues': issues,
    }
    sink.on_check(kind.upper(), len(errors), len(warnings), excluded_count)
    suffix = f', {excluded_count} excluded' if excluded_count else ''
    log(f'{kind.upper()}: {len(errors)} error(s), {len(warnings)} warning(s){suffix}.')
    if errors:
        details = []
        for issue in errors:
            items = '; '.join(
                item.get('description', '') for item in issue.get('items', [])
                if isinstance(item, dict)
            )
            issue_type = issue.get('type', 'error')
            description = issue.get('description', '')
            details.append(f'{issue_type}: {description}' + (f' [{items}]' if items else ''))
        raise ExportError(f'{kind.upper()} failed:\n' + '\n'.join(details))


def run_checks(project, native, work, report, log, *, sink=None):
    sink = sink or NULL_SINK
    sink.on_stage('Schematic ERC', step=1, total=3)
    erc = work / 'erc.json'
    erc_args = ['--format', 'json', '--severity-error', '--severity-warning']
    if native.supports(['sch', 'erc'], '--severity-exclusions'):
        erc_args.append('--severity-exclusions')
    if native.supports(['sch', 'erc'], '--define-var'):
        erc_args.extend(native.definitions())
    native.run(['sch', 'erc'], [*erc_args, '--output', erc, project.schematic])
    check_result(erc, 'erc', report, log, sink=sink)

    sink.on_stage('PCB DRC & schematic parity', step=2, total=3)
    drc = work / 'drc.json'
    drc_args = ['--schematic-parity', '--format', 'json', '--severity-error', '--severity-warning']
    if native.supports(['pcb', 'drc'], '--severity-exclusions'):
        drc_args.append('--severity-exclusions')
    if native.supports(['pcb', 'drc'], '--define-var'):
        drc_args.extend(native.definitions())
    output = native.run(['pcb', 'drc'], [*drc_args, '--output', drc, project.board])
    # KiCad 10 can return zero and an empty parity list when netlist loading failed.
    # Require confirmation that the check actually ran, in the English CLI locale.
    if not re.search(r'Found\s+\d+\s+schematic parity issues', output):
        raise ExportError('KiCad could not complete schematic/PCB parity checking. '
                           'Save and fully annotate the schematic before checking.\n' + output)
    # Both results come from one native DRC run. Report parity first, without
    # pretending that KiCad ran a separate schematic-to-PCB update command.
    failures = []
    for kind in ('sync', 'drc'):
        try:
            check_result(drc, kind, report, log, sink=sink)
        except ExportError as exc:
            failures.append(str(exc))
    if failures:
        raise ExportError('\n'.join(failures))


def check_project(project, log=print, board=None, report=None, heartbeat=None,
                  editor_content=None, tools=None, sink=None):
    """Run the standalone GUI/CLI action; never export or modify a release."""
    sink = sink or NULL_SINK
    report = report if report is not None else {}
    report.update(schema_version=1, success=False, project=project.name, checks={},
                  last_check_success_at=None)
    with project_workspace(project.file, log) as work:
        sink.on_stage('Preparing checks', step=0, total=3)
        # Invalidate history under the project lock before starting a new check.
        # Errors, incomplete parity checking and interrupted runs must not leave
        # an older success looking like the result of this attempt.
        options = load_options(project.file.parent)
        save_options(project.file.parent, options, last_check_success_at='')
        if tools is None:
            tools = check_dependencies(heartbeat=heartbeat, log=log)
        report['kicad_version'] = tools['kicad_version']
        guard = InputGuard(project, heartbeat)
        project = prepare(
            'Reading project metadata',
            lambda: type(project).open(project.file, project.board, project.schematic, heartbeat=heartbeat),
            log, heartbeat, sink=sink,
        )
        guard.project = project
        report['project'] = project.name
        load_saved_board(project, board, editor_content=editor_content,
                         log=log, heartbeat=heartbeat, sink=sink)
        native = Native(tools['kicad_cli'], project, log,
                        env=english_environment(work / 'kicad-config'), heartbeat=heartbeat)
        failed = False
        try:
            log('Checking saved inputs with existing zone fills. No zone refill or PCB save.')
            run_checks(project, native, work, report, log, sink=sink)
            guard.verify()
            last_check = now()
            options = load_options(project.file.parent)
            save_options(project.file.parent, options, last_check_success_at=last_check)
            report.update(success=True, last_check_success_at=last_check)
            sink.on_stage('Checks passed', step=3, total=3)
        except BaseException:
            failed = True
            raise
        finally:
            try:
                entries = log_git_diff(
                    project.file.parent, log, heartbeat=None if failed else heartbeat)
                report['git_diff'] = entries
                sink.on_git_diff(entries)
            except BaseException:
                if not failed:
                    raise
    log('ERC, schematic parity and DRC have no active errors. Check time recorded; design files unchanged.')
    return report
