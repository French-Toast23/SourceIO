"""tf2_map_importer.py — UEFN Toolbelt Custom Plugin for SourceIO TF2 exports."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

try:
    import unreal
    IN_UNREAL = True
except ImportError:
    unreal = None
    IN_UNREAL = False

try:
    from UEFN_Toolbelt.registry import register_tool
    from UEFN_Toolbelt.core import (
        create_material_instance,
        detect_project_mount,
        ensure_folder,
        load_asset,
        log_error,
        log_info,
        log_warning,
        save_asset,
        set_mi_scalar,
        set_mi_texture,
        set_mi_vector,
    )
except ImportError:
    def register_tool(*a, **kw): return lambda f: f
    def detect_project_mount() -> str: return "TwoFortDef"
    def _noop(*a, **kw): return None
    ensure_folder = save_asset = create_material_instance = set_mi_scalar = set_mi_vector = set_mi_texture = _noop
    load_asset = _noop
    log_info = print
    log_warning = lambda m: print(f"WARN: {m}")
    log_error = lambda m: print(f"ERROR: {m}")


MIN_TOOLBELT_VERSION = "2.0.0"
TAG_TF2_IMPORTED = "TF2_Imported"


def _base_content_path() -> str:
    if IN_UNREAL:
        try:
            world = unreal.EditorLevelLibrary.get_editor_world()
            if world:
                parts = [p for p in str(world.get_path_name()).split("/") if p]
                if parts:
                    return f"/{parts[0]}/TF2_Map"
        except Exception:
            pass
    return f"/{detect_project_mount()}/TF2_Map"


def _prep(manifest_path: str) -> tuple[Optional[Path], Optional[dict[str, Any]]]:
    if not IN_UNREAL:
        return None, {"status": "error", "error": "This tool must be run inside UEFN."}
    mf = _resolve_manifest_path(manifest_path)
    return (mf, None) if mf.exists() else (None, {"status": "error", "error": f"Manifest not found: {mf}"})


@register_tool(
    name="tf2_import_manifest", category="TF2",
    description="Import a complete TF2 map from map_manifest.json into UEFN with batching and idempotency.",
    tags=["tf2", "import", "bsp", "manifest", "actors", "mcp"],
)
def run_import_manifest(
    manifest_path: str = "", import_assets: bool = True, build_materials: bool = True,
    spawn_actors: bool = True, batch_size: int = 250, clean_existing: bool = True,
    include_skybox: bool = True, **kwargs,
) -> dict[str, Any]:
    """Main entry point for importing a TF2 map into UEFN."""
    manifest_file, err = _prep(manifest_path)
    if err:
        return err
    try:
        with open(manifest_file, "r", encoding="utf-8") as f:
            manifest_data = json.load(f)
    except Exception as e:
        return {"status": "error", "error": f"Failed reading manifest JSON: {e}"}

    manifest_dir = manifest_file.parent
    base_pkg = _base_content_path()
    actors_data = manifest_data.get("actors", [])
    _derive_skin_remaps(actors_data)
    if not include_skybox:
        actors_data = [a for a in actors_data if not a.get("is_skybox", False)]

    results: dict[str, Any] = {
        "status": "ok", "project_mount": base_pkg,
        "map_name": manifest_data.get("map_name", "TF2_Map"),
        "manifest_path": str(manifest_file), "expected_actors": len(actors_data),
        "assets_imported": 0, "materials_created": 0, "actors_spawned": 0,
        "actors_cleaned": 0, "manual_steps": [], "failures": [],
    }
    if clean_existing:
        results["actors_cleaned"] = run_clean_imported().get("deleted_count", 0)
    if import_assets:
        ar = _import_all_assets(manifest_dir, base_pkg, batch_size=max(25, batch_size // 5))
        results["assets_imported"] = ar.get("imported_count", 0)
        results["failures"].extend(ar.get("failures", []))
    if build_materials:
        mr = _configure_textures_and_materials(manifest_dir, base_pkg)
        results["materials_created"] = mr.get("materials_created", 0)
        results["manual_steps"].extend(mr.get("manual_steps", []))
        results["failures"].extend(mr.get("failures", []))
    if spawn_actors:
        sr = _spawn_actors_in_batches(actors_data, base_pkg, batch_size=max(1, batch_size), sky_camera=manifest_data.get("sky_camera"))
        results["actors_spawned"] = sr.get("spawned_count", 0)
        results["skipped_no_asset"] = sr.get("skipped_no_asset", [])
        results["unresolved_slots"] = sr.get("unresolved_slots", [])
        results["failures"].extend(sr.get("failures", []))
        _apply_environment_atmosphere(manifest_data)
    if results["failures"] and results["actors_spawned"] == 0 and spawn_actors:
        results["status"] = "error"
    _write_import_report(manifest_dir, results)
    return results


@register_tool(
    name="tf2_clean_imported", category="TF2",
    description="Safely removes all TF2 actors tagged with 'TF2_Imported' from the current level.",
    tags=["tf2", "clean", "undo", "delete", "safe"],
)
def run_clean_imported(**kwargs) -> dict[str, Any]:
    if not IN_UNREAL:
        return {"status": "error", "error": "This tool must be run inside UEFN."}
    actor_sub = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
    deleted = 0
    with unreal.ScopedEditorTransaction("TF2 Clean Imported Actors") as _:
        for actor in actor_sub.get_all_level_actors():
            if not actor:
                continue
            if TAG_TF2_IMPORTED in {str(t) for t in actor.tags} or str(actor.get_folder_path()).startswith("TF2_Map"):
                actor_sub.destroy_actor(actor)
                deleted += 1
    return {"status": "ok", "deleted_count": deleted}


@register_tool(
    name="tf2_import_assets_only", category="TF2",
    description="Imports only Meshes, Textures, and Audio from the UEFN export folder.",
    tags=["tf2", "import", "assets"],
)
def run_import_assets_only(
    manifest_path: str = "", batch_size: int = 50, build_materials: bool = True,
    offset: int = 0, limit: int = 0, **kwargs,
) -> dict[str, Any]:
    manifest_file, err = _prep(manifest_path)
    if err:
        return err
    base_pkg = _base_content_path()
    ar = _import_all_assets(manifest_file.parent, base_pkg, batch_size=batch_size, offset=offset, limit=limit)
    mr = _configure_textures_and_materials(manifest_file.parent, base_pkg) if build_materials else {"materials_created": 0, "manual_steps": [], "failures": []}
    return {
        "status": "ok", "project_mount": base_pkg,
        "total_tasks": ar.get("total_tasks", 0), "imported_count": ar.get("imported_count", 0),
        "materials_created": mr.get("materials_created", 0), "manual_steps": mr.get("manual_steps", []),
        "failures": ar.get("failures", []) + mr.get("failures", []),
    }


@register_tool(
    name="tf2_spawn_actors_only", category="TF2",
    description="Spawns actors from map_manifest.json assuming assets are already imported.",
    tags=["tf2", "spawn", "actors", "batch"],
)
def run_spawn_actors_only(
    manifest_path: str = "", batch_size: int = 250, include_skybox: bool = True,
    offset: int = 0, limit: int = 0, **kwargs,
) -> dict[str, Any]:
    manifest_file, err = _prep(manifest_path)
    if err:
        return err
    with open(manifest_file, "r", encoding="utf-8") as f:
        data = json.load(f)
    actors = data.get("actors", [])
    _derive_skin_remaps(actors)
    if not include_skybox:
        actors = [a for a in actors if not a.get("is_skybox", False)]
    total_actors = len(actors)
    if offset > 0 or limit > 0:
        actors = actors[offset:(offset + limit if limit > 0 else total_actors)]
    res = _spawn_actors_in_batches(actors, _base_content_path(), batch_size=max(1, batch_size), sky_camera=data.get("sky_camera"))
    if offset == 0 and limit == 0:
        _apply_environment_atmosphere(data)
    return {
        "status": "ok", "total_manifest_actors": total_actors, "expected_actors": len(actors),
        "spawned_count": res.get("spawned_count", 0), "skipped_no_asset": res.get("skipped_no_asset", []),
        "unresolved_slots": res.get("unresolved_slots", []), "failures": res.get("failures", []),
    }


@register_tool(
    name="tf2_build_materials", category="TF2",
    description="Auto-creates Master Materials and builds MaterialInstanceConstants from materials_index.json.",
    tags=["tf2", "materials", "textures", "batch"],
)
def run_build_materials(
    manifest_path: str = "", configure_textures: bool = False,
    offset: int = 0, limit: int = 0, repair_existing: bool = False, **kwargs,
) -> dict[str, Any]:
    manifest_file, err = _prep(manifest_path)
    if err:
        return err
    base_pkg = _base_content_path()
    res = _configure_textures_and_materials(
        manifest_file.parent, base_pkg, configure_textures=configure_textures,
        mi_offset=offset, mi_limit=limit, repair_existing=repair_existing,
    )
    return {"status": "ok", "project_mount": base_pkg, **res}


@register_tool(
    name="tf2_configure_textures", category="TF2",
    description="Applies sRGB / compression settings to a slice of textures (offset, limit) and saves them.",
    tags=["tf2", "textures", "normalmap", "batch"],
)
def run_configure_textures(manifest_path: str = "", offset: int = 0, limit: int = 50, **kwargs) -> dict[str, Any]:
    manifest_file, err = _prep(manifest_path)
    if err:
        return err
    index_file = manifest_file.parent / "Materials" / "materials_index.json"
    if not index_file.exists():
        return {"status": "error", "error": f"Materials index not found: {index_file}"}
    with open(index_file, "r", encoding="utf-8") as f:
        textures = list(json.load(f).get("textures", {}).items())
    batch = textures[offset:(offset + limit if limit > 0 else len(textures))]
    base_pkg = _base_content_path()
    failures, dirty = [], []
    for stem, meta in batch:
        tex = load_asset(f"{base_pkg}/Textures/{stem}")
        if not isinstance(tex, unreal.Texture2D):
            failures.append(f"Texture asset not found: {stem}")
            continue
        try:
            if _apply_texture_settings(tex, meta):
                dirty.append(tex)
        except Exception as e:
            failures.append(f"Texture config error ({stem}): {e}")
    _save_and_collect(dirty)
    nxt = offset + len(batch)
    return {
        "status": "ok", "total_textures": len(textures), "processed": len(batch),
        "changed": len(dirty), "next_offset": nxt if nxt < len(textures) else None, "failures": failures,
    }


def _derive_skin_remaps(actors: list[dict[str, Any]]) -> None:
    """Derive material_slot_remap from a skin-0 instance for manifests missing it."""
    def _skin(a: dict[str, Any]) -> int:
        return int((a.get("source_entity_data") or {}).get("skin", 0) or 0)

    base: dict[str, list[str]] = {}
    for a in actors:
        if a.get("asset_reference") and _skin(a) == 0 and a.get("material_overrides"):
            base.setdefault(a["asset_reference"], a["material_overrides"])
    for a in actors:
        skin0, skinned = base.get(a.get("asset_reference")), a.get("material_overrides") or []
        if _skin(a) == 0 or "material_slot_remap" in a or not skin0 or len(skin0) != len(skinned):
            continue
        a["material_slot_remap"] = {o: n for o, n in zip(skin0, skinned) if o != n}


def _resolve_slot_materials(
    slot_names: list[str], mat_overrides: list[str], skin_idx: int = 0, slot_remap: Optional[dict[str, str]] = None,
) -> list[str]:
    """Pick the MI name per slot; slot names win over position unless skinned without remap."""
    if not slot_names or (skin_idx != 0 and slot_remap is None):
        return list(mat_overrides)
    out: list[str] = []
    for i, name in enumerate(slot_names):
        if slot_remap and name in slot_remap:
            out.append(slot_remap[name])
        elif name.startswith("MI_") or name in mat_overrides:
            out.append(name)
        else:
            out.append(mat_overrides[i] if i < len(mat_overrides) else "")
    return out


def _assign_actor_materials(
    sm_comp: Any, actor_data: dict[str, Any], base_pkg: str,
    mat_cache: dict[str, Optional[Any]], unresolved: Optional[list[str]] = None,
) -> int:
    try:
        slot_names = [str(n) for n in sm_comp.get_material_slot_names()]
    except Exception:
        slot_names = []
    names = _resolve_slot_materials(
        slot_names, actor_data.get("material_overrides", []),
        int((actor_data.get("source_entity_data") or {}).get("skin", 0) or 0),
        actor_data.get("material_slot_remap"),
    )
    assigned = 0
    for si, mi_name in enumerate(names):
        mi_obj = None
        if mi_name:
            if mi_name not in mat_cache:
                mat_cache[mi_name] = load_asset(f"{base_pkg}/Materials/{mi_name}")
            mi_obj = mat_cache[mi_name]
        if isinstance(mi_obj, unreal.MaterialInterface):
            sm_comp.set_material(si, mi_obj)
            assigned += 1
        elif unresolved is not None:
            unresolved.append(f"{actor_data.get('actor_name')}: slot {si} '{slot_names[si] if si < len(slot_names) else '?'}' -> '{mi_name}'")
    return assigned


@register_tool(
    name="tf2_apply_materials", category="TF2",
    description="Applies MI_* MaterialInstances (and refreshes StaticMesh assets) on spawned TF2 actors in batches.",
    tags=["tf2", "materials", "actors", "batch"],
)
def run_apply_materials(
    manifest_path: str = "", offset: int = 0, limit: int = 0, refresh_mesh: bool = False, **kwargs,
) -> dict[str, Any]:
    manifest_file, err = _prep(manifest_path)
    if err:
        return err
    with open(manifest_file, "r", encoding="utf-8") as f:
        data = json.load(f)
    _derive_skin_remaps(data.get("actors", []))
    manifest_map = {a.get("actor_name", ""): a for a in data.get("actors", []) if a.get("actor_name")}
    base_pkg = _base_content_path()
    if offset == 0 and limit == 0:
        _bind_static_mesh_default_materials(base_pkg, f"{base_pkg}/Materials")
    actor_sub = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
    tf2_meshes = [
        a for a in actor_sub.get_all_level_actors()
        if isinstance(a, unreal.StaticMeshActor) and a.get_actor_label() in manifest_map
    ]
    total = len(tf2_meshes)
    if offset > 0 or limit > 0:
        tf2_meshes = tf2_meshes[offset:(offset + limit if limit > 0 else total)]

    mat_cache: dict[str, Optional[unreal.MaterialInterface]] = {}
    mesh_cache: dict[str, Optional[unreal.StaticMesh]] = {}
    updated, slots_set, unresolved = 0, 0, []
    with unreal.ScopedEditorTransaction(f"TF2 Apply Materials {offset}-{offset + len(tf2_meshes)}") as _:
        for actor in tf2_meshes:
            rec = manifest_map[actor.get_actor_label()]
            sm_comp = getattr(actor, "static_mesh_component", None)
            if not sm_comp:
                continue
            asset_ref = rec.get("asset_reference") or ""
            if refresh_mesh and asset_ref.endswith(".fbx"):
                mesh_stem = Path(asset_ref).stem
                if mesh_stem not in mesh_cache:
                    mesh_cache[mesh_stem] = load_asset(f"{base_pkg}/Meshes/{mesh_stem}")
                sm = mesh_cache[mesh_stem]
                if isinstance(sm, unreal.StaticMesh):
                    sm_comp.set_static_mesh(sm)
            slots_set += _assign_actor_materials(sm_comp, rec, base_pkg, mat_cache, unresolved)
            updated += 1
    return {
        "status": "ok", "total_actors": total, "updated_actors": updated,
        "slots_assigned": slots_set, "unresolved_slots": unresolved,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Internal Implementation Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _resolve_manifest_path(user_path: str) -> Path:
    if user_path and user_path.strip():
        return Path(user_path.strip())
    proj_dir = Path(unreal.Paths.convert_relative_path_to_full(unreal.Paths.project_dir())) if IN_UNREAL else Path.cwd()
    for rel in (("Saved", "UEFN_Export"), ("Content", "TF2_Export"), ("docs",)):
        c = proj_dir.joinpath(*rel, "map_manifest.json")
        if c.exists():
            return c
    return proj_dir / "Saved" / "UEFN_Export" / "map_manifest.json"


def _import_all_assets(manifest_dir: Path, base_pkg: str, batch_size: int = 50, offset: int = 0, limit: int = 0) -> dict[str, Any]:
    asset_tools = unreal.AssetToolsHelpers.get_asset_tools()
    failures, pending_specs = [], []
    for sub in ("Meshes", "Textures", "Materials", "Audio"):
        ensure_folder(f"{base_pkg}/{sub}")
    for sub, globs, kind in (("Meshes", ("*.fbx",), "mesh"), ("Textures", ("*.png", "*.tga"), "tex"), ("Audio", ("*.wav",), "audio")):
        d = manifest_dir / sub
        if d.exists():
            files = sorted(p for g in globs for p in d.glob(g))
            pending_specs.extend((kind, p) for p in files)
    total_tasks = len(pending_specs)
    if offset > 0 or limit > 0:
        pending_specs = pending_specs[offset:(offset + limit if limit > 0 else total_tasks)]

    tasks: list[unreal.AssetImportTask] = []
    for kind, src_path in pending_specs:
        t = unreal.AssetImportTask()
        t.filename, t.destination_name = str(src_path), src_path.stem
        t.replace_existing = t.automated = t.save = True
        if kind == "mesh":
            t.destination_path = f"{base_pkg}/Meshes"
            fbx = unreal.FbxImportUI()
            fbx.import_mesh, fbx.import_textures, fbx.import_materials, fbx.import_as_skeletal = True, False, False, False
            fbx.static_mesh_import_data.combine_meshes = True
            fbx.static_mesh_import_data.auto_generate_collision = False
            try:
                fbx.static_mesh_import_data.set_editor_property("vertex_color_import_option", unreal.VertexColorImportOption.REPLACE)
            except Exception as e:
                log_warning(f"Could not request vertex color import for {src_path.stem}: {e}")
            t.options = fbx
        else:
            t.destination_path = f"{base_pkg}/{'Textures' if kind == 'tex' else 'Audio'}"
        tasks.append(t)

    imported_count = 0
    for i in range(0, len(tasks), batch_size):
        chunk = tasks[i:i + batch_size]
        try:
            asset_tools.import_asset_tasks(chunk)
            for t in chunk:
                if getattr(t, "imported_object_paths", None) or (hasattr(t, "get_objects") and t.get_objects()):
                    imported_count += 1
        except Exception as e:
            failures.append(f"Asset import batch {i} error: {e}")

    mesh_stems = sorted({t.destination_name for t in tasks if t.destination_path.endswith("/Meshes")})
    sms = unreal.get_editor_subsystem(unreal.StaticMeshEditorSubsystem)
    for stem in mesh_stems:
        sm = load_asset(f"{base_pkg}/Meshes/{stem}")
        if not isinstance(sm, unreal.StaticMesh):
            continue
        try:
            _configure_mesh_collision(sm, stem, sms)
            _configure_mesh_lods(sm, stem, sms)
            save_asset(f"{base_pkg}/Meshes/{stem}")
        except Exception as e:
            log_warning(f"Could not configure static mesh {stem}: {e}")

    try:
        unreal.SystemLibrary.collect_garbage()
    except Exception:
        pass
    return {"total_tasks": total_tasks, "imported_count": imported_count, "failures": failures}


_LOD_PROFILES: dict[str, list[tuple[float, float, float]]] = {
    "arch": [(0.90, 0.15, 6.0), (0.80, 0.30, 10.0)],
    "brush": [(0.85, 0.50, 6.0), (0.70, 1.00, 10.0)],
    "prop": [(0.75, 1.50, 6.0), (0.50, 3.00, 10.0)],
}


def _lod_profile_for_mesh(stem: str) -> list[tuple[float, float, float]]:
    """Return conservative LOD1/LOD2 reduction targets by mesh role (LOD0 is never reduced)."""
    s = stem.lower()
    if "world_chunk" in s or "disp_chunk" in s or "skybox" in s:
        return _LOD_PROFILES["arch"]
    if s.startswith("sm_brush_"):
        return _LOD_PROFILES["brush"]
    return _LOD_PROFILES["prop"]


def _configure_mesh_lods(sm: Any, stem: str, sms: Any) -> None:
    """Keep LOD0 intact and harden LOD1/LOD2 against silhouette cracks on low-end devices."""
    if not sms:
        return
    cnt = sms.get_lod_count(sm)
    if cnt < 2:
        return
    imp = unreal.MeshReductionOptionsImportance
    crit = unreal.StaticMeshReductionTerimationCriterion.ANY
    prof = _lod_profile_for_mesh(stem)
    for li in range(1, min(cnt, 3)):
        pct, dev, px = prof[li - 1]
        rs = sms.get_lod_reduction_settings(sm, li)
        rs.termination_criterion = crit
        rs.percent_triangles = pct
        rs.max_deviation = dev
        rs.pixel_error = px
        rs.silhouette_importance = imp.HIGHEST
        rs.shading_importance = imp.HIGH
        rs.texture_importance = imp.HIGH
        sms.set_lod_reduction_settings(sm, li, rs)
    ss = list(sms.get_lod_screen_sizes(sm) or [])
    if len(ss) >= 2:
        ss[1] = 0.14
        if len(ss) >= 3:
            ss[2] = 0.04
        sms.set_lod_screen_sizes(sm, ss)


def _configure_mesh_collision(sm: Any, stem: str, sms: Any) -> None:
    """Use LOD0 complex-as-simple double-sided collision on solid meshes and disable water section collision."""
    sm.set_editor_property("lod_for_collision", 0)
    is_arch = "world_chunk" in stem or "disp_chunk" in stem or stem.startswith("SM_brush_")
    is_solid = not any(k in stem for k in ("overlays_chunk", "skybox_", "lightshaft", "illusionary"))
    if is_solid:
        if sms:
            sms.set_collision_complexity(sm, unreal.CollisionTraceFlag.CTF_USE_COMPLEX_AS_SIMPLE)
        bs = sm.get_editor_property("body_setup")
        if bs:
            bs.set_editor_property("double_sided_geometry", True)
        if sms and "world_chunk" in stem:
            mats = sm.static_materials
            for si in range(sm.get_num_sections(0)):
                slot = sms.get_lod_material_slot(sm, 0, si)
                sn = str(mats[slot].material_slot_name).lower() if 0 <= slot < len(mats) else ""
                if "water" in sn.split("_"):
                    sms.enable_section_collision(sm, False, 0, si)
    if sms and is_arch:
        b = sms.get_lod_build_settings(sm, 0)
        b.generate_distance_field_as_if_two_sided = True
        b.distance_field_resolution_scale = 2.0
        sms.set_lod_build_settings(sm, 0, b)


def _ensure_master_material(
    materials_pkg: str, master_name: str, default_diffuse: Optional[Any], default_normal: Optional[Any],
) -> Optional[Any]:
    """Create a UEFN Master Material with MaterialEditingLibrary if missing."""
    is_decal, is_soft_decal = "Decal" in master_name, master_name == "M_Master_Decal_Soft"
    is_masked = ("Masked" in master_name) or (is_decal and not is_soft_decal)
    is_additive = "Additive" in master_name
    is_translucent = (any(k in master_name for k in ("Translucent", "Water", "Additive")) or is_soft_decal) and not is_masked
    is_unlit, is_disp = "Unlit" in master_name, "Displacement" in master_name
    is_two_sided = any(k in master_name for k in ("World", "Water", "Displacement", "Decal", "Masked", "Translucent", "Additive"))

    master_path = f"{materials_pkg}/{master_name}"
    def_white = load_asset(f"{materials_pkg.rsplit('/', 1)[0]}/Textures/T_uefn_white_D") or default_diffuse
    mat, mel, eal = None, unreal.MaterialEditingLibrary, unreal.EditorAssetLibrary
    if eal.does_asset_exist(master_path):
        ex = load_asset(master_path)
        if isinstance(ex, unreal.Material):
            need_rebuild = (
                (is_masked and ex.get_editor_property("blend_mode") != unreal.BlendMode.BLEND_MASKED)
                or (is_translucent and not is_additive and ex.get_editor_property("translucency_lighting_mode") != unreal.TranslucencyLightingMode.TLM_SURFACE_PER_PIXEL_LIGHTING)
                or (not is_unlit and not is_decal and not is_disp and (
                    "EmissiveStrength" not in mel.get_scalar_parameter_names(ex)
                    or mel.get_material_default_texture_parameter_value(ex, "EmissiveMask") != def_white
                ))
            )
            if not need_rebuild:
                return ex
            mel.delete_all_material_expressions(ex)
            mat = ex

    try:
        if mat is None:
            mat = unreal.AssetToolsHelpers.get_asset_tools().create_asset(master_name, materials_pkg, unreal.Material, unreal.MaterialFactoryNew())
        if not isinstance(mat, unreal.Material):
            return None
        try:
            if is_masked:
                mat.set_editor_property("blend_mode", unreal.BlendMode.BLEND_MASKED)
                if is_decal:
                    mat.set_editor_property("opacity_mask_clip_value", 0.25)
            elif is_additive:
                mat.set_editor_property("blend_mode", unreal.BlendMode.BLEND_ADDITIVE)
            elif is_translucent:
                mat.set_editor_property("blend_mode", unreal.BlendMode.BLEND_TRANSLUCENT)
                mat.set_editor_property("translucency_lighting_mode", unreal.TranslucencyLightingMode.TLM_SURFACE_PER_PIXEL_LIGHTING)
            if is_unlit:
                mat.set_editor_property("shading_model", unreal.MaterialShadingModel.MSM_UNLIT)
            if is_two_sided:
                mat.set_editor_property("two_sided", True)
        except Exception:
            pass

        def mk(cls, x, y, pn=None, val=None, tex=None):
            e = mel.create_material_expression(mat, cls, x, y)
            if pn: e.set_editor_property("parameter_name", pn)
            if val is not None: e.set_editor_property("default_value", val)
            if tex: e.set_editor_property("texture", tex)
            return e

        cn, cp, mp = mel.connect_material_expressions, mel.connect_material_property, unreal.MaterialProperty
        mt, mv, ms, mm = (
            unreal.MaterialExpressionTextureSampleParameter2D, unreal.MaterialExpressionVectorParameter,
            unreal.MaterialExpressionScalarParameter, unreal.MaterialExpressionMultiply,
        )
        base_tex = mk(mt, -500, -150, "BaseColorTexture", tex=default_diffuse)
        color_src = base_tex
        if is_disp:
            bt2, vc = mk(mt, -500, 120, "BaseColorTexture2", tex=default_diffuse), mk(unreal.MaterialExpressionVertexColor, -500, 320)
            lerp = mk(unreal.MaterialExpressionLinearInterpolate, -240, -20)
            cn(base_tex, "RGB", lerp, "A"); cn(bt2, "RGB", lerp, "B"); cn(vc, "A", lerp, "Alpha")
            color_src = lerp

        tint, mul = mk(mv, -260, -300, "BaseColorTint", unreal.LinearColor(1, 1, 1, 1)), mk(mm, -80, -150)
        cn(color_src, "" if is_disp else "RGB", mul, "A"); cn(tint, "RGB", mul, "B")

        if is_unlit:
            cp(mul, "", mp.MP_EMISSIVE_COLOR)
        else:
            cp(mul, "", mp.MP_BASE_COLOR)
            cp(mk(ms, -200, 150, "Roughness", 0.85), "", mp.MP_ROUGHNESS)
            cp(mk(ms, -200, 260, "Specular", 0.2), "", mp.MP_SPECULAR)
            if not is_decal and not is_disp:
                es = mk(ms, -220, -40, "EmissiveStrength", 0.0)
                et = mk(mv, -260, -180, "EmissiveTint", unreal.LinearColor(1, 1, 1, 1))
                em = mk(mt, -500, -40, "EmissiveMask", tex=def_white)
                m1, m2, m3 = mk(mm, -120, -90), mk(mm, -20, -90), mk(mm, 60, -90)
                cn(mul, "", m1, "A"); cn(et, "RGB", m1, "B")
                cn(m1, "", m2, "A"); cn(em, "RGB", m2, "B")
                cn(m2, "", m3, "A"); cn(es, "", m3, "B")
                cp(m3, "", mp.MP_EMISSIVE_COLOR)
            if default_normal:
                nt = mk(mt, -500, 420, "NormalTexture", tex=default_normal)
                try: nt.set_editor_property("sampler_type", unreal.MaterialSamplerType.SAMPLERTYPE_NORMAL)
                except Exception: pass
                cp(nt, "RGB", mp.MP_NORMAL)

        if is_masked:
            cp(base_tex, "A", mp.MP_OPACITY_MASK)
        elif is_translucent:
            op, om = mk(ms, -260, 40, "Opacity", 0.7 if "Water" in master_name else 1.0), mk(mm, -80, 40)
            cn(base_tex, "A", om, "A"); cn(op, "", om, "B")
            cp(om, "", mp.MP_OPACITY)

        mel.recompile_material(mat)
        return mat
    except Exception as e:
        log_warning(f"Failed creating Master Material {master_name}: {e}")
        return None


def _create_tf2_material_instance(master_path: str, mi_name: str, materials_pkg: str) -> tuple[Optional[Any], bool]:
    parent = load_asset(master_path)
    if not isinstance(parent, unreal.MaterialInterface):
        return None, False
    full_path, eal, mel = f"{materials_pkg}/{mi_name}", unreal.EditorAssetLibrary, unreal.MaterialEditingLibrary
    def _set_parent(mi_obj):
        try: mel.set_material_instance_parent(mi_obj, parent)
        except Exception: mi_obj.set_editor_property("parent", parent)
    if eal.does_asset_exist(full_path):
        ex = load_asset(full_path)
        if isinstance(ex, unreal.MaterialInstanceConstant):
            changed = ex.get_editor_property("parent") != parent
            if changed:
                _set_parent(ex)
            return ex, changed
    try:
        mi = unreal.AssetToolsHelpers.get_asset_tools().create_asset(mi_name, materials_pkg, unreal.MaterialInstanceConstant, unreal.MaterialInstanceConstantFactoryNew())
        if not isinstance(mi, unreal.MaterialInstanceConstant):
            return None, False
        _set_parent(mi)
        return mi, True
    except Exception as e:
        log_warning(f"Failed creating MI {mi_name} from {master_path}: {e}")
        return None, False


def _apply_texture_settings(tex_obj: Any, meta: dict[str, Any]) -> bool:
    tt = meta.get("texture_type", "diffuse")
    wanted: list[tuple[str, Any]] = [("srgb", bool(meta.get("is_srgb", True)))]
    if tt == "normal":
        wanted.extend([("compression_settings", unreal.TextureCompressionSettings.TC_NORMALMAP), ("lod_group", unreal.TextureGroup.TEXTUREGROUP_WORLD_NORMAL_MAP)])
    elif tt in ("mask", "blend"):
        wanted.append(("compression_settings", unreal.TextureCompressionSettings.TC_MASKS))
    changed = False
    for p, v in wanted:
        if tex_obj.get_editor_property(p) != v:
            tex_obj.set_editor_property(p, v)
            changed = True
    return changed


def _save_and_collect(dirty_assets: list[Any]) -> None:
    if dirty_assets:
        eal = unreal.EditorAssetLibrary
        try:
            eal.save_loaded_assets(dirty_assets, only_if_is_dirty=True)
        except Exception:
            for obj in dirty_assets:
                try: eal.save_loaded_asset(obj, only_if_is_dirty=True)
                except Exception: pass
    try: unreal.SystemLibrary.collect_garbage()
    except Exception: pass


def _configure_textures_and_materials(
    manifest_dir: Path, base_pkg: str, configure_textures: bool = True,
    mi_offset: int = 0, mi_limit: int = 0, repair_existing: bool = False,
) -> dict[str, Any]:
    index_file = manifest_dir / "Materials" / "materials_index.json"
    if not index_file.exists():
        return {"total_materials": 0, "materials_created": 0, "manual_steps": [], "failures": []}
    with open(index_file, "r", encoding="utf-8") as f:
        index_data = json.load(f)

    failures, manual_steps, dirty_assets = [], [], []
    tex_cache: dict[str, Optional[Any]] = {}
    eal, mel = unreal.EditorAssetLibrary, unreal.MaterialEditingLibrary

    def _get_tex(stem: str) -> Optional[Any]:
        if stem not in tex_cache:
            tex_cache[stem] = load_asset(f"{base_pkg}/Textures/{stem}")
        return tex_cache[stem]

    if configure_textures:
        for tex_stem, meta in index_data.get("textures", {}).items():
            tex_obj = _get_tex(tex_stem)
            if isinstance(tex_obj, unreal.Texture2D):
                try:
                    if _apply_texture_settings(tex_obj, meta):
                        dirty_assets.append(tex_obj)
                except Exception as e:
                    failures.append(f"Texture {tex_stem}: {e}")

    materials_pkg = f"{base_pkg}/Materials"
    ensure_folder(materials_pkg)
    default_diffuse, default_normal = load_asset("/Engine/EngineResources/DefaultTexture"), None
    for tex_stem, meta in index_data.get("textures", {}).items():
        tt = meta.get("texture_type")
        if tt == "diffuse" and default_diffuse is None:
            cand = _get_tex(tex_stem)
            if isinstance(cand, unreal.Texture):
                default_diffuse = cand
        elif tt == "normal" and default_normal is None:
            cand = _get_tex(tex_stem)
            if isinstance(cand, unreal.Texture):
                default_normal = cand
                try:
                    if _apply_texture_settings(cand, meta):
                        dirty_assets.append(cand)
                except Exception as e:
                    failures.append(f"Texture {tex_stem}: {e}")
        if default_diffuse is not None and default_normal is not None:
            break

    all_mat_items = list(index_data.get("materials", {}).items())
    total_materials = len(all_mat_items)
    if mi_offset > 0 or mi_limit > 0:
        all_mat_items = all_mat_items[mi_offset:(mi_offset + mi_limit if mi_limit > 0 else total_materials)]

    materials_created, materials_repaired = 0, 0
    missing_masters: set[str] = set()
    for mi_name, spec in all_mat_items:
        master_name = spec.get("master_material_name", "M_Master_World")
        master_path = f"{materials_pkg}/{master_name}"
        if not eal.does_asset_exist(master_path):
            m_obj = _ensure_master_material(materials_pkg, master_name, default_diffuse, default_normal)
            if m_obj is not None:
                dirty_assets.append(m_obj)
        if not eal.does_asset_exist(master_path):
            fb = f"{materials_pkg}/M_Master_Fallback"
            if not eal.does_asset_exist(fb):
                fb_obj = _ensure_master_material(materials_pkg, "M_Master_Fallback", default_diffuse, default_normal)
                if fb_obj is not None:
                    dirty_assets.append(fb_obj)
            if eal.does_asset_exist(fb):
                master_path = fb
            else:
                missing_masters.add(master_name)
                continue

        mi, _created = _create_tf2_material_instance(master_path, mi_name, materials_pkg)
        if mi is None:
            failures.append(f"Failed creating MI {mi_name}")
            continue
        if not _created:
            if not repair_existing:
                continue
            try:
                mel.clear_all_material_instance_parameters(mi)
                parent = load_asset(master_path)
                if parent and mi.get_editor_property("parent") != parent:
                    mel.set_material_instance_parent(mi, parent)
            except Exception as e:
                failures.append(f"Re-parent {mi_name}: {e}")

        for p_name, tex_stem in spec.get("textures", {}).items():
            tex_obj = _get_tex(tex_stem)
            if not isinstance(tex_obj, unreal.Texture):
                failures.append(f"{mi_name}: missing tex '{tex_stem}' for {p_name}")
                continue
            try: set_mi_texture(mi, p_name, tex_obj)
            except Exception as e: failures.append(f"{mi_name}.{p_name}: {e}")
        for fn, items in (
            (set_mi_scalar, ((k, float(v)) for k, v in spec.get("scalars", {}).items())),
            (set_mi_vector, ((k, unreal.LinearColor(*v[:4])) for k, v in spec.get("vectors", {}).items() if len(v) >= 4)),
        ):
            for p_name, p_val in items:
                try: fn(mi, p_name, p_val)
                except Exception as e: failures.append(f"{mi_name}.{p_name}: {e}")
        try: mel.update_material_instance(mi)
        except Exception: pass
        dirty_assets.append(mi)
        materials_created += 1 if _created else 0
        materials_repaired += 0 if _created else 1

    _save_and_collect(dirty_assets)
    if mi_offset == 0 and mi_limit == 0:
        _bind_static_mesh_default_materials(base_pkg, materials_pkg)
    if missing_masters:
        manual_steps.append(f"Missing masters in {materials_pkg}: {', '.join(sorted(missing_masters))}")
    return {
        "total_materials": total_materials, "materials_created": materials_created,
        "materials_repaired": materials_repaired, "manual_steps": manual_steps, "failures": failures,
    }


def _bind_static_mesh_default_materials(base_pkg: str, materials_pkg: str) -> int:
    """Bind matching MI_* assets onto each StaticMesh's default material slots."""
    al = unreal.EditorAssetLibrary
    cache: dict[str, Any] = {}
    dirty: list[Any] = []
    bound = 0
    for ap in (al.list_assets(f"{base_pkg}/Meshes", recursive=False) or []):
        sm = load_asset(ap.split(".")[0])
        if not isinstance(sm, unreal.StaticMesh):
            continue
        changed = False
        for i, st in enumerate(sm.get_editor_property("static_materials") or []):
            sn = str(st.material_slot_name)
            if sn not in cache:
                cache[sn] = load_asset(f"{materials_pkg}/{sn}")
            mi = cache[sn]
            if isinstance(mi, unreal.MaterialInterface) and sm.get_material(i) != mi:
                sm.set_material(i, mi)
                changed = True
                bound += 1
        if changed:
            dirty.append(sm)
    _save_and_collect(dirty)
    return bound


