# Export-Toolkit

Production release exports for KiCad 10 on Unix-like systems (by DuoYuWang, MIT
License). The PCB toolbar and CLI share the same options and export workflow.
All PDFs, native STEP models, Gerbers, drills, IPC netlists and source POS
tables come from KiCad's native exporters. BOM and final POS `.xls` workbooks
come from PCB footprints through KiCad's Python API, with optional per-footprint
placement override fields (`Rotation Offset`, `Position Offset`, `Origin`,
`Layer Override`). Optional PDF text outlining runs after native export and
before packaging.

## Requirements and startup

- KiCad 10 with `kicad-cli` and its `pcbnew` Python module.
- `wxPython` for the toolbar dialog; the CLI does not create a window.
- `7zz` or `7z` with 7z format support.
- System `libzstd` for reading embedded drawing sheets; checked at startup.
- Poppler's `pdfunite` and `pdfinfo` for PCB/PCBA PDF assembly (`poppler-utils` on
  Debian/Ubuntu). These are checked before export when either PDF (or the Approval
  package) is selected. KiCad renders every page and drawing sheet; Poppler reads
  page sizes/counts and concatenates the vector pages. Other output selections do
  not need Poppler.
- PyMuPDF in KiCad's Python environment for PDF font deduplication, text
  outlining validation, and schematic path reuse. Checked before generating any
  selected PDF (including Fab PDFs in an SMT package or the Approval package).
  No runtime installation is attempted. Gerber/BOM/POS/STEP-only exports do not
  require it. Existing `pymupdf` or compatible `fitz` imports are supported.
- Ghostscript (`gs`, optional and recommended when **Convert PDF text to
  outlines** is enabled): outlines PDF fonts directly via `-dNoOutputFonts`
  while preserving dashed strokes, hairline widths, and RGBA PNG transparency.
  When `gs` is unavailable, Toolkit falls back to PyMuPDF SVG outlining with
  white-composited RGBA flattening. Set `EXPORT_TOOLKIT_GS` to select an
  executable or leave empty to force the PyMuPDF fallback.
