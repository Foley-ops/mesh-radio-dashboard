# SPDX-License-Identifier: GPL-3.0-only
"""Download and stage a verified dashboard release without touching the live database."""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import ntpath
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import sys
from tempfile import TemporaryDirectory
import threading
import time
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zipfile import ZipFile


APP_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ["LOCALAPPDATA"]) / "MeshCoreDashboard"
VERSION = (APP_DIR / "VERSION").read_text("ascii").strip()
REPOSITORY = "rforesyth-alt/mesh-radio-dashboard"
RELEASES_URL = f"https://github.com/{REPOSITORY}/releases"
LATEST_URL = f"https://api.github.com/repos/{REPOSITORY}/releases/latest"
PACKAGE_NAME = "Mesh Radio Dashboard"
RESTART_EXIT_CODE = 42
MAX_DOWNLOAD = 128 * 1024 * 1024
MAX_EXPANDED = 384 * 1024 * 1024
MAX_FILES = 8000
HOSTS = {"api.github.com", "github.com", "release-assets.githubusercontent.com",
         "objects.githubusercontent.com"}


class UpdateError(RuntimeError):
    pass


@dataclass(frozen=True)
class Release:
    version: str
    page: str
    url: str
    digest: str
    size: int


def version_number(version):
    if not isinstance(version, str) or not re.fullmatch(r"(?:0|[1-9][0-9]{0,5})(?:\.(?:0|[1-9][0-9]{0,5})){2}", version):
        raise UpdateError("The release version is invalid.")
    return tuple(map(int, version.split(".")))


def package_path(root, version):
    version_number(version)
    return root / "versions" / version / PACKAGE_NAME


def parse_release(payload):
    tag = payload.get("tag_name", "")
    if payload.get("draft") or payload.get("prerelease") or not isinstance(tag, str) or not tag.startswith("v"):
        raise UpdateError("GitHub did not return a stable release.")
    version = tag[1:]
    version_number(version)
    asset_name = f"Mesh-Radio-Dashboard-{tag}-Windows-x64.zip"
    url = f"{RELEASES_URL}/download/{tag}/{asset_name}"
    for asset in payload.get("assets", []):
        if asset.get("name") != asset_name or asset.get("state") != "uploaded":
            continue
        digest = asset.get("digest") or ""
        size = asset.get("size")
        if (asset.get("browser_download_url") == url and re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
                and type(size) is int and 0 < size <= MAX_DOWNLOAD):
            return Release(version, f"{RELEASES_URL}/tag/{tag}", url, digest.removeprefix("sha256:"), size)
    raise UpdateError(f"GitHub release {version} has no verified Windows x64 ZIP.")


class GitHubRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if target.scheme != "https" or target.hostname not in HOSTS or target.username is not None:
            raise UpdateError("GitHub redirected the download to an unexpected address.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def github_open(url, accept):
    return build_opener(GitHubRedirect()).open(Request(url, headers={
        "Accept": accept, "User-Agent": "MeshRadioDashboard/" + VERSION,
    }), timeout=15)


def latest_release():
    try:
        with github_open(LATEST_URL, "application/vnd.github+json") as response:
            return parse_release(json.loads(response.read(1024 * 1024)))
    except (OSError, ValueError) as error:
        raise UpdateError("Could not read the latest release from GitHub. Check your internet connection and try again.") from error


def download_release(release, destination):
    digest = sha256()
    total = 0
    deadline = time.monotonic() + 120
    with github_open(release.url, "application/octet-stream") as response, destination.open("xb") as file:
        while chunk := response.read(128 * 1024):
            total += len(chunk)
            if total > release.size or time.monotonic() > deadline:
                raise UpdateError("The GitHub download exceeded its expected size or took too long.")
            digest.update(chunk)
            file.write(chunk)
    if total != release.size or digest.hexdigest() != release.digest:
        raise UpdateError("The downloaded ZIP did not match GitHub's checksum.")


def unpack_release(archive, folder, version):
    with ZipFile(archive) as bundle:
        entries = bundle.infolist()
        if len(entries) > MAX_FILES or sum(entry.file_size for entry in entries) > MAX_EXPANDED:
            raise UpdateError("The update ZIP is larger than expected after extraction.")
        seen = set()
        for entry in entries:
            name = entry.filename
            parts = PurePosixPath(name).parts
            if (not parts or parts[0] != PACKAGE_NAME or PurePosixPath(name).is_absolute()
                    or "\\" in name or any(part in {".", ".."} or ntpath.isreserved(part) for part in parts)
                    or stat.S_ISLNK(entry.external_attr >> 16)):
                raise UpdateError("The update ZIP contains an unsafe file path.")
            key = tuple(part.casefold() for part in parts)
            if key in seen:
                raise UpdateError("The update ZIP lists a file more than once.")
            seen.add(key)
            destination = folder.joinpath(*parts)
            if entry.is_dir():
                destination.mkdir(parents=True, exist_ok=True)
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            with bundle.open(entry) as source, destination.open("xb") as output:
                shutil.copyfileobj(source, output, length=128 * 1024)
    package = folder / PACKAGE_NAME
    required = ("VERSION", "bridge.py", "index.html", "dashboard_launcher.py",
                "dashboard_updates.py", "Open Dashboard.cmd", "runtime/python.exe")
    if (any(not (package / filename).is_file() for filename in required)
            or (package / "VERSION").read_text("ascii").strip() != version):
        raise UpdateError("The update ZIP could not be identified as the requested dashboard version.")


def extended_path(path):
    """Use Windows' extended-length paths while unpacking vendor packages."""
    if os.name != "nt":
        return path
    absolute = str(path.resolve())
    if absolute.startswith("\\\\?\\"):
        return path
    if absolute.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + absolute[2:])
    return Path("\\\\?\\" + absolute)


