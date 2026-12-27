#!/bin/bash
# Build Kodi's root: Debian's armel Kodi, as a read-only ext4 image that ncplus-kodi
# (src/mainline/debian/overlay/usr/local/sbin/ncplus-kodi) loop-mounts from
# <stick>/netcast/mainline/kodi.img and runs Kodi in, drawn by the SGX544 (docs/sgx544.md).
#
#   third_party/build-kodi.sh            # -> third_party/mainline/out/kodi.img
#
# Why a root of its own: LG's GPU libraries are soft-float, so Kodi has to be the armel build,
# and kodi:armel can't be installed in the armhf debian.img (its python3-pil:armel needs
# python3:armel, which would replace the armhf python3 the Media Center runs on).
# Its Kodi settings come from src/mainline/kodi/: advancedsettings.xml, the remote's keymap,
# playercorefactory.xml (video files go to kodi-video.py in debian.img, through kodi-play).
# Empty mount points for what ncplus-kodi binds in: /usr/local/lib/netcast-gpu (libgbm, the
# EGL and GLES names), /usr/share/pipewire and /usr/share/zoneinfo (debian.img's: the root has
# the armel PipeWire library, not its config package, and no tzdata). /etc/localtime is a
# link to /run/ncplus-kodi/localtime, which ncplus-kodi points at the TV's zone: Kodi takes
# the zone's name from the path the link resolves to (a plain file aborts it).
#
# Needs mmdebstrap and qemu-user-static (binfmt) on the host; no root. Builds in $TMPDIR
# (default /tmp; /var/tmp works, see build-debian.sh), which needs about 1.5 GB free.
set -euo pipefail

TOP="$(cd "$(dirname "$0")/.." && pwd)"
OUT="$TOP/third_party/mainline/out"
K="$TOP/src/mainline/kodi"
SUITE=${DEBIAN_SUITE:-trixie}
MIRROR=${DEBIAN_MIRROR:-http://deb.debian.org/debian}
TAR="$OUT/kodi-rootfs.tar"
IMG="$OUT/kodi.img"
MKE2FS=$(command -v mke2fs || echo /usr/sbin/mke2fs)

command -v mmdebstrap >/dev/null || { echo "need mmdebstrap (apt install mmdebstrap)" >&2; exit 1; }
[ -e /proc/sys/fs/binfmt_misc/qemu-arm ] || { echo "need qemu-user-static (arm binfmt)" >&2; exit 1; }
mkdir -p "$OUT"

# kodi-repository-kodi: the add-on repository (a Recommends). dbus: Kodi's power menu and
# its other D-Bus calls (the image's session bus is bound in through /run).
mmdebstrap --mode=unshare --variant=apt --architectures=armel \
	--include=kodi,kodi-repository-kodi,dbus,ca-certificates \
	--aptopt='Acquire::Languages "none"' \
	--dpkgopt='path-exclude=/usr/share/man/*' \
	--dpkgopt='path-exclude=/usr/share/info/*' \
	--dpkgopt='path-exclude=/usr/share/locale/*' \
	--dpkgopt='path-exclude=/usr/share/doc/*' \
	--dpkgopt='path-include=/usr/share/doc/*/copyright' \
	--customize-hook="upload '$K/advancedsettings.xml' /usr/share/kodi/system/advancedsettings.xml" \
	--customize-hook="upload '$K/playercorefactory.xml' /usr/share/kodi/system/playercorefactory.xml" \
	--customize-hook="upload '$K/ncplus-remote.xml' /usr/share/kodi/system/keymaps/ncplus-remote.xml" \
	--customize-hook='mkdir -p "$1/usr/local/lib/ncplus"' \
	--customize-hook="upload '$K/kodi-play' /usr/local/lib/ncplus/kodi-play" \
	--customize-hook='cd "$1/usr/share/kodi/system" && chmod 644 advancedsettings.xml playercorefactory.xml keymaps/ncplus-remote.xml && chmod 755 "$1/usr/local/lib/ncplus/kodi-play"' \
	--customize-hook='mkdir -p "$1/usr/local/lib/netcast-gpu" "$1/usr/share/pipewire" "$1/usr/share/zoneinfo"' \
	--customize-hook='ln -sfn /run/ncplus-kodi/localtime "$1/etc/localtime"' \
	--customize-hook='ln -sf /run/systemd/resolve/stub-resolv.conf "$1/etc/resolv.conf"' \
	--customize-hook='rm -rf "$1"/var/cache/apt/*.bin "$1"/var/lib/apt/lists/*_Packages' \
	"$SUITE" "$TAR" "$MIRROR"

# Read-only (ncplus-kodi mounts it ro): no journal, no reserved blocks, a tenth spare.
# No lazy init: ext4lazyinit's zeroing fails on a loop device over vfat.
MB=$(( $(stat -c %s "$TAR") / 1048576 * 11 / 10 + 64 ))
rm -f "$IMG"
"$MKE2FS" -q -t ext4 -L netcast-kodi -m 0 -O ^has_journal -E lazy_itable_init=0 \
	-d "$TAR" "$IMG" "${MB}M"
/usr/sbin/e2fsck -fn "$IMG" >/dev/null 2>&1 || { echo "e2fsck found problems in $IMG" >&2; exit 1; }
rm -f "$TAR"
ls -la "$IMG"
