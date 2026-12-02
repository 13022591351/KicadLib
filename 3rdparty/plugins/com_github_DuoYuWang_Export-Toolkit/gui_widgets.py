"""Reusable theme-aware wxPython widgets for Export-Toolkit."""
from dataclasses import dataclass
import wx


def _blend(c1, c2, ratio):
    r = int(round(c1.Red() * (1.0 - ratio) + c2.Red() * ratio))
    g = int(round(c1.Green() * (1.0 - ratio) + c2.Green() * ratio))
    b = int(round(c1.Blue() * (1.0 - ratio) + c2.Blue() * ratio))
    return wx.Colour(max(0, min(255, r)), max(0, min(255, g)), max(0, min(255, b)))


def _is_light(colour):
    if colour is None or not colour.IsOk():
        return True
    return (colour.Red() * 0.2126 + colour.Green() * 0.7152 + colour.Blue() * 0.0722) > 128


@dataclass(frozen=True)
class ThemePalette:
    is_light: bool
    bg: wx.Colour
    surface: wx.Colour
    border: wx.Colour
    text: wx.Colour
    muted: wx.Colour
    tones: dict

    @classmethod
    def from_window(cls, window=None):
        bg = wx.SystemSettings.GetColour(wx.SYS_COLOUR_WINDOW)
        text = wx.SystemSettings.GetColour(wx.SYS_COLOUR_WINDOWTEXT)
        if window is not None:
            w_bg = window.GetBackgroundColour()
            w_fg = window.GetForegroundColour()
            if w_bg.IsOk():
                bg = w_bg
            if w_fg.IsOk():
                text = w_fg
        if not bg.IsOk():
            bg = wx.Colour('#f8fafc')
        if not text.IsOk():
            text = wx.Colour('#0f172a')
        light = _is_light(bg)
        if light:
            surface = _blend(bg, wx.Colour('#0f172a'), 0.04)
            border = _blend(bg, text, 0.16)
            muted = _blend(text, bg, 0.45)
            tones = {
                'neutral': (muted, surface, border),
                'accent': (wx.Colour('#1d4ed8'), wx.Colour('#e8f0fe'), wx.Colour('#bfdbfe')),
                'success': (wx.Colour('#087f5b'), wx.Colour('#e6f7f1'), wx.Colour('#a7f3d0')),
                'warning': (wx.Colour('#9a5700'), wx.Colour('#fef3c7'), wx.Colour('#fcd34d')),
                'error': (wx.Colour('#b42318'), wx.Colour('#fee4e2'), wx.Colour('#fecaca')),
            }
        else:
            surface = _blend(bg, wx.Colour('#ffffff'), 0.06)
            border = _blend(bg, text, 0.20)
            muted = _blend(text, bg, 0.38)
            tones = {
                'neutral': (muted, surface, border),
                'accent': (wx.Colour('#8ab4f8'), wx.Colour('#1c2f4d'), wx.Colour('#2e4d7d')),
                'success': (wx.Colour('#7ee2b8'), wx.Colour('#123628'), wx.Colour('#215c45')),
                'warning': (wx.Colour('#f7c66b'), wx.Colour('#3d2d10'), wx.Colour('#6b4f1c')),
                'error': (wx.Colour('#ff9b9b'), wx.Colour('#421a1a'), wx.Colour('#752d2d')),
            }
        return cls(light, bg, surface, border, text, muted, tones)


