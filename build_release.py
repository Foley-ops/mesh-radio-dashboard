# SPDX-License-Identifier: GPL-3.0-only
"""Build a self-contained Mesh Radio Dashboard download for one platform from a clean checkout."""

import argparse
import gzip
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import time
from urllib.request import urlopen
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from dashboard_platform import RELEASE_TARGETS  # noqa: E402

PACKAGE_NAME = "Mesh Radio Dashboard"
PYTHON_VERSION = "3.14"
WINDOWS_RUNTIME = (
    "https://www.python.org/ftp/python/3.14.10/python-3.14.10-embed-amd64.zip",
    "90905e64a840557d8c1bc4f5b74db3d7ee85e3ffb217611cac1c7813acea4159",
)
STANDALONE_URL = ("https://github.com/astral-sh/python-build-standalone/releases/download/20261201/"
                  "cpython-3.14.10%2B20261201-{triple}-install_only_stripped.tar.gz")
# The install_only runtimes leave out the licenses of the libraries built into Python. The full
# archive of the same build carries them, and only that folder is taken from it.
LICENSES_URL = ("https://github.com/astral-sh/python-build-standalone/releases/download/20261201/"
                "cpython-3.14.10%2B20261201-{triple}-pgo%2Blto-full.tar.zst")
# target: (triple, install_only digest, full archive digest)
STANDALONE_RUNTIMES = {
    "macos-arm64": ("aarch64-apple-darwin",
                    "3106ec6408d5b9ebbb759ca09a1206e5191223d571af57de5fb34fe8c30fa703",
                    "13d37d7bbf79bc42910e4a33e59e2c277ff83369da4246fcfbdea159daa066b5"),
    "macos-x64": ("x86_64-apple-darwin",
                  "644e71fbc22f61118444e0efaa3a20ef1d427c4ebe345916acded7f02f44d8ad",
                  "58f33d5bdcba770202a3f5d3f9275af8c6318bbb844947256a029f199af033df"),
    "linux-x64": ("x86_64-unknown-linux-gnu",
                  "5fb0ad8fb10728de5e0edc7d70b816263cbeed6760cea9d0bcd9846fd2039589",
                  "a302dcf98d9950dafdc2e724040f683957d776666d0a915e510b49d3809c607e"),
    "linux-arm64": ("aarch64-unknown-linux-gnu",
                    "c621a9b25eeca6cd6f5d0d7c5b555c3a5d6035703986b0e14625cc181e83a34c",
                    "ccd5f955a345ccb2071efc7bd25cffbca023128940743c111c7a2f91c1a549a8"),
}
# uv platform names for the wheels each runtime can load.
PACKAGE_PLATFORMS = {
    "windows-x64": "x86_64-pc-windows-msvc",
    "macos-arm64": "aarch64-apple-darwin",
    "macos-x64": "x86_64-apple-darwin",
    "linux-x64": "x86_64-manylinux_2_17",
    "linux-arm64": "aarch64-manylinux_2_17",
}
MACOS_DEPLOYMENT_TARGET = "11.0"
# Parts of the standalone runtime a headless bridge never uses. The terminfo database also holds
# names that differ only by case, which case-insensitive disks and the updater refuse.
RUNTIME_PRUNE = (
    "share/terminfo/", "share/man/", "include/", "lib/pkgconfig/", "lib/itcl", "lib/libtcl", "lib/libtk",
    "lib/tcl", "lib/thread", "lib/tk", "bin/idle", "bin/pip", "bin/pydoc", "bin/python3-config",
    f"bin/python{PYTHON_VERSION}-config", f"lib/python{PYTHON_VERSION}/ensurepip/",
    f"lib/python{PYTHON_VERSION}/idlelib/", f"lib/python{PYTHON_VERSION}/site-packages/pip",
    f"lib/python{PYTHON_VERSION}/tkinter/", f"lib/python{PYTHON_VERSION}/turtledemo/",
)
COMMON_FILES = (
    "LICENSE", "README.md", "VERSION", "bridge.py", "build_release.py", "channel_library.py",
    "dashboard_launcher.py", "dashboard_platform.py", "dashboard_store.py", "dashboard_updates.py",
    "index.html", "meshcore_ble.py", "meshcore_contacts.py", "meshcore_settings.py", "meshtastic_radio.py", "meshtastic_settings.py", "requirements.in", "requirements.txt",
    "vendor/leaflet/leaflet.js", "vendor/leaflet/leaflet.css", "vendor/leaflet/LICENSE",
)
LAUNCHERS = {
    "windows-x64": ("Open Dashboard.cmd",),
    "macos-arm64": ("Open Dashboard.command", "open-dashboard.sh"),
    "macos-x64": ("Open Dashboard.command", "open-dashboard.sh"),
    "linux-x64": ("open-dashboard.sh",),
    "linux-arm64": ("open-dashboard.sh",),
}
THIRD_PARTY_SOURCES = (
    ("meshtastic", "2.7.11", "41a8c84b577daff173d36db9fdbc8bf2c7228b58e580474e9f53802ed8ea7d4a"),
    ("certifi", "2026.11.20", "af1cb240a8133f105aa52684a3a3258339d7f2fd0bd4e2812698ff5cf5588c4e"),
)


