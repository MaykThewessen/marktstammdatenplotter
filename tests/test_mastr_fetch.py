"""Tests for scripts/mastr_fetch.py: URL fallback order and download verification.

No network: HEAD requests are faked, zips are built in tmp_path.
"""

from __future__ import annotations

import importlib.util
import os
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("mastr_fetch", REPO / "scripts" / "mastr_fetch.py")
mastr_fetch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mastr_fetch)

# Written out by hand, in open-mastr 1.1's download_xml_Mastr order, so a change
# in either the helper or upstream's URL scheme shows up here.
BASE = "https://download.marktstammdatenregister.de"
EXPECTED_ORDER = [
    f"{BASE}/Gesamtdatenexport_20261119_26.2.zip",  # today, current version
    f"{BASE}/Gesamtdatenexport_20261118_26.2.zip",  # yesterday
    f"{BASE}/Gesamtdatenexport_20261119_26.1.zip",  # previous version
    f"{BASE}/Gesamtdatenexport_20261119_27.1.zip",  # next version
    f"{BASE}/Stichtag/Gesamtdatenexport_20261119_26.2.zip",
]


def _fake_head(live_url: str | None, tried: list[str]):
    def head(url, **kwargs):
        tried.append(url)
        if url == live_url:
            return SimpleNamespace(status_code=200, headers={"Content-Length": "1234"},
                                   raise_for_status=lambda: None)
        return SimpleNamespace(status_code=404)
    return head


@pytest.mark.parametrize("live", range(len(EXPECTED_ORDER)))
def test_resolve_url_falls_back_in_open_mastr_order(monkeypatch, live: int) -> None:
    tried: list[str] = []
    monkeypatch.setattr(mastr_fetch.requests, "head", _fake_head(EXPECTED_ORDER[live], tried))
    assert mastr_fetch.resolve_url("20261119") == (EXPECTED_ORDER[live], 1234)
    assert tried == EXPECTED_ORDER[: live + 1]


def test_resolve_url_fails_when_no_export_exists(monkeypatch) -> None:
    monkeypatch.setattr(mastr_fetch.requests, "head", _fake_head(None, []))
    with pytest.raises(SystemExit, match="No MaStR export found"):
        mastr_fetch.resolve_url("20261119")


@pytest.fixture
def good_zip(tmp_path: Path) -> Path:
    path = tmp_path / "Gesamtdatenexport_20261119.zip.fetch"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("EinheitenWind.xml", os.urandom(20_000))
    return path


def test_verify_accepts_intact_zip(good_zip: Path) -> None:
    mastr_fetch.verify(good_zip, good_zip.stat().st_size)
    assert good_zip.exists()


def test_verify_keeps_short_file_for_resume(good_zip: Path) -> None:
    full = good_zip.stat().st_size
    with good_zip.open("r+b") as f:
        f.truncate(full // 2)
    with pytest.raises(SystemExit, match="Kept for resume"):
        mastr_fetch.verify(good_zip, full)
    assert good_zip.exists()


def test_verify_deletes_zip_with_bad_crc(good_zip: Path) -> None:
    control = Path(f"{good_zip}.aria2")
    control.touch()
    data = bytearray(good_zip.read_bytes())
    data[1000] ^= 0xFF  # inside the member data, past the 30-byte local header
    good_zip.write_bytes(data)
    with pytest.raises(SystemExit, match="corrupt"):
        mastr_fetch.verify(good_zip, len(data))
    assert not good_zip.exists()
    assert not control.exists()


def test_prune_keeps_only_files_of_the_target(tmp_path: Path) -> None:
    target = tmp_path / "Gesamtdatenexport_20261119.zip"
    keep = [target, Path(f"{target}.fetch"), Path(f"{target}.fetch.aria2")]
    drop = [tmp_path / "Gesamtdatenexport_20261118.zip", tmp_path / "Gesamtdatenexport_20261118.zip.part"]
    for p in keep + drop:
        p.touch()
    mastr_fetch.prune_other_downloads(target)
    assert sorted(tmp_path.iterdir()) == sorted(keep)
