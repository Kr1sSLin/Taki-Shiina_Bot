#!/bin/sh
# Choose a Chromium sandbox mode and Wayland/X11 platform before Electron starts.
set -eu

self=$0
if command -v readlink >/dev/null 2>&1; then
  resolved=$(readlink -f -- "$self" 2>/dev/null || true)
  if [ -n "$resolved" ]; then
    self=$resolved
  fi
fi

app_dir=$(CDPATH= cd -- "$(dirname -- "$self")" && pwd)
real_bin="$app_dir/@BIN_NAME@"

# Pure Wayland sessions without XWayland ($DISPLAY unset) crash Chromium's default X11 Ozone backend.
if [ -z "${DISPLAY:-}" ] && [ -n "${WAYLAND_DISPLAY:-}" ] && [ -z "${ELECTRON_OZONE_PLATFORM_HINT:-}" ]; then
  export ELECTRON_OZONE_PLATFORM_HINT=auto
fi

# Strip incoming conflicting sandbox flags so runtime probing stays authoritative.
first=1
for arg in "$@"; do
  if [ "$first" = 1 ]; then
    set --
    first=0
  fi
  case "$arg" in
    --no-sandbox|--disable-setuid-sandbox) ;;
    *) set -- "$@" "$arg" ;;
  esac
done
if [ "$first" = 1 ]; then
  set --
fi

choose_mode() {
  forced=${TKS_SANDBOX:-auto}
  case "$forced" in
    suid|namespace|none)
      echo "$forced"
      return 0
      ;;
  esac

  # Chromium refuses to start as root without --no-sandbox.
  if [ "$(id -u)" = "0" ]; then
    echo "none"
    return 0
  fi

  # WSL does not provide the kernel features required by Chromium's Linux sandbox.
  if grep -qi microsoft /proc/version 2>/dev/null; then
    echo "none"
    return 0
  fi

  helper="$app_dir/chrome-sandbox"
  # Chromium's SetuidSandboxHost::PrependWrapper splits the helper path on ASCII whitespace.
  # Never select suid mode if the helper path contains whitespace, or zygote execvp will FATAL.
  helper_no_space=1
  case "$helper" in
    *[[:space:]]*) helper_no_space=0 ;;
  esac

  no_new_privs=0
  if grep -q '^NoNewPrivs:[[:space:]]*1$' /proc/self/status 2>/dev/null; then
    no_new_privs=1
  fi
  nosuid_mount=0
  if command -v findmnt >/dev/null 2>&1; then
    opts=$(findmnt -no OPTIONS -T "$app_dir" 2>/dev/null || true)
    case ",$opts," in
      *,nosuid,*) nosuid_mount=1 ;;
    esac
  fi

  if [ "$helper_no_space" = 1 ] && [ "$no_new_privs" = 0 ] && [ "$nosuid_mount" = 0 ] && [ -f "$helper" ] && [ -u "$helper" ] && [ "$(stat -c %u "$helper" 2>/dev/null || echo -1)" = "0" ]; then
    echo "suid"
    return 0
  fi

  if command -v unshare >/dev/null 2>&1 && unshare --user --map-root-user true >/dev/null 2>&1; then
    echo "namespace"
    return 0
  fi

  echo "none"
}

mode=$(choose_mode)
case "$mode" in
  suid)
    exec "$real_bin" "$@"
    ;;
  namespace)
    exec "$real_bin" --disable-setuid-sandbox "$@"
    ;;
  *)
    exec "$real_bin" --no-sandbox "$@"
    ;;
esac
