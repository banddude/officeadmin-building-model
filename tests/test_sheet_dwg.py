"""Deterministic tests for the GNU LibreDWG DXF-to-DWG adapter."""
from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from oabm.drawings import sheet_dwg


def _fake_dwg(version: str = "AC1024", body: bytes = b"\x00" * 32) -> bytes:
    return version.encode("ascii") + body


def test_normalize_dwg_version_accepts_magic_and_release_alias():
    assert sheet_dwg.normalize_dwg_version("ac1024") == "AC1024"
    assert sheet_dwg.normalize_dwg_version("r2010") == "AC1024"
    assert sheet_dwg.normalize_dwg_version("AC1027") == "AC1027"
    assert sheet_dwg.normalize_dwg_version("r2013") == "AC1027"
    assert sheet_dwg.normalize_dwg_version("AC1032") == "AC1032"
    assert sheet_dwg.normalize_dwg_version("r2018") == "AC1032"


def test_normalize_dwg_version_rejects_unknown():
    with pytest.raises(ValueError, match="unsupported DWG version"):
        sheet_dwg.normalize_dwg_version("AC9999")
    with pytest.raises(ValueError, match="unsupported DWG version"):
        sheet_dwg.normalize_dwg_version("")


def test_verify_dwg_bytes_validates_magic_and_expected_version():
    payload = _fake_dwg("AC1024")
    assert sheet_dwg.verify_dwg_bytes(payload) == "AC1024"
    assert sheet_dwg.verify_dwg_bytes(payload, expected_version="r2010") == "AC1024"

    with pytest.raises(ValueError, match="mismatch"):
        sheet_dwg.verify_dwg_bytes(payload, expected_version="AC1032")
    with pytest.raises(ValueError, match="too short"):
        sheet_dwg.verify_dwg_bytes(b"AC1024")
    with pytest.raises(ValueError, match="invalid DWG header magic"):
        sheet_dwg.verify_dwg_bytes(b"  0\nSECTION\n  2\nHEADER\n")


def test_dxf_bytes_to_dwg_fails_closed_when_libredwg_missing(monkeypatch):
    monkeypatch.setattr(sheet_dwg, "find_libredwg_tool", lambda _name: None)
    with pytest.raises(RuntimeError, match="GNU LibreDWG"):
        sheet_dwg.dxf_bytes_to_dwg(b"0\nSECTION\n2\nHEADER\n0\nENDSEC\n0\nEOF\n")


def test_dxf_bytes_to_dwg_contract_with_stubbed_binaries(monkeypatch):
    fake_dxf = b"0\nSECTION\n2\nHEADER\n0\nENDSEC\n0\nEOF\n"
    fake_dwg = _fake_dwg("AC1027")
    tools = {
        "dxf2dwg": "/fake/bin/dxf2dwg",
        "dwgread": "/fake/bin/dwgread",
        "dwg2dxf": "/fake/bin/dwg2dxf",
    }
    monkeypatch.setattr(sheet_dwg, "find_libredwg_tool", lambda name: tools.get(name))

    def fake_run(cmd, **_kwargs):
        exe = Path(cmd[0]).name
        if "--version" in cmd:
            return SimpleNamespace(returncode=0, stdout=f"{exe} 0.15.9622\n", stderr="")
        if exe == "dxf2dwg":
            Path(cmd[cmd.index("-o") + 1]).write_bytes(fake_dwg)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if exe == "dwgread":
            return SimpleNamespace(returncode=0, stdout="ok", stderr="")
        if exe == "dwg2dxf":
            Path(cmd[cmd.index("-o") + 1]).write_bytes(fake_dxf)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(sheet_dwg.subprocess, "run", fake_run)

    artifact = sheet_dwg.dxf_bytes_to_dwg(fake_dxf, version="r2013")
    assert artifact.version == "AC1027"
    assert artifact.dwg == fake_dwg
    assert artifact.sha256 == hashlib.sha256(fake_dwg).hexdigest()
    assert artifact.dxf_sha256 == hashlib.sha256(fake_dxf).hexdigest()
    assert artifact.dwgread_ok is True
    assert artifact.roundtrip_dxf_bytes == len(fake_dxf)
    manifest = artifact.manifest()
    assert manifest["kind"] == "oabm.sheet-dwg"
    assert manifest["dwg_version"] == "AC1027"
    assert manifest["dwgread_verified"] is True


def test_live_libredwg_roundtrip_if_installed(tmp_path):
    if not sheet_dwg.find_libredwg_tool("dxf2dwg"):
        pytest.skip("dxf2dwg is not installed in this environment")
    ezdxf = pytest.importorskip("ezdxf")
    doc = ezdxf.new("R2010")
    doc.msp().add_line((0, 0), (100, 50))
    src = tmp_path / "synthetic.dxf"
    doc.saveas(src)

    dst, artifact = sheet_dwg.dxf_file_to_dwg(src, version="AC1024")
    assert dst.is_file()
    assert sheet_dwg.verify_dwg_bytes(artifact.dwg, expected_version="AC1024") == "AC1024"
    assert artifact.dwgread_ok is True or sheet_dwg.find_libredwg_tool("dwgread") is None