def stage_release(root, release):
    destination = package_path(root, release.version).parent
    if destination.exists():
        marker = destination / ".release-sha256"
        if marker.is_file() and marker.read_text("ascii").strip() == release.digest:
            return
        raise UpdateError("This version's installation folder already contains a different copy.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".staging-", dir=extended_path(destination.parent)) as temporary:
        temporary = Path(temporary)
        archive = temporary / "update.zip"
        download_release(release, archive)
        staged = temporary / "version"
        unpack_release(archive, staged, release.version)
        (staged / ".release-sha256").write_text(release.digest + "\n", encoding="ascii")
        staged.rename(extended_path(destination))


def write_atomic(path, text):
    work = path.with_name(path.name + ".tmp")
    work.write_text(text, encoding="utf-8")
    work.replace(path)


def last_result(root):
    try:
        return json.loads((root / "last-update.json").read_text("utf-8"))
    except (OSError, ValueError):
        return None


class UpdateManager:
    def __init__(self, root, request, activation, backup, restart):
        self.root = root
        self.request = request
        self.activation = activation
        self.backup = backup
        self.restart = restart
        self.condition = threading.Condition()
        self.operations = 0
        self.phase = "idle"
        self.target = None
        self.error = None

    def awaiting_activation(self):
        return self.activation is not None and not self.activation.exists()

    @contextmanager
    def operation(self):
        with self.condition:
            allowed = self.phase != "restarting" and not self.awaiting_activation()
            if allowed:
                self.operations += 1
        try:
            yield allowed
        finally:
            if allowed:
                with self.condition:
                    self.operations -= 1
                    self.condition.notify_all()

    def status(self):
        with self.condition:
            result = {"current": VERSION, "phase": self.phase, "target": self.target, "error": self.error}
        return {**result, "managed": self.request is not None, "pid": os.getpid(),
                "awaiting_activation": self.awaiting_activation(), "last_update": last_result(self.root)}

    def check(self):
        release = latest_release()
        return {"current": VERSION, "latest": release.version, "release_url": release.page,
                "available": version_number(release.version) > version_number(VERSION),
                "managed": self.request is not None}

    def start(self, target, confirm):
        if confirm is not True:
            raise UpdateError("Confirm the update before installing it.")
        if self.request is None:
            raise UpdateError("Start the dashboard with Open Dashboard.cmd to install updates.")
        if self.awaiting_activation():
            raise UpdateError("The dashboard is finishing an update.")
        if version_number(target) <= version_number(VERSION):
            raise UpdateError("This version is already installed or older.")
        with self.condition:
            if self.phase in {"downloading", "restarting"}:
                raise UpdateError("An update is already in progress.")
            self.phase, self.target, self.error = "downloading", target, None
        threading.Thread(target=self.install, args=(target,), daemon=True).start()

    def install(self, target):
        try:
            release = latest_release()
            if release.version != target:
                raise UpdateError("The latest release changed. Check for updates again.")
            stage_release(self.root, release)
            with self.condition:
                self.phase = "restarting"
                if not self.condition.wait_for(lambda: self.operations == 0, timeout=75):
                    raise UpdateError("Radio operations are still running. Try the update again when they finish.")
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
            backup = self.root / "backups" / f"before-{target}-{stamp}"
            backup.mkdir(parents=True)
            self.backup(backup / "dashboard.sqlite3")
            write_atomic(self.request, json.dumps({"version": target, "backup": backup.name}))
            self.restart()
        except Exception as error:
            print(f"Dashboard update failed: {type(error).__name__}", file=sys.stderr, flush=True)
            with self.condition:
                self.phase = "failed"
                self.error = str(error) if isinstance(error, UpdateError) else (
                    "The update could not be installed. Your current version is still running.")
