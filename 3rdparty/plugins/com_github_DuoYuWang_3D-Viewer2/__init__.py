"""
3D-Viewer2 — KiCad Rigid-Flex, Cavity & Assembly 3D Viewer + STEP AP214 Exporter.

Registers a single clean action button in KiCad PCB Editor:
  - 3D-Viewer2 : Interactive 3D Rigid-Flex & Cavity Viewer + native B-Rep STEP AP214 exporter
"""

__version__ = "2.0.0"
__author__ = "DuoYuWang"

import sys

if "pcbnew" in sys.modules:
    try:
        from .plugin import OpenViewerAction

        OpenViewerAction().register()

    except Exception as e:
        import os
        import tempfile
        import traceback

        plugin_dir = os.path.dirname(os.path.realpath(__file__))
        log_file = os.path.join(plugin_dir, "viewer2_error.log")
        log_text = f"Error: {repr(e)}\n\n{traceback.format_exc()}"
        try:
            with open(log_file, "w", encoding="utf-8") as f:
                f.write(log_text)
        except OSError:
            log_file = os.path.join(tempfile.gettempdir(), "viewer2_error.log")
            try:
                with open(log_file, "w", encoding="utf-8") as f:
                    f.write(log_text)
            except OSError:
                pass

        try:
            import pcbnew
            import wx

            class Viewer2Error(pcbnew.ActionPlugin):
                def defaults(self):
                    self.name = "3D-Viewer2 - ERROR"
                    self.category = "3D Viewer"
                    self.description = "Error loading 3D-Viewer2 plugin"

                def Run(self):
                    wx.MessageBox(
                        f"There was an error loading the 3D-Viewer2 plugin.\n\nCheck log:\n{log_file}",
                        "3D-Viewer2 Error",
                        wx.OK | wx.ICON_ERROR,
                    )

            Viewer2Error().register()
        except Exception:
            pass
