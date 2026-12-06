#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-only
# Start Mesh Radio Dashboard on macOS or Linux and open it in the default browser.
set -eu
APP_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PYTHON="$APP_DIR/runtime/bin/python3"
if [ ! -x "$PYTHON" ]; then
  echo "The bundled runtime is missing. Extract the entire download, then run this file from the extracted folder." >&2
  exit 1
fi
if [ "$(uname -s)" = Darwin ]; then
  # macOS quarantines downloaded files. Clear it so the bundled Python can start.
  xattr -dr com.apple.quarantine "$APP_DIR" 2>/dev/null || true
fi
exec "$PYTHON" -E -s "$APP_DIR/dashboard_launcher.py" --open-browser "$@"
