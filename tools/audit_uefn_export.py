"""
Offline audit of a UEFN export folder. Read-only, standard library only, no UEFN needed.

    python audit_uefn_export.py <path to Saved/UEFN_Export>
    python audit_uefn_export.py <path to Saved/UEFN_Export> --actor SM_world_chunk_0_n2
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from typing import Any

# Parameters the importer's master materials actually expose
EXPOSED_PARAMS = {
    "BaseColorTexture", "BaseColorTexture2", "NormalTexture",
    "BaseColorTint", "Roughness", "Specular", "Opacity",
}
MAX_UCX_SAFE_MESH_NAME = 56


def _skin(actor: dict[str, Any]) -> int:
    return int((actor.get("source_entity_data") or {}).get("skin", 0) or 0)


def audit(export_dir: Path) -> dict[str, Any]:
    manifest = json.loads((export_dir / "map_manifest.json").read_text(encoding="utf-8"))
    index = json.loads((export_dir / "Materials" / "materials_index.json").read_text(encoding="utf-8"))
    actors = manifest.get("actors", [])
    materials = index.get("materials", {})
    textures = index.get("textures", {})

    texture_files = {p.stem for p in (export_dir / "Textures").glob("*") if p.suffix.lower() in (".png", ".tga")}
    mesh_files = {p.name for p in (export_dir / "Meshes").glob("*.fbx")}

    no_base = sorted(
        f"{name}  [{spec.get('shader')}, {spec.get('master_material_name')}]"
        for name, spec in materials.items()
        if "BaseColorTexture" not in spec.get("textures", {})
    )
    missing_textures = sorted(
        f"{name}: {param} -> {stem}"
        for name, spec in materials.items()
        for param, stem in spec.get("textures", {}).items()
        if stem not in texture_files or stem not in textures
    )
    undefined_mis = sorted({
        mi for a in actors if a.get("asset_reference")
        for mi in a.get("material_overrides", []) if mi not in materials
    })
    mesh_refs = {a["asset_reference"] for a in actors if str(a.get("asset_reference") or "").endswith(".fbx")}
    long_names = sorted(
        r for r in mesh_refs if len(Path(r).stem) > MAX_UCX_SAFE_MESH_NAME and "_chunk_" not in r
    )
    skin0_meshes = {a.get("asset_reference") for a in actors if _skin(a) == 0}
    skinned = [a for a in actors if a.get("asset_reference") and _skin(a) != 0]
    skinned_by_position = sorted(
        a["actor_name"] for a in skinned
        if "material_slot_remap" not in a and a.get("asset_reference") not in skin0_meshes
    )
    empty = Counter(
        a.get("entity_class", "?") for a in actors
        if not a.get("asset_reference") and not a.get("is_gameplay_entity") and not a.get("audio_spec")
    )
    dropped = Counter(
        param
        for spec in materials.values()
        for group in ("textures", "scalars", "vectors")
        for param in spec.get(group, {})
        if param not in EXPOSED_PARAMS
    )

    return {
        "materials_without_base_texture": no_base,
        "missing_texture_files": missing_textures,
        "mesh_material_names_not_in_index": undefined_mis,
        "missing_fbx_files": sorted(mesh_refs - mesh_files),
        "mesh_names_too_long_for_collision": long_names,
        "skinned_actors_total": len(skinned),
        "skinned_actors_assigned_by_slot_position": skinned_by_position,
        "actors_with_no_geometry": dict(empty),
        "parameters_no_master_exposes": dict(dropped),
        "materials_per_master": dict(Counter(s.get("master_material_name") for s in materials.values())),
    }


def describe_actor(export_dir: Path, actor_name: str) -> list[str]:
    """List each material an actor uses with its master and base texture."""
    manifest = json.loads((export_dir / "map_manifest.json").read_text(encoding="utf-8"))
    index = json.loads((export_dir / "Materials" / "materials_index.json").read_text(encoding="utf-8"))
    for a in manifest.get("actors", []):
        if a.get("actor_name") == actor_name:
            lines = []
            for i, mi in enumerate(a.get("material_overrides", [])):
                spec = index.get("materials", {}).get(mi, {})
                lines.append(
                    f"{i:3d}  {mi}  |  {spec.get('master_material_name', 'NOT IN INDEX')}  |  "
                    f"{spec.get('textures', {}).get('BaseColorTexture', 'NO BASE TEXTURE')}"
                )
            return lines
    return [f"No actor named {actor_name} in the manifest."]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("export_dir", type=Path)
    parser.add_argument("--actor", help="Show the materials of one actor")
    args = parser.parse_args()

    if args.actor:
        print("\n".join(describe_actor(args.export_dir, args.actor)))
        return
    for key, value in audit(args.export_dir).items():
        if isinstance(value, list):
            print(f"\n{key}: {len(value)}")
            for item in value:
                print(f"  {item}")
        else:
            print(f"\n{key}: {value}")


if __name__ == "__main__":
    main()
