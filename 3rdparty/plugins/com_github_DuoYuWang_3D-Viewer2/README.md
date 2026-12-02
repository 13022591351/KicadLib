# 3D-Viewer2

Interactive 3D Rigid-Flex, Controlled-Depth Cavity & Mechanical Assembly Viewer
and native B-Rep STEP AP214 exporter for KiCad 8–10 (by **DuoYuWang**, MIT License). The
PCB toolbar plugin and standalone CLI share the same `viewer2-config.json` project
settings, layer conventions, bend math, and stackup model. Geometry lives on
ordinary KiCad user layers; all bend angles, cavity depths, stiffener
thicknesses, and external 3D model transforms are stored separately in JSON keyed
by KiCad shape UUID so the source `.kicad_pcb` is never modified by the plugin.

## Requirements and startup

- KiCad 8.0–10.x with `pcbnew` and `wxPython`.
- `PyOpenGL` and `numpy` in KiCad's Python environment for the 3D viewer and CAD
  measurement engine.
- Optional `zstandard` in KiCad's Python environment for extracting compressed
  KiCad 9/10 `kicad-embed://` 3D models.
- An external Python 3 interpreter (separate from KiCad's embedded Python) with:
  - `cascadio` + `trimesh` and/or `cadquery-ocp` (`OCP`) for background STEP
    component tessellation (`step_worker.py`).
  - `cadquery-ocp` (`OCP`) for native B-Rep STEP AP214 assembly export
    (`step_export_cli.py`).

KiCad links its own system OpenCASCADE runtime globally; loading `OCP` or
`cascadio` inside KiCad's process causes an OCCT ABI crash. Both STEP preview
tessellation and STEP AP214 export therefore run exclusively in isolated
external Python subprocesses with a sanitized environment (`PYTHONHOME`,
`LD_LIBRARY_PATH`, `DYLD_LIBRARY_PATH`, and `KICAD_RUN_FROM_BUILD_DIR` stripped,
`PYTHONUTF8=1`). `VIEWER2_PYTHON` (or fallback `EXPORT_TOOLKIT_VIEWER2_PYTHON`)
may be set to select a specific external Python executable.

Keep this directory in KiCad's third-party `plugins/` directory with
`resources/icon.png` intact. Refresh action plugins (**Tools → External Plugins
→ Refresh Plugins**) or reopen the PCB Editor to find **3D-Viewer2** on
the toolbar and External Plugins menu.

Clicking the toolbar button opens the viewer window immediately and runs PCB
parsing, 3D mesh generation, and STEP model loading asynchronously so KiCad
remains responsive. If the open PCB has unsaved edits in KiCad, a non-blocking
notice appears above the viewport reminding you to press `Ctrl+S` and click
**Refresh PCB**. Re-clicking the toolbar button raises and refreshes the
existing window (even if hidden or minimized, or loads the newly active PCB if
you switched boards). Set `VIEWER2_DEV=1` in the environment to hot-reload
plugin modules on each open; in normal use modules stay loaded so topology and
3D model caches persist.

You can also launch the viewer standalone or run headless STEP export from the
command line:

```sh
# Standalone 3D viewer (no KiCad GUI required)
python3 /path/to/com_github_DuoYuWang_3D-Viewer2/viewer.py /path/to/Board.kicad_pcb

# Headless native B-Rep STEP AP214 export (requires OCP in external Python)
python3 /path/to/com_github_DuoYuWang_3D-Viewer2/step_export_cli.py \
  /path/to/Board.kicad_pcb /path/to/Board_lite.step --profile lite
```

The interface uses English. The viewer never writes to `.kicad_pcb`,
`.kicad_pro`, `.kicad_sch`, or `.kicad_prl`. Clicking a fold, cavity, or
stiffener card in the sidebar highlights it in 3D and selects and focuses the
matching `PCB_SHAPE` in the live KiCad PCB Editor without modifying the board.

## Layer conventions

Graphic geometry is drawn on KiCad user layers resolved dynamically by layer
alias from the board's `(layers ...)` table — or mapped directly to any existing
canonical/technical layer (such as `User.3`–`User.9`, `Dwgs.User`, `Eco1.User`)
via **Layer Mapping...** in the **Flex & Cavity** tab without renaming board
layers. Default aliases are never hardcoded to `User.1` or `User.2` so they do
not collide with `Export-Toolkit`'s `Fab.EdgeCuts` / `Fab.VCut` layers.

| Layer alias | Role | Expected shapes |
| --- | --- | --- |
| `Flex.Fold` | Bend zones | Solid-filled rectangles, rotated rectangles, or trapezoids (`gr_rect` / `gr_poly`; closed outlines used if no filled shapes exist). Optional `gr_line` centerline (may extend past both sides of the polygon) sets the exact hinge axis. |
| `F.Cavity` | Top controlled-depth cavities / rigid-flex cutouts | Any fillable or closed shape milled inward from the top surface (`F.Cu` side): `gr_rect` (sharp or rounded `radius`), `gr_poly` (with arcs/Beziers), `gr_circle`, closed `gr_line`/`gr_arc`/`gr_curve` Bezier loops, non-copper KiCad `(zone ...)`, or footprint `fp_*` shapes. |
| `B.Cavity` | Bottom controlled-depth cavities / rigid-flex cutouts | Same supported shapes milled inward from the bottom surface (`B.Cu` side). |
| `F.Stiffener` | Top external stiffener plates | Any fillable or closed shape (rectangles with `radius`, irregular/curved polygons, circles, Bezier loops, zones, `fp_*`) bonded onto the local top surface; nested polygons act as cutouts. |
| `B.Stiffener` | Bottom external stiffener plates | Same supported shapes bonded onto the local bottom surface; nested polygons act as cutouts. |

Board text on these layers is ignored; bend angles, names, cavity depths, and
stiffener thicknesses are configured in the viewer or `viewer2-config.json`.
`Edge.Cuts` outlines and internal cutouts are parsed uniformly across board-level
and footprint-level lines, arcs, cubic Bezier curves (`gr_curve` / `fp_curve`),
rectangles (including rounded `radius`), polygons, and circles, together with
circular and oval/slotted pad drills. Copper layers and total thickness are
read from `(setup (stackup ...))` (falling back to `(general (thickness ...))`
and inferred layers when no explicit stackup is present).

Continuous and multi-fold layouts (S-bend, double-90° U-bend, accordion, and 3D
orthogonal multi-folds) are supported via planar subdivision and BFS fold
recipes from an anchor region.

## Configuration (`viewer2-config.json`)

`<pcb_dir>/viewer2-config.json` lives beside the `.kicad_pcb` file. It is loaded
automatically by both the viewer and `step_export_cli.py`, and saved atomically
via temporary file + `fsync` + `os.replace`. Unknown user keys are preserved
across saves. If the file contains invalid JSON on load, it is backed up to
`viewer2-config.json.corrupt` and defaults are restored.

| JSON key | Default | Meaning |
| --- | --- | --- |
| `schema_version` | `2` | Config schema version |
| `board_thickness` | `1.6` | Fallback board thickness in `mm` (updated from PCB stackup / general thickness) |
| `marker_layer` | `"Flex.Fold"` | Layer alias or canonical name for bend markers |
| `cavity_layer_top` | `"F.Cavity"` | Top cavity layer |
| `cavity_layer_bottom` | `"B.Cavity"` | Bottom cavity layer |
| `stiffener_layer_top` | `"F.Stiffener"` | Top stiffener layer |
| `stiffener_layer_bottom` | `"B.Stiffener"` | Bottom stiffener layer |
| `show_3d_models` | `true` | Render footprint 3D models in the viewer (and CLI STEP export default) |
| `show_dnp_models` | `false` | Include 3D models of footprints marked Do Not Populate (`dnp`) |
| `show_unspecified_models` | `true` | Include 3D models of footprints with Unspecified fabrication type (fiducials, shields, mounting hardware) |
| `show_copper_zones` | `true` | Render filled copper pours in the viewer |
| `step_drill_origin` | `false` | Default STEP export coordinate origin (`true` = KiCad Drill & Place `aux_axis_origin`, `false` = PCB Sheet `(0, 0)`) |
| `board_opacity` | `1.0` | Board substrate opacity (`0.0`–`1.0`; `0` hides substrate to inspect copper) |
| `models_opacity` | `1.0` | 3D component model opacity (`0.0`–`1.0`) |
| `display_style` | `"shaded"` | `"shaded"`, `"shaded_edges"`, `"hlr"`, or `"wireframe"` |
| `background_theme` | `"light"` | `"light"` (reads your KiCad 3D Viewer backdrop gradient) or `"dark"` |
| `min_bend_radius_factor` | `6.0` | Minimum allowed bend radius multiplier (`R_min = factor * local_thickness`) |
| `bend_subdivisions` | `16` | Strip subdivisions per bend zone (`1`–`64`) |
| `stackup_overrides` | omitted | Optional per-layer `thickness`, `material`, and `is_flex` overrides |
| `cavities` | omitted | Per-cavity map keyed by KiCad UUID (`name`, `side`, `depth_mm`, `is_flex`, `enabled`) |
| `stiffeners` | omitted | Per-stiffener map keyed by KiCad UUID (`name`, `side`, `thickness_mm`, `enabled`) |
| `folds` | omitted | Per-fold map keyed by KiCad UUID (`name`, `angle_degrees`) |
| `external_models` | omitted | Attached external STEP/WRL assemblies (`id`, `name`, `path`, `enabled`, `opacity`, `offset`, `rotate`, `scale`) |

Use **Layer Mapping...** in the **Flex & Cavity** tab to pick custom layers via
dropdown (saved directly into `viewer2-config.json`), or click **Config JSON...**
to inspect, format, edit, and immediately re-apply `viewer2-config.json`.

## 3D Viewer interface and controls

The window splits into a 3D viewport pane on the left and a 3-tab control
sidebar on the right, with **Refresh PCB** and **Export STEP (AP214)...** pinned
at the bottom of the sidebar.

### Heads-up toolbar and rendering

The top bar provides camera presets (**Iso**, **Top**, **Bot**, **Front**,
**Side**), a SolidWorks-style display mode dropdown (**Shaded**, **Shaded +
Edges**, **Hidden Lines**, **Wireframe**), toggles for **Ortho**, **Section**,
and **Measure**, a **Snapshot** PNG capture button, an async activity gauge, and
live scene dimensions. The bottom strip displays stackup summary and triangle
count.

Rendering uses hardware MSAA (`8x → 4x → 0x`) with an 8-bit stencil buffer,
HiDPI framebuffer scaling, camera-adapted Near/Far clip planes, crease-angle
smooth vertex normals, and a GLSL 120 lighting shader matched to KiCad's OpenGL
3D Viewer. In **KiCad Light** mode, the vertical backdrop gradient is read
from KiCad's `colors/user.json` across Linux (`$XDG_CONFIG_HOME/kicad` or
`~/.config/kicad`), Windows (`%APPDATA%\kicad`), and macOS
(`~/Library/Preferences/kicad`) for KiCad `7.0`–`10.99`. Translucent layers are
sorted back-to-front along the view axis with single-layer Depth-Primed Glass
and stencil-guarded multi-layer transparency so internal triangles do not
double-blend while Ghost PCBs and translucent enclosures never occlude inner
boards or bottom-side components.

