#!/usr/bin/env bash
#
# flash.sh — one entry point for JIDU root access, backup, and OpenWrt.
#
#   ./flash.sh                 verify the router -> unlock root SSH -> back it up
#   ./flash.sh check           can this unit be unlocked? (read-only, safe to run in bulk)
#   ./flash.sh unlock          root SSH only (persistent, survives reboots)
#   ./flash.sh backup          save device data; over root SSH when it is live
#   ./flash.sh download        detect the model, download + verify its OpenWrt images
#   ./flash.sh flash           backup, then download + install; SSH-first too
#   ./flash.sh detect          identify the model, change nothing
#   ./flash.sh breeze FILE     offline: rebuild a web-UI config backup with root
#                              SSH, for R2.0.19.0 and older builds (no router
#                              connection needed; see docs/BREEZE.md)
#
# Options:
#   --router URL    router base URL (default https://192.168.31.1)
#   --password P    router admin password (prompted if omitted)
#   --key PATH      Optional SSH key. A new unlock clears the root password
#                   whether or not a key is supplied, and installs persistent
#                   SSH. Existing root SSH is left as found. With breeze, the
#                   matching .pub is installed in the backup instead.
#   --root-password P  breeze only: root password to set (prompted if omitted)
#   --out PATH      breeze only: output file (default encrypted_backup_mod.tar.gz)
#   --address IP    local address the router should call back on (VPN/WSL)
#   --force         send the payloads even when check says NO (advanced);
#                   with breeze, replace an existing output file
#   -v, --verbose   show the per-command detail behind each method
#
# The router must be SET UP, not factory-fresh: a reset IDU keeps its API locked
# until the setup wizard is completed in the web UI. Reset it, finish the wizard
# (which sets the admin password), then run this and supply that password.
#
# On Linux and macOS, unlock/backup/flash may listen on port 80, which is
# privileged. If binding fails, run the affected command with sudo. On Linux you can instead
# allow unprivileged low ports for this boot:
#   sudo sysctl net.ipv4.ip_unprivileged_port_start=80
# On Windows, use .\flash.ps1 for unlock and backup: WSL2's default NAT cannot
# receive the router's callback. For OpenWrt downloads and flashing, use
# .\firmware\fwflash.ps1; see the README for model-specific commands.
#
# Only run against equipment you own or are explicitly authorised to test.
# Provided as is, without warranty, without liability — see the README.

set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROUTER="${ROUTER:-https://192.168.31.1}"
PASSWORD="${PASSWORD:-}"
KEY="${KEY:-}"
ADDRESS="${ADDRESS:-}"
ROOT_PASSWORD="${ROOT_PASSWORD:-}"
OUT="${OUT:-}"
FORCE=0
VERBOSE=0
NOBANNER=0
SSH_ONLY=0
CMD=""
BREEZE_FILE=""

# Progress prefixes: [*] working, [+] success, [-] failed.
say()  { printf '\033[1;34m[*]\033[0m %s\n' "$*"; }
bad()  { printf '\033[1;31m[-]\033[0m %s\n' "$*" >&2; }

usage() {
  sed -n '3,28p' "$0" | sed 's/^# \{0,1\}//'
}

while [ $# -gt 0 ]; do
  case "$1" in
    unlock|backup|download|flash|detect|check|breeze) CMD="$1"; shift ;;
    --router)   ROUTER="$2";   shift 2 ;;
    --password) PASSWORD="$2"; shift 2 ;;
    --key)      KEY="$2";      shift 2 ;;
    --root-password) ROOT_PASSWORD="$2"; shift 2 ;;
    --out)      OUT="$2";      shift 2 ;;
    --address)  ADDRESS="$2";  shift 2 ;;
    --force)    FORCE=1;       shift ;;
    -v|--verbose) VERBOSE=1;   shift ;;
    -h|--help)  usage; exit 0 ;;
    -*)
      bad "unknown option: $1"; usage; exit 2
      ;;
    *)
      if [ "$CMD" = "breeze" ] && [ -z "$BREEZE_FILE" ]; then
        BREEZE_FILE="$1"; shift
      else
        bad "unexpected argument: $1"; usage; exit 2
      fi
      ;;
  esac
done
[ -n "$CMD" ] || CMD="auto"

DETECTED_MODEL=""
DETECTED_FAMILY=""

# ---- an interpreter that has `requests` ---------------------------------- #
#
# urllib3 v2 requires OpenSSL 1.1.1+ and complains on anything else — which
# includes every Python Apple ships, linked against LibreSSL. This tool only
# ever talks to the router with verification off, so the still-maintained
# urllib3 1.x costs nothing and keeps the output clean.
tls_ok() {
  "$1" -c 'import ssl, sys
sys.exit(0 if ssl.OPENSSL_VERSION.startswith("OpenSSL ")
         and ssl.OPENSSL_VERSION_INFO >= (1, 1, 1) else 1)' >/dev/null 2>&1
}