def download(url, destination, expected_digest):
    digest = sha256()
    with urlopen(url, timeout=60) as response, destination.open("wb") as output:
        while chunk := response.read(1024 * 1024):
            digest.update(chunk)
            output.write(chunk)
    if digest.hexdigest() != expected_digest:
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


def install_packages(target, destination):
    """Install the hash-locked dependencies as the target platform's wheels."""
    env = {**os.environ, "MACOSX_DEPLOYMENT_TARGET": MACOS_DEPLOYMENT_TARGET}
    subprocess.run([
        "uv", "pip", "install", "--no-config", "--quiet", "--target", str(destination),
        "--python-platform", PACKAGE_PLATFORMS[target], "--python-version", PYTHON_VERSION,
        "--only-binary", ":all:", "--no-deps", "--require-hashes",
        "--index-url", "https://pypi.org/simple", "-r", str(ROOT / "requirements.txt"),
    ], check=True, env=env)
    scripts = destination / "bin"
    if scripts.is_dir():
        shutil.rmtree(scripts)


def add_windows_runtime(build_dir, bundle):
    zip_path = build_dir / "python-embed-amd64.zip"
    download(WINDOWS_RUNTIME[0], zip_path, WINDOWS_RUNTIME[1])
    runtime = bundle / "runtime"
    with ZipFile(zip_path) as archive:
        archive.extractall(runtime)
    (runtime / "python314._pth").write_text("python314.zip\n.\npackages\n..\n", encoding="ascii")
    install_packages("windows-x64", runtime / "packages")


def add_runtime_licenses(triple, digest, build_dir, runtime):
    archive_path = build_dir / "python-full.tar.zst"
    download(LICENSES_URL.format(triple=triple), archive_path, digest)
    folder = runtime / "licenses"
    folder.mkdir()
    with tarfile.open(archive_path, "r|zst") as archive:
        for member in archive:
            name = member.name.removeprefix("python/licenses/")
            if member.isfile() and name.startswith("LICENSE.") and "/" not in name:
                (folder / name).write_bytes(archive.extractfile(member).read())
    if not any(folder.iterdir()):
        raise ValueError(f"No license files found in the {triple} runtime archive")
    archive_path.unlink()


def add_standalone_runtime(target, build_dir, bundle):
    triple, digest, licenses_digest = STANDALONE_RUNTIMES[target]
    archive_path = build_dir / "python-standalone.tar.gz"
    download(STANDALONE_URL.format(triple=triple), archive_path, digest)
    unpacked = build_dir / "standalone"

    def keep(member, path):
        relative = member.name.removeprefix("python/")
        if relative.startswith(RUNTIME_PRUNE) or "/_tkinter." in relative:
            return None
        return tarfile.tar_filter(member, path)

    with tarfile.open(archive_path) as archive:
        archive.extractall(unpacked, filter=keep)
    runtime = bundle / "runtime"
    (unpacked / "python").rename(runtime)
    add_runtime_licenses(triple, licenses_digest, build_dir, runtime)
    install_packages(target, runtime / "lib" / f"python{PYTHON_VERSION}" / "site-packages")


