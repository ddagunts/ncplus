#!/bin/bash
# Build the phase 1 mainline kernel for the MT5398 TV: a raw ARM Image with a built-in
# initramfs, plus the DTB that src/kmod/nckexec passes to it (dtb=...).
#
#   third_party/build-mainline.sh          # download if needed, configure, build
#   third_party/build-mainline.sh config   # reconfigure only
#   third_party/build-mainline.sh fetch    # only download the toolchain and kernel source
# NETCAST_KV=<version> overrides KV from kernel.env (e.g. to fetch a newer release).
#
# Inputs : src/mainline/kernel.env (kernel version KV, toolchain)
#          src/mainline/{mt5398.config, mt5398-lg-netcast.dts, initramfs/init}
#          src/mainline/kernel/ (new drivers, copied over the tree), src/mainline/patches/
#          build/kinitramfs/bin/busybox (static ARM busybox; copied from build/build-image.sh's build if missing)
#          third_party/mainline/firmware/ (downloaded: built into the Image, EXTRA_FIRMWARE)
# Outputs: third_party/mainline/out/{Image, mt5398-lg-netcast.dtb, config, modules/, firmware/}
set -euo pipefail

TOP="$(cd "$(dirname "$0")/.." && pwd)"
. "$TOP/src/mainline/kernel.env"
KV=${NETCAST_KV:-$KV}
M="$TOP/third_party/mainline"
SRC="$M/linux-$KV"
OUT="$M/out"
# inside the source tree: the kernel then records relative paths, so the Image doesn't carry the
# builder's home directory
KB="$SRC/kbuild"
export KBUILD_BUILD_USER=netcast KBUILD_BUILD_HOST=netcast
TC="$M/toolchain/$BOOTLIN/bin/arm-linux-"
BUSYBOX="$TOP/build/kinitramfs/bin/busybox"
MS="$TOP/src/mainline"

mkdir -p "$M" "$OUT"
# The cross toolchain (Bootlin, pinned by hash)
if [ ! -x "${TC}gcc" ]; then
	mkdir -p "$M/toolchain"
	( cd "$M/toolchain"
	  curl -sSfL --retry 3 -o "$BOOTLIN.tar.xz.part" \
		"https://toolchains.bootlin.com/downloads/releases/toolchains/armv7-eabihf/tarballs/$BOOTLIN.tar.xz"
	  echo "$BOOTLIN_SHA256  $BOOTLIN.tar.xz.part" | sha256sum -c --quiet -
	  tar xJf "$BOOTLIN.tar.xz.part"
	  rm "$BOOTLIN.tar.xz.part" )
fi
# kernel.org tarball, checked against its sha256sums
if [ ! -d "$SRC" ]; then
	( cd "$M"
	  D="https://cdn.kernel.org/pub/linux/kernel/v${KV%%.*}.x"
	  curl -sSfLO --retry 3 "$D/linux-$KV.tar.xz"
	  curl -sSfL --retry 3 "$D/sha256sums.asc" | grep " linux-$KV.tar.xz\$" > "linux-$KV.sha256"
	  sha256sum -c "linux-$KV.sha256"
	  tar xf "linux-$KV.tar.xz"
	  rm "linux-$KV.tar.xz" )
fi
[ "${1:-}" = fetch ] && exit 0
# Firmware built into the Image (CONFIG_EXTRA_FIRMWARE): the carl9170 USB Wi-Fi firmware
# (GPL-2.0+, source: carl9170fw) from linux-firmware, and wireless-regdb's signed regulatory
# database (ISC). Pinned by hash.
FW="$M/firmware"
LINUX_FW_TAG=20251111
REGDB=wireless-regdb-2026.09.03
fwget() {	# fwget <file> <sha256> <url>
	[ -f "$FW/$1" ] && echo "$2  $FW/$1" | sha256sum -c --quiet - && return
	curl -sSfL --retry 3 -o "$FW/$1.part" "$3"
	echo "$2  $FW/$1.part" | sha256sum -c --quiet -
	mv "$FW/$1.part" "$FW/$1"
}
mkdir -p "$FW"
fwget carl9170-1.fw e1695dbfbc6aa7bb3182615bd47905e2df808317e4050878e50bb24285b37068 \
	"https://git.kernel.org/pub/scm/linux/kernel/git/firmware/linux-firmware.git/plain/carl9170-1.fw?h=$LINUX_FW_TAG"
