"""
test_uefn_fixes.py — Tests for skin remapping, naming limits, material mapping,
the offline export audit, and importer behaviour against a minimal fake `unreal`.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from SourceIO.blender_bindings.uefn.coordinates import build_skin_slot_remap, mesh_ue_name
from SourceIO.blender_bindings.uefn.material_mapper import UEFNMaterialMapper
from SourceIO.blender_bindings.uefn.mesh_exporter import is_tool_material
from SourceIO.blender_bindings.uefn.texture_converter import UEFNTextureConverter
from SourceIO.library.shared.content_manager import ContentManager

_ROOT = Path(__file__).resolve().parent.parent


def _load(rel: str, name: str):
    spec = importlib.util.spec_from_file_location(name, str(_ROOT / rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _importer():
    return _load("tools/uefn_importer/tf2_map_importer.py", "tf2_importer_fixes_test")


class TestExporterFixes(unittest.TestCase):
    def test_mesh_name_leaves_room_for_ucx_object(self):
        name = mesh_ue_name("models/props_" + "a" * 40 + "/" + "b" * 40 + ".mdl")
        self.assertLessEqual(len(f"UCX_{name}_01"), 63)
        self.assertEqual(mesh_ue_name("models/props_2fort/metal01.mdl"), "SM_props_2fort_metal01")

    def test_toolsblack_is_visible_geometry(self):
        self.assertFalse(is_tool_material("tools/toolsblack"))
        self.assertTrue(is_tool_material("tools/toolsnodraw"))
        self.assertTrue(is_tool_material("tools/toolsblockbullets"))

    def test_skin_slot_remap(self):
        groups = [["MI_red", "MI_shared"], ["MI_blue", "MI_shared"]]
        self.assertEqual(build_skin_slot_remap(groups, 1), {"MI_red": "MI_blue"})
        self.assertEqual(build_skin_slot_remap(groups, 0), {})
        self.assertEqual(build_skin_slot_remap(groups, 7), {})

    def test_additive_and_water_materials(self):
        from SourceIO.library.source1.vmt import VMT
        from SourceIO.library.utils import MemoryBuffer
        from SourceIO.library.utils.tiny_path import TinyPath

        with tempfile.TemporaryDirectory() as tmp:
            cm = ContentManager()
            tc = UEFNTextureConverter(cm, Path(tmp) / "Textures")
            mm = UEFNMaterialMapper(cm, tc, Path(tmp) / "Materials")

            def build(text: bytes, name: str):
                path = f"materials/t/{name}.vmt"
                vmt = VMT(MemoryBuffer(text), TinyPath(path), cm)
                return mm._build_spec_from_vmt(f"MI_t_{name}", vmt.shader.lower(), vmt, path)

            ray = build(b'"UnLitTwoTexture" { "$additive" "1" }', "ray")
            self.assertEqual(ray.master_material_name, "M_Master_Unlit_Additive")
            self.assertEqual(ray.blend_mode, "Additive")

            water = build(b'"Water" { "$fogcolor" "{128 64 32}" }', "water")
            self.assertEqual(water.textures["BaseColorTexture"], "T_uefn_white_D")
            self.assertTrue((Path(tmp) / "Textures" / "T_uefn_white_D.png").exists())
            self.assertAlmostEqual(water.vectors["BaseColorTint"][0], (128 / 255) ** 2.2, places=3)
            index = json.loads(mm.write_materials_index().read_text(encoding="utf-8"))
            self.assertIn("T_uefn_white_D", index["textures"])


class TestImporterFixes(unittest.TestCase):
    def test_skinned_slots_follow_names_not_positions(self):
        mod = _importer()
        actors = [
            {"asset_reference": "SM_a.fbx", "material_overrides": ["MI_red", "MI_metal"],
             "source_entity_data": {"skin": 0}},
            {"asset_reference": "SM_a.fbx", "material_overrides": ["MI_blue", "MI_metal"],
             "source_entity_data": {"skin": 1}},
        ]
        mod._derive_skin_remaps(actors)
        # UEFN reordered the slots relative to the MDL skin table
        got = mod._resolve_slot_materials(
            ["MI_metal", "MI_red"], actors[1]["material_overrides"], 1, actors[1]["material_slot_remap"]
        )
        self.assertEqual(got, ["MI_metal", "MI_blue"])

    def test_skin_without_reference_falls_back_to_position(self):
        mod = _importer()
        got = mod._resolve_slot_materials(["MI_metal", "MI_red"], ["MI_blue", "MI_metal"], 1, None)
        self.assertEqual(got, ["MI_blue", "MI_metal"])

    def test_texture_settings_only_report_real_changes(self):
        mod = _importer()

        class Tex:
            def __init__(self):
                self.props = {"srgb": True, "compression_settings": "default", "lod_group": "world"}

            def get_editor_property(self, k):
                return self.props[k]

            def set_editor_property(self, k, v):
                self.props[k] = v

        with mock.patch.object(mod, "unreal", mock.MagicMock()):
            tex = Tex()
            meta = {"texture_type": "normal", "is_srgb": False}
            self.assertTrue(mod._apply_texture_settings(tex, meta))
            self.assertFalse(tex.props["srgb"])
            self.assertFalse(mod._apply_texture_settings(tex, meta))

    def test_spawn_skips_empty_actors_and_pins_chunks(self):
        mod = _importer()

        class StaticMesh:
            pass

        class MaterialInterface:
            pass

        fake = mock.MagicMock()
        fake.StaticMesh = StaticMesh
        fake.MaterialInterface = MaterialInterface
        spawned = []

        def spawn(*_):
            actor = mock.MagicMock()
            actor.static_mesh_component.get_material_slot_names.return_value = ["MI_gone"]
            spawned.append(actor)
            return actor

        fake.get_editor_subsystem.return_value.spawn_actor_from_class.side_effect = spawn
        actors = [
            {"actor_name": "Decal_1", "asset_reference": None, "entity_class": "infodecal"},
            {"actor_name": "chunk", "asset_reference": "SM_world_chunk_0_0.fbx",
             "entity_class": "worldspawn", "material_overrides": ["MI_gone"]},
            {"actor_name": "prop", "asset_reference": "SM_p.fbx", "entity_class": "prop_static"},
        ]
        loader = lambda path: StaticMesh() if "/Meshes/" in path else None
        with mock.patch.object(mod, "unreal", fake), mock.patch.object(mod, "load_asset", loader):
            res = mod._spawn_actors_in_batches(actors, "/P/TF2_Map")

        self.assertEqual(res["skipped_no_asset"], ["Decal_1"])
        self.assertEqual(res["spawned_count"], 2)
        self.assertEqual(res["failures"], [])
        # both meshes have a slot whose MI asset does not exist
        self.assertEqual(len(res["unresolved_slots"]), 2)
        spawned[0].set_editor_property.assert_called_once_with("is_spatially_loaded", False)
        spawned[1].set_editor_property.assert_not_called()


class TestExportAudit(unittest.TestCase):
    def test_audit_flags_placeholder_causes(self):
        mod = _load("tools/audit_uefn_export.py", "audit_uefn_export_test")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for sub in ("Materials", "Textures", "Meshes"):
                (root / sub).mkdir()
            (root / "map_manifest.json").write_text(json.dumps({"actors": [
                {"actor_name": "a", "asset_reference": "SM_a.fbx", "material_overrides": ["MI_x", "MI_y"]},
                {"actor_name": "Decal_1", "asset_reference": None, "entity_class": "infodecal"},
            ]}), encoding="utf-8")
            (root / "Materials" / "materials_index.json").write_text(json.dumps({
                "materials": {"MI_x": {"textures": {"BaseColorTexture": "T_gone"}, "scalars": {"EmissiveStrength": 1}}},
                "textures": {},
            }), encoding="utf-8")
            report = mod.audit(root)
        self.assertEqual(report["mesh_material_names_not_in_index"], ["MI_y"])
        self.assertEqual(report["missing_texture_files"], ["MI_x: BaseColorTexture -> T_gone"])
        self.assertEqual(report["missing_fbx_files"], ["SM_a.fbx"])
        self.assertEqual(report["actors_with_no_geometry"], {"infodecal": 1})
        self.assertEqual(report["parameters_no_master_exposes"], {"EmissiveStrength": 1})


class TestOverlayOrientationAndDraping(unittest.TestCase):
    def test_overlay_plane_preserves_axes_and_outward_winding(self):
        import numpy as np
        from SourceIO.blender_bindings.uefn.export_pipeline import _overlay_quad_winding
        from SourceIO.library.source1.bsp.datatypes.overlay import Overlay

        # Wide sign (128 wide along X, 64 tall along Z) on a -Y facing wall
        uv_points = np.array([
            [-64.0, -32.0, 1.0],
            [-64.0, 32.0, 0.0],
            [64.0, 32.0, 0.0],
            [64.0, -32.0, 0.0],
        ], dtype=np.float32)
        ov = Overlay(
            id=1,
            tex_info=0,
            face_count_and_render_order=1,
            ofaces=(0,) * 64,
            u=(0.0, 1.0),
            v=(1.0, 0.0),
            uv_points=uv_points,
            origin=(0.0, 0.0, 100.0),
            normal=(0.0, -1.0, 0.0),
        )
        dst_pos, dst_uv = ov.plane
        # X span must be 128 (not transposed with Z span 64)
        self.assertAlmostEqual(float(dst_pos[:, 0].max() - dst_pos[:, 0].min()), 128.0, places=4)
        self.assertAlmostEqual(float(dst_pos[:, 2].max() - dst_pos[:, 2].min()), 64.0, places=4)
        # Corner 0 (-X, -Z bottom-left) maps to (u=0, v=1 -> 1-v=0); corner 2 (+X, +Z top-right) maps to (1, 1)
        self.assertEqual((float(dst_uv[0][0]), 1.0 - float(dst_uv[0][1])), (0.0, 0.0))
        self.assertEqual((float(dst_uv[2][0]), 1.0 - float(dst_uv[2][1])), (1.0, 1.0))

        # Geometric normal from winding must point along ov.normal (0, -1, 0)
        winding = _overlay_quad_winding(dst_pos, ov.normal, 0)
        n = np.cross(dst_pos[winding[1]] - dst_pos[winding[0]], dst_pos[winding[3]] - dst_pos[winding[0]])
        n = n / np.linalg.norm(n)
        self.assertGreater(float(np.dot(n, np.array(ov.normal))), 0.999)

    def test_clip_triangle_to_sloped_displacement_and_bilinear_uv(self):
        import numpy as np
        from SourceIO.blender_bindings.uefn.export_pipeline import (
            _clip_triangle_to_quad_2d,
            _inverse_bilinear_st,
        )

        quad_2d = np.array([
            [-10.0, -20.0],
            [-10.0, 20.0],
            [10.0, 20.0],
            [10.0, -20.0],
        ], dtype=np.float32)
        # Triangle spanning beyond quad_2d with a Z slope (z = x * 0.5)
        tri_2d = np.array([[-30.0, -30.0], [30.0, -30.0], [0.0, 40.0]], dtype=np.float32)
        tri_3d = np.array([[-30.0, -30.0, -15.0], [30.0, -30.0, 15.0], [0.0, 40.0, 0.0]], dtype=np.float32)
        clipped = _clip_triangle_to_quad_2d(tri_2d, tri_3d, quad_2d)
        self.assertGreaterEqual(len(clipped), 3)
        for p2, p3 in clipped:
            self.assertGreaterEqual(float(p2[0]), -10.01)
            self.assertLessEqual(float(p2[0]), 10.01)
            self.assertGreaterEqual(float(p2[1]), -20.01)
            self.assertLessEqual(float(p2[1]), 20.01)
            # Clipped 3D point stays on exact Z = X * 0.5 sloped plane
            self.assertAlmostEqual(float(p3[2]), float(p3[0]) * 0.5, places=4)
            s, t = _inverse_bilinear_st(p2, quad_2d)
            self.assertGreaterEqual(s, -1e-3)
            self.assertLessEqual(s, 1.0 + 1e-3)
            self.assertGreaterEqual(t, -1e-3)
            self.assertLessEqual(t, 1.0 + 1e-3)

    def test_overlay_uv_z_vflip_and_normal_fallback(self):
        import numpy as np
        from SourceIO.library.source1.bsp.datatypes.overlay import Overlay

        # Reproduces id=123 (KEEP OUT on +X wall): uv_points[3][2] == 1.0 negates b1 so v=1 maps to bottom (-Z)
        uv_points = np.array([
            [19.0, -15.0, 0.0],
            [19.0, 15.0, 1.0],
            [-19.0, 15.0, 0.0],
            [-19.0, -15.0, 1.0],
        ], dtype=np.float32)
        ov = Overlay(
            id=123,
            tex_info=0,
            face_count_and_render_order=1,
            ofaces=(0,) * 64,
            u=(1.0, 0.0),
            v=(0.0, 1.0),
            uv_points=uv_points,
            origin=(-920.0, -1604.0, -89.0),
            normal=(1.0, 0.0, 0.0),
        )
        basis = ov.basis
        # cross((1,0,0),(0,1,0)) = (0,0,+1); negated by uv_points[3][2]==1.0 -> (0,0,-1)
        self.assertLess(float(basis[1][2]), -0.99)
        dst_pos, _ = ov.plane
        # Corner 0 (v=0 -> 1-v=1 top of texture) is at top (+Z = -89 + 15)
        self.assertAlmostEqual(float(dst_pos[0][2]), -74.0, places=3)
        # Corner 1 (v=1 -> 1-v=0 bottom of texture) is at bottom (-Z = -89 - 15)
        self.assertAlmostEqual(float(dst_pos[1][2]), -104.0, places=3)

        # Fallback normal when ov.normal is nearly parallel to b0 (reproduces id=78)
        degen = Overlay(
            id=78, tex_info=0, face_count_and_render_order=1, ofaces=(0,) * 64,
            u=(1.0, 0.0), v=(0.0, 1.0),
            uv_points=np.array([[25.0, -22.0, -1.0], [25.0, 22.0, 0.0], [-25.0, 22.0, 0.0], [-25.0, -22.0, 1.0]], dtype=np.float32),
            origin=(699.0, 934.7, 136.3), normal=(-1.0, 0.0, 0.0),
        )
        basis_wall = degen.basis_for_normal((0.0, -1.0, 0.0))
        self.assertAlmostEqual(float(np.linalg.norm(basis_wall[1])), 1.0, places=4)


class TestPropRotationAndIdlePose(unittest.TestCase):
    def test_source_to_unreal_rotation_matches_reflected_matrix_3d(self):
        import math
        import numpy as np
        from SourceIO.blender_bindings.uefn.coordinates import source_to_unreal_rotation

        def rz(a):
            c, s = math.cos(math.radians(a)), math.sin(math.radians(a))
            return np.array([[c, -s, 0.0], [s, c, 0.0], [0.0, 0.0, 1.0]])

        def ry(a):
            c, s = math.cos(math.radians(a)), math.sin(math.radians(a))
            return np.array([[c, 0.0, s], [0.0, 1.0, 0.0], [-s, 0.0, c]])

        def rx(a):
            c, s = math.cos(math.radians(a)), math.sin(math.radians(a))
            return np.array([[1.0, 0.0, 0.0], [0.0, c, -s], [0.0, s, c]])

        # Floodlight 1190 exact BSP angles
        p, y, r = -22.8573, 82.9157, 42.9171
        s_mat = np.diag([1.0, -1.0, 1.0])
        m_expected = s_mat @ (rz(y) @ ry(p) @ rx(r)) @ s_mat
        pu, yu, ru = source_to_unreal_rotation([p, y, r])
        # UE FRotator applies R_z(Y) * R_y(-P) * R_x(-R)
        m_ue = rz(yu) @ ry(-pu) @ rx(-ru)
        self.assertTrue(np.allclose(m_ue, m_expected, atol=1e-4))

    def test_idle_skin_matrices_rotate_skeletal_mdl_and_skip_static_prop(self):
        import numpy as np
        from types import SimpleNamespace
        from SourceIO.blender_bindings.uefn.export_pipeline import compute_mdl_idle_skin_matrices

        # Mirrors resupply_locker: bone0 bind q=(0.707,0,0,0.707) (+90X), anim0 q=(0.5,0.5,0.5,0.5)
        q_bind = [2 ** -0.5, 0.0, 0.0, 2 ** -0.5]
        q_anim = [0.5, 0.5, 0.5, 0.5]
        bone0 = SimpleNamespace(name="body", parent_id=-1, position=[0.0, 0.0, 0.0], quat=q_bind)
        bone1 = SimpleNamespace(name="doorR", parent_id=0, position=[10.0, 0.0, 0.0], quat=[0.0, 0.0, 0.0, 1.0])
        anim0 = {"body": np.array([([0.0, 0.0, 0.0], q_anim)], dtype=[("pos", np.float32, (3,)), ("rot", np.float32, (4,))])}

        dyn_mdl = SimpleNamespace(header=SimpleNamespace(flags=0x1), bones=[bone0, bone1], animations=[anim0])
        mats = compute_mdl_idle_skin_matrices(dyn_mdl, scale=1.0)
        # Front (-Y in SMD) becomes +X in Source world via +90 deg Z rotation: (0, -1, 0) -> (+1, 0, 0)
        p_out = mats["body"] @ np.array([0.0, -1.0, 0.0, 1.0])
        self.assertTrue(np.allclose(p_out[:3], [1.0, 0.0, 0.0], atol=1e-4))
        self.assertTrue(np.allclose(mats["doorR"], mats["body"], atol=1e-4))

        static_mdl = SimpleNamespace(header=SimpleNamespace(flags=0x11), bones=[bone0], animations=[anim0])
        self.assertEqual(compute_mdl_idle_skin_matrices(static_mdl, scale=1.0), {})

    def test_decal_material_and_overlay_shadow_settings(self):
        import numpy as np
        from SourceIO.library.source1.vmt import VMT
        from SourceIO.library.utils import MemoryBuffer
        from SourceIO.library.utils.tiny_path import TinyPath

        with tempfile.TemporaryDirectory() as tmp:
            cm = ContentManager()
            tc = UEFNTextureConverter(cm, Path(tmp) / "Textures")
            mm = UEFNMaterialMapper(cm, tc, Path(tmp) / "Materials")
            vmt = VMT(MemoryBuffer(b'"LightmappedGeneric" { "$decal" 1 "$translucent" 1 }'), TinyPath("materials/signs/s.vmt"), cm)
            spec = mm._build_spec_from_vmt("MI_signs_s", vmt.shader.lower(), vmt, "materials/signs/s.vmt")
            self.assertEqual(spec.scalars["Specular"], 0.0)

        # Spawned overlay StaticMeshActor must disable shadow casting
        mod = _importer()

        class StaticMesh:
            pass

        class MaterialInterface:
            pass

        fake = mock.MagicMock()
        fake.StaticMesh = StaticMesh
        fake.MaterialInterface = MaterialInterface
        actor = mock.MagicMock()
        fake.get_editor_subsystem.return_value.spawn_actor_from_class.return_value = actor
        with mock.patch.object(mod, "unreal", fake), mock.patch.object(mod, "load_asset", return_value=StaticMesh()):
            mod._spawn_actors_in_batches(
                [{"actor_name": "SM_overlays_chunk_0_0", "asset_reference": "SM_overlays_chunk_0_0.fbx", "entity_class": "info_overlay"}],
                "/Game/Test",
            )
        actor.static_mesh_component.set_cast_shadow.assert_called_with(False)

    def test_detail_composite_mod2x_preserves_alpha_and_adds_contrast(self):
        import numpy as np
        from SourceIO.blender_bindings.uefn.texture_converter import apply_detail_composite

        base = np.full((16, 16, 4), 200, dtype=np.uint8)
        base[:, :, 3] = 180
        detail = np.full((8, 8, 4), 128, dtype=np.uint8)
        detail[:4, :, :3] = 64
        detail[4:, :, :3] = 192
        out = apply_detail_composite(base, detail, detail_scale=2.0, detail_blend_mode=0, detail_blend_factor=1.0)
        self.assertEqual(out.shape, (16, 16, 4))
        self.assertTrue(np.all(out[:, :, 3] == 180))
        self.assertGreater(float(np.std(out[:, :, 0])), 10.0)

    def test_soundscape_proxy_playrandom_and_observer_point(self):
        from SourceIO.blender_bindings.uefn.audio_exporter import UEFNAudioExporter
        from SourceIO.blender_bindings.uefn.export_pipeline import GAMEPLAY_ENTITY_CLASSES

        self.assertIn("info_observer_point", GAMEPLAY_ENTITY_CLASSES)
        with tempfile.TemporaryDirectory() as tmp:
            cm = ContentManager()
            ae = UEFNAudioExporter(cm, Path(tmp) / "Audio")
            ae._parse_soundscape_kv1(
                '''
                "2fort.OutdoorPond"
                {
                    "playlooping" { "wave" "ambient/pondlife.wav" }
                    "playrandom" { "rndwave" { "wave" "ambient_mp3/cow1.mp3" "wave" "ambient_mp3/bird1.mp3" } }
                }
                ''',
                "soundscapes_test.txt",
            )
            waves, _ = ae.resolve_sound_waves("2fort.OutdoorPond")
            self.assertEqual(waves, ["ambient/pondlife.wav", "ambient_mp3/cow1.mp3", "ambient_mp3/bird1.mp3"])
            parent = {"classname": "env_soundscape", "targetname": "pond_main", "soundscape": "2fort.OutdoorPond", "position0": "target_pos0"}
            proxy = {"classname": "env_soundscape_proxy", "mainsoundscapename": "pond_main", "origin": "100 0 0", "radius": "256"}
            spec = ae.process_ambient_entity(
                proxy,
                soundscape_parents={"pond_main": parent},
                target_lookup={"target_pos0": {"origin": "10 -20 30"}},
            )
            self.assertEqual(spec["sound_reference"], "2fort.OutdoorPond")
            self.assertIn("position0", spec["sound_positions"])
            self.assertEqual(spec["sound_positions"]["position0"], [19.05, 38.1, 57.15])


if __name__ == "__main__":
    unittest.main()
