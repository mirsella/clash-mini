#!/usr/bin/env python3
"""Export large legacy Supercell SC files without materialising huge tag objects.

The JavaScript ``sc-tools`` project importer is useful for small files, but it
keeps every matrix, colour transform, and movie-clip frame in a large object
graph.  A few Clash Mini files contain hundreds of thousands of those records
and exhaust the JavaScript/WASM heap before producing any output.

This exporter deliberately writes a compact, line-oriented project manifest.
It keeps the complete decoded structural records while avoiding one file per
record and avoiding the large pixel arrays used by the interactive importer.
External texture PNGs are hard-linked from the normal SC decoder workspace.
"""

from __future__ import annotations

import json
import lzma
import logging
import os
import shutil
import struct
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Iterator


LOG = logging.getLogger(__name__)

# The legacy header stores the count for the first resource block.  Large
# Clash Mini files append additional matrix/colour blocks separated by tag 42;
# treating the 16-bit header values as file-wide totals was the source of the
# misleading effects/ui count mismatch in the first exporter.
EXPORT_SCHEMA_VERSION = 2


def load_inspect_container() -> Callable[[bytes], tuple[dict[str, Any], bytes]]:
    """Load the shared SC inspector with Clash Mini's v4 LZMA signature fix.

    The Python package predates a legacy v4 variant whose payload starts with
    the five-byte LZMA-alone header ``5d 00 00 04 00``.  Its detector accepts
    other LZMA headers but not this valid variant, so it incorrectly exposes
    compressed bytes as the SC payload.  Patch the package detector once at
    runtime; the decompressor is patched for the header's embedded size.
    """

    import mb_sc_tools.codec as codec  # type: ignore[import-not-found]

    if not getattr(codec, "_clash_mini_lzma_signature_fix", False):
        original = codec.detect_signature
        original_decompress = codec.decompress_recursive

        def detect_signature(buffer: bytes) -> str:
            if buffer.startswith(b"\x5d"):
                return "lzma"
            return original(buffer)

        codec.detect_signature = detect_signature

        def decompress_recursive(buffer: bytes, depth: int = 0) -> bytes:
            if buffer.startswith(b"\x5d") and len(buffer) >= 9:
                if depth > 8:
                    raise codec.ScCodecError("Too many nested compression layers")
                # Clash Mini's legacy SC v4 payload stores the LZMA-alone
                # properties and uncompressed size as 9 bytes.  LZMA-alone
                # needs an additional four-byte unknown-size field before the
                # compressed stream.  Do not delegate this case to the package
                # implementation: it replaces the original size and drops
                # the first four compressed bytes.
                uncompressed_size = struct.unpack_from("<i", buffer, 5)[0]
                size_field = b"\xff" * 4 if uncompressed_size == -1 else b"\x00" * 4
                padded = buffer[:9] + size_field + buffer[9:]
                decompressed = lzma.decompress(padded, format=lzma.FORMAT_ALONE)
                return decompress_recursive(decompressed, depth + 1)
            return original_decompress(buffer, depth)

        codec.decompress_recursive = decompress_recursive
        codec._clash_mini_lzma_signature_fix = True
    return codec.inspect_container


FLAG_TAGS = {23, 26, 30}
TEXTURE_TAGS = {1, 16, 19, 24, 27, 28, 29, 34}
SHAPE_TAGS = {2, 18}
MOVIE_CLIP_TAGS = {3, 10, 12, 14, 35}
TEXT_FIELD_TAGS = {7, 15, 20, 21, 25, 33, 43, 44}
COMMAND_TAGS = {4, 17, 22}
RECORD_KINDS = (
    "textures",
    "shapes",
    "text_fields",
    "matrices",
    "color_transformations",
    "movie_clips",
    "timelines",
    "movie_clip_modifiers",
    "tag38s",
    "tag42s",
)


class LegacyScExportError(RuntimeError):
    """Raised when an SC payload cannot be parsed safely."""


def _need(blob: bytes, offset: int, length: int, label: str) -> None:
    if offset < 0 or offset + length > len(blob):
        raise LegacyScExportError(
            f"{label} exceeds payload: offset={offset} length={length} bytes={len(blob)}"
        )


def _u8(blob: bytes, offset: int, label: str) -> tuple[int, int]:
    _need(blob, offset, 1, label)
    return blob[offset], offset + 1


def _i16(blob: bytes, offset: int, label: str) -> tuple[int, int]:
    _need(blob, offset, 2, label)
    return struct.unpack_from("<h", blob, offset)[0], offset + 2


def _u16(blob: bytes, offset: int, label: str) -> tuple[int, int]:
    _need(blob, offset, 2, label)
    return struct.unpack_from("<H", blob, offset)[0], offset + 2


def _i32(blob: bytes, offset: int, label: str) -> tuple[int, int]:
    _need(blob, offset, 4, label)
    return struct.unpack_from("<i", blob, offset)[0], offset + 4


def _u32(blob: bytes, offset: int, label: str) -> tuple[int, int]:
    _need(blob, offset, 4, label)
    return struct.unpack_from("<I", blob, offset)[0], offset + 4


def _boolean(blob: bytes, offset: int, label: str) -> tuple[bool, int]:
    value, offset = _u8(blob, offset, label)
    return value == 1, offset


def _ascii(blob: bytes, offset: int, label: str) -> tuple[str | None, int]:
    length, offset = _u8(blob, offset, f"{label} length")
    if length == 255:
        return None, offset
    _need(blob, offset, length, label)
    return blob[offset : offset + length].decode("utf-8", "replace"), offset + length


