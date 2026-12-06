# SPDX-License-Identifier: GPL-3.0-only
"""Build the self-contained dashboard ZIP from a clean checkout."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.request import urlopen
from zipfile import ZIP_DEFLATED, ZipFile


ROOT = Path(__file__).resolve().parent
RUNTIME_URL = "https://www.python.org/ftp/python/3.14.10/python-3.14.10-embed-amd64.zip"
RUNTIME_SHA256 = "90905e64a840557d8c1bc4f5b74db3d7ee85e3ffb217611cac1c7813acea4159"
SOURCE_FILES = (
    "LICENSE", "README.md", "Open Dashboard.cmd", "bridge.py", "build_windows_zip.py",
    "channel_library.py", "dashboard_store.py", "dashboard_launcher.py", "dashboard_updates.py", "index.html",
    "meshcore_ble.py", "meshcore_contacts.py", "meshtastic_radio.py", "requirements.txt", "VERSION",
)
THIRD_PARTY_SOURCES = (
    ("meshtastic", "2.7.11", "41a8c84b577daff173d36db9fdbc8bf2c7228b58e580474e9f53802ed8ea7d4a"),
    ("certifi", "2026.11.20", "af1cb240a8133f105aa52684a3a3258339d7f2fd0bd4e2812698ff5cf5588c4e"),
)


def download(url, destination, expected_digest):
    with urlopen(url, timeout=60) as response, destination.open("wb") as output:
        shutil.copyfileobj(response, output)
    with destination.open("rb") as file:
        if sha256(file.read()).hexdigest() != expected_digest:
            raise ValueError(f"Checksum mismatch for {destination.name}")


def add_upstream_sources(bundle):
    folder = bundle / "third-party-source"
    folder.mkdir()
    for package, version, checksum in THIRD_PARTY_SOURCES:
        with urlopen(f"https://pypi.org/pypi/{package}/{version}/json", timeout=30) as response:
            metadata = json.load(response)
        filename = f"{package}-{version}.tar.gz"
        source, = [item for item in metadata["urls"] if item["filename"] == filename]
        if not source["url"].startswith("https://files.pythonhosted.org/"):
            raise ValueError(f"Unexpected download host for {filename}")
        download(source["url"], folder / filename, checksum)


def add_runtime(build_dir, bundle):
    zip_path = build_dir / "python-embed-amd64.zip"
    download(RUNTIME_URL, zip_path, RUNTIME_SHA256)
    runtime = bundle / "runtime"
    with ZipFile(zip_path) as archive:
        archive.extractall(runtime)
    (runtime / "python314._pth").write_text("python314.zip\n.\npackages\n..\n", encoding="ascii")
    subprocess.run([
        sys.executable, "-m", "pip", "install", "--disable-pip-version-check",
        "--only-binary=:all:", "--no-deps", "--no-compile", "--platform", "win_amd64",
        "--implementation", "cp", "--python-version", "3.14", "--abi", "cp314",
        "--target", str(runtime / "packages"), "-r", str(ROOT / "requirements.txt"),
    ], check=True)
    script_dir = runtime / "packages" / "bin"
    if script_dir.is_dir():
        shutil.rmtree(script_dir)


def build(destination):
    if destination.exists():
        raise FileExistsError(destination)
    with TemporaryDirectory(prefix="mesh-dashboard-build-") as temporary:
        workspace = Path(temporary)
        bundle = workspace / "Mesh Radio Dashboard"
        bundle.mkdir()
        for filename in SOURCE_FILES:
            shutil.copyfile(ROOT / filename, bundle / filename)
        add_runtime(workspace, bundle)
        add_upstream_sources(bundle)
        with ZipFile(destination, "x", ZIP_DEFLATED, compresslevel=6) as archive:
            for file in sorted(bundle.rglob("*")):
                if file.is_file():
                    archive.write(file, file.relative_to(workspace).as_posix())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path, help="New ZIP file to write")
    build(parser.parse_args().destination.resolve())
