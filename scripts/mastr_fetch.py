"""Download today's full MaStR bulk export with parallel HTTP range connections.

download.marktstammdatenregister.de throttles each connection, so open-mastr's
single-stream download is slow. This script puts the complete zip where
``Mastr().download(date="today")`` looks for it. open-mastr then finds every
table in the cached zip and skips its own download (``_find_missing_tables``
returns nothing, so ``download_xml_Mastr`` returns before any request).

URL and target path come from open-mastr's own helpers, in its fallback order,
so both tools agree on which export is "today's" and where it lives.

Usage:
    python scripts/mastr_fetch.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
import zipfile
import zlib
from datetime import datetime
from pathlib import Path

import requests
from open_mastr.utils.config import get_output_dir
from open_mastr.utils.helpers import parse_date_string
from open_mastr.xml_download.utils_download_bulk import USER_AGENT, gen_xml_download_url

# Measured 2026-11-19 on the 3.3 GB export: the server throttles per connection.
# 1 connection ~4.4 MiB/s, 4 parallel ranges ~14 MiB/s, 8 parallel ~12 MiB/s.
CONNECTIONS = 4

# Not ".part": open-mastr 1.1 builds its partial download in "<zip>.part", and
# aria2c's --continue would resume that unrelated file as if it were ours.
PART_SUFFIX = ".fetch"

HEAD_TIMEOUT_S = 30


def candidate_urls(date: str) -> list[str]:
    """Export URLs in the order open-mastr 1.1's ``download_xml_Mastr`` tries them.

    Today, yesterday (the export lands between 02:00 and 04:00), the previous
    and next MaStR version (the format switches twice a year), then the
    Stichtag archive.
    """
    when = datetime.strptime(date, "%Y%m%d").timetuple()
    yesterday = time.localtime(time.mktime(when) - 24 * 60 * 60)
    return [
        gen_xml_download_url(when),
        gen_xml_download_url(yesterday),
        gen_xml_download_url(when, use_version="before"),
        gen_xml_download_url(when, use_version="after"),
        gen_xml_download_url(when, use_stichtag=True),
    ]


def resolve_url(date: str) -> tuple[str, int]:
    """First candidate URL that exists, with its Content-Length in bytes."""
    headers = {"User-Agent": USER_AGENT}
    for url in candidate_urls(date):
        r = requests.head(url, headers=headers, allow_redirects=True, timeout=HEAD_TIMEOUT_S)
        if r.status_code == 404:
            continue
        # open-mastr only falls back on 404; anything else is a real failure.
        r.raise_for_status()
        return url, int(r.headers["Content-Length"])
    raise SystemExit(f"No MaStR export found for {date}; tried:\n  " + "\n  ".join(candidate_urls(date)))


def target_path(date: str) -> Path:
    """Where ``Mastr().download(date=...)`` reads and writes the zip (mastr.py, open-mastr 1.1)."""
    return Path(get_output_dir()) / "data" / "xml_download" / f"Gesamtdatenexport_{date}.zip"


def is_complete(path: Path, size: int) -> bool:
    """Cheap check: right size and a readable central directory.

    No CRC pass here: reading 3.3 GB costs about a minute, and every file that
    reaches this path already passed ``verify`` before it was renamed into place.
    """
    if not path.exists() or path.stat().st_size != size:
        return False
    try:
        with zipfile.ZipFile(path):
            return True
    except zipfile.BadZipFile:
        return False


def verify(part: Path, size: int) -> None:
    """Check a finished download. Keep a short file for resume, delete a corrupt one."""
    got = part.stat().st_size
    if got < size:
        raise SystemExit(f"{part}: {got} of {size} bytes. Kept for resume; rerun to continue.")
    try:
        if got != size:
            raise zipfile.BadZipFile(f"{got} bytes, server reports {size}")
        with zipfile.ZipFile(part) as zf:
            bad = zf.testzip()
        if bad is not None:
            raise zipfile.BadZipFile(f"CRC mismatch in {bad}")
    except (zipfile.BadZipFile, zlib.error, EOFError) as e:
        part.unlink()
        Path(f"{part}.aria2").unlink(missing_ok=True)
        raise SystemExit(f"{part} is corrupt ({e}); deleted. Rerun to download again.") from e


def prune_other_downloads(target: Path) -> None:
    """Delete other exports, as open-mastr does when today's zip is missing.

    open-mastr only clears the folder when the target is absent
    (``delete_xml_files_not_from_given_date``). Once this script has put the
    target in place that never happens, so old 3 GB zips would pile up.
    Files named after the target (our resumable part) survive.
    """
    for entry in target.parent.iterdir():
        if entry.name.startswith(target.name):
            continue
        if entry.is_dir():
            shutil.rmtree(entry)
        else:
            entry.unlink()


def download(url: str, size: int, target: Path) -> float:
    """Fetch ``url`` into ``target`` via a verified part file. Returns seconds taken."""
    aria2c = shutil.which("aria2c")
    if aria2c is None:
        raise SystemExit(
            "aria2c not found. Run `pixi install`; aria2 is a pixi dependency on "
            "osx and linux (conda-forge has no win-64 build)."
        )
    part = target.with_name(target.name + PART_SUFFIX)
    target.parent.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()
    rc = subprocess.run(
        [
            aria2c, url,
            f"--dir={part.parent}", f"--out={part.name}",
            f"--max-connection-per-server={CONNECTIONS}", f"--split={CONNECTIONS}",
            "--min-split-size=1M", "--continue=true", "--file-allocation=none",
            "--auto-file-renaming=false", "--allow-overwrite=true",
            f"--user-agent={USER_AGENT}", "--console-log-level=warn",
        ],
        check=False,
    ).returncode
    elapsed = time.perf_counter() - t0
    if rc != 0:
        raise SystemExit(f"aria2c exited with code {rc}. {part} kept; rerun to resume.")
    verify(part, size)
    os.replace(part, target)
    return elapsed


def main() -> None:
    # Same "today" as open-mastr: the calendar date in Europe/Berlin.
    date = parse_date_string("today")
    url, size = resolve_url(date)
    target = target_path(date)
    print(f"{url}\n  {size / 2**30:.2f} GiB -> {target}")
    if is_complete(target, size):
        print("  complete zip already present, nothing to download")
        return
    prune_other_downloads(target)
    elapsed = download(url, size, target)
    print(f"  done in {elapsed:.0f} s ({size / 2**20 / elapsed:.1f} MiB/s), CRC verified")


if __name__ == "__main__":
    main()
