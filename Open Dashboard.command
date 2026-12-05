#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-only
# Double-click in Finder to start Mesh Radio Dashboard. Keep the Terminal window open while you use it.
exec /bin/sh "$(dirname -- "$0")/open-dashboard.sh" "$@"
