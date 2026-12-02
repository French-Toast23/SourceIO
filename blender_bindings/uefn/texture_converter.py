"""
texture_converter.py — VTF to UEFN Texture Pipeline
===================================================

Converts Source 1 VTF textures to UEFN-compatible PNG/TGA with zero third-party
dependencies beyond NumPy and SourceIO's bundled pylib.

Handles:
- VTF decoding via SourceIO pylib.
- Normal map convention:
  * Standard Source 1 VTF normal maps are natively DirectX (Y- Down), matching Unreal Engine.
    Their Green channel is preserved directly (no inversion).
  * Source 1 $ssbump textures are transformed via Valve's bump basis matrix to tangent-space
    normals and flipped to DirectX (Y- Down) for Unreal Engine.
- sRGB vs Linear color space tagging.
- Power-of-two enforcement and resolution clamping (downscaling with warnings).
- Collision-free Unreal asset naming via relative path sanitization.
"""

from __future__ import annotations

from pathlib import Path
import struct
from typing import Any, Optional, Tuple

import numpy as np

try:
    from PIL import Image as _PILImage
    HAS_PIL = True
except ImportError:
    _PILImage = None
    HAS_PIL = False

from SourceIO.library.shared.content_manager import ContentManager
from SourceIO.library.source1.vtf import load_texture as vtf_load_texture
from SourceIO.library.utils.pylib.image import save_png as pylib_save_png
from SourceIO.library.utils.tiny_path import TinyPath
from SourceIO.logger import SourceLogMan
from .coordinates import sanitize_ue_name

log_manager = SourceLogMan()
logger = log_manager.get_logger("UEFN::TextureConverter")

DEFAULT_MAX_TEXTURE_SIZE = 2048

# Valve SSBump basis transpose matrix (Source SDK / ssbumpToNormal)
_SSBUMP_BASIS_T = np.array([
    [0.81649661064147949, -0.40824833512306213, -0.40824833512306213],
    [0.0,                  0.70710676908493042, -0.7071068286895752],
    [0.57735025882720947,  0.57735025882720947,  0.57735025882720947],
], dtype=np.float32)


def is_power_of_two(n: int) -> bool:
    return n > 0 and (n & (n - 1)) == 0


def next_lower_power_of_two(n: int) -> int:
    if n <= 1:
        return 1
    return 1 << (n.bit_length() - 1)


def convert_ssbump_pixels(rgba_float: np.ndarray) -> np.ndarray:
    """
    Convert a Source 1 $ssbump float RGBA array [0..1] into a DirectX (Y- Down) tangent-space normal map.
    """
    out = rgba_float.copy()
    dots = np.dot(out[:, :, :3], _SSBUMP_BASIS_T.T)
    dots = np.clip(dots * 0.5 + 0.5, 0.0, 1.0)
    # Bump basis yields OpenGL Y+ normal; invert Green for DirectX (Unreal Y-)
    dots[:, :, 1] = 1.0 - dots[:, :, 1]
    out[:, :, :3] = dots
    return out


def _resize_rgba_uint8(pixels: np.ndarray, target_w: int, target_h: int) -> np.ndarray:
    """
    Resize an (H, W, 4) uint8 RGBA array using Pillow Lanczos if available,
    falling back to pure-NumPy bilinear resampling inside Blender.
    """
    if HAS_PIL:
        img = _PILImage.fromarray(pixels, mode="RGBA")
        img = img.resize((target_w, target_h), _PILImage.Resampling.LANCZOS)
        return np.asarray(img, dtype=np.uint8)

    src_h, src_w, _ = pixels.shape
    y_coords = np.linspace(0, src_h - 1, target_h)
    x_coords = np.linspace(0, src_w - 1, target_w)
    y0 = np.floor(y_coords).astype(np.int32)
    x0 = np.floor(x_coords).astype(np.int32)
    y1 = np.minimum(y0 + 1, src_h - 1)
    x1 = np.minimum(x0 + 1, src_w - 1)
    wy = (y_coords - y0)[:, None, None]
    wx = (x_coords - x0)[None, :, None]

    p00 = pixels[y0[:, None], x0[None, :]].astype(np.float32)
    p01 = pixels[y0[:, None], x1[None, :]].astype(np.float32)
    p10 = pixels[y1[:, None], x0[None, :]].astype(np.float32)
    p11 = pixels[y1[:, None], x1[None, :]].astype(np.float32)

    interp = (
        p00 * (1.0 - wx) * (1.0 - wy)
        + p01 * wx * (1.0 - wy)
        + p10 * (1.0 - wx) * wy
        + p11 * wx * wy
    )
    return np.clip(interp, 0, 255).astype(np.uint8)