# Firmware for drivers built as modules: not in the Image but in Debian's /usr/lib/firmware
# (staged in out/firmware for build-debian.sh). rtw88 RTL8822B(U): Realtek's binary licence.
mkdir -p "$FW/rtw88"
fwget rtw88/rtw8822b_fw.bin a72da690597bfa99d8eb6fc2ab090d18d8ad92ac2befd35db1c9e3662d8d8418 \
	"https://git.kernel.org/pub/scm/linux/kernel/git/firmware/linux-firmware.git/plain/rtw88/rtw8822b_fw.bin?h=$LINUX_FW_TAG"
fwget LICENCE.rtlwifi_firmware.txt a61351665b4f264f6c631364f85b907d8f8f41f8b369533ef4021765f9f3b62e \
	"https://git.kernel.org/pub/scm/linux/kernel/git/firmware/linux-firmware.git/plain/LICENCE.rtlwifi_firmware.txt?h=$LINUX_FW_TAG"
# brcmfmac BCM43236 (the TV's own 043e:3005 module): Broadcom's redistributable licence.
mkdir -p "$FW/brcm"
fwget brcm/brcmfmac43236b.bin 2138a2edca76a1f808250fd89381b30529938e04b2a9befa138afda71a9c96e4 \
	"https://git.kernel.org/pub/scm/linux/kernel/git/firmware/linux-firmware.git/plain/brcm/brcmfmac43236b.bin?h=$LINUX_FW_TAG"
fwget LICENCE.broadcom_bcm43xx b16056fc91b82a0e3e8de8f86c2dac98201aa9dc3cbd33e8d38f1b087fcec30d \
	"https://git.kernel.org/pub/scm/linux/kernel/git/firmware/linux-firmware.git/plain/LICENCE.broadcom_bcm43xx?h=$LINUX_FW_TAG"
fwget "$REGDB.tar.xz" b22e0901227b820cd1c280abe681a15b773a5103a5e10dc442e94ebb34cbf58d \
	"https://cdn.kernel.org/pub/software/network/wireless-regdb/$REGDB.tar.xz"
if [ ! -f "$FW/regulatory.db.p7s" ] || [ "$FW/$REGDB.tar.xz" -nt "$FW/regulatory.db.p7s" ]; then
	tar -C "$FW" -xJf "$FW/$REGDB.tar.xz" --strip-components=1 \
		"$REGDB/regulatory.db" "$REGDB/regulatory.db.p7s" "$REGDB/LICENSE"
	mv "$FW/LICENSE" "$FW/wireless-regdb-LICENSE"
	touch "$FW/regulatory.db.p7s"
fi

# Not in git: copied from the static busybox that build/build-image.sh builds.
if [ ! -x "$BUSYBOX" ] && [ -x "$TOP/build/busybox-1.36.1/busybox" ]; then
	mkdir -p "$(dirname "$BUSYBOX")" && cp "$TOP/build/busybox-1.36.1/busybox" "$BUSYBOX"
fi
[ -x "$BUSYBOX" ] || { echo "missing static busybox: $BUSYBOX (run build/build-image.sh first)" >&2; exit 1; }

