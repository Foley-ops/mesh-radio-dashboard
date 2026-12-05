# SPDX-License-Identifier: GPL-3.0-only
"""Start the saved dashboard version and switch only after a verified startup."""

import argparse
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
from urllib.parse import quote
from urllib.request import ProxyHandler, Request, build_opener
import webbrowser

from dashboard_platform import api_token, make_private_dir, runtime_python
from dashboard_updates import (
    APP_DIR, DATA_DIR, RESTART_EXIT_CODE, VERSION, UpdateError, package_path,
    version_number, write_atomic,
)

# Loopback checks must never go through a system or environment HTTP proxy.
LOCAL = build_opener(ProxyHandler({}))


def version_in(package):
    value = (package / "VERSION").read_text("ascii").strip()
    version_number(value)
    return value


def start_package(marker):
    try:
        chosen = marker.read_text("ascii").strip()
        saved = package_path(DATA_DIR, chosen)
        if version_number(chosen) >= version_number(VERSION) and version_in(saved) == chosen:
            return saved
    except (OSError, ValueError, UpdateError):
        pass
    return APP_DIR


def launch(package, request, activation=None):
    env = {**os.environ, "MESH_DASHBOARD_UPDATE_REQUEST": str(request)}
    env.pop("MESH_DASHBOARD_UPDATE_ACTIVATION", None)
    if activation is not None:
        env["MESH_DASHBOARD_UPDATE_ACTIVATION"] = str(activation)
    if os.name == "nt":
        return subprocess.Popen([runtime_python(package), package / "bridge.py"],
                                cwd=package, env=env, creationflags=subprocess.CREATE_NO_WINDOW)
    return subprocess.Popen([runtime_python(package), "-E", "-s", package / "bridge.py"], cwd=package, env=env)


def local_get(port, path):
    with LOCAL.open(Request(f"http://127.0.0.1:{port}{path}"), timeout=1) as response:
        return response.read(64 * 1024), response.headers


def dashboard_running(port):
    try:
        return local_get(port, "/api/health")[0] == b"Mesh Radio Dashboard"
    except OSError:
        return False


def dashboard_verified(port):
    """Check that the program on the port holds this computer's access key before sending the key to it."""
    challenge = secrets.token_hex(16)
    try:
        body, headers = local_get(port, f"/api/health?challenge={challenge}")
    except OSError:
        return False
    expected = hmac.new(api_token(DATA_DIR).encode(), challenge.encode(), hashlib.sha256).hexdigest()
    return body == b"Mesh Radio Dashboard" and hmac.compare_digest(headers.get("X-Mesh-Proof", ""), expected)


def wait_until_healthy(process, port, target):
    deadline = time.monotonic() + 20
    while process.poll() is None and time.monotonic() < deadline:
        try:
            status = json.loads(local_get(port, "/api/updates/status")[0])
            if (process.poll() is None and status.get("pid") == process.pid
                    and status.get("current") == target and status.get("awaiting_activation")):
                return True
        except (OSError, ValueError):
            pass
        time.sleep(0.3)
    return False


def stop_child(process):
    if process is not None and process.poll() is None:
        process.terminate()
        process.wait(timeout=10)


def restore_database(backup):
    database = DATA_DIR / "dashboard.sqlite3"
    # Neither bridge accepts writes here. Replace the failed version's database and its sidecars.
    work = database.with_suffix(".restore")
    shutil.copyfile(backup, work)
    for suffix in ("-wal", "-shm", "-journal"):
        database.with_name(database.name + suffix).unlink(missing_ok=True)
    work.replace(database)


def record_result(phase, target, current, message):
    try:
        write_atomic(DATA_DIR / "last-update.json", json.dumps({
            "phase": phase, "target": target, "current": current, "message": message,
        }))
    except OSError:
        pass


