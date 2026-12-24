#!/usr/bin/env bash
#
# fwflash.sh — fetch and flash an OpenWrt image for a JIDU router.
#
#   ./fwflash.sh 6j01            unlock if needed, then flash a JIDU6J01
#   ./fwflash.sh 6j11            unlock if needed, then flash a JIDU6J11
#   ./fwflash.sh 6j11 --smallbuffers
#                                ...using the reduced-buffer sysupgrade build
#   ./fwflash.sh 6j01 --download-only
#                                cache the images, flash nothing
#   ./fwflash.sh 6101            unlock if needed, then flash a JIDU6101
#
# Options:
#   --router HOST   stock unit address (default 192.168.31.1)
#   --key PATH      SSH private key used for stock root SSH and automatic unlock
#   --cache DIR     where images are kept (default ./downloads, next to this script)
#   --image PATH    use a local sysupgrade file instead of downloading one
#   --image-sha256 HEX
#                   the sha256 of --image; without it you must still confirm
#   --smallbuffers  6j11 only: flash the small-buffers sysupgrade build
#   --download-only cache the images and stop
#   --dry-run       print what would run, touch nothing
#   --yes           skip the confirmation prompt
#   -v, --verbose   show the per-command detail
#
# Images land in ./downloads/<model>/ next to this script and stay there. On the
# next run anything already present is reused, so nothing is downloaded twice.
# Every file is checked against the sha256 in manifest.json before use, including
# files already on disk, so a corrupt or half-written download is never flashed.
#
# If the unit has no root SSH yet, this runs the unlocker in the repo root
# (./flash.sh unlock) and asks for the router admin password - so the whole
# install is one command. Back the unit up if you can: ./flash.sh backup keeps a
# copy of every partition, and flashing is not reversible over the network.
#
# Only run against equipment you own or are explicitly authorised to test.
# Provided as is, without warranty, without liability — see the README.

set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MANIFEST="$HERE/manifest.json"
STOCK="192.168.31.1"
OPENWRT="192.168.1.1"
CACHE="$HERE/downloads"
KEY="${KEY:-}"
IMAGE=""
IMAGE_SHA=""
MODEL=""
SMALLBUFFERS=0
DOWNLOAD_ONLY=0
DRY_RUN=0
ASSUME_YES=0
VERBOSE=0

say()  { printf '\033[1;34m[*]\033[0m %s\n' "$*"; }
ok()   { printf '\033[1;32m[+]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[!]\033[0m %s\n' "$*"; }
bad()  { printf '\033[1;31m[-]\033[0m %s\n' "$*" >&2; }
die()  { bad "$*"; exit 1; }

usage() { sed -n '3,33p' "$0" | sed 's/^# \{0,1\}//'; }

while [ $# -gt 0 ]; do
  case "$1" in
    6j01|6j11|6101)  MODEL="$1"; shift ;;
    --router)        STOCK="$2"; shift 2 ;;
    --key)           KEY="$2"; shift 2 ;;
    --cache)         CACHE="$2"; shift 2 ;;
    --image)         IMAGE="$2"; shift 2 ;;
    --image-sha256)  IMAGE_SHA="$2"; shift 2 ;;
    --smallbuffers)  SMALLBUFFERS=1; shift ;;
    --download-only) DOWNLOAD_ONLY=1; shift ;;
    --dry-run)       DRY_RUN=1; shift ;;
    --yes|-y)        ASSUME_YES=1; shift ;;
    -v|--verbose)    VERBOSE=1; shift ;;
    -h|--help)       usage; exit 0 ;;
    *)               bad "unknown argument: $1"; usage; exit 2 ;;
  esac
done

[ -n "$MODEL" ] || { usage; exit 2; }
command -v python3 >/dev/null || die "python3 is required (it reads the manifest)"

# One hash tool, picked once. Fail loudly instead of comparing empty strings.
if command -v sha256sum >/dev/null; then
  SHA_CMD=(sha256sum)
elif command -v shasum >/dev/null; then
  SHA_CMD=(shasum -a 256)
else
  die "sha256sum or shasum is required to verify the images"
fi
sha_of() { "${SHA_CMD[@]}" "$1" 2>/dev/null | awk '{print $1}'; }

