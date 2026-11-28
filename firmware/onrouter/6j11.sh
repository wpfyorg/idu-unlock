#!/bin/sh
# onrouter/6j11.sh — runs ON the stock JIDU6J11 as root, uploaded by fwflash.sh.
#
# Finds the idle rootfs slot, writes the OpenWrt factory image into it with
# ubiformat, repoints U-Boot at that slot, and reboots. The unit comes up as
# OpenWrt initramfs on 192.168.1.1, where fwflash.sh writes the sysupgrade.
#
# rootfs_data is never touched.
#
# set -e matters here: a failed ubiformat must not be followed by fw_setenv and
# a reboot, which would point the bootloader at a half-written slot.

set -e

# fwflash.sh uploads the verified image under this exact name. Do not glob for
# *factory.ubi: a leftover image for another model could sort first.
FACTORY=/tmp/jidu-factory.ubi
if [ ! -f "$FACTORY" ]; then
  echo "[-] $FACTORY is missing; nothing uploaded, nothing written"
  exit 1
fi
echo "[+] factory image: $FACTORY"

# Detect the active slot. Anything other than the two known names means the
# layout is not what this script expects, so stop rather than pick a slot.
ACT=$(grep -oE 'ubi\.mtd=[^ ]+' /proc/cmdline | cut -d= -f2) || ACT=""
case "$ACT" in
  rootfs)   IDLE=rootfs_1 ;;
  rootfs_1) IDLE=rootfs ;;
  *)
    echo "[-] unexpected ubi.mtd='$ACT' in /proc/cmdline - cannot tell active from idle"
    cat /proc/cmdline
    exit 1
    ;;
esac
echo "[+] active slot: $ACT, idle slot: $IDLE"

DEV=$(grep "\"$IDLE\"" /proc/mtd | cut -d: -f1)
if [ -z "$DEV" ]; then
  echo "[-] no partition named $IDLE in /proc/mtd - refusing to write"
  cat /proc/mtd
  exit 1
fi
NUM=$(echo "$DEV" | tr -dc '0-9')
echo "[+] target: /dev/$DEV ($NUM)"

OFF=$(printf "0x%x" "$(cat /sys/class/mtd/$DEV/offset)")
SIZ=$(printf "0x%x" "$(cat /sys/class/mtd/$DEV/size)")
echo "[+] offset: $OFF, size: $SIZ"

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

echo "[+] formatting and flashing $FACTORY to /dev/$DEV"
ubidetach -m "$NUM" 2>/dev/null || true
ubiformat "/dev/$DEV" -y -f "$FACTORY"

echo "[+] updating the U-Boot environment"
fw_setenv mtdids 'nand0=nand0'
fw_setenv mtdparts "mtdparts=nand0:${SIZ}@${OFF}(${IDLE})"
fw_setenv bootcmd "ubi detach; ubi part ${IDLE}; ubi read 0x46000000 kernel; bootm 0x46000000"

fw_printenv bootcmd 2>/dev/null | grep -q "^bootcmd=.*ubi part ${IDLE};" || {
  echo "[-] bootcmd was not stored; not rebooting"
  exit 1
}

echo "[+] success, rebooting in 3 seconds"
sleep 3
reboot
