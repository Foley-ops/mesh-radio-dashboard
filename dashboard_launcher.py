# SPDX-License-Identifier: GPL-3.0-only
"""Start the saved dashboard version and switch only after a verified startup."""

import json
import msvcrt
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import time
from urllib.request import urlopen

from dashboard_updates import (
    APP_DIR, DATA_DIR, RESTART_EXIT_CODE, VERSION, UpdateError, package_path,
    version_number, write_atomic,
)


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
    return subprocess.Popen([package / "runtime" / "python.exe", package / "bridge.py"],
                            cwd=package, env=env, creationflags=subprocess.CREATE_NO_WINDOW)


def wait_until_healthy(process, port, target):
    deadline = time.monotonic() + 20
    while process.poll() is None and time.monotonic() < deadline:
        try:
            url = f"http://127.0.0.1:{port}/api/updates/status"
            with urlopen(url, timeout=1) as response:
                status = json.load(response)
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


def main():
    port = int(os.environ.get("MESH_DASHBOARD_PORT", "8765"))
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    lock_path = DATA_DIR / f"launcher-{port}.lock"
    with lock_path.open("a+b") as lock:
        if lock.tell() == 0:
            lock.write(b"\0")
            lock.flush()
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return
        marker = DATA_DIR / "current-version.txt"
        with TemporaryDirectory(prefix="handover-", dir=DATA_DIR) as temporary:
            request = Path(temporary) / "next-version"
            package = start_package(marker)
            process = launch(package, request)
            while process.wait() == RESTART_EXIT_CODE:
                package, process = switch(package, request, marker, port)


if __name__ == "__main__":
    main()