# --- manifest ---------------------------------------------------------------
# One line per image: role|name|sha256|size|url
manifest_rows() {
  python3 - "$MANIFEST" "$MODEL" <<'PY'
import json, sys
path, model = sys.argv[1], sys.argv[2]
data = json.load(open(path))
entry = data["models"].get(model)
if entry is None:
    sys.exit(f"model {model} is not in the manifest")
for role, img in entry["images"].items():
    print("|".join([role, img["name"], img["sha256"], str(img["size"]), img["url"]]))
PY
}

manifest_field() {
  python3 - "$MANIFEST" "$MODEL" "$1" <<'PY'
import json, sys
data = json.load(open(sys.argv[1]))
print(data["models"][sys.argv[2]].get(sys.argv[3], ""))
PY
}

manifest_aliases() {
  python3 - "$MANIFEST" "$MODEL" <<'PY'
import json, sys
data = json.load(open(sys.argv[1]))
for alias in data["models"][sys.argv[2]].get("aliases", []):
    print(alias)
PY
}

rows="$(manifest_rows)" || die "cannot read $MANIFEST for $MODEL"

image_line() { printf '%s\n' "$rows" | awk -F'|' -v r="$1" '$1==r'; }
has_role()   { printf '%s\n' "$rows" | awk -F'|' -v r="$1" '$1==r{found=1} END{exit !found}'; }

TITLE="$(manifest_field title)"
DEST="$CACHE/$MODEL"

say "$TITLE"
say "images: $DEST"

if [ "$DRY_RUN" = 0 ]; then
  mkdir -p "$DEST" || die "cannot create $DEST"
fi

# --- cache ------------------------------------------------------------------
have_image() {  # role -> prints path on stdout, 0 if already cached and verified
  local line role name sha size url path
  line="$(image_line "$1")"; [ -n "$line" ] || return 1
  IFS='|' read -r role name sha size url <<<"$line"
  path="$DEST/$name"
  [ -f "$path" ] || return 1
  if [ "$(sha_of "$path")" = "$sha" ]; then echo "$path"; return 0; fi
  if [ "$DRY_RUN" = 1 ]; then
    warn "cached $name does not match the manifest (a real run would replace it)" >&2
  else
    warn "cached $name does not match the manifest, re-downloading" >&2
    rm -f "$path"
  fi
  return 1
}

fetch_image() {
  local role="$1" line name sha size url path part
  line="$(image_line "$role")"
  [ -n "$line" ] || die "the manifest has no '$role' image for $MODEL"
  IFS='|' read -r role name sha size url <<<"$line"
  path="$DEST/$name"

  if got="$(have_image "$role")"; then
    ok "$name (cached)" >&2
    printf '%s\n' "$got"
    return 0
  fi

  part="$path.part"
  say "downloading $name ($((size / 1048576)) MiB)" >&2
  if [ "$DRY_RUN" = 1 ]; then
    printf '    would run: curl -fL --retry 3 -C - -o %s %s\n' "$part" "$url" >&2
    printf '%s\n' "$path"
    return 0
  fi
  if command -v curl >/dev/null; then
    curl -fL --retry 3 --retry-delay 2 -C - -o "$part" "$url" >&2 || { rm -f "$part"; die "download failed: $url"; }
  else
    wget -q -O "$part" "$url" || { rm -f "$part"; die "download failed: $url"; }
  fi
  [ "$(sha_of "$part")" = "$sha" ] || { rm -f "$part"; die "$name: sha256 mismatch, refusing to use it"; }
  mv "$part" "$path"
  ok "$name (verified)" >&2
  printf '%s\n' "$path"
}

# --- what do we need? -------------------------------------------------------
FACTORY_PATH=""
SYSUPGRADE_PATH=""

if [ -n "$IMAGE" ]; then
  [ -f "$IMAGE" ] || die "no such file: $IMAGE"
  SYSUPGRADE_PATH="$(cd "$(dirname "$IMAGE")" && pwd)/$(basename "$IMAGE")"
  if [ -n "$IMAGE_SHA" ]; then
    [ "$(sha_of "$SYSUPGRADE_PATH")" = "$IMAGE_SHA" ] \
      || die "$IMAGE: sha256 mismatch, refusing to use it"
    ok "$(basename "$IMAGE") (matches the hash you supplied)"
  else
    warn "$(basename "$IMAGE") is not checked against the manifest"
    printf '    its sha256 is %s\n' "$(sha_of "$SYSUPGRADE_PATH")"
    ASSUME_YES=0   # a hand-picked image always gets the typed confirmation
  fi
