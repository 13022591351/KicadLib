#!/usr/bin/env python3
"""
Isolated external worker for STEP 3D model tessellation.

Runs in a separate Python process outside KiCad so cascadio / OCP (which bundle
their own OpenCASCADE ABI) never collide with KiCad's system OpenCASCADE libs.

Usage (internal, invoked by model_loader.py):
    python3 step_worker.py <manifest.json>
"""

import json
import os
import shutil
import sys
import tempfile


def _needs_ascii_path_shim(path: str) -> bool:
    if sys.platform != "win32":
        return False
    try:
        path.encode("ascii")
        return False
    except UnicodeEncodeError:
        return True


def _mkstemp_ascii_safe(prefix: str, suffix: str) -> tuple[int, str]:
    if sys.platform == "win32" and _needs_ascii_path_shim(tempfile.gettempdir()):
        for cand_dir in (
            os.path.join(os.environ.get("PUBLIC", "C:\\Users\\Public"), "Temp"),
            "C:\\Temp",
        ):
            try:
                if not _needs_ascii_path_shim(cand_dir):
                    os.makedirs(cand_dir, exist_ok=True)
                    return tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=cand_dir)
            except OSError:
                continue
    return tempfile.mkstemp(prefix=prefix, suffix=suffix)


def _color_to_u8(arr) -> tuple[int, int, int] | None:
    """Safely convert float [0..1] OR integer [0..255] RGB/RGBA sequence to clamped uint8."""
    import numpy as np
    if arr is None or len(arr) < 3:
        return None
    a = np.asarray(arr)
    is_int = np.issubdtype(a.dtype, np.integer)
    r, g, b = float(a[0]), float(a[1]), float(a[2])
    check = a[:4] if len(a) >= 4 else a[:3]
    if (not is_int) and float(np.max(check)) <= 1.0 and float(np.min(check)) >= 0.0:
        r, g, b = r * 255.0, g * 255.0, b * 255.0
    return (
        max(0, min(255, int(round(r)))),
        max(0, min(255, int(round(g)))),
        max(0, min(255, int(round(b)))),
    )


def _extract_rgba(visual):
    """Extract an (r, g, b) uint8 tuple from a trimesh visual object without mis-scaling dark uint8 colors."""
    try:
        mat = getattr(visual, "material", None)
        if mat is not None:
            rgb = _color_to_u8(getattr(mat, "baseColorFactor", None))
            if rgb is not None:
                return rgb
            rgb = _color_to_u8(getattr(mat, "diffuse", None))
            if rgb is not None:
                return rgb
        rgb = _color_to_u8(getattr(visual, "main_color", None))
        if rgb is not None:
            return rgb
    except Exception:
        pass
    return (180, 180, 180)