deps_ok() {
  "$1" -c 'import ssl, sys
try:
    import requests, urllib3
except ImportError:
    sys.exit(1)
tls = (ssl.OPENSSL_VERSION.startswith("OpenSSL ")
       and ssl.OPENSSL_VERSION_INFO >= (1, 1, 1))
sys.exit(0 if tls or urllib3.__version__.startswith("1.") else 1)' >/dev/null 2>&1
}

PIN=""
tls_ok python3 || PIN="urllib3<2"

PY=""
if deps_ok python3; then
  PY="python3"
elif [ -x "$HERE/.venv/bin/python" ] && deps_ok "$HERE/.venv/bin/python"; then
  PY="$HERE/.venv/bin/python"
else
  say "installing dependencies into $HERE/.venv ..."
  python3 -m venv "$HERE/.venv" || { bad "could not create a venv"; exit 1; }
  "$HERE/.venv/bin/pip" -q install --upgrade pip requests $PIN || { bad "pip failed"; exit 1; }
  PY="$HERE/.venv/bin/python"
fi

# ---- ssh key ------------------------------------------------------------- #
# Optional, and never generated: a new unlock clears root's password with or without a key.

# ---- password ------------------------------------------------------------ #
# Asked for only by the web-API paths. A unit already reachable over root SSH is
# driven over that session and needs no admin password at all.
have_password() {
  [ -n "$PASSWORD" ] && return 0
  printf 'Router admin password: ' >&2
  read -rs PASSWORD
  echo >&2
  [ -n "$PASSWORD" ] || { bad "no password given"; exit 2; }
}

# breeze works on a file, never on the router, so it needs no admin password.
if [ "$CMD" = "breeze" ]; then
  [ -n "$BREEZE_FILE" ] || {
    bad "usage: ./flash.sh breeze <backup-file> [--root-password PW] [--key PATH]"
    exit 2
  }
fi

# -u keeps Python's output unbuffered: piped through the driver it would
# otherwise sit in a block buffer and make a slow login look like a hang.
idu() {
  local _args=( --router "$ROUTER" )
  if [ "$SSH_ONLY" -eq 1 ]; then
    _args+=( --ssh-only )
  else
    have_password
    _args+=( --password "$PASSWORD" )
  fi
  [ -n "$KEY" ] && _args+=( --key "$KEY" )
  [ -n "$ADDRESS" ] && _args+=( --address "$ADDRESS" )
  [ "$VERBOSE" -eq 1 ] && _args+=( --verbose )
  [ "$NOBANNER" -eq 1 ] && _args+=( --no-banner )
  # --force belongs to the unlock subcommand, so it goes after the command name.
  # backup's inner `idu unlock` still gets it.
  if [ "$FORCE" -eq 1 ] && [ "${1:-}" = "unlock" ]; then
    "$PY" -u "$HERE/idu.py" "${_args[@]}" "$@" --force
  else
    "$PY" -u "$HERE/idu.py" "${_args[@]}" "$@"
  fi
}

router_host() {
  local rest="${ROUTER#*//}"
  printf '%s\n' "${rest%%/*}" | cut -d: -f1
}

# Root SSH probe for units that were opened by other means (breeze restore,
# UART). An unlock runs `passwd -d root`, so dropbear accepts the "none" method;
# a key installed by unlock or breeze signs in with --key. Sets SSH_PROBE_MODEL.
SSH_PROBE_MODEL=""
stock_ssh_probe() {
  local host attempt out
  host="$(router_host)"
  [ -n "$host" ] || return 1
  SSH_PROBE_MODEL=""
  local common=( -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null
                 -o ConnectTimeout=8 -o LogLevel=ERROR -o BatchMode=yes )
  local attempts=( none )
  local pubkey=( "${common[@]}" )
  if [ -n "$KEY" ]; then
    [ -f "$KEY" ] || return 1
    attempts=( pubkey none )
    pubkey=( -i "$KEY" -o IdentitiesOnly=yes "${common[@]}" )
  fi
  for attempt in "${attempts[@]}"; do
    if [ "$attempt" = "pubkey" ]; then
      out="$(ssh "${pubkey[@]}" "root@$host" 'cat /tmp/deviceModel' 2>/dev/null)"
    else
      out="$(ssh -o PubkeyAuthentication=no -o PreferredAuthentications=none \
               "${common[@]}" "root@$host" 'cat /tmp/deviceModel' 2>/dev/null)"
    fi
    out="$(printf '%s' "$out" | tr -d '\r\n')"
    if [ -n "$out" ]; then
      SSH_PROBE_MODEL="$out"
      return 0
    fi
  done
  return 1
}