fi

if [ "$DOWNLOAD_ONLY" = 0 ]; then
  has_role factory || die "the manifest has no factory image for $MODEL"
fi

FACTORY_PATH="$(fetch_image factory)" || exit 1

if [ -z "$SYSUPGRADE_PATH" ]; then
  if [ "$MODEL" = "6j11" ] && [ "$SMALLBUFFERS" = 1 ]; then
    SYSUPGRADE_PATH="$(fetch_image smallbuffers)" || exit 1
  else
    SYSUPGRADE_PATH="$(fetch_image sysupgrade)" || exit 1
  fi
fi

# The TFTP images are not needed for the SSH method, but people ask for them.
if [ "$DOWNLOAD_ONLY" = 1 ] && has_role initramfs; then
  fetch_image initramfs >/dev/null || exit 1
fi

if [ "$DOWNLOAD_ONLY" = 1 ]; then
  ok "cached in $DEST"
  exit 0
fi

# --- flash ------------------------------------------------------------------
if [ "$(manifest_field flasher)" != "True" ]; then
  warn "there is no SSH flasher for $MODEL: the documented route is UART + TFTP"
  warn "images are cached in $DEST; see docs/models/ for the install route"
  exit 2
fi

printf '\n'
say "about to flash:"
printf '      unit      %s (stock) -> %s (OpenWrt)\n' "$STOCK" "$OPENWRT"
printf '      model     %s\n' "$MODEL"
printf '      factory   %s\n' "$(basename "$FACTORY_PATH")"
printf '      sysupgrade %s\n' "$(basename "$SYSUPGRADE_PATH")"
printf '\n'
if [ "$ASSUME_YES" = 0 ] && [ "$DRY_RUN" = 0 ]; then
  printf 'This overwrites the boot chain and cannot be undone over the network.\n'
  printf 'Type the model (%s) to continue: ' "$MODEL"
  read -r answer
  [ "$answer" = "$MODEL" ] || die "aborted"
fi

# The OpenWrt side is a device that has just booted a fresh initramfs: it makes a
# new host key every time, and 192.168.1.1 is an address other units may have
# used. Give it its own known_hosts file so a stale key can never block it.
if [ "$DRY_RUN" = 1 ]; then
  STOCK_KNOWN_HOSTS=/dev/null
  OWRT_KNOWN_HOSTS=/dev/null
  FINAL_KNOWN_HOSTS=/dev/null
  SSH_ERR=/dev/null
else
  STOCK_KNOWN_HOSTS="$(mktemp "${TMPDIR:-/tmp}/jidu-stock-kh.XXXXXX")" || die "cannot create a temp file"
  OWRT_KNOWN_HOSTS="$(mktemp "${TMPDIR:-/tmp}/jidu-kh.XXXXXX")" || die "cannot create a temp file"
  FINAL_KNOWN_HOSTS="$(mktemp "${TMPDIR:-/tmp}/jidu-final-kh.XXXXXX")" || die "cannot create a temp file"
  SSH_ERR="$(mktemp "${TMPDIR:-/tmp}/jidu-err.XXXXXX")" || die "cannot create a temp file"
  trap 'rm -f "$STOCK_KNOWN_HOSTS" "$OWRT_KNOWN_HOSTS" "$FINAL_KNOWN_HOSTS" "$SSH_ERR"; drop_openwrt_static "${LINK_IFACE:-}"' EXIT
fi

SSH=(ssh -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="$STOCK_KNOWN_HOSTS" \
         -o ConnectTimeout=10 "root@$STOCK")
SCP=(scp -O -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="$STOCK_KNOWN_HOSTS")
if [ -n "$KEY" ]; then
  [ -f "$KEY" ] || die "no SSH key at $KEY"
  SSH=(ssh -i "$KEY" -o IdentitiesOnly=yes -o BatchMode=yes \
           -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="$STOCK_KNOWN_HOSTS" \
           -o ConnectTimeout=10 "root@$STOCK")
  SCP=(scp -O -i "$KEY" -o IdentitiesOnly=yes -o BatchMode=yes \
           -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="$STOCK_KNOWN_HOSTS")
fi
SSH_NEW=(ssh -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="$OWRT_KNOWN_HOSTS" \
             -o LogLevel=ERROR -o ConnectTimeout=5 "root@$OPENWRT")
