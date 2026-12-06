# SPDX-License-Identifier: GPL-3.0-only
"""Platform details shared by the bridge, the launcher, and the updater."""

import hmac
import os
from pathlib import Path
import platform
import secrets
import sys
import time


def data_dir():
    override = os.environ.get("MESH_DASHBOARD_DATA")
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        return Path(os.environ["LOCALAPPDATA"]) / "MeshCoreDashboard"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "MeshCoreDashboard"
    xdg = os.environ.get("XDG_DATA_HOME", "")
    base = Path(xdg) if os.path.isabs(xdg) else Path.home() / ".local" / "share"
    return base / "MeshCoreDashboard"


DATA_DIR = data_dir()
DISTRIBUTION = os.environ.get("MESH_DASHBOARD_DISTRIBUTION", "")

# Release assets published for each platform: (asset suffix, archive extension, launcher file).
RELEASE_TARGETS = {
    "windows-x64": ("Windows-x64", ".zip", "Open Dashboard.cmd"),
    "macos-arm64": ("macOS-arm64", ".tar.gz", "Open Dashboard.command"),
    "macos-x64": ("macOS-x64", ".tar.gz", "Open Dashboard.command"),
    "linux-x64": ("Linux-x64", ".tar.gz", "open-dashboard.sh"),
    "linux-arm64": ("Linux-arm64", ".tar.gz", "open-dashboard.sh"),
}


def current_target():
    if os.name == "nt":
        return "windows-x64"
    machine = platform.machine().lower()
    arch = {"arm64": "arm64", "aarch64": "arm64", "x86_64": "x64", "amd64": "x64"}.get(machine)
    system = {"darwin": "macos", "linux": "linux"}.get(sys.platform)
    target = f"{system}-{arch}"
    return target if target in RELEASE_TARGETS else None


TARGET = current_target()
LAUNCHER = RELEASE_TARGETS[TARGET][2] if TARGET else "the dashboard launcher"


def runtime_python(package, target=TARGET):
    if target == "windows-x64":
        return package / "runtime" / "python.exe"
    return package / "runtime" / "bin" / "python3"


def make_private_dir(path):
    path.mkdir(parents=True, exist_ok=True, mode=0o700)


def match_folder_owner(path):
    """Running as root in a folder another user owns (Docker's Bluetooth add-on), keep files owned by that user."""
    if os.name == "nt" or os.geteuid() != 0 or not path.exists():
        return
    folder = path.parent.stat()
    if folder.st_uid != 0:
        os.chown(path, folder.st_uid, folder.st_gid)


def api_token(root=DATA_DIR):
    """Return this computer's dashboard access key, creating it on first use."""
    configured = os.environ.get("MESH_DASHBOARD_TOKEN", "").strip()
    if configured:
        if len(configured) < 16 or any(character.isspace() for character in configured):
            raise RuntimeError("MESH_DASHBOARD_TOKEN must be at least 16 characters without spaces.")
        return configured
    make_private_dir(root)
    path = root / "api-token"
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        # Another process may have created the file and not written it yet.
        for _ in range(20):
            try:
                token = path.read_text("ascii").strip()
            except PermissionError:
                raise RuntimeError(f"This account cannot read the dashboard access key in {path}. "
                                   "Give it back to this account or delete it, then restart.") from None
            if len(token) >= 32:
                match_folder_owner(path)
                return token
            time.sleep(0.05)
        raise RuntimeError(f"The dashboard access key in {path} is invalid. Delete it and restart.") from None
    token = secrets.token_urlsafe(32)
    with os.fdopen(descriptor, "w", encoding="ascii") as file:
        file.write(token + "\n")
    match_folder_owner(path)
    return token


def token_matches(supplied, expected):
    return isinstance(supplied, str) and hmac.compare_digest(supplied.encode(), expected.encode())
