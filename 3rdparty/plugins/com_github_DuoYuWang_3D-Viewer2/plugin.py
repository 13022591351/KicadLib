"""
3D-Viewer2 — Action Plugin Registration.

Registers a single clean toolbar button in KiCad PCB Editor:
  - 3D-Viewer2 : Instant-open 3D Rigid-Flex, Cavity & Mechanical Assembly Viewer
    with async 3D loading, live PCB selection cross-probing, CAD measurement,
    pure JSON config, and AP214 STEP export.
"""

import importlib
import os
import sys
import pcbnew
import wx

PLUGIN_DIR = os.path.dirname(os.path.abspath(__file__))
if not __package__ and PLUGIN_DIR not in sys.path:
    sys.path.append(PLUGIN_DIR)

_viewer_frame = None


def maybe_reload_plugin_modules():
    """
    Hot-reload plugin modules ONLY when `VIEWER2_DEV=1` is set.
    In normal usage, modules stay loaded so 2D topology & 3D STEP model caches persist.
    """
    if not __package__ or os.environ.get("VIEWER2_DEV") != "1":
        return

    for name in (
        "kicad_parser", "config", "earcut", "planar_subdivision",
        "geometry", "stackup", "markers", "bend_transform",
        "stiffener", "validation", "model_loader", "step_worker",
        "mesh", "cad_measure", "step_export", "viewer",
    ):
        full_name = f"{__package__}.{name}"
        if full_name in sys.modules:
            try:
                importlib.reload(sys.modules[full_name])
            except Exception as e:
                print(f"Warning: Could not reload {full_name}: {e}")


def _find_pcb_editor_parent():
    """Find KiCad PCB Editor's top-level wx.Frame so Viewer2Frame closes automatically with it."""
    try:
        candidates = []
        for win in wx.GetTopLevelWindows():
            if not win or win.IsBeingDeleted() or not isinstance(win, wx.Frame):
                continue
            if win is _viewer_frame or type(win).__name__ == "Viewer2Frame":
                continue
            wname = win.GetName() or ""
            cls_name = win.GetClassInfo().GetClassName() if win.GetClassInfo() else ""
            if "PcbFrame" in wname or "PCB_EDIT_FRAME" in wname or "PCB_EDIT_FRAME" in cls_name:
                return win
            candidates.append(win)
        for win in candidates:
            title = (win.GetTitle() or "").lower()
            if "pcb editor" in title or "pcbnew" in title:
                return win
        for win in candidates:
            if win.IsActive():
                return win
        app = wx.GetApp()
        if app is not None:
            top = app.GetTopWindow()
            if isinstance(top, wx.Frame) and not top.IsBeingDeleted() and top is not _viewer_frame:
                return top
    except Exception:
        pass
    return None


class OpenViewerAction(pcbnew.ActionPlugin):
    """Open the interactive 3D-Viewer2 window immediately (async 3D load)."""

    def defaults(self):
        self.name = "3D-Viewer2"
        self.category = "3D Viewer"
        self.description = "3D-Viewer2: Rigid-Flex, Cavity & Assembly 3D Viewer + STEP AP214 Exporter"
        self.show_toolbar_button = True
        png_icon = os.path.join(PLUGIN_DIR, "resources", "icon.png")
        svg_icon = os.path.join(PLUGIN_DIR, "resources", "viewer2.svg")
        icon_path = png_icon if os.path.isfile(png_icon) else svg_icon
        self.icon_file_name = icon_path
        self.dark_icon_file_name = icon_path

    def Run(self):
        global _viewer_frame
        try:
            board = pcbnew.GetBoard()
            if board is None:
                wx.MessageBox("No board is currently open.", "3D-Viewer2", wx.OK | wx.ICON_WARNING)
                return

            board_path = board.GetFileName()
            if not board_path:
                wx.MessageBox(
                    "Board has not been saved yet.\nPlease save the board first.",
                    "3D-Viewer2",
                    wx.OK | wx.ICON_WARNING,
                )
                return

            is_modified = bool(board.IsModified())

            if _viewer_frame is not None:
                try:
                    if _viewer_frame and not _viewer_frame.IsBeingDeleted():
                        if not _viewer_frame.IsShown():
                            _viewer_frame.Show(True)
                        if _viewer_frame.IsIconized():
                            _viewer_frame.Iconize(False)
                        _viewer_frame.Raise()
                        _viewer_frame.SetFocus()
                        _viewer_frame.set_pcb_unsaved_warning(is_modified)
                        prev_path = _viewer_frame.pcb_filepath or ""
                        if prev_path and os.path.abspath(prev_path) == os.path.abspath(board_path):
                            _viewer_frame.on_refresh(None)
                        else:
                            _viewer_frame.pcb_filepath = board_path
                            _viewer_frame.SetTitle(f"3D-Viewer2 — {os.path.basename(board_path)}")
                            _viewer_frame.start_async_pcb_load(reset_camera=True)
                        return
                    _viewer_frame = None
                except RuntimeError:
                    _viewer_frame = None

            maybe_reload_plugin_modules()

            if __package__:
                from .viewer import check_opengl_available, Viewer2Frame
            else:
                from viewer import check_opengl_available, Viewer2Frame
            if not check_opengl_available():
                return

            # Pop up the Viewer window IMMEDIATELY (<50 ms); PCB parsing + 3D STEP loading
            # run asynchronously in a background thread so KiCad never feels frozen!
            parent_win = _find_pcb_editor_parent()
            frame = Viewer2Frame(
                parent_win,
                pcb_filepath=board_path,
                async_init=True,
                pcb_unsaved=is_modified,
            )
            frame.Show()
            _viewer_frame = frame

        except Exception as e:
            import traceback
            wx.MessageBox(
                f"Error opening 3D-Viewer2:\n\n{e}\n\n{traceback.format_exc()}",
                "3D-Viewer2 - Error",
                wx.OK | wx.ICON_ERROR,
            )