SCP_NEW=(scp -O -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="$OWRT_KNOWN_HOSTS" \
             -o LogLevel=ERROR)
SSH_FINAL=(ssh -o StrictHostKeyChecking=accept-new -o UserKnownHostsFile="$FINAL_KNOWN_HOSTS" \
               -o LogLevel=ERROR -o ConnectTimeout=5 "root@$OPENWRT")

# Unbound definitions kept aside: a probe bound to one interface must not leak
# its binding into the next resume candidate, or into the stock path after it.
SSH_NEW_BASE=("${SSH_NEW[@]}")
SCP_NEW_BASE=("${SCP_NEW[@]}")
SSH_FINAL_BASE=("${SSH_FINAL[@]}")

# 192.168.1.1 is a very common LAN address. If the machine running this script
# also reaches some other router there (a second unit on the home network, a
# lab box behind the main gateway), that router answers while the unit we just
# wrote has not renumbered yet, and the fingerprint check would fail against it
# - safely, but after the stock slot was already replaced. So do not talk to
# $OPENWRT until the interface that carried the stock connection has an address
# on the OpenWrt subnet.
#
# The interface has to be recorded while the stock unit still answers: once the
# unit reboots, $STOCK is gone and a route lookup returns the machine's default
# interface instead (which is what a second router would sit behind).
LINK_IFACE=""

note_stock_link() {
  [ -n "$LINK_IFACE" ] && return 0
  LINK_IFACE="$(route -n get "$STOCK" 2>/dev/null | awk '/interface:/{print $2}')"   # macOS
  [ -n "$LINK_IFACE" ] || LINK_IFACE="$(ip route get "$STOCK" 2>/dev/null \
                              | sed -n 's/.* dev \([^ ]*\).*/\1/p' | head -n 1)"
  bind_openwrt_iface "$LINK_IFACE"
}

stock_link() {
  local iface addr
  note_stock_link
  iface="$LINK_IFACE"
  [ -n "$iface" ] || return 0   # unknown: keep the old behaviour
  addr="$(ifconfig "$iface" 2>/dev/null | awk '/inet /{print $2}')"
  [ -n "$addr" ] || addr="$(ip -4 -o addr show "$iface" 2>/dev/null \
                            | awk '{print $4}' | cut -d/ -f1)"
  # The interface can hold several addresses; only one on the OpenWrt subnet
  # means the unit has renumbered. A single non-matching address still fails.
  printf '%s\n' "${addr:-}" | grep -Eq '^192\.168\.1\.' && return 0
  return 1
}

# Bind the OpenWrt-side ssh/scp to the interface that carried the stock
# connection when the local ssh supports it: 192.168.1.1 is a very common LAN
# address and some other device may sit there on a different interface.
# Every call rebuilds the arrays from the unbound definition, so passing another
# interface - or none - replaces the previous choice instead of keeping it.
bind_openwrt_iface() {
  local iface="$1" n
  SSH_NEW=("${SSH_NEW_BASE[@]}")
  SCP_NEW=("${SCP_NEW_BASE[@]}")
  SSH_FINAL=("${SSH_FINAL_BASE[@]}")
  OWRT_BOUND=0
  [ -n "$iface" ] || return 0
  ssh -o "BindInterface=$iface" -G 127.0.0.1 >/dev/null 2>&1 || return 0
  # insert before the host argument (the last element of the ssh arrays)
  n=${#SSH_NEW[@]}
  SSH_NEW=("${SSH_NEW[@]:0:n-1}" -o "BindInterface=$iface" "${SSH_NEW[@]:n-1}")
  n=${#SSH_FINAL[@]}
  SSH_FINAL=("${SSH_FINAL[@]:0:n-1}" -o "BindInterface=$iface" "${SSH_FINAL[@]:n-1}")
  SCP_NEW+=(-o "BindInterface=$iface")
  OWRT_BOUND=1
  return 0
}

# Ask the host to re-run DHCP on an interface.
refresh_dhcp() {
  local iface="$1"
  [ -n "$iface" ] || return 0
  case "$(uname -s)" in
    Darwin)
      command -v ipconfig >/dev/null 2>&1 && ipconfig set "$iface" DHCP >/dev/null 2>&1
      ;;
    Linux)
      if command -v dhclient >/dev/null 2>&1; then
        dhclient -r "$iface" >/dev/null 2>&1; dhclient "$iface" >/dev/null 2>&1
      elif command -v udhcpc >/dev/null 2>&1; then
        udhcpc -i "$iface" -n -q -t 2 >/dev/null 2>&1
      elif command -v networkctl >/dev/null 2>&1; then
        networkctl renew "$iface" >/dev/null 2>&1
      fi
      ;;
  esac
}