def _tessellate_with_cascadio(step_path: str, tol_linear: float, tol_angular: float):
    """Tessellate STEP via cascadio + trimesh, preserving scene transforms, mm scale, winding, and colors."""
    import io
    import numpy as np
    import cascadio
    import trimesh

    scene = None
    if hasattr(cascadio, "to_glb_bytes"):
        try:
            with open(step_path, "rb") as f:
                step_bytes = f.read()
            glb_bytes = cascadio.to_glb_bytes(
                step_bytes,
                file_type=getattr(cascadio, "STEP", "step"),
                tol_linear=float(tol_linear),
                tol_angular=float(tol_angular),
                merge_primitives=False,
            )
            scene = trimesh.load(io.BytesIO(glb_bytes), file_type="glb", process=False)
        except Exception:
            scene = None

    if scene is None:
        read_path = step_path
        tmp_step = None
        fd_glb, glb_path = _mkstemp_ascii_safe("viewer2_glb_", ".glb")
        os.close(fd_glb)
        try:
            if _needs_ascii_path_shim(step_path):
                fd_in, tmp_step = _mkstemp_ascii_safe("viewer2_in_", ".step")
                os.close(fd_in)
                shutil.copy2(step_path, tmp_step)
                read_path = tmp_step
            cascadio.step_to_glb(
                read_path,
                glb_path,
                tol_linear=float(tol_linear),
                tol_angular=float(tol_angular),
                merge_primitives=False,
            )
            scene = trimesh.load(glb_path, process=False)
        finally:
            for p in (tmp_step, glb_path):
                if p and os.path.exists(p):
                    try:
                        os.unlink(p)
                    except OSError:
                        pass

    all_verts = []
    all_faces = []
    all_colors = []
    v_offset = 0

    if isinstance(scene, trimesh.Scene):
        for node_name in scene.graph.nodes_geometry:
            matrix, geom_name = scene.graph[node_name]
            geom = scene.geometry.get(geom_name)
            if geom is None or len(geom.vertices) == 0 or len(geom.faces) == 0:
                continue

            verts = np.asarray(geom.vertices, dtype=np.float64)
            faces = np.asarray(geom.faces, dtype=np.int32)

            if matrix is not None:
                mat = np.asarray(matrix, dtype=np.float64)
                verts = verts @ mat[:3, :3].T + mat[:3, 3]
                if float(np.linalg.det(mat[:3, :3])) < 0.0:
                    faces = faces[:, [0, 2, 1]]

            verts = (verts * 1000.0).astype(np.float32)

            n_faces = len(faces)
            rgb = _extract_rgba(geom.visual)
            colors = np.empty((n_faces, 3), dtype=np.uint8)
            colors[:, 0] = rgb[0]
            colors[:, 1] = rgb[1]
            colors[:, 2] = rgb[2]

            all_verts.append(verts)
            all_faces.append(faces + v_offset)
            all_colors.append(colors)
            v_offset += len(verts)
    else:
        if len(scene.vertices) == 0 or len(scene.faces) == 0:
            return None
        verts = (np.asarray(scene.vertices, dtype=np.float64) * 1000.0).astype(np.float32)
        faces = np.asarray(scene.faces, dtype=np.int32)
        rgb = _extract_rgba(scene.visual)
        colors = np.empty((len(faces), 3), dtype=np.uint8)
        colors[:, 0] = rgb[0]
        colors[:, 1] = rgb[1]
        colors[:, 2] = rgb[2]
        all_verts.append(verts)
        all_faces.append(faces)
        all_colors.append(colors)

    if not all_verts:
        return None

    return (
        np.concatenate(all_verts, axis=0),
        np.concatenate(all_faces, axis=0),
        np.concatenate(all_colors, axis=0),
    )


def _make_label_sequence():
    try:
        from OCP.collections import Sequence_TDF_Label
        return Sequence_TDF_Label()
    except ImportError:
        from OCP.TDF import TDF_LabelSequence
        return TDF_LabelSequence()


