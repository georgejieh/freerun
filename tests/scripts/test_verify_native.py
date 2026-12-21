"""Tests for scripts/verify_native.py, without the network."""

import hashlib
from pathlib import Path

import pytest
import verify_native
from freerun.plugin.install import VerifiedAsset


def test_the_version_comes_from_the_asset_name() -> None:
    assert verify_native.version_of(Path("freerund-0.2.1-aarch64-pc-windows-msvc.zip")) == "0.2.1"
    assert verify_native.version_of(Path("freerund.zip")) is None


def test_a_checksum_mismatch_fails_before_any_request(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    zip_path = tmp_path / "freerund-0.2.1-x86_64-pc-windows-msvc.zip"
    zip_path.write_bytes(b"not the released zip")
    sums = tmp_path / "SHA256SUMS"
    sums.write_text(f"{'0' * 64}  {zip_path.name}\n")
    assert verify_native.main([str(zip_path), str(sums)]) == 1
    assert "checksum check failed" in capsys.readouterr().err


def test_a_verified_zip_exits_0(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    zip_path = tmp_path / "freerund.zip"
    zip_path.write_bytes(b"zip")
    digest = hashlib.sha256(b"zip").hexdigest()
    calls: list[tuple[Path, bytes, str]] = []

    def verified(path: Path, sums: bytes, version: str) -> VerifiedAsset:
        calls.append((path, sums, version))
        return VerifiedAsset(digest, b"MZ")

    monkeypatch.setattr(verify_native, "verify_asset", verified)
    sums = tmp_path / "SHA256SUMS"
    sums.write_bytes(b"sums\n")
    assert verify_native.main([str(zip_path), str(sums), "--version", "0.2.1"]) == 0
    assert calls == [(zip_path, b"sums\n", "0.2.1")]
    assert digest in capsys.readouterr().out
