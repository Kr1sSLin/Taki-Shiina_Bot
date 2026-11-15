#!/bin/sh
# Choose a Chromium sandbox mode before Electron starts.
set -eu

app_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
real_bin="$app_dir/@BIN_NAME@"

# WSL does not provide the kernel features required by Chromium's Linux sandbox.
if grep -qi microsoft /proc/version 2>/dev/null; then
  exec "$real_bin" --no-sandbox "$@"
fi

helper="$app_dir/chrome-sandbox"
if [ -f "$helper" ] && [ -u "$helper" ] && [ "$(stat -c %u "$helper")" = 0 ]; then
  exec "$real_bin" "$@"
fi

if command -v unshare >/dev/null 2>&1 && unshare -Ur true >/dev/null 2>&1; then
  exec "$real_bin" "$@"
fi

exec "$real_bin" --no-sandbox "$@"
