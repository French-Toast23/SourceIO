import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from SourceIO.blender_bindings.uefn.export_pipeline import (
    UEFNExportPipeline,
    _clip_triangle_to_quad_2d,
    _inverse_bilinear_st,
)
from SourceIO.blender_bindings.uefn.manifest_builder import UEFNManifestBuilder
from SourceIO.blender_bindings.uefn.material_mapper import UEFNMaterialMapper
from SourceIO.blender_bindings.uefn.texture_converter import TextureConversionResult
from SourceIO.library.utils import MemoryBuffer


class TestBrushOverlayClipping(unittest.TestCase):
    def test_clip_overhanging_quad_to_brush_face(self):
        # 200x200 quad centered at origin on Z=0 plane overhanging a 100x80 brush face
        quad_2d = np.array(
            [[-100.0, -100.0], [100.0, -100.0], [100.0, 100.0], [-100.0, 100.0]],
            dtype=np.float32,
        )
        tri_3d = np.array(
            [[0.0, 0.0, 0.0], [100.0, 0.0, 0.0], [100.0, 80.0, 0.0]],
            dtype=np.float32,
        )
        tri_2d = tri_3d[:, :2]
        clipped = _clip_triangle_to_quad_2d(tri_2d, tri_3d, quad_2d)
        self.assertEqual(len(clipped), 3)
        xs = [float(p3[0]) for _, p3 in clipped]
        ys = [float(p3[1]) for _, p3 in clipped]
        self.assertGreaterEqual(min(xs), -1e-4)
        self.assertLessEqual(max(xs), 100.0 + 1e-4)
        self.assertGreaterEqual(min(ys), -1e-4)
        self.assertLessEqual(max(ys), 80.0 + 1e-4)

        # Oversized quad clipped against a narrower brush triangle stays within brush bounds
        tri_small_3d = np.array(
            [[-20.0, -10.0, 0.0], [30.0, -10.0, 0.0], [30.0, 20.0, 0.0]],
            dtype=np.float32,
        )
        clipped_small = _clip_triangle_to_quad_2d(tri_small_3d[:, :2], tri_small_3d, quad_2d)
        self.assertEqual(len(clipped_small), 3)
        for p2, p3 in clipped_small:
            self.assertLessEqual(float(p3[0]), 30.0 + 1e-4)
            self.assertGreaterEqual(float(p3[0]), -20.0 - 1e-4)
            s, t = _inverse_bilinear_st(p2, quad_2d)
            self.assertGreaterEqual(s, 0.39)
            self.assertLessEqual(s, 0.66)
            self.assertGreaterEqual(t, 0.39)
            self.assertLessEqual(t, 0.66)


class TestDecalMaterialClassification(unittest.TestCase):
    def _map_decal(self, vmt_data: dict, has_soft_alpha: bool):
        with tempfile.TemporaryDirectory() as tmp:
            cm = MagicMock()
            cm.find_file.return_value = b"mock"
            tc = MagicMock()
            tc.convert_texture.return_value = TextureConversionResult(
                source_path="materials/signs/test.vtf",
                output_path=Path(tmp) / "T_signs_test_D.png",
                texture_type="diffuse",
                original_size=(512, 512),
                final_size=(512, 512),
                has_alpha=True,
                has_soft_alpha=has_soft_alpha,
            )
            mapper = UEFNMaterialMapper(cm, tc, Path(tmp))

            fake_vmt = SimpleNamespace(
                shader="LightmappedGeneric",
                get=lambda k, d=None: vmt_data.get(k, d),
                get_int=lambda k, d=0: int(vmt_data.get(k, d)),
                get_float=lambda k, d=0.0: float(vmt_data.get(k, d)),
            )
            spec = mapper._build_spec_from_vmt(
                "MI_signs_test", "lightmappedgeneric", fake_vmt, "materials/signs/test.vmt"
            )
            return spec

    def test_sharp_decal_uses_masked_master(self):
        spec = self._map_decal({"$basetexture": "signs/sign035", "$decal": 1, "$translucent": 1}, has_soft_alpha=False)
        self.assertEqual(spec.master_material_name, "M_Master_Decal")
        self.assertEqual(spec.blend_mode, "Masked")
        self.assertEqual(spec.scalars["Specular"], 0.0)
        self.assertEqual(spec.scalars["Roughness"], 0.95)

    def test_soft_decal_uses_translucent_per_pixel_soft_master(self):
        spec = self._map_decal({"$basetexture": "overlays/stain003", "$decal": 1, "$translucent": 1}, has_soft_alpha=True)
        self.assertEqual(spec.master_material_name, "M_Master_Decal_Soft")
        self.assertEqual(spec.blend_mode, "Translucent")
        self.assertEqual(spec.scalars["Specular"], 0.0)

    def test_bare_vmt_falls_back_to_prop_dirs_and_selfillum(self):
        with tempfile.TemporaryDirectory() as tmp:
            cm = MagicMock()
            cm.find_file.side_effect = lambda p: (
                MemoryBuffer(
                    b'"VertexLitGeneric"\n{\n\t"$basetexture" "models/props_spytech/hanging_ceiling_lamp"\n\t"$selfillum" 1\n}\n'
                )
                if str(p).replace("\\", "/") == "materials/models/props_spytech/hanging_ceiling_lamp.vmt"
                else None
            )
            tc = MagicMock()
            png = Path(tmp) / "T_lamp_D.png"
            png.write_bytes(b"png")
            tc.convert_texture.return_value = TextureConversionResult(
                source_path="models/props_spytech/hanging_ceiling_lamp",
                output_path=png,
                texture_type="diffuse",
                original_size=(256, 256),
                final_size=(256, 256),
                has_alpha=True,
                has_soft_alpha=False,
            )
            mask_png = Path(tmp) / "T_lamp_selfillum_M.png"
            tc.extract_alpha_mask.return_value = TextureConversionResult(
                source_path="models/props_spytech/hanging_ceiling_lamp",
                output_path=mask_png,
                texture_type="mask",
                original_size=(256, 256),
                final_size=(256, 256),
                is_srgb=False,
            )
            mapper = UEFNMaterialMapper(cm, tc, Path(tmp))
            spec = mapper.get_or_map_material("materials/hanging_ceiling_lamp.vmt")
            self.assertEqual(spec.master_material_name, "M_Master_Prop")
            self.assertEqual(spec.textures["EmissiveMask"], "T_lamp_selfillum_M")
            self.assertGreater(spec.scalars["EmissiveStrength"], 1.0)