# Active wired interfaces and a DHCP refresh for them: after the unit has
# rebooted into OpenWrt its DHCP server is on 192.168.1.0/24, but the host can
# keep its old 192.168.31.x lease and never renumber by itself.
wired_active_ifaces() {
  if command -v networksetup >/dev/null 2>&1; then
    networksetup -listallhardwareports 2>/dev/null | awk '
      /^Hardware Port:/ { port = substr($0, 16) }
      /^Device:/ {
        if (tolower(port) ~ /wi-?fi|airport|bluetooth|thunderbolt bridge/) next
        print $2
      }' | while read -r d; do
        ifconfig "$d" 2>/dev/null | grep 'status: active' >/dev/null && echo "$d"
      done
  else
    for i in /sys/class/net/*; do
      [ -d "$i/wireless" ] && continue
      [ "$(cat "$i/operstate" 2>/dev/null)" = "up" ] || continue
      basename "$i"
    done
  fi
}

owrt_has_addr() {
  ifconfig "$1" 2>/dev/null | grep -E 'inet 192\.168\.1\.' >/dev/null 2>&1 && return 0
  ip -4 -o addr show "$1" 2>/dev/null | grep -E '192\.168\.1\.' >/dev/null 2>&1
}

refresh_dhcp_one() {
  local d="$1"
  if command -v ipconfig >/dev/null 2>&1; then
    ipconfig set "$d" DHCP >/dev/null 2>&1
  elif command -v dhclient >/dev/null 2>&1; then
    dhclient "$d" >/dev/null 2>&1
  fi
}

add_owrt_static() {
  local d="$1"
  if command -v networksetup >/dev/null 2>&1; then
    ifconfig "$d" alias 192.168.1.2 255.255.255.0 >/dev/null 2>&1
  else
    ip addr add 192.168.1.2/24 dev "$d" >/dev/null 2>&1
  fi
}

refresh_wired_dhcp() {
  local d
  for d in $(wired_active_ifaces); do refresh_dhcp_one "$d"; done
  sleep 2
}

# A previous attempt can stop after the unit has already rebooted into the
# OpenWrt initramfs (192.168.1.1) while the stock SSH is gone. Detect that so
# `flash` resumes at the sysupgrade step instead of trying to unlock a unit
# that no longer answers on the stock address. Sets OWRT_BOARD_MODEL/OWRT_IFACE.
OWRT_BOARD_MODEL=""
OWRT_IFACE=""
openwrt_initramfs_probe() {
  local json board rootfs iface bind
  OWRT_BOARD_MODEL=""
  OWRT_IFACE=""
  for iface in $(wired_active_ifaces) none; do
    bind=()
    if [ "$iface" != none ]; then
      # OpenWrt at 192.168.1.1 can easily sit behind another interface (a home
      # router on Wi-Fi is also 192.168.1.1). Give this wired link an address
      # on that subnet and bind the probe to it.
      if ! owrt_has_addr "$iface"; then
        refresh_dhcp_one "$iface"; sleep 2
        owrt_has_addr "$iface" || add_owrt_static "$iface" || true
      fi
      if ssh -o "BindInterface=$iface" -G 127.0.0.1 >/dev/null 2>&1; then
        bind=(-o "BindInterface=$iface")
      fi
    fi
    json="$(ssh "${bind[@]}" -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null \
              -o ConnectTimeout=6 -o BatchMode=yes -o LogLevel=ERROR \
              root@192.168.1.1 'ubus call system board' 2>/dev/null)" || continue
    [ -n "$json" ] || continue
    board="$(printf '%s\n' "$json" | sed -n 's/.*"board_name": *"\([^"]*\)".*/\1/p' | head -n1)"
    rootfs="$(printf '%s\n' "$json" | sed -n 's/.*"rootfs_type": *"\([^"]*\)".*/\1/p' | head -n1)"
    case "$rootfs" in initramfs|tmpfs) ;; *) continue ;; esac
    case "$board" in
      jiorouter,ax6000-jidu6101) OWRT_BOARD_MODEL=JIDU6101 ;;
      jiorouter,ax6000-jidu6j01) OWRT_BOARD_MODEL=JIDU6J01 ;;
      jiorouter,ax6000-jidu6j11) OWRT_BOARD_MODEL=JIDU6J11 ;;
      *) continue ;;
    esac
    OWRT_IFACE="$iface"
    return 0
  done
  return 1
}

