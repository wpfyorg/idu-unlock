#!/bin/sh
# onrouter/6101.sh — runs ON the stock JIDU6101 as root, uploaded by fwflash.sh.
#
# Replaces the idle UBI partition (ubi2) with the JIDU6101-specific OpenWrt
# factory initramfs, then points U-Boot at it. The unit reboots into OpenWrt on
# 192.168.1.1, where fwflash.sh writes the matching official sysupgrade.
#
# The stock layout is expected to contain a partition literally named ubi2. If
# it does not, stop instead of guessing at a flash partition.

set -e

FACTORY=/tmp/jidu-factory.ubi
if [ ! -f "$FACTORY" ]; then
  echo "[-] $FACTORY is missing; nothing uploaded, nothing written"
  exit 1
fi
echo "[+] factory image: $FACTORY"

find_mtd() {
  sed -n 's/^\(mtd[0-9]*\):.*"'"$1"'"/\1/p' /proc/mtd
}

DEV=$(find_mtd ubi2)
if [ -z "$DEV" ]; then
  echo "[-] no partition named ubi2 in /proc/mtd - refusing to guess"
  cat /proc/mtd
  exit 1
fi
NUM=${DEV#mtd}
echo "[+] target: /dev/$DEV ($NUM)"

# An idle slot is never attached. If UBI is holding the target partition, this
# unit either boots from it or keeps its environment in it - on one reported
# unit the detach below removed /dev/ubi0_6, the volume /etc/fw_env.config
# names, and the environment could no longer be written at all. Refuse instead
# of overwriting whatever is using the partition.
for n in /sys/class/ubi/ubi*/mtd_num; do
  [ -e "$n" ] || continue
  if [ "$(cat "$n")" = "$NUM" ]; then
    echo "[-] $DEV is attached as $(basename "${n%/mtd_num}") - not an idle slot"
    echo "[-] refusing to write. Please report the output of these:"
    echo "    cat /proc/mtd; fw_printenv; ubinfo -a; cat /etc/fw_env.config"
    exit 1
  fi
done

# The environment fw_setenv is about to write must already be reachable: if the
# device /etc/fw_env.config names does not exist, the slot could end up flashed
# with no way left to point U-Boot at it.
ENV_DEV=$(sed -n 's#^[[:space:]]*\(/dev/ubi[0-9]*_[0-9]*\).*#\1#p' /etc/fw_env.config 2>/dev/null | head -n 1)
if [ -n "$ENV_DEV" ] && [ ! -e "$ENV_DEV" ]; then
  echo "[-] /etc/fw_env.config names $ENV_DEV, which does not exist here"
  echo "[-] the U-Boot environment cannot be written; nothing was flashed"
  exit 1
fi

ubidetach -m "$NUM" 2>/dev/null || true
ubiformat "/dev/$DEV" -y -f "$FACTORY"

echo "[+] pointing U-Boot at the new slot"
fw_setenv bootcmd 'ubi detach; ubi part ubi2; ubi read 46000000 kernel; fdt addr $(fdtcontroladdr); fdt rm /signature; bootm 0x46000000'
fw_setenv dual_boot.current_slot 1
fw_setenv dual_boot.slot_0_invalid 1
fw_setenv dual_boot.slot_1_invalid 1
fw_setenv ipaddr

# Read it back: a bootcmd that did not store must not be rebooted into.
fw_printenv bootcmd 2>/dev/null | grep -q "^bootcmd=.*ubi part ubi2" || {
  echo "[-] bootcmd was not stored; not rebooting"
  exit 1
}

sync
echo "[+] rebooting in 3 seconds"
sleep 3
reboot