### Mouse and keyboard shortcuts

| Input | Action |
| --- | --- |
| Left drag | Orbit camera |
| Middle drag | Pan along screen plane |
| Middle double-click | Frame / fit entire assembly |
| Right drag / Wheel | Smooth zoom (supports high-resolution touchpads) |
| `F` or `Home` | Fit view to assembly |
| `Space` | Reset to Isometric view (skipped when a sidebar control has focus) |
| `O` | Toggle Orthographic / Perspective projection |
| `M` | Toggle CAD Measure mode |
| `Z` / `Shift+Z` | Top / Bottom view |
| `X` / `Shift+X` | Right / Left side view |
| `Y` / `Shift+Y` | Front / Back view |
| `Esc` | Clear active measurement → exit Measure mode → clear 3D & sidebar selection highlight |

### Sidebar tabs

1. **Flex & Cavity**:
   - **Layer Mapping... / Config JSON...**: Map Bend Zones, Top/Bottom Cavities,
     and Top/Bottom Stiffeners to any KiCad layer (with or without custom layer
     aliases, or `(Disabled)`), or edit `viewer2-config.json` directly.
   - **Bend Zones (`Flex.Fold`)**: Per-fold angle spinbox (`-360°` to `+360°`),
     `-180° / -90° / 0° / +90° / +180°` presets, rename (`✎`), 3D/KiCad
     cross-probe locate (`◎`), and live status dot.
   - **Cavities (`F.Cavity` / `B.Cavity`)**: Inline cards matching Bend Zones —
     enable/disable checkbox, live overlap status dot, side/name label,
     3D/KiCad cross-probe locate (`◎`), rename (`✎`), direct milling depth
     spinbox (`mm`), `PI (Flex)` vs `FR4` material toggle, and `25% / 50% / 75%`
     board-thickness depth presets.
   - **Stiffeners (`F.Stiffener` / `B.Stiffener`)**: Automatically hidden when
     none are present; inline cards matching Bend Zones and Cavities with
     enable/disable checkbox, live conflict status dot, side/name label,
     3D/KiCad highlight (`◎`), rename (`✎`), direct thickness spinbox (`mm`),
     and `0.15 / 0.2 / 0.3 / 0.5 / 1.0 mm` thickness presets.
   - **Validation**: Live error/warning count and full rule diagnostics list.
