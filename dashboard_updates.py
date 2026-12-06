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
import tarfile
from tempfile import TemporaryDirectory
import threading
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zipfile import ZipFile

from dashboard_platform import DATA_DIR, DISTRIBUTION, LAUNCHER, RELEASE_TARGETS, TARGET, runtime_python


APP_DIR = Path(__file__).resolve().parent
VERSION = (APP_DIR / "VERSION").read_text("ascii").strip()
REPOSITORY = "rforesyth-alt/mesh-radio-dashboard"
RELEASES_URL = f"https://github.com/{REPOSITORY}/releases"
LATEST_URL = f"https://api.github.com/repos/{REPOSITORY}/releases/latest"
PACKAGE_NAME = "Mesh Radio Dashboard"
RESTART_EXIT_CODE = 42
MAX_DOWNLOAD = 128 * 1024 * 1024
MAX_EXPANDED = 512 * 1024 * 1024
MAX_FILES = 12000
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


def asset_name(tag, target):
    suffix, extension, _ = RELEASE_TARGETS[target]
    return f"Mesh-Radio-Dashboard-{tag}-{suffix}{extension}"


def parse_release(payload, target=TARGET):
    tag = payload.get("tag_name", "")
    if payload.get("draft") or payload.get("prerelease") or not isinstance(tag, str) or not tag.startswith("v"):
        raise UpdateError("GitHub did not return a stable release.")
    version = tag[1:]
    version_number(version)
    if target not in RELEASE_TARGETS:
        raise UpdateError("No dashboard release is published for this computer's platform.")
    name = asset_name(tag, target)
    url = f"{RELEASES_URL}/download/{tag}/{name}"
    for asset in payload.get("assets", []):
        if asset.get("name") != name or asset.get("state") != "uploaded":
            continue
        digest = asset.get("digest") or ""
        size = asset.get("size")
        if (asset.get("browser_download_url") == url and re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
                and type(size) is int and 0 < size <= MAX_DOWNLOAD):
            return Release(version, f"{RELEASES_URL}/tag/{tag}", url, digest.removeprefix("sha256:"), size)
    raise UpdateError(f"GitHub release {version} has no verified {RELEASE_TARGETS[target][0]} download.")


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
    except HTTPError as error:
        if error.code == 404:
            raise UpdateError("No dashboard release has been published on GitHub yet.") from error
        raise UpdateError("Could not read the latest release from GitHub. Try again later.") from error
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
        raise UpdateError("The downloaded update did not match GitHub's checksum.")


def safe_parts(name):
    """Split an archive member name, rejecting anything that could leave the package folder."""
    parts = PurePosixPath(name).parts
    if (not parts or parts[0] != PACKAGE_NAME or PurePosixPath(name).is_absolute()
            or "\\" in name or ":" in name
            or any(part in {".", ".."} or ntpath.isreserved(part) for part in parts)):
        raise UpdateError("The update contains an unsafe file path.")
    return parts


def check_unique(parts, seen):
    key = tuple(part.casefold() for part in parts)
    if key in seen:
        raise UpdateError("The update lists a file more than once.")
    seen.add(key)


def unpack_zip(archive, folder):
    with ZipFile(archive) as bundle:
        entries = bundle.infolist()
        if len(entries) > MAX_FILES or sum(entry.file_size for entry in entries) > MAX_EXPANDED:
            raise UpdateError("The update is larger than expected after extraction.")
        seen = set()
        checked = []
        for entry in entries:
            parts = safe_parts(entry.filename)
            if stat.S_ISLNK(entry.external_attr >> 16):
                raise UpdateError("The update contains an unsafe file path.")
            check_unique(parts, seen)
            checked.append((entry, parts))
        # Write nothing until every entry has passed the checks.
        for entry, parts in checked:
            destination = folder.joinpath(*parts)
            if entry.is_dir():
                destination.mkdir(parents=True, exist_ok=True)
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            with bundle.open(entry) as source, destination.open("xb") as output:
                shutil.copyfileobj(source, output, length=128 * 1024)


def unpack_tar(archive, folder):
    with tarfile.open(archive, "r:gz") as bundle:
        members = bundle.getmembers()
        if len(members) > MAX_FILES or sum(member.size for member in members) > MAX_EXPANDED:
            raise UpdateError("The update is larger than expected after extraction.")
        seen = set()
        for member in members:
            parts = safe_parts(member.name)
            if not (member.isfile() or member.isdir() or member.issym()):
                raise UpdateError("The update contains an unsupported file type.")
            if member.issym():
                target = PurePosixPath(member.linkname)
                if target.is_absolute() or "\\" in member.linkname or ":" in member.linkname:
                    raise UpdateError("The update contains an unsafe link.")
                resolved = []
                for part in PurePosixPath(*parts[:-1], target).parts:
                    if part == "..":
                        if not resolved:
                            raise UpdateError("The update contains an unsafe link.")
                        resolved.pop()
                    elif part != ".":
                        resolved.append(part)
                if not resolved or resolved[0] != PACKAGE_NAME:
                    raise UpdateError("The update contains an unsafe link.")
            check_unique(parts, seen)
        # The data filter also refuses links or paths that leave the folder and strips special bits.
        bundle.extractall(folder, filter="data")


def required_files(target):
    return ("VERSION", "bridge.py", "index.html", "dashboard_launcher.py", "dashboard_updates.py",
            "dashboard_platform.py", RELEASE_TARGETS[target][2],
            runtime_python(Path(), target).as_posix())


def unpack_release(archive, folder, version, target=TARGET):
    if RELEASE_TARGETS[target][1] == ".zip":
        unpack_zip(archive, folder)
    else:
        unpack_tar(archive, folder)
    package = folder / PACKAGE_NAME
    if (any(not (package / filename).is_file() for filename in required_files(target))
            or (package / "VERSION").read_text("ascii").strip() != version):
        raise UpdateError("The update could not be identified as the requested dashboard version.")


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
        archive = temporary / ("update" + RELEASE_TARGETS[TARGET][1])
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

    def install_hint(self):
        if DISTRIBUTION == "docker":
            return ("Download the new release's source code, copy your .env into its folder, "
                    "and run docker compose up -d --build there.")
        return f"Open the dashboard with {LAUNCHER} to install it here."

    def status(self):
        with self.condition:
            result = {"current": VERSION, "phase": self.phase, "target": self.target, "error": self.error}
        return {**result, "managed": self.request is not None, "pid": os.getpid(),
                "install_hint": self.install_hint(),
                "awaiting_activation": self.awaiting_activation(), "last_update": last_result(self.root)}

    def check(self):
        release = latest_release()
        return {"current": VERSION, "latest": release.version, "release_url": release.page,
                "available": version_number(release.version) > version_number(VERSION),
                "managed": self.request is not None, "install_hint": self.install_hint()}

    def start(self, target, confirm):
        if confirm is not True:
            raise UpdateError("Confirm the update before installing it.")
        if self.request is None:
            raise UpdateError(self.install_hint())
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
