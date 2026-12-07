# SPDX-License-Identifier: GPL-3.0-only
"""Start an extracted release bundle with its own runtime and check that the dashboard answers.

Usage: python tests/smoke_bundle.py "path/to/Mesh Radio Dashboard"
"""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import quote, unquote
from urllib.request import ProxyHandler, Request, build_opener

PORT = 18801
LOCAL = build_opener(ProxyHandler({}))


def get(path, token=None):
    headers = {"X-Mesh-Token": token} if token else {}
    try:
        with LOCAL.open(Request(f"http://127.0.0.1:{PORT}{path}", headers=headers), timeout=2) as response:
            return response.status, response.read()
    except HTTPError as error:
        return error.code, error.read()


def main(package):
    package = Path(package).resolve()
    python = package / "runtime" / ("python.exe" if os.name == "nt" else "bin/python3")
    version = (package / "VERSION").read_text("ascii").strip()
    data = Path(tempfile.mkdtemp(prefix="mesh-dashboard-smoke-"))
    env = {**os.environ, "MESH_DASHBOARD_DATA": str(data), "MESH_DASHBOARD_PORT": str(PORT)}

    subprocess.run([python, "-c", "import bleak, meshcore, meshtastic, pubsub, serial; print('imports ok')"],
                   cwd=package, env=env, check=True)
    if os.name != "nt":
        assert any((package / "runtime" / "licenses").glob("LICENSE.*")), "The runtime licenses are missing."

    def address():
        return subprocess.run([python, package / "dashboard_launcher.py", "--print-url"], cwd=package, env=env,
                              check=True, capture_output=True, text=True).stdout.strip()

    url = address()
    assert url == f"http://127.0.0.1:{PORT}/", f"The key was offered before the dashboard proved it: {url}"

    bridge = subprocess.Popen([python, package / "bridge.py"], cwd=package, env=env)
    try:
        deadline = time.monotonic() + 60
        while True:
            try:
                if get("/api/health") == (200, b"Mesh Radio Dashboard"):
                    break
            except OSError:
                pass
            if bridge.poll() is not None or time.monotonic() > deadline:
                raise SystemExit("The bundled dashboard did not start.")
            time.sleep(0.5)
        url = address()
        assert url.startswith(f"http://127.0.0.1:{PORT}/#token="), url
        token = unquote(url.split("#token=", 1)[1])
        assert get("/api/dashboard-state")[0] == 401, "The API answered without the access key."
        library = "/api/channel-library?radio=" + quote("meshcore:ble:00:11:22:33:44:55", safe="")
        assert get(library)[0] == 401, "The channel library answered without the access key."
        status, body = get(library, token)
        assert status == 200 and json.loads(body)["saved"] == [], body
        status, body = get("/api/updates/status")
        assert status == 200 and "install_hint" not in json.loads(body), body
        status, body = get("/api/updates/status", token)
        assert status == 200 and json.loads(body)["current"] == version, body
        status, body = get("/")
        assert status == 200 and b"@@" not in body, "The page was not filled in."
        status, body = get("/vendor/leaflet/leaflet.js")
        assert status == 200 and body == (package / "vendor/leaflet/leaflet.js").read_bytes(), "The map library is missing."
        print(f"Bundle {version} started and answered on {sys.platform}.")
    finally:
        bridge.terminate()
        bridge.wait(timeout=15)


if __name__ == "__main__":
    main(sys.argv[1])