# Put a static OpenWrt-subnet address on the link for when the host holds on to
# its old stock-subnet lease and never renumbers by itself.
STATIC_ALIAS=0
add_openwrt_static() {
  local iface="$1"
  [ -n "$iface" ] || return 1
  case "$(uname -s)" in
    Darwin) ifconfig "$iface" alias 192.168.1.2 255.255.255.0 >/dev/null 2>&1 || return 1 ;;
    Linux)  ip addr add 192.168.1.2/24 dev "$iface" >/dev/null 2>&1 || return 1 ;;
  esac
  STATIC_ALIAS=1
  return 0
}

drop_openwrt_static() {
  local iface="$1"
  [ "$STATIC_ALIAS" = 1 ] || return 0
  case "$(uname -s)" in
    Darwin) ifconfig "$iface" -alias 192.168.1.2 >/dev/null 2>&1 ;;
    Linux)  ip addr del 192.168.1.2/24 dev "$iface" >/dev/null 2>&1 ;;
  esac
  STATIC_ALIAS=0
}

# Called once per wait-loop tick before the unit answers. The host interface
# was on the stock subnet (192.168.31.0/24); when the unit reboots into OpenWrt
# its DHCP server is on 192.168.1.0/24, but a host can keep its old lease for
# hours and never renumber. Re-request DHCP every ~20 s, and also put a static
# address on the link so the unit is reachable even without DHCP.
nudge_openwrt_link() {
  local attempt="$1"
  [ -n "$LINK_IFACE" ] || return 0
  [ $((attempt % 4)) = 1 ] && refresh_dhcp "$LINK_IFACE"
  [ $((attempt % 4)) = 3 ] && add_openwrt_static "$LINK_IFACE"
  return 0
}

# Did the unit fall back to stock firmware after the reboot? That looks like
# "still on 192.168.31.x and root ssh answers" and means the bootloader did
# not use the new bootcmd/environment, or refused the image.
stock_answers_again() {
  [ "$DRY_RUN" = 0 ] || return 1
  [ -n "$LINK_IFACE" ] || return 1
  ifconfig "$LINK_IFACE" 2>/dev/null | grep -E 'inet 192\.168\.31\.' >/dev/null 2>&1 || \
    ip -4 -o addr show "$LINK_IFACE" 2>/dev/null | grep -E '192\.168\.31\.' >/dev/null 2>&1 || return 1
  "${SSH[@]}" 'cat /proc/uptime >/dev/null 2>&1' >/dev/null 2>&1
}

# Flashing over Wi-Fi loses the link the moment the unit reboots mid-write, which
# is exactly what the README warns about but nothing enforced. Refuse unless the
# stock unit is reached over a wired (or tunnelled) interface.
is_wireless() {
  local iface="$1"
  [ -n "$iface" ] || return 1
  [ -d "/sys/class/net/$iface/wireless" ] && return 0          # Linux
  command -v networksetup >/dev/null 2>&1 || return 1          # macOS
  networksetup -listallhardwareports 2>/dev/null \
    | awk -v want="Device: $iface" '
        /^Hardware Port:/ { port = substr($0, 16) }
        $0 == want { print port }' \
    | grep -Eqi 'wi-?fi|airport'
}

require_wired_link() {
  [ "$DRY_RUN" = 1 ] && return 0
  note_stock_link
  [ -n "$LINK_IFACE" ] || return 0
  is_wireless "$LINK_IFACE" || return 0
  bad "$LINK_IFACE is a wireless interface"
  die "flashing over Wi-Fi drops the link when the unit reboots; connect Ethernet"
}

# The MFG partition is factory data that survives both firmware stages and is
# unique to the physical unit. Hash it instead of trusting the reused
# 192.168.1.1 address to still belong to the router we validated on stock.
MFG_ID_CMD='d=$(grep -i mfg /proc/mtd | head -n1 | cut -d: -f1); [ -n "$d" ] || exit 2; command -v sha256sum >/dev/null || exit 3; h=$(sha256sum "/dev/$d") || exit 4; printf "%s\n" "${h%% *}"'

