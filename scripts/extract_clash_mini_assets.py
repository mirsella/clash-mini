#!/usr/bin/env python3
"""Batch extraction and normalization for the Clash Mini APK workspace.

The APK is kept untouched under ``inputs`` and ``work/raw``.  This script
creates a resumable, browse-first tree under ``work/organized`` while keeping
the original relative asset names and recording failures instead of silently
discarding unsupported files.

The script intentionally uses hard links for source copies when possible.
That keeps provenance explicit without making another full 1.5 GB copy of the
APK's asset tree.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import logging
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Callable, Iterator


ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PACKAGE_ROOT = ROOT / "apps" / "clash-mini"
DEFAULT_CONVERTER_ROOT = Path.home() / "dev" / "Supercell-Flat-Converter"
DEFAULT_SC_TOOLS_ROOT = Path.home() / "dev" / "sc-tools"

KTX2_MAGIC = b"\xabKTX 20\xbb\r\n\x1a\n"
ASTC_MAGIC = b"\x13\xab\xa1\x5c"

# Vulkan ASTC formats.  The even values are sRGB variants; the Clash Mini
# APK currently contains 157 (4x4), 161 (5x5), and 165 (6x6).
VK_ASTC_FORMATS: dict[int, tuple[str, bool]] = {
    157: ("4x4", False),
    158: ("4x4", True),
    159: ("5x4", False),
    160: ("5x4", True),
    161: ("5x5", False),
    162: ("5x5", True),
    163: ("6x5", False),
    164: ("6x5", True),
    165: ("6x6", False),
    166: ("6x6", True),
    167: ("8x5", False),
    168: ("8x5", True),
    169: ("8x6", False),
    170: ("8x6", True),
    171: ("8x8", False),
    172: ("8x8", True),
    173: ("10x5", False),
    174: ("10x5", True),
    175: ("10x6", False),
    176: ("10x6", True),
    177: ("10x8", False),
    178: ("10x8", True),
    179: ("10x10", False),
    180: ("10x10", True),
    181: ("12x10", False),
    182: ("12x10", True),
    183: ("12x12", False),
    184: ("12x12", True),
}

URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)
RIG_SUFFIX_RE = re.compile(r"_rig(?:_lod\d+)?$", re.IGNORECASE)

# FLA2 occasionally emits temporary source-side PNG names instead of the
# final KTX asset URI.  These are exact conversion aliases observed in this
# APK, not a fuzzy basename fallback.  Keep them centralized so the report
# remains auditable and future APKs can add aliases deliberately.
KNOWN_TEXTURE_ALIASES = {
    "ele_elixirbar_matcap.png": "ele_elixirbar_mask.ktx",
    "prop_chest_4s_texture_mra.png": "prop_chest_4s_mra.ktx",
    "prop_chest_4s_texture_color.png": "prop_chest_4s_diff.ktx",
    "ele_glass_matcap.png": "matcap_glass.ktx",
    "matcap_chest.png": "prop_star_chest_lv3_matcap.ktx",
    "ele_controller_diff.png": "ele_battlebox_diff.ktx",
    "el_mask_texture_diff.png": "el_jumppad_texture_diff.ktx",
    "el_mask_texture_spec.png": "be_jumppad_texture_spec.ktx",
    "be_energy_spec.png": "be_energy_diff.ktx",
    "board_fish_ems.png": "board_fish_mask.ktx",
    "be_mirror_mra.png": "be_mirror_diff.ktx",
    "electrowizard_skin_shocker_diff01.png": "chr_electrowizard_skin_shocker_diff.ktx",
    "electrowizard_skin_shocker_spec.png": "chr_electrowizard_skin_shocker_spec.ktx",
    "chr_vampire_base.png": "hero_vampire_countess_diff.ktx",
    "be_jumppad_texture_ems.png": "be_jumppad_texture_spec.ktx",
    "env_board_zhuozi_colour.png": "board_fish_diff.ktx",
    "test_tornado_01.png": "tornado_alpha.ktx",
    "untitled.png": "white.ktx",
    "diffuse_lightmap.png": "skin_lightmap.ktx",
    "chr_lumberjack_texture_diff.png": "chr_lumberjack_diff.ktx",
    "chr_lumberjack_texture_spec.png": "chr_lumberjack_spec.ktx",
    "prop_buildingbase_diff.png": "prop_skin_base_diff.ktx",
    "prop_buildingbase_spec.png": "prop_skin_base_spec.ktx",
    "item_trainingcamp_deactivate_diff.ktx": "item_trainingcamp_deactivated_diff.ktx",
    "item_trainingcamp_deactivate_spec.ktx": "item_trainingcamp_deactivated_spec.ktx",
}


def ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def write_json(path: Path, value: Any) -> None:
    ensure_parent(path)
    path.write_text(
        json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
        encoding="utf-8",
    )


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def hardlink_or_copy(source: Path, destination: Path) -> None:
    ensure_parent(destination)
    if destination.exists():
        return
    try:
        os.link(source, destination)
    except OSError:
        shutil.copy2(source, destination)


def copy_tree(source_root: Path, destination_root: Path) -> int:
    count = 0
    for source in sorted(source_root.rglob("*")):
        if not source.is_file():
            continue
        hardlink_or_copy(source, destination_root / source.relative_to(source_root))
        count += 1
    return count


def hash_file(path: Path, algorithm: str = "sha256") -> str:
    digest = hashlib.new(algorithm)
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sanitize_json_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: sanitize_json_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [sanitize_json_value(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        return 0.0
    return value


def padded_json_bytes(value: dict) -> bytes:
    raw = json.dumps(
        sanitize_json_value(value),
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return raw + b" " * ((4 - len(raw) % 4) % 4)


def padded_bin_bytes(value: bytes) -> bytes:
    return value + b"\x00" * ((4 - len(value) % 4) % 4)


def write_standard_glb(path: Path, document: dict, binary: bytes) -> None:
    json_chunk = padded_json_bytes(document)
    bin_chunk = padded_bin_bytes(binary)
    total_length = 12 + 8 + len(json_chunk) + 8 + len(bin_chunk)
    ensure_parent(path)
    with path.open("wb") as handle:
        handle.write(struct.pack("<III", 0x46546C67, 2, total_length))
        handle.write(struct.pack("<II", len(json_chunk), 0x4E4F534A))
        handle.write(json_chunk)
        handle.write(struct.pack("<II", len(bin_chunk), 0x004E4942))
        handle.write(bin_chunk)


def build_astc_header(width: int, height: int, block: str) -> bytes:
    block_width, block_height = (int(part) for part in block.split("x", 1))
    header = bytearray(ASTC_MAGIC)
    header.extend(bytes((block_width, block_height, 1)))
    for value in (max(1, width), max(1, height), 1):
        header.extend(bytes((value & 0xFF, (value >> 8) & 0xFF, (value >> 16) & 0xFF)))
    return bytes(header)


def parse_ktx2_level0(data: bytes) -> dict[str, Any]:
    if len(data) < 80 or data[:12] != KTX2_MAGIC:
        raise ValueError("missing KTX2 header")

    (
        _magic,
        vk_format,
        type_size,
        width,
        height,
        depth,
        layer_count,
        face_count,
        level_count,
        supercompression,
        _dfd_offset,
        _dfd_length,
        _kvd_offset,
        _kvd_length,
        _sgd_offset,
        _sgd_length,
    ) = struct.unpack_from("<12s9I4I2Q", data, 0)

    if vk_format not in VK_ASTC_FORMATS:
        raise ValueError(f"unsupported Vulkan format {vk_format}")
    if type_size != 1:
        raise ValueError(f"unexpected typeSize={type_size}")
    if depth not in (0, 1):
        raise ValueError(f"unsupported pixelDepth={depth}")
    if layer_count not in (0, 1):
        raise ValueError(f"unsupported layerCount={layer_count}")
    if face_count != 1:
        raise ValueError(f"unsupported faceCount={face_count}")
    if level_count < 1:
        raise ValueError("KTX2 has no mip levels")
    if supercompression != 0:
        raise ValueError(f"unsupported supercompressionScheme={supercompression}")

    level_index_offset = 80
    level_index_end = level_index_offset + level_count * 24
    if len(data) < level_index_end:
        raise ValueError("truncated KTX2 level index")
    byte_offset, byte_length, uncompressed_length = struct.unpack_from(
        "<3Q", data, level_index_offset
    )
    byte_end = byte_offset + byte_length
    if byte_end > len(data):
        raise ValueError("truncated KTX2 level payload")
    if byte_length != uncompressed_length:
        raise ValueError(
            f"compressed level is unsupported ({byte_length} != {uncompressed_length})"
        )

    block, is_srgb = VK_ASTC_FORMATS[vk_format]
    return {
        "vk_format": vk_format,
        "block": block,
        "is_srgb": is_srgb,
        "width": width,
        "height": height,
        "effective_width": max(1, width),
        "effective_height": max(1, height),
        "level_count": level_count,
        "payload_offset": byte_offset,
        "payload_length": byte_length,
        "payload": data[byte_offset:byte_end],
    }


def decode_astc(
    astcenc: Path,
    parsed: dict[str, Any],
    destination: Path,
) -> None:
    ensure_parent(destination)
    with tempfile.TemporaryDirectory(prefix="clash_mini_astc_") as temporary:
        source = Path(temporary) / "texture.astc"
        source.write_bytes(
            build_astc_header(
                parsed["effective_width"],
                parsed["effective_height"],
                parsed["block"],
            )
            + parsed["payload"]
        )
        subprocess.run(
            [str(astcenc), "-dl", str(source), str(destination)],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )


def load_runtime(package_root: Path, converter_root: Path) -> dict[str, Any]:
    venv_root = package_root / "work" / ".venv"
    site_packages = sorted(venv_root.glob("lib/python*/site-packages"))
    if not site_packages:
        raise RuntimeError(f"missing extraction virtualenv site-packages: {venv_root}")
    for path in site_packages:
        sys.path.insert(0, str(path))

    sys.path.insert(0, str(ROOT / "scripts"))
    sys.path.insert(0, str(converter_root))
    from mb_sc_tools import decode_file as decode_supercell_file  # type: ignore
    from mb_sc_tools.astc import ensure_astcenc  # type: ignore
    from export_legacy_sc_projects import (  # type: ignore
        load_inspect_container,
        export_sc_relationships,
        parse_legacy_sc_payload,
    )

    inspect_container = load_inspect_container()
    from PIL import Image  # type: ignore
    import texture2ddecoder  # type: ignore
    from lib.glTF import glTF  # type: ignore
    from lib.odin import SupercellOdinGLTF  # type: ignore
    import lib.flatbuffer as flatbuffer  # type: ignore
    from merge_supercell_animation_glbs import (  # type: ignore
        merge_animation_with_rig,
        read_glb,
        write_glb,
    )

    # A few Clash Mini camera records contain the game-specific enum value 44
    # while the payload itself clearly identifies perspective/orthographic.
    # Decode that field as an integer and normalize it below rather than
    # letting one camera prevent the other 2,566 models from being extracted.
    camera_schema = flatbuffer.gltf_schema.get("cameras")
    if camera_schema:
        camera_schema[0]["type"] = int

    return {
        "decode_supercell_file": decode_supercell_file,
        "inspect_container": inspect_container,
        "export_sc_relationships": export_sc_relationships,
        "parse_legacy_sc_payload": parse_legacy_sc_payload,
        "ensure_astcenc": ensure_astcenc,
        "Image": Image,
        "texture2ddecoder": texture2ddecoder,
        "glTF": glTF,
        "SupercellOdinGLTF": SupercellOdinGLTF,
        "merge_animation_with_rig": merge_animation_with_rig,
        "read_glb": read_glb,
        "write_glb": write_glb,
    }


def resolve_astcenc(runtime: dict[str, Any], requested: Path | None) -> Path:
    path = runtime["ensure_astcenc"](str(requested) if requested else None)
    path = Path(path)
    if not path.is_file():
        raise RuntimeError(f"astcenc path is not a file: {path}")
    if not os.access(path, os.X_OK):
        raise RuntimeError(f"astcenc is not executable: {path}")
    return path


def copy_source_layout(assets_root: Path, organized_root: Path) -> dict[str, int]:
    counts = {
        "raw_assets": copy_tree(assets_root, organized_root / "raw_assets"),
        "models_original": 0,
        "textures_original": 0,
        "sc_original": 0,
        "soundbanks_original": 0,
        "metadata": 0,
        "images_original": 0,
    }

    for source in sorted((assets_root / "sc3d").glob("*.glb")):
        hardlink_or_copy(
            source,
            organized_root / "models" / "original" / source.name,
        )
        counts["models_original"] += 1

    for source in sorted(assets_root.rglob("*.ktx")):
        relative = source.relative_to(assets_root)
        hardlink_or_copy(
            source,
            organized_root / "textures" / "original" / relative,
        )
        counts["textures_original"] += 1

    for source in sorted(assets_root.rglob("*.sc")):
        relative = source.relative_to(assets_root)
        hardlink_or_copy(source, organized_root / "sc" / "original" / relative)
        counts["sc_original"] += 1

    for source in sorted(assets_root.rglob("*.bank")):
        relative = source.relative_to(assets_root)
        hardlink_or_copy(
            source,
            organized_root / "audio" / "soundbanks" / "original" / relative,
        )
        counts["soundbanks_original"] += 1

    for source in sorted(assets_root.rglob("*.meta")):
        relative = source.relative_to(assets_root)
        hardlink_or_copy(source, organized_root / "metadata" / relative)
        counts["metadata"] += 1

    for source in sorted(assets_root.rglob("*.png")):
        relative = source.relative_to(assets_root)
        hardlink_or_copy(source, organized_root / "images" / "original" / relative)
        counts["images_original"] += 1

    for prefix in ("animations", "fx", "prefabs", "ui", "shaders", "font", "titan"):
        source_root = assets_root / prefix
        if source_root.is_dir():
            counts[f"{prefix}_raw"] = copy_tree(
                source_root, organized_root / "content" / prefix
            )
    return counts


def decode_texture_batch(
    assets_root: Path,
    organized_root: Path,
    astcenc: Path,
    failures: list[dict[str, Any]],
    limit: int | None,
) -> tuple[dict[str, Any], dict[str, list[Path]]]:
    sources = sorted(assets_root.rglob("*.ktx"))
    if limit is not None and limit >= 0:
        sources = sources[:limit]

    png_root = organized_root / "textures" / "png"
    result: dict[str, Any] = {
        "found": len(sources),
        "decoded": 0,
        "failed": 0,
        "vk_formats": Counter(),
        "blocks": Counter(),
        "mip_levels": Counter(),
        "zero_dimension_sources": [],
        "outputs": [],
    }
    texture_index: dict[str, list[Path]] = defaultdict(list)

    def add_texture_index(key: str, path: Path) -> None:
        if path not in texture_index[key]:
            texture_index[key].append(path)

    for source in sorted(assets_root.rglob("*.png")):
        relative = source.relative_to(assets_root)
        destination = organized_root / "images" / "original" / relative
        add_texture_index(relative.as_posix(), destination)
        add_texture_index(relative.name, destination)
        add_texture_index(str(destination.relative_to(organized_root)), destination)
        add_texture_index(destination.name, destination)

    for source in sources:
        relative = source.relative_to(assets_root)
        destination = png_root / relative.parent / f"{relative.name}.png"
        try:
            parsed = parse_ktx2_level0(source.read_bytes())
            result["vk_formats"][str(parsed["vk_format"])] += 1
            result["blocks"][parsed["block"]] += 1
            result["mip_levels"][str(parsed["level_count"])] += 1
            if parsed["width"] == 0 or parsed["height"] == 0:
                result["zero_dimension_sources"].append(relative.as_posix())
            if not destination.is_file():
                decode_astc(astcenc, parsed, destination)
            result["decoded"] += 1
            add_texture_index(relative.as_posix(), destination)
            add_texture_index(str(destination.relative_to(organized_root)), destination)
            add_texture_index(destination.name, destination)
            if relative.parts and relative.parts[0] == "sc3d":
                add_texture_index(f"sc3d/{relative.name}", destination)
            add_texture_index(relative.name, destination)
            if relative.suffix == ".ktx":
                add_texture_index(
                    f"textures/png/{relative.as_posix()}.png", destination
                )
                add_texture_index(f"textures/png/{relative.as_posix()}", destination)
            # Some converted GLBs retain the original pre-KTX URI, e.g.
            # ``cloud_test.png`` for ``cloud_test.ktx``.  Add only the
            # mechanical extension alias; semantic guesses such as mapping a
            # missing ``*_matcap.png`` to an unrelated material are left
            # unresolved and reported for manual review.
            legacy_name = f"{relative.stem}.png"
            legacy_relative = relative.with_name(legacy_name).as_posix()
            add_texture_index(legacy_relative, destination)
            add_texture_index(legacy_name, destination)
            result["outputs"].append(
                {
                    "source": relative.as_posix(),
                    "output": str(destination.relative_to(organized_root)),
                    "width": parsed["width"],
                    "height": parsed["height"],
                    "effective_width": parsed["effective_width"],
                    "effective_height": parsed["effective_height"],
                    "vk_format": parsed["vk_format"],
                    "block": parsed["block"],
                    "srgb": parsed["is_srgb"],
                    "mip_levels": parsed["level_count"],
                }
            )
        except Exception as exc:  # noqa: BLE001
            result["failed"] += 1
            failures.append(
                {
                    "type": "ktx",
                    "path": relative.as_posix(),
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )

    result["vk_formats"] = dict(result["vk_formats"])
    result["blocks"] = dict(result["blocks"])
    result["mip_levels"] = dict(result["mip_levels"])
    write_json(organized_root / "textures" / "texture_inventory.json", result)
    return result, texture_index


def texture_for_uri(
    uri: str,
    texture_index: dict[str, list[Path]],
) -> tuple[Path | None, str]:
    clean = uri.split("#", 1)[0]
    # Converted GLBs sometimes contain an asset-relative path with a
    # ``sc3d/`` prefix but omit the original extension alias.  Normalize only
    # path syntax here; semantic basename guesses remain intentionally off.
    clean = os.path.normpath(clean).replace("\\", "/").lstrip("./")
    candidates = [clean]
    if clean.startswith("textures/png/"):
        candidates.append(clean.removeprefix("textures/png/"))
    if clean.startswith("images/original/"):
        candidates.append(clean.removeprefix("images/original/"))
    if clean.startswith("assets/"):
        candidates.append(clean.removeprefix("assets/"))
    for candidate in candidates:
        paths = texture_index.get(candidate)
        if paths:
            if len(paths) > 1:
                logging.warning("ambiguous texture URI %s; using %s", uri, paths[0])
            return paths[0], clean
        if candidate.endswith(".ktx.png"):
            paths = texture_index.get(candidate.removesuffix(".png"))
            if paths:
                if len(paths) > 1:
                    logging.warning("ambiguous texture URI %s; using %s", uri, paths[0])
                return paths[0], clean
    alias = KNOWN_TEXTURE_ALIASES.get(Path(clean).name)
    if alias:
        alias_candidates = [alias, f"sc3d/{alias}", f"textures/png/sc3d/{alias}"]
        for candidate in alias_candidates:
            paths = texture_index.get(candidate)
            if paths:
                logging.info("rewriting known FLA2 texture alias %s -> %s", uri, alias)
                if len(paths) > 1:
                    logging.warning(
                        "ambiguous texture alias %s; using %s", uri, paths[0]
                    )
                return paths[0], clean
    basename = Path(clean).name
    paths = texture_index.get(basename)
    if paths:
        if len(paths) > 1:
            logging.warning("ambiguous texture basename %s; skipping URI rewrite", uri)
            return None, clean
        return paths[0], clean
    return None, clean


def normalize_model_document(
    document: dict,
    destination: Path,
    organized_root: Path,
    texture_index: dict[str, list[Path]],
) -> dict[str, Any]:
    stats: dict[str, Any] = {
        "component_types_fixed": 0,
        "alpha_modes_fixed": 0,
        "unknown_alpha_modes": Counter(),
        "camera_types_fixed": 0,
        "unknown_camera_types": Counter(),
        "texture_uris_rewritten": 0,
        "unresolved_texture_uris": [],
        "asset_embedded_image_uris": [],
    }

    for accessor in document.get("accessors", []):
        component_type = accessor.get("componentType")
        if not isinstance(component_type, int):
            continue
        masked = component_type & 0xFFFF
        if masked != component_type:
            accessor["componentType"] = masked
            stats["component_types_fixed"] += 1

    for material in document.get("materials", []):
        alpha_mode = material.get("alphaMode")
        if isinstance(alpha_mode, int):
            raw_mode = alpha_mode
            mapped = {0: "OPAQUE", 1: "MASK", 2: "BLEND"}.get(raw_mode)
            if mapped is None:
                stats["unknown_alpha_modes"][str(raw_mode)] += 1
                extras = material.setdefault("extras", {})
                extras["supercellRawAlphaMode"] = raw_mode
                mapped = "OPAQUE"
            material["alphaMode"] = mapped
            stats["alpha_modes_fixed"] += 1

    for camera in document.get("cameras", []):
        camera_type = camera.get("type")
        if isinstance(camera_type, int):
            if camera.get("perspective") is not None:
                mapped = "perspective"
            elif camera.get("orthographic") is not None:
                mapped = "orthographic"
            else:
                mapped = {0: "orthographic", 1: "perspective"}.get(camera_type)
            if mapped is None:
                stats["unknown_camera_types"][str(camera_type)] += 1
                mapped = "perspective"
            camera.setdefault("extras", {})["supercellRawCameraType"] = camera_type
            camera["type"] = mapped
            stats["camera_types_fixed"] += 1

    for image in document.get("images", []):
        uri = image.get("uri")
        if not isinstance(uri, str) or not uri:
            continue
        target, clean_uri = texture_for_uri(uri, texture_index)
        if target is None:
            if clean_uri.endswith(".glb"):
                stats["asset_embedded_image_uris"].append(clean_uri)
                continue
            stats["unresolved_texture_uris"].append(clean_uri)
            continue
        image["uri"] = os.path.relpath(target, start=destination.parent)
        image["mimeType"] = "image/png"
        image.pop("bufferView", None)
        stats["texture_uris_rewritten"] += 1

    for key in (
        "unknown_alpha_modes",
        "unknown_camera_types",
    ):
        stats[key] = dict(stats[key])
    return stats


def decode_glb_batch(
    assets_root: Path,
    organized_root: Path,
    converter_root: Path,
    runtime: dict[str, Any],
    texture_index: dict[str, list[Path]],
    failures: list[dict[str, Any]],
    limit: int | None,
) -> dict[str, Any]:
    sources = sorted((assets_root / "sc3d").glob("*.glb"))
    if limit is not None and limit >= 0:
        sources = sources[:limit]
    decoded_root = organized_root / "models" / "decoded"
    result: dict[str, Any] = {
        "found": len(sources),
        "decoded": 0,
        "failed": 0,
        "with_animations": 0,
        "with_meshes": 0,
        "with_materials": 0,
        "component_types_fixed": 0,
        "alpha_modes_fixed": 0,
        "camera_types_fixed": 0,
        "texture_uris_rewritten": 0,
        "unresolved_texture_uris": Counter(),
        "asset_embedded_image_uris": Counter(),
        "unknown_alpha_modes": Counter(),
    }

    for source in sources:
        relative = source.relative_to(assets_root / "sc3d")
        destination = decoded_root / relative
        try:
            gltf = runtime["glTF"]()
            gltf.read(source.read_bytes())
            for chunk in gltf.chunks:
                chunk.deserialize_json()
            converted = runtime["SupercellOdinGLTF"](gltf).process()
            document = converted.get_chunk("JSON").data
            if not isinstance(document, dict):
                raise ValueError("decoded JSON chunk is not an object")
            binary_chunk = next(
                (
                    chunk
                    for chunk in converted.chunks
                    if chunk.name in {"BIN", "BIN\x00"}
                ),
                None,
            )
            if binary_chunk is None:
                raise ValueError("converted GLB has no BIN chunk")
            binary = binary_chunk.data
            if not isinstance(binary, bytes):
                raise ValueError("decoded BIN chunk is not bytes")
            stats = normalize_model_document(
                document, destination, organized_root, texture_index
            )
            write_standard_glb(destination, document, binary)
            result["decoded"] += 1
            result["with_animations"] += bool(document.get("animations"))
            result["with_meshes"] += bool(document.get("meshes"))
            result["with_materials"] += bool(document.get("materials"))
            for key in (
                "component_types_fixed",
                "alpha_modes_fixed",
                "camera_types_fixed",
                "texture_uris_rewritten",
            ):
                result[key] += stats[key]
            for uri in stats["unresolved_texture_uris"]:
                result["unresolved_texture_uris"][uri] += 1
            for uri in stats["asset_embedded_image_uris"]:
                result["asset_embedded_image_uris"][uri] += 1
            for mode, count in stats["unknown_alpha_modes"].items():
                result["unknown_alpha_modes"][mode] += count
        except Exception as exc:  # noqa: BLE001
            result["failed"] += 1
            failures.append(
                {
                    "type": "glb",
                    "path": relative.as_posix(),
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )

    result["unresolved_texture_uris"] = dict(
        result["unresolved_texture_uris"].most_common()
    )
    result["asset_embedded_image_uris"] = dict(
        result["asset_embedded_image_uris"].most_common()
    )
    result["unknown_alpha_modes"] = dict(result["unknown_alpha_modes"])
    return result


def _iter_json_documents(root: Path) -> Iterator[tuple[Path, Any]]:
    """Yield JSON documents with their source path, preserving parse failures."""

    for path in sorted(root.rglob("*.json")):
        try:
            yield path, read_json(path)
        except Exception as exc:  # noqa: BLE001
            logging.warning("unable to decode JSON content %s: %s", path, exc)


def _reference_parts(value: Any) -> tuple[str | None, str | None]:
    if not isinstance(value, str):
        return None, None
    path, _, uuid = value.partition("|")
    return path.strip() or None, uuid.strip() or None


def read_glb_document(path: Path) -> tuple[dict[str, Any], bytes]:
    """Read the JSON and BIN chunks from a standard GLB without extra tools."""

    data = path.read_bytes()
    if len(data) < 12:
        raise ValueError("GLB header is truncated")
    magic, version, total_length = struct.unpack_from("<4sII", data, 0)
    if magic != b"glTF" or version != 2 or total_length > len(data):
        raise ValueError("invalid GLB header")
    offset = 12
    document: dict[str, Any] | None = None
    binary = b""
    while offset + 8 <= total_length:
        chunk_length, chunk_type = struct.unpack_from("<II", data, offset)
        chunk_start = offset + 8
        chunk_end = chunk_start + chunk_length
        if chunk_end > total_length:
            raise ValueError("GLB chunk exceeds declared length")
        chunk = data[chunk_start:chunk_end]
        if chunk_type == 0x4E4F534A:
            value = json.loads(chunk.rstrip(b" \t\r\n\x00").decode("utf-8"))
            if not isinstance(value, dict):
                raise ValueError("GLB JSON chunk is not an object")
            document = value
        elif chunk_type == 0x004E4942:
            binary = chunk
        offset = chunk_end
    if document is None:
        raise ValueError("GLB has no JSON chunk")
    return document, binary


def build_content_graph_reports(
    assets_root: Path,
    organized_root: Path,
) -> dict[str, Any]:
    """Inventory JSON content graphs and glTF shader/material references.

    Values are reported as source-backed references.  No relationship is
    promoted to a gameplay semantic unless the source explicitly names it.
    """

    graph_root = organized_root / "content_graphs"
    records: list[dict[str, Any]] = []
    relationships: list[dict[str, Any]] = []
    graph_stats: dict[str, dict[str, int]] = {}

    def walk(value: Any, path: str, source: Path) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                if isinstance(child, str):
                    target_path, target_uuid = _reference_parts(child)
                    is_named_ref = "/" in child or key in {
                        "Animation",
                        "Effect",
                        "Sound",
                        "Texture",
                        "movieclip",
                        "resource_mc",
                        "base",
                        "lastKnownPath",
                        "m_mesh",
                        "m_meshLOD1",
                        "m_meshLOD2",
                        "m_animation",
                    }
                    if is_named_ref:
                        relationships.append(
                            {
                                "relationship_id": f"{source.relative_to(assets_root).as_posix()}:{path}.{key}",
                                "relationship_kind": key,
                                "source_path": source.relative_to(
                                    assets_root
                                ).as_posix(),
                                "source_json_pointer": f"{path}/{key}",
                                "target_path": target_path,
                                "target_uuid": target_uuid,
                                "raw_value": child,
                                "provenance": "raw APK JSON content",
                            }
                        )
                walk(child, f"{path}/{key}", source)
        elif isinstance(value, list):
            for index, child in enumerate(value):
                walk(child, f"{path}/{index}", source)

    for category in ("fx", "animations", "ui", "prefabs", "texture_graph"):
        category_root = assets_root / category
        if not category_root.is_dir():
            continue
        category_stats = {"files": 0, "references": 0}
        for source, document in _iter_json_documents(category_root):
            category_stats["files"] += 1
            before = len(relationships)
            walk(document, "", source)
            category_stats["references"] += len(relationships) - before
        graph_stats[category] = category_stats

    # FLA2 conversion output has explicit SC_shader extensions.  Preserve all
    # parameters verbatim while adding source/target IDs for referential checks.
    glb_shader_records: list[dict[str, Any]] = []
    for source in sorted((organized_root / "models" / "decoded").glob("*.glb")):
        try:
            document, _binary = read_glb_document(source)
        except Exception as exc:  # noqa: BLE001
            logging.warning("unable to inspect normalized GLB %s: %s", source, exc)
            continue
        for index, material in enumerate(document.get("materials", [])):
            extension = material.get("extensions", {}).get("SC_shader")
            if not isinstance(extension, dict):
                continue
            glb_shader_records.append(
                {
                    "record_id": f"{source.name}:material:{index}",
                    "source_model": str(source.relative_to(organized_root)),
                    "material_index": index,
                    "shader": extension.get("shader"),
                    "shader_name": extension.get("name"),
                    "blend_mode": extension.get("blendMode"),
                    "constants": extension.get("constants", []),
                    "variables": extension.get("variables", {}),
                    "provenance": "normalized FLA2 GLB SC_shader extension",
                }
            )

    # JSONL keeps this report bounded even though the source graph contains
    # thousands of references across the 7k FX assets.
    graph_root.mkdir(parents=True, exist_ok=True)
    with (graph_root / "relationships.jsonl").open("w", encoding="utf-8") as handle:
        for index, relationship in enumerate(relationships):
            handle.write(
                json.dumps({"index": index, **relationship}, ensure_ascii=False) + "\n"
            )
    with (graph_root / "glb_shader_materials.jsonl").open(
        "w", encoding="utf-8"
    ) as handle:
        for index, record in enumerate(glb_shader_records):
            handle.write(
                json.dumps({"index": index, **record}, ensure_ascii=False) + "\n"
            )
    result = {
        "schema_version": 1,
        "categories": graph_stats,
        "relationship_count": len(relationships),
        "glb_shader_material_count": len(glb_shader_records),
        "relationship_file": str(
            (graph_root / "relationships.jsonl").relative_to(organized_root)
        ),
        "shader_material_file": str(
            (graph_root / "glb_shader_materials.jsonl").relative_to(organized_root)
        ),
        "provenance": "Raw APK FX/animation/UI/prefab/texture_graph JSON and normalized FLA2 GLB documents; descriptions are source-backed only.",
    }
    write_json(organized_root / "reports" / "content_graphs.json", result)
    return result


def build_sc_audit_report(
    assets_root: Path,
    organized_root: Path,
    inspect_container: Callable[[bytes], tuple[dict[str, Any], bytes]],
    parse_payload: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    """Reproduce raw SC counts and compare them with every exported manifest."""

    rows: list[dict[str, Any]] = []

    def project_export_counts(project_root: Path, project_name: str) -> dict[str, int]:
        manifest_path = project_root / "manifest.json"
        if manifest_path.is_file():
            manifest = read_json(manifest_path)
            if isinstance(manifest, dict) and isinstance(manifest.get("counts"), dict):
                return {
                    str(key): int(value)
                    for key, value in manifest["counts"].items()
                    if isinstance(value, int)
                }
        counts: dict[str, int] = {}
        directory_names = {
            "textures": "textures",
            "shapes": "shapes",
            "text_fields": "text_fields",
            "movie_clips": "movie_clips",
            "timelines": "timelines",
            "movie_clip_modifiers": "movie_clip_modifiers",
            "tag38s": "tag38s",
            "tag42s": "tag42s",
            "color_transformations": "color_transformations",
        }
        for kind, directory_name in directory_names.items():
            directory = project_root / directory_name
            if directory.is_dir():
                counts[kind] = len(list(directory.glob("*.conf")))
        matrix_file = project_root / f"{project_name}_matrices.conf"
        if matrix_file.is_file():
            try:
                value = read_json(matrix_file)
                counts["matrices"] = len(value) if isinstance(value, list) else 0
            except Exception as exc:  # noqa: BLE001
                logging.warning(
                    "unable to inspect SC matrix export %s: %s", matrix_file, exc
                )
                counts["matrices"] = 0
        return counts

    for source in sorted((assets_root / "sc").glob("*.sc")):
        if source.name.endswith("_tex.sc"):
            continue
        texture = source.with_name(f"{source.stem}_tex.sc")
        if not texture.is_file():
            continue
        container, payload = inspect_container(source.read_bytes())
        parsed = parse_payload(
            payload,
            source.name,
            retain_records=False,
        )
        project_root = organized_root / "sc" / "projects" / source.stem
        manifest_path = project_root / "manifest.json"
        manifest = read_json(manifest_path) if manifest_path.is_file() else {}
        raw_counts = {
            str(key): int(value)
            for key, value in parsed.get("counts", {}).items()
            if isinstance(value, int)
        }
        exported_counts = project_export_counts(project_root, source.stem)
        exact = {
            key: raw_counts.get(key, 0) == exported_counts.get(key, 0)
            for key in raw_counts
        }
        rows.append(
            {
                "source": source.name,
                "source_bytes": source.stat().st_size,
                "container": container,
                "header": parsed["header"],
                "raw_tag_counts": parsed["tag_counts"],
                "raw_decoded_counts": raw_counts,
                "exported_counts": exported_counts,
                "count_exact": exact,
                "all_exported_once": all(exact.values()),
                "header_count_mismatches": parsed["header_count_mismatches"],
                "total_count_differences": parsed["total_count_differences"],
                "counts": parsed["counts"],
                "resource_blocks": parsed["resource_blocks"],
                "unknown_tags": parsed["unknown_tags"],
                "blocker": (
                    "legacy header scope is first resource block; tag 42 delimiters retained"
                    if parsed["total_count_differences"]
                    else None
                ),
            }
        )
    result = {
        "schema_version": 1,
        "projects": rows,
        "project_count": len(rows),
        "mismatch_project_count": sum(not row["all_exported_once"] for row in rows),
        "irreducible_blockers": [
            {
                "scope": "effects.sc/ui.sc matrix and color header totals",
                "reason": "Header values describe the first resource block; tag 42 marks later blocks and frame_data indices do not carry a block ID.",
                "handling": "Export every tag exactly once with block/index provenance; unresolved cross-block references retain candidate IDs and are marked index_scope_undocumented.",
            }
        ],
    }
    write_json(organized_root / "reports" / "sc_raw_audit.json", result)
    return result


def animation_rig_base(path: Path) -> str:
    return RIG_SUFFIX_RE.sub("", path.stem)


def merge_animation_batch(
    organized_root: Path,
    runtime: dict[str, Any],
    failures: list[dict[str, Any]],
) -> dict[str, Any]:
    decoded_root = organized_root / "models" / "decoded"
    merged_root = organized_root / "models" / "merged"
    standalone_root = organized_root / "models" / "standalone"
    standalone_root.mkdir(parents=True, exist_ok=True)
    files = sorted(decoded_root.glob("*.glb"))
    rigs = [
        path
        for path in files
        if path.stem.endswith("_rig") or re.search(r"_rig_lod\d+$", path.stem)
    ]
    result: dict[str, Any] = {
        "animation_files": 0,
        "merged": 0,
        "no_rig": 0,
        "no_tracks": 0,
        "failed": 0,
        "standalone": 0,
        "standalone_outputs": [],
        "failures": [],
    }

    for animation_path in files:
        if animation_path in rigs:
            continue
        try:
            animation = runtime["read_glb"](animation_path)
        except Exception as exc:  # noqa: BLE001
            failures.append(
                {
                    "type": "merge_read",
                    "path": animation_path.name,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            result["failed"] += 1
            continue
        if not animation.json_obj.get("animations"):
            continue
        result["animation_files"] += 1

        animation_stem = animation_path.stem
        candidates = [
            rig
            for rig in rigs
            if animation_stem == animation_rig_base(rig)
            or animation_stem.startswith(animation_rig_base(rig) + "_")
            or (
                animation_stem.startswith("battlebox_elixir_")
                and rig.stem == "battlebox_elixir_rig"
            )
        ]
        candidates.sort(
            key=lambda path: (
                len(animation_rig_base(path)),
                1 if "_lod" not in path.stem else 0,
            ),
            reverse=True,
        )
        if not candidates:
            result["no_rig"] += 1
            standalone = standalone_root / animation_path.name
            if not standalone.exists():
                try:
                    standalone.hardlink_to(animation_path)
                except OSError:
                    shutil.copy2(animation_path, standalone)
            result["standalone"] += 1
            result["standalone_outputs"].append(
                {
                    "source": animation_path.name,
                    "output": str(standalone.relative_to(organized_root)),
                    "reason": "no_matching_rig",
                }
            )
            continue

        merged = None
        last_error = ""
        for rig_path in candidates:
            try:
                rig = runtime["read_glb"](rig_path)
                merged = runtime["merge_animation_with_rig"](rig, animation)
                break
            except Exception as exc:  # noqa: BLE001
                last_error = f"{type(exc).__name__}: {exc}"
        if merged is None:
            result["failed"] += 1
            standalone = standalone_root / animation_path.name
            if not standalone.exists():
                try:
                    standalone.hardlink_to(animation_path)
                except OSError:
                    shutil.copy2(animation_path, standalone)
            result["standalone"] += 1
            result["standalone_outputs"].append(
                {
                    "source": animation_path.name,
                    "output": str(standalone.relative_to(organized_root)),
                    "reason": "merge_validation_error",
                }
            )
            failure = {
                "type": "merge",
                "path": animation_path.name,
                "error": last_error or "no compatible rig",
            }
            failures.append(failure)
            result["failures"].append(failure)
            continue

        output = merged_root / f"{animation_path.stem}.merged.glb"
        runtime["write_glb"](output, merged["json"], merged["bin"])
        result["merged"] += 1

    write_json(organized_root / "models" / "merge_report.json", result)
    return result


def decode_sc_batch(
    assets_root: Path,
    organized_root: Path,
    runtime: dict[str, Any],
    astcenc: Path,
    failures: list[dict[str, Any]],
    limit: int | None,
) -> dict[str, Any]:
    sources = sorted((assets_root / "sc").glob("*.sc"))
    if limit is not None and limit >= 0:
        sources = sources[:limit]
    decoded_root = organized_root / "sc" / "decoded"
    result: dict[str, Any] = {
        "found": len(sources),
        "decoded": 0,
        "failed": 0,
        "texture_files": 0,
        "decoded_pngs": 0,
        "outputs": [],
    }

    for source in sources:
        relative = source.relative_to(assets_root / "sc")
        destination = decoded_root / source.stem
        data_json = destination / "data.json"
        try:
            if not data_json.is_file():
                if destination.exists():
                    shutil.rmtree(destination)
                destination.mkdir(parents=True, exist_ok=True)
                runtime["decode_supercell_file"](
                    source,
                    destination,
                    astcenc=str(astcenc),
                    source_backup_name="original.sc",
                )
            elif not (destination / "original.sc").is_file():
                runtime["decode_supercell_file"](
                    source,
                    destination,
                    astcenc=str(astcenc),
                    source_backup_name="original.sc",
                )
            # The legacy v4 LZMA wrapper used by a few early files is valid
            # but was not recognised by older mb_sc_tools manifests.  Refresh
            # stale metadata even when the decoded workspace already exists.
            info, _ = runtime["inspect_container"](source.read_bytes())
            current_info = read_json(data_json).get("container", {})
            if info.get("payload_compression") != current_info.get(
                "payload_compression"
            ):
                logging.warning(
                    "refreshing stale SC metadata for %s (%s -> %s)",
                    source.name,
                    current_info.get("payload_compression"),
                    info.get("payload_compression"),
                )
                runtime["decode_supercell_file"](
                    source,
                    destination,
                    astcenc=str(astcenc),
                    source_backup_name="original.sc",
                )
            # Keep the canonical original as a hard link to the extracted APK
            # rather than retaining a second full-size copy.
            backup = destination / "original.sc"
            if backup.is_file():
                backup.unlink()
            hardlink_or_copy(source, backup)
            info = read_json(data_json)
            png_count = sum(1 for path in destination.glob("*.png"))
            texture_count = len(info.get("textures", []))
            result["decoded"] += 1
            result["texture_files"] += int(texture_count > 0)
            result["decoded_pngs"] += png_count
            result["outputs"].append(
                {
                    "source": relative.as_posix(),
                    "output": str(destination.relative_to(organized_root)),
                    "container": info.get("container", {}),
                    "textures": texture_count,
                    "pngs": png_count,
                }
            )
        except Exception as exc:  # noqa: BLE001
            result["failed"] += 1
            failures.append(
                {
                    "type": "sc",
                    "path": relative.as_posix(),
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )

    write_json(organized_root / "sc" / "sc_inventory.json", result)
    return result


def build_sc_projects(
    assets_root: Path,
    organized_root: Path,
    sc_tools_root: Path,
    runtime: dict[str, Any],
    failures: list[dict[str, Any]],
    max_source_bytes: int,
    max_texture_bytes: int,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "considered": 0,
        "built": 0,
        "compact_built": 0,
        "skipped_large": 0,
        "failed": 0,
        "outputs": [],
    }
    if not sc_tools_root.is_dir():
        result["error"] = f"missing sc-tools checkout: {sc_tools_root}"
        return result

    node_script = (
        "import { unpack, buildPngShapes } from './lib/index.mjs'; "
        "const [src, out] = process.argv.slice(1); "
        "await unpack(src, out, { flattenShapes: true }); "
        "await buildPngShapes(out);"
    )
    project_root = organized_root / "sc" / "projects"
    for source in sorted((assets_root / "sc").glob("*.sc")):
        if source.name.endswith("_tex.sc"):
            continue
        texture = source.with_name(f"{source.stem}_tex.sc")
        if not texture.is_file():
            continue
        result["considered"] += 1
        destination = project_root / source.stem
        marker = destination / f"{source.stem}.conf"
        compact = (
            source.stat().st_size > max_source_bytes
            or texture.stat().st_size > max_texture_bytes
        )
        manifest: dict[str, Any] | None = None
        relationship_stats: dict[str, Any] | None = None
        if compact:
            marker = destination / "manifest.json"
        if not marker.is_file():
            try:
                if destination.exists():
                    shutil.rmtree(destination)
                if compact:
                    from export_legacy_sc_projects import (  # type: ignore
                        export_compact_project,
                    )

                    manifest = export_compact_project(
                        source,
                        texture,
                        destination,
                        runtime["inspect_container"],
                        organized_root / "sc" / "decoded" / f"{source.stem}_tex",
                    )
                    relationship_manifest = destination / "relationships_manifest.json"
                    if not relationship_manifest.is_file():
                        raise RuntimeError(
                            f"compact SC exporter omitted relationship manifest for {source.name}"
                        )
                    relationship_stats = read_json(relationship_manifest)
                else:
                    subprocess.run(
                        [
                            "node",
                            "--input-type=module",
                            "-e",
                            node_script,
                            str(source),
                            str(destination),
                        ],
                        cwd=sc_tools_root,
                        check=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                    )
                    relationship_stats = runtime["export_sc_relationships"](
                        source,
                        destination,
                        runtime["inspect_container"],
                        write_source_records=False,
                    )
            except Exception as exc:  # noqa: BLE001
                result["failed"] += 1
                failures.append(
                    {
                        "type": "sc_project",
                        "path": source.name,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
                continue
        elif compact:
            try:
                # Refresh both old compact exports and their relationship
                # tables.  This also makes reruns self-healing when a prior
                # run stopped after writing only the human-facing project.
                relationship_stats = runtime["export_sc_relationships"](
                    source,
                    destination,
                    runtime["inspect_container"],
                    write_source_records=True,
                )
                loaded_manifest = read_json(destination / "manifest.json")
                if not isinstance(loaded_manifest, dict):
                    raise ValueError("compact SC manifest is not an object")
                manifest = loaded_manifest
                if relationship_stats is None:
                    raise RuntimeError("SC relationship export produced no statistics")
                manifest.update(
                    {
                        "schema_version": relationship_stats["schema_version"],
                        "record_files": relationship_stats["record_files"],
                        "source_record_files": relationship_stats[
                            "source_record_files"
                        ],
                        "derived_record_files": relationship_stats[
                            "derived_record_files"
                        ],
                        "relationship_files": relationship_stats["relationship_files"],
                        "relationship_count": relationship_stats["relationship_count"],
                        "timeline_counts": relationship_stats["timeline_counts"],
                        "counts": relationship_stats["counts"],
                        "header_count_mismatches": relationship_stats[
                            "header_count_mismatches"
                        ],
                        "total_count_differences": relationship_stats[
                            "total_count_differences"
                        ],
                        "resource_blocks": relationship_stats["resource_blocks"],
                        "header_count_scope": relationship_stats["header_count_scope"],
                    }
                )
                write_json(destination / "manifest.json", manifest)
                write_json(destination / f"{source.stem}.conf", manifest)
            except Exception as exc:  # noqa: BLE001
                logging.warning(
                    "compact SC manifest is unreadable for %s: %s", source.name, exc
                )
                result["failed"] += 1
                failures.append(
                    {
                        "type": "sc_project",
                        "path": source.name,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
                continue
        elif relationship_stats is None:
            try:
                relationship_stats = runtime["export_sc_relationships"](
                    source,
                    destination,
                    runtime["inspect_container"],
                    write_source_records=False,
                )
            except Exception as exc:  # noqa: BLE001
                result["failed"] += 1
                failures.append(
                    {
                        "type": "sc_relationships",
                        "path": source.name,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
                continue
        result["built"] += 1
        if compact:
            result["compact_built"] += 1
        result["outputs"].append(
            {
                "source": source.name,
                "texture_source": texture.name,
                "output": str(destination.relative_to(organized_root)),
                "mode": "compact" if compact else "sc-tools",
                "png_shapes": sum(1 for path in destination.rglob("*.png")),
                **(
                    {
                        "counts": manifest["counts"],
                        "header_count_mismatches": manifest["header_count_mismatches"],
                        "total_count_differences": manifest.get(
                            "total_count_differences", {}
                        ),
                        "resource_blocks": manifest.get("resource_blocks", []),
                        "relationship_count": manifest.get("relationship_count", 0),
                        "timeline_counts": manifest.get("timeline_counts", {}),
                        "unknown_tags": manifest["unknown_tags"],
                    }
                    if compact and manifest is not None
                    else {}
                ),
                **(
                    {
                        "relationships": {
                            "files": relationship_stats["relationship_files"],
                            "count": relationship_stats["relationship_count"],
                            "timeline_counts": relationship_stats["timeline_counts"],
                            "frame_data_errors": relationship_stats[
                                "frame_data_errors"
                            ],
                        }
                    }
                    if relationship_stats is not None
                    else {}
                ),
            }
        )
    write_json(organized_root / "sc" / "projects_report.json", result)
    return result


KNOWN_CSV_TYPES = {
    "String",
    "string",
    "int",
    "Int",
    "boolean",
    "Boolean",
    "long",
    "float",
    "Float",
}


def csv_has_type_row(type_row: list[str]) -> bool:
    """Identify the optional decoded CSV type/shape row without guessing data."""

    if not type_row:
        return False
    if any(value in KNOWN_CSV_TYPES for value in type_row):
        return True
    # Tilemap tables use ``x`` markers instead of a scalar type name.  This is
    # a source-format marker, not a semantic type inference.
    nonempty = [value for value in type_row if value != ""]
    return bool(nonempty) and all(value.lower() == "x" for value in nonempty)


def csv_layout(rows: list[list[str]]) -> dict[str, Any]:
    """Describe header, marker, and type rows in the decoded CSV dialect."""

    if not rows:
        return {
            "header_row": None,
            "type_row": None,
            "type_values": [],
            "preamble_rows": [],
            "data_start_row": 0,
            "section_marker_rows": [],
        }
    type_row_index: int | None = None
    preamble_rows: list[int] = []
    if (
        len(rows) > 2
        and csv_has_type_row(rows[2])
        and [value for value in rows[1] if value != ""]
        and all(value.lower() == "x" for value in rows[1] if value != "")
    ):
        # Tilemap CSVs expose an x-shaped layout row before the declared
        # scalar type row.  Retain that row as source schema metadata.
        type_row_index = 2
        preamble_rows.append(1)
    elif len(rows) > 1 and csv_has_type_row(rows[1]):
        type_row_index = 1
    data_start = (type_row_index + 1) if type_row_index is not None else 1
    section_marker_rows = [
        index
        for index, row in enumerate(rows[data_start:], data_start)
        if row and row[0] and all(value == "" for value in row[1:])
    ]
    return {
        "header_row": 0,
        "type_row": type_row_index,
        "type_values": rows[type_row_index] if type_row_index is not None else [],
        "preamble_rows": preamble_rows,
        "data_start_row": data_start,
        "section_marker_rows": section_marker_rows,
    }


def decode_csv_directories(
    assets_root: Path,
    organized_root: Path,
    sc_extract: Path,
    failures: list[dict[str, Any]],
) -> dict[str, Any]:
    source_files = sorted(assets_root.rglob("*.csv"))
    output_root = organized_root / "data" / "csv_decoded"
    result: dict[str, Any] = {
        "found": len(source_files),
        "decoded": 0,
        "failed": 0,
        "tables": [],
    }
    if not sc_extract.is_file():
        result["error"] = f"missing sc-extract binary: {sc_extract}"
        result["failed"] = len(source_files)
        for source in source_files:
            failures.append(
                {
                    "type": "csv",
                    "path": str(source.relative_to(assets_root)),
                    "error": result["error"],
                }
            )
        return result

    source_dirs = sorted({source.parent for source in source_files})
    with tempfile.TemporaryDirectory(prefix="clash_mini_csv_") as temporary:
        temporary_root = Path(temporary)
        for directory_index, source_dir in enumerate(source_dirs):
            output_dir = temporary_root / str(directory_index)
            try:
                subprocess.run(
                    [
                        str(sc_extract),
                        "--parallelize",
                        str(source_dir),
                        "--out",
                        str(output_dir),
                    ],
                    check=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                )
            except Exception as exc:  # noqa: BLE001
                for source in sorted(source_dir.glob("*.csv")):
                    result["failed"] += 1
                    failures.append(
                        {
                            "type": "csv",
                            "path": str(source.relative_to(assets_root)),
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                    )
                continue

            decoded_dir = output_dir / "extracts"
            for source in sorted(source_dir.glob("*.csv")):
                decoded = decoded_dir / source.name
                relative = source.relative_to(assets_root)
                destination = output_root / relative
                if not decoded.is_file():
                    result["failed"] += 1
                    failures.append(
                        {
                            "type": "csv",
                            "path": relative.as_posix(),
                            "error": "sc-extract completed without an output file",
                        }
                    )
                    continue
                hardlink_or_copy(decoded, destination)
                metadata = inspect_csv(destination)
                metadata.update(
                    {
                        "source": relative.as_posix(),
                        "decoded": str(destination.relative_to(organized_root)),
                        "source_bytes": source.stat().st_size,
                        "decoded_bytes": destination.stat().st_size,
                        "source_sha256": hash_file(source),
                        "decoded_sha256": hash_file(destination),
                    }
                )
                metadata["schema_provenance"] = {
                    "source": str(source.relative_to(assets_root)),
                    "description": "Headers and optional type/layout rows copied from decoded CSV; field meanings are not inferred.",
                    "source_backed": True,
                }
                result["decoded"] += 1
                result["tables"].append(metadata)

    result["tables"].sort(key=lambda item: item["source"])
    write_json(organized_root / "data" / "csv_inventory.json", result)
    return result


def inspect_csv(path: Path) -> dict[str, Any]:
    raw = path.read_bytes()
    text = raw.decode("utf-8-sig", errors="replace")
    rows = list(csv.reader(io.StringIO(text)))
    layout = csv_layout(rows)
    headers = rows[0] if rows else []
    type_row = layout["type_values"]
    has_type_row = layout["type_row"] is not None
    data_start = layout["data_start_row"]
    widths = Counter(len(row) for row in rows[data_start:])
    return {
        "headers": headers,
        "types": type_row if has_type_row else [],
        "has_type_row": has_type_row,
        "schema_row": type_row,
        "schema_row_index": layout["type_row"],
        "preamble_rows": [rows[index] for index in layout["preamble_rows"]],
        "section_marker_rows": [
            {"row_index": index, "cells": rows[index]}
            for index in layout["section_marker_rows"]
        ],
        "data_start_row": data_start,
        "rows": max(0, len(rows) - data_start),
        "row_widths": dict(sorted(widths.items())),
        "column_count": len(headers),
        "encoding": "utf-8-replacement" if "�" in text else "utf-8",
    }


def convert_cell(value: str, kind: str) -> Any:
    if value == "":
        return None
    normalized_kind = kind.lower()
    if normalized_kind == "boolean":
        upper = value.upper()
        if upper == "TRUE":
            return True
        if upper == "FALSE":
            return False
    if normalized_kind in {"int", "long"}:
        try:
            return int(value)
        except ValueError:
            return value
    if normalized_kind == "float":
        try:
            return float(value)
        except ValueError:
            return value
    return value


def load_typed_csv(path: Path) -> tuple[list[str], list[str], list[dict[str, Any]]]:
    text = path.read_text(encoding="utf-8", errors="replace")
    rows = list(csv.reader(io.StringIO(text)))
    if not rows:
        return [], [], []
    layout = csv_layout(rows)
    headers = rows[0]
    type_row = layout["type_values"]
    has_type_row = layout["type_row"] is not None
    data_start = layout["data_start_row"]
    section_markers = set(layout["section_marker_rows"])
    types = [
        type_row[index] if index < len(type_row) else "String"
        for index in range(len(headers))
    ]
    record_keys: list[str] = []
    seen_keys: Counter[str] = Counter()
    for index, header in enumerate(headers):
        base = header or f"_column_{index}"
        seen_keys[base] += 1
        record_keys.append(
            base if seen_keys[base] == 1 else f"{base}__{seen_keys[base] - 1}"
        )
    records = []
    for row_index, row in enumerate(rows[data_start:], data_start):
        if row_index in section_markers:
            continue
        padded = row + [""] * max(0, len(headers) - len(row))
        record = {
            record_keys[index]: convert_cell(padded[index], types[index])
            for index in range(len(headers))
        }
        if any(value not in (None, "") for value in record.values()):
            records.append(record)
    return headers, types, records


def build_gameplay_exports(organized_root: Path) -> dict[str, Any]:
    csv_root = organized_root / "data" / "csv_decoded"
    output_root = organized_root / "gameplay"
    table_index: dict[str, Any] = {}
    tables: dict[str, tuple[list[str], list[str], list[dict[str, Any]]]] = {}
    for path in sorted(csv_root.rglob("*.csv")):
        headers, types, records = load_typed_csv(path)
        relative = path.relative_to(csv_root).as_posix()
        key = relative.removesuffix(".csv")
        tables[key] = (headers, types, records)
        table_index[key] = {
            "path": str(path.relative_to(organized_root)),
            "fields": len(headers),
            "rows": len(records),
        }

    schema_documentation: dict[str, Any] = {}
    key_candidates: dict[str, list[tuple[str, list[Any]]]] = {}
    for key, (headers, types, records) in tables.items():
        candidate_columns = [
            name
            for name in headers
            if name in {"Name", "TID", "ID", "NameTID"} or name.endswith("ID")
        ] or (headers[:1] if headers else [])
        key_candidates[key] = []
        fields: list[dict[str, Any]] = []
        for index, name in enumerate(headers):
            values = [
                row.get(name) for row in records if row.get(name) not in (None, "")
            ]
            distinct: list[Any] = []
            seen_values: set[str] = set()
            for value in values:
                encoded = json.dumps(value, ensure_ascii=False, sort_keys=True)
                if encoded in seen_values:
                    continue
                seen_values.add(encoded)
                distinct.append(value)
            candidate_key = name in candidate_columns
            field = {
                "index": index,
                "name": name,
                "declared_type": types[index] if index < len(types) else None,
                "description": "Source column name/type only; semantic meaning is undocumented in the extracted CSV.",
                "description_status": "source_backed_schema_only",
                "primary_key_candidate": candidate_key,
                "foreign_key_candidate": (
                    name.endswith("TID")
                    or name.endswith("ID")
                    or name.endswith("Name")
                    or name in {"Character", "Hero", "Mini", "Prefab", "Model"}
                ),
                "non_null_values": len(values),
                "null_or_empty_values": len(records) - len(values),
                "distinct_non_null_values": len(distinct),
                "observed_values": distinct[:32],
                "observed_values_truncated": len(distinct) > 32,
                "value_set_status": "observed_values_not_semantically_interpreted",
                "formula_status": "no_formula_inferred",
                "settings_candidate": any(
                    token in key.lower()
                    for token in ("global", "config", "economy", "rule", "settings")
                ),
            }
            fields.append(field)
            if candidate_key:
                key_candidates[key].append((name, values))
        schema_documentation[key] = {
            "table": key,
            "path": table_index[key]["path"],
            "columns": fields,
            "rows": len(records),
            "provenance": "decoded CSV table headers and declared type row",
            "formula_documentation": {
                "formulas": [],
                "status": "No formulas inferred from values or column names.",
            },
            "settings_documentation": {
                "status": "Settings candidates are name-based flags only; runtime semantics are not asserted.",
                "source_backed": True,
            },
        }
    write_json(output_root / "schema_documentation.json", schema_documentation)

    value_index: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for table_name, candidates in key_candidates.items():
        for column_name, values in candidates:
            for value in set(values):
                encoded = json.dumps(value, ensure_ascii=False, sort_keys=True)
                value_index[encoded].append((table_name, column_name))
    graph_edges: list[dict[str, Any]] = []
    for source_table, (headers, _types, records) in tables.items():
        target_hits: dict[tuple[str, str, str], set[str]] = defaultdict(set)
        for source_column in headers:
            if not (
                source_column.endswith("TID")
                or source_column.endswith("ID")
                or source_column.endswith("Name")
                or source_column in {"Character", "Hero", "Mini", "Prefab", "Model"}
            ):
                continue
            values = {
                json.dumps(row.get(source_column), ensure_ascii=False, sort_keys=True)
                for row in records
                if row.get(source_column) not in (None, "")
            }
            for encoded in values:
                for target_table, target_column in value_index.get(encoded, []):
                    if target_table != source_table:
                        target_hits[(target_table, target_column, source_column)].add(
                            encoded
                        )
        for (target_table, target_column, source_column), overlaps in sorted(
            target_hits.items()
        ):
            graph_edges.append(
                {
                    "source_table": source_table,
                    "source_column": source_column,
                    "target_table": target_table,
                    "target_column": target_column,
                    "relationship_kind": "observed_value_overlap_candidate",
                    "overlap_count": len(overlaps),
                    "overlap_samples": [
                        json.loads(value) for value in sorted(overlaps)[:16]
                    ],
                    "foreign_key_status": "candidate_not_proven",
                    "provenance": "decoded CSV value overlap and column-name candidate rule",
                }
            )
    write_json(
        output_root / "relationship_graph.json",
        {
            "schema_version": 1,
            "nodes": [
                {
                    "table": key,
                    "path": table_index[key]["path"],
                    "rows": table_index[key]["rows"],
                    "columns": table_index[key]["fields"],
                }
                for key in sorted(tables)
            ],
            "edges": graph_edges,
            "edge_status": "Observed overlaps are candidates only; no undocumented semantics are asserted.",
            "provenance": "decoded CSV tables",
        },
    )

    def table(name: str) -> list[dict[str, Any]]:
        return tables.get(name, ([], [], []))[2]

    characters = [row for row in table("csv_logic/characters") if row.get("Name")]
    heroes = [
        row
        for row in table("csv_logic/characters_heroes")
        if row.get("Name") and row.get("IsHeroUnit") is True
    ]
    skins = [row for row in table("csv_logic/skin_confs") if row.get("Name")]
    buffs = [row for row in table("csv_logic/character_buffs") if row.get("Name")]
    projectiles = [row for row in table("csv_logic/projectiles") if row.get("Name")]

    skin_by_character: dict[str, list[str]] = defaultdict(list)
    for skin in skins:
        character = skin.get("Character")
        if character:
            skin_by_character[str(character)].append(str(skin["Name"]))
    character_relations = []
    for character in characters + heroes:
        name = character.get("Name")
        if not name:
            continue
        character_relations.append(
            {
                "name": name,
                "default_skin": character.get("DefaultSkin"),
                "skins": skin_by_character.get(str(name), []),
                "attack_ability": character.get("AttackAbility"),
                "attack_ability_2": character.get("AttackAbility2"),
                "startup_ability": character.get("StartupAbility"),
                "ability_1": character.get("Ability1"),
                "death_ability": character.get("DeathAbility"),
                "character_tag": character.get("CharacterTag"),
                "skill_type": character.get("SkillType"),
            }
        )

    # Preserve every decoded table as a normalized, typed JSONL/JSON export.
    # The curated aliases below remain useful for consumers, but no gameplay
    # category is silently omitted just because it lacks a hand-written model.
    normalized_root = output_root / "normalized_tables"
    for key, (_headers, _types, records) in tables.items():
        safe_name = key.replace("/", "__")
        write_json(normalized_root / f"{safe_name}.json", records)

    exports = {
        "characters": characters,
        "heroes": heroes,
        "skins": skins,
        "character_buffs": buffs,
        "projectiles": projectiles,
        "character_relations": character_relations,
        "table_index": table_index,
    }
    for name, value in exports.items():
        write_json(output_root / f"{name}.json", value)
    write_json(
        output_root / "summary.json",
        {
            "characters": len(characters),
            "heroes": len(heroes),
            "skins": len(skins),
            "character_buffs": len(buffs),
            "projectiles": len(projectiles),
            "decoded_tables": len(table_index),
            "normalized_tables": len(tables),
            "schema_documentation_tables": len(schema_documentation),
        },
    )
    return {
        "decoded_tables": len(table_index),
        "characters": len(characters),
        "heroes": len(heroes),
        "skins": len(skins),
        "character_buffs": len(buffs),
        "projectiles": len(projectiles),
        "normalized_tables": len(tables),
    }


def build_normalized_checksums(organized_root: Path) -> dict[str, Any]:
    """Checksum generated documentation/graph outputs for reproducibility."""

    roots = [
        organized_root / "gameplay",
        organized_root / "content_graphs",
        organized_root / "reports",
    ]
    excluded = {
        organized_root / "reports" / "checksums.json",
        organized_root / "reports" / "report.json",
        organized_root / "reports" / "report.txt",
        organized_root / "reports" / "failures.json",
    }
    entries: list[dict[str, Any]] = []
    for root in roots:
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            if not path.is_file() or path in excluded:
                continue
            digest = hashlib.sha256()
            with path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
            entries.append(
                {
                    "path": str(path.relative_to(organized_root)),
                    "bytes": path.stat().st_size,
                    "sha256": digest.hexdigest(),
                }
            )
    result = {
        "schema_version": 1,
        "scope": "generated gameplay/content graph/report documentation outputs",
        "files": entries,
        "file_count": len(entries),
        "provenance": "generated after extraction; excludes self-referential report/checksum files",
    }
    write_json(organized_root / "reports" / "checksums.json", result)
    return result


def validate_fingerprint(
    assets_root: Path,
    fingerprint_path: Path,
    inventory_path: Path,
) -> dict[str, Any]:
    fingerprint = read_json(fingerprint_path)
    entries = fingerprint.get("files", [])
    missing: list[str] = []
    mismatches: list[dict[str, str]] = []
    checksums: list[dict[str, Any]] = []
    for entry in entries:
        relative = Path(entry["file"])
        source = assets_root / relative
        if not source.is_file():
            missing.append(relative.as_posix())
            continue
        digest = hash_file(source, "sha1")
        checksums.append(
            {
                "path": relative.as_posix(),
                "size": source.stat().st_size,
                "sha1": digest,
            }
        )
        if digest != entry.get("sha"):
            mismatches.append(
                {
                    "path": relative.as_posix(),
                    "expected": str(entry.get("sha")),
                    "actual": digest,
                }
            )
    actual = {
        path.relative_to(assets_root).as_posix()
        for path in assets_root.rglob("*")
        if path.is_file()
    }
    listed = {entry["file"] for entry in entries}
    result = {
        "fingerprint_version": fingerprint.get("version"),
        "fingerprint_sha": fingerprint.get("sha"),
        "listed": len(entries),
        "checked": len(checksums),
        "missing": missing,
        "mismatches": mismatches,
        "auxiliary_unlisted_files": sorted(actual - listed),
        "valid": not missing and not mismatches,
    }
    ensure_parent(inventory_path)
    with inventory_path.open("w", encoding="utf-8") as handle:
        for item in checksums:
            handle.write(json.dumps(item, ensure_ascii=False) + "\n")
    return result


def classify_apk_files(
    assets_root: Path,
    fingerprint_result: dict[str, Any],
    organized_root: Path,
) -> dict[str, Any]:
    """Classify the 117 fingerprint-external files without calling them missing.

    The fingerprint is an asset-content manifest, not an APK completeness
    manifest.  Auxiliary files are therefore reported separately and retained
    as packaging/bootstrap/engine/system content when their path proves that
    role.  Unknown files remain ``unclassified_auxiliary`` rather than being
    assigned undocumented semantics.
    """

    auxiliary = fingerprint_result.get("auxiliary_unlisted_files", [])
    categories: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for relative_name in auxiliary:
        relative = Path(relative_name)
        suffix = relative.suffix.lower()
        parts = relative.parts
        if relative_name == "fingerprint.json":
            category = "fingerprint_metadata"
            rationale = "Fingerprint manifest is self-referential metadata."
        elif (
            relative_name
            in {
                "audience_network.dex",
                "defaultEnglish.strings",
                "features_config.json",
                "nogfeeedmpgd.dat",
                "rv_binddatas.xml",
                "ia_js_load_monitor.txt",
                "ia_mraid_bridge.txt",
            }
            or parts[0] in {"dexopt", "helpshift"}
            or relative.name.startswith(("dt-", "omid-", "fyb_", "vpaid_"))
            or relative.name.startswith("sentry-")
        ):
            category = "packaging_bootstrap_expected"
            rationale = "APK bootstrap, ad/analytics, support, profiling, or runtime configuration path."
        elif parts[0] == "shaders":
            category = "engine_system_content"
            rationale = (
                "Engine/system shader path outside gameplay asset fingerprint scope."
            )
        elif parts[0] == "titan":
            category = "engine_system_content"
            rationale = (
                "Engine/system font path outside gameplay asset fingerprint scope."
            )
        else:
            category = "unclassified_auxiliary"
            rationale = (
                "Present in extracted APK but role is not source-proven by path alone."
            )
        source = assets_root / relative
        categories[category].append(
            {
                "path": relative_name,
                "bytes": source.stat().st_size if source.is_file() else None,
                "suffix": suffix or "<none>",
                "rationale": rationale,
                "provenance": "APK extraction path; not listed in fingerprint.json",
            }
        )
    result = {
        "schema_version": 1,
        "fingerprint_listed_files": fingerprint_result.get("listed", 0),
        "fingerprint_external_files": len(auxiliary),
        "categories": {
            key: {
                "count": len(value),
                "files": sorted(value, key=lambda item: item["path"]),
            }
            for key, value in sorted(categories.items())
        },
        "interpretation": "Fingerprint coverage is asset-content coverage only; external APK files are not omissions unless separately proven absent from the APK extraction.",
    }
    write_json(organized_root / "reports" / "apk_auxiliary_classification.json", result)
    return result


def scan_endpoints(package_root: Path, assets_root: Path) -> dict[str, Any]:
    roots = [package_root / "work" / "code", assets_root]
    binary_suffixes = {
        ".apk",
        ".bank",
        ".bin",
        ".dex",
        ".glb",
        ".ktx",
        ".mp4",
        ".ogg",
        ".png",
        ".sc",
        ".so",
        ".ttf",
        ".woff",
    }
    occurrences: dict[str, list[str]] = defaultdict(list)
    for root in roots:
        if not root.is_dir():
            continue
        for path in root.rglob("*"):
            if (
                not path.is_file()
                or path.suffix.lower() in binary_suffixes
                or path.stat().st_size > 20 * 1024 * 1024
            ):
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for url in URL_RE.findall(text):
                cleaned = url.rstrip(".,);]}>\x00")
                if "\x00" in cleaned or cleaned.count("://") != 1:
                    logging.debug("skipping malformed static URL candidate: %r", url)
                    continue
                relative = str(path.relative_to(package_root))
                if relative not in occurrences[cleaned]:
                    occurrences[cleaned].append(relative)
    return {
        "urls": [
            {"url": url, "sources": sources}
            for url, sources in sorted(occurrences.items())
        ],
        "note": "Static strings only; runtime game service endpoints were not observed in this APK scan.",
    }


def build_runtime_contract_report(
    package_root: Path, organized_root: Path
) -> dict[str, Any]:
    """Normalize existing endpoint/archive evidence without making calls."""

    work_root = package_root / "work"
    candidates_path = work_root / "inventories" / "endpoint_candidates.json"
    status_path = work_root / "inventories" / "endpoint_status.json"
    findings_path = work_root / "archive" / "findings.json"
    candidates = read_json(candidates_path) if candidates_path.is_file() else {}
    status = read_json(status_path) if status_path.is_file() else {}
    archive = read_json(findings_path) if findings_path.is_file() else {}
    candidate_rows = candidates.get("candidates", [])
    status_by_url = {
        row.get("url"): row
        for row in status.get("results", [])
        if isinstance(row, dict) and row.get("url")
    }
    contracts: list[dict[str, Any]] = []
    for candidate in candidate_rows:
        if not isinstance(candidate, dict):
            continue
        url = candidate.get("url")
        if not url:
            continue
        probe = status_by_url.get(url, {})
        category = "unclassified"
        if "deep_link_scheme" in candidate.get("categories", []):
            category = "app_deep_link_scheme"
        elif "deep_link_web_host" in candidate.get("categories", []):
            category = "historical_or_manifest_link_service"
        elif "historical_link_service" in candidate.get("categories", []):
            category = "historical_link_service_resource"
        elif "supercell_id_or_analytics" in candidate.get("categories", []):
            category = "shared_supercell_id_or_analytics"
        elif "unconfirmed_game_host_guess" in candidate.get("categories", []):
            category = "unconfirmed_game_host_guess"
        contracts.append(
            {
                "url": url,
                "contract_class": category,
                "confidence": candidate.get("confidence"),
                "method_evidence": candidate.get("method"),
                "sources": candidate.get("sources", []),
                "notes": candidate.get("notes", []),
                "safe_probe_policy": candidate.get("safe_probe", False),
                "observed_probe": {
                    key: value
                    for key, value in probe.items()
                    if key
                    in {
                        "status",
                        "http_status",
                        "content_type",
                        "bytes_sampled",
                        "error",
                        "body_sha256_sample",
                    }
                },
                "semantic_status": "source-backed endpoint evidence only; no gameplay contract inferred",
            }
        )
    result = {
        "schema_version": 1,
        "probe_policy": status.get("probe_policy"),
        "contracts": contracts,
        "archive_behavior": archive.get("historical_link_service_behavior", {}),
        "archive_assetlinks": archive.get("assetlinks", {}),
        "archive_negative_findings": archive.get("negative_findings", []),
        "archive_provenance": archive.get("provenance_files", []),
        "limitations": [
            "No authenticated calls, mutations, websocket sessions, or runtime traffic capture were performed.",
            "Static APK strings, manifest declarations, GET probe results, and archived public resources are kept as separate evidence classes.",
            "A hostname convention guess is not promoted to a game server endpoint.",
        ],
        "source_files": [
            str(path.relative_to(package_root))
            for path in (candidates_path, status_path, findings_path)
            if path.is_file()
        ],
    }
    write_json(organized_root / "reports" / "runtime_contracts.json", result)
    return result


def build_texture_alias_report() -> dict[str, str]:
    return dict(sorted(KNOWN_TEXTURE_ALIASES.items()))


def inventory_soundbanks(assets_root: Path) -> dict[str, Any]:
    files = []
    signatures = Counter()
    for path in sorted(assets_root.rglob("*.bank")):
        header = path.read_bytes()[:16]
        signature = header[:4].decode("ascii", errors="replace")
        detail = header[8:16].decode("ascii", errors="replace")
        signatures[f"{signature} {detail}".strip()] += 1
        files.append(
            {
                "path": str(path.relative_to(assets_root)),
                "bytes": path.stat().st_size,
                "header_hex": header.hex(),
                "format_hint": f"{signature} {detail}".strip(),
            }
        )
    return {"count": len(files), "signatures": dict(signatures), "files": files}


def extract_audio_soundbanks(
    assets_root: Path,
    organized_root: Path,
    failures: list[dict[str, Any]],
) -> dict[str, Any]:
    """Extract embedded FSB5 samples when the optional audio dependency exists."""

    from extract_fmod_soundbanks import extract_soundbanks  # type: ignore

    result = extract_soundbanks(
        assets_root / "soundbanks",
        organized_root / "audio" / "extracted",
        organized_root / "reports" / "audio_outputs.json",
    )
    failures.extend(
        {"type": "audio", **failure} for failure in result.get("failures", [])
    )
    return result


def write_report(
    package_root: Path,
    organized_root: Path,
    report: dict[str, Any],
) -> None:
    write_json(organized_root / "reports" / "report.json", report)
    lines = [
        "Clash Mini APK extraction report",
        "================================",
        "",
        f"Package root: {package_root}",
        f"Organized root: {organized_root}",
        f"APK: {report['source']['apk']}",
        f"APK SHA-256: {report['source']['apk_sha256']}",
        "",
        "Counts",
        "------",
    ]
    for key, value in report["sections"].items():
        lines.append(f"{key}: {json.dumps(value, sort_keys=True)}")
    lines.extend(
        [
            "",
            "Fingerprint",
            "-----------",
            json.dumps(report["fingerprint"], indent=2, sort_keys=True),
            "",
            "Known blockers / interpretation notes",
            "--------------------------------------",
            "- Raw soundbanks are preserved. Embedded FSB5 Vorbis samples are exported as Ogg files when audio extraction is enabled.",
            "- KTX2 files are preserved; PNGs decode the level-0 ASTC payload.",
            "- Unknown Supercell alpha enum values are preserved in material extras and normalized to OPAQUE for glTF validity.",
            "- Known FLA2 conversion texture aliases are rewritten using the explicit alias table in the report; no fuzzy basename matching is used.",
            "- Large SC projects are exported as compact JSONL manifests when the JavaScript project exporter would exceed its memory budget.",
            "- Legacy SC headers describe the first matrix/colour resource block; tag 42 records delimit additional blocks. Total tag counts and per-record provenance are reported separately.",
            "- SC timeline, frame, layer, event, shape-texture, and text-font relationships are exported as bounded JSONL tables with source project/object IDs.",
            "- CSV gameplay exports retain every decoded table under gameplay/normalized_tables; field semantics are source-backed schema labels, not inferred facts.",
            "- Fingerprint-external APK files are classified separately as packaging/bootstrap, engine/system, or unclassified auxiliary content; they are not treated as missing fingerprint assets.",
            "- FX, animation, UI, prefab, texture-graph, and normalized GLB shader/material references are exported in content_graphs/ with raw provenance.",
            "- Static URL scanning does not establish runtime game endpoints.",
            "- Runtime contracts are evidence-labeled from the existing APK scan, manifest, archive, and safe GET status files; no unsafe or authenticated calls were made.",
            "",
            "Failures",
            "--------",
        ]
    )
    sc_audit = report.get("sc_raw_audit", {})
    if sc_audit:
        lines.extend(
            [
                "",
                "SC raw-vs-export audit",
                "----------------------",
                f"projects audited: {sc_audit.get('project_count', 0)}",
                f"projects with export count mismatch: {sc_audit.get('mismatch_project_count', 0)}",
            ]
        )
        for blocker in sc_audit.get("irreducible_blockers", []):
            lines.append(f"blocker: {blocker.get('scope')} :: {blocker.get('reason')}")
    for failure in report["failures"][:250]:
        lines.append(
            f"{failure.get('type')}: {failure.get('path')} :: {failure.get('error')}"
        )
    if len(report["failures"]) > 250:
        lines.append(f"... {len(report['failures']) - 250} additional failures")
    ensure_parent(organized_root / "reports" / "report.txt")
    (organized_root / "reports" / "report.txt").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )
    write_json(organized_root / "reports" / "failures.json", report["failures"])


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package-root", type=Path, default=DEFAULT_PACKAGE_ROOT)
    parser.add_argument("--converter-root", type=Path, default=DEFAULT_CONVERTER_ROOT)
    parser.add_argument("--sc-tools-root", type=Path, default=DEFAULT_SC_TOOLS_ROOT)
    parser.add_argument("--sc-extract", type=Path)
    parser.add_argument("--astcenc", type=Path)
    parser.add_argument("--limit-ktx", type=int)
    parser.add_argument("--limit-glb", type=int)
    parser.add_argument("--limit-sc", type=int)
    parser.add_argument("--clean", action="store_true")
    parser.add_argument(
        "--skip-sc-projects",
        action="store_true",
        help="Do not invoke the optional JavaScript SC project exporter.",
    )
    parser.add_argument(
        "--sc-project-max-source-bytes",
        type=int,
        default=100_000,
    )
    parser.add_argument(
        "--sc-project-max-texture-bytes",
        type=int,
        default=300_000,
    )
    parser.add_argument("--verbose", action="store_true")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s: %(message)s",
    )
    package_root = args.package_root.resolve()
    work_root = package_root / "work"
    assets_root = work_root / "raw" / "apk" / "assets"
    organized_root = work_root / "organized"
    if not assets_root.is_dir():
        raise SystemExit(f"missing extracted APK assets root: {assets_root}")
    if args.clean and organized_root.exists():
        shutil.rmtree(organized_root)
    organized_root.mkdir(parents=True, exist_ok=True)

    runtime = load_runtime(package_root, args.converter_root.resolve())
    astcenc = resolve_astcenc(runtime, args.astcenc.resolve() if args.astcenc else None)
    sc_extract = (
        args.sc_extract.resolve()
        if args.sc_extract
        else work_root / "tools" / "sc-extract"
    )

    failures: list[dict[str, Any]] = []
    source_layout = copy_source_layout(assets_root, organized_root)
    texture_result, texture_index = decode_texture_batch(
        assets_root,
        organized_root,
        astcenc,
        failures,
        args.limit_ktx,
    )
    glb_result = decode_glb_batch(
        assets_root,
        organized_root,
        args.converter_root.resolve(),
        runtime,
        texture_index,
        failures,
        args.limit_glb,
    )
    merge_result = merge_animation_batch(organized_root, runtime, failures)
    sc_result = decode_sc_batch(
        assets_root,
        organized_root,
        runtime,
        astcenc,
        failures,
        args.limit_sc,
    )
    if args.skip_sc_projects:
        sc_projects = {"skipped": True}
    else:
        sc_projects = build_sc_projects(
            assets_root,
            organized_root,
            args.sc_tools_root.resolve(),
            runtime,
            failures,
            args.sc_project_max_source_bytes,
            args.sc_project_max_texture_bytes,
        )
    csv_result = decode_csv_directories(
        assets_root,
        organized_root,
        sc_extract,
        failures,
    )
    gameplay_result = build_gameplay_exports(organized_root)
    content_graph_result = build_content_graph_reports(assets_root, organized_root)
    sc_audit_result = build_sc_audit_report(
        assets_root,
        organized_root,
        runtime["inspect_container"],
        runtime["parse_legacy_sc_payload"],
    )

    fingerprint_path = assets_root / "fingerprint.json"
    fingerprint_result = validate_fingerprint(
        assets_root,
        fingerprint_path,
        work_root / "inventories" / "clash_mini_asset_checksums.jsonl",
    )
    auxiliary_result = classify_apk_files(
        assets_root,
        fingerprint_result,
        organized_root,
    )
    endpoint_result = scan_endpoints(package_root, assets_root)
    runtime_contract_result = build_runtime_contract_report(
        package_root, organized_root
    )
    soundbank_result = inventory_soundbanks(assets_root)
    audio_result = extract_audio_soundbanks(assets_root, organized_root, failures)
    write_json(organized_root / "reports" / "endpoints.json", endpoint_result)
    write_json(organized_root / "reports" / "soundbanks.json", soundbank_result)

    apk = next((package_root / "inputs" / "packages").glob("*.apk"), None)
    if apk is None:
        raise RuntimeError("could not locate source APK under inputs/packages")
    archive_summary_path = work_root / "inventories" / "archive_summary.json"
    archive_summary = (
        read_json(archive_summary_path) if archive_summary_path.is_file() else {}
    )
    source = {
        "apk": str(apk),
        "apk_sha256": hash_file(apk),
        "apk_bytes": apk.stat().st_size,
        "archive_summary": archive_summary,
        "fingerprint_file": str(fingerprint_path),
    }
    report = {
        "schema_version": 1,
        "source": source,
        "organized_root": str(organized_root),
        "sections": {
            "source_layout": source_layout,
            "textures": {
                key: value
                for key, value in texture_result.items()
                if key not in {"outputs"}
            },
            "models": glb_result,
            "texture_aliases": build_texture_alias_report(),
            "merged_animations": merge_result,
            "sc": {key: value for key, value in sc_result.items() if key != "outputs"},
            "sc_projects": {
                key: value for key, value in sc_projects.items() if key != "outputs"
            },
            "csv": {key: value for key, value in csv_result.items() if key != "tables"},
            "gameplay": gameplay_result,
            "content_graphs": content_graph_result,
            "sc_raw_audit": {
                key: value
                for key, value in sc_audit_result.items()
                if key != "projects"
            },
            "apk_auxiliary": {
                key: value
                for key, value in auxiliary_result.items()
                if key != "categories"
            },
            "soundbanks": {
                "count": soundbank_result["count"],
                "signatures": soundbank_result["signatures"],
            },
            "audio": {
                key: value
                for key, value in audio_result.items()
                if key not in {"outputs", "failures"}
            },
            "endpoints": {"url_count": len(endpoint_result["urls"])},
            "runtime_contracts": {
                "contract_count": len(runtime_contract_result["contracts"]),
                "source_files": runtime_contract_result["source_files"],
            },
        },
        "fingerprint": fingerprint_result,
        "apk_auxiliary_classification": auxiliary_result,
        "sc_raw_audit": sc_audit_result,
        "runtime_contracts": runtime_contract_result,
        "failures": failures,
    }
    write_json(organized_root / "reports" / "texture_outputs.json", texture_result)
    write_json(organized_root / "reports" / "sc_outputs.json", sc_result)
    write_json(organized_root / "reports" / "sc_projects_outputs.json", sc_projects)
    write_json(organized_root / "reports" / "csv_tables.json", csv_result)
    checksums_result = build_normalized_checksums(organized_root)
    report["sections"]["checksums"] = {
        "file_count": checksums_result["file_count"],
        "scope": checksums_result["scope"],
    }
    write_report(package_root, organized_root, report)

    print(f"organized root: {organized_root}")
    print(f"textures: {texture_result['decoded']} / {texture_result['found']}")
    print(f"models: {glb_result['decoded']} / {glb_result['found']}")
    print(
        f"merged animations: {merge_result['merged']} / {merge_result['animation_files']}"
    )
    print(f"SC files: {sc_result['decoded']} / {sc_result['found']}")
    print(f"CSV tables: {csv_result['decoded']} / {csv_result['found']}")
    print(f"failures: {len(failures)}")
    return 0 if not failures else 2


if __name__ == "__main__":
    raise SystemExit(main())