def project_skybox_actor_transform(
    loc_list: list[float],
    scale_list: list[float],
    is_skybox: bool,
    sky_camera: Optional[dict[str, Any]],
) -> tuple[list[float], list[float]]:
    """Project a 3D skybox actor's miniature location & scale to full 1:1 world space."""
    if not is_skybox or not sky_camera:
        return [float(loc_list[0]), float(loc_list[1]), float(loc_list[2])], [
            float(scale_list[0]), float(scale_list[1]), float(scale_list[2])
        ]
    sky_origin = sky_camera.get("unreal_location", [0.0, 0.0, 0.0])
    sky_scale = float(sky_camera.get("sky_scale", 16.0))
    return (
        [(float(loc_list[i]) - float(sky_origin[i])) * sky_scale for i in range(3)],
        [float(scale_list[i]) * sky_scale for i in range(3)],
    )


def _spawn_actors_in_batches(
    actors_data: list[dict[str, Any]],
    base_pkg: str,
    batch_size: int = 250,
    sky_camera: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    actor_sub = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
    spawned_count = 0
    failures: list[str] = []
    skipped_no_asset: list[str] = []
    unresolved: list[str] = []

    mesh_cache: dict[str, Optional[unreal.StaticMesh]] = {}
    mat_cache: dict[str, Optional[unreal.MaterialInterface]] = {}
    sound_cache: dict[str, Optional[unreal.SoundWave]] = {}

    total = len(actors_data)
    _cls_folders = {"worldspawn": "World", "displacement": "Displacements", "info_overlay": "Decals", "infodecal": "Decals"}
    for start in range(0, total, batch_size):
        batch = actors_data[start:start + batch_size]
        with unreal.ScopedEditorTransaction(f"TF2 Spawn Batch {start}-{start + len(batch)}") as _:
            for a_data in batch:
                actor_name = a_data.get("actor_name", f"TF2_Actor_{spawned_count}")
                asset_ref = a_data.get("asset_reference")
                loc_list = a_data.get("location", [0.0, 0.0, 0.0])
                rot_list = a_data.get("rotation", [0.0, 0.0, 0.0])
                scale_list = a_data.get("scale", [1.0, 1.0, 1.0])
                ent_class = a_data.get("entity_class", "prop_static")
                is_gameplay = a_data.get("is_gameplay_entity", False)
                is_skybox = a_data.get("is_skybox", False)
                audio_spec = a_data.get("audio_spec")

                loc_list, scale_list = project_skybox_actor_transform(loc_list, scale_list, is_skybox, sky_camera)
                loc = unreal.Vector(float(loc_list[0]), float(loc_list[1]), float(loc_list[2]))
                rot = unreal.Rotator(pitch=float(rot_list[0]), yaw=float(rot_list[1]), roll=float(rot_list[2]))
                scale = unreal.Vector(float(scale_list[0]), float(scale_list[1]), float(scale_list[2]))

                is_audio = audio_spec is not None or ent_class in ("ambient_generic", "env_soundscape", "env_soundscape_proxy")
                is_light = ent_class in ("light", "light_spot")
                if not asset_ref and not is_gameplay and not is_audio and not is_light:
                    skipped_no_asset.append(actor_name)
                    continue

                try:
                    if is_light:
                        lcls = unreal.SpotLight if ent_class == "light_spot" else unreal.PointLight
                        actor = actor_sub.spawn_actor_from_class(lcls, loc, rot)
                        lc = getattr(actor, "light_component", None) if actor else None
                        if lc:
                            ed = a_data.get("source_entity_data") or {}
                            rgb = list(ed.get("rgb", [255, 255, 255]))
                            if rgb == [255, 255, 255]:
                                rgb = [255, 242, 220]
                            br = float(ed.get("brightness", 200.0))
                            is_key = (ent_class == "light_spot" and br >= 1400.0)
                            props = [
                                ("mobility", unreal.ComponentMobility.STATIONARY if is_key else unreal.ComponentMobility.STATIC),
                                ("cast_shadows", is_key), ("intensity_units", unreal.LightUnits.CANDELAS),
                                ("intensity", max(3.0, br * 0.14)), ("attenuation_radius", min(2400.0, max(700.0, 500.0 + br))),
                                ("light_color", unreal.Color(r=int(rgb[0]), g=int(rgb[1]), b=int(rgb[2]), a=255)),
                                ("use_inverse_squared_falloff", True), ("indirect_lighting_intensity", 2.5), ("source_radius", 18.0),
                            ]
                            if ent_class == "light_spot":
                                outer = min(84.0, max(58.0, float(ed.get("outer_cone", 45.0))))
                                props.extend([("outer_cone_angle", outer), ("inner_cone_angle", min(outer * 0.55, float(ed.get("inner_cone", 20.0))))])
                            for k, v in props:
                                lc.set_editor_property(k, v)
                        folder = "TF2_Map/Lights"
                    elif is_audio:
                        actor = actor_sub.spawn_actor_from_class(unreal.AmbientSound, loc, rot)
                        if actor and asset_ref:
                            snd_stem = Path(asset_ref).stem
                            if snd_stem not in sound_cache:
                                sound_cache[snd_stem] = load_asset(f"{base_pkg}/Audio/{snd_stem}")
                            snd, comp = sound_cache[snd_stem], actor.get_component_by_class(unreal.AudioComponent)
                            if comp and snd:
                                comp.set_sound(snd)
                            if comp and audio_spec:
                                comp.set_volume_multiplier(float(audio_spec.get("volume", 1.0)))
                        folder = "TF2_Map/Audio"
                    elif is_gameplay and not asset_ref:
                        actor = actor_sub.spawn_actor_from_class(unreal.TargetPoint, loc, rot)
                        folder = f"TF2_Map/Gameplay/{ent_class}"
                    else:
                        actor = actor_sub.spawn_actor_from_class(unreal.StaticMeshActor, loc, rot)
                        if actor and asset_ref:
                            mesh_stem = Path(asset_ref).stem
                            if mesh_stem not in mesh_cache:
                                mesh_cache[mesh_stem] = load_asset(f"{base_pkg}/Meshes/{mesh_stem}")
                            mesh_obj, sm_comp = mesh_cache[mesh_stem], getattr(actor, "static_mesh_component", None)
                            if sm_comp and isinstance(mesh_obj, unreal.StaticMesh):
                                sm_comp.set_static_mesh(mesh_obj)
                                if is_skybox or ent_class in ("info_overlay", "infodecal", "func_illusionary", "func_door") or "lightshaft" in mesh_stem.lower():
                                    sm_comp.set_collision_profile_name(unreal.Name("NoCollision"))
                                if ent_class in ("info_overlay", "infodecal") or any(k in actor_name.lower() for k in ("lamp", "light", "bulb", "exit_sign")):
                                    sm_comp.set_cast_shadow(False)
                                elif ent_class in ("worldspawn", "displacement") or ent_class.startswith("func_"):
                                    sm_comp.set_editor_property("cast_shadow_as_two_sided", True)
                                _assign_actor_materials(sm_comp, a_data, base_pkg, mat_cache, unresolved)
                            else:
                                failures.append(f"{actor_name}: mesh asset '{mesh_stem}' not found")
                        sub_f = "Skybox" if is_skybox else _cls_folders.get(ent_class, "Brushes" if ent_class.startswith("func_") else "Props")
                        folder = f"TF2_Map/{sub_f}"

                    if not actor:
                        failures.append(f"spawn_actor_from_class returned None for {actor_name}")
                        continue
                    actor.set_actor_label(actor_name)
                    actor.set_actor_scale3d(scale)
                    actor.tags.append(unreal.Name(TAG_TF2_IMPORTED))
                    actor.set_folder_path(unreal.Name(folder))
                    if is_skybox or ent_class in ("worldspawn", "displacement", "info_overlay", "light", "light_spot"):
                        try:
                            actor.set_editor_property("is_spatially_loaded", False)
                        except Exception as e:
                            failures.append(f"{actor_name}: could not disable spatial loading: {e}")
                    spawned_count += 1
                except Exception as e:
                    failures.append(f"Exception spawning {actor_name}: {e}")

    return {
        "spawned_count": spawned_count, "failures": failures,
        "skipped_no_asset": skipped_no_asset, "unresolved_slots": unresolved,
    }


def _parse_rgb_triplet(raw: Any) -> Optional[list[float]]:
    if isinstance(raw, (list, tuple)) and len(raw) >= 3:
        return [float(raw[0]), float(raw[1]), float(raw[2])]
    if isinstance(raw, str) and raw.strip():
        parts = raw.replace(",", " ").split()
        if len(parts) >= 3:
            try:
                vals = [float(parts[0]), float(parts[1]), float(parts[2])]
                return [v / 255.0 for v in vals] if max(vals) > 1.0 else vals
            except ValueError:
                pass
    return None


def _apply_environment_atmosphere(manifest_data: dict[str, Any]) -> None:
    """Configure level atmosphere fog gently from manifest fog_settings or sky_camera."""
    fog = manifest_data.get("fog_settings") or manifest_data.get("sky_camera") or {}
    if not fog or str(fog.get("fog_enable", "1")) == "0":
        return
    rgb = _parse_rgb_triplet(fog.get("fog_color"))
    if not rgb:
        return
    lin = unreal.LinearColor(*(round(max(0.0, min(1.0, c)) ** 2.2, 4) for c in rgb[:3]), 1.0)
    try:
        raw_dens = float(fog.get("fog_max_density") or 0.25)
    except (TypeError, ValueError):
        raw_dens = 0.25
    density = max(0.001, min(0.02, raw_dens * 0.015))
    actor_sub = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
    for actor in actor_sub.get_all_level_actors():
        if not actor:
            continue
        cname = actor.get_class().get_name()
        if "DaySequenceModifier" in cname or "ExponentialHeightFog" in cname:
            target = getattr(actor, "component", None) or actor
            for prop, val in (("fog_inscattering_color", lin), ("fog_color", lin), ("fog_density", density)):
                try:
                    target.set_editor_property(prop, val)
                except Exception:
                    pass


def _write_import_report(output_dir: Path, results: dict[str, Any]) -> None:
    report_file = output_dir / "import_report.json"
    try:
        with open(report_file, "w", encoding="utf-8") as f:
            json.dump(results, f, indent=2)
    except Exception as e:
        log_warning(f"Could not write import_report.json: {e}")