valid_mfg_hash() {
  printf '%s\n' "$1" | grep -Eq '^[0-9a-fA-F]{64}$'
}

run_must() {  # must exit 0
  local what="$1"; shift
  if [ "$DRY_RUN" = 1 ]; then printf '    would run: %s\n' "$*"; return 0; fi
  if ! "$@"; then bad "$what failed"; return 1; fi
}

run_until_reboot() {  # 0, 255 or 246: the unit drops the connection as it reboots
  local what="$1"; shift
  if [ "$DRY_RUN" = 1 ]; then printf '    would run: %s\n' "$*"; return 0; fi
  local rc=0
  "$@" || rc=$?
  case "$rc" in
    0|255) return 0 ;;
    # sysupgrade exits 246 when `ubus call system sysupgrade` loses the daemon
    # as the upgrade takes over ("Commencing upgrade" is already printed). The
    # overlayfs check after the reboot is what decides success, so this is not
    # a refusal. An image the unit actually rejects exits 1 and still fails.
    246) return 0 ;;
    *) bad "$what failed (exit $rc)"; return 1 ;;
  esac
}

# One command: unlock the unit here rather than making the user run
# ./flash.sh unlock first. The unlocker prompts for the admin password itself,
# and PASSWORD/ROUTER in the environment are passed straight through to it.
UNLOCKER="$HERE/../flash.sh"

ensure_root_ssh() {
  if [ "$DRY_RUN" = 1 ]; then
    say "would check root SSH on $STOCK, unlocking it first if it does not answer"
    return 0
  fi
  say "checking root SSH on $STOCK"
  if "${SSH[@]}" 'cat /proc/mtd >/dev/null' 2>/dev/null; then
    ok "root SSH is live"
    return 0
  fi
  warn "no root SSH yet: unlocking the unit now (it asks for the admin password)"
  [ -x "$UNLOCKER" ] || die "this unit is locked and $UNLOCKER is missing"
  local unlock_args=(unlock --router "https://$STOCK")
  [ -n "$KEY" ] && unlock_args+=(--key "$KEY")
  "$UNLOCKER" "${unlock_args[@]}" || die "the unlock failed; nothing was flashed"
  "${SSH[@]}" 'cat /proc/mtd >/dev/null' 2>/dev/null \
    || die "the unit unlocked, but root SSH still does not answer"
  ok "root SSH is live"
}

# Active wired interfaces, for the resume probe (macOS first, then Linux).
wired_ifaces() {
  case "$(uname -s)" in
    Darwin)
      networksetup -listallhardwareports 2>/dev/null | awk '
        /^Hardware Port:/ { port = substr($0, 16) }
        /^Device:/ {
          if (tolower(port) ~ /wi-?fi|airport|bluetooth|thunderbolt bridge/) next
          print $2
        }' | while read -r dev; do
          ifconfig "$dev" 2>/dev/null | grep 'status: active' >/dev/null && echo "$dev"
        done
      ;;
    *)
      for i in /sys/class/net/*; do
        [ -d "$i/wireless" ] && continue
        [ "$(cat "$i/operstate" 2>/dev/null)" = "up" ] || continue
        basename "$i"
      done
      ;;
  esac
}

# A previous run can stop after the unit is already in the OpenWrt initramfs:
# the stock SSH is gone and 192.168.1.1 answers as this model's initramfs.
# Sets RESUME=1 and LINK_IFACE when that is the case.
try_resume() {
  local cand json board rootfs
  for cand in $(wired_ifaces) none; do
    if [ "$cand" != none ]; then
      refresh_dhcp "$cand"
      add_openwrt_static "$cand" || true
    fi
    bind_openwrt_iface "$cand"
    json="$("${SSH_NEW[@]}" 'ubus call system board' 2>/dev/null)" || continue
    [ -n "$json" ] || continue
    board="$(printf '%s\n' "$json" | sed -n 's/.*"board_name": *"\([^"]*\)".*/\1/p' | head -n1)"
    rootfs="$(printf '%s\n' "$json" | sed -n 's/.*"rootfs_type": *"\([^"]*\)".*/\1/p' | head -n1)"
    case "$board" in *"jidu$MODEL"*) ;; *) continue ;; esac
    case "$rootfs" in
      initramfs|tmpfs)
        # commit the candidate only now that it answered as this model
        LINK_IFACE=""
        [ "$cand" != none ] && LINK_IFACE="$cand"
        RESUME=1
        return 0 ;;
    esac
  done
  # no candidate matched: leave no interface or binding behind, so the
  # stock-route discovery (note_stock_link / require_wired_link) starts clean
  bind_openwrt_iface ""
  return 1
}

