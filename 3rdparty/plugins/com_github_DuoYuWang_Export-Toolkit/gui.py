"""KiCad toolbar UI; native board operations stay on the editor's main thread."""
from pathlib import Path
import sys
import time

import pcbnew
import wx

from .boards import board_content, inspect_board_layers
from .checks import check_project
from .config import load_last_check, load_options, save_options
from .core import export_project
from .dependencies import check_dependencies
from .errors import ExportCancelled, ExportError, log_exception
from .exports import planned_output_names
from .gui_log import LogSummary, append_output, log_styles
from .gui_panels import ExportTab, ToolsTab
from .gui_widgets import Badge, Banner, ThemePalette, sized_button
from .pcb_fonts import list_installed_fonts, set_pcb_fonts
from .progress import ProgressSink, prepare
from .project import Project
from .publication import recover_publication
from .release import load_notes, refresh_manifest, save_user_notes
from .viewer2 import is_available as viewer2_available
from .workspace import project_lock

HERE = Path(__file__).resolve().parent
CACHED_PREF_KEYS = ('pcba_comment', 'font_name', 'font_replace_all')


def _display_work_area(window):
    try:
        idx = wx.Display.GetFromWindow(window)
        if idx != wx.NOT_FOUND:
            rect = wx.Display(idx).GetClientArea()
            if rect.width > 0 and rect.height > 0:
                return rect
    except Exception:
        pass
    rect = wx.GetClientDisplayRect()
    return rect if rect.width > 0 and rect.height > 0 else wx.Rect(0, 0, 1280, 800)


class _DialogProgressSink(ProgressSink):
    """Bridge structured export/check events directly to the dialog gauge & badges."""

    def __init__(self, dialog):
        self._dialog = dialog

    def on_stage(self, label, *, step=None, total=None):
        self._dialog.update_stage(label, step=step, total=total)

    def on_check(self, kind, errors, warnings, excluded=0):
        self._dialog.log_summary.record_check(kind, errors, warnings)
        self._dialog.refresh_summary()

    def on_git_diff(self, entries):
        self._dialog.log_summary.record_git_diff(entries)
        self._dialog.refresh_summary()


