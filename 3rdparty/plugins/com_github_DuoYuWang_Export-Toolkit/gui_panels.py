"""Separated Export and Board Tools tabs for the Export-Toolkit dialog."""
import wx

from .config import OPTION_HELP, PRESETS
from .gui_widgets import Badge, LayerPickerDialog, block_mouse_wheel, section_header, sized_button


class ExportTab(wx.Panel):
    """Primary Release Export panel with engineering-grouped options, notes and live log."""

    def __init__(self, parent, options, notes_text, layer_info, palette, *,
                 on_sync, on_preset, on_open_folder, on_copy_log,
                 viewer2_available=False, has_viewer2_config=False):
        super().__init__(parent)
        self._palette = palette
        self._layer_info = layer_info
        self._on_sync = on_sync
        self._viewer2_available = viewer2_available
        self.controls = {}
        self.preset_buttons = []

        root = wx.BoxSizer(wx.VERTICAL)
        # Provide a realistic initial size so GTK3 never lays out widgets at 0px.
        self.splitter = wx.SplitterWindow(
            self, size=(1040, 560), style=wx.SP_LIVE_UPDATE | wx.SP_3DSASH,
        )
        self.splitter.SetMinimumPaneSize(430)

        # ---- Left Pane: Engineering-Grouped Deliverables & Settings ----
        self.options_panel = wx.ScrolledWindow(self.splitter, style=wx.VSCROLL)
        self.options_panel.SetScrollRate(0, 14)
        left = wx.BoxSizer(wx.VERTICAL)

        # Quick deliverable bundle bar
        preset_row = wx.WrapSizer(wx.HORIZONTAL)
        preset_lbl = wx.StaticText(self.options_panel, label='Presets:')
        preset_lbl.SetForegroundColour(palette.muted)
        preset_row.Add(preset_lbl, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT | wx.BOTTOM, 4)
        for _preset_id, title, tip, values in PRESETS:
            btn = sized_button(self.options_panel, title, tooltip=tip, pad_x=16, min_height=28, compact=True)
            btn.Bind(wx.EVT_BUTTON, lambda _e, v=values: on_preset(v))
            self.preset_buttons.append(btn)
            preset_row.Add(btn, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT | wx.BOTTOM, 4)
        left.Add(preset_row, 0, wx.EXPAND | wx.BOTTOM, 4)

        def add_checkbox(key, label, *, parent_sizer=left, indent=0, bottom=4, extra_tip=''):
            cb = wx.CheckBox(self.options_panel, label=label)
            cb.SetValue(bool(options[key]))
            tip = OPTION_HELP.get(key, '') + extra_tip
            if tip:
                cb.SetToolTip(tip)
            self.controls[key] = cb
            cb.Bind(wx.EVT_CHECKBOX, self._handle_change)
            if indent:
                row = wx.BoxSizer(wx.HORIZONTAL)
                row.AddSpacer(indent)
                row.Add(cb, 0, wx.ALIGN_CENTER_VERTICAL)
                parent_sizer.Add(row, 0, wx.EXPAND | wx.BOTTOM, bottom)
            else:
                parent_sizer.Add(cb, 0, wx.BOTTOM, bottom)
            return cb

        # ---- 1. PCB Fabrication (Gerbers + PCB PDF + Shared Outline / Layers) ----
        left.Add(section_header(self.options_panel, 'PCB Fabrication', palette), 0, wx.EXPAND)
        add_checkbox('pcb_package', 'PCB package (.7z): Gerbers, drills && IPC netlist', bottom=3)
        add_checkbox('pcb_pdf', 'PCB PDF: layers + framed drill maps', bottom=4)

        # Shared manufacturing outline row (applies to BOTH PCB package and PCB PDF)
        outline_row = wx.BoxSizer(wx.HORIZONTAL)
        outline_row.AddSpacer(20)
        outline_lbl = wx.StaticText(self.options_panel, label='Outline:')
        outline_lbl.SetForegroundColour(palette.muted)
        outline_row.Add(outline_lbl, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
        for key, title, present in (
            ('alternative_edge', 'Fab.EdgeCuts', layer_info.get('has_fab_edge', False)),
            ('vcut', 'Overlay Fab.VCut', layer_info.get('has_fab_vcut', False)),
        ):
            cb = wx.CheckBox(self.options_panel, label=title)
            cb.SetValue(bool(options[key]))
            tip = OPTION_HELP[key] + ('' if present else ' (Not currently drawn on this board.)')
            cb.SetToolTip(tip)
            cb.Bind(wx.EVT_CHECKBOX, self._handle_change)
            self.controls[key] = cb
            outline_row.Add(cb, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 12)
        left.Add(outline_row, 0, wx.EXPAND | wx.BOTTOM, 4)

        # Gerber layer controls
        add_checkbox('all_active_layers', 'Include all enabled board layers in Gerbers', indent=20, bottom=4)
        extra_row = wx.BoxSizer(wx.HORIZONTAL)
        extra_row.AddSpacer(20)
        extra_lbl = wx.StaticText(self.options_panel, label='Extra layers:', size=(84, -1))
        extra_lbl.SetForegroundColour(palette.muted)
        extra_row.Add(extra_lbl, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        self.extra = wx.TextCtrl(self.options_panel, value=options['extra_layers'])
        block_mouse_wheel(self.extra)
        self.extra.SetHint('Comma-separated layer names')
        self.extra.SetToolTip(OPTION_HELP['extra_layers'])
        extra_row.Add(self.extra, 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        self.pick_layers_btn = sized_button(
            self.options_panel, 'Pick...',
            tooltip='Choose from enabled non-default layers on this board.',
            pad_x=20, min_height=28,
        )
        self.pick_layers_btn.Bind(wx.EVT_BUTTON, self._on_pick_layers)
        extra_row.Add(self.pick_layers_btn, 0, wx.ALIGN_CENTER_VERTICAL)
        left.Add(extra_row, 0, wx.EXPAND | wx.BOTTOM, 3)

        auto_fab = layer_info.get('auto_fab') or []
        if auto_fab:
            auto_row = wx.BoxSizer(wx.HORIZONTAL)
            auto_row.AddSpacer(20)
            auto_text = 'Auto-included fab layers: ' + ', '.join(auto_fab)
            auto_hint = wx.StaticText(
                self.options_panel, label='',
                style=wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE,
            )
            auto_hint.SetLabelText(auto_text)
            auto_hint.SetMinSize((1, -1))
            auto_hint.SetToolTip(auto_text)
            auto_hint.SetForegroundColour(palette.tones['accent'][0])
            small = auto_hint.GetFont()
            small.SetPointSize(max(8, small.GetPointSize() - 1))
            auto_hint.SetFont(small)
            auto_row.Add(auto_hint, 1, wx.ALIGN_CENTER_VERTICAL)
            left.Add(auto_row, 0, wx.EXPAND | wx.BOTTOM, 3)
        dup_aliases = layer_info.get('duplicate_aliases') or []
        if dup_aliases:
            dup_row = wx.BoxSizer(wx.HORIZONTAL)
            dup_row.AddSpacer(20)
            dup_text = 'Duplicate layer aliases (rename before Gerber export): ' + ', '.join(dup_aliases)
            dup_hint = wx.StaticText(
                self.options_panel, label='',
                style=wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE,
            )
            dup_hint.SetLabelText(dup_text)
            dup_hint.SetMinSize((1, -1))
            dup_hint.SetToolTip(dup_text)
            dup_hint.SetForegroundColour(palette.tones['warning'][0])
            small = dup_hint.GetFont()
            small.SetPointSize(max(8, small.GetPointSize() - 1))
            dup_hint.SetFont(small)
            dup_row.Add(dup_hint, 1, wx.ALIGN_CENTER_VERTICAL)
            left.Add(dup_row, 0, wx.EXPAND | wx.BOTTOM, 3)
        left.AddSpacer(4)

        # ---- 2. SMT & PCBA (BOM + POS + Fab Helper PDFs + Strict MPN + PCBA PDF) ----
        left.Add(section_header(self.options_panel, 'SMT & PCBA', palette), 0, wx.EXPAND)
        add_checkbox('smt_package', 'SMT package (.7z): BOM (.xls) && POS (.xls)', bottom=3)
        smt_sub = wx.BoxSizer(wx.HORIZONTAL)
        smt_sub.AddSpacer(20)
        for key, label in (('fab_pdf', 'F.Fab / B.Fab helper PDFs'), ('strict', 'Strict MPN check')):
            cb = wx.CheckBox(self.options_panel, label=label)
            cb.SetValue(bool(options[key]))
            cb.SetToolTip(OPTION_HELP[key])
            cb.Bind(wx.EVT_CHECKBOX, self._handle_change)
            self.controls[key] = cb
            smt_sub.Add(cb, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 14)
        left.Add(smt_sub, 0, wx.EXPAND | wx.BOTTOM, 4)

        add_checkbox('pcba_pdf', 'PCBA PDF: framed front + back (2 pages)', bottom=3)
        pcba_row = wx.BoxSizer(wx.HORIZONTAL)
        pcba_row.AddSpacer(20)
        pcba_lbl = wx.StaticText(self.options_panel, label='Comment 1:', size=(84, -1))
        pcba_lbl.SetForegroundColour(palette.muted)
        pcba_row.Add(pcba_lbl, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        pcba_ctrl = wx.TextCtrl(self.options_panel, value=options['pcba_comment'])
        block_mouse_wheel(pcba_ctrl)
        pcba_ctrl.SetHint('Required for PCBA PDF (standalone & Approval)')
        pcba_ctrl.SetToolTip(OPTION_HELP['pcba_comment'])
        pcba_ctrl.Bind(wx.EVT_TEXT, self._handle_change)
        self.controls['pcba_comment'] = pcba_ctrl
        pcba_row.Add(pcba_ctrl, 1, wx.ALIGN_CENTER_VERTICAL)
        left.Add(pcba_row, 0, wx.EXPAND | wx.BOTTOM, 6)

        # ---- 3. Schematic ----
        left.Add(section_header(self.options_panel, 'Schematic', palette), 0, wx.EXPAND)
        add_checkbox('schematic_pdf', 'Schematic PDF with drawing sheets', bottom=6)

        # ---- 4. Approval Sign-Off ----
        left.Add(section_header(self.options_panel, 'Approval Sign-Off', palette), 0, wx.EXPAND)
        add_checkbox(
            'approval_package',
            'Approval package (.7z): PDFs && print BOM/POS (.xls)',
            bottom=6,
        )

        # ---- 5. 3D CAD (STEP) ----
        left.Add(section_header(self.options_panel, '3D CAD (STEP)', palette), 0, wx.EXPAND)
        step_row = wx.BoxSizer(wx.HORIZONTAL)
        for key, label in (
            ('step_lite', 'STEP Lite (board + parts)'),
            ('step_full', 'STEP Full (+ copper/silk/mask)'),
        ):
            cb = wx.CheckBox(self.options_panel, label=label)
            cb.SetValue(bool(options[key]))
            cb.SetToolTip(OPTION_HELP[key])
            cb.Bind(wx.EVT_CHECKBOX, self._handle_change)
            self.controls[key] = cb
            step_row.Add(cb, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 14)
        left.Add(step_row, 0, wx.EXPAND | wx.BOTTOM, 4)
        viewer2_tip = ''
        if not viewer2_available:
            viewer2_tip = ' (3D-Viewer2 plugin or external Python not found.)'
        elif has_viewer2_config:
            viewer2_tip = ' (Detected viewer2-config.json beside PCB.)'
        add_checkbox(
            'step_use_viewer2',
            'Export STEP via 3D-Viewer2 (Rigid-Flex, cavities && stiffeners)',
            indent=20, bottom=6, extra_tip=viewer2_tip,
        )

        # ---- 6. General Settings ----
        left.Add(section_header(self.options_panel, 'General', palette), 0, wx.EXPAND)
        gen_row = wx.BoxSizer(wx.HORIZONTAL)
        for key, label in (
            ('pdf_text_outlines', 'Convert PDF text to outlines'),
            ('open_output', 'Open folder after export'),
        ):
            cb = wx.CheckBox(self.options_panel, label=label)
            cb.SetValue(bool(options[key]))
            cb.SetToolTip(OPTION_HELP[key])
            cb.Bind(wx.EVT_CHECKBOX, self._handle_change)
            self.controls[key] = cb
            gen_row.Add(cb, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 14)
        left.Add(gen_row, 0, wx.EXPAND | wx.BOTTOM, 4)

        left_wrap = wx.BoxSizer(wx.VERTICAL)
        left_wrap.Add(left, 1, wx.EXPAND | wx.ALL, 10)
        self.options_panel.SetSizer(left_wrap)

        # ---- Right Pane: Vertical Splitter (Planned Outputs + Notes | Live Log) ----
        self.right_splitter = wx.SplitterWindow(
            self.splitter, size=(560, 560), style=wx.SP_LIVE_UPDATE | wx.SP_3DSASH,
        )
        self.right_splitter.SetMinimumPaneSize(140)

        # Top right: Planned outputs + Release Notes
        top_right = wx.Panel(self.right_splitter)
        tr_layout = wx.BoxSizer(wx.VERTICAL)

        self.planned_label = wx.StaticText(
            top_right, label='',
            style=wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE,
        )
        self.planned_label.SetLabelText('Planned outputs:')
        self.planned_label.SetMinSize((1, -1))
        self.planned_label.SetFont(self.planned_label.GetFont().Bold())
        self.planned_label.SetForegroundColour(palette.text)
        tr_layout.Add(self.planned_label, 0, wx.EXPAND | wx.BOTTOM, 2)

        self.output_path = wx.StaticText(
            top_right, label='',
            style=wx.ST_ELLIPSIZE_MIDDLE | wx.ST_NO_AUTORESIZE,
        )
        self.output_path.SetMinSize((1, -1))
        small = self.output_path.GetFont()
        small.SetPointSize(max(8, small.GetPointSize() - 1))
        self.output_path.SetFont(small)
        self.output_path.SetForegroundColour(palette.muted)
        tr_layout.Add(self.output_path, 0, wx.EXPAND | wx.BOTTOM, 8)

        notes_hdr = wx.StaticText(top_right, label='')
        notes_hdr.SetLabelText("What's Changed (RELEASE_NOTES.md)")
        notes_hdr.SetFont(notes_hdr.GetFont().Bold())
        tr_layout.Add(notes_hdr, 0, wx.BOTTOM, 4)
        self.notes = wx.TextCtrl(top_right, value=notes_text, style=wx.TE_MULTILINE)
        self.notes.SetMinSize((-1, 80))
        tr_layout.Add(self.notes, 1, wx.EXPAND)

        tr_wrap = wx.BoxSizer(wx.VERTICAL)
        tr_wrap.Add(tr_layout, 1, wx.EXPAND | wx.ALL, 10)
        top_right.SetSizer(tr_wrap)

        # Bottom right: Metric pills toolbar + Monospace Log
        bottom_right = wx.Panel(self.right_splitter)
        br_layout = wx.BoxSizer(wx.VERTICAL)

        log_bar = wx.BoxSizer(wx.HORIZONTAL)
        self.badges = {
            'steps': Badge(bottom_right, 'Steps 0', palette, tone='neutral'),
            'warnings': Badge(bottom_right, 'Warn 0', palette, tone='neutral'),
            'errors': Badge(bottom_right, 'Err 0', palette, tone='neutral'),
            'git': Badge(bottom_right, 'Git —', palette, tone='neutral'),
        }
        self.badges['steps'].SetToolTip('Native operations started in the displayed run.')
        self.badges['warnings'].SetToolTip('Active check warnings plus explicit export warnings.')
        self.badges['errors'].SetToolTip('Active check errors or export failure.')
        self.badges['git'].SetToolTip('Tracked Git line additions/deletions against HEAD.')
        for badge in self.badges.values():
            log_bar.Add(badge, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        log_bar.AddStretchSpacer(1)
        self.open_folder_btn = sized_button(
            bottom_right, 'Open Folder',
            tooltip='Open the release output directory in the file manager.',
            pad_x=20, min_height=28,
        )
        self.open_folder_btn.Bind(wx.EVT_BUTTON, lambda _e: on_open_folder())
        self.copy_log_btn = sized_button(
            bottom_right, 'Copy Log',
            tooltip='Copy the displayed log text to the clipboard.',
            pad_x=20, min_height=28,
        )
        self.copy_log_btn.Bind(wx.EVT_BUTTON, lambda _e: on_copy_log())
        log_bar.Add(self.open_folder_btn, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        log_bar.Add(self.copy_log_btn, 0, wx.ALIGN_CENTER_VERTICAL)
        br_layout.Add(log_bar, 0, wx.EXPAND | wx.BOTTOM, 6)

        self.log = wx.TextCtrl(
            bottom_right,
            style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_DONTWRAP | wx.TE_RICH2,
        )
        self.log.SetFont(wx.Font(wx.FontInfo(self.GetFont().GetPointSize()).Family(wx.FONTFAMILY_TELETYPE)))
        self.log.SetMinSize((-1, 180))
        br_layout.Add(self.log, 1, wx.EXPAND)

        br_wrap = wx.BoxSizer(wx.VERTICAL)
        br_wrap.Add(br_layout, 1, wx.EXPAND | wx.ALL, 10)
        bottom_right.SetSizer(br_wrap)

        self.right_splitter.SplitHorizontally(top_right, bottom_right, 195)
        self.right_splitter.SetSashGravity(0.25)

        self.splitter.SplitVertically(self.options_panel, self.right_splitter, 490)
        self.splitter.SetSashGravity(0.0)
        root.Add(self.splitter, 1, wx.EXPAND)
        self.SetSizer(root)

    def apply_initial_sashes(self):
        """Set explicit pixel sashes after dialog layout so neither pane is squeezed."""
        scrollbar_w = wx.SystemSettings.GetMetric(wx.SYS_VSCROLL_X)
        if scrollbar_w <= 0:
            scrollbar_w = 18
        left_needed = self.options_panel.GetSizer().GetMinSize().GetWidth() + scrollbar_w + 10
        total_w = self.splitter.GetClientSize().GetWidth()
        if total_w > 0:
            right_min = 470
            left_sash = max(440, min(left_needed, max(440, total_w - right_min)))
            self.splitter.SetSashPosition(left_sash)
        total_h = self.right_splitter.GetClientSize().GetHeight()
        if total_h > 0:
            top_sash = max(165, min(220, total_h // 3))
            self.right_splitter.SetSashPosition(top_sash)
        self.options_panel.FitInside()

    def _handle_change(self, event=None):
        self._on_sync()

    def _on_pick_layers(self, event):
        dlg = LayerPickerDialog(self, self._layer_info.get('pickable') or [], self.extra.GetValue())
        try:
            if dlg.ShowModal() == wx.ID_OK:
                self.extra.SetValue(dlg.selected_csv())
                self._on_sync()
        finally:
            dlg.Destroy()

    def set_enabled_state(self, busy):
        for btn in self.preset_buttons:
            btn.Enable(not busy)
        for ctrl in self.controls.values():
            ctrl.Enable(not busy)
        self.extra.Enable(not busy)
        self.pick_layers_btn.Enable(not busy)
        self.notes.Enable(not busy)
        if not busy:
            self.sync_dependent_controls()

    def sync_dependent_controls(self):
        approval_pkg = self.controls['approval_package'].GetValue()
        pcb_or_pdf = (self.controls['pcb_package'].GetValue()
                      or self.controls['pcb_pdf'].GetValue()
                      or approval_pkg)
        pcb_pkg = self.controls['pcb_package'].GetValue()
        all_layers = self.controls['all_active_layers'].GetValue()
        smt_pkg = self.controls['smt_package'].GetValue()

        self.controls['alternative_edge'].Enable(pcb_or_pdf)
        self.controls['vcut'].Enable(pcb_or_pdf)
        self.controls['all_active_layers'].Enable(pcb_pkg)
        extra_enabled = pcb_pkg and not all_layers
        self.extra.Enable(extra_enabled)
        self.pick_layers_btn.Enable(extra_enabled and bool(self._layer_info.get('pickable')))

        self.controls['fab_pdf'].Enable(smt_pkg)
        self.controls['strict'].Enable(smt_pkg or approval_pkg)

        has_comment = bool(self.controls['pcba_comment'].GetValue().strip())
        self.controls['pcba_pdf'].Enable(has_comment)

        step_any = self.controls['step_lite'].GetValue() or self.controls['step_full'].GetValue()
        viewer2_cb = self.controls['step_use_viewer2']
        viewer2_cb.Enable(step_any and (self._viewer2_available or viewer2_cb.GetValue()))

    def update_planned(self, release_dir, filenames):
        if filenames:
            summary = f'Planned ({len(filenames)}): ' + ', '.join(filenames)
            tip = f'Output folder:\n{release_dir}\n\nFiles:\n' + '\n'.join(f'• {n}' for n in filenames)
        else:
            summary = 'Planned: No outputs selected'
            tip = 'Select at least one output on the left.'
        self.planned_label.SetLabelText(summary)
        self.planned_label.SetToolTip(tip)
        self.output_path.SetLabelText(f'Target: {release_dir}')
        self.output_path.SetToolTip(str(release_dir))

    def update_badges(self, summary):
        fields = summary.fields()
        steps_val = fields['steps'][0]
        warn_val = fields['warnings'][0]
        err_val = fields['errors'][0]
        self.badges['steps'].set_state(f'Steps {steps_val}', 'accent' if int(steps_val) else 'neutral')
        self.badges['warnings'].set_state(f'Warn {warn_val}', 'warning' if int(warn_val) else 'neutral')
        self.badges['errors'].set_state(f'Err {err_val}', 'error' if int(err_val) else 'neutral')
        if summary.git_seen:
            git_text = f'Git +{summary.added} / -{summary.removed}'
            tone = 'success' if summary.added and not summary.removed else (
                'warning' if (summary.added or summary.removed) else 'neutral'
            )
            self.badges['git'].set_state(git_text, tone)
        else:
            self.badges['git'].set_state('Git —', 'neutral')
        self.Layout()


class ToolsTab(wx.Panel):
    """Independent Board Tools tab: PCB Font editor and Release Manifest checksum refresh."""

    def __init__(self, parent, options, project, palette, *,
                 on_apply_fonts, on_refresh_fonts, on_refresh_manifest):
        super().__init__(parent)
        self._palette = palette
        self.controls = {}
        self._fonts_loaded = False

        layout = wx.BoxSizer(wx.VERTICAL)

        # ---- Section 1: PCB Text Fonts ----
        layout.Add(section_header(self, 'PCB Text Fonts (In-Memory Editor Action)', palette),
                   0, wx.EXPAND)
        font_desc = wx.StaticText(self, label='')
        font_desc.SetLabelText(
            'Updates text objects across all PCB layers (fields, graphics, dimensions, barcodes and tables) '
            'in the open PCB Editor via KiCad APIs. The PCB is NOT saved automatically; schematic files, '
            'libraries and shared drawing sheets are untouched.'
        )
        font_desc.SetForegroundColour(palette.muted)
        font_desc.Wrap(720)
        layout.Add(font_desc, 0, wx.EXPAND | wx.BOTTOM, 10)

        font_row = wx.BoxSizer(wx.HORIZONTAL)
        font_row.Add(wx.StaticText(self, label='Font family:'), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
        initial_choices = list(dict.fromkeys(['KiCad Font', options['font_name']]))
        self.font_combo = wx.ComboBox(
            self, value=options['font_name'], choices=initial_choices, style=wx.CB_DROPDOWN,
        )
        block_mouse_wheel(self.font_combo)
        self.font_combo.SetToolTip(OPTION_HELP['font_name'])
        self.controls['font_name'] = self.font_combo
        font_row.Add(self.font_combo, 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
        self.refresh_fonts_btn = sized_button(
            self, 'Refresh List',
            tooltip='Scan installed system fonts via Fontconfig (fc-list).',
            pad_x=22, min_height=30,
        )
        self.refresh_fonts_btn.Bind(wx.EVT_BUTTON, lambda _e: on_refresh_fonts(force=True))
        font_row.Add(self.refresh_fonts_btn, 0, wx.ALIGN_CENTER_VERTICAL)
        layout.Add(font_row, 0, wx.EXPAND | wx.BOTTOM, 8)

        self.replace_all_cb = wx.CheckBox(
            self, label='Replace all fonts (also overwrite explicitly assigned non-default fonts)',
        )
        self.replace_all_cb.SetValue(bool(options['font_replace_all']))
        self.replace_all_cb.SetToolTip(OPTION_HELP['font_replace_all'])
        self.controls['font_replace_all'] = self.replace_all_cb
        layout.Add(self.replace_all_cb, 0, wx.BOTTOM, 10)

        self.apply_fonts_btn = sized_button(self, 'Apply PCB Fonts', pad_x=24, min_height=32)
        self.apply_fonts_btn.Bind(wx.EVT_BUTTON, lambda _e: on_apply_fonts())
        layout.Add(self.apply_fonts_btn, 0, wx.BOTTOM, 22)

        # ---- Section 2: Release Manifest Refresh ----
        layout.Add(section_header(self, 'Release Manifest Checksums', palette), 0, wx.EXPAND)
        manifest_desc = wx.StaticText(self, label='')
        manifest_desc.SetLabelText(
            'Recompute the SHA-256 checksum table in RELEASE_NOTES.md under the project lock after '
            'manually adding or replacing a deliverable in the published release directory. '
            'Your existing change notes and metadata header are preserved.'
        )
        manifest_desc.SetForegroundColour(palette.muted)
        manifest_desc.Wrap(720)
        layout.Add(manifest_desc, 0, wx.EXPAND | wx.BOTTOM, 8)

        self.manifest_path_label = wx.StaticText(
            self, label='',
            style=wx.ST_ELLIPSIZE_MIDDLE | wx.ST_NO_AUTORESIZE,
        )
        self.manifest_path_label.SetLabelText(f'Manifest: {project.release_dir / "RELEASE_NOTES.md"}')
        self.manifest_path_label.SetMinSize((1, -1))
        self.manifest_path_label.SetForegroundColour(palette.muted)
        layout.Add(self.manifest_path_label, 0, wx.EXPAND | wx.BOTTOM, 10)

        self.refresh_manifest_btn = sized_button(self, 'Refresh Manifest Checksums', pad_x=24, min_height=32)
        self.refresh_manifest_btn.Bind(wx.EVT_BUTTON, lambda _e: on_refresh_manifest())
        layout.Add(self.refresh_manifest_btn, 0)

        layout.AddStretchSpacer(1)

        wrap = wx.BoxSizer(wx.VERTICAL)
        wrap.Add(layout, 1, wx.EXPAND | wx.ALL, 16)
        self.SetSizer(wrap)

    def populate_fonts(self, families):
        current = self.font_combo.GetValue()
        merged = list(dict.fromkeys([*families, current])) if current.strip() else list(families)
        self.font_combo.SetItems(merged)
        self.font_combo.SetValue(current)
        self._fonts_loaded = True

    @property
    def fonts_loaded(self):
        return self._fonts_loaded

    def update_project(self, project):
        path = project.release_dir / 'RELEASE_NOTES.md'
        self.manifest_path_label.SetLabelText(f'Manifest: {path}')
        self.manifest_path_label.SetToolTip(str(path))

    def set_enabled_state(self, busy):
        for ctrl in (self.font_combo, self.refresh_fonts_btn, self.replace_all_cb,
                     self.apply_fonts_btn, self.refresh_manifest_btn):
            ctrl.Enable(not busy)