RESUME=0
if [ "$DRY_RUN" = 0 ] && ! "${SSH[@]}" 'true' 2>/dev/null; then
  if try_resume; then
    ok "the unit is already in its OpenWrt initramfs at $OPENWRT - resuming at the sysupgrade step"
  fi
fi

if [ "$RESUME" = 0 ]; then
  ensure_root_ssh
  note_stock_link      # before the reboot: afterwards $STOCK no longer resolves
  require_wired_link   # a Wi-Fi link dies with the unit, mid-write
fi

verify_connected_model() {
  local connected aliases
  if [ "$DRY_RUN" = 1 ]; then
    say "would verify the connected hardware model against $MODEL"
    return 0
  fi

  say "checking connected hardware model"
  connected="$("${SSH[@]}" 'cat /tmp/deviceModel 2>/dev/null')" \
    || die "could not read /tmp/deviceModel; refusing to flash an unknown router"
  connected="$(printf '%s' "$connected" | tr -d '\r\n')"
  [ -n "$connected" ] \
    || die "could not read /tmp/deviceModel; refusing to flash an unknown router"

  aliases="$(manifest_aliases)" || die "cannot read model aliases from $MANIFEST"
  printf '%s\n' "$aliases" | grep -Fqx "$connected" \
    || die "connected router is $connected, but the selected image set is $MODEL"
  ok "connected hardware is $connected"
}

if [ "$RESUME" = 0 ]; then
  verify_connected_model

  if [ "$DRY_RUN" = 1 ]; then
    say "would fingerprint the stock router's MFG partition"
    STOCK_MFG_HASH=dry-run
  else
    say "fingerprinting the stock router"
    STOCK_MFG_HASH="$("${SSH[@]}" "$MFG_ID_CMD" 2>"$SSH_ERR")" \
      || die "could not hash the stock MFG partition; refusing to flash without device continuity"
    STOCK_MFG_HASH="$(printf '%s' "$STOCK_MFG_HASH" | tr -d '\r\n')"
    valid_mfg_hash "$STOCK_MFG_HASH" \
      || die "stock router returned an invalid MFG fingerprint; refusing to flash"
    ok "captured the stock router identity"
  fi
else
  # Resumed from an initramfs: there is no stock hash to compare, so the
  # identity is the board name already checked by try_resume().
  STOCK_MFG_HASH=""
fi

if [ "$RESUME" = 0 ]; then
ONROUTER="$HERE/onrouter/$MODEL.sh"
[ -f "$ONROUTER" ] || die "missing $ONROUTER"

say "uploading the factory image and the on-router script"
run_must "uploading $(basename "$FACTORY_PATH")" \
  "${SCP[@]}" "$FACTORY_PATH" "root@$STOCK:/tmp/jidu-factory.ubi" \
  || die "the image never reached the router, nothing was written"
run_must "uploading the on-router script" \
  "${SCP[@]}" "$ONROUTER" "root@$STOCK:/tmp/jidu-flash.sh" \
  || die "the script never reached the router, nothing was written"

say "writing the idle UBI slot (the unit reboots itself)"
run_until_reboot "the on-router script" "${SSH[@]}" 'sh /tmp/jidu-flash.sh' \
  || die "the slot was not written; the unit is still on stock firmware"

if [ "$DRY_RUN" = 1 ]; then
  say "would wait for OpenWrt on $OPENWRT"