2. **Models**:
   - Click **Add STEP / VRML...** to attach one or more external mechanical
     parts (enclosures, brackets, heatsinks) stored relative to the PCB
     directory when inside the project tree.
   - Each model renders as an inline card matching Bend Zones and Cavities:
     show/hide checkbox, live load-status dot (cached by path, size, and mtime),
     model name, one-click **Center on PCB** (`◎`), rename (`✎`), **Transform 3D
     Model** dialog (`⚙` for `X/Y/Z` offset, `Rx/Ry/Rz` rotation, and scale),
     remove (`✕`), plus an individual opacity spinbox (`5%`–`100%`) and
     `20% / 40% / 70% / 100%` opacity presets.
3. **View**:
   - Independent real-time **Board Body** (`0%`–`100%`) and **3D Models**
     (`0%`–`100%`) opacity sliders plus **Solid**, **X-Ray PCB**, **Ghost ICs**,
     and **All Ghost** presets.
   - Display Style radio buttons, **KiCad Light** / **Dark Studio** backdrop
     selector, and geometry layer toggles (**Apply Bend**, **3D Models**,
     **DNP Models**, **Unspecified Models**, **Traces**, **Copper Pours**,
     **Pads**, **Stiffeners**). **DNP Models** and **Unspecified Models** are
     enabled whenever **3D Models** is checked.