def build_epoch():
    if os.environ.get("SOURCE_DATE_EPOCH"):
        return int(os.environ["SOURCE_DATE_EPOCH"])
    try:
        return int(subprocess.run(["git", "log", "-1", "--format=%ct"], cwd=ROOT, check=True,
                                  capture_output=True, text=True).stdout.strip())
    except (OSError, subprocess.CalledProcessError, ValueError):
        return int(time.time())


def entries(workspace):
    """List bundle paths in a stable order with normalized permissions."""
    for path in sorted(workspace.rglob("*"), key=lambda item: item.relative_to(workspace).as_posix()):
        name = path.relative_to(workspace).as_posix()
        if path.is_symlink():
            yield name, path, "link", 0o777
        elif path.is_dir():
            yield name, path, "dir", 0o755
        else:
            executable = path.stat().st_mode & 0o111 or path.name in {"open-dashboard.sh", "Open Dashboard.command"}
            yield name, path, "file", 0o755 if executable else 0o644


def write_zip(workspace, destination, epoch):
    stamp = time.gmtime(max(epoch, 315532800))[:6]
    with ZipFile(destination, "x", ZIP_DEFLATED, compresslevel=6) as archive:
        for name, path, kind, mode in entries(workspace):
            if kind == "link":
                raise ValueError(f"Windows bundles cannot contain links: {name}")
            if kind == "dir":
                continue
            info = ZipInfo(name, stamp)
            info.external_attr = (0o100000 | mode) << 16
            info.compress_type = ZIP_DEFLATED
            archive.writestr(info, path.read_bytes(), compresslevel=6)


def write_tar(workspace, destination, epoch):
    with destination.open("xb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=epoch) as zipped, \
            tarfile.open(fileobj=zipped, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for name, path, kind, mode in entries(workspace):
            info = tarfile.TarInfo(name)
            info.mtime, info.mode, info.uid, info.gid, info.uname, info.gname = epoch, mode, 0, 0, "", ""
            if kind == "link":
                info.type, info.linkname = tarfile.SYMTYPE, os.readlink(path)
                archive.addfile(info)
            elif kind == "dir":
                info.type = tarfile.DIRTYPE
                archive.addfile(info)
            else:
                info.size = path.stat().st_size
                with path.open("rb") as file:
                    archive.addfile(info, file)


def build(target, destination):
    if destination.exists():
        raise FileExistsError(destination)
    epoch = build_epoch()
    with TemporaryDirectory(prefix="mesh-dashboard-build-") as temporary:
        build_dir = Path(temporary)
        workspace = build_dir / "bundle"
        bundle = workspace / PACKAGE_NAME
        bundle.mkdir(parents=True)
        for filename in COMMON_FILES + LAUNCHERS[target]:
            (bundle / filename).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / filename, bundle / filename)
        if target == "windows-x64":
            add_windows_runtime(build_dir, bundle)
        else:
            add_standalone_runtime(target, build_dir, bundle)
        add_upstream_sources(bundle)
        if RELEASE_TARGETS[target][1] == ".zip":
            write_zip(workspace, destination, epoch)
        else:
            write_tar(workspace, destination, epoch)


def default_destination(target):
    version = (ROOT / "VERSION").read_text("ascii").strip()
    suffix, extension, _ = RELEASE_TARGETS[target]
    return ROOT / "dist" / f"Mesh-Radio-Dashboard-v{version}-{suffix}{extension}"


if __name__ == "__main__":
    if sys.version_info < (3, 14):
        raise SystemExit("Build with Python 3.14 or later, which can read the runtime's .tar.zst archives.")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", choices=sorted(RELEASE_TARGETS), help="Platform to build for")
    parser.add_argument("destination", type=Path, nargs="?", help="New archive to write (default: dist/…)")
    options = parser.parse_args()
    output = (options.destination or default_destination(options.target)).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    build(options.target, output)
    print(output)