def _tessellate_with_ocp(step_path: str, tol_linear: float, tol_angular: float):
    """Fallback STEP tessellator using OCP STEPCAFControl_Reader (preserves XCAF colors & mm units)."""
    import numpy as np
    from OCP.Interface import Interface_Static
    from OCP.STEPCAFControl import STEPCAFControl_Reader
    from OCP.TDocStd import TDocStd_Document
    from OCP.TCollection import TCollection_ExtendedString
    from OCP.XCAFDoc import XCAFDoc_DocumentTool, XCAFDoc_ColorSurf, XCAFDoc_ColorGen, XCAFDoc_ColorCurv
    from OCP.Quantity import Quantity_Color, Quantity_TOC_RGB
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.BRepMesh import BRepMesh_IncrementalMesh
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopAbs import TopAbs_FACE, TopAbs_SOLID, TopAbs_REVERSED
    from OCP.BRep import BRep_Tool
    from OCP.TopLoc import TopLoc_Location
    from OCP.TopoDS import TopoDS
    from OCP.TDF import TDF_Label

    to_face = getattr(TopoDS, "Face", getattr(TopoDS, "Face_s", None))
    if to_face is None:
        return None

    Interface_Static.SetCVal_s("xstep.cascade.unit", "MM")
    doc = TDocStd_Document(TCollection_ExtendedString("MDTV-XCAF"))
    shape_tool = XCAFDoc_DocumentTool.ShapeTool_s(doc.Main())
    color_tool = XCAFDoc_DocumentTool.ColorTool_s(doc.Main())

    read_path = step_path
    tmp_copy = None
    if _needs_ascii_path_shim(step_path):
        fd_in, tmp_copy = _mkstemp_ascii_safe("viewer2_in_", ".step")
        os.close(fd_in)
        shutil.copy2(step_path, tmp_copy)
        read_path = tmp_copy
    try:
        reader = STEPCAFControl_Reader()
        reader.SetColorMode(True)
        reader.SetNameMode(True)
        if reader.ReadFile(read_path) != IFSelect_RetDone or not reader.Transfer(doc):
            return None
    finally:
        if tmp_copy and os.path.exists(tmp_copy):
            try:
                os.unlink(tmp_copy)
            except OSError:
                pass

    free_seq = _make_label_sequence()
    shape_tool.GetFreeShapes(free_seq)
    if free_seq.Length() == 0:
        return None

    def _qcol_to_u8(qc: Quantity_Color) -> tuple[int, int, int]:
        r, g, b = qc.Values(Quantity_TOC_RGB)
        return (
            max(0, min(255, int(round(r * 255.0)))),
            max(0, min(255, int(round(g * 255.0)))),
            max(0, min(255, int(round(b * 255.0)))),
        )

    def _get_shape_color(sh, fallback: tuple[int, int, int]) -> tuple[int, int, int]:
        qc = Quantity_Color()
        for ctype in (XCAFDoc_ColorSurf, XCAFDoc_ColorGen, XCAFDoc_ColorCurv):
            if color_tool.GetColor(sh, ctype, qc):
                return _qcol_to_u8(qc)
        return fallback

    all_verts = []
    all_faces = []
    all_colors = []
    v_offset = 0

    def _collect_label(lbl, parent_loc: TopLoc_Location, inherited_rgb: tuple[int, int, int]):
        nonlocal v_offset
        loc_here = parent_loc.Multiplied(shape_tool.GetLocation_s(lbl))
        sh_lbl = shape_tool.GetShape_s(lbl)
        cur_rgb = _get_shape_color(sh_lbl, inherited_rgb) if not sh_lbl.IsNull() else inherited_rgb

        ref_lbl = TDF_Label()
        if shape_tool.GetReferredShape_s(lbl, ref_lbl):
            _collect_label(ref_lbl, loc_here, cur_rgb)
            return

        if shape_tool.IsAssembly_s(lbl):
            comps = _make_label_sequence()
            shape_tool.GetComponents_s(lbl, comps)
            for k in range(1, comps.Length() + 1):
                _collect_label(comps.Value(k), loc_here, cur_rgb)
            return

        if sh_lbl.IsNull():
            return

        mesher = BRepMesh_IncrementalMesh(sh_lbl, float(tol_linear), False, float(tol_angular), True)
        mesher.Perform()

        # Map solid-level colors if present
        solid_colors: list[tuple[object, tuple[int, int, int]]] = []
        sexp = TopExp_Explorer(sh_lbl, TopAbs_SOLID)
        while sexp.More():
            sol = sexp.Current()
            sc = _get_shape_color(sol, cur_rgb)
            if sc != cur_rgb:
                solid_colors.append((sol, sc))
            sexp.Next()

        explorer = TopExp_Explorer(sh_lbl, TopAbs_FACE)
        while explorer.More():
            face = to_face(explorer.Current())
            f_rgb = _get_shape_color(face, cur_rgb)
            if f_rgb == cur_rgb and solid_colors:
                for sol, sc in solid_colors:
                    fexp = TopExp_Explorer(sol, TopAbs_FACE)
                    matched = False
                    while fexp.More():
                        if fexp.Current().IsSame(face):
                            f_rgb = sc
                            matched = True
                            break
                        fexp.Next()
                    if matched:
                        break

            f_loc = TopLoc_Location()
            tri = BRep_Tool.Triangulation_s(face, f_loc)
            if tri is not None and tri.NbNodes() > 0 and tri.NbTriangles() > 0:
                total_loc = loc_here.Multiplied(f_loc)
                trsf = total_loc.Transformation()
                n_nodes = tri.NbNodes()
                n_tris = tri.NbTriangles()
                verts = np.empty((n_nodes, 3), dtype=np.float32)
                for i in range(1, n_nodes + 1):
                    pt = tri.Node(i).Transformed(trsf)
                    verts[i - 1] = (pt.X(), pt.Y(), pt.Z())

                faces = np.empty((n_tris, 3), dtype=np.int32)
                reversed_face = (face.Orientation() == TopAbs_REVERSED) ^ bool(trsf.IsNegative())
                for i in range(1, n_tris + 1):
                    t = tri.Triangle(i)
                    n1, n2, n3 = t.Get()
                    if reversed_face:
                        faces[i - 1] = (n1 - 1 + v_offset, n3 - 1 + v_offset, n2 - 1 + v_offset)
                    else:
                        faces[i - 1] = (n1 - 1 + v_offset, n2 - 1 + v_offset, n3 - 1 + v_offset)

                cols = np.empty((n_tris, 3), dtype=np.uint8)
                cols[:, 0], cols[:, 1], cols[:, 2] = f_rgb

                all_verts.append(verts)
                all_faces.append(faces)
                all_colors.append(cols)
                v_offset += n_nodes
            explorer.Next()

    for idx in range(1, free_seq.Length() + 1):
        _collect_label(free_seq.Value(idx), TopLoc_Location(), (180, 180, 180))

    if not all_verts:
        return None

    return (
        np.concatenate(all_verts, axis=0),
        np.concatenate(all_faces, axis=0),
        np.concatenate(all_colors, axis=0),
    )


