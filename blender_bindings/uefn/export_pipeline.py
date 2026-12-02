"""
export_pipeline.py — Master Orchestration Pipeline for UEFN Map Export
======================================================================

Orchestrates complete Team Fortress 2 (Source 1) map export to UEFN:
1. Auto-detects Steam / TF2 installation if not specified.
2. Mounts BSP embedded PakFile (Lump 40) with priority BEFORE TF2 VPK search paths.
3. Uses existing imported Blender scene objects OR imports the BSP cleanly inside Blender.
4. Exports spatially chunked world geometry and displacement meshes (tool faces culled).
5. Exports visible brush entities (func_door, func_brush, etc.) and extracts trigger bounds.
6. Exports BSP overlays (LUMP_OVERLAYS) and infodecal placements.
7. Deduplicates and exports every unique MDL prop (static, dynamic, physics) at local origin
   with UCX_ convex collision hulls and per-skin material overrides.
8. Detects sky_camera and tags/transforms 3D skybox entities.
9. Converts VTFs (DirectX normal preservation, SSBump conversion, POT clamping) and maps VMTs.
10. Extracts soundscripts, soundscapes, and ambient audio to 16-bit PCM WAV.
11. Writes map_manifest.json, Materials/materials_index.json, export_report.json, and export_report.md.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
from typing import Any, Optional

import numpy as np

try:
    import bpy
    from mathutils import Vector
    IN_BLENDER = True
except ImportError:
    bpy = None
    Vector = None
    IN_BLENDER = False

from SourceIO.library.shared.content_manager import ContentManager
from SourceIO.library.source1.bsp.bsp_file import open_bsp, VBSPFile
from SourceIO.library.source1.bsp.datatypes.static_prop_lump import StaticPropLump
from SourceIO.library.source1.bsp.lumps import (
    EntityLump,
    GameLump,
    OverlayLump,
    PakLump,
    StringsLump,
    TextureDataLump,
    TextureInfoLump,
)
from SourceIO.library.utils import FileBuffer, kv1
from SourceIO.library.utils.math_utilities import SOURCE1_HAMMER_UNIT_TO_METERS
from SourceIO.library.utils.tiny_path import TinyPath
from SourceIO.logger import SourceLogMan
from .audio_exporter import UEFNAudioExporter
from .coordinates import (
    SOURCE1_HU_TO_CM,
    blender_euler_to_unreal_rotation,
    blender_to_unreal_position,
    build_skin_slot_remap,
    material_ue_name,
    mesh_ue_name,
    parse_vector_string,
    sanitize_ue_name,
    skybox_to_world_transform,
    source_to_unreal_position,
    source_to_unreal_rotation,
    source_to_unreal_scale,
)
from .manifest_builder import PlacedActorRecord, UEFNManifestBuilder
from .material_mapper import UEFNMaterialMapper
from .mesh_exporter import ExportedMeshInfo, UEFNMeshExporter, get_material_source_path, is_tool_material
from .texture_converter import UEFNTextureConverter

log_manager = SourceLogMan()
logger = log_manager.get_logger("UEFN::ExportPipeline")

_STRIP_PATCH_RE = re.compile(r"_-?\d+_-?\d+_-?\d+.*$")

GAMEPLAY_ENTITY_CLASSES = {
    "info_player_teamspawn",
    "info_player_tfteamspawn",
    "team_control_point",
    "team_control_point_master",
    "trigger_capture_area",
    "item_teamflag",
    "func_capturezone",
    "func_flagdetectionzone",
    "func_respawnflag",
    "func_regenerate",
    "func_respawnroom",
    "func_respawnroomvisualizer",
    "func_nobuild",
    "func_door",
    "func_door_rotating",
    "func_button",
    "trigger_multiple",
    "trigger_once",
    "trigger_push",
    "trigger_teleport",
    "info_teleport_destination",
    "item_healthkit_small",
    "item_healthkit_medium",
    "item_healthkit_full",
    "item_ammopack_small",
    "item_ammopack_medium",
    "item_ammopack_full",
    "sky_camera",
    "water_lod_control",
    "light_environment",
    "info_observer_point",
}

LIGHT_ENTITY_CLASSES = {
    "light",
    "light_spot",
}

PROP_ENTITY_CLASSES = {
    "prop_dynamic",
    "prop_dynamic_override",
    "prop_physics",
    "prop_physics_override",
    "prop_physics_multiplayer",
    "prop_ragdoll",
}

# Trigger/logic brush classes whose geometry is invisible in game (we record their bounds instead of FBX)
INVISIBLE_BRUSH_ENTITIES = {
    "trigger_multiple",
    "trigger_once",
    "trigger_push",
    "trigger_teleport",
    "trigger_capture_area",
    "trigger_soundscape",
    "func_respawnroom",
    "func_capturezone",
    "func_nobuild",
    "func_areaportal",
    "func_occluder",
    "func_flagdetectionzone",
    "func_respawnflag",
}


def detect_tf2_game_dir() -> Optional[Path]:
    """
    Locate Team Fortress 2's 'tf' directory via Windows Registry and Steam's libraryfolders.vdf.
    """
    steam_paths: list[Path] = []
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
            val, _ = winreg.QueryValueEx(key, "SteamPath")
            if val:
                steam_paths.append(Path(val))
    except Exception:
        pass

    steam_paths.extend([
        Path(r"C:\Program Files (x86)\Steam"),
        Path(r"C:\Program Files\Steam"),
    ])

    lib_roots: list[Path] = []
    for sp in steam_paths:
        vdf_path = sp / "steamapps" / "libraryfolders.vdf"
        if vdf_path.exists():
            try:
                text = vdf_path.read_text(encoding="utf-8", errors="ignore")
                root = kv1.loads(text, str(vdf_path))
                _, block = root.top()
                if isinstance(block, kv1.KV1Block):
                    for _, entry in block.blocks():
                        lib_p = entry.get_string("path", "")
                        apps = entry.get("apps", None)
                        if lib_p:
                            p = Path(lib_p)
                            # Prioritize libraries explicitly listing AppID 440 (TF2)
                            if isinstance(apps, kv1.KV1Block) and "440" in apps:
                                lib_roots.insert(0, p)
                            else:
                                lib_roots.append(p)
            except Exception:
                pass
        if sp.exists() and sp not in lib_roots:
            lib_roots.append(sp)

    for lib in lib_roots:
        tf_dir = lib / "steamapps" / "common" / "Team Fortress 2" / "tf"
        if (tf_dir / "gameinfo.txt").exists():
            return tf_dir
    return None


def _inverse_bilinear_st(pt: np.ndarray, quad_2d: np.ndarray) -> tuple[float, float]:
    """Solve for bilinear parameters (s, t) of ``pt`` inside convex quad [q0, q1, q2, q3]."""
    q0, q1, q2, q3 = quad_2d
    e1 = q3 - q0
    e2 = q1 - q0
    e3 = q2 - q3 - q1 + q0
    s, t = 0.5, 0.5
    for _ in range(6):
        f = q0 + s * e1 + t * e2 + (s * t) * e3 - pt
        if float(f[0] * f[0] + f[1] * f[1]) < 1e-10:
            break
        j0 = e1 + t * e3
        j1 = e2 + s * e3
        det = float(j0[0] * j1[1] - j0[1] * j1[0])
        if abs(det) < 1e-12:
            break
        s -= float(f[0] * j1[1] - f[1] * j1[0]) / det
        t -= float(j0[0] * f[1] - j0[1] * f[0]) / det
    return s, t


def _clip_triangle_to_quad_2d(
    tri_2d: np.ndarray,
    tri_3d: np.ndarray,
    quad_2d: np.ndarray,
) -> list[tuple[np.ndarray, np.ndarray]]:
    """Sutherland-Hodgman clip a 3D triangle projected to 2D against convex ``quad_2d``."""
    area2 = 0.0
    for i in range(4):
        a = quad_2d[i]
        b = quad_2d[(i + 1) % 4]
        area2 += float(a[0] * b[1] - b[0] * a[1])
    if abs(area2) < 1e-8:
        return []
    sign = 1.0 if area2 > 0.0 else -1.0

    poly: list[tuple[np.ndarray, np.ndarray]] = [
        (tri_2d[0].copy(), tri_3d[0].copy()),
        (tri_2d[1].copy(), tri_3d[1].copy()),
        (tri_2d[2].copy(), tri_3d[2].copy()),
    ]
    eps = 1e-4
    for i in range(4):
        a = quad_2d[i]
        b = quad_2d[(i + 1) % 4]
        ex = float(b[0] - a[0])
        ey = float(b[1] - a[1])
        next_poly: list[tuple[np.ndarray, np.ndarray]] = []
        n_pts = len(poly)
        if n_pts == 0:
            return []
        for idx in range(n_pts):
            p2, p3 = poly[idx]
            q2, q3 = poly[(idx + 1) % n_pts]
            dp = sign * (ex * float(p2[1] - a[1]) - ey * float(p2[0] - a[0]))
            dq = sign * (ex * float(q2[1] - a[1]) - ey * float(q2[0] - a[0]))
            in_p = dp >= -eps
            in_q = dq >= -eps
            if in_p:
                next_poly.append((p2, p3))
                if not in_q:
                    denom = dp - dq
                    alpha = min(1.0, max(0.0, dp / denom)) if abs(denom) > 1e-12 else 0.0
                    next_poly.append((p2 + alpha * (q2 - p2), p3 + alpha * (q3 - p3)))
            elif in_q:
                denom = dp - dq
                alpha = min(1.0, max(0.0, dp / denom)) if abs(denom) > 1e-12 else 0.0
                next_poly.append((p2 + alpha * (q2 - p2), p3 + alpha * (q3 - p3)))
        poly = next_poly
    return poly if len(poly) >= 3 else []


def _overlay_quad_winding(dst_pos: np.ndarray, ov_normal: Any, base_idx: int) -> tuple[int, int, int, int]:
    """Return quad vertex order whose geometric normal aligns with ``ov_normal``."""
    cross_n = np.cross(dst_pos[1] - dst_pos[0], dst_pos[3] - dst_pos[0])
    if float(np.dot(cross_n, np.asarray(ov_normal, dtype=np.float32))) >= 0.0:
        return (base_idx, base_idx + 1, base_idx + 2, base_idx + 3)
    return (base_idx, base_idx + 3, base_idx + 2, base_idx + 1)


class UEFNExportOptions:
    def __init__(
        self,
        bsp_path: Path,
        tf2_game_dir: Optional[Path],
        export_root_dir: Path,
        generate_collision: bool = True,
        max_texture_size: int = 2048,
        world_chunk_size: float = 2048.0,
        export_audio: bool = True,
        cm_per_hu: float = SOURCE1_HU_TO_CM,
        scale_multiplier: float = 1.0,
        use_active_blender_scene: bool = True,
    ):
        self.bsp_path = Path(bsp_path)
        self.tf2_game_dir = Path(tf2_game_dir) if tf2_game_dir else detect_tf2_game_dir()
        self.export_root_dir = Path(export_root_dir)
        self.generate_collision = generate_collision
        self.max_texture_size = max_texture_size
        self.world_chunk_size = world_chunk_size
        self.export_audio = export_audio
        self.cm_per_hu = cm_per_hu
        self.scale_multiplier = scale_multiplier
        self.use_active_blender_scene = use_active_blender_scene


def _quat_xyzw_to_mat4(pos: Any, quat_xyzw: Any, scale: float = 1.0) -> np.ndarray:
    """Build a 4x4 homogeneous transform from translation and (x, y, z, w) quaternion."""
    x, y, z, w = [float(v) for v in quat_xyzw]
    n = (x * x + y * y + z * z + w * w) ** 0.5
    if n < 1e-8:
        rot = np.eye(3, dtype=np.float64)
    else:
        x, y, z, w = x / n, y / n, z / n, w / n
        rot = np.array([
            [1.0 - 2.0 * (y * y + z * z), 2.0 * (x * y - z * w),       2.0 * (x * z + y * w)],
            [2.0 * (x * y + z * w),       1.0 - 2.0 * (x * x + z * z), 2.0 * (y * z - x * w)],
            [2.0 * (x * z - y * w),       2.0 * (y * z + x * w),       1.0 - 2.0 * (x * x + y * y)],
        ], dtype=np.float64)
    mat = np.eye(4, dtype=np.float64)
    mat[:3, :3] = rot
    mat[:3, 3] = [float(pos[0]) * scale, float(pos[1]) * scale, float(pos[2]) * scale]
    return mat


def compute_mdl_idle_skin_matrices(mdl: Any, scale: float = 1.0) -> dict[str, np.ndarray]:
    """
    Compute per-bone M_idle_pose @ inv(M_bind) skinning matrices for non-static MDLs.
    Returns {} for static props (STUDIOHDR_FLAGS_STATIC_PROP = 0x10) or un-animated models.
    """
    if mdl is None or (int(getattr(mdl.header, "flags", 0)) & 0x10):
        return {}
    bones = getattr(mdl, "bones", None) or []
    animations = getattr(mdl, "animations", None) or []
    anim0 = animations[0] if animations else None
    if not bones or not anim0:
        return {}

    bind_mats: list[np.ndarray] = []
    pose_mats: list[np.ndarray] = []
    skin_mats: dict[str, np.ndarray] = {}
    for idx, bone in enumerate(bones):
        m_loc_bind = _quat_xyzw_to_mat4(bone.position, bone.quat, scale=scale)
        m_bind = (bind_mats[bone.parent_id] @ m_loc_bind) if bone.parent_id != -1 else m_loc_bind
        bind_mats.append(m_bind)

        tracks = anim0.get(bone.name)
        if tracks is not None and len(tracks) > 0:
            frame0 = tracks[0]
            rot_q = frame0["rot"]
            if float(np.linalg.norm(rot_q)) > 1e-6:
                m_loc_pose = _quat_xyzw_to_mat4(frame0["pos"], rot_q, scale=scale)
            else:
                m_loc_pose = m_loc_bind
        else:
            m_loc_pose = m_loc_bind

        m_pose = (pose_mats[bone.parent_id] @ m_loc_pose) if bone.parent_id != -1 else m_loc_pose
        pose_mats.append(m_pose)
        skin_mats[bone.name] = m_pose @ np.linalg.inv(m_bind)
    return skin_mats


def _apply_mdl_idle_pose_to_meshes(mesh_objs: list[Any], mdl: Any, scale: float) -> None:
    """Bake non-static MDL idle animation frame 0 into Blender mesh vertices before FBX export."""
    skin_mats = compute_mdl_idle_skin_matrices(mdl, scale=scale)
    if not skin_mats:
        return

    from mathutils import Matrix

    first_mat = next(iter(skin_mats.values()))
    all_identity = all(np.allclose(m, np.eye(4), atol=1e-4) for m in skin_mats.values())
    if all_identity:
        return
    all_rigid_same = all(np.allclose(m, first_mat, atol=1e-4) for m in skin_mats.values())

    for obj in mesh_objs:
        if obj is None or getattr(obj, "type", None) != "MESH":
            continue
        if all_rigid_same:
            obj.data.transform(Matrix(first_mat.tolist()))
            obj.data.update()
            continue
        vg_mats = {
            vg.index: Matrix(skin_mats[vg.name].tolist())
            for vg in obj.vertex_groups
            if vg.name in skin_mats
        }
        if not vg_mats:
            continue
        for v in obj.data.vertices:
            if not v.groups:
                continue
            acc = Vector((0.0, 0.0, 0.0))
            tw = 0.0
            for g in v.groups:
                mat = vg_mats.get(g.group)
                if mat is not None and g.weight > 0.0:
                    acc += (mat @ v.co) * g.weight
                    tw += g.weight
            if tw > 1e-6:
                v.co = acc / tw
        obj.data.update()


class UEFNExportPipeline:
    """
    Executes the complete Source 1 to UEFN export pipeline.
    """

    def __init__(self, options: UEFNExportOptions):
        self.options = options
        self.export_root = self.options.export_root_dir
        self.meshes_dir = self.export_root / "Meshes"
        self.textures_dir = self.export_root / "Textures"
        self.materials_dir = self.export_root / "Materials"
        self.audio_dir = self.export_root / "Audio"

        for d in (self.meshes_dir, self.textures_dir, self.materials_dir, self.audio_dir):
            d.mkdir(parents=True, exist_ok=True)

        self.content_manager = ContentManager()
        self.map_name = self.options.bsp_path.stem
        self.blender_scale = SOURCE1_HAMMER_UNIT_TO_METERS

        self.manifest_builder = UEFNManifestBuilder(
            self.map_name,
            self.export_root,
            cm_per_hu=self.options.cm_per_hu,
            scale_multiplier=self.options.scale_multiplier,
        )
        self.texture_converter = UEFNTextureConverter(
            self.content_manager,
            self.textures_dir,
            max_size=self.options.max_texture_size,
        )
        self.material_mapper = UEFNMaterialMapper(
            self.content_manager,
            self.texture_converter,
            self.materials_dir,
        )
        self.mesh_exporter = UEFNMeshExporter(
            self.meshes_dir,
            generate_collision=self.options.generate_collision,
            world_chunk_size=self.options.world_chunk_size,
            blender_scale=self.blender_scale,
            scale_multiplier=self.options.scale_multiplier,
        )
        self.audio_exporter = UEFNAudioExporter(
            self.content_manager,
            self.audio_dir,
            cm_per_hu=self.options.cm_per_hu,
            scale_multiplier=self.options.scale_multiplier,
        )

        self._seen_materials: set[str] = set()
        self._mdl_skin_cache: dict[str, list[list[str]]] = {}  # model_path -> skin_group UE material names
        self._missing_models: set[str] = set()
        self._sky_camera_origin_hu: Optional[list[float]] = None
        self._sky_camera_scale: float = 16.0

    def _on_material_seen(self, mat_path: str) -> None:
        if not mat_path or is_tool_material(mat_path):
            return
        clean = mat_path.strip().replace("\\", "/").lower().lstrip("/")
        if clean not in self._seen_materials:
            self._seen_materials.add(clean)
            self.material_mapper.get_or_map_material(clean)

    def _mount_content(self, bsp: Optional[VBSPFile]) -> None:
        """
        Mount BSP PakFile first, then TF2 VPKs & directories so map-packed content overrides base game files.
        """
        self.content_manager.clean()
        if self.options.tf2_game_dir and self.options.tf2_game_dir.exists():
            logger.info(f"Scanning TF2 directory: {self.options.tf2_game_dir}")
            self.content_manager.scan_for_content(TinyPath(self.options.tf2_game_dir))

        if bsp is not None:
            pak_lump: Optional[PakLump] = bsp.get_lump("LUMP_PAK")
            if pak_lump:
                logger.info("Mounted BSP embedded PakFile (Lump 40) with priority 0")
                self.content_manager.add_child(pak_lump)
                # Ensure PakFile is checked BEFORE game VPKs
                other_children = [c for c in self.content_manager.children if c != pak_lump]
                self.content_manager.priority_list = [pak_lump, *other_children]

    def execute(self) -> dict[str, Any]:
        logger.info(f"Starting UEFN export pipeline for {self.map_name}...")

        # 1. Open BSP file
        bsp_tiny = TinyPath(self.options.bsp_path)
        if not self.options.bsp_path.exists():
            err = f"BSP file does not exist: {self.options.bsp_path}"
            logger.error(err)
            self.manifest_builder.record_hard_error(err)
            self.manifest_builder.write_reports()
            return {"status": "error", "error": err}

        file_buf = FileBuffer(bsp_tiny)
        bsp = open_bsp(bsp_tiny, file_buf, content_manager=self.content_manager)
        if not bsp:
            err = f"Failed to open BSP file: {self.options.bsp_path}"
            logger.error(err)
            self.manifest_builder.record_hard_error(err)
            self.manifest_builder.write_reports()
            return {"status": "error", "error": err}

        # 2. Mount PakFile + TF2 VPKs
        self._mount_content(bsp)

        # 3. Ensure Blender scene is populated if running inside Blender
        map_collection = None
        if IN_BLENDER:
            map_collection = self._ensure_blender_scene_loaded(bsp, bsp_tiny, file_buf)

        # 4. Audio Manifest & Soundscripts
        if self.options.export_audio:
            logger.info("Parsing TF2 soundscripts & soundscapes...")
            self.audio_exporter.load_sound_manifest()

        # 5. Extract sky_camera and fog controller first so world/props can check 3D skybox membership
        entity_lump: Optional[EntityLump] = bsp.get_lump("LUMP_ENTITIES")
        if entity_lump and entity_lump.entities:
            self._detect_sky_camera(entity_lump.entities)
            self._detect_fog_controller(entity_lump.entities)

        # 6. Export World Geometry & Displacements (from Blender scene)
        if IN_BLENDER and map_collection is not None:
            self._export_world_and_displacements(map_collection)
            self._export_brush_entities(map_collection)
        elif not IN_BLENDER:
            self.manifest_builder.record_budget_warning(
                "Pipeline executed outside Blender: FBX meshes (world chunks, displacements, props) "
                "were NOT exported; run via Blender operator or 'blender --background' for full FBX output."
            )

        # 7. Export BSP Overlays (LUMP_OVERLAYS) & Decals
        self._export_overlays(bsp)

        # 8. Process Entities (Gameplay, Audio, Dynamic/Physics Props, Decals)
        if entity_lump and entity_lump.entities:
            self._process_entities(entity_lump.entities)

        # 9. Process Static Props (Lump 35) — deduplicate MDLs and export FBX
        game_lump: Optional[GameLump] = bsp.get_lump("LUMP_GAME_LUMP")
        if game_lump:
            static_prop_lump: Optional[StaticPropLump] = game_lump.game_lumps.get("sprp")
            if static_prop_lump:
                self._process_static_props(static_prop_lump)

        # 10. Export Materials Index
        materials_index_path = self.material_mapper.write_materials_index()

        # 11. Aggregate warnings, fallbacks, missing assets, and errors
        self._collect_audit_diagnostics()

        # 12. Write Audio Mapping Document
        if self.options.export_audio:
            audio_doc_path = self.export_root / "docs" / "AUDIO_MAPPING.md"
            audio_doc_path.parent.mkdir(parents=True, exist_ok=True)
            self.audio_exporter.generate_mapping_markdown(audio_doc_path)

        # 13. Write Manifest & Reports
        manifest_path = self.manifest_builder.write_manifest()
        report_json, report_md = self.manifest_builder.write_reports()

        try:
            file_buf.close()
        except Exception:
            pass

        logger.info(f"Pipeline complete! Manifest: {manifest_path}, Report: {report_md}")

        return {
            "status": "ok",
            "manifest_path": str(manifest_path),
            "materials_index_path": str(materials_index_path),
            "report_md_path": str(report_md),
            "report_json_path": str(report_json),
            "total_actors": len(self.manifest_builder.placed_actors),
            "exported_meshes": len(self.mesh_exporter.exported_meshes),
            "exported_textures": len(self.texture_converter.converted_cache),
            "exported_materials": len(self.material_mapper.material_cache),
            "exported_audio": len(self.audio_exporter.converted_audio),
            "gameplay_entities": len(self.manifest_builder.gameplay_entities),
            "missing_assets_count": len(self.manifest_builder.missing_assets),
        }

    def _ensure_blender_scene_loaded(self, bsp: VBSPFile, bsp_tiny: TinyPath, file_buf: FileBuffer) -> Optional[Any]:
        """
        Return the Blender collection for the map; if not already imported in Blender,
        run SourceIO's BSP importer with fast settings (geometry + entities, materials handled directly).
        """
        existing = bpy.data.collections.get(self.options.bsp_path.name)
        if existing is not None and self.options.use_active_blender_scene:
            logger.info(f"Using existing imported Blender collection '{existing.name}'.")
            return existing

        if not hasattr(bpy.context.scene, "sourceio_props"):
            from SourceIO.blender_bindings.bindings import register as register_sourceio
            register_sourceio()

        from SourceIO.blender_bindings.operators.import_settings_base import Source1BSPSettings
        from SourceIO.blender_bindings.source1.bsp.import_bsp import (
            import_disp,
            import_entities,
            import_static_props,
        )

        # Build lightweight settings namespace compatible with import_bsp
        class _HeadlessBSPSettings:
            scale = self.blender_scale
            light_scale = 1.0
            use_bvlg = False
            import_textures = False  # Textures & materials are converted directly via UEFNTextureConverter
            import_cubemaps = False
            load_props = True
            load_lights = True
            load_decals = True
            load_static_props = True
            load_triggers = True
            load_info = True
            load_logic = False
            load_ropes = False

        settings = _HeadlessBSPSettings()
        master_collection = bpy.data.collections.new(self.options.bsp_path.name)
        bpy.context.scene.collection.children.link(master_collection)

        logger.info(f"Importing BSP geometry into Blender for UEFN export: {bsp_tiny}")
        import_entities(bsp, self.content_manager, settings, master_collection, logger)
        import_static_props(bsp, settings, master_collection, logger)
        import_disp(bsp, settings, master_collection, logger)
        return master_collection

    def _detect_sky_camera(self, entities: list[dict[str, Any]]) -> None:
        for ent in entities:
            if ent.get("classname", "").lower() == "sky_camera":
                origin = parse_vector_string(ent.get("origin", "0 0 0"))
                try:
                    sky_scale = float(ent.get("scale", 16.0))
                except (TypeError, ValueError):
                    sky_scale = 16.0
                self._sky_camera_origin_hu = origin
                self._sky_camera_scale = sky_scale
                self.manifest_builder.sky_camera_info = {
                    "origin_hu": origin,
                    "unreal_location": source_to_unreal_position(
                        origin, self.options.cm_per_hu, self.options.scale_multiplier
                    ),
                    "sky_scale": sky_scale,
                    "fog_color": ent.get("fogcolor", ""),
                    "fog_start": ent.get("fogstart", ""),
                    "fog_end": ent.get("fogend", ""),
                    "fog_max_density": ent.get("fogmaxdensity", ""),
                    "note": (
                        "3D skybox meshes/props are tagged is_skybox=true. To display around the "
                        "level at 1:1 scale, scale actors by sky_scale and offset from sky_camera origin."
                    ),
                }
                break

    def _detect_fog_controller(self, entities: list[dict[str, Any]]) -> None:
        """Capture env_fog_controller atmospheric haze parameters for UEFN atmosphere setup."""
        for ent in entities:
            if str(ent.get("classname", "")).lower() == "env_fog_controller":
                self.manifest_builder.fog_settings = {
                    "fog_enable": str(ent.get("fogenable", "1")),
                    "fog_color": str(ent.get("fogcolor", "")),
                    "fog_color2": str(ent.get("fogcolor2", "")),
                    "fog_start": str(ent.get("fogstart", "")),
                    "fog_end": str(ent.get("fogend", "")),
                    "fog_max_density": str(ent.get("fogmaxdensity", "")),
                    "fog_blend": str(ent.get("fogblend", "0")),
                }
                break

    def _is_point_in_skybox(self, origin_hu: list[float]) -> bool:
        """Heuristic: sky_camera sits in an isolated skybox room far from playable world center."""
        if self._sky_camera_origin_hu is None:
            return False
        dx = origin_hu[0] - self._sky_camera_origin_hu[0]
        dy = origin_hu[1] - self._sky_camera_origin_hu[1]
        dz = origin_hu[2] - self._sky_camera_origin_hu[2]
        dist_to_sky = (dx * dx + dy * dy + dz * dz) ** 0.5
        dist_to_world_origin = (origin_hu[0] ** 2 + origin_hu[1] ** 2 + origin_hu[2] ** 2) ** 0.5
        # Skybox room is typically a small sealed box (< 1800 HU radius) centered on sky_camera
        return dist_to_sky < 1800.0 and dist_to_sky < dist_to_world_origin

    def _skybox_pivot_and_location(self) -> Optional[tuple[list[float], list[float]]]:
        """Return (pivot_offset_bu, unreal_location_cm) when a 3D sky_camera is present."""
        if self._sky_camera_origin_hu is None:
            return None
        pivot_bu = [float(c) * self.blender_scale for c in self._sky_camera_origin_hu]
        loc_cm = source_to_unreal_position(
            self._sky_camera_origin_hu,
            cm_per_hu=self.options.cm_per_hu,
            scale_multiplier=self.options.scale_multiplier,
        )
        return pivot_bu, loc_cm

    def _export_world_and_displacements(self, map_collection: Any) -> None:
        sky_info = self._skybox_pivot_and_location()
        playable_filter = (lambda pt: not self._is_point_in_skybox(pt)) if sky_info else None

        world_objs = [
            o for o in map_collection.objects
            if o.type == "MESH" and "world_geometry" in o.name.lower()
        ]
        if world_objs:
            self.manifest_builder.expected_counts["world_chunks"] += len(world_objs)
            chunks = self.mesh_exporter.export_spatial_world_chunks(
                world_objs,
                prefix="world_chunk",
                on_material_seen=self._on_material_seen,
                face_filter=playable_filter,
            )
            for chunk in chunks:
                self.manifest_builder.exported_counts["world_chunks"] += 1
                self.manifest_builder.add_actor(PlacedActorRecord(
                    actor_name=chunk.mesh_name,
                    asset_reference=chunk.fbx_path.name,
                    location=[0.0, 0.0, 0.0],
                    rotation=[0.0, 0.0, 0.0],
                    scale=[1.0, 1.0, 1.0],
                    entity_class="worldspawn",
                    material_overrides=chunk.materials,
                    source_entity_data={"triangle_count": chunk.triangle_count, "chunk": True},
                ))
            if sky_info:
                sky_pivot_bu, sky_loc_cm = sky_info
                sky_chunks = self.mesh_exporter.export_spatial_world_chunks(
                    world_objs,
                    prefix="skybox_world_chunk",
                    on_material_seen=self._on_material_seen,
                    face_filter=self._is_point_in_skybox,
                    pivot_offset_bu=sky_pivot_bu,
                )
                for chunk in sky_chunks:
                    self.manifest_builder.exported_counts["world_chunks"] += 1
                    self.manifest_builder.add_actor(PlacedActorRecord(
                        actor_name=chunk.mesh_name,
                        asset_reference=chunk.fbx_path.name,
                        location=list(sky_loc_cm),
                        rotation=[0.0, 0.0, 0.0],
                        scale=[1.0, 1.0, 1.0],
                        entity_class="worldspawn",
                        material_overrides=chunk.materials,
                        source_entity_data={"triangle_count": chunk.triangle_count, "chunk": True},
                        is_skybox=True,
                    ))

        # Displacements
        disp_col = map_collection.children.get("displacements")
        if disp_col:
            disp_objs = [o for o in disp_col.objects if o.type == "MESH"]
            self.manifest_builder.expected_counts["displacements"] += len(disp_objs)
            if disp_objs:
                disp_chunks = self.mesh_exporter.export_spatial_world_chunks(
                    disp_objs,
                    prefix="disp_chunk",
                    on_material_seen=self._on_material_seen,
                    face_filter=playable_filter,
                )
                for chunk in disp_chunks:
                    self.manifest_builder.exported_counts["displacements"] += 1
                    self.manifest_builder.add_actor(PlacedActorRecord(
                        actor_name=chunk.mesh_name,
                        asset_reference=chunk.fbx_path.name,
                        location=[0.0, 0.0, 0.0],
                        rotation=[0.0, 0.0, 0.0],
                        scale=[1.0, 1.0, 1.0],
                        entity_class="displacement",
                        material_overrides=chunk.materials,
                        source_entity_data={"triangle_count": chunk.triangle_count, "displacement": True},
                    ))
                if sky_info:
                    sky_pivot_bu, sky_loc_cm = sky_info
                    sky_disp_chunks = self.mesh_exporter.export_spatial_world_chunks(
                        disp_objs,
                        prefix="skybox_disp_chunk",
                        on_material_seen=self._on_material_seen,
                        face_filter=self._is_point_in_skybox,
                        pivot_offset_bu=sky_pivot_bu,
                    )
                    for chunk in sky_disp_chunks:
                        self.manifest_builder.exported_counts["displacements"] += 1
                        self.manifest_builder.add_actor(PlacedActorRecord(
                            actor_name=chunk.mesh_name,
                            asset_reference=chunk.fbx_path.name,
                            location=list(sky_loc_cm),
                            rotation=[0.0, 0.0, 0.0],
                            scale=[1.0, 1.0, 1.0],
                            entity_class="displacement",
                            material_overrides=chunk.materials,
                            source_entity_data={"triangle_count": chunk.triangle_count, "displacement": True},
                            is_skybox=True,
                        ))

    def _export_brush_entities(self, map_collection: Any) -> None:
        """
        Walk 'brushes' and 'triggers' collections in the imported BSP hierarchy.
        Exports visible brush models to FBX and records invisible triggers' bounding boxes.
        """
        for sub_name in ("brushes", "triggers"):
            sub_col = map_collection.children.get(sub_name)
            if not sub_col:
                continue
            for type_col in list(sub_col.children) + [sub_col]:
                for obj in type_col.objects:
                    if obj.type != "MESH":
                        continue
                    ent_data = dict(obj.get("entity_data", {}).get("entity", {}))
                    classname = ent_data.get("classname", type_col.name).lower()
                    targetname = ent_data.get("targetname") or obj.name
                    rendermode = str(ent_data.get("rendermode", "0")).strip()
                    renderamt = str(ent_data.get("renderamt", "255")).strip()
                    is_krender_none = (rendermode == "10") or (rendermode != "0" and renderamt == "0")

                    # Compute world-space bounding box in Unreal cm
                    bbox_corners = [obj.matrix_world @ Vector(c) for c in obj.bound_box]
                    ue_corners = [
                        blender_to_unreal_position(
                            [c.x, c.y, c.z],
                            blender_scale=self.blender_scale,
                            cm_per_hu=self.options.cm_per_hu,
                            scale_multiplier=self.options.scale_multiplier,
                        )
                        for c in bbox_corners
                    ]
                    xs = [c[0] for c in ue_corners]
                    ys = [c[1] for c in ue_corners]
                    zs = [c[2] for c in ue_corners]
                    bounds_cm = {
                        "center": [
                            round((min(xs) + max(xs)) * 0.5, 2),
                            round((min(ys) + max(ys)) * 0.5, 2),
                            round((min(zs) + max(zs)) * 0.5, 2),
                        ],
                        "extent": [
                            round((max(xs) - min(xs)) * 0.5, 2),
                            round((max(ys) - min(ys)) * 0.5, 2),
                            round((max(zs) - min(zs)) * 0.5, 2),
                        ],
                    }

                    # If this is an invisible trigger/logic volume, record bounds into gameplay_entities
                    if classname in INVISIBLE_BRUSH_ENTITIES:
                        self.manifest_builder.expected_counts["gameplay_entities"] += 1
                        self.manifest_builder.gameplay_entities.append({
                            "classname": classname,
                            "targetname": targetname,
                            "location": bounds_cm["center"],
                            "rotation": [0.0, 0.0, 0.0],
                            "bounds_cm": bounds_cm,
                            "keyvalues": ent_data,
                        })
                        self.manifest_builder.exported_counts["gameplay_entities"] += 1
                        self.manifest_builder.add_actor(PlacedActorRecord(
                            actor_name=f"TF2_{sanitize_ue_name(targetname)}_{ent_data.get('hammerid', 'vol')}",
                            asset_reference=None,
                            location=bounds_cm["center"],
                            rotation=[0.0, 0.0, 0.0],
                            scale=[1.0, 1.0, 1.0],
                            entity_class=classname,
                            source_entity_data=ent_data,
                            is_gameplay_entity=True,
                            bounds_cm=bounds_cm,
                        ))
                        continue

                    if is_krender_none:
                        # Hidden VRAD area-light panels (e.g. rendermode=10 lights/white001 in spawns):
                        # never render as white geometry; emit a soft interior fill light instead.
                        has_light_mat = any(
                            slot.material and "lights/" in get_material_source_path(slot.material).lower()
                            for slot in obj.material_slots
                        )
                        if has_light_mat and not self._is_point_in_skybox([
                            bounds_cm["center"][0] / (self.options.cm_per_hu * self.options.scale_multiplier),
                            -bounds_cm["center"][1] / (self.options.cm_per_hu * self.options.scale_multiplier),
                            bounds_cm["center"][2] / (self.options.cm_per_hu * self.options.scale_multiplier),
                        ]):
                            self.manifest_builder.add_actor(PlacedActorRecord(
                                actor_name=f"TF2_vrad_light_{ent_data.get('hammerid', obj.name)}",
                                asset_reference=None,
                                location=bounds_cm["center"],
                                rotation=[0.0, 0.0, 0.0],
                                scale=[1.0, 1.0, 1.0],
                                entity_class="light",
                                source_entity_data={
                                    "rgb": [235, 244, 255],
                                    "brightness": 700.0,
                                    "inner_cone": 0.0,
                                    "outer_cone": 0.0,
                                    "hammerid": ent_data.get("hammerid", ""),
                                },
                            ))
                        continue

                    self.manifest_builder.expected_counts["brush_entities"] += 1
                    mesh_info = self.mesh_exporter.export_brush_entity(
                        f"{classname}_{ent_data.get('hammerid', obj.name)}",
                        obj,
                        on_material_seen=self._on_material_seen,
                    )
                    if mesh_info is None:
                        # All faces were tool faces (nodraw/clip); skip visible mesh cleanly
                        self.manifest_builder.exported_counts["brush_entities"] += 1
                        continue

                    ue_loc = blender_to_unreal_position(
                        [obj.location.x, obj.location.y, obj.location.z],
                        blender_scale=self.blender_scale,
                        cm_per_hu=self.options.cm_per_hu,
                        scale_multiplier=self.options.scale_multiplier,
                    )
                    ue_rot = blender_euler_to_unreal_rotation(obj.rotation_euler)
                    factor = self.options.cm_per_hu * self.options.scale_multiplier
                    center_cm = bounds_cm["center"]
                    center_hu = [center_cm[0] / factor, -center_cm[1] / factor, center_cm[2] / factor]
                    is_sky_brush = self._is_point_in_skybox(center_hu)

                    self.manifest_builder.exported_counts["brush_entities"] += 1
                    self.manifest_builder.add_actor(PlacedActorRecord(
                        actor_name=f"Brush_{mesh_info.mesh_name}_{ent_data.get('hammerid', '0')}",
                        asset_reference=mesh_info.fbx_path.name,
                        location=ue_loc,
                        rotation=ue_rot,
                        scale=[1.0, 1.0, 1.0],
                        entity_class=classname,
                        material_overrides=mesh_info.materials,
                        source_entity_data=ent_data,
                        is_gameplay_entity=(classname in GAMEPLAY_ENTITY_CLASSES),
                        is_skybox=is_sky_brush,
                        bounds_cm=bounds_cm,
                    ))

    def _export_overlays(self, bsp: VBSPFile) -> None:
        """
        Extract LUMP_OVERLAYS from BSP, resolve their VMTs, and export a combined overlay quad mesh
        if running inside Blender.
        """
        overlay_lump: Optional[OverlayLump] = bsp.get_lump("LUMP_OVERLAYS")
        tex_info_lump: Optional[TextureInfoLump] = bsp.get_lump("LUMP_TEXINFO")
        tex_data_lump: Optional[TextureDataLump] = bsp.get_lump("LUMP_TEXDATA")
        strings_lump: Optional[StringsLump] = bsp.get_lump("LUMP_TEXDATA_STRING_TABLE")

        if not overlay_lump or not overlay_lump.overlays:
            return
        if not tex_info_lump or not tex_data_lump or not strings_lump:
            return

        self.manifest_builder.expected_counts["overlays_decals"] += len(overlay_lump.overlays)

        if not IN_BLENDER:
            # Map overlay materials even outside Blender
            for ov in overlay_lump.overlays:
                if 0 <= ov.tex_info < len(tex_info_lump.texture_info):
                    ti = tex_info_lump.texture_info[ov.tex_info]
                    td = tex_data_lump.texture_data[ti.texture_data_id]
                    mat_name = strings_lump.strings[td.name_id] or ""
                    self._on_material_seen(mat_name)
            return

        # Build Blender mesh for overlays: drape/clip onto host displacement & brush triangles
        face_lump = bsp.get_lump("LUMP_FACES")
        plane_lump = bsp.get_lump("LUMP_PLANES")
        vertex_lump = bsp.get_lump("LUMP_VERTICES")
        edge_lump = bsp.get_lump("LUMP_EDGES")
        surf_edge_lump = bsp.get_lump("LUMP_SURFEDGES")
        disp_tris_cache: dict[int, list[tuple[np.ndarray, np.ndarray]]] = {}
        brush_tris_cache: dict[int, list[tuple[np.ndarray, np.ndarray]]] = {}

        def _get_disp_tris(face_id: int) -> list[tuple[np.ndarray, np.ndarray]]:
            if face_id in disp_tris_cache:
                return disp_tris_cache[face_id]
            tris: list[tuple[np.ndarray, np.ndarray]] = []
            disp_obj = bpy.data.objects.get(f"{self.map_name}_disp_{face_id}")
            if disp_obj is not None and getattr(disp_obj, "type", None) == "MESH":
                dm = disp_obj.data
                dm.calc_loop_triangles()
                inv_scale = 1.0 / self.blender_scale
                verts_hu = np.array([v.co[:] for v in dm.vertices], dtype=np.float32) * inv_scale
                for lt in dm.loop_triangles:
                    tri_v = verts_hu[list(lt.vertices)]
                    n_vec = np.cross(tri_v[1] - tri_v[0], tri_v[2] - tri_v[0])
                    n_len = float(np.linalg.norm(n_vec))
                    if n_len > 1e-6:
                        tris.append((tri_v, n_vec / n_len))
            disp_tris_cache[face_id] = tris
            return tris

        def _get_brush_tris(face_id: int) -> list[tuple[np.ndarray, np.ndarray]]:
            if face_id in brush_tris_cache:
                return brush_tris_cache[face_id]
            tris: list[tuple[np.ndarray, np.ndarray]] = []
            if (
                face_lump is not None
                and plane_lump is not None
                and vertex_lump is not None
                and edge_lump is not None
                and surf_edge_lump is not None
                and 0 <= face_id < len(face_lump.faces)
            ):
                f = face_lump.faces[face_id]
                pn = np.asarray(plane_lump.planes[f.plane_index].normal, dtype=np.float32)
                pn_len = float(np.linalg.norm(pn))
                if pn_len > 1e-6 and f.edge_count >= 3:
                    pn = pn / pn_len
                    f_pts = []
                    for k in range(f.first_edge, f.first_edge + f.edge_count):
                        se = surf_edge_lump.surf_edges[k]
                        edge = edge_lump.edges[abs(se)]
                        f_pts.append(vertex_lump.vertices[edge[0] if se >= 0 else edge[1]])
                    pts_arr = np.asarray(f_pts, dtype=np.float32)
                    for k in range(1, len(pts_arr) - 1):
                        tri_v = pts_arr[[0, k, k + 1]]
                        if float(np.linalg.norm(np.cross(tri_v[1] - tri_v[0], tri_v[2] - tri_v[0]))) > 1e-4:
                            tris.append((tri_v, pn))
            brush_tris_cache[face_id] = tris
            return tris

        verts: list[tuple[float, float, float]] = []
        faces: list[tuple[int, ...]] = []
        uvs: list[tuple[float, float]] = []
        mat_indices: list[int] = []
        mat_map: dict[str, int] = {}
        temp_mats: list[Any] = []

        for ov in overlay_lump.overlays:
            if not (0 <= ov.tex_info < len(tex_info_lump.texture_info)):
                continue
            ti = tex_info_lump.texture_info[ov.tex_info]
            td = tex_data_lump.texture_data[ti.texture_data_id]
            mat_name = (strings_lump.strings[td.name_id] or "").lstrip("/\\")
            if not mat_name or is_tool_material(mat_name):
                continue

            self._on_material_seen(mat_name)
            if mat_name not in mat_map:
                mat_map[mat_name] = len(temp_mats)
                bmat = bpy.data.materials.get(f"__ov_{len(temp_mats)}") or bpy.data.materials.new(f"__ov_{len(temp_mats)}")
                bmat["full_path"] = mat_name
                temp_mats.append(bmat)

            ov_norm = np.asarray(ov.normal, dtype=np.float32)
            # Some overlays (e.g., 2Fort id=78) store an ov.normal nearly parallel to basis[0];
            # fall back to the host face's plane normal when |ov.normal x b0| is degenerate.
            b0_dir = np.asarray(ov.uv_points.T[2][:3], dtype=np.float32)
            b0_len = float(np.linalg.norm(b0_dir))
            if b0_len > 1e-6 and float(np.linalg.norm(np.cross(ov_norm, b0_dir / b0_len))) < 0.25:
                if face_lump is not None and plane_lump is not None:
                    best_n, best_c = ov_norm, float(np.linalg.norm(np.cross(ov_norm, b0_dir / b0_len)))
                    for fid in ov.face_ids:
                        if 0 <= fid < len(face_lump.faces):
                            pn = np.asarray(plane_lump.planes[face_lump.faces[fid].plane_index].normal, dtype=np.float32)
                            c = float(np.linalg.norm(np.cross(pn, b0_dir / b0_len)))
                            if c > best_c:
                                best_n, best_c = pn, c
                    ov_norm = best_n
            basis = ov.basis_for_normal(ov_norm)
            dst_pos, dst_uv = ov.plane_for_normal(ov_norm)
            quad_2d = ov.plane_points
            origin_hu = np.asarray(ov.origin, dtype=np.float32)

            host_tri_groups: list[tuple[list[tuple[np.ndarray, np.ndarray]], float]] = []
            if face_lump is not None:
                for fid in ov.face_ids:
                    if 0 <= fid < len(face_lump.faces):
                        if face_lump.faces[fid].disp_info_id >= 0:
                            host_tri_groups.append((_get_disp_tris(int(fid)), 0.35))
                        else:
                            host_tri_groups.append((_get_brush_tris(int(fid)), 0.25))

            draped_any = False
            if any(tris for tris, _ in host_tri_groups):
                u0, u1 = float(ov.u[0]), float(ov.u[1])
                v0, v1 = float(ov.v[0]), float(ov.v[1])
                q_min = quad_2d.min(axis=0)
                q_max = quad_2d.max(axis=0)
                for tris, n_offset in host_tri_groups:
                    for tri_3d, tri_n in tris:
                        if float(np.dot(tri_n, ov_norm)) < 0.1:
                            continue
                        rel = tri_3d - origin_hu
                        tri_2d = np.column_stack((rel @ basis[0], rel @ basis[1]))
                        if (
                            float(tri_2d[:, 0].max()) < float(q_min[0]) - 0.5
                            or float(tri_2d[:, 0].min()) > float(q_max[0]) + 0.5
                            or float(tri_2d[:, 1].max()) < float(q_min[1]) - 0.5
                            or float(tri_2d[:, 1].min()) > float(q_max[1]) + 0.5
                        ):
                            continue
                        clipped = _clip_triangle_to_quad_2d(tri_2d, tri_3d, quad_2d)
                        if len(clipped) < 3:
                            continue
                        base_idx = len(verts)
                        offset_3d = tri_n * n_offset
                        for p2, p3 in clipped:
                            pos_m = (p3 + offset_3d) * self.blender_scale
                            verts.append((float(pos_m[0]), float(pos_m[1]), float(pos_m[2])))
                            s_param, t_param = _inverse_bilinear_st(p2, quad_2d)
                            tu = u0 + s_param * (u1 - u0)
                            tv = v0 + t_param * (v1 - v0)
                            uvs.append((tu, 1.0 - tv))
                        poly_n = np.cross(clipped[1][1] - clipped[0][1], clipped[2][1] - clipped[0][1])
                        flip = float(np.dot(poly_n, tri_n)) < 0.0
                        for k in range(1, len(clipped) - 1):
                            if flip:
                                faces.append((base_idx, base_idx + k + 1, base_idx + k))
                            else:
                                faces.append((base_idx, base_idx + k, base_idx + k + 1))
                            mat_indices.append(mat_map[mat_name])
                        draped_any = True

            if not draped_any:
                wall_n = np.cross(basis[0], basis[1])
                wn_len = float(np.linalg.norm(wall_n))
                if wn_len > 1e-6:
                    wall_n = wall_n / wn_len
                    if float(np.dot(wall_n, ov_norm)) < 0.0:
                        wall_n = -wall_n
                else:
                    wall_n = ov_norm
                # Offset by 0.25 HU along wall normal to avoid z-fighting against brush faces
                offset = wall_n * 0.25
                base_idx = len(verts)
                for p_idx in range(4):
                    pos_m = (dst_pos[p_idx] + offset) * self.blender_scale
                    verts.append((float(pos_m[0]), float(pos_m[1]), float(pos_m[2])))
                    uvs.append((float(dst_uv[p_idx][0]), 1.0 - float(dst_uv[p_idx][1])))
                faces.append(_overlay_quad_winding(dst_pos, ov_norm, base_idx))
                mat_indices.append(mat_map[mat_name])

        if not faces:
            return

        ov_mesh = bpy.data.meshes.new(f"{self.map_name}_overlays_MESH")
        ov_mesh.from_pydata(verts, [], faces)
        for m in temp_mats:
            ov_mesh.materials.append(m)
        ov_mesh.polygons.foreach_set("material_index", mat_indices)
        uv_layer = ov_mesh.uv_layers.new()
        loop_uvs = []
        for f_idx in range(len(faces)):
            for corner in faces[f_idx]:
                loop_uvs.extend(uvs[corner])
        uv_layer.data.foreach_set("uv", loop_uvs)

        ov_obj = bpy.data.objects.new(f"{self.map_name}_overlays", ov_mesh)
        bpy.context.scene.collection.objects.link(ov_obj)

        sky_info = self._skybox_pivot_and_location()
        playable_filter = (lambda pt: not self._is_point_in_skybox(pt)) if sky_info else None

        chunks = self.mesh_exporter.export_spatial_world_chunks(
            [ov_obj],
            prefix="overlays_chunk",
            on_material_seen=self._on_material_seen,
            face_filter=playable_filter,
        )
        sky_chunks = []
        if sky_info:
            sky_pivot_bu, sky_loc_cm = sky_info
            sky_chunks = self.mesh_exporter.export_spatial_world_chunks(
                [ov_obj],
                prefix="skybox_overlays_chunk",
                on_material_seen=self._on_material_seen,
                face_filter=self._is_point_in_skybox,
                pivot_offset_bu=sky_pivot_bu,
            )
        bpy.data.objects.remove(ov_obj, do_unlink=True)
        bpy.data.meshes.remove(ov_mesh)

        for chunk in chunks:
            self.manifest_builder.add_actor(PlacedActorRecord(
                actor_name=chunk.mesh_name,
                asset_reference=chunk.fbx_path.name,
                location=[0.0, 0.0, 0.0],
                rotation=[0.0, 0.0, 0.0],
                scale=[1.0, 1.0, 1.0],
                entity_class="info_overlay",
                material_overrides=chunk.materials,
                source_entity_data={"overlays": True},
            ))
        if sky_info:
            _, sky_loc_cm = sky_info
            for chunk in sky_chunks:
                self.manifest_builder.add_actor(PlacedActorRecord(
                    actor_name=chunk.mesh_name,
                    asset_reference=chunk.fbx_path.name,
                    location=list(sky_loc_cm),
                    rotation=[0.0, 0.0, 0.0],
                    scale=[1.0, 1.0, 1.0],
                    entity_class="info_overlay",
                    material_overrides=chunk.materials,
                    source_entity_data={"overlays": True},
                    is_skybox=True,
                ))
        self.manifest_builder.exported_counts["overlays_decals"] += len(overlay_lump.overlays)

    def _ensure_mdl_exported(self, model_path: str, bodygroup_val: int = 0) -> tuple[Optional[str], list[list[str]]]:
        """
        Ensure a unique MDL model has its FBX exported and all skin materials mapped.
        Returns (fbx_filename, list_of_skin_ue_material_lists).
        """
        clean_model = model_path.strip().replace("\\", "/").lower()
        if not clean_model:
            return None, []

        cache_key = f"{clean_model}:bg={bodygroup_val}"
        safe_mesh_name = mesh_ue_name(clean_model)

        if cache_key in self._mdl_skin_cache:
            return f"{safe_mesh_name}.fbx", self._mdl_skin_cache[cache_key]

        if clean_model in self._missing_models:
            return None, []

        mdl_buf = self.content_manager.find_file(TinyPath(clean_model))
        if not mdl_buf:
            if clean_model not in self._missing_models:
                self._missing_models.add(clean_model)
                self.manifest_builder.record_missing_asset("Model", clean_model, "MDL file not found in PakFile or VPKs")
            return None, []

        # Resolve skin groups directly from MDL / SourceIO
        skin_groups_ue: list[list[str]] = []
        if not IN_BLENDER:
            return f"{safe_mesh_name}.fbx", skin_groups_ue

        from SourceIO.blender_bindings.models import import_model
        from SourceIO.blender_bindings.models.materials import get_model_material_names
        from SourceIO.blender_bindings.operators.import_settings_base import ModelOptions

        options = ModelOptions.default()
        options.scale = self.blender_scale
        options.import_textures = False
        options.import_physics = False
        options.create_flex_drivers = False
        options.load_refpose = False
        options.bodygroup_grouping = False
        options.import_animations = False
        options.bodygroup_vis_switches = False

        try:
            steam_id = self.content_manager.get_steamid_from_asset(TinyPath(clean_model))
            container = import_model(TinyPath(clean_model), mdl_buf, self.content_manager, options, steam_id)
        except Exception as e:
            self.manifest_builder.record_missing_asset("Model", clean_model, f"MDL load error: {e}")
            self._missing_models.add(clean_model)
            return None, []

        if container is None or not container.objects:
            self.manifest_builder.record_missing_asset("Model", clean_model, "MDL yielded empty ModelContainer")
            self._missing_models.add(clean_model)
            return None, []

        # Map all skins from mdl.skin_groups if available
        if getattr(container, "mdl", None) is not None and hasattr(container.mdl, "skin_groups"):
            try:
                full_mat_names = get_model_material_names(self.content_manager, container.mdl)
                for group in container.mdl.skin_groups:
                    skin_ue: list[str] = []
                    for mat_entry in group:
                        mat_full = full_mat_names.get(mat_entry.name, mat_entry.name)
                        self._on_material_seen(mat_full)
                        skin_ue.append(material_ue_name(mat_full))
                    skin_groups_ue.append(skin_ue)
            except Exception:
                pass

        # Bake idle pose (anim[0]) on skeletal / non-static MDLs so props align with Source hull & entity angles
        if getattr(container, "mdl", None) is not None:
            _apply_mdl_idle_pose_to_meshes(container.objects, container.mdl, self.blender_scale)

        # Export unique prop FBX
        mesh_info = self.mesh_exporter.export_unique_prop(
            clean_model,
            container.objects,
            on_material_seen=self._on_material_seen,
        )

        # Clean up temporary imported Blender objects/meshes/armatures
        for obj in list(container.objects) + list(getattr(container, "physics_objects", [])):
            if obj and obj.name in bpy.data.objects:
                mesh_data = obj.data if obj.type == "MESH" else None
                bpy.data.objects.remove(obj, do_unlink=True)
                if mesh_data and mesh_data.users == 0:
                    bpy.data.meshes.remove(mesh_data)
        if getattr(container, "armature", None) is not None:
            arm = container.armature
            if arm.name in bpy.data.objects:
                arm_data = arm.data
                bpy.data.objects.remove(arm, do_unlink=True)
                if arm_data and arm_data.users == 0:
                    bpy.data.armatures.remove(arm_data)

        if mesh_info is None:
            return None, skin_groups_ue

        self._mdl_skin_cache[cache_key] = skin_groups_ue
        self.manifest_builder.exported_counts["unique_models"] = len(self._mdl_skin_cache)
        return mesh_info.fbx_path.name, skin_groups_ue

    def _process_entities(self, entities: list[dict[str, Any]]) -> None:
        logger.info(f"Processing {len(entities)} map entities...")
        soundscape_parents = {
            str(e.get("targetname", "")).strip().lower(): e
            for e in entities
            if e.get("classname", "").lower() == "env_soundscape" and e.get("targetname")
        }
        target_lookup = {
            str(e.get("targetname", "")).strip().lower(): e
            for e in entities
            if e.get("targetname")
        }

        for n, ent in enumerate(entities):
            classname = ent.get("classname", "").lower()
            targetname = ent.get("targetname") or f"{classname}_{ent.get('hammerid', n)}"

            # 1. Gameplay & Logic Entities (avoid double-recording invisible brush triggers handled above)
            if classname in GAMEPLAY_ENTITY_CLASSES and classname not in INVISIBLE_BRUSH_ENTITIES:
                self.manifest_builder.expected_counts["gameplay_entities"] += 1
                origin_raw = parse_vector_string(ent.get("origin", "0 0 0"))
                angles_raw = parse_vector_string(ent.get("angles", "0 0 0"))

                ue_loc = source_to_unreal_position(
                    origin_raw, cm_per_hu=self.options.cm_per_hu, scale_multiplier=self.options.scale_multiplier
                )
                ue_rot = source_to_unreal_rotation(angles_raw)

                gp_record = {
                    "classname": classname,
                    "targetname": targetname,
                    "location": ue_loc,
                    "rotation": ue_rot,
                    "keyvalues": ent,
                }
                self.manifest_builder.gameplay_entities.append(gp_record)
                self.manifest_builder.exported_counts["gameplay_entities"] += 1

                self.manifest_builder.add_actor(PlacedActorRecord(
                    actor_name=f"TF2_{sanitize_ue_name(targetname)}_{n}",
                    asset_reference=None,
                    location=ue_loc,
                    rotation=ue_rot,
                    scale=[1.0, 1.0, 1.0],
                    entity_class=classname,
                    source_entity_data=ent,
                    is_gameplay_entity=True,
                ))

            # 2. Door Sound Extraction (non-blocking)
            if classname in ("func_door", "func_door_rotating") and self.options.export_audio:
                for snd_key in ("noise1", "noise2", "startclosesound", "closesound", "locked_sound", "unlocked_sound"):
                    snd_val = ent.get(snd_key, "")
                    if snd_val:
                        self.audio_exporter.extract_and_convert_sound(snd_val)

            # 3. Ambient Audio & Soundscape Entities
            elif classname in ("ambient_generic", "env_soundscape", "env_soundscape_proxy"):
                self.manifest_builder.expected_counts["audio_entities"] += 1
                audio_spec = self.audio_exporter.process_ambient_entity(
                    ent,
                    soundscape_parents=soundscape_parents,
                    target_lookup=target_lookup,
                )
                self.manifest_builder.exported_counts["audio_entities"] += 1

                self.manifest_builder.add_actor(PlacedActorRecord(
                    actor_name=f"Audio_{sanitize_ue_name(audio_spec['entity_name'])}_{n}",
                    asset_reference=audio_spec["converted_asset"],
                    location=audio_spec["location"],
                    rotation=[0.0, 0.0, 0.0],
                    scale=[1.0, 1.0, 1.0],
                    entity_class=classname,
                    source_entity_data=ent,
                    audio_spec=audio_spec,
                ))

            # 4. Infodecal Entities
            elif classname == "infodecal":
                self.manifest_builder.expected_counts["overlays_decals"] += 1
                tex_mat = ent.get("texture", "")
                if tex_mat:
                    self._on_material_seen(tex_mat)
                    ue_mat = material_ue_name(tex_mat)
                else:
                    ue_mat = None
                origin_raw = parse_vector_string(ent.get("origin", "0 0 0"))
                ue_loc = source_to_unreal_position(
                    origin_raw, cm_per_hu=self.options.cm_per_hu, scale_multiplier=self.options.scale_multiplier
                )
                self.manifest_builder.add_actor(PlacedActorRecord(
                    actor_name=f"Decal_{ent.get('hammerid', n)}",
                    asset_reference=None,
                    location=ue_loc,
                    rotation=[0.0, 0.0, 0.0],
                    scale=[1.0, 1.0, 1.0],
                    entity_class="infodecal",
                    material_overrides=[ue_mat] if ue_mat else [],
                    source_entity_data=ent,
                ))
                self.manifest_builder.exported_counts["overlays_decals"] += 1

            # 4.5 Map Lighting Entities (light / light_spot)
            elif classname in LIGHT_ENTITY_CLASSES:
                origin_raw = parse_vector_string(ent.get("origin", "0 0 0"))
                if self._is_point_in_skybox(origin_raw):
                    continue
                ue_loc = source_to_unreal_position(
                    origin_raw, cm_per_hu=self.options.cm_per_hu, scale_multiplier=self.options.scale_multiplier
                )
                parts = str(ent.get("_light", "255 255 255 200")).split()
                rgb = [max(0, min(255, int(float(parts[i])))) if i < len(parts) else 255 for i in range(3)]
                try:
                    brightness = max(10.0, float(parts[3])) if len(parts) > 3 else 200.0
                except (TypeError, ValueError):
                    brightness = 200.0

                if classname == "light_spot":
                    angles_raw = parse_vector_string(ent.get("angles", "0 0 0"))
                    try:
                        # Hammer light_spot 'pitch' overrides angles[0] using elevation sign (-90=down, +90=up)
                        src_pitch = float(ent["pitch"]) if "pitch" in ent else float(angles_raw[0])
                    except (TypeError, ValueError):
                        src_pitch = float(angles_raw[0])
                    ue_rot = [round(src_pitch, 4), round(-float(angles_raw[1]), 4), round(float(angles_raw[2]), 4)]
                    try:
                        inner = max(0.0, min(80.0, float(ent.get("_inner_cone", 20.0))))
                    except (TypeError, ValueError):
                        inner = 20.0
                    try:
                        outer = max(inner + 1.0, min(85.0, float(ent.get("_cone", 45.0))))
                    except (TypeError, ValueError):
                        outer = max(inner + 1.0, 45.0)
                else:
                    ue_rot = [0.0, 0.0, 0.0]
                    inner, outer = 0.0, 0.0

                self.manifest_builder.add_actor(PlacedActorRecord(
                    actor_name=f"TF2_{sanitize_ue_name(targetname)}_{n}",
                    asset_reference=None,
                    location=ue_loc,
                    rotation=ue_rot,
                    scale=[1.0, 1.0, 1.0],
                    entity_class=classname,
                    source_entity_data={
                        "rgb": rgb,
                        "brightness": brightness,
                        "inner_cone": inner,
                        "outer_cone": outer,
                        "hammerid": ent.get("hammerid", ""),
                    },
                ))

            # 5. Dynamic / Physics Props
            elif classname in PROP_ENTITY_CLASSES:
                self.manifest_builder.expected_counts["dynamic_props"] += 1
                model_path = ent.get("model", "")
                if not model_path:
                    continue

                try:
                    skin_idx = int(ent.get("skin", 0))
                except (TypeError, ValueError):
                    skin_idx = 0
                try:
                    bodygroup = int(ent.get("body", 0))
                except (TypeError, ValueError):
                    bodygroup = 0

                asset_ref, skin_groups = self._ensure_mdl_exported(model_path, bodygroup_val=bodygroup)
                if asset_ref is None:
                    continue

                origin_raw = parse_vector_string(ent.get("origin", "0 0 0"))
                angles_raw = parse_vector_string(ent.get("angles", "0 0 0"))
                try:
                    scale_raw = float(ent.get("modelscale", 1.0))
                except (TypeError, ValueError):
                    scale_raw = 1.0

                is_sky = self._is_point_in_skybox(origin_raw)
                ue_loc = source_to_unreal_position(
                    origin_raw, cm_per_hu=self.options.cm_per_hu, scale_multiplier=self.options.scale_multiplier
                )
                ue_rot = source_to_unreal_rotation(angles_raw)
                ue_scale = source_to_unreal_scale(scale_raw)

                mat_overrides = skin_groups[skin_idx] if 0 <= skin_idx < len(skin_groups) else (skin_groups[0] if skin_groups else [])
                tint = None
                rc = ent.get("rendercolor")
                if rc:
                    rgb = parse_vector_string(rc, (255.0, 255.0, 255.0))
                    tint = [round(c / 255.0, 3) for c in rgb[:3]] + [1.0]

                self.manifest_builder.add_actor(PlacedActorRecord(
                    actor_name=f"DynProp_{sanitize_ue_name(model_path)}_{n}",
                    asset_reference=asset_ref,
                    location=ue_loc,
                    rotation=ue_rot,
                    scale=ue_scale,
                    entity_class=classname,
                    material_overrides=mat_overrides,
                    material_slot_remap=build_skin_slot_remap(skin_groups, skin_idx),
                    source_entity_data={**ent, "skin": skin_idx, "bodygroup": bodygroup},
                    tint_color=tint,
                    is_skybox=is_sky,
                ))
                self.manifest_builder.exported_counts["dynamic_props"] += 1

    def _process_static_props(self, static_prop_lump: StaticPropLump) -> None:
        total_props = len(static_prop_lump.static_props)
        unique_models = len(static_prop_lump.model_names)
        logger.info(f"Processing {total_props} static props ({unique_models} unique models)...")

        self.manifest_builder.expected_counts["static_props"] += total_props
        self.manifest_builder.expected_counts["unique_models"] = max(
            self.manifest_builder.expected_counts["unique_models"], unique_models
        )

        # Deduplicate and export each unique model ONCE
        exported_model_map: dict[int, tuple[Optional[str], list[list[str]]]] = {}
        for m_idx, model_name in enumerate(static_prop_lump.model_names):
            exported_model_map[m_idx] = self._ensure_mdl_exported(model_name)

        for n, prop in enumerate(static_prop_lump.static_props):
            model_name = static_prop_lump.model_names[prop.prop_type]
            asset_ref, skin_groups = exported_model_map.get(prop.prop_type, (None, []))
            if asset_ref is None:
                continue

            is_sky = self._is_point_in_skybox(prop.origin)
            ue_loc = source_to_unreal_position(
                prop.origin, cm_per_hu=self.options.cm_per_hu, scale_multiplier=self.options.scale_multiplier
            )
            ue_rot = source_to_unreal_rotation(prop.rotation)
            ue_scale = source_to_unreal_scale(prop.scaling)

            skin_idx = int(getattr(prop, "skin", 0))
            mat_overrides = skin_groups[skin_idx] if 0 <= skin_idx < len(skin_groups) else (skin_groups[0] if skin_groups else [])

            tint = None
            if prop.diffuse_modulation:
                tint = [round(c / 255.0, 3) for c in prop.diffuse_modulation[:3]] + [1.0]

            fade_info = {
                "fade_min_dist": round(prop.fade_min_dist * self.options.cm_per_hu * self.options.scale_multiplier, 2)
                if hasattr(prop, "fade_min_dist") else 0.0,
                "fade_max_dist": round(prop.fade_max_dist * self.options.cm_per_hu * self.options.scale_multiplier, 2)
                if hasattr(prop, "fade_max_dist") else 0.0,
            }

            self.manifest_builder.add_actor(PlacedActorRecord(
                actor_name=f"StaticProp_{sanitize_ue_name(model_name)}_{n}",
                asset_reference=asset_ref,
                location=ue_loc,
                rotation=ue_rot,
                scale=ue_scale,
                entity_class="prop_static",
                material_overrides=mat_overrides,
                material_slot_remap=build_skin_slot_remap(skin_groups, skin_idx),
                source_entity_data={
                    "model": model_name,
                    "skin": skin_idx,
                    "solid": prop.solid if hasattr(prop, "solid") else 6,
                },
                tint_color=tint,
                fade_distances=fade_info,
                is_skybox=is_sky,
            ))
            self.manifest_builder.exported_counts["static_props"] += 1

    def _collect_audit_diagnostics(self) -> None:
        for w in self.texture_converter.warnings:
            self.manifest_builder.record_budget_warning(w)
        for w in self.mesh_exporter.warnings:
            self.manifest_builder.record_budget_warning(w)
        for w in self.audio_exporter.warnings:
            self.manifest_builder.record_budget_warning(w)
        for e in self.texture_converter.errors:
            self.manifest_builder.record_hard_error(e)
        for e in self.mesh_exporter.errors:
            self.manifest_builder.record_hard_error(e)
        for e in self.audio_exporter.errors:
            self.manifest_builder.record_hard_error(e)

        for miss_mat in self.material_mapper.missing_materials:
            self.manifest_builder.record_missing_asset("Material", miss_mat, "VMT file not found")
        for miss_tex in self.texture_converter.missing_textures:
            self.manifest_builder.record_missing_asset("Texture", miss_tex, "VTF file not found")
        for miss_snd in self.audio_exporter.missing_audio:
            self.manifest_builder.record_missing_asset("Audio", miss_snd, "Sound wave not found in PakFile/VPKs")
        for fb in self.material_mapper.fallback_materials:
            self.manifest_builder.record_fallback(
                "Material", fb["asset"], fb["fallback"], fb["reason"]
            )

        self.manifest_builder.non_map_assets_summary["audio_converted"] = len(self.audio_exporter.converted_audio)
        self.manifest_builder.non_map_assets_summary["audio_missing"] = len(self.audio_exporter.missing_audio)
