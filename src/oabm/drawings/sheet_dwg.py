"""Opt-in DXF-to-DWG conversion adapter backed by GNU LibreDWG CLI tools.

This module wraps ``dxf2dwg`` (and optionally ``dwgread`` / ``dwg2dxf`` for
verification) in isolated temporary directories so downstream OfficeAdmin
tooling can produce verified binary DWG files without ad-hoc host scripts.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Sequence

VERSION = "1.0.0"
LIBREDWG_BIN_ENV = "LIBREDWG_BIN_DIR"
DEPENDENCY_MESSAGE = (
    "DWG output requires GNU LibreDWG CLI tools (`dxf2dwg`, and optionally "
    "`dwgread`/`dwg2dxf` for verification) on PATH or in $LIBREDWG_BIN_DIR. "
    "Build the headless container with `docker build -f docker/libredwg.Dockerfile "
    "-t officeadmin-libredwg .` or see docs/sheet-dwg.md."
)

DWG_VERSION_FLAGS: dict[str, str] = {
    "AC1015": "r2000",
    "AC1018": "r2004",
    "AC1021": "r2007",
    "AC1024": "r2010",
    "AC1027": "r2013",
    "AC1032": "r2018",
}
DEFAULT_DWG_VERSION = "AC1024"
MIN_DWG_BYTES = 16


@dataclass(frozen=True, slots=True)
class DwgArtifact:
    """Verified binary DWG bytes and deterministic JSON companion metadata."""

    dwg: bytes
    version: str
    sha256: str
    dxf_sha256: str
    converter_version: str
    dwgread_ok: bool
    roundtrip_dxf_bytes: int | None
    manifest_json: str

    def manifest(self) -> dict[str, Any]:
        return json.loads(self.manifest_json)


def normalize_dwg_version(version: str) -> str:
    """Return canonical ``ACxxxx`` version string or raise ``ValueError``."""
    if not isinstance(version, str) or not version.strip():
        raise ValueError(f"unsupported DWG version: {version!r}")
    token = version.strip().upper()
    if token in DWG_VERSION_FLAGS:
        return token
    lowered = version.strip().lower()
    for magic, flag in DWG_VERSION_FLAGS.items():
        if lowered == flag:
            return magic
    supported = ", ".join(sorted(DWG_VERSION_FLAGS))
    raise ValueError(f"unsupported DWG version {version!r}; supported: {supported}")


def find_libredwg_tool(name: str) -> str | None:
    """Locate a LibreDWG CLI binary in ``$LIBREDWG_BIN_DIR`` or ``PATH``."""
    bin_dir = os.environ.get(LIBREDWG_BIN_ENV)
    if bin_dir:
        candidate = Path(bin_dir) / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return shutil.which(name)


def verify_dwg_bytes(data: bytes, *, expected_version: str | None = None) -> str:
    """Validate binary DWG header magic and return the detected ``ACxxxx`` code."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < MIN_DWG_BYTES:
        raise ValueError("DWG payload is empty or too short to contain a valid header")
    header = bytes(data[:6])
    try:
        magic = header.decode("ascii")
    except UnicodeDecodeError as exc:
        raise ValueError("DWG header magic is not ASCII") from exc
    if magic not in DWG_VERSION_FLAGS:
        raise ValueError(
            f"invalid DWG header magic {magic!r}; expected one of "
            f"{', '.join(sorted(DWG_VERSION_FLAGS))}"
        )
    if expected_version is not None:
        canonical = normalize_dwg_version(expected_version)
        if magic != canonical:
            raise ValueError(f"DWG header magic mismatch: got {magic}, expected {canonical}")
    return magic