## CAD Measure and Section View

**Section** opens an inline clipping-plane bar with **X / Y / Z** axis choice,
position slider (`mm`), **Flip**, and **Mid** controls. The active section plane
clips rendered geometry, selection highlights, and CAD Measure picks consistently.

**Measure** opens the SolidWorks-style 3D measurement bar (`cad_measure.py`):

- **Pick modes**: **Auto** (smart priority across hole axes, vertices, edges,
  cylinders, and planar faces), **Point**, **Edge**, **Face**, and **Axis**.
- **Pairwise measurements**: Exact analytic distance, angle, parallelism,
  coaxiality, and minimum clearance across all 10 combinations of
  `{Point, Edge, Face, Axis}`, plus single-entity inspection (`Ø`/`R`, edge
  length `L`, planar face area, or XYZ coordinates).
- **On-canvas callouts**: Direct 3D dimension line with arrowheads, aligned
  right-angle indicator, and optional color-coded orthogonal `dX` (red), `dY`
  (green), and `dZ` (blue) projection legs with HiDPI non-overlapping screen
  badges.
- **Performance**: Spatial 30-bit Morton-code triangle sorting, 256-triangle
  chunk AABB slab culling, and vectorized NumPy CSR adjacency / sharp-edge
  indexing are prebuilt once per mesh epoch on a background thread so hover
  picking stays responsive on large assemblies.