def apply_detail_composite(
    base_pixels: np.ndarray,
    detail_pixels: np.ndarray,
    detail_scale: float = 4.0,
    detail_blend_mode: int = 0,
    detail_blend_factor: float = 1.0,
) -> np.ndarray:
    """
    Composite a Source 1 $detail overlay over an (H, W, 4) uint8 RGBA diffuse texture.
    Rounds scale to >=1 integer tile count so repeating surfaces stay seamless at UV boundaries.
    """
    bh, bw = int(base_pixels.shape[0]), int(base_pixels.shape[1])
    if bh <= 0 or bw <= 0:
        return base_pixels

    scale = max(1, int(round(float(detail_scale))))
    tile_w = max(1, bw // scale)
    tile_h = max(1, bh // scale)
    det_tile = _resize_rgba_uint8(detail_pixels, tile_w, tile_h)[:, :, :3].astype(np.float32) / 255.0

    reps_y = (bh + tile_h - 1) // tile_h
    reps_x = (bw + tile_w - 1) // tile_w
    det_tiled = np.tile(det_tile, (reps_y, reps_x, 1))[:bh, :bw, :]

    factor = float(np.clip(detail_blend_factor, 0.0, 1.0))
    out = base_pixels.copy()
    rgb = out[:, :, :3].astype(np.float32) / 255.0

    if int(detail_blend_mode) == 0:
        # Source Mod2X detail blend: base * lerp(1.0, 2.0 * detail, factor)
        mult = 1.0 + factor * (2.0 * det_tiled - 1.0)
        blended = np.clip(rgb * mult, 0.0, 1.0)
    else:
        blended = np.clip(rgb * (1.0 - factor) + (rgb * (2.0 * det_tiled)) * factor, 0.0, 1.0)

    out[:, :, :3] = np.clip(blended * 255.0, 0.0, 255.0).astype(np.uint8)
    return out


def _save_tga_rgba(pixels: np.ndarray, out_file: Path) -> None:
    """Write uncompressed 32-bit top-down BGRA TGA file without external dependencies."""
    h, w, _ = pixels.shape
    # TGA header: 18 bytes, image type 2 (uncompressed true-color), 32-bit, top-down bit (0x20)
    header = struct.pack("<BBBHHBHHHHBB", 0, 0, 2, 0, 0, 0, 0, 0, w, h, 32, 0x28)
    bgra = pixels[:, :, [2, 1, 0, 3]]
    with open(out_file, "wb") as f:
        f.write(header)
        f.write(np.ascontiguousarray(bgra).tobytes())


class TextureConversionResult:
    def __init__(
        self,
        source_path: str,
        output_path: Path,
        texture_type: str,
        original_size: Tuple[int, int],
        final_size: Tuple[int, int],
        was_downscaled: bool = False,
        converted_from_ssbump: bool = False,
        is_srgb: bool = True,
        has_alpha: bool = False,
        has_soft_alpha: bool = False,
    ):
        self.source_path = source_path
        self.output_path = output_path
        self.texture_type = texture_type
        self.original_size = original_size
        self.final_size = final_size
        self.was_downscaled = was_downscaled
        self.converted_from_ssbump = converted_from_ssbump
        self.is_srgb = is_srgb
        self.has_alpha = has_alpha
        self.has_soft_alpha = has_soft_alpha

    def to_dict(self) -> dict[str, Any]:
        return {
            "asset_name": self.output_path.stem,
            "source_path": self.source_path,
            "output_path": str(self.output_path.as_posix()),
            "texture_type": self.texture_type,
            "original_width": self.original_size[0],
            "original_height": self.original_size[1],
            "final_width": self.final_size[0],
            "final_height": self.final_size[1],
            "was_downscaled": self.was_downscaled,
            "converted_from_ssbump": self.converted_from_ssbump,
            "normal_convention": "DirectX_YMinus" if self.texture_type == "normal" else "N/A",
            "is_srgb": self.is_srgb,
            "has_alpha": self.has_alpha,
        }


class UEFNTextureConverter:
    """
    Manages VTF texture resolution and conversion for UEFN export.
    """

    def __init__(
        self,
        content_manager: ContentManager,
        output_dir: Path,
        max_size: int = DEFAULT_MAX_TEXTURE_SIZE,
        export_format: str = "PNG",
    ):
        self.content_manager = content_manager
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.max_size = max_size
        self.export_format = export_format.upper()
        self.converted_cache: dict[str, TextureConversionResult] = {}
        self._alpha_cache: dict[str, np.ndarray] = {}
        self.missing_textures: list[str] = []
        self.warnings: list[str] = []
        self.errors: list[str] = []

    def solid_white_texture(self) -> Optional[TextureConversionResult]:
        """
        4x4 white texture for materials without a $basetexture (e.g. water), so the
        instance shows its tint instead of the master's default engine texture.
        """
        cache_key = "builtin:white"
        if cache_key in self.converted_cache:
            return self.converted_cache[cache_key]
        out_file = self.output_dir / "T_uefn_white_D.png"
        pixels = np.full((4, 4, 4), 255, dtype=np.uint8)
        try:
            pylib_save_png(pixels.tobytes(), 4, 4, 4, str(out_file))
        except Exception as e:
            self.errors.append(f"Failed saving solid white texture to {out_file}: {e}")
            return None
        result = TextureConversionResult(
            source_path=cache_key,
            output_path=out_file,
            texture_type="diffuse",
            original_size=(4, 4),
            final_size=(4, 4),
        )
        self.converted_cache[cache_key] = result
        return result

    def convert_texture(
        self,
        vtf_rel_path: str,
        texture_type: str = "diffuse",
        is_ssbump: bool = False,
    ) -> Optional[TextureConversionResult]:
        """
        Convert a VTF texture to a UEFN-ready PNG/TGA file.
        """
        clean_path = vtf_rel_path.strip().replace("\\", "/").lower().lstrip("/")
        if clean_path.endswith(".vmt"):
            clean_path = clean_path[:-4]
        if not clean_path.endswith(".vtf"):
            clean_path += ".vtf"
        if not clean_path.startswith("materials/"):
            clean_path = "materials/" + clean_path

        cache_key = f"{clean_path}:{texture_type}:ssbump={int(is_ssbump)}"
        if cache_key in self.converted_cache:
            return self.converted_cache[cache_key]

        file_buf = self.content_manager.find_file(TinyPath(clean_path))
        if not file_buf:
            msg = f"Texture file not found in search paths: {clean_path}"
            logger.warn(msg)
            if clean_path not in self.missing_textures:
                self.missing_textures.append(clean_path)
            self.warnings.append(msg)
            return None

        try:
            rgba_data, height, width = vtf_load_texture(file_buf)
        except Exception as e:
            err = f"Failed decoding VTF {clean_path}: {e}"
            logger.error(err)
            self.errors.append(err)
            return None

        if rgba_data is None or width == 0 or height == 0:
            err = f"VTF decoding yielded empty image for {clean_path}"
            logger.error(err)
            self.errors.append(err)
            return None

        rgba_arr = rgba_data.reshape(height, width, 4)

        is_srgb = True
        converted_ssbump = False
        if texture_type == "normal":
            is_srgb = False
            if is_ssbump:
                if rgba_arr.dtype == np.uint8:
                    rgba_arr = rgba_arr.astype(np.float32) / 255.0
                rgba_arr = convert_ssbump_pixels(rgba_arr)
                converted_ssbump = True
        elif texture_type in ("mask", "blend", "roughness", "metallic"):
            is_srgb = False

        if rgba_arr.dtype != np.uint8:
            pixels = np.clip(rgba_arr * 255.0, 0, 255).astype(np.uint8)
        else:
            pixels = rgba_arr

        original_size = (width, height)

        # Enforce size budget and Power-of-Two dimensions
        was_downscaled = False
        cur_w, cur_h = width, height
        target_w, target_h = cur_w, cur_h

        if target_w > self.max_size or target_h > self.max_size:
            scale_factor = min(self.max_size / target_w, self.max_size / target_h)
            target_w = max(1, int(target_w * scale_factor))
            target_h = max(1, int(target_h * scale_factor))
            was_downscaled = True

        if not is_power_of_two(target_w):
            target_w = next_lower_power_of_two(target_w)
            was_downscaled = True
        if not is_power_of_two(target_h):
            target_h = next_lower_power_of_two(target_h)
            was_downscaled = True

        if was_downscaled:
            warning_msg = (
                f"Texture '{clean_path}' ({cur_w}x{cur_h}) was downscaled to "
                f"({target_w}x{target_h}) to meet UEFN power-of-two / max-budget ({self.max_size})."
            )
            logger.info(warning_msg)
            self.warnings.append(warning_msg)
            pixels = _resize_rgba_uint8(pixels, target_w, target_h)

        # Strip DXT/compression near-zero alpha floor (e.g. 3-11/255) on decals/signs
        if texture_type == "diffuse" and pixels.ndim == 3 and pixels.shape[2] == 4:
            alpha = pixels[:, :, 3]
            border = np.concatenate([alpha[0, :], alpha[-1, :], alpha[:, 0], alpha[:, -1]])
            if 0 < float(np.median(border)) <= 16 and int(alpha.max()) >= 128:
                alpha = alpha.copy()
                alpha[alpha <= 16] = 0
                pixels[:, :, 3] = alpha

        a_chan = pixels[:, :, 3]
        has_alpha = bool(np.any(a_chan < 255))
        has_soft_alpha = has_alpha and (
            int(a_chan.max()) < 240
            or float(np.mean((a_chan > 20) & (a_chan < 235))) > 0.08
        )

        type_suffix = {
            "diffuse": "D",
            "normal": "N",
            "mask": "M",
            "blend": "B",
        }.get(texture_type, "T")

        base_ue_name = sanitize_ue_name(clean_path, prefix="T_", max_length=56)
        ext = ".png" if self.export_format == "PNG" else ".tga"
        safe_name = f"{base_ue_name}_{type_suffix}{ext}"
        out_file = self.output_dir / safe_name
        if has_alpha:
            self._alpha_cache[str(out_file)] = np.ascontiguousarray(a_chan)

        try:
            if self.export_format == "TGA":
                _save_tga_rgba(pixels, out_file)
            else:
                pylib_save_png(np.ascontiguousarray(pixels).tobytes(), target_w, target_h, 4, str(out_file))
        except Exception as e:
            err = f"Failed saving converted texture to {out_file}: {e}"
            logger.error(err)
            self.errors.append(err)
            return None

        result = TextureConversionResult(
            source_path=clean_path,
            output_path=out_file,
            texture_type=texture_type,
            original_size=original_size,
            final_size=(target_w, target_h),
            was_downscaled=was_downscaled,
            converted_from_ssbump=converted_ssbump,
            is_srgb=is_srgb,
            has_alpha=has_alpha,
            has_soft_alpha=has_soft_alpha,
        )
        self.converted_cache[cache_key] = result
        return result

    def extract_alpha_mask(self, source_png_path: Path, clean_src_path: str) -> Optional[TextureConversionResult]:
        """Extract diffuse alpha channel into a linear grayscale mask PNG for $selfillum without requiring Pillow."""
        cache_key = f"alpha_mask:{clean_src_path}"
        if cache_key in self.converted_cache:
            return self.converted_cache[cache_key]
        a_chan = self._alpha_cache.get(str(source_png_path))
        if a_chan is None:
            if not source_png_path.exists() or not HAS_PIL:
                return None
            try:
                with _PILImage.open(source_png_path) as im:
                    if "A" not in im.getbands():
                        return None
                    a_chan = np.array(im.getchannel("A"), dtype=np.uint8)
            except Exception as e:
                logger.warn(f"Failed reading alpha selfillum mask from {source_png_path}: {e}")
                return None
        try:
            h, w = int(a_chan.shape[0]), int(a_chan.shape[1])
            base_ue_name = sanitize_ue_name(clean_src_path, prefix="T_", max_length=50)
            out_file = self.output_dir / f"{base_ue_name}_selfillum_M.png"
            rgba = np.empty((h, w, 4), dtype=np.uint8)
            rgba[:, :, 0] = a_chan
            rgba[:, :, 1] = a_chan
            rgba[:, :, 2] = a_chan
            rgba[:, :, 3] = 255
            pylib_save_png(np.ascontiguousarray(rgba).tobytes(), w, h, 4, str(out_file))
            res = TextureConversionResult(
                source_path=clean_src_path,
                output_path=out_file,
                texture_type="mask",
                original_size=(w, h),
                final_size=(w, h),
                is_srgb=False,
                has_alpha=False,
            )
            self.converted_cache[cache_key] = res
            return res
        except Exception as e:
            logger.warn(f"Failed saving alpha selfillum mask from {source_png_path}: {e}")
            return None

    def composite_detail_texture(
        self,
        base_result: TextureConversionResult,
        detail_vtf_rel: str,
        detail_scale: float = 4.0,
        detail_blend_mode: int = 0,
        detail_blend_factor: float = 1.0,
    ) -> Optional[TextureConversionResult]:
        """Bake a Source $detail VTF texture onto an already-converted diffuse texture."""
        clean_det = detail_vtf_rel.strip().replace("\\", "/").lower().lstrip("/")
        if clean_det.endswith(".vmt"):
            clean_det = clean_det[:-4]
        if not clean_det.endswith(".vtf"):
            clean_det += ".vtf"
        if not clean_det.startswith("materials/"):
            clean_det = "materials/" + clean_det

        scale_int = max(1, int(round(float(detail_scale))))
        cache_key = (
            f"detail:{base_result.source_path}:{clean_det}:"
            f"s={scale_int}:m={int(detail_blend_mode)}:f={round(float(detail_blend_factor), 3)}"
        )
        if cache_key in self.converted_cache:
            return self.converted_cache[cache_key]

        file_buf = self.content_manager.find_file(TinyPath(clean_det))
        if not file_buf:
            return None

        try:
            det_data, dh, dw = vtf_load_texture(file_buf)
        except Exception as e:
            logger.warn(f"Failed decoding $detail VTF {clean_det}: {e}")
            return None

        if det_data is None or dw == 0 or dh == 0:
            return None

        det_arr = det_data.reshape(dh, dw, 4)
        if det_arr.dtype != np.uint8:
            det_pixels = np.clip(det_arr * 255.0, 0, 255).astype(np.uint8)
        else:
            det_pixels = det_arr

        if not base_result.output_path.exists() or not HAS_PIL:
            return None

        try:
            with _PILImage.open(base_result.output_path) as im:
                base_pixels = np.array(im.convert("RGBA"), dtype=np.uint8)
        except Exception as e:
            logger.warn(f"Failed reading base texture {base_result.output_path} for $detail composite: {e}")
            return None

        composited = apply_detail_composite(
            base_pixels,
            det_pixels,
            detail_scale=detail_scale,
            detail_blend_mode=detail_blend_mode,
            detail_blend_factor=detail_blend_factor,
        )

        # Preserve suffix while distinguishing composited variants cleanly within UEFN name limits
        stem = sanitize_ue_name(
            f"{base_result.output_path.stem[:-2]}_dt_{Path(clean_det).stem}_{scale_int}",
            prefix="",
            max_length=56,
        )
        out_file = self.output_dir / f"{stem}_D.png"
        bh, bw = int(composited.shape[0]), int(composited.shape[1])
        try:
            pylib_save_png(np.ascontiguousarray(composited).tobytes(), bw, bh, 4, str(out_file))
        except Exception as e:
            logger.warn(f"Failed saving $detail composited texture {out_file}: {e}")
            return None

        res = TextureConversionResult(
            source_path=f"{base_result.source_path}+{clean_det}",
            output_path=out_file,
            texture_type="diffuse",
            original_size=(bw, bh),
            final_size=(bw, bh),
            was_downscaled=base_result.was_downscaled,
            is_srgb=True,
            has_alpha=base_result.has_alpha,
            has_soft_alpha=base_result.has_soft_alpha,
        )
        self.converted_cache[cache_key] = res
        return res