def _tag_records(
    blob: bytes, offset: int, label: str
) -> Iterator[tuple[int, bytes, int]]:
    while offset < len(blob):
        _need(blob, offset, 5, f"{label} tag header")
        signature = blob[offset]
        size = struct.unpack_from("<i", blob, offset + 1)[0]
        if size < 0:
            raise LegacyScExportError(
                f"{label} has negative tag size {size} at offset {offset}"
            )
        payload_start = offset + 5
        payload_end = payload_start + size
        _need(blob, payload_start, size, f"{label} tag {signature}")
        yield signature, blob[payload_start:payload_end], offset
        offset = payload_end
        if signature == 0:
            if offset != len(blob):
                raise LegacyScExportError(
                    f"{label} has {len(blob) - offset} trailing bytes after EOF tag"
                )
            return
    raise LegacyScExportError(f"{label} has no EOF tag")


def _parse_texture(signature: int, blob: bytes) -> dict[str, Any]:
    _need(blob, 0, 5, f"texture tag {signature}")
    pixel_code = blob[0]
    width = struct.unpack_from("<h", blob, 1)[0]
    height = struct.unpack_from("<h", blob, 3)[0]
    return {
        "signature": signature,
        "pixel_code": pixel_code,
        "width": width,
        "height": height,
        "payload_bytes": max(0, len(blob) - 5),
        "has_pixels": len(blob) > 5,
    }


def _parse_shape_command(signature: int, blob: bytes) -> dict[str, Any]:
    offset = 0
    texture_index, offset = _u8(blob, offset, "shape command texture index")
    if signature == 4:
        vertex_count = 4
    else:
        vertex_count, offset = _u8(blob, offset, "shape command vertex count")

    positions: list[list[int]] = []
    for _ in range(vertex_count):
        x, offset = _i32(blob, offset, "shape command x")
        y, offset = _i32(blob, offset, "shape command y")
        positions.append([x, y])
    texcoords: list[list[int]] = []
    for _ in range(vertex_count):
        u, offset = _u16(blob, offset, "shape command u")
        v, offset = _u16(blob, offset, "shape command v")
        texcoords.append([u, v])
    if offset != len(blob):
        raise LegacyScExportError(
            f"shape command {signature} has {len(blob) - offset} trailing bytes"
        )
    return {
        "signature": signature,
        "texture_index": texture_index,
        "vertex_count": vertex_count,
        "positions": positions,
        "texcoords": texcoords,
    }


def _parse_shape(signature: int, blob: bytes) -> dict[str, Any]:
    offset = 0
    export_id, offset = _i16(blob, offset, "shape export id")
    command_count, offset = _i16(blob, offset, "shape command count")
    if command_count < 0:
        raise LegacyScExportError(f"shape {export_id} has negative command count")
    if signature == 18:
        total_vertices, offset = _i16(blob, offset, "shape total vertex count")
    else:
        total_vertices = command_count * 4

    commands: list[dict[str, Any]] = []
    unknown: list[dict[str, int]] = []
    for command_signature, command_blob, _ in _tag_records(
        blob, offset, f"shape {export_id}"
    ):
        if command_signature == 0:
            break
        if command_signature in COMMAND_TAGS:
            commands.append(_parse_shape_command(command_signature, command_blob))
        else:
            unknown.append({"signature": command_signature, "bytes": len(command_blob)})
    return {
        "signature": signature,
        "export_id": export_id,
        "command_count": command_count,
        "total_vertex_count": total_vertices,
        "commands": commands,
        "unknown_tags": unknown,
    }


def _parse_movie_clip(signature: int, blob: bytes) -> dict[str, Any]:
    offset = 0
    export_id, offset = _i16(blob, offset, "movie clip export id")
    fps, offset = _u8(blob, offset, "movie clip fps")
    frame_count, offset = _i16(blob, offset, "movie clip frame count")
    if signature == 14:
        frame_data: list[list[int]] = []
    else:
        frame_data_length, offset = _i32(blob, offset, "movie clip frame data length")
        if frame_data_length < 0:
            raise LegacyScExportError(f"movie clip {export_id} has negative frame data")
        frame_data = []
        for _ in range(frame_data_length):
            instance, offset = _u16(blob, offset, "movie clip instance index")
            matrix, offset = _u16(blob, offset, "movie clip matrix index")
            color, offset = _u16(blob, offset, "movie clip color index")
            frame_data.append([instance, matrix, color])

    shape_count, offset = _i16(blob, offset, "movie clip shape count")
    if shape_count < 0:
        raise LegacyScExportError(f"movie clip {export_id} has negative shape count")
    display_object_ids = []
    for _ in range(shape_count):
        value, offset = _i16(blob, offset, "movie clip display object id")
        display_object_ids.append(value)
    opacities: list[int] = []
    if signature in {12, 35}:
        for _ in range(shape_count):
            value, offset = _u8(blob, offset, "movie clip opacity")
            opacities.append(value)
    names: list[str | None] = []
    for _ in range(shape_count):
        value, offset = _ascii(blob, offset, "movie clip instance name")
        names.append(value)

    frames: list[dict[str, Any]] = []
    scaling_grids: list[dict[str, Any]] = []
    tag41s: list[dict[str, Any]] = []
    unknown: list[dict[str, int]] = []
    for child_signature, child_blob, _ in _tag_records(
        blob, offset, f"movie clip {export_id}"
    ):
        if child_signature == 0:
            break
        child_offset = 0
        if child_signature == 11:
            display_count, child_offset = _i16(
                child_blob, child_offset, "movie clip frame display count"
            )
            label, child_offset = _ascii(
                child_blob, child_offset, "movie clip frame label"
            )
            if child_offset != len(child_blob):
                raise LegacyScExportError(
                    f"movie clip frame has {len(child_blob) - child_offset} trailing bytes"
                )
            frames.append(
                {
                    "signature": child_signature,
                    "display_object_count": display_count,
                    "label": label,
                }
            )
        elif child_signature == 31:
            values = []
            for _ in range(4):
                value, child_offset = _i32(
                    child_blob, child_offset, "movie clip scaling grid"
                )
                values.append(value)
            if child_offset != len(child_blob):
                raise LegacyScExportError("scaling grid has trailing bytes")
            scaling_grids.append(
                {"signature": child_signature, "normalized_scalars": values}
            )
        elif child_signature == 41:
            value, child_offset = _u8(child_blob, child_offset, "movie clip tag 41")
            if child_offset != len(child_blob):
                raise LegacyScExportError("tag 41 has trailing bytes")
            tag41s.append({"signature": child_signature, "value": value})
        else:
            unknown.append({"signature": child_signature, "bytes": len(child_blob)})

    return {
        "signature": signature,
        "export_id": export_id,
        "fps": fps,
        "frame_count": frame_count,
        "frame_data": frame_data,
        "display_object_ids": display_object_ids,
        "opacities": opacities,
        "instance_names": names,
        "frames": frames,
        "scaling_grids": scaling_grids,
        "tag41s": tag41s,
        "unknown_tags": unknown,
    }