class ExportDialog(wx.Dialog):
    def __init__(self, board, project, parent=None):
        # Load project options and notes BEFORE creating the native wx.Dialog so
        # any read/validation error never leaks an undestroyed top-level window.
        options = load_options(project.file.parent)
        last_check = load_last_check(project.file.parent)
        notes_text = load_notes(project.file.parent)
        layer_info = inspect_board_layers(board) if board is not None else {}

        if parent is None:
            parent = wx.GetActiveWindow()
        super().__init__(parent, title='Export-Toolkit', size=(1080, 740),
                         style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
        self.board, self.project = board, project
        self.busy = False
        self.cancel_requested = False
        self.run_mode = 'idle'  # 'idle', 'export', 'check', 'fonts', 'manifest'
        self._run_started = None
        self._stage_label = 'Ready'
        self._step_progress = None  # (step, total) or None for indeterminate pulse
        self._copy_reset_timer = None
        self.options = options
        self._cached_prefs = {key: options[key] for key in CACHED_PREF_KEYS}

        self.palette = ThemePalette.from_window(self)
        root = wx.BoxSizer(wx.VERTICAL)

        # ---- Top Header Banner ----
        header_panel = wx.Panel(self)
        header_panel.SetBackgroundColour(self.palette.surface)
        header_row = wx.BoxSizer(wx.HORIZONTAL)

        self.heading = wx.StaticText(header_panel, label='')
        self.heading.SetLabelText(project.name)
        self.heading.SetForegroundColour(self.palette.text)
        title_font = self.heading.GetFont().Bold()
        title_font.SetPointSize(title_font.GetPointSize() + 2)
        self.heading.SetFont(title_font)
        header_row.Add(self.heading, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 10)

        self.pcb_badge = Badge(header_panel, f'PCB {project.pcb_revision}', self.palette, tone='accent')
        self.sch_badge = Badge(header_panel, f'SCH {project.sch_revision}', self.palette, tone='neutral')
        header_row.Add(self.pcb_badge, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        header_row.Add(self.sch_badge, 0, wx.ALIGN_CENTER_VERTICAL)
        header_row.AddStretchSpacer(1)

        self.history_badge = Badge(
            header_panel,
            self._check_badge_text(last_check),
            self.palette,
            tone='success' if last_check else 'warning',
            dot=True,
        )
        self.history_badge.SetToolTip(
            f'Last successful ERC/DRC: {last_check}' if last_check
            else 'No successful ERC/DRC recorded yet (does not block Export).'
        )
        header_row.Add(self.history_badge, 0, wx.ALIGN_CENTER_VERTICAL)

        hdr_wrap = wx.BoxSizer(wx.VERTICAL)
        hdr_wrap.Add(header_row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP | wx.BOTTOM, 10)
        header_panel.SetSizer(hdr_wrap)
        root.Add(header_panel, 0, wx.EXPAND)
        root.Add(wx.StaticLine(self, style=wx.LI_HORIZONTAL), 0, wx.EXPAND)

        # ---- Unsaved PCB Warning Banner (shown immediately if board.IsModified()) ----
        self.unsaved_banner = Banner(
            self,
            'Unsaved PCB changes detected in the editor — press Ctrl+S in KiCad before running Export or ERC / DRC.',
            self.palette,
            tone='warning',
        )
        root.Add(self.unsaved_banner, 0, wx.EXPAND)
        self._refresh_unsaved_banner()

        # ---- Center Notebook (Release Export | Board Tools) ----
        self.notebook = wx.Notebook(self)
        self.export_tab = ExportTab(
            self.notebook, options, notes_text, layer_info, self.palette,
            on_sync=self.sync_controls,
            on_preset=self.apply_preset,
            on_open_folder=self.on_open_folder,
            on_copy_log=self.on_copy_log,
            viewer2_available=viewer2_available(),
            has_viewer2_config=(project.board.parent / 'viewer2-config.json').is_file(),
        )
        self.tools_tab = ToolsTab(
            self.notebook, options, project, self.palette,
            on_apply_fonts=self.on_fonts,
            on_refresh_fonts=self._load_system_fonts,
            on_refresh_manifest=self.on_refresh_manifest,
        )
        self.notebook.AddPage(self.export_tab, 'Release Export')
        self.notebook.AddPage(self.tools_tab, 'Board Tools')
        self.notebook.Bind(wx.EVT_NOTEBOOK_PAGE_CHANGED, self._on_tab_changed)
        root.Add(self.notebook, 1, wx.EXPAND | wx.ALL, 8)

        # Expose flat control references for clean orchestration & test compatibility
        self.controls = {**self.export_tab.controls, **self.tools_tab.controls}
        self.extra = self.export_tab.extra
        self.notes = self.export_tab.notes
        self.log = self.export_tab.log
        self.output_path = self.export_tab.output_path
        self.log_styles = log_styles(self.log.GetForegroundColour(), self.log.GetBackgroundColour())
        self.log_summary = LogSummary()

        # ---- Footer: Determinate Gauge + Action Bar ----
        root.Add(wx.StaticLine(self, style=wx.LI_HORIZONTAL), 0, wx.EXPAND)
        footer = wx.BoxSizer(wx.VERTICAL)

        self.gauge = wx.Gauge(self, range=100, size=(-1, 8))
        footer.Add(self.gauge, 0, wx.EXPAND | wx.BOTTOM, 8)

        btn_row = wx.BoxSizer(wx.HORIZONTAL)
        self.check = sized_button(
            self, 'ERC / DRC',
            tooltip=(
                'Run read-only schematic ERC, schematic parity and PCB DRC against saved files '
                '(no zone refill or PCB save).'
            ),
            pad_x=22, min_height=30,
        )
        btn_row.Add(self.check, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 12)

        self.activity = wx.StaticText(
            self, label='',
            style=wx.ST_NO_AUTORESIZE | wx.ST_ELLIPSIZE_END,
        )
        self.activity.SetLabelText('Ready')
        self.activity.SetMinSize((160, -1))
        self.activity.SetForegroundColour(self.palette.muted)
        btn_row.Add(self.activity, 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 12)

        self.close = wx.Button(self, wx.ID_CANCEL, label='Close')
        close_best = self.close.GetBestSize()
        self.close.SetMinSize((max(close_best.width, 84), max(close_best.height, 30)))
        self.generate = sized_button(self, 'Export', pad_x=28, min_height=30)
        self.generate.SetFont(self.generate.GetFont().Bold())
        self.generate.SetDefault()
        btn_row.Add(self.close, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        btn_row.Add(self.generate, 0, wx.ALIGN_CENTER_VERTICAL)

        footer.Add(btn_row, 0, wx.EXPAND)
        root.Add(footer, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP | wx.BOTTOM, 10)

        self.SetSizer(root)

        # Clamp dialog size and minimum size to the current display work area
        work = _display_work_area(self)
        min_w = min(980, max(760, work.width - 40))
        min_h = min(640, max(500, work.height - 60))
        self.SetMinSize((min_w, min_h))
        target_w = min(1140, max(min_w, work.width - 60))
        target_h = min(760, max(min_h, work.height - 80))
        self.SetClientSize((target_w, target_h))
        self.Layout()
        self.export_tab.apply_initial_sashes()
        wx.CallAfter(self._post_layout)
        self.Centre()

        self.generate.Bind(wx.EVT_BUTTON, self.on_export)
        self.check.Bind(wx.EVT_BUTTON, self.on_check)
        self.close.Bind(wx.EVT_BUTTON, self.on_close)
        self.Bind(wx.EVT_CLOSE, self.on_close)

        self.timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self._on_timer, self.timer)
        self.sync_controls()

    def _post_layout(self):
        if self:
            self.export_tab.apply_initial_sashes()
            self.Layout()

    @staticmethod
    def _check_badge_text(timestamp):
        return f'ERC/DRC: {timestamp}' if timestamp else 'ERC/DRC: Not recorded'

    def _refresh_unsaved_banner(self):
        if not self:
            return
        modified = bool(self.board is not None and hasattr(self.board, 'IsModified') and self.board.IsModified())
        self.unsaved_banner.Show(modified)

    def _current_options(self):
        opts = {key: ctrl.GetValue() for key, ctrl in self.controls.items()}
        opts['extra_layers'] = self.extra.GetValue()
        return opts

    def _current_cached_prefs(self):
        return {key: self.controls[key].GetValue() for key in CACHED_PREF_KEYS}

    def _on_tab_changed(self, event):
        if event.GetSelection() == 1 and not self.tools_tab.fonts_loaded:
            self._load_system_fonts(force=False)
        event.Skip()

    def _load_system_fonts(self, *, force=False):
        if self.busy:
            return
        if self.tools_tab.fonts_loaded and not force:
            return
        families = list_installed_fonts()
        self.tools_tab.populate_fonts(families)

    def apply_preset(self, preset_values):
        if self.busy:
            return
        for key, value in preset_values.items():
            if key == 'pcba_pdf' and value and not self.controls['pcba_comment'].GetValue().strip():
                self.controls['pcba_pdf'].SetValue(False)
                continue
            if key in self.controls:
                self.controls[key].SetValue(value)
        self.sync_controls()

    def sync_controls(self, event=None):
        if not self.busy:
            self.export_tab.sync_dependent_controls()
        opts = self._current_options()
        self.export_tab.update_planned(self.project.release_dir, planned_output_names(self.project, opts))

    def refresh_project_header(self):
        if not self:
            return
        self.heading.SetLabelText(self.project.name)
        self.pcb_badge.set_state(f'PCB {self.project.pcb_revision}', 'accent')
        self.sch_badge.set_state(f'SCH {self.project.sch_revision}', 'neutral')
        self.tools_tab.update_project(self.project)
        self._refresh_unsaved_banner()
        self.sync_controls()
        self.Layout()

    def refresh_history(self):
        if not self:
            return
        last_check = load_last_check(self.project.file.parent)
        self.history_badge.set_state(
            self._check_badge_text(last_check),
            'success' if last_check else 'warning',
            dot=True,
            tooltip=(f'Last successful ERC/DRC: {last_check}' if last_check
                     else 'No successful ERC/DRC recorded yet (does not block Export).'),
        )
        self.Layout()

    def refresh_summary(self):
        if not self:
            return
        self.export_tab.update_badges(self.log_summary)

    def reset_output(self):
        self.log.Clear()
        self.log_summary = LogSummary()
        self.refresh_summary()

    def update_stage(self, label, *, step=None, total=None):
        if not self or self.cancel_requested:
            return
        self._stage_label = label
        if step is not None and total:
            self._step_progress = (step, total)
            pct = max(0, min(99, int(round((step - 0.5) / total * 100)))) if step < total else 95
            self.gauge.SetValue(max(self.gauge.GetValue(), pct))
        self._refresh_activity_label()

    def _refresh_activity_label(self):
        if not self:
            return
        if self.cancel_requested:
            self.activity.SetLabelText('Cancelling...')
            self.activity.Update()
            return
        elapsed = ''
        if self._run_started is not None:
            secs = max(0, int(time.monotonic() - self._run_started))
            elapsed = f' · {secs}s'
        if self._step_progress:
            step, total = self._step_progress
            prefix = f'[{min(step, total)}/{total}] '
        else:
            prefix = ''
        self.activity.SetLabelText(f'{prefix}{self._stage_label}{elapsed}')
        self.activity.Update()

    def _on_timer(self, event):
        if not self or not self.busy:
            return
        if self._step_progress is None:
            self.gauge.Pulse()
        self._refresh_activity_label()

    def on_open_folder(self):
        target = self.project.release_dir
        if not target.exists():
            target = self.project.file.parent / 'Export'
        if not target.exists():
            target = self.project.file.parent
        if not wx.LaunchDefaultApplication(str(target)):
            self.append_log(f'WARNING: Could not open folder: {target}')

    def _stop_copy_timer(self):
        if self._copy_reset_timer is not None:
            if self._copy_reset_timer.IsRunning():
                self._copy_reset_timer.Stop()
            self._copy_reset_timer = None

    def on_copy_log(self):
        text = self.log.GetValue()
        if not text:
            return
        if wx.TheClipboard.Open():
            try:
                wx.TheClipboard.SetData(wx.TextDataObject(text))
                wx.TheClipboard.Flush()
            finally:
                wx.TheClipboard.Close()
            btn = self.export_tab.copy_log_btn
            btn.SetLabel('Copied')
            self._stop_copy_timer()
            self._copy_reset_timer = wx.CallLater(1500, lambda: btn and btn.SetLabel('Copy Log'))

    def on_close(self, event):
        if self.busy:
            self.cancel_requested = True
            if isinstance(event, wx.CloseEvent) and not event.CanVeto():
                self.timer.Stop()
                self._stop_copy_timer()
                if self.IsModal():
                    self.EndModal(wx.ID_CLOSE)
                else:
                    self.Destroy()
                return
            self.close.Enable(False)
            self.activity.SetLabelText('Cancelling...')
            if hasattr(event, 'Veto') and event.CanVeto():
                event.Veto()
            return
        self._stop_copy_timer()
        current_prefs = self._current_cached_prefs()
        if current_prefs != self._cached_prefs:
            try:
                with project_lock(self.project.file):
                    options = load_options(self.project.file.parent)
                    options.update(current_prefs)
                    save_options(self.project.file.parent, options)
                self._cached_prefs = current_prefs
            except (OSError, ExportError) as exc:
                print(f'WARNING: Could not cache dialog preferences: {exc}', file=sys.stderr)
        if self.IsModal():
            self.EndModal(wx.ID_CLOSE)
        else:
            self.Destroy()

    def heartbeat(self):
        wx.SafeYield(self, True)
        if not self or self.cancel_requested:
            mode = self.run_mode if self else 'export'
            if mode == 'fonts':
                raise ExportCancelled('PCB font update cancelled by user; no PCB changes made.')
            if mode == 'check':
                raise ExportCancelled('ERC / DRC check cancelled by user.')
            raise ExportCancelled('Operation cancelled by user; no pending changes published.')

    def on_export(self, event):
        self.notebook.SetSelection(0)
        self.run_job(export=True)

    def on_check(self, event):
        self.notebook.SetSelection(0)
        self.run_job(export=False)

    def on_fonts(self):
        if self.busy:
            return
        name = self.controls['font_name'].GetValue().strip()
        if not name or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in name):
            wx.MessageBox('Enter a non-empty font family name without control characters.',
                          'Apply PCB Fonts', wx.OK | wx.ICON_ERROR, self)
            return
        self.controls['font_name'].SetValue(name)
        replace_all = self.controls['font_replace_all'].GetValue()
        if wx.MessageBox(
            f'Apply PCB font {name!r} in the editor?\n'
            + ('All PCB fonts will be replaced.\n' if replace_all else
               'Only text without an explicit font will be changed.\n')
            + 'All PCB layers are included. The PCB will NOT be saved.\n'
            'Schematic files and shared drawing sheets will not be changed.',
            'Apply PCB Fonts', wx.YES_NO | wx.NO_DEFAULT | wx.ICON_QUESTION, self,
        ) != wx.YES:
            return
        self.notebook.SetSelection(0)
        code = 1
        result = None
        self.disabled_windows = None
        try:
            self.begin_run(mode='fonts')
            self.heartbeat()

            def persist():
                options = load_options(self.project.file.parent)
                options.update(font_name=name, font_replace_all=replace_all)
                save_options(self.project.file.parent, options)
                self._cached_prefs['font_name'] = name
                self._cached_prefs['font_replace_all'] = replace_all

            result = set_pcb_fonts(
                self.project, name, replace_all, editor_board=self.board,
                log=self.append_log, heartbeat=self.heartbeat, persist=persist,
            )
            code = 0
            if result['changed']:
                self.append_log(f'Fonts: updated {result["changed"]} item(s) to {name!r}; save PCB manually.')
                try:
                    pcbnew.Refresh()
                except Exception as exc:
                    self.append_log(f'WARNING: Fonts changed in memory; PCB display refresh failed: {exc}')
            else:
                self.append_log('Fonts: all matching PCB text items already use the selected font.')
        except Exception as exc:
            log_exception(exc, self.append_error)
        finally:
            if hasattr(self, 'disabled_windows'):
                del self.disabled_windows
            if not self:
                return
            self._refresh_unsaved_banner()
            self.finished(code, {}, mode='fonts', changed=bool(result and result['changed']))

    def on_refresh_manifest(self):
        if self.busy:
            return
        self.notebook.SetSelection(0)
        code = 1
        self.disabled_windows = None
        try:
            self.begin_run(mode='manifest')
            self.heartbeat()
            self.project = prepare('Reading project metadata', lambda: Project.open(
                self.project.file, self.project.board, self.project.schematic,
                heartbeat=self.heartbeat), self.append_log, self.heartbeat)
            self.refresh_project_header()
            with project_lock(self.project.file):
                recover_publication(self.project.release_dir, self.append_log)
                refresh_manifest(self.project.release_dir, heartbeat=self.heartbeat)
            self.append_log(f'Refreshed checksums: {self.project.release_dir}')
            code = 0
        except Exception as exc:
            log_exception(exc, self.append_error)
        finally:
            if hasattr(self, 'disabled_windows'):
                del self.disabled_windows
            if not self:
                return
            self.finished(code, {}, mode='manifest')

    def run_job(self, *, export):
        if self.busy:
            return
        code = 1
        report = {}
        options = {}
        mode = 'export' if export else 'check'
        sink = _DialogProgressSink(self)
        self.disabled_windows = None
        try:
            self.begin_run(mode=mode)
            self.append_log('Preparing: Export requested.' if export else 'Preparing: Check requested.')
            self.heartbeat()
            options = self._current_options()
            notes_val = self.notes.GetValue()

            def persist():
                save_options(self.project.file.parent, options)
                if notes_val.strip() or (self.project.file.parent / 'RELEASE_NOTES.md').exists():
                    save_user_notes(self.project.file.parent, notes_val)
                for key in CACHED_PREF_KEYS:
                    self._cached_prefs[key] = options[key]

            self.project = prepare('Reading project metadata', lambda: Project.open(
                self.project.file, self.project.board, self.project.schematic,
                heartbeat=self.heartbeat), self.append_log, self.heartbeat, sink=sink)
            self.refresh_project_header()
            current_editor = (
                prepare('Reading editor PCB content',
                        lambda: board_content(self.board, self.heartbeat),
                        self.append_log, self.heartbeat, sink=sink)
                if self.board is not None else None
            )
            kwargs = dict(board=self.board, log=self.append_log, report=report,
                          heartbeat=self.heartbeat, editor_content=current_editor, sink=sink)
            if export:
                export_project(self.project, options, notes=notes_val, persist=persist, **kwargs)
            else:
                check_project(self.project, **kwargs)
            code = 0
        except Exception as exc:
            log_exception(exc, self.append_error, report)
        finally:
            if hasattr(self, 'disabled_windows'):
                del self.disabled_windows
            if not self:
                return
            try:
                self.refresh_history()
            except Exception as exc:
                code = 1
                log_exception(exc, self.append_error, report)
            self.finished(code, options, mode=mode)

    def begin_run(self, *, mode='export'):
        self.busy = True
        self.cancel_requested = False
        self.run_mode = mode
        self._run_started = time.monotonic()
        self._step_progress = None
        self.reset_output()
        self.gauge.SetValue(0)
        titles = {
            'export': ('Export-Toolkit — Exporting', 'Exporting...'),
            'check': ('Export-Toolkit — Checking', 'Running ERC / DRC...'),
            'fonts': ('Export-Toolkit — Setting PCB fonts', 'Setting PCB fonts...'),
            'manifest': ('Export-Toolkit — Refreshing manifest', 'Refreshing manifest...'),
        }
        title, stage = titles[mode]
        self._stage_label = stage
        self.SetTitle(title)
        self.activity.SetForegroundColour(self.palette.tones['accent'][0])
        self._refresh_activity_label()
        self.export_tab.set_enabled_state(True)
        self.tools_tab.set_enabled_state(True)
        self.check.Enable(False)
        self.generate.Enable(False)
        self.close.SetLabel('Cancel')
        self.close.Enable(True)
        self.timer.Start(200)
        self.disabled_windows = wx.WindowDisabler(self)

    def append_log(self, message, level=None):
        if not self:
            return
        append_output(self.log, message, self.log_styles, level)
        stage = self.log_summary.observe(message, level)
        self.refresh_summary()
        if self.busy and stage and not self.cancel_requested:
            self._stage_label = stage
            self._refresh_activity_label()

    def append_error(self, message):
        self.append_log(message, level='error')

    def finished(self, code, options, *, mode='export', changed=False):
        if not self:
            return
        self.timer.Stop()
        was_cancelled = self.cancel_requested
        self.cancel_requested = False
        elapsed = max(0.0, time.monotonic() - self._run_started) if self._run_started else 0.0
        self._run_started = None
        self._step_progress = None
        self.gauge.SetValue(100 if code == 0 else 0)
        self.busy = False
        self.run_mode = 'idle'
        self.close.SetLabel('Close')
        self.export_tab.set_enabled_state(False)
        self.tools_tab.set_enabled_state(False)
        self.check.Enable(True)
        self.generate.Enable(True)
        self.close.Enable(True)
        self.sync_controls()
        status_map = {
            'fonts': ('Fonts updated — save manually' if changed else 'No font changes', 'PCB font update failed'),
            'manifest': ('Manifest checksums refreshed', 'Manifest refresh failed'),
            'export': ('Export complete', 'Export failed'),
            'check': ('Checks passed', 'Checks failed'),
        }
        ok_msg, err_msg = status_map[mode]
        if code == 0:
            self.SetTitle('Export-Toolkit — Complete')
            status = f'{ok_msg} ({elapsed:.1f}s)'
            tone = 'success'
        elif was_cancelled:
            self.SetTitle('Export-Toolkit — Cancelled')
            status = 'Cancelled'
            tone = 'warning'
        else:
            self.SetTitle('Export-Toolkit — Failed')
            status = err_msg
            tone = 'error'
        self.activity.SetLabelText(status)
        self.activity.SetForegroundColour(self.palette.tones[tone][0])
        self.Layout()
        if mode == 'export' and code == 0 and options.get('open_output'):
            if not wx.LaunchDefaultApplication(str(self.project.release_dir)):
                self.append_log('WARNING: Could not open the release folder in the system file manager.')


class ExportToolkitPlugin(pcbnew.ActionPlugin):
    def defaults(self):
        self.name = 'Export-Toolkit'
        self.category = 'Manufacturing'
        self.description = 'Native KiCad fabrication, assembly, sign-off approval, PDF and STEP release exports'
        self.show_toolbar_button = True
        self.icon_file_name = str(HERE / 'icon.png')
        self.dark_icon_file_name = str(HERE / 'icon.png')

    def Run(self):
        try:
            check_dependencies(gui=True)
            board = pcbnew.GetBoard()
            if not board or not board.GetFileName():
                raise ExportError('Save the PCB and schematic in a KiCad project before exporting.')
            project = Project.open(Path(board.GetFileName()).with_suffix('.kicad_pro'))
            # Keep Run() active while editing fonts so KiCad's action-plugin
            # transaction can capture edits/undo and mark the document dirty.
            dialog = ExportDialog(board, project)
            try:
                dialog.ShowModal()
            finally:
                dialog.Destroy()
        except Exception as exc:
            log_exception(exc, lambda message: print(message, file=sys.stderr))
            wx.MessageBox(str(exc), 'Export-Toolkit', wx.OK | wx.ICON_ERROR)