class TestUEFNImporterUpdates(unittest.TestCase):
    def test_importer_size_and_hooks(self):
        imp_path = REPO_ROOT / "SourceIO" / "tools" / "uefn_importer" / "tf2_map_importer.py"
        data = imp_path.read_text(encoding="utf-8")
        self.assertLessEqual(imp_path.stat().st_size, 51200)
        for token in (
            "generate_distance_field_as_if_two_sided",
            "cast_shadow_as_two_sided",
            "TLM_SURFACE_PER_PIXEL_LIGHTING",
            "EmissiveStrength",
            "SpotLight",
            "BLEND_MASKED",
            "_configure_mesh_lods",
            "_bind_static_mesh_default_materials",
            "_apply_environment_atmosphere",
            "StaticMeshReductionTerimationCriterion",
        ):
            self.assertIn(token, data)

    def test_lod_profile_for_mesh_categories(self):
        imp_path = REPO_ROOT / "SourceIO" / "tools" / "uefn_importer" / "tf2_map_importer.py"
        spec = importlib.util.spec_from_file_location("tf2_importer_lod_test", str(imp_path))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        self.assertEqual(mod._lod_profile_for_mesh("SM_world_chunk_0_0"), [(0.90, 0.15, 6.0), (0.80, 0.30, 10.0)])
        self.assertEqual(mod._lod_profile_for_mesh("SM_disp_chunk_2"), [(0.90, 0.15, 6.0), (0.80, 0.30, 10.0)])
        self.assertEqual(mod._lod_profile_for_mesh("SM_skybox_world_chunk_0"), [(0.90, 0.15, 6.0), (0.80, 0.30, 10.0)])
        self.assertEqual(mod._lod_profile_for_mesh("SM_brush_door_01"), [(0.85, 0.50, 6.0), (0.70, 1.00, 10.0)])
        self.assertEqual(mod._lod_profile_for_mesh("prop_resupply_locker"), [(0.75, 1.50, 6.0), (0.50, 3.00, 10.0)])


class TestGeneralizedWaterAndFog(unittest.TestCase):
    def test_water_material_gets_glossy_wet_defaults_and_tint(self):
        vmt_text = '''"Water"
{
    "$normalmap" "nature/water_2fort_normal"
    "$fogcolor" "{32 58 64}"
}'''
        with tempfile.TemporaryDirectory() as tmp:
            cm = MagicMock()
            cm.find_file.return_value = MemoryBuffer(vmt_text.encode("utf-8"))
            tc = MagicMock()
            norm_png = Path(tmp) / "T_water_N.png"
            white_png = Path(tmp) / "T_uefn_white_D.png"
            tc.convert_texture.return_value = TextureConversionResult(
                source_path="nature/water_2fort_normal",
                output_path=norm_png,
                texture_type="normal",
                original_size=(256, 256),
                final_size=(256, 256),
                is_srgb=False,
            )
            tc.solid_white_texture.return_value = TextureConversionResult(
                source_path="white",
                output_path=white_png,
                texture_type="diffuse",
                original_size=(4, 4),
                final_size=(4, 4),
            )
            mapper = UEFNMaterialMapper(cm, tc, Path(tmp))
            spec = mapper.get_or_map_material("materials/water/water_2fort.vmt")
            self.assertEqual(spec.master_material_name, "M_Master_Water")
            self.assertEqual(spec.scalars["Roughness"], 0.06)
            self.assertEqual(spec.scalars["Specular"], 0.90)
            self.assertEqual(spec.scalars["Opacity"], 0.88)
            self.assertEqual(spec.textures["NormalTexture"], "T_water_N")
            self.assertIn("BaseColorTint", spec.vectors)

    def test_env_fog_controller_captured_in_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            pipeline = UEFNExportPipeline.__new__(UEFNExportPipeline)
            pipeline.manifest_builder = UEFNManifestBuilder("cp_test", Path(tmp))
            entities = [
                {
                    "classname": "env_fog_controller",
                    "fogenable": "1",
                    "fogcolor": "176 192 204",
                    "fogstart": "256",
                    "fogend": "6000",
                    "fogmaxdensity": "0.6",
                }
            ]
            pipeline._detect_fog_controller(entities)
            manifest_path = pipeline.manifest_builder.write_manifest()
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(loaded["fog_settings"]["fog_color"], "176 192 204")
            self.assertEqual(loaded["fog_settings"]["fog_max_density"], "0.6")
            self.assertEqual(loaded["fog_settings"]["fog_end"], "6000")


if __name__ == "__main__":
    unittest.main()