def process_job(job: dict) -> dict:
    import numpy as np

    step_path = job["step_path"]
    cache_path = job["cache_path"]
    tol_linear = float(job.get("tol_linear", 0.25))
    tol_angular = float(job.get("tol_angular", 0.6))

    if os.path.exists(cache_path):
        return {"step_path": step_path, "ok": True, "cached": True}

    result = None
    err = None

    try:
        result = _tessellate_with_cascadio(step_path, tol_linear, tol_angular)
    except Exception as e:
        err = f"cascadio: {e}"

    if result is None:
        try:
            result = _tessellate_with_ocp(step_path, tol_linear, tol_angular)
        except Exception as e:
            err = f"{err}; ocp: {e}" if err else f"ocp: {e}"

    if result is None:
        return {"step_path": step_path, "ok": False, "error": err or "empty mesh"}

    verts, faces, colors = result
    cache_dir = os.path.dirname(os.path.abspath(cache_path))
    if cache_dir:
        os.makedirs(cache_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(suffix=".npz", dir=cache_dir or None)
    os.close(fd)
    try:
        np.savez_compressed(tmp_path, vertices=verts, faces=faces, colors=colors)
        os.replace(tmp_path, cache_path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    return {
        "step_path": step_path,
        "ok": True,
        "vertices": int(len(verts)),
        "faces": int(len(faces)),
    }


def main():
    if len(sys.argv) < 2:
        print(json.dumps({"ok": False, "error": "missing manifest path"}), flush=True)
        sys.exit(2)

    manifest_path = sys.argv[1]
    with open(manifest_path, "r", encoding="utf-8-sig") as f:
        manifest = json.load(f)

    jobs = manifest.get("jobs", [])
    results = []
    for job in jobs:
        try:
            results.append(process_job(job))
        except Exception as exc:
            sp = job.get("step_path", "<unknown>") if isinstance(job, dict) else "<invalid>"
            results.append({"step_path": sp, "ok": False, "error": str(exc)})
    any_ok = (not jobs) or any(r.get("ok") for r in results)

    print(json.dumps({"ok": any_ok, "results": results}), flush=True)
    if not any_ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
