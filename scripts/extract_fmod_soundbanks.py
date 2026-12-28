#!/usr/bin/env python3
"""Extract audio samples from Supercell's embedded FMOD soundbanks.

Clash Mini's ``.bank`` files are RIFF FEV containers with an embedded FSB5
sample bank.  The FSB5 payloads in this APK use Vorbis, so ``fsb5`` can rebuild
each sample as a normal Ogg file while preserving the original bank files.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
from collections import Counter
from pathlib import Path
from typing import Any


LOG = logging.getLogger(__name__)
FSB5_MAGIC = b"FSB5"


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
        encoding="utf-8",
    )


def safe_component(value: str, fallback: str) -> str:
    component = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip(".")
    return component or fallback


def load_fsb5() -> Any:
    try:
        import fsb5  # type: ignore
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "missing Python dependency 'fsb5'; install apps/clash-mini/requirements.txt "
            "into the extraction virtualenv"
        ) from exc
    return fsb5


def extract_soundbanks(
    source_root: Path,
    output_root: Path,
    report_path: Path,
) -> dict[str, Any]:
    """Extract every supported sample and write a machine-readable report."""

    fsb5 = load_fsb5()
    banks = sorted(source_root.glob("*.bank"))
    result: dict[str, Any] = {
        "found": len(banks),
        "banks_with_fsb5": 0,
        "banks_without_fsb5": [],
        "samples": 0,
        "sample_formats": Counter(),
        "channels": Counter(),
        "failed": 0,
        "outputs": [],
        "failures": [],
    }

    for bank_path in banks:
        data = bank_path.read_bytes()
        embedded_offset = data.find(FSB5_MAGIC)
        if embedded_offset < 0:
            result["banks_without_fsb5"].append(
                {
                    "bank": bank_path.name,
                    "bytes": len(data),
                    "header_hex": data[:16].hex(),
                }
            )
            continue

        try:
            bank = fsb5.FSB5(data[embedded_offset:])
            raw_size = int(bank.raw_size)
            if embedded_offset + raw_size > len(data):
                raise ValueError(
                    "embedded FSB5 payload extends beyond the source bank "
                    f"({embedded_offset + raw_size} > {len(data)})"
                )
            if embedded_offset + raw_size != len(data):
                LOG.warning(
                    "FSB5 payload does not reach end of %s; preserving trailing bytes",
                    bank_path.name,
                )
        except Exception as exc:  # noqa: BLE001
            result["failed"] += 1
            result["failures"].append(
                {
                    "bank": bank_path.name,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            continue

        result["banks_with_fsb5"] += 1
        bank_output_root = output_root / bank_path.stem
        bank_format = getattr(bank.header.mode, "name", str(bank.header.mode))
        result["sample_formats"][bank_format] += len(bank.samples)

        for sample_index, sample in enumerate(bank.samples):
            try:
                extension = str(bank.get_sample_extension())
                name = safe_component(sample.name, f"sample_{sample_index:04d}")
                destination = (
                    bank_output_root / f"{sample_index:04d}_{name}.{extension}"
                )
                destination.parent.mkdir(parents=True, exist_ok=True)
                decoded = bytes(bank.rebuild_sample(sample))
                destination.write_bytes(decoded)

                result["samples"] += 1
                result["channels"][str(sample.channels)] += 1
                result["outputs"].append(
                    {
                        "bank": bank_path.name,
                        "sample_index": sample_index,
                        "name": sample.name,
                        "frequency": sample.frequency,
                        "channels": sample.channels,
                        "samples": sample.samples,
                        "bytes": len(decoded),
                        "output": str(
                            destination.relative_to(output_root.parent.parent)
                        ),
                        "sha256": hashlib.sha256(decoded).hexdigest(),
                    }
                )
            except Exception as exc:  # noqa: BLE001
                result["failed"] += 1
                result["failures"].append(
                    {
                        "bank": bank_path.name,
                        "sample": sample.name,
                        "sample_index": sample_index,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )

    result["sample_formats"] = dict(result["sample_formats"])
    result["channels"] = dict(result["channels"])
    write_json(report_path, result)
    return result


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "source_root", type=Path, help="Extracted APK soundbanks directory"
    )
    parser.add_argument("output_root", type=Path, help="Output audio directory")
    parser.add_argument("--report", type=Path, required=True, help="JSON report path")
    parser.add_argument("--verbose", action="store_true")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s: %(message)s",
    )
    try:
        result = extract_soundbanks(
            args.source_root.resolve(),
            args.output_root.resolve(),
            args.report.resolve(),
        )
    except RuntimeError as exc:
        LOG.error("%s", exc)
        return 2

    print(f"banks: {result['banks_with_fsb5']} / {result['found']}")
    print(f"samples: {result['samples']}")
    print(f"failures: {result['failed']}")
    return 0 if result["failed"] == 0 else 2


if __name__ == "__main__":
    raise SystemExit(main())
