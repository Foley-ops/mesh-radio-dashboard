# syntax=docker/dockerfile:1
# SPDX-License-Identifier: GPL-3.0-only
# Mesh Radio Dashboard for Linux hosts. See compose.yaml and the README's Docker section.
FROM python:3.14.10-slim-trixie@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    MESH_DASHBOARD_HOST=0.0.0.0 \
    MESH_DASHBOARD_PORT=8765 \
    MESH_DASHBOARD_DATA=/data \
    MESH_DASHBOARD_DISTRIBUTION=docker

# Some radio libraries publish no 32-bit ARM builds, so say so before pip fails on them.
RUN case "$(uname -m)" in x86_64|aarch64) ;; \
      *) echo "Mesh Radio Dashboard needs a 64-bit Linux host (x64 or arm64), not $(uname -m)." >&2; exit 1 ;; \
    esac

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir --require-hashes --only-binary :all: --no-deps -r requirements.txt
COPY LICENSE README.md VERSION index.html bridge.py channel_library.py dashboard_launcher.py \
     dashboard_platform.py dashboard_store.py dashboard_updates.py meshcore_ble.py meshcore_contacts.py \
     meshcore_settings.py meshtastic_radio.py meshtastic_settings.py ./
COPY vendor/leaflet/leaflet.js vendor/leaflet/leaflet.css vendor/leaflet/LICENSE ./vendor/leaflet/

RUN groupadd --system --gid 10001 mesh \
    && useradd --system --uid 10001 --gid mesh --no-create-home --home-dir /data mesh \
    && mkdir /data && chown mesh:mesh /data && chmod 700 /data
USER mesh
VOLUME ["/data"]
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
    CMD ["python", "-c", "import os, sys, urllib.request as r; sys.exit(r.urlopen('http://127.0.0.1:' + os.environ['MESH_DASHBOARD_PORT'] + '/api/health', timeout=3).read() != b'Mesh Radio Dashboard')"]
CMD ["python", "bridge.py"]
