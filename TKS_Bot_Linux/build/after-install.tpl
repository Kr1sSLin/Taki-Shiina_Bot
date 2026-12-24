#!/bin/sh
set -e

# Enable the setuid Chromium sandbox on distributions that support it.
for helper in '/opt/${sanitizedProductName}/chrome-sandbox' '/usr/lib/${executable}/chrome-sandbox'; do
  if [ -f "$helper" ]; then
    chown root:root "$helper"
    chmod 4755 "$helper"
  fi
done

# Expose `${executable}` command in PATH (custom afterInstall overrides electron-builder's default symlink).
if [ -x '/opt/${sanitizedProductName}/${executable}' ]; then
  ln -sf '/opt/${sanitizedProductName}/${executable}' '/usr/bin/${executable}'
fi

if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database -q /usr/share/applications >/dev/null 2>&1 || true
fi
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
  gtk-update-icon-cache -q -t -f /usr/share/icons/hicolor >/dev/null 2>&1 || true
fi

exit 0
