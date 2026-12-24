#!/bin/sh
set -e

case "$1" in
  remove|purge|disappear)
    if [ -L '/usr/bin/${executable}' ]; then
      rm -f '/usr/bin/${executable}'
    fi
    ;;
esac

if command -v update-desktop-database >/dev/null 2>&1; then
  update-desktop-database -q /usr/share/applications >/dev/null 2>&1 || true
fi

exit 0