else
  say "waiting for OpenWrt on $OPENWRT (up to 3 minutes)"
  sshed=0
  link_noted=0
  for i in $(seq 1 44); do
    if stock_link; then
      if "${SSH_NEW[@]}" 'true' 2>"$SSH_ERR"; then sshed=1; break; fi
    elif [ "$link_noted" = 0 ]; then
      say "$LINK_IFACE has no 192.168.1.x address yet - waiting for the unit"
      link_noted=1
    fi
    # The host may still hold its stock-subnet lease: keep asking for DHCP and
    # fall back to a static 192.168.1.2 on this link so the unit is reachable
    # even when DHCP or the old lease gets in the way.
    nudge_openwrt_link "$i"
    sleep 5
  done
  if [ "$sshed" != 1 ]; then
    bad "no SSH on $OPENWRT after ~3.5 minutes"
    [ "$link_noted" = 1 ] && bad \
      "$LINK_IFACE never got onto 192.168.1.0/24 - is the cable in a LAN port?"
    [ -s "$SSH_ERR" ] && bad "last error: $(tail -n 1 "$SSH_ERR")"
    if stock_answers_again; then
      bad "the unit is answering on stock firmware at $STOCK again"
      bad "the bootloader did not use the new bootcmd (or it rejected the image)"
      bad "fix: re-run this command while the unit is on stock, or use the UART console"
    elif [ "$DRY_RUN" = 0 ]; then
      bad "the unit did not come up on the network in either subnet"
      bad "recovery is UART + TFTP: docs/models/JIDU6111.md, RUNBOOK-JIDU6111.md"
    fi
    die "the unit may need UART recovery: docs/models/ and firmware/README.md"
  fi
  ok "initramfs is up"

  INITRAMFS_MFG_HASH="$("${SSH_NEW[@]}" "$MFG_ID_CMD" 2>"$SSH_ERR")" \
    || die "could not fingerprint the OpenWrt initramfs; refusing to upload sysupgrade"
  INITRAMFS_MFG_HASH="$(printf '%s' "$INITRAMFS_MFG_HASH" | tr -d '\r\n')"
  valid_mfg_hash "$INITRAMFS_MFG_HASH" \
    || die "OpenWrt initramfs returned an invalid MFG fingerprint"
  if [ -n "$STOCK_MFG_HASH" ]; then
    [ "$INITRAMFS_MFG_HASH" = "$STOCK_MFG_HASH" ] \
      || die "OpenWrt at $OPENWRT is a different router; refusing to upload sysupgrade"
  fi
  ok "initramfs belongs to the validated router"
fi
fi   # end RESUME = 0 (stock stage)

say "uploading the permanent sysupgrade"
run_must "uploading the sysupgrade" \
  "${SCP_NEW[@]}" "$SYSUPGRADE_PATH" "root@$OPENWRT:/tmp/sysupgrade.bin" \
  || die "the sysupgrade never reached the unit; it is still in initramfs"

say "flashing it (sysupgrade -n, settings are not kept)"
run_until_reboot "sysupgrade" "${SSH_NEW[@]}" 'sysupgrade -n /tmp/sysupgrade.bin' \
  || die "sysupgrade refused the image; the unit is still in initramfs"

printf '\n'
if [ "$DRY_RUN" = 1 ]; then
  say "would reconnect and verify persistent OpenWrt on the same router"
  warn "dry run: nothing was downloaded, written or flashed"
else
  say "waiting for permanent OpenWrt on $OPENWRT (up to 3 minutes)"
  permanent=0
  for i in $(seq 1 44); do
    # If we briefly reconnect to the initramfs before it goes down, do not pin
    # that host key for the next boot. The MFG hash is the continuity check.
    : > "$FINAL_KNOWN_HOSTS"
    if stock_link; then
      FINAL_MFG_HASH="$("${SSH_FINAL[@]}" "$MFG_ID_CMD" 2>"$SSH_ERR")" || {
        nudge_openwrt_link "$i"
        sleep 5
        continue
      }
      FINAL_MFG_HASH="$(printf '%s' "$FINAL_MFG_HASH" | tr -d '\r\n')"
      if valid_mfg_hash "$FINAL_MFG_HASH"; then
        if [ -n "$STOCK_MFG_HASH" ]; then
          [ "$FINAL_MFG_HASH" = "$STOCK_MFG_HASH" ] \
            || die "OpenWrt at $OPENWRT is a different router after sysupgrade"
        fi
        if "${SSH_FINAL[@]}" 'grep -Eq "^overlayfs:/overlay / overlay " /proc/mounts' 2>"$SSH_ERR"; then
          permanent=1
          break
        fi
      fi
    fi
    nudge_openwrt_link "$i"
    sleep 5
  done
  [ "$permanent" = 1 ] \
    || die "permanent OpenWrt did not come up on the validated router after sysupgrade"
  ok "done. Permanent OpenWrt is up on the same router at http://$OPENWRT — LuCI, root, no password."
fi