## Design rule validation

Validation (`validation.py`) runs automatically after each mesh build or fold
update and checks:

1. **Fold–Stiffener conflicts** (`error`): Bend zone strictly overlaps solid
   material of an enabled stiffener (cutouts are respected; flush touching is
   allowed).
2. **Cavity overlap depth conflicts** (`error`): Overlapping enabled top and
   bottom cavities whose combined depth meets or exceeds board thickness.
3. **Rigid-flex zone checks** (`error`): Active fold (`|angle| >= 0.1°`) located
   outside any `FLEX` region on a rigid-flex board.
4. **Minimum bend radius** (`error` / `warning` / `info`): Live radius
   `R = W / |angle_rad|` compared against `min_bend_radius_factor * local_thickness`
   at the fold center (reflecting any local cavity thinning).
5. **Components in bend zones** (`warning`): Footprint bounding box overlaps a
   bend zone.

Each fold status dot shows **red** (conflict, rigid bend, or `< 0.5 * R_min`),
**yellow** (`< R_min`), or **green** (`>= R_min`).

## STEP AP214 export (GUI and CLI)

**Export STEP (AP214)...** performs a **WYSIWYG** export directly from the active
3D viewport: it snapshots live bend angles, enabled cavities and stiffeners,
attached external models, flat/bent state, and active **View** visibility toggles
(`3D Models`, `DNP Models`, `Unspecified Models`, `Stiffeners`, and `Copper Pours`)
into a temporary JSON state file, lets you choose between **PCB Sheet Origin
`(0, 0)`** and KiCad's **Drill & Place Origin (`aux_axis_origin`)** (persisted in
`step_drill_origin`), and launches `step_export_cli.py` in the isolated external
Python interpreter with a cancellable progress dialog.

| Export item | Lite (default) | Full |
| --- | --- | --- |
| Extruded flat board / rigid / flex / cavity B-Rep solids with true holes | On | On |
| Sewn curved B-Rep bend strips | On | On |
| Enabled external stiffeners (`F.Stiffener` / `B.Stiffener`) as B-Rep solids | On (WYSIWYG / `--stiffeners`) | On (WYSIWYG / `--stiffeners`) |
| Native B-Rep 3D footprint `.step` models (honoring DNP & Unspecified filters) | On (WYSIWYG / `--3d-models`) | On (WYSIWYG / `--3d-models`) |
| Enabled external mechanical STEP models from `viewer2-config.json` | On | On |
| Copper pads, traces, and filled copper pours | Off | On |

Outputs use standard right-handed CAD coordinates `(x - ox, -(y - oy), z)`
relative to the chosen origin `(ox, oy)` (`(0, 0)` for Sheet Origin or KiCad
`aux_axis_origin` for Drill & Place Origin) with XCAF colors and UTF-8 product
names. Non-uniform component scaling is handled via `gp_GTrsf`. Non-ASCII output
paths on Windows are written through an ASCII staging path and moved atomically.

CLI options for `step_export_cli.py`:

```sh
python3 step_export_cli.py <input.kicad_pcb> <output.step> [options]

Options:
  --profile {lite,full}   Export preset (default: lite)
  --flat / --no-flat      Export flat (unbent) or bent board
  --subdivisions N        Bend zone subdivisions (default: from config or 16)
  --traces / --no-traces  Include or exclude copper traces
  --pads / --no-pads      Include or exclude copper pads
  --copper-pours / --no-copper-pours
                          Include or exclude filled copper pours
  --3d-models / --no-3d-models
                          Include or exclude 3D component STEP models
  --dnp / --no-dnp        Include or exclude DNP footprint 3D models
  --unspecified / --no-unspecified
                          Include or exclude Unspecified footprint 3D models
  --stiffeners / --no-stiffeners
                          Include or exclude external stiffeners
  --drill-origin / --sheet-origin
                          Use KiCad Drill & Place origin (aux_axis_origin) or PCB Sheet (0, 0)
  --marker-layer LAYER    Override bend marker layer (default: Flex.Fold)
  --state-json PATH       Live viewer state JSON (used internally by GUI)
```