class Badge(wx.Panel):
    """Anti-aliased rounded pill label with optional semantic status dot."""

    def __init__(self, parent, text, palette, *, tone='neutral', dot=False, bold=True):
        super().__init__(parent, style=wx.BORDER_NONE)
        self.SetBackgroundStyle(wx.BG_STYLE_PAINT)
        self._palette = palette
        self._text = text
        self._tone = tone
        self._dot = dot
        font = self.GetFont()
        size = max(8, font.GetPointSize() - 1)
        font.SetPointSize(size)
        if bold:
            font = font.Bold()
        self.SetFont(font)
        self._pad_x = 10
        self._pad_y = 4
        self._dot_r = 3
        self.Bind(wx.EVT_PAINT, self._on_paint)
        self._update_size()

    def set_state(self, text, tone=None, *, dot=None, tooltip=None):
        changed = text != self._text
        self._text = text
        if tone is not None and tone != self._tone:
            self._tone = tone
            changed = True
        if dot is not None and dot != self._dot:
            self._dot = dot
            changed = True
        if tooltip is not None:
            self.SetToolTip(tooltip)
        if changed:
            self._update_size()
            self.Refresh()

    def _update_size(self):
        dc = wx.ClientDC(self)
        dc.SetFont(self.GetFont())
        tw, th = dc.GetTextExtent(self._text or ' ')
        dot_space = (self._dot_r * 2 + 6) if self._dot else 0
        w = tw + dot_space + self._pad_x * 2
        h = th + self._pad_y * 2
        self.SetMinSize((w, h))
        self.InvalidateBestSize()

    def DoGetBestSize(self):
        return self.GetMinSize()

    def _on_paint(self, event):
        dc = wx.AutoBufferedPaintDC(self)
        parent_bg = self.GetParent().GetBackgroundColour()
        if not parent_bg.IsOk():
            parent_bg = self._palette.bg
        dc.SetBackground(wx.Brush(parent_bg))
        dc.Clear()

        w, h = self.GetClientSize()
        fg, fill, border = self._palette.tones.get(self._tone, self._palette.tones['neutral'])
        radius = min(6.0, h / 2.0)

        gc = wx.GraphicsContext.Create(dc)
        if gc:
            gc.SetBrush(gc.CreateBrush(wx.Brush(fill)))
            gc.SetPen(gc.CreatePen(wx.Pen(border, 1)))
            gc.DrawRoundedRectangle(0.5, 0.5, max(1, w - 1), max(1, h - 1), radius)
            x = self._pad_x
            if self._dot:
                gc.SetBrush(gc.CreateBrush(wx.Brush(fg)))
                gc.SetPen(wx.TRANSPARENT_PEN)
                gc.DrawEllipse(x, (h - self._dot_r * 2) / 2.0, self._dot_r * 2, self._dot_r * 2)
                x += self._dot_r * 2 + 6
            gc.SetFont(self.GetFont(), fg)
            _, th = gc.GetTextExtent(self._text)
            gc.DrawText(self._text, x, (h - th) / 2.0)
        else:
            dc.SetBrush(wx.Brush(fill))
            dc.SetPen(wx.Pen(border, 1))
            dc.DrawRoundedRectangle(0, 0, w, h, int(radius))
            x = self._pad_x
            if self._dot:
                dc.SetBrush(wx.Brush(fg))
                dc.SetPen(wx.TRANSPARENT_PEN)
                dc.DrawCircle(x + self._dot_r, h // 2, self._dot_r)
                x += self._dot_r * 2 + 6
            dc.SetFont(self.GetFont())
            dc.SetTextForeground(fg)
            _, th = dc.GetTextExtent(self._text)
            dc.DrawText(self._text, x, (h - th) // 2)


class Banner(wx.Panel):
    """Full-width semantic alert strip with left accent bar."""

    def __init__(self, parent, text, palette, *, tone='warning'):
        super().__init__(parent)
        self.SetBackgroundStyle(wx.BG_STYLE_PAINT)
        self._palette = palette
        self._tone = tone
        fg, fill, border = palette.tones.get(tone, palette.tones['warning'])
        self.SetBackgroundColour(fill)
        self._accent = fg
        self._border = border
        sizer = wx.BoxSizer(wx.HORIZONTAL)
        sizer.AddSpacer(10)
        self.label = wx.StaticText(
            self, label='', style=wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE,
        )
        self.label.SetForegroundColour(fg)
        self.label.SetFont(self.label.GetFont().Bold())
        sizer.Add(self.label, 1, wx.ALIGN_CENTER_VERTICAL | wx.TOP | wx.BOTTOM | wx.RIGHT, 7)
        self.SetSizer(sizer)
        self.set_text(text)
        self.Bind(wx.EVT_PAINT, self._on_paint)

    def set_text(self, text):
        self.label.SetLabelText(text)
        dc = wx.ClientDC(self.label)
        dc.SetFont(self.label.GetFont())
        _, th = dc.GetTextExtent(text or ' ')
        self.label.SetMinSize((1, th + 2))
        self.label.SetToolTip(text)
        self.SetToolTip(text)
        self.Layout()
        self.Refresh()

    def _on_paint(self, event):
        dc = wx.AutoBufferedPaintDC(self)
        w, h = self.GetClientSize()
        _, fill, _ = self._palette.tones.get(self._tone, self._palette.tones['warning'])
        dc.SetBrush(wx.Brush(fill))
        dc.SetPen(wx.TRANSPARENT_PEN)
        dc.DrawRectangle(0, 0, w, h)
        # Left semantic accent stripe + subtle bottom hairline
        dc.SetBrush(wx.Brush(self._accent))
        dc.DrawRectangle(0, 0, 4, h)
        dc.SetPen(wx.Pen(self._border, 1))
        dc.DrawLine(0, h - 1, w, h - 1)


def block_mouse_wheel(*controls):
    """Prevent accidental mouse-wheel edits on input controls; forward scroll to parent ScrolledWindow."""
    for ctrl in controls:
        def _on_wheel(evt, widget=ctrl):
            rot = evt.GetWheelRotation()
            if rot:
                parent = widget.GetParent()
                while parent is not None:
                    if isinstance(parent, wx.ScrolledWindow):
                        step = evt.GetLinesPerAction() or 3
                        parent.ScrollLines(-step if rot > 0 else step)
                        break
                    parent = parent.GetParent()

        ctrl.Bind(wx.EVT_MOUSEWHEEL, _on_wheel)


def sized_button(parent, label, *, tooltip=None, pad_x=24, min_height=28, compact=False):
    """Create a native button guaranteed to fit its label cleanly on GTK3/macOS."""
    btn = wx.Button(parent, label=label, style=wx.BU_EXACTFIT if compact else 0)
    dc = wx.ClientDC(btn)
    dc.SetFont(btn.GetFont())
    tw, th = dc.GetTextExtent(label)
    best = btn.GetBestSize()
    btn.SetMinSize((max(best.width, tw + pad_x), max(best.height, th + 12, min_height)))
    if tooltip:
        btn.SetToolTip(tooltip)
    return btn


def section_header(parent, title, palette):
    """Clean bold section title with a subtle divider line (no bulky StaticBox frame)."""
    sizer = wx.BoxSizer(wx.VERTICAL)
    label = wx.StaticText(parent, label='')
    label.SetLabelText(title)
    font = label.GetFont().Bold()
    label.SetFont(font)
    label.SetForegroundColour(palette.text)
    sizer.Add(label, 0, wx.BOTTOM, 3)
    line = wx.StaticLine(parent, style=wx.LI_HORIZONTAL)
    sizer.Add(line, 0, wx.EXPAND | wx.BOTTOM, 5)
    return sizer


class LayerPickerDialog(wx.Dialog):
    """Checkbox picker for enabled non-default board layers."""

    def __init__(self, parent, pickable, current_csv):
        super().__init__(parent, title='Select Additional Gerber Layers',
                         size=(420, 420), style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
        self._pickable = list(pickable)
        selected_set = {item.strip() for item in current_csv.split(',') if item.strip()}

        layout = wx.BoxSizer(wx.VERTICAL)
        intro = wx.StaticText(self, label='')
        intro.SetLabelText(
            'Choose enabled non-default layers to include in the Gerber archive.\n'
            'Non-empty F.Cavity / B.Cavity / F.Stiffener / B.Stiffener layers are always auto-included.'
        )
        intro.Wrap(380)
        layout.Add(intro, 0, wx.ALL, 12)

        choices = []
        checked = []
        for idx, (display_name, std_name, occupied) in enumerate(self._pickable):
            tag = 'non-empty' if occupied else 'empty'
            suffix = f' ({std_name} · {tag})' if display_name != std_name else f' ({tag})'
            choices.append(display_name + suffix)
            if display_name in selected_set or std_name in selected_set:
                checked.append(idx)

        self.checklist = wx.CheckListBox(self, choices=choices)
        for idx in checked:
            self.checklist.Check(idx, True)
        layout.Add(self.checklist, 1, wx.EXPAND | wx.LEFT | wx.RIGHT, 12)

        quick = wx.BoxSizer(wx.HORIZONTAL)
        btn_non_empty = wx.Button(self, label='Select Non-Empty')
        btn_clear = wx.Button(self, label='Clear')
        btn_non_empty.Bind(wx.EVT_BUTTON, self._on_select_non_empty)
        btn_clear.Bind(wx.EVT_BUTTON, self._on_clear)
        quick.Add(btn_non_empty, 0, wx.RIGHT, 6)
        quick.Add(btn_clear, 0)
        quick.AddStretchSpacer(1)
        ok_btn = wx.Button(self, wx.ID_OK, label='Apply')
        cancel_btn = wx.Button(self, wx.ID_CANCEL, label='Cancel')
        ok_btn.SetDefault()
        quick.Add(cancel_btn, 0, wx.RIGHT, 6)
        quick.Add(ok_btn, 0)
        layout.Add(quick, 0, wx.EXPAND | wx.ALL, 12)

        self.SetSizer(layout)
        self.CentreOnParent()

    def _on_select_non_empty(self, event):
        for idx, (_, _, occupied) in enumerate(self._pickable):
            self.checklist.Check(idx, occupied)

    def _on_clear(self, event):
        for idx in range(len(self._pickable)):
            self.checklist.Check(idx, False)

    def selected_csv(self):
        names = [self._pickable[idx][0] for idx in self.checklist.GetCheckedItems()]
        return ', '.join(names)
