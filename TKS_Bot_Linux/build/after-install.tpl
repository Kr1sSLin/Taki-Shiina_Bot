#!/bin/sh
set -e

# Enable the setuid Chromium sandbox on distributions that support it.
for helper in '/opt/TKS Desktop/chrome-sandbox' '/usr/lib/tks-desktop/chrome-sandbox'; do
  if [ -f "$helper" ]; then
    chown root:root "$helper"
    chmod 4755 "$helper"
  fi
done

exit 0