# Our drivers (src/mainline/kernel/ mirrors the tree) and the Kconfig/Makefile hooks for them.
cp -r "$MS/kernel/." "$SRC/"
for p in "$MS"/patches/*.patch; do
	if patch -d "$SRC" -p1 -R -s -f --dry-run < "$p" >/dev/null 2>&1; then
		continue	# already applied
	fi
	patch -d "$SRC" -p1 -N -s < "$p"
	echo "applied $(basename "$p")"
done

# initramfs as a gen_init_cpio list: device nodes need no root, and /dev/console
# must exist before devtmpfs is mounted or init starts without stdio.
cat > "$OUT/initramfs.list" <<EOF
dir /dev 0755 0 0
nod /dev/console 0600 0 0 c 5 1
nod /dev/tty0 0600 0 0 c 4 0
dir /proc 0755 0 0
dir /sys 0755 0 0
dir /tmp 1777 0 0
dir /bin 0755 0 0
file /bin/busybox $BUSYBOX 0755 0 0
slink /bin/sh busybox 0777 0 0
file /init $MS/initramfs/init 0755 0 0
dir /etc 0755 0 0
file /etc/udhcpc.script $MS/initramfs/udhcpc.script 0755 0 0
EOF

mkdir -p "$KB"
MK=(make -C "$SRC" O="$KB" ARCH=arm CROSS_COMPILE="$TC" -j"$(nproc)")

if [ "${1:-}" = config ] || [ ! -f "$KB/.config" ]; then
	cp "$MS/mt5398.config" "$OUT/allno.config"
	echo "CONFIG_INITRAMFS_SOURCE=\"$OUT/initramfs.list\"" >> "$OUT/allno.config"
	echo "CONFIG_EXTRA_FIRMWARE_DIR=\"$FW\"" >> "$OUT/allno.config"
	KCONFIG_ALLCONFIG="$OUT/allno.config" "${MK[@]}" allnoconfig >/dev/null
	# every =y/=m in the fragment must survive (hidden or unmet dependencies drop silently)
	miss=0
	while IFS= read -r l; do
		case "$l" in CONFIG_*=[ym]) grep -qx "$l" "$KB/.config" || { echo "NOT SET: $l" >&2; miss=1; } ;; esac
	done < "$OUT/allno.config"
	for s in ARM_GIC ARM_GLOBAL_TIMER OF; do
		grep -qx "CONFIG_$s=y" "$KB/.config" || { echo "NOT SET: CONFIG_$s" >&2; miss=1; }
	done
	# CPU1 needs the mach-mt5398 enable-method (nckexec's hold page), not a generic one
	grep -qx 'CONFIG_ARCH_MT5398=y' "$KB/.config" || { echo "NOT SET: CONFIG_ARCH_MT5398" >&2; miss=1; }
	[ $miss = 0 ] || exit 1
	echo "configured: $KB/.config"
	[ "${1:-}" = config ] && exit 0
fi

# "modules" too: it writes Module.symvers, which out-of-tree modules (build-sgx.sh) link against
"${MK[@]}" Image modules
cp "$KB/arch/arm/boot/Image" "$OUT/Image"
cp "$KB/.config" "$OUT/config"
# loadable modules (Bluetooth...): out/modules/lib/modules/<version>/, with modules.dep;
# build-debian.sh puts it into the image's /lib/modules
rm -rf "$OUT/modules"
"${MK[@]}" INSTALL_MOD_PATH="$OUT/modules" INSTALL_MOD_STRIP=1 DEPMOD=/sbin/depmod modules_install >/dev/null
rm -f "$OUT"/modules/lib/modules/*/build
# their firmware: out/firmware/ -> the image's /usr/lib/firmware (build-debian.sh)
rm -rf "$OUT/firmware" && mkdir -p "$OUT/firmware/rtw88" "$OUT/firmware/brcm"
cp "$FW/rtw88/rtw8822b_fw.bin" "$OUT/firmware/rtw88/"
cp "$FW/LICENCE.rtlwifi_firmware.txt" "$OUT/firmware/"
cp "$FW/brcm/brcmfmac43236b.bin" "$OUT/firmware/brcm/"
cp "$FW/LICENCE.broadcom_bcm43xx" "$OUT/firmware/"

"$KB/scripts/dtc/dtc" -I dts -O dtb -W no-unit_address_vs_reg \
	-o "$OUT/mt5398-lg-netcast.dtb" "$MS/mt5398-lg-netcast.dts"

ls -la "$OUT/Image" "$OUT/mt5398-lg-netcast.dtb"