Export behavior across entry points:

- **Direct CLI** (`step_export_cli.py`): Reads project defaults from
  `viewer2-config.json` (`show_3d_models`, `show_dnp_models`,
  `show_unspecified_models`, `step_drill_origin`, bend angles, cavities,
  stiffeners, and external models) unless explicitly overridden by CLI flags.
- **GUI Export** (**Export STEP (AP214)...**): Uses **WYSIWYG** live viewport
  toggles and fold/cavity/stiffener state via `--state-json`, plus the dialog's
  Lite/Full mode, Flat toggle, and Coordinate Origin choice.
- **`Export-Toolkit` integration**: Invokes `step_export_cli.py` with
  `--3d-models --no-dnp --no-unspecified --drill-origin` to match standard
  fabrication and pick-and-place MCAD handoff conventions.

Exit code is `0` on success and `1` on missing dependencies, missing inputs, or
export failure.

## 3D model loading and caching

- **STEP / STP preview**: All unique uncached component and external STEP files
  are tessellated in a single `step_worker.py` subprocess batch and cached under
  `${XDG_CACHE_HOME:-~/.cache}/kicad_viewer2/models/` as `.npz` files keyed by
  canonical path, size, mtime, and tessellation tolerance.
- **VRML (`.wrl`)**: Parsed directly by the built-in VRML 1.0 & 2.0 scene-graph
  parser (`model_loader.py`) supporting `#` comments, `Separator`, `Transform`,
  `DEF`/`USE` instancing, `Material.diffuseColor`, and KiCad's `2.54 mm`
  (0.1-inch) scale.
- **Path resolution**: Expands KiCad `${VAR}` variables from
  `<project>.kicad_pro` (`text_variables`), `kicad_common.json`
  (`environment.vars`), process environment, `KIPRJMOD`, and standard KiCad
  8/9/10 3D model directories; extracts `kicad-embed://` assets into
  content-addressed files under `models/embedded/`.

## Module structure

| File | Purpose |
| --- | --- |
| `__init__.py`, `plugin.py` | KiCad ActionPlugin registration and window lifecycle |
| `viewer.py` | wxPython + OpenGL 3D Viewer UI, shaders, transparency, section & export dialog |
| `cad_measure.py` | Morton-chunked raycaster, CSR topology, feature picking & 10-pair CAD measurement |
| `kicad_parser.py` | Pure-Python KiCad `.kicad_pcb` S-expression parser |
| `geometry.py` | Board outlines, cutouts, pads, oval drills, traces, and component extraction |
| `config.py` | Atomic `viewer2-config.json` persistence and corruption recovery |
| `stackup.py`, `stiffener.py` | Master stackup, controlled-depth cavities, and external stiffener extraction |
| `markers.py` | `Flex.Fold` bend polygon and centerline detection |
| `planar_subdivision.py`, `earcut.py` | Planar graph region splitting, BFS fold recipes, and Mapbox Earcut triangulation |
| `bend_transform.py` | Cylindrical/planar multi-fold 2D→3D coordinate and normal transforms |
| `mesh.py` | Grouped 3D mesh generation, smooth crease normals, feature edges, and highlights |
| `validation.py` | Flex, rigid-flex, stiffener, cavity, and bend-radius design checks |
| `model_loader.py`, `step_worker.py` | Crash-proof STEP subprocess tessellation, native VRML parser, and disk/LRU cache |
| `step_export.py`, `step_export_cli.py` | Pure-OCP B-Rep STEP AP214 XCAF assembly exporter and CLI |

## KiCad compatibility

Target: KiCad 8.0–10.x (tested on KiCad 10). See [LICENSE](LICENSE) for license
information.