def _tool_version(binary: str) -> str:
    proc = subprocess.run(
        [binary, "--version"],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    output = (proc.stdout or proc.stderr or "").strip()
    return output.splitlines()[0] if output else "unknown"


def dxf_bytes_to_dwg(
    dxf_bytes: bytes,
    *,
    version: str = DEFAULT_DWG_VERSION,
    verify_roundtrip: bool = True,
    timeout_s: int = 120,
) -> DwgArtifact:
    """Convert DXF bytes into a verified binary DWG via GNU LibreDWG."""
    if not isinstance(dxf_bytes, (bytes, bytearray)) or not dxf_bytes:
        raise ValueError("DXF input bytes must be non-empty")
    canonical_version = normalize_dwg_version(version)
    version_flag = DWG_VERSION_FLAGS[canonical_version]

    dxf2dwg = find_libredwg_tool("dxf2dwg")
    if not dxf2dwg:
        raise RuntimeError(DEPENDENCY_MESSAGE)

    dxf_raw = bytes(dxf_bytes)
    dxf_sha256 = hashlib.sha256(dxf_raw).hexdigest()
    converter_version = _tool_version(dxf2dwg)

    with tempfile.TemporaryDirectory(prefix="oabm-dxf2dwg-") as tmp:
        tmp_path = Path(tmp)
        input_dxf = tmp_path / "input.dxf"
        output_dwg = tmp_path / "output.dwg"
        input_dxf.write_bytes(dxf_raw)

        cmd = [dxf2dwg, "--as", version_flag, "-y", "-o", str(output_dwg), str(input_dxf)]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=timeout_s)
        if proc.returncode != 0 or not output_dwg.is_file():
            detail = (proc.stderr or proc.stdout or "").strip()
            raise RuntimeError(f"dxf2dwg failed (exit {proc.returncode}): {detail or 'no output'}")

        dwg_raw = output_dwg.read_bytes()
        detected_version = verify_dwg_bytes(dwg_raw, expected_version=canonical_version)

        dwgread_ok = False
        roundtrip_dxf_bytes: int | None = None
        if verify_roundtrip:
            dwgread = find_libredwg_tool("dwgread")
            if dwgread:
                read_proc = subprocess.run(
                    [dwgread, str(output_dwg)],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=timeout_s,
                )
                if read_proc.returncode != 0:
                    detail = (read_proc.stderr or read_proc.stdout or "").strip()
                    raise RuntimeError(f"dwgread failed (exit {read_proc.returncode}): {detail}")
                dwgread_ok = True

            dwg2dxf = find_libredwg_tool("dwg2dxf")
            if dwg2dxf:
                roundtrip_dxf = tmp_path / "roundtrip.dxf"
                rt_proc = subprocess.run(
                    [dwg2dxf, "-y", "-o", str(roundtrip_dxf), str(output_dwg)],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=timeout_s,
                )
                if rt_proc.returncode != 0 or not roundtrip_dxf.is_file():
                    detail = (rt_proc.stderr or rt_proc.stdout or "").strip()
                    raise RuntimeError(f"dwg2dxf failed (exit {rt_proc.returncode}): {detail}")
                rt_raw = roundtrip_dxf.read_bytes()
                if b"SECTION" not in rt_raw or b"EOF" not in rt_raw:
                    raise RuntimeError("dwg2dxf round-trip output is not a valid DXF stream")
                roundtrip_dxf_bytes = len(rt_raw)

    dwg_sha256 = hashlib.sha256(dwg_raw).hexdigest()
    manifest = {
        "kind": "oabm.sheet-dwg",
        "version": VERSION,
        "dwg_version": detected_version,
        "dwg_bytes": len(dwg_raw),
        "dwg_sha256": dwg_sha256,
        "dxf_bytes": len(dxf_raw),
        "dxf_sha256": dxf_sha256,
        "converter": "libredwg:dxf2dwg",
        "converter_version": converter_version,
        "dwgread_verified": dwgread_ok,
        "roundtrip_dxf_bytes": roundtrip_dxf_bytes,
    }
    return DwgArtifact(
        dwg=dwg_raw,
        version=detected_version,
        sha256=dwg_sha256,
        dxf_sha256=dxf_sha256,
        converter_version=converter_version,
        dwgread_ok=dwgread_ok,
        roundtrip_dxf_bytes=roundtrip_dxf_bytes,
        manifest_json=json.dumps(manifest, indent=2, sort_keys=True) + "\n",
    )


def dxf_file_to_dwg(
    input_path: str | Path,
    output_path: str | Path | None = None,
    *,
    version: str = DEFAULT_DWG_VERSION,
    verify_roundtrip: bool = True,
    timeout_s: int = 120,
) -> tuple[Path, DwgArtifact]:
    """Convert a DXF file on disk to a verified binary DWG file."""
    src = Path(input_path)
    if not src.is_file():
        raise FileNotFoundError(f"DXF input file not found: {src}")
    dst = Path(output_path) if output_path is not None else src.with_suffix(".dwg")
    artifact = dxf_bytes_to_dwg(
        src.read_bytes(),
        version=version,
        verify_roundtrip=verify_roundtrip,
        timeout_s=timeout_s,
    )
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(artifact.dwg)
    return dst, artifact


def sheet_to_dwg(
    drawing_set: Any,
    spec: Any,
    placements: Sequence[Any],
    *,
    version: str = DEFAULT_DWG_VERSION,
    verify_roundtrip: bool = True,
    **dxf_kwargs: Any,
) -> DwgArtifact:
    """Export a composed sheet through ``sheet_to_dxf`` and convert to DWG."""
    from .sheet_dxf import sheet_to_dxf

    dxf_artifact = sheet_to_dxf(drawing_set, spec, placements, **dxf_kwargs)
    return dxf_bytes_to_dwg(
        dxf_artifact.dxf,
        version=version,
        verify_roundtrip=verify_roundtrip,
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="oabm-dxf2dwg",
        description="Convert a DXF file to a verified binary DWG via GNU LibreDWG.",
    )
    parser.add_argument("input_dxf", help="Path to the source .dxf file")
    parser.add_argument("-o", "--output", help="Destination .dwg path (defaults to <input>.dwg)")
    parser.add_argument(
        "--version",
        default=DEFAULT_DWG_VERSION,
        help="Target DWG version (e.g. AC1024/r2010, AC1027/r2013, AC1032/r2018)",
    )
    parser.add_argument(
        "--no-verify",
        action="store_true",
        help="Skip dwgread/dwg2dxf round-trip verification (header magic is always checked)",
    )
    parser.add_argument("--manifest", help="Optional path to write JSON companion manifest")
    args = parser.parse_args(argv)

    try:
        dst, artifact = dxf_file_to_dwg(
            args.input_dxf,
            args.output,
            version=args.version,
            verify_roundtrip=not args.no_verify,
        )
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.manifest:
        manifest_path = Path(args.manifest)
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(artifact.manifest_json, encoding="utf-8")

    print(
        f"{dst} ({len(artifact.dwg)} bytes, {artifact.version}, "
        f"dwgread_ok={artifact.dwgread_ok}, sha256={artifact.sha256})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