def _parse_text_field(signature: int, blob: bytes) -> dict[str, Any]:
    offset = 0
    export_id, offset = _i16(blob, offset, "text field export id")
    font_name, offset = _ascii(blob, offset, "text field font name")
    color, offset = _i32(blob, offset, "text field color")
    text_field_4, offset = _boolean(blob, offset, "text field flag 4")
    text_field_5, offset = _boolean(blob, offset, "text field flag 5")
    multiline, offset = _boolean(blob, offset, "text field multiline")
    text_field_7, offset = _boolean(blob, offset, "text field flag 7")
    align, offset = _u8(blob, offset, "text field alignment")
    font_size, offset = _u8(blob, offset, "text field font size")
    points = []
    for _ in range(4):
        value, offset = _i16(blob, offset, "text field point")
        points.append(value)
    text_field_14, offset = _boolean(blob, offset, "text field flag 14")
    text_field_15, offset = _ascii(blob, offset, "text field text")
    result: dict[str, Any] = {
        "signature": signature,
        "export_id": export_id,
        "font_name": font_name,
        "color": color,
        "text_field_4": text_field_4,
        "text_field_5": text_field_5,
        "multiline": multiline,
        "text_field_7": text_field_7,
        "font_align": align,
        "font_size": font_size,
        "point_x": points[0],
        "point_y": points[1],
        "point_u": points[2],
        "point_v": points[3],
        "text_field_14": text_field_14,
        "text": text_field_15,
    }
    if signature != 7:
        value, offset = _boolean(blob, offset, "text field flag 16")
        result["text_field_16"] = value
        if signature in {21, 25}:
            value, offset = _u32(blob, offset, "text field value 17")
            result["text_field_17"] = value
        if signature in {33, 43, 44}:
            value, offset = _u32(blob, offset, "text field value 17")
            result["text_field_17"] = value
            value, offset = _i16(blob, offset, "text field value 18")
            result["text_field_18"] = value
            value, offset = _i16(blob, offset, "text field value 19")
            result["text_field_19"] = value
        if signature in {43, 44}:
            value, offset = _i16(blob, offset, "text field value 20")
            result["text_field_20"] = value
        if signature == 44:
            value, offset = _u8(blob, offset, "text field value 21")
            result["text_field_21"] = value
    if offset != len(blob):
        raise LegacyScExportError(
            f"text field {export_id} has {len(blob) - offset} trailing bytes"
        )
    return result