def switch(package, request, marker, port):
    current = version_in(package)
    target = None
    candidate = None
    marker_changed = False
    try:
        instructions = json.loads(request.read_text("utf-8"))
        request.unlink()
        target = instructions["version"]
        if version_number(target) <= version_number(current):
            raise UpdateError("Only newer versions can be installed.")
        backup_name = instructions["backup"]
        if Path(backup_name).name != backup_name or not backup_name.startswith(f"before-{target}-"):
            raise UpdateError("The update backup path is invalid.")
        backup = DATA_DIR / "backups" / backup_name / "dashboard.sqlite3"
        if not backup.is_file():
            raise UpdateError("The update backup is missing.")
        next_package = package_path(DATA_DIR, target)
        if version_in(next_package) != target:
            raise UpdateError("Update files are incomplete.")
        activation = request.with_name(f"activate-{target}")
        candidate = launch(next_package, request, activation)
        if not wait_until_healthy(candidate, port, target):
            raise UpdateError("The new version did not start.")
        write_atomic(marker, target + "\n")
        marker_changed = True
        activation.touch(exist_ok=False)
    except (KeyError, OSError, ValueError, UpdateError):
        stop_child(candidate)
        if candidate is not None:
            restore_database(backup)
        if marker_changed:
            write_atomic(marker, current + "\n")
        record_result("failed", target, current,
                      "The new version could not start. The previous version has been reopened.")
        return package, launch(package, request)
    record_result("installed", target, target, f"Dashboard updated to {target}.")
    return next_package, candidate


def dashboard_url(port, signed=True):
    url = f"http://127.0.0.1:{port}/"
    return f"{url}#token={quote(api_token(DATA_DIR), safe='')}" if signed else url


def open_browser(port):
    # Linux shows every account the browser's command line, so the key stays out of it there.
    # The page signs in by itself when the browser runs under this account.
    signed = not sys.platform.startswith("linux") and dashboard_verified(port)
    if not webbrowser.open(dashboard_url(port, signed)):
        print(f"Open this address in your browser: {dashboard_url(port)}", flush=True)


def open_when_ready(port, process):
    deadline = time.monotonic() + 30
    while process.poll() is None and time.monotonic() < deadline:
        if dashboard_running(port):
            print(f"Mesh Radio Dashboard is running at http://127.0.0.1:{port}/", flush=True)
            print("Keep this window open while you use the dashboard. Press Ctrl+C to stop it.", flush=True)
            open_browser(port)
            return
        time.sleep(0.3)
    print(f"The dashboard could not start on port {port}. Close any other service using it, then try again.",
          file=sys.stderr, flush=True)


class LauncherLock:
    """Hold an exclusive per-port lock so only one launcher manages the handover."""

    def __init__(self, path):
        self.file = path.open("a+b")

    def acquire(self):
        if self.file.tell() == 0:
            self.file.write(b"\0")
            self.file.flush()
        self.file.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        return True

    def close(self):
        self.file.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--open-browser", action="store_true", help="Open the dashboard once it is running.")
    parser.add_argument("--print-url", action="store_true", help="Print the signed-in dashboard address and exit.")
    options = parser.parse_args()
    port = int(os.environ.get("MESH_DASHBOARD_PORT", "8765"))
    make_private_dir(DATA_DIR)
    if options.print_url:
        # Only a dashboard that proves it holds the key gets an address carrying it.
        print(dashboard_url(port, signed=dashboard_verified(port)))
        return
    if options.open_browser and dashboard_running(port):
        if not dashboard_verified(port):
            raise SystemExit(f"Another program is using port {port}. Close it, then open the dashboard again.")
        open_browser(port)
        return
    lock = LauncherLock(DATA_DIR / f"launcher-{port}.lock")
    try:
        if not lock.acquire():
            if options.open_browser:
                open_browser(port)
            return
        marker = DATA_DIR / "current-version.txt"
        with TemporaryDirectory(prefix="handover-", dir=DATA_DIR) as temporary:
            request = Path(temporary) / "next-version"
            package = start_package(marker)
            process = launch(package, request)
            if options.open_browser:
                threading.Thread(target=open_when_ready, args=(port, process), daemon=True).start()
            try:
                while process.wait() == RESTART_EXIT_CODE:
                    package, process = switch(package, request, marker, port)
            except KeyboardInterrupt:
                if os.name != "nt":
                    # The bridge got the same Ctrl+C. Give it time to disconnect the radios.
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        pass
                stop_child(process)
    finally:
        lock.close()


if __name__ == "__main__":
    main()