- Sibling **3D-Viewer2** plugin (`step_export_cli.py`, optional, only when
  **Export STEP via 3D-Viewer2** is enabled): requires an external Python 3
  interpreter (separate from KiCad's bundled runtime) with `cadquery-ocp`
  (`OCP`) and `numpy` installed. Set `EXPORT_TOOLKIT_VIEWER2` to locate the `3D-Viewer2`
  directory or script, and `EXPORT_TOOLKIT_VIEWER2_PYTHON` (or
  `VIEWER2_PYTHON`) to select the external Python executable.

Keep this directory in KiCad's third-party `plugins/` directory and the matching
icon directory in `resources/`. Refresh action plugins or reopen the PCB Editor
to find **Export-Toolkit** on the toolbar / External Plugins menu.

Run the CLI with a Python interpreter that can import KiCad's `pcbnew`:

```sh
python3 /path/to/com_github_DuoYuWang_Export-Toolkit/cli.py check
python3 /path/to/com_github_DuoYuWang_Export-Toolkit/cli.py export \
  --project /path/to/Board/Board.kicad_pro
```

Startup checks dependencies. `EXPORT_TOOLKIT_KICAD_CLI`, `EXPORT_TOOLKIT_7Z`,
`EXPORT_TOOLKIT_GS`, `EXPORT_TOOLKIT_VIEWER2`, and
`EXPORT_TOOLKIT_VIEWER2_PYTHON` (or `VIEWER2_PYTHON`) can select executables.
The toolbar uses KiCad's embedded Python and loaded PCB.
The archiver must be installed on the system;
the plugin does not include a `bin/` directory or download executable tools.

The interface and export messages use English. The log displays native KiCad
CLI output using a temporary copy of your settings with English selected.
Your KiCad interface language, library paths and color themes are preserved.

The dialog opens with a compact header showing the project name, PCB/schematic
revision badges, and the ERC/DRC status badge (plus an immediate warning banner
if the open PCB has unsaved edits). Controls are split into two tabs:

- **Release Export**: progressive preset buttons (`PCB`, `SMT`, `PCBA` = PCB + SMT,
  `SCH` = Schematic PDF only, `Approval` = sign-off review `.7z`, `CAD` = 3D STEP
  Lite & Full, `Full` = PCBA + Schematic PDF + Approval + STEP — presets apply a
  quick bundle without locking any checkbox, so any combination can still be toggled
  freely), options grouped by engineering discipline (**PCB Fabrication** with shared
  `Fab.EdgeCuts`/`Fab.VCut` outline and custom Gerber layer **Pick...** selector
  + auto-detected `F.Cavity`/`F.Stiffener` hints; **SMT & PCBA** with
  `F.Fab`/`B.Fab` helper PDFs, `Strict MPN check`, and `PCBA PDF` + `Comment 1`;
  **Schematic**; **Approval Sign-Off**; **3D CAD (STEP)** with optional
  **3D-Viewer2** STEP backend; **General**), resizable split panes
  for Release Notes (`What's Changed`) and live colorized output, compact metric
  badges (`Steps`, `Warn`, `Err`, `Git`), **Open Folder** / **Copy Log** buttons,
  and a stage-aware progress bar with elapsed time. Both Export and ERC / DRC
  can be cancelled cleanly.
- **Board Tools**: standalone **Apply PCB Fonts** (with a lazily populated
  system font dropdown) and **Refresh Manifest Checksums** actions, kept separate
  from release export options.

The CLI continues to print plain text.

Drawing sheets may be embedded or referenced by a path such as
`${KICAD_DYW_DIR}/template/My-Sheet.kicad_wks`. Path variables are read
from KiCad Configure Paths and the process environment.

KiCad 10's built-in `VCSHASH` and `VCSSHORTHASH` take precedence over CLI variable
overrides, and the CLI can render them as `no hash` even in a Git project.
For these fields, Toolkit prepares an export-only drawing sheet in the work
directory with ordinary text-variable names and passes the Git HEAD value via
KiCad's native `--drawing-sheet` and `--define-var` options. Original external
and embedded sheets remain unchanged, including their built-in VCS tokens.
The short ID is eight characters; the full ID matches the release notes.
Without Git or a HEAD commit, the fields display `no hash`. No commits are created.

## Options

`export-toolkit-options.json` lives beside the project. The dialog loads it at
startup and saves it when **Export** is pressed. The CLI loads the same file;
explicit command-line arguments override it for that invocation. Add
`--save-options` to persist CLI changes. A different JSON can be selected with
`--config`.

| JSON option | Default | Meaning |
| --- | --- | --- |
| `pcb_package` | `true` | PCB fabrication 7z, including NET |
| `smt_package` | `true` | BOM/POS and optional Fab PDFs in an SMT 7z |
| `approval_package` | `false` | Sign-off Approval 7z with PCB/SCH/PCBA PDFs and A4 print-formatted BOM/POS `.xls` |
| `schematic_pdf` | `true` | All schematic pages with drawing sheets, original foreground colors and no page background color |
| `pcb_pdf` | `true` | One black-and-white PCB PDF: layers at 1:1, then framed drill maps, with continuous page numbering |
| `pcba_pdf` | `false` | Enable a separate two-page PCBA PDF; also requires nonblank `pcba_comment` |
| `pcba_comment` | `""` | Replace Comment 1 in the PCBA drawing sheet; blank disables PCBA export |
| `fab_pdf` | `true` | Both SMT inspection PDFs; applies when SMT export is enabled |
| `step_lite` | `false` | Board and populated components |
| `step_full` | `false` | Board, populated components, copper, via holes, silkscreen and solder mask |
| `step_use_viewer2` | `false` | Export STEP via sibling **3D-Viewer2** plugin (`step_export_cli.py`, inheriting `--no-dnp`, `--no-unspecified` and `--drill-origin`, plus Rigid-Flex bends, cavities, stiffeners and external STEP models from `viewer2-config.json`; `Full` adds copper pads, traces and pours) |
| `alternative_edge` | `false` | Use `Fab.EdgeCuts` for PCB manufacturing outputs |
| `vcut` | `false` | Overlay `Fab.VCut` after choosing the manufacturing outline |
| `all_active_layers` | `false` | Include all enabled layers in the Gerber export |
| `extra_layers` | `""` | Additional Gerber layer names, comma-separated |
| `pdf_text_outlines` | `true` | Convert all PDF text to vector outlines (`--no-pdf-text-outlines` to disable) |
| `font_name` | `"Sarasa Fixed SC"` | Preference for the GUI **Apply PCB Fonts** action only |
| `font_replace_all` | `false` | Preference for the GUI **Apply PCB Fonts** action only |
| `strict` | `false` | Fail on missing MPN |
| `open_output` | `true` | Open the result folder in the system file manager after a successful GUI export |

Boolean CLI options use hyphens and support `--no-...`. For example:

```sh
# Quick export: skip both STEP conversions and the two Fab inspection PDFs.
python3 /path/to/com_github_DuoYuWang_Export-Toolkit/cli.py export \
  --project /path/to/Board/Board.kicad_pro \
  --no-step-lite --no-step-full --no-fab-pdf

# Full release suitable for a CI job. No display/session is required.
python3 /path/to/com_github_DuoYuWang_Export-Toolkit/cli.py export \
  --project /path/to/Board/Board.kicad_pro \
  --step-lite --step-full --strict \
  --release-notes-file /path/to/changes.md
```

The PCB, project and root schematic must have the same filename stem and live
in the same directory so native KiCad exporters load the selected project's
settings. Both `export` and `validate`, including explicit `--board` and
`--schematic` paths, enforce this binding before running native commands.
The root schematic supplies the shared schematic Revision. Child sheets may
have different names and reside in subdirectories; all pages are exported.
Save the project, schematic and PCB before exporting.
The toolbar checks the editor's loaded PCB (`pcbnew.GetBoard()`) against the
saved board and stops if they differ. CLI and native exports read the original
saved input paths. Source PCB, rule files and schematics are not copied for export.
Framed drill maps use generated drawing-only boards and minimal project-variable
files in the work directory; they do not contain or change source pads, tracks,
zones or schematics.
These temporary drawings use the file-format reader/writer directly, avoiding
the project-loading helper that resets the editor's global drawing-sheet state.

The **ERC / DRC** button sits at the left of the bottom button row.
It runs native schematic ERC first, followed by one native PCB DRC run with
schematic parity, using the saved design and existing zone fills. It does not
request zone refill or save the PCB. Only active errors fail this action;
warnings and findings explicitly excluded by KiCad are allowed. The project's
severity settings are respected, including `footprint_symbol_field_mismatch`
for custom fields such as `MPN`. Set that rule to Error in Board Setup if field
mismatches must fail checks. An unavailable parity check is reported as a failure.
Parity means checking consistency; the plugin does not update the PCB from the
schematic. Perform actual schematic-to-PCB updates in KiCad.

**Export** uses the saved design and existing copper fills directly. It does not
run ERC/DRC, refill zones, save the PCB, or block on missing/failed check history.
Run the check action explicitly when required.

The check action uses `pcb drc --schematic-parity` against the original PCB,
with its original project and `.kicad_dru` rules. Neither `--refill-zones` nor
`--save-board` is passed. There is no stale-editor bypass after checks: both
checking and exporting reject an editor that differs from the saved PCB.

After checks, the log shows `git diff` filenames and added/deleted line counts
against HEAD, including staged and unstaged changes within the project directory.
Untracked files are ignored. This is read-only: nothing is committed, staged or
reverted. Git is optional. No repository, no initial commit or no Git executable
only makes the diff summary unavailable; checks and exports still work.

Only one timestamp is saved: `last_check_success_at` in the existing
`export-toolkit-options.json`. It is updated when the full ERC/DRC action succeeds
and cleared when a new check starts. Errors or an incomplete check leave no
success time; only a fully successful ERC/parity/DRC run records a new one.
The GUI and generated release notes show this as
**Last successful ERC/DRC**. Checks performed manually in KiCad are not imported;
without a recorded success, the display reads **Not recorded**. The timestamp is
historical information and never gates export.
There is no check-input hash or automatic expiry. If no successful check time
exists, Export logs a warning before generating outputs and continues; the
warning is also included in the GUI summary and optional JSON export report.
This does not disable the independent source-change guard or output checksums.

For a headless read-only check action, use the separate CLI command:

```sh
python3 /path/to/com_github_DuoYuWang_Export-Toolkit/cli.py validate \
  --project /path/to/Board/Board.kicad_pro \
  --report /path/to/check-result.json
```

For CI, run `validate` and continue to `export` only when it exits with status 0.
Both commands run without creating windows.

Manufacturing outline selection uses native plot layers without rewriting the
PCB. Independent Fab PDFs use KiCad's in-memory plot controller. Layer visibility
is temporarily changed on the loaded board and restored from a copied layer set;
the source `.kicad_prl` is never opened for writing or created by Fab export.
Output artifacts, check reports and private native settings are generated in
`Export/Export-Toolkit-<Project>-work/`, a visible directory reserved for Toolkit.
After acquiring the project lock, each action clears its own interrupted work
and starts with an empty directory. The work directory is removed on success or
failure. Generated drill-page boards/settings are removed too. Completed releases
stay in place until all new outputs are ready. Publication keeps the old directory
at `Export/.<Project>-<SCHRev>.previous` until the new directory is committed;
failed commits roll back. Interrupted commits are recovered under the project
lock on the next run. The reserved previous-release directory is outside the
work directory, so failure cleanup cannot delete the only surviving release.
Other versions and manually managed files outside these reserved directories
are preserved. The zero-byte `.export-toolkit.lock` file intentionally remains.

## Output

```text
Export/<Project>-<SCHRev>/
  <Project>-PCB-<PCBRev>.7z
  <Project>-SMT-<SCHRev>.7z
  <Project>-Approval-<SCHRev>.7z        # when enabled
  <Project>-SCH-<SCHRev>.pdf
  <Project>-PCB-<PCBRev>.pdf
  <Project>-PCBA-<SCHRev>.pdf           # when checked and pcba_comment is nonblank
  <Project>-CAD-lite-<SCHRev>.step       # when enabled
  <Project>-CAD-full-<SCHRev>.step       # when enabled
  RELEASE_NOTES.md
```

The PCB package contains Gerbers (including any non-empty `F.Cavity`,
`B.Cavity`, `F.Stiffener`, and `B.Stiffener` layers whether drawn with graphic
shapes, filled zones, pads, or footprint fields), PTH/NPTH drill files, Gerber
drill maps, and `<Project>-NET-<PCBRev>.ipc`. The SMT package contains
`<Project>-BOM-<SCHRev>.xls`, `<Project>-POS-<SCHRev>.xls`, and, when enabled,
`<Project>-FFab-<SCHRev>.pdf` / `<Project>-BFab-<SCHRev>.pdf`.
The Approval package contains `<Project>-PCB-<PCBRev>.pdf`,
`<Project>-SCH-<SCHRev>.pdf`, `<Project>-PCBA-<SCHRev>.pdf` (when
`pcba_comment` is nonblank), and A4 print-formatted
`<Project>-BOM-<SCHRev>.xls` (A4 landscape) / `<Project>-POS-<SCHRev>.xls`
(A4 portrait) with 5-row sign-off headers repeated on every page
(`Print_Titles`), explicit `Print_Area`, centered page-number footers,
`0.8 cm`-multiple auto-wrapped row heights, and automatic continuation-row
splitting when an item exceeds single-page height.
No `designators.csv` is generated.

The multipage PCB PDF contains every enabled copper layer plus front/back silk,
paste, mask and Fab layers, with an outline on every page, drawing sheets,
black-and-white output, and actual-size drill marks. DNP crossout uses KiCad's native Fab option.
PTH and NPTH drill maps follow the layer pages, then any native blind/buried via
layer-pair maps. They use the same drawing sheet, paper size, title-block fields,
Revision and Git values as the PCB. All pages share the final sheet count; for
example, 16 PCB layers plus PTH/NPTH produce sheets 1/18 through 18/18. The
original drawing sheet is never edited. First-page-only sheet decorations are
omitted on the appended pages. If no custom sheet is selected, the installed
KiCad `pagelayout_default.kicad_wks` template is used.

KiCad generates the hole symbols and diameter/count legends as native DXF
vectors. Toolkit transfers those vectors to separate drawing-only boards, then
KiCad renders their PDF pages with the project drawing sheet. This avoids
ordinary PCB pad/via drill marks leaking into the wrong drill map. The drawings
always retain their original PCB coordinates at 1:1, including the native drill
table position. Export does not check for overlap or automatically scale, center,
move or rearrange any drawing content. Space for the drawing sheet and drill
table is managed in the design. PCB layers, drill maps and their drawing sheets
use KiCad's native black-and-white plot option. Schematic PDFs keep their theme's
foreground colors but omit the page background using `--no-background-color`;
editor theme settings are not changed. KiCad's empty NPTH map is retained when no NPTH
holes exist. The final PDF is assembled without rasterizing any page.

Drill maps are included even if the PCB fabrication package is disabled. Its
Excellon drill files and Gerber drill maps are unchanged.

The two inspection PDFs are black-and-white, have no title frame, use native
automatic scale, and share a single option. The back is mirrored. Additional
pad outlines and pad numbers are not enabled.

With text outlining disabled, completed PCB, PCBA, schematic and Fab PDFs undergo lossless embedded-font
deduplication before archiving and generating release checksums. Only identical
font programs with matching stream metadata share a single `FontFile` reference;
font descriptors, styles, character maps, text and graphics are not merged or
changed. This does not subset fonts or change the selected typeface. A large font
collection still occupies one full embedded copy after deduplication.

PDFs with no duplicate font data are left byte-for-byte unchanged. Rewritten
files are first saved to a sibling temporary file and checked for page count,
page geometry, drawing streams, bookmarks and metadata before atomic replacement;
failures leave the original staged PDF intact. Index tables reconstructed while
reading a Poppler-merged PDF must be valid after rewriting. The log shows the
number of duplicate font streams removed and the before/after size. For merged
documents this runs after the final merge, removing duplicates across pages too.

### PDF text outlines

**Convert PDF text to outlines** in General applies the same setting
to every PDF: schematic, PCB including drill maps, PCBA, and both Fab PDFs inside
the SMT archive. This option is **on by default** and is saved as
`"pdf_text_outlines": true` in `export-toolkit-options.json`. Existing saved
`false` values are respected; older configurations without this key use `true`.

```sh
python3 cli.py export --project /path/to/MyBoard.kicad_pro \
  --pdf-text-outlines --save-options
```

Use `--no-pdf-text-outlines` to disable it for one invocation. With outlining
enabled, Toolkit prefers Ghostscript (`gs -dNoOutputFonts`) to convert fonts to
vector outlines directly in PDF space — preserving dashed/dotted strokes,
hairline widths and RGBA PNG transparency — and falls back to PyMuPDF SVG
conversion with white-composited RGBA flattening when Ghostscript is absent.
Pages are not rasterized; existing bitmap images remain images. The output has
no font resources and requires no fonts to view. It can be smaller for large
CJK fonts, but text-heavy documents can grow instead.

Only the **schematic PDF**, when outlining is enabled, receives a further
exact filled-path reuse pass. Repeated glyph outlines (and eligible identical
filled graphics) share PDF Form XObjects across pages. PCB, drill-map, PCBA and
Fab PDFs do not use this pass. There is no additional setting. Coordinates and
curves are not rounded or simplified. The candidate must be smaller and pass
page/metadata checks plus exact drawing-token comparison after expanding the
shared paths; otherwise the staged original is retained. Unsupported PDF syntax
is skipped safely; validation errors or cancellation prevent publication.

**Outlined PDFs lose text search/copy, bookmarks (the reader's document outline),
page links and property popups.** Document information is retained. Text rendering
can differ slightly from the font-based PDF. PDFs already containing neither font
resources nor bookmarks skip SVG conversion; schematic path reuse may still
apply to their existing outlines. Disabling outlining keeps the native
bookmarks through the lossless font-deduplication path.

Conversion is completed before archiving and generating release checksums. The
candidate PDF is saved beside the original in the project export work directory,
then checked for page count, displayed paper sizes, absence of bookmarks, document
information and absence of fonts/text before atomic replacement. Failure or
cancellation preserves the original staged PDF and prevents publication. The
log reports per-page progress and before/after file sizes. No conversion files
are written to the system temporary directory.

The **PCBA PDF** checkbox and **Comment 1** text box are independent of
those inspection PDFs and the PCB PDF. Both values are saved in the project's
`export-toolkit-options.json` on export (**Comment 1** is also cached on dialog close) and restored on next open.
Empty or whitespace-only input disables the checkbox and PCBA export. When
checked with nonblank text, it creates `<Project>-PCBA-<SCHRev>.pdf`, e.g.
`MyBoard-PCBA-v1.0.0.pdf`, containing:

1. `F.Fab` + `F.SilkS` + `Edge.Cuts` + `Dwgs.User` (User.Drawings).
2. `B.Fab` + `B.SilkS` + `Edge.Cuts` + `Dwgs.User` (User.Drawings).

Fab is the first layer on each page, so the drawing-sheet layer identifier is
`F.Fab` / `B.Fab`, not the silkscreen layer. Silkscreen remains overlaid.

Both composite pages are black-and-white, unmirrored, at 1:1 in the original PCB
coordinates, with the PCB's original paper size and drawing sheet. Page numbers
are 1/2 and 2/2. Both the filename and drawing-sheet `${REVISION}` (legacy `%R`)
use the schematic Revision. The source PCB Revision and ordinary PCB PDF are
unchanged. The entered text replaces `${COMMENT1}` (legacy `%C0`) only in
the PCBA drawing sheet; other comments, PCB/SCH PDFs and source files are not
changed. A drawing sheet must contain that variable to display the override.
KiCad renders each composite page, and Poppler joins the two vector pages.
Use `--pcba-pdf --pcba-comment "Assembly instructions"` in the CLI. Either
`--no-pcba-pdf` or `--pcba-comment ""` disables the saved setting for one invocation.
PCBA PDF can be the only output;
as with other selections, publication replaces the same-version release with
the selected outputs rather than appending to an existing release.
For each inspection PDF, only its Fab layer and `Edge.Cuts` are temporarily
made visible on the detached in-memory board loaded directly from disk. This
keeps unrelated drawing layers out of native automatic scaling and centering.
Visibility is restored even if export fails; the live editor's layer state,
`.kicad_prl` and source PCB are never modified.

Manufacturing outline selection first replaces `Edge.Cuts` with `Fab.EdgeCuts`
when selected, then overlays `Fab.VCut` when selected. Missing/empty selected
layers cause an error. This affects Gerbers, drill maps and the combined PCB PDF.
Both STEP files and the independent Fab PDFs always use the original `Edge.Cuts`.

The two STEP presets match these native export settings:

| Native STEP setting | Lite | Full |
| --- | --- | --- |
| Board body and all eligible components | On | On |
| Cut via holes in the board body | Off | On |
| Silkscreen and solder mask | Off | On |
| Tracks/vias, pads, filled zones and inner copper | Off | On |
| Fuse shapes / fill all vias | Off | Off |

Both use the default variant, drill/place origin, and a tight `0.001 mm` outline
tolerance. Both exclude DNP and unspecified footprint types, substitute matching
STEP/IGS models for VRML models, and allow overwriting the temporary output.
STEP optimization is enabled (P-curves are not written). Component and net
filters are empty. Model checks skip the excluded components too. Missing models
are reported as warnings and do not trigger strict MPN checks. When **Export
STEP via 3D-Viewer2** (`--step-use-viewer2`) is enabled, STEP generation runs in
an isolated external Python 3 subprocess (`cadquery-ocp` / `OCP`), inheriting
Export-Toolkit's `--no-dnp`, `--no-unspecified`, `--drill-origin`, and
project/path variables while applying `viewer2-config.json` Rigid-Flex bends,
controlled-depth cavities, stiffeners, and external STEP models (`Lite` exports
board and 3D models; `Full` adds copper pads, traces, and zone pours).

BOM, POS and both STEP exports exclude KiCad DNP components; BOM/POS also obey
their respective exclusion attributes. Duplicate non-empty designators among
exported footprints fail fast rather than silently renaming or swapping
components across BOM and POS. Fab PDFs retain DNP components with crossout.
Both BOM and POS are written as pure-Python Excel BIFF8 `.xls` workbooks
(requiring no external spreadsheet libraries). The BOM `.xls` columns are
`Index`, `Designator`, `Value`, `Description`, `Footprint`, `Quantity`,
`Manufacturer`, `Manufacturer Part Number`, `MPN replace`.
`Index` starts at 1 and numbers the final grouped rows, excluding the header.
The component's `MPN` property supplies `Manufacturer Part Number`; `MPN2`
supplies the optional `MPN replace` column. A missing `MPN2` leaves that cell
blank and does not replace the primary MPN or trigger a missing-MPN warning by
itself. Manufacturer information is taken only from PCB fields: update the PCB
from the schematic to transfer `MPN2` before exporting. BOM/POS generation does
not read a schematic BOM or use it as a fallback. An empty Manufacturer is valid.
The BOM groups matching components into one row with naturally sorted
designators and a total quantity. Footprint names omit the library prefix:
`Capacitor_SMD:C_1206_3216Metric` is written as `C_1206_3216Metric`.
The full library identity is retained internally for grouping, so identically
named footprints from different libraries are not inadvertently combined.
Different `MPN2` values also produce separate BOM groups, preserving replacement
part information for each set of designators.
The POS `.xls` columns are `Index`, `Designator`, `Mid X`, `Mid Y`, `Rotation`,
and `Layer`. `Index` starts at 1 and numbers the final exported component rows
after all exclusions, independently of BOM group indices.

POS coordinates use mm (rounded to 4 decimal places) and the drill/place origin.
Anchor/centroid selection, bottom-side `(180 - angle) % 360` transformation,
and optional per-footprint manual override fields (`Rotation Offset`,
`Position Offset`, `Origin`, `Layer Override`) are applied directly from the
PCB footprint.

## Release notes and publication

The project-root `RELEASE_NOTES.md` contains only user-maintained change text.
The dialog loads and edits that source file. The CLI reads it by default;
`--release-notes-file` can supply another source for one invocation. The delivered
`RELEASE_NOTES.md` adds a `What's Changed` heading around this text. Its header and
checksum section are always regenerated and are not editable inputs. There are
no hidden markers or warning sections. Metadata and
SHA-256 checksums of the final selected outputs are generated automatically;
the notes file itself is excluded from the checksum list.

Everything is generated and archives are verified in the visible work directory
under `Export`. Once the new outputs are complete, the new directory replaces the
old one with the recoverable publication procedure above. Unselected outputs from
an older run therefore cannot remain in the release. One project export runs at
a time. Design inputs, hierarchical schematics (including external sheets), local
settings and external drawing sheets are fingerprinted before export and checked
again before publication. A change aborts publication and preserves the previous
release. KiCad `_autosave-*` recovery copies found during directory scanning are
ignored: creating, updating or removing them does not indicate a saved design
change. Explicitly selected files and referenced hierarchical sheets remain
guarded regardless of their names.
This does not snapshot or monitor external footprint/3D libraries; do not
edit those libraries while exporting.

The CLI does not create a missing project-root notes file. The GUI intentionally
saves its editable export options and change notes when Export is clicked.
These writes (including CLI `--save-options` and closing the Export-Toolkit dialog)
hold the same project lock as exports. A rejected concurrent operation cannot
change the active export's inputs. Failure to remove temporary files after a
completed publication is a warning, not a failed export; the next run retries
cleanup. A cleanup failure also does not replace the original export error.

If a separately generated artifact has been added to a release, refresh its
checksum table under the project lock without rerunning design exporters:

```sh
python3 cli.py refresh-manifest --project /path/to/MyBoard.kicad_pro
```

This preserves the existing header and user change text. It updates checksums of
files actually present; it does not certify that separately added artifacts came
from the same source revision.

CLI success returns `0`, export failures return `1`, invalid arguments return `2`,
and interruption returns `130`.
Diagnostics and warnings go to the terminal. Release notes contain no warnings.
Preparation logs begin immediately when Export is clicked, identify each step
and report its elapsed time. Dependency/Git subprocess waits service GUI
cancellation; native in-process board operations remain on the editor thread.
Project revisions are read without parsing the full PCB, and the current editor
signature is reused within one run (not cached across edits). Source consistency
and unsaved-board checks remain enabled. Ordinary exports also report tracked
Git line additions/deletions against HEAD in the log, GUI summary and JSON report.
Native stdout/stderr are drained and displayed during execution, with an elapsed
time/last-output message every 30 seconds. Some KiCad operations remain silent
while computing; silence alone never cancels a job. Each STEP export has a
30-minute default limit, adjustable in the CLI with `--step-timeout SECONDS`.
The GUI's **Close** button becomes **Cancel** during both **Export** and
**ERC / DRC** (disabling itself once clicked to prevent duplicate requests).
Cancellation/timeout stops the active command and its descendants before
workspace cleanup. In-process KiCad plots can only observe cancellation between
native calls.
An optional `--report /path/to/export-result.json` provides a versioned JSON result
containing status, output filenames, SHA-256, tool versions, effective options,
warnings, the last successful check time, and any failure. The `validate` report
includes ERC/DRC/parity counts and issues plus the Git diff summary. This is the
integration boundary for future private
Forgejo runners and LLM review tools; the plugin makes no LLM or server API calls.
The report is optional and separate from the release notes. Each run replaces
the report at the supplied path using a completed temporary file. A read-only
previous report can be replaced when its parent directory permits replacement.
Report destinations must have a `.json` suffix and stay outside the project's
`Export` directory and Git metadata. Inputs, settings, symlinks and existing
non-Toolkit JSON files are rejected, including on the error-report path.
Expected validation/dependency/native export failures use concise error messages.
Unexpected Python/API errors include a full traceback in CLI standard error or
the GUI log, and in the optional JSON report's `traceback` field. Diagnostic
tracebacks are not included in release notes.
Neither Export nor the separate check action requests zone refill or PCB save.
Disabling both STEP exports skips model checks and conversions.

## PCB font action

The **Apply PCB Fonts** action lives on the separate **Board Tools** tab so it
is clearly distinct from read-only release exports; Export and ERC/DRC never
invoke it. Pick an installed font family from the dropdown (or enter one
manually; default **Sarasa Fixed SC**). The font name and **Replace all fonts**
checkbox are cached in the plugin options JSON; schematic font preferences are
neither read nor changed.

With **Replace all fonts** unchecked, only implicit KiCad-font text is changed.
Checked, it also replaces explicitly selected fonts. All PCB layers and hidden
footprint fields are included, together with dimensions and text boxes. Table
cells require support from the installed native bindings; unsupported cells
abort the action instead of being silently omitted. Viewer-only pad/net labels
are not PCB text objects and are not modified.

All font changes use KiCad's `SetFontProp` API on the **current editor board**.
Existing unsaved edits are retained. This action never loads or saves a PCB and
does not create font backups or report files. Close the Toolkit dialog and save
manually in KiCad when ready. The modal dialog keeps the native action-plugin
transaction active for undo/modified-state handling. Normal export still rejects
unsaved fonts and reads the actual disk PCB for comparison, even when KiCad's
high-level loader returns the open editor board.
No design S-expression text is patched. No schematic, shared footprint/symbol
library, shared drawing sheet, geometry, zone fill or DRC setting is edited.

Adding a font to implicit/default-font text is silent. Only overwriting an
existing explicit font with a different font is logged, and only when
**Replace all fonts** is checked. A no-op produces no font log. Missing fonts,
cancellation before applying, or failed setters leave the editor unchanged.
Font lookup requires `fc-list` (Fontconfig) for non-KiCad fonts. Schematic fonts
remain under the user's own schematic-editor preferences.

## Regression tests

Run with KiCad's Python environment, including PyMuPDF for PDF tests (use
`xvfb-run -a` on headless systems to run the GUI dialog tests):

```sh
PYTHONDONTWRITEBYTECODE=1 xvfb-run -a python3 -m unittest discover -s tests -v
```

Tests use temporary fixtures and cover release rollback/cleanup, report-path
safety, lock-protected preferences, input guards, GUI log summaries, native board
signatures, drill maps, BOM/POS formatting, font deduplication and vector outlines
with bookmark removal. They do not run ERC/DRC or modify real projects.

## KiCad compatibility

Target: KiCad 10.x. Native options are checked against the installed CLI's help
instead of assuming a particular patch version. An unavailable required option
produces a clear error. PDF naming variations across KiCad 10 are handled by
moving the native PDF without changing its contents.

Licensed under the [MIT License](LICENSE) (Copyright (c) 2026 DuoYuWang).