def parse_legacy_sc_payload(
    payload: bytes,
    source_name: str,
    *,
    retain_records: bool = True,
    record_callback: Callable[[str, dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Parse a legacy SC payload while retaining structural records only.

    ``retain_records=False`` is used by the audit pass.  It still validates and
    counts every tag, but releases each decoded record after invoking the
    optional callback.  This keeps the large effects/ui projects bounded by a
    single tag rather than by the complete object graph.
    """

    _need(payload, 0, 17, "SC header")
    (
        shape_count,
        movie_clip_count,
        texture_count,
        text_field_count,
        matrix_count,
        color_count,
        header_7,
        header_8,
        header_9,
    ) = struct.unpack_from("<6HBhh", payload, 0)
    offset = 17
    export_count, offset = _u16(payload, offset, "export count")
    export_ids = []
    for _ in range(export_count):
        value, offset = _u16(payload, offset, "export id")
        export_ids.append(value)
    export_names = []
    for _ in range(export_count):
        value, offset = _ascii(payload, offset, "export name")
        export_names.append(value)
    exports = [
        {"export_id": export_id, "export_name": name}
        for export_id, name in zip(export_ids, export_names)
    ]

    records: dict[str, list[dict[str, Any]]] = {
        "textures": [],
        "shapes": [],
        "text_fields": [],
        "matrices": [],
        "color_transformations": [],
        "movie_clips": [],
        "timelines": [],
        "movie_clip_modifiers": [],
        "tag38s": [],
        "tag42s": [],
    }
    tag_counts: Counter[str] = Counter()
    unknown_tags: list[dict[str, Any]] = []
    flags: set[int] = set()
    record_indices: Counter[str] = Counter()
    resource_block_counts: list[Counter[str]] = [Counter()]
    resource_block_index = 0

    def add_record(
        kind: str,
        record: dict[str, Any],
        signature: int,
        tag_offset: int,
        tag_index: int,
    ) -> None:
        """Attach stable provenance before retaining or streaming a record."""

        index = record_indices[kind]
        record_indices[kind] += 1
        record["source_project_id"] = source_name.removesuffix(".sc")
        record["source_record_id"] = f"{source_name}:{kind}:{index}"
        record["source_object_id"] = record.get("export_id")
        record["source_tag_index"] = tag_index
        record["source_tag_offset"] = tag_offset
        record["source_tag_signature"] = signature
        record["source_resource_block"] = resource_block_index
        resource_block_counts[resource_block_index][kind] += 1
        if record_callback is not None:
            record_callback(kind, record)
        if retain_records:
            records[kind].append(record)

    for tag_index, (signature, blob, tag_offset) in enumerate(
        _tag_records(payload, offset, source_name)
    ):
        tag_counts[str(signature)] += 1
        if signature == 0:
            break
        if signature in FLAG_TAGS:
            flags.add(signature)
            continue
        if signature in TEXTURE_TAGS:
            add_record(
                "textures",
                _parse_texture(signature, blob),
                signature,
                tag_offset,
                tag_index,
            )
        elif signature in SHAPE_TAGS:
            add_record(
                "shapes",
                _parse_shape(signature, blob),
                signature,
                tag_offset,
                tag_index,
            )
        elif signature in MOVIE_CLIP_TAGS:
            add_record(
                "movie_clips",
                _parse_movie_clip(signature, blob),
                signature,
                tag_offset,
                tag_index,
            )
        elif signature in TEXT_FIELD_TAGS:
            add_record(
                "text_fields",
                _parse_text_field(signature, blob),
                signature,
                tag_offset,
                tag_index,
            )
        elif signature == 8:
            if len(blob) != 24:
                raise LegacyScExportError(
                    f"matrix tag at offset {tag_offset} has {len(blob)} bytes, expected 24"
                )
            add_record(
                "matrices",
                {
                    "signature": signature,
                    "normalized_scalars": list(struct.unpack("<6i", blob)),
                },
                signature,
                tag_offset,
                tag_index,
            )
        elif signature == 9:
            if len(blob) != 7:
                raise LegacyScExportError(
                    f"color transformation at offset {tag_offset} has {len(blob)} bytes"
                )
            add_record(
                "color_transformations",
                {
                    "signature": signature,
                    "values": list(blob),
                },
                signature,
                tag_offset,
                tag_index,
            )
        elif signature == 13:
            count, child_offset = _i32(blob, 0, "timeline count")
            if count < 0:
                raise LegacyScExportError("timeline has negative index count")
            indices = []
            for _ in range(count):
                value, child_offset = _i16(blob, child_offset, "timeline index")
                indices.append(value)
            if child_offset != len(blob):
                raise LegacyScExportError("timeline has trailing bytes")
            add_record(
                "timelines",
                {"signature": signature, "indices": indices},
                signature,
                tag_offset,
                tag_index,
            )
        elif signature == 37:
            value, child_offset = _i16(blob, 0, "movie clip modifier export id")
            if child_offset != len(blob):
                raise LegacyScExportError("movie clip modifier has trailing bytes")
            add_record(
                "movie_clip_modifiers",
                {"signature": signature, "export_id": value},
                signature,
                tag_offset,
                tag_index,
            )
        elif signature in {38, 39, 40}:
            value, child_offset = _i16(blob, 0, "tag 38 export id")
            if child_offset != len(blob):
                raise LegacyScExportError("tag 38 record has trailing bytes")
            add_record(
                "tag38s",
                {"signature": signature, "export_id": value},
                signature,
                tag_offset,
                tag_index,
            )
        elif signature == 42:
            first, child_offset = _u16(blob, 0, "tag 42 value 1")
            second, child_offset = _u16(blob, child_offset, "tag 42 value 2")
            if child_offset != len(blob):
                raise LegacyScExportError("tag 42 record has trailing bytes")
            add_record(
                "tag42s",
                {"signature": signature, "value_1": first, "value_2": second},
                signature,
                tag_offset,
                tag_index,
            )
            # tag 42 terminates one matrix/colour resource block.  The header
            # values describe resource_block_counts[0], not the sum of all
            # blocks in a large file.
            resource_block_index += 1
            resource_block_counts.append(Counter())
        else:
            unknown = {
                "signature": signature,
                "bytes": len(blob),
                "offset": tag_offset,
                "prefix_hex": blob[:32].hex(),
            }
            unknown_tags.append(unknown)
            LOG.warning("%s: preserving unknown SC tag %s", source_name, signature)

    expected_counts = {
        "shapes": shape_count,
        "movie_clips": movie_clip_count,
        "textures": texture_count,
        "text_fields": text_field_count,
        "matrices": matrix_count,
        "color_transformations": color_count,
    }
    actual_counts = {
        key: (len(records[key]) if retain_records else record_indices[key])
        for key in RECORD_KINDS
    }
    header_record_counts = {
        key: (len(records[key]) if retain_records else record_indices[key])
        for key in expected_counts
    }
    first_block_counts = resource_block_counts[0]
    header_count_mismatches = {
        key: {"header": expected, "parsed": actual_counts[key]}
        for key, expected in expected_counts.items()
        if expected != first_block_counts.get(key, header_record_counts[key])
    }
    total_count_differences = {
        key: {"header": expected, "tag_total": header_record_counts[key]}
        for key, expected in expected_counts.items()
        if expected != header_record_counts[key]
    }
    if header_count_mismatches:
        LOG.warning(
            "%s: header/first-resource-block count mismatch: %s",
            source_name,
            json.dumps(header_count_mismatches, sort_keys=True),
        )

    resource_blocks = [dict(counts) for counts in resource_block_counts]
    while resource_blocks and not resource_blocks[-1]:
        resource_blocks.pop()

    return {
        "schema_version": EXPORT_SCHEMA_VERSION,
        "source": source_name,
        "header": {
            "shape_count": shape_count,
            "movie_clip_count": movie_clip_count,
            "texture_count": texture_count,
            "text_field_count": text_field_count,
            "matrix_count": matrix_count,
            "color_transformation_count": color_count,
            "header_7": header_7,
            "header_8": header_8,
            "header_9": header_9,
        },
        "flags": {
            "lowres": 23 in flags,
            "texture_file": 26 in flags,
            "multires": 30 in flags,
        },
        "exports": exports,
        "tag_counts": dict(sorted(tag_counts.items(), key=lambda item: int(item[0]))),
        "header_count_mismatches": header_count_mismatches,
        "total_count_differences": total_count_differences,
        "counts": actual_counts,
        "resource_blocks": resource_blocks,
        "header_count_scope": "first_resource_block",
        "unknown_tags": unknown_tags,
        "records": records,
    }


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
        encoding="utf-8",
    )


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for index, record in enumerate(records):
            value = {"index": index, **record}
            handle.write(
                json.dumps(value, separators=(",", ":"), ensure_ascii=False) + "\n"
            )


class _ProjectStreamWriter:
    """Write one canonical SC project without retaining its record graph.

    The compact exporter previously parsed every record into lists and only
    wrote those lists after parsing.  That was unnecessarily expensive for the
    effects project and made it difficult to prove that timeline references
    pointed at the exact source records.  This writer emits one JSONL record at
    a time and writes relationship-only tables for frames, layers, events,
    shape textures, text fonts, and exported objects.
    """

    def __init__(
        self,
        destination: Path,
        source_name: str,
        *,
        write_source_records: bool = True,
        write_resource_records: bool = True,
    ) -> None:
        self.destination = destination
        self.source_name = source_name
        self.project_id = source_name.removesuffix(".sc")
        self.write_source_records = write_source_records
        self.write_resource_records = write_resource_records
        self.handles: dict[str, Any] = {}
        self.record_counts: Counter[str] = Counter()
        self.relationship_count = 0
        self.timeline_counts: Counter[str] = Counter()
        self.record_files: dict[str, str] = {}
        self.source_record_files: dict[str, str] = {}
        self.derived_record_files: dict[str, str] = {}
        self.relationship_files: set[str] = set()
        self.exports: list[dict[str, Any]] = []
        self._frame_data_errors: list[dict[str, Any]] = []
        self._resource_block_counts: dict[str, dict[int, int]] = {
            "matrices": {},
            "color_transformations": {},
        }

    def _handle(self, name: str) -> Any:
        handle = self.handles.get(name)
        if handle is None:
            self.destination.mkdir(parents=True, exist_ok=True)
            filename = f"{name}.jsonl"
            handle = (self.destination / filename).open("w", encoding="utf-8")
            self.handles[name] = handle
            self.record_files[name] = filename
        return handle

    def _write(
        self,
        name: str,
        value: dict[str, Any],
        *,
        source_kind: str | None = None,
        derived_kind: str | None = None,
    ) -> None:
        self._handle(name).write(
            json.dumps(value, separators=(",", ":"), ensure_ascii=False) + "\n"
        )
        filename = self.record_files[name]
        if source_kind is not None:
            self.source_record_files[source_kind] = filename
        if derived_kind is not None:
            self.derived_record_files[derived_kind] = filename

    def _relationship(self, value: dict[str, Any]) -> None:
        self._write("relationships", value, derived_kind="relationships")
        self.relationship_count += 1
        self.relationship_files.add("relationships")

    def _record_ref(self, kind: str, index: int) -> str:
        return f"{self.source_name}:{kind}:{index}"

    def _resource_reference(self, kind: str, index: int) -> dict[str, Any]:
        field = "matrix" if kind == "matrices" else "color_transform"
        if index == 0xFFFF:
            return {
                f"{field}_record_id": None,
                f"{field}_record_id_candidates": [],
                "target_resolution": "sentinel_no_resource",
            }
        blocks = self._resource_block_counts.get(kind, {})
        block_total = len(blocks)
        candidates: list[str] = []
        global_index = 0
        for _block, records_in_block in sorted(blocks.items()):
            if index < records_in_block:
                candidates.append(self._record_ref(kind, global_index + index))
            global_index += records_in_block
        if block_total <= 1:
            return {
                f"{field}_record_id": candidates[0] if candidates else None,
                f"{field}_record_id_candidates": candidates,
                "target_resolution": "exact_index",
            }
        return {
            f"{field}_record_id": None,
            f"{field}_record_id_candidates": candidates,
            "target_resolution": "index_scope_undocumented",
        }

    def record(self, kind: str, record: dict[str, Any]) -> None:
        """Stream a parsed record and emit derived relationship records."""

        index = self.record_counts[kind]
        self.record_counts[kind] += 1
        if self.write_source_records:
            output_kind = "source_timelines" if kind == "timelines" else kind
            self._write(
                output_kind,
                {"index": index, **record},
                source_kind=kind,
            )
        elif self.write_resource_records and kind in {
            "matrices",
            "color_transformations",
        }:
            output_kind = f"source_{kind}"
            self._write(
                output_kind,
                {"index": index, **record},
                source_kind=kind,
            )

        source_record_id = str(record["source_record_id"])
        if kind in self._resource_block_counts:
            block = int(record.get("source_resource_block", 0))
            self._resource_block_counts[kind][block] = (
                self._resource_block_counts[kind].get(block, 0) + 1
            )
        if kind == "shapes":
            for command_index, command in enumerate(record.get("commands", [])):
                texture_index = command.get("texture_index")
                self._relationship(
                    {
                        "relationship_id": f"{source_record_id}:command:{command_index}",
                        "relationship_kind": "shape_texture",
                        "source_record_id": source_record_id,
                        "source_project_id": self.project_id,
                        "source_object_id": record.get("source_object_id"),
                        "command_index": command_index,
                        "target_record_id": (
                            self._record_ref("textures", texture_index)
                            if texture_index is not None
                            else None
                        ),
                        "target_index": texture_index,
                        "evidence": "SC shape draw-bitmap command texture_index",
                    }
                )
        elif kind == "text_fields":
            font_name = record.get("font_name")
            if font_name:
                self._relationship(
                    {
                        "relationship_id": f"{source_record_id}:font",
                        "relationship_kind": "text_font",
                        "source_record_id": source_record_id,
                        "source_project_id": self.project_id,
                        "source_object_id": record.get("source_object_id"),
                        "target_name": font_name,
                        "evidence": "SC text-field font_name",
                    }
                )
        elif kind == "movie_clips":
            self._write_timeline(record, source_record_id)

    def _write_timeline(self, record: dict[str, Any], source_record_id: str) -> None:
        """Flatten a movie clip into timeline/frame/layer/event relations."""

        frames = record.get("frames", [])
        frame_data = record.get("frame_data", [])
        timeline_id = f"{source_record_id}:timeline"
        self._write(
            "timelines",
            {
                "timeline_id": timeline_id,
                "source_project_id": self.project_id,
                "source_sc": self.source_name,
                "source_movie_clip_id": source_record_id,
                "source_object_id": record.get("source_object_id"),
                "source_tag_signature": record.get("source_tag_signature"),
                "fps": record.get("fps"),
                "frame_count": record.get("frame_count"),
                "decoded_frame_records": len(frames),
                "decoded_layer_records": len(frame_data),
                "evidence": "SC movie-clip record",
            },
            derived_kind="timelines",
        )
        self.timeline_counts["timelines"] += 1
        self.relationship_files.add("timelines")

        cursor = 0
        display_ids = record.get("display_object_ids", [])
        names = record.get("instance_names", [])
        for frame_index, frame in enumerate(frames):
            display_count = int(frame.get("display_object_count", 0))
            frame_id = f"{source_record_id}:frame:{frame_index}"
            start = cursor
            end = cursor + display_count
            self._write(
                "timeline_frames",
                {
                    "frame_id": frame_id,
                    "source_project_id": self.project_id,
                    "source_sc": self.source_name,
                    "source_movie_clip_id": source_record_id,
                    "source_object_id": record.get("source_object_id"),
                    "frame_index": frame_index,
                    "display_object_count": display_count,
                    "frame_data_start": start,
                    "frame_data_end": end,
                    "label": frame.get("label"),
                    "source_tag_signature": frame.get("signature"),
                    "evidence": "SC movie-clip frame tag",
                },
                derived_kind="timeline_frames",
            )
            self.timeline_counts["timeline_frames"] += 1
            self.relationship_files.add("timeline_frames")
            if frame.get("label") is not None:
                self._write(
                    "timeline_events",
                    {
                        "event_id": f"{frame_id}:label",
                        "event_kind": "frame_label",
                        "source_project_id": self.project_id,
                        "source_sc": self.source_name,
                        "source_movie_clip_id": source_record_id,
                        "source_frame_id": frame_id,
                        "source_object_id": record.get("source_object_id"),
                        "frame_index": frame_index,
                        "value": frame.get("label"),
                        "evidence": "SC movie-clip frame label field",
                    },
                    derived_kind="timeline_events",
                )
                self.timeline_counts["timeline_events"] += 1
                self.relationship_files.add("timeline_events")

            for layer_index, item in enumerate(frame_data[start:end]):
                instance_index, matrix_index, color_index = item
                layer_id = f"{frame_id}:layer:{layer_index}"
                display_object_id = (
                    display_ids[instance_index]
                    if 0 <= instance_index < len(display_ids)
                    else None
                )
                instance_name = (
                    names[instance_index] if 0 <= instance_index < len(names) else None
                )
                matrix_reference = self._resource_reference("matrices", matrix_index)
                color_reference = self._resource_reference(
                    "color_transformations", color_index
                )
                self._write(
                    "timeline_layers",
                    {
                        "layer_id": layer_id,
                        "source_project_id": self.project_id,
                        "source_sc": self.source_name,
                        "source_movie_clip_id": source_record_id,
                        "source_frame_id": frame_id,
                        "source_object_id": record.get("source_object_id"),
                        "frame_index": frame_index,
                        "layer_index": layer_index,
                        "frame_data_index": start + layer_index,
                        "instance_index": instance_index,
                        "display_object_id": display_object_id,
                        "instance_name": instance_name,
                        "matrix_index": None
                        if matrix_index == 0xFFFF
                        else matrix_index,
                        "color_transform_index": (
                            None if color_index == 0xFFFF else color_index
                        ),
                        **matrix_reference,
                        **color_reference,
                        "target_resolution": (
                            "index_scope_undocumented"
                            if matrix_reference["target_resolution"]
                            != color_reference["target_resolution"]
                            and "index_scope_undocumented"
                            in {
                                matrix_reference["target_resolution"],
                                color_reference["target_resolution"],
                            }
                            else matrix_reference["target_resolution"]
                        ),
                        "evidence": "SC movie-clip frame_data tuple",
                    },
                    derived_kind="timeline_layers",
                )
                self.timeline_counts["timeline_layers"] += 1
                self.relationship_files.add("timeline_layers")
                # ``timeline_layers`` is the canonical layer relationship.
                # Do not mirror it into ``relationships.jsonl``: doing so
                # would represent one decoded layer twice.
            cursor = end

        if cursor != len(frame_data):
            self._frame_data_errors.append(
                {
                    "source_movie_clip_id": source_record_id,
                    "frame_data_records": len(frame_data),
                    "frame_data_consumed": cursor,
                }
            )
        for tag_index, tag in enumerate(record.get("tag41s", [])):
            self._write(
                "timeline_events",
                {
                    "event_id": f"{source_record_id}:tag41:{tag_index}",
                    "event_kind": "tag41_record",
                    "source_project_id": self.project_id,
                    "source_sc": self.source_name,
                    "source_movie_clip_id": source_record_id,
                    "source_object_id": record.get("source_object_id"),
                    "value": tag.get("value"),
                    "source_tag_signature": tag.get("signature"),
                    "evidence": "SC movie-clip tag 41 record; semantic meaning undocumented",
                },
                derived_kind="timeline_events",
            )
            self.timeline_counts["timeline_events"] += 1
            self.relationship_files.add("timeline_events")

    def write_exports(self, exports: list[dict[str, Any]]) -> None:
        self.exports = []
        for index, export in enumerate(exports):
            value = {
                "index": index,
                "source_project_id": self.project_id,
                "source_sc": self.source_name,
                "source_record_id": f"{self.source_name}:exports:{index}",
                "source_object_id": export.get("export_id"),
                **export,
                "evidence": "SC export table",
            }
            self._write("exports", value, derived_kind="exports")
            self.exports.append(value)
        if exports:
            self.relationship_files.add("exports")

    def close(self) -> dict[str, Any]:
        for handle in self.handles.values():
            handle.close()
        return {
            "record_files": dict(sorted(self.record_files.items())),
            "source_record_files": dict(sorted(self.source_record_files.items())),
            "derived_record_files": dict(sorted(self.derived_record_files.items())),
            "relationship_files": sorted(self.relationship_files),
            "counts": {kind: self.record_counts.get(kind, 0) for kind in RECORD_KINDS},
            "relationship_count": self.relationship_count,
            "timeline_counts": dict(self.timeline_counts),
            "frame_data_errors": self._frame_data_errors,
            "exports": self.exports,
        }


def export_sc_relationships(
    source: Path,
    destination: Path,
    inspect_container: Callable[[bytes], tuple[dict[str, Any], bytes]],
    *,
    write_source_records: bool = False,
    write_resource_records: bool = True,
) -> dict[str, Any]:
    """Export standalone SC timeline/layer/reference tables.

    The parser callback is intentionally used in streaming mode for both the
    compact and normal project formats.  The relationship files therefore
    have identical source IDs regardless of which project renderer produced
    the human-facing files.
    """

    container, payload = inspect_container(source.read_bytes())
    if container.get("modern"):
        raise LegacyScExportError(
            f"{source.name}: legacy relationship exporter received a modern SC2 container"
        )
    writer = _ProjectStreamWriter(
        destination,
        source.name,
        write_source_records=write_source_records,
        write_resource_records=write_resource_records,
    )
    parsed = parse_legacy_sc_payload(
        payload,
        source.name,
        retain_records=False,
        record_callback=writer.record,
    )
    writer.write_exports(parsed["exports"])
    stats = writer.close()
    stats["exports"] = []
    for index, export in enumerate(parsed["exports"]):
        stats["exports"].append(
            {
                "index": index,
                "source_project_id": source.stem,
                "source_sc": source.name,
                "source_record_id": f"{source.name}:exports:{index}",
                "source_object_id": export.get("export_id"),
                **export,
                "evidence": "SC export table",
            }
        )
    stats.update(
        {
            "schema_version": EXPORT_SCHEMA_VERSION,
            "source": source.name,
            "source_project_id": source.stem,
            "container": container,
            "header": parsed["header"],
            "flags": parsed["flags"],
            "tag_counts": parsed["tag_counts"],
            "header_count_mismatches": parsed["header_count_mismatches"],
            "total_count_differences": parsed["total_count_differences"],
            "counts": parsed["counts"],
            "resource_blocks": parsed["resource_blocks"],
            "header_count_scope": parsed["header_count_scope"],
            "unknown_tags": parsed["unknown_tags"],
        }
    )
    _write_json(destination / "relationships_manifest.json", stats)
    return stats


def _hardlink_or_copy(source: Path, destination: Path) -> None:
    if not source.is_file():
        raise LegacyScExportError(f"missing texture output: {source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        return
    try:
        os.link(source, destination)
    except OSError:
        shutil.copy2(source, destination)


def _copy_external_textures(
    texture_workspace: Path,
    destination: Path,
    project_name: str,
) -> list[dict[str, Any]]:
    data_path = texture_workspace / "data.json"
    if not data_path.is_file():
        raise LegacyScExportError(
            f"missing decoded external texture manifest: {data_path}"
        )
    data = json.loads(data_path.read_text(encoding="utf-8"))
    outputs: list[dict[str, Any]] = []
    for record in data.get("textures", []):
        index = int(record["index"])
        source = texture_workspace / str(record["png_name"])
        png_name = f"{project_name}_texture_{index:03d}.png"
        output = destination / "textures" / png_name
        _hardlink_or_copy(source, output)
        config = {
            "index": index,
            "signature": record.get("tag"),
            "pixel_code": record.get("pixel_code"),
            "width": record.get("width"),
            "height": record.get("height"),
            "source": str(source),
            "output": str(output.relative_to(destination)),
        }
        _write_json(
            destination / "textures" / f"{project_name}_texture_{index:03d}.json",
            config,
        )
        outputs.append(config)
    return outputs


def _copy_texture_outputs(
    texture_workspace: Path,
    destination: Path,
    project_name: str,
) -> list[dict[str, Any]]:
    """Copy all decoded texture PNGs, including inline legacy textures."""

    data_path = texture_workspace / "data.json"
    if not data_path.is_file():
        raise LegacyScExportError(f"missing decoded texture manifest: {data_path}")
    data = json.loads(data_path.read_text(encoding="utf-8"))
    outputs: list[dict[str, Any]] = []
    for record in data.get("textures", []):
        index = int(record["index"])
        source = texture_workspace / str(record["png_name"])
        png_name = f"{project_name}_texture_{index:03d}.png"
        output = destination / "textures" / png_name
        _hardlink_or_copy(source, output)
        config = {
            "index": index,
            "signature": record.get("tag"),
            "pixel_code": record.get("pixel_code"),
            "width": record.get("width"),
            "height": record.get("height"),
            "source": str(source),
            "output": str(output.relative_to(destination)),
        }
        _write_json(
            destination / "textures" / f"{project_name}_texture_{index:03d}.json",
            config,
        )
        outputs.append(config)
    return outputs


def export_compact_project(
    source: Path,
    texture_source: Path,
    destination: Path,
    inspect_container: Callable[[bytes], tuple[dict[str, Any], bytes]],
    texture_workspace: Path,
) -> dict[str, Any]:
    """Export one large SC project and return its compact manifest."""
    project_name = source.stem
    destination.mkdir(parents=True, exist_ok=True)
    _hardlink_or_copy(source, destination / "source.sc")

    # The first pass streams all structural records and relationships.  A
    # second, bounded parse is intentionally avoided: the streamed manifest
    # already contains exact record totals and source offsets.  The small
    # header/export fields are recovered from the relationship manifest below.
    relationship_stats = export_sc_relationships(
        source,
        destination,
        inspect_container,
        write_source_records=True,
    )
    container = relationship_stats["container"]
    parsed_header = relationship_stats["header"]
    flags = relationship_stats["flags"]

    external_textures = []
    if flags["texture_file"]:
        external_textures = _copy_external_textures(
            texture_workspace, destination, project_name
        )
    elif relationship_stats["counts"].get("textures", 0):
        external_textures = _copy_texture_outputs(
            texture_workspace, destination, project_name
        )

    record_files = relationship_stats["record_files"]

    manifest = {
        "schema_version": EXPORT_SCHEMA_VERSION,
        "mode": "compact",
        "source": source.name,
        "texture_source": texture_source.name,
        "container": container,
        "header": parsed_header,
        "flags": flags,
        "exports": relationship_stats.get("exports", []),
        "tag_counts": relationship_stats["tag_counts"],
        "header_count_mismatches": relationship_stats["header_count_mismatches"],
        "total_count_differences": relationship_stats["total_count_differences"],
        "resource_blocks": relationship_stats["resource_blocks"],
        "header_count_scope": relationship_stats["header_count_scope"],
        "unknown_tags": relationship_stats["unknown_tags"],
        "record_files": record_files,
        "source_record_files": relationship_stats["source_record_files"],
        "derived_record_files": relationship_stats["derived_record_files"],
        "relationship_files": relationship_stats["relationship_files"],
        "relationship_count": relationship_stats["relationship_count"],
        "timeline_counts": relationship_stats["timeline_counts"],
        "frame_data_errors": relationship_stats["frame_data_errors"],
        "external_textures": external_textures,
        "counts": relationship_stats["counts"],
    }
    _write_json(destination / "manifest.json", manifest)
    _write_json(destination / f"{project_name}.conf", manifest)
    return manifest


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("texture_source", type=Path)
    parser.add_argument("texture_workspace", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()

    try:
        inspect_container = load_inspect_container()

        manifest = export_compact_project(
            args.source.resolve(),
            args.texture_source.resolve(),
            args.output.resolve(),
            inspect_container,
            args.texture_workspace.resolve(),
        )
    except Exception as exc:  # noqa: BLE001
        LOG.error("compact SC export failed: %s: %s", type(exc).__name__, exc)
        return 2
    print(
        f"{manifest['source']}: {manifest['counts']['shapes']} shapes, "
        f"{manifest['counts']['movie_clips']} movie clips"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