describe() {
  have_password
  say "Connecting to ${ROUTER#*//}"
  local out
  if ! out="$(idu detect)"; then
    bad "could not take over the router. Usual causes:"
    bad "  * it is unreachable, or an admin session is already open;"
    bad "  * it is factory-reset - finish the setup wizard in the web UI first;"
    bad "  * the password is wrong (the router locks out after ~5 tries)."
    exit 1
  fi
  DETECTED_MODEL="$(printf '%s\n' "$out" | sed -n 's/^MODEL=//p' | tail -n 1)"
  DETECTED_FAMILY="$(printf '%s\n' "$out" | sed -n 's/^FAMILY=//p' | tail -n 1)"
  # MODEL=/FAMILY= are how this driver reads the family; the user gets the two
  # human-readable lines instead.
  printf '%s\n' "$out" | grep -v -e '^MODEL=' -e '^FAMILY='
  NOBANNER=1        # shown once, above - don't repeat it on every later call
}

firmware_model() {
  case "$DETECTED_MODEL" in
    JIDU6101) echo "6101" ;;
    JIDU6J01|JIDU6201|JIDU6401|JIDU6601|JIDU6701) echo "6j01" ;;
    JIDU6J11|JIDU6111|JIDU6411|JIDU6611|JIDU6711|JIDU6811|JIDU6911) echo "6j11" ;;
    *)
      bad "no OpenWrt image set is registered for model: ${DETECTED_MODEL:-unknown}"
      return 1
      ;;
  esac
}

run_firmware() {
  local action="$1" model host
  local flasher="$HERE/firmware/fwflash.sh"

  [ -x "$flasher" ] || {
    bad "missing firmware flasher: $flasher"
    return 1
  }

  model="$(firmware_model)" || return 1
  host="$("$PY" -c 'from urllib.parse import urlparse; import sys; print(urlparse(sys.argv[1]).hostname or sys.argv[1])' "$ROUTER")" \
    || { bad "could not parse router URL: $ROUTER"; return 1; }

  local args=( "$model" --router "$host" )
  [ "$VERBOSE" -eq 1 ] && args+=( --verbose )
  [ "$action" = "download" ] && args+=( --download-only )

  PASSWORD="$PASSWORD" KEY="$KEY" ADDRESS="$ADDRESS" \
    "$flasher" "${args[@]}"
}

case "$CMD" in
  detect)
    idu detect || exit 1
    ;;

  check)
    idu check
    exit $?
    ;;

  breeze)
    breeze_args=( "$BREEZE_FILE" )
    [ -n "$ROOT_PASSWORD" ] && breeze_args+=( --root-password "$ROOT_PASSWORD" )
    [ -n "$KEY" ] && breeze_args+=( --key "$KEY" )
    [ -n "$OUT" ] && breeze_args+=( --out "$OUT" )
    [ "$FORCE" -eq 1 ] && breeze_args+=( --force )
    "$PY" -u "$HERE/idu.py" breeze "${breeze_args[@]}" || exit 1
    ;;

  unlock)
    describe
    idu unlock || exit 1
    ;;

  backup)
    if stock_ssh_probe; then
      DETECTED_MODEL="$SSH_PROBE_MODEL"
      say "root SSH is live on $(router_host) - backing up over it, no web login"
      SSH_ONLY=1
      idu backup --outdir "$PWD" || exit 1
      exit 0
    fi
    describe
    idu unlock || exit 1
    idu backup --outdir "$PWD" || exit 1
    ;;

  download)
    describe
    run_firmware download || exit 1
    ;;

  flash)
    [ -x "$HERE/firmware/fwflash.sh" ] || {
      bad "missing firmware flasher: $HERE/firmware/fwflash.sh"
      exit 1
    }
    if stock_ssh_probe; then
      DETECTED_MODEL="$SSH_PROBE_MODEL"
      say "root SSH is live on $(router_host) - backing up, then flashing over it"
      firmware_model >/dev/null || exit 1
      SSH_ONLY=1
      idu backup --outdir "$PWD" || exit 1
      run_firmware flash || exit 1
      exit 0
    fi
    # Already in the temporary OpenWrt from an interrupted earlier run?
    # Continue with the permanent install instead of failing to unlock stock.
    refresh_wired_dhcp
    if openwrt_initramfs_probe; then
      DETECTED_MODEL="$OWRT_BOARD_MODEL"
      say "the unit is already in the OpenWrt initramfs at 192.168.1.1 - continuing with the install"
      firmware_model >/dev/null || exit 1
      run_firmware flash || exit 1
      exit 0
    fi
    describe
    firmware_model >/dev/null || exit 1
    say "Unlock enables persistent root SSH. If flashing fails, stock may remain unlocked."
    say "Backing up stock firmware before flashing..."
    idu unlock || exit 1
    idu backup --outdir "$PWD" || exit 1
    run_firmware flash || exit 1
    ;;

  auto)
    describe
    idu unlock || exit 1
    idu backup --outdir "$PWD" || exit 1
    ;;
esac
