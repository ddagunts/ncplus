#!/bin/bash
# Build the Debian-for-NetCast USB package: dist/netcast-debian.zip, unzipped onto the root of
# a blank FAT32 stick. It holds the mainline kernel + Debian root and what the stock LG system
# needs to warm-boot into them (nckexec.ko, fire.sh), plus a few tools for the stock system
# (ncpreflight, ncdebug, nckey, evdump, ncnetkeep, memscan), ncrate (sets the panel to 60 Hz), and ncboot + run-app.sh, the splash fire.sh
# puts up when no app is on screen. None of ncplus's apps.
#
#   build/package-debian.sh
#
# Inputs (built beforehand):
#   third_party/build-mainline.sh  -> third_party/mainline/out/{Image, mt5398-lg-netcast.dtb}
#   third_party/build-debian.sh    -> third_party/mainline/out/debian.img (build it without
#                                     NETCAST_SSH_KEY: a release image carries no keys)
#   third_party/build-kodi.sh      -> third_party/mainline/out/kodi.img (Kodi's armel root)
#   third_party/build-deps.sh kmod -> src/kmod/nckexec.ko
#   third_party/build-sgx.sh       -> third_party/mainline/out/sgx/ (the GPU: pvrsrvkm.ko,
#                                     sgxgltest, our WSEGL and libgbm, pvrtest.sh; no LG files)
#   third_party/build-sgx-open.sh  -> third_party/mainline/out/sgx-open/ (optional: the open GPU
#                                     stack on trial, rc.local's gpu_driver open; left out if
#                                     not built)
#   make -C src (the tools below)  -> src/out/
set -euo pipefail
cd "$(dirname "$0")/.."
TOP=$PWD
. "$TOP/src/mainline/kernel.env"	# KV: the mainline kernel's version
MO=$TOP/third_party/mainline/out
DIST=$TOP/dist
S=$DIST/netcast-debian
P=$S/netcast
ZIP=$DIST/netcast-debian.zip
TOOLS="ncpreflight ncdebug nckey evdump ncnetkeep memscan ncboot ncrate"
STRIP="$TOP/toolchain/arm-lgtv-linux-gnueabi_sdk-buildroot/bin/arm-lgtv-linux-gnueabi-strip"
KSTRIP="$TOP/third_party/kernel/armv7-eabihf--glibc--stable-2018.11-1/bin/arm-linux-strip"
DEBUGFS=$(command -v debugfs || echo /usr/sbin/debugfs)

make -C src $(for t in $TOOLS; do printf 'out/%s ' "$t"; done) out/run-app.sh >/dev/null
PVR="pvrsrvkm.ko sgxgltest libpvrEWS_NullWSEGL.so libgbm.so.1 pvrtest.sh"
for f in "$MO/Image" "$MO/mt5398-lg-netcast.dtb" "$MO/debian.img" "$MO/kodi.img" "$TOP/src/kmod/nckexec.ko" \
	$(for f in $PVR; do echo "$MO/sgx/$f"; done); do
	[ -s "$f" ] || { echo "missing $f (see the header of this script)" >&2; exit 1; }
done
# A release image must not carry anyone's SSH key
KEYS=$("$DEBUGFS" -R "cat /root/.ssh/authorized_keys" "$MO/debian.img" 2>/dev/null | grep -c . || true)
if [ "$KEYS" != 0 ]; then
	echo "$MO/debian.img has $KEYS SSH key(s) baked in: rebuild it without NETCAST_SSH_KEY" >&2
	exit 1
fi

rm -rf "$S" "$ZIP"
mkdir -p "$P/mainline" "$P/tools" "$P/LICENSES"
cp "$TOP/src/mainline/fire.sh" "$MO/Image" "$MO/mt5398-lg-netcast.dtb" \
	"$MO/debian.img" "$MO/kodi.img" "$P/mainline/"
"$KSTRIP" --strip-debug -o "$P/mainline/nckexec.ko" "$TOP/src/kmod/nckexec.ko"
for t in $TOOLS; do cp "$TOP/src/out/$t" "$P/tools/" && "$STRIP" "$P/tools/$t"; done
cp "$TOP/src/out/run-app.sh" "$P/tools/"
# The GPU (SGX544): its driver, test, and what Kodi draws with. LG's own GPU libraries are not
# in the package: fire.sh copies them from the TV into mainline/pvr/lib.
mkdir -p "$P/mainline/pvr"
for f in $PVR; do cp "$MO/sgx/$f" "$P/mainline/pvr/"; done
"$STRIP" "$P/mainline/pvr/sgxgltest" "$P/mainline/pvr/libpvrEWS_NullWSEGL.so" "$P/mainline/pvr/libgbm.so.1"
# The open GPU stack, on trial (rc.local's "gpu_driver open"; the DDK stack above stays the
# default): powervr_sgx and its DRM helpers, the open microkernel, Mesa for Kodi's armel root.
SGX_OPEN=0
if [ -s "$MO/sgx-open/powervr_sgx.ko" ] && [ -s "$MO/sgx-open/armel/libgbm.so.1" ]; then
	SGX_OPEN=1
	cp -r "$MO/sgx-open" "$P/mainline/sgx-open"
	rm -f "$P/mainline/sgx-open"/*.log "$P/mainline/sgx-open"/*.ppm
else
	echo "note: no $MO/sgx-open (third_party/build-sgx-open.sh): the open GPU stack is left out" >&2
fi
# The user's own authorized_keys, wifi.conf and rc.local live at the root of the stick, outside
# the netcast folder, so a newer package can replace that folder whole. Only the examples are
# in the zip, at its root (Debian still reads netcast/mainline/{authorized_keys,wifi.conf},
# where 1.1 kept them, when the root has none).
cp "$TOP"/src/mainline/stick/*.example "$S/"
VERSION=$(git describe --always --dirty 2>/dev/null || echo unknown)
echo "$VERSION" > "$P/VERSION"

# --- licences, and the source of every binary ---
cp "$TOP/LICENSE" "$P/LICENSES/ncplus-MIT.txt"
L=$TOP/third_party/mainline/linux-$KV
cat "$L/COPYING" "$L/LICENSES/preferred/GPL-2.0" "$L/LICENSES/exceptions/Linux-syscall-note" \
	> "$P/LICENSES/Linux-GPL-2.0.txt"
cp "$TOP/build/busybox-1.36.1/LICENSE" "$P/LICENSES/BusyBox-GPL-2.0.txt"
cp /usr/share/common-licenses/LGPL-2.1 "$P/LICENSES/glibc-LGPL-2.1.txt"
cp "$TOP/third_party/mainline/firmware/wireless-regdb-LICENSE" "$P/LICENSES/wireless-regdb-ISC.txt"
cat "$(ls -d "$TOP"/third_party/sgx-km "$TOP"/third_party/mainline/sgx-fresh 2>/dev/null | head -1)/MIT-COPYING" \
	> "$P/LICENSES/PowerVR-DDK-kernel-MIT.txt"
pkglist() {
	"$DEBUGFS" -R "cat /var/lib/dpkg/status" "$MO/$1" 2>/dev/null | python3 -I -c '
import sys
pkgs, cur = [], {}
for line in sys.stdin.read().splitlines() + [""]:
    if not line:
        if cur.get("Status", "").endswith(" installed"):
            src = cur.get("Source", cur["Package"]).split(" ")
            pkgs.append((cur["Package"], cur["Version"], src[0], src[1].strip("()") if len(src) > 1 else cur["Version"]))
        cur = {}
    elif not line[0].isspace() and ":" in line:
        k, v = line.split(":", 1)
        cur[k] = v.strip()
print("Debian packages in mainline/%s (binary package, version, source package, source version)." % sys.argv[1])
print("The sources: https://snapshot.debian.org/package/<source>/<source version>/ or apt-get source.")
print()
for p in sorted(pkgs):
    print("%-40s %-32s %s %s" % p)
' "$1"
}
if [ $SGX_OPEN = 1 ]; then
	cp "$MO/sgx-open-licenses/powervr_sgx-MIT.txt" "$MO/sgx-open-licenses/Mesa-license.rst" "$P/LICENSES/"
fi
pkglist debian.img > "$P/LICENSES/debian-packages.txt"
pkglist kodi.img > "$P/LICENSES/kodi-packages.txt"
cat > "$P/LICENSES/NOTICE.txt" <<EOF
Source code for everything in this package: https://github.com/ddagunts/ncplus (version $VERSION).

mainline/Image   Linux $KV (GPL-2.0, Linux-GPL-2.0.txt) from kernel.org, with this project's
                 MT5398 drivers (src/mainline/kernel/), patches (src/mainline/patches/) and config
                 (src/mainline/mt5398.config); built by third_party/build-mainline.sh. Its built-in
                 initramfs holds a static BusyBox 1.36.1 (GPL-2.0, BusyBox-GPL-2.0.txt) and
                 src/mainline/initramfs/init. Built-in firmware: carl9170-1.fw 1.9.6 (USB Wi-Fi,
                 GPL-2.0-or-later, Linux-GPL-2.0.txt; source https://github.com/chunkeey/carl9170fw)
                 from linux-firmware, and regulatory.db(.p7s) from wireless-regdb 2026.09.03
                 (ISC, wireless-regdb-ISC.txt).
mainline/*.dtb   src/mainline/mt5398-lg-netcast.dts (GPL-2.0).
mainline/nckexec.ko
                 src/kmod/nckexec.c (GPL-2.0), built against LG's GPL source of the TV's
                 kernel (third_party/build-deps.sh kmod).
mainline/debian.img
                 Debian 13 "trixie" armhf, unmodified Debian packages (each under its own
                 licence: /usr/share/doc/*/copyright in the image; list and versions in
                 debian-packages.txt) and this project's configuration
                 (src/mainline/debian/overlay/, and panel-volume.sh beside it, which adds the volume
                 control to /etc/xdg/xfce4/panel/default.xml); built by third_party/build-debian.sh.
                 Its /usr/lib/firmware adds, from linux-firmware 20251111, for Wi-Fi drivers built
                 as modules: rtw88/rtw8822b_fw.bin (Realtek; LICENCE.rtlwifi_firmware.txt beside
                 it) and brcm/brcmfmac43236b.bin 5.90.188.22 (Broadcom, the TV's built-in Wi-Fi;
                 LICENCE.broadcom_bcm43xx beside it), redistributable, not open source.
mainline/kodi.img
                 Kodi's root: Debian 13 "trixie" armel, Kodi and what it needs, unmodified Debian
                 packages (each under its own licence: /usr/share/doc/*/copyright in the image;
                 list and versions in kodi-packages.txt), and this project's Kodi settings and
                 kodi-play (src/mainline/kodi/); built by third_party/build-kodi.sh.
mainline/pvr/pvrsrvkm.ko
                 The PowerVR SGX services kernel module: Imagination Technologies' DDK 1.9 as
                 released by Texas Instruments (git.ti.com/graphics/omap5-sgx-ddk-linux, tag
                 TI_LINUX_OMAP_SGX_DDK_1.9_2253347), Dual MIT/GPL-2.0
                 (PowerVR-DDK-kernel-MIT.txt, Linux-GPL-2.0.txt), with this project's patches
                 and MT5398 system layer (src/mainline/sgx/); built by third_party/build-sgx.sh.
mainline/pvr/sgxgltest, mainline/pvr/libpvrEWS_NullWSEGL.so, mainline/pvr/libgbm.so.1,
                 mainline/pvr/pvrtest.sh
                 This project (MIT, ncplus-MIT.txt), src/mainline/sgx/.
mainline/fire.sh, tools/*
                 This project (MIT, ncplus-MIT.txt). The tools are statically linked with the
                 glibc (LGPL-2.1, glibc-LGPL-2.1.txt) of the openlgtv buildroot-nc4 toolchain. tools/ncboot also
                 contains FreeType (portions of this software are copyright (c) The FreeType
                 Project, www.freetype.org; FreeType License), zlib (zlib License) and bzip2
                 (bzip2 License), from that toolchain; it draws with the TV's own LG font.
EOF

cat > "$P/README.txt" <<'EOF'
Debian for LG NetCast TVs (MediaTek MT5398)

Debian 13 "trixie" (armhf) on mainline Linux @KV@, with an Xfce desktop on the TV panel. While it runs, it
replaces LG's system entirely. LG's system starts it without changing the TV: a kernel module (nckexec)
warm-boots the new kernel from RAM, and Debian is an image file on this USB stick. The only files written to
the TV's flash are the two of the autostart (see Boot). Rebooting Debian brings back LG's system, which then
starts Linux again while the stick is in.

EXPERIMENTAL. Tested on one MT5398 NetCast TV. NO WARRANTY: use it at your own risk.

Before you start
  - A root shell on the TV (telnet to port 23).
  - The TV must pass "tools/ncpreflight" (read-only). On one that doesn't, a boot that goes wrong can leave
    the TV permanently unbootable, so fire.sh refuses. Don't bypass it. For help passing the check, join
    #netcast on the openlgtv Discord.
  - A FAT32 USB stick of 8 GB or more, and a USB keyboard and mouse (a wireless set with one receiver
    saves a port).
  - For the network: a USB Ethernet adapter (ASIX AX88179/AX88772, Realtek RTL8152/8153, SMSC95xx,
    CDC ECM/NCM), the TV's built-in Wi-Fi, or a USB Wi-Fi adapter with an Atheros AR9170 or Realtek
    RTL8822BU. Every Wi-Fi interface connects, so unplug one you don't need. Ethernet is preferred.

Install
  Unzip this archive onto the root of the stick: a "netcast" folder and four .example files. Your settings
  go beside them; copy an example to its real name and edit the copy (the .example files are never read):
    authorized_keys   your public SSH key(s), one per line. They log in as root.
    wifi.conf         network name and passphrase.
    rc.local          commands run as root at every boot (time zone, mounts, volume, a Bluetooth
                      keyboard); uncomment what you want. Output goes to rc.local.log beside it.
    hostname          the TV's name on the network (default "netcast").

Boot
  Over telnet, a dry run first (checks everything, boots nothing), then the boot:
      sh /mnt/usb/usb*/Drive1/netcast/mainline/fire.sh probe
      nohup sh /mnt/usb/usb*/Drive1/netcast/mainline/fire.sh go >/dev/null 2>&1 &
  The telnet session drops; the desktop is up in about a minute. fire.sh first presses the remote's HOME key
  and waits 8 s, because the speakers only play Linux's sound if LG was playing its input at the jump
  (NETCAST_HOME=0 skips it). It also sets the panel to 60 Hz (NETCAST_HZ=50, or NETCAST_HZ=keep for LG's
  rate, chooses otherwise). If fire.sh refuses, netcast/mainline/fire.log says why. If the TV freezes, the
  watchdog restarts LG's system within about 2.5 min, and fire-history.log says how far it got.

  Autostart: every fire.sh run makes sure LG's /mnt/cache/browser/extra_conf (run at every boot) ends with a
  block that runs "fire.sh boot" from the stick, through a setuid copy of /bin/su at
  /mnt/lg/cmn_data/browser/su. These are the only files fire.sh writes on the TV's flash. The old extra_conf
  is saved at the root of the stick (extra_conf.orig, extra_conf.bak); put extra_conf.orig back to remove
  the autostart. To stay in LG's system: unplug the stick, or put a file named noautostart at its root.

Updating
  From Debian: Applications > System > Check for Updates, or "netcast-update". It downloads the release,
  checks its signature and unpacks it beside "netcast" as "netcast.new" (about 5 GB free needed); the next
  fire.sh run swaps them and keeps "netcast.old" ("netcast-update --rollback" goes back).
  By hand: delete the "netcast" folder and unzip the new release.
  Either way the files at the root of the stick stay: your settings, the TV's SSH host keys
  (ssh_host_keys) and Bluetooth pairings (bluetooth.tar). The new debian.img replaces everything you
  installed or saved in the old one.

Using Debian
  - "tv" is logged in (no password, sudo without one) to the Media Center; its Exit starts the Xfce
    desktop. Ctrl+Alt+F1 is a root console, Ctrl+Alt+F7 the screen again. A file netcast/mainline/console on the stick gives a text console only.
  - SSH: ssh root@<the TV's address>, with a key from authorized_keys. "tv" can't log in over SSH until you
    give it a password ("sudo passwd tv"); make it a strong one.
  - apt works as on any Debian system. The image is 3 GB (FAT32 caps files at 4 GB), ~1.3 GB of it free.
  - Network shares: sudo mount -t cifs //SERVER/SHARE /mnt -o username=NAME,uid=tv,gid=tv
                    sudo mount -t nfs SERVER:/EXPORT /mnt
  - Containers: podman and podman-compose, as root or as tv. Images for linux/arm/v7 only.
  - LG's own remote (not other brands'): arrows, OK = Enter, Back = Esc, Vol, Mute, CH +/- = Page Up/Down,
    colours = F1-F4. Power shuts Debian down to standby; three presses within 30 s force it off.
  - The Media Center (music and movies, for the remote) starts at boot, without the desktop; Blue or Exit
    starts the desktop, Home comes back. Terminal in its top menu opens a terminal (for a keyboard).
  - Kodi, also in the Media Center's top menu, drawn by the TV's GPU. It needs LG's GPU libraries, which
    fire.sh copies from the TV (netcast/mainline/pvr/lib); without them the entry isn't shown. It takes
    about 40 s to start. Films play on the TV's video decoder, as in the Media Center: OK pauses, Left/Right
    10 s, Down/Up 60 s, Back stops; nothing is shown over the film. Music plays in Kodi. Its power menu's
    Exit goes back to the Media Center.
  - Back to LG's system: "sudo reboot" (~1 min), which starts Linux again unless the stick has noautostart.

What works
  Both CPU cores; 1920x1080; sound through the TV speakers; all four USB ports (FAT, exFAT, NTFS, ext4);
  Ethernet and Wi-Fi; Bluetooth keyboards with a USB dongle; the LG remote; backlight brightness, following
  the room light. Video: H.264 is decoded by the TV's hardware and shown on its video plane, smooth up to
  1080p60, with the panel at 48 or 50 Hz for films at 24 or 25 fps (Parole and the Media Center play this
  way). Other codecs are decoded by the CPU: fine for SD. Live TV (ATSC, an antenna): the Media Center's
  Live TV scans for channels and plays them, with MediaTek's demodulator firmware, which fire.sh copies
  from the TV into netcast/mainline/firmware. The HDMI inputs, in the Media Center: 1080p60 sources, no sound.

Not working
  HDMI sound and other HDMI modes, interlaced video, hardware decoding of codecs other than H.264 and MPEG-2, GPU
  acceleration of the desktop.

GPU (for developers)
  The PowerVR SGX544 runs under Debian with LG's own OpenGL ES libraries, which fire.sh copies from the TV
  into netcast/mainline/pvr/lib (they are not in this package). Kodi draws with it. A test, as root:
      sh /mnt/stick/netcast/mainline/pvr/pvrtest.sh
  It renders off-screen; results go to pvrtest.log and frame.ppm beside it. An empty file
  netcast/mainline/pvrtest runs it at every boot.

Tools for LG's system (in tools/, over telnet)
  ncpreflight          whether this TV may boot another kernel (read-only). fire.sh runs it.
  ncdebug status       the debug level (read-only). "set"/"toggle" write the TV's settings EEPROM (a dry run
                       without --yes): read Safety in the project's README first.
  nckey KEY            send a remote key, e.g. "nckey home". "nckey instart" opens LG's service menu, whose
                       Tool Option / Area Option / ADC / White Balance changes are permanent.
  evdump [secs]        print every input event.
  ncnetkeep [-v]       Wi-Fi keep-alive for LG's system (its Wi-Fi never receives broadcasts, so routers
                       lose it every ~20 min): nohup tools/ncnetkeep >/dev/null 2>&1 &
  ncrate               the panel's refresh rate; "ncrate 60" or "ncrate 50" sets it until the next power
                       cycle, "ncrate release 50" puts LG's own 50 Hz back.
  memscan              read physical memory. LG's system can read the last Debian boot's kernel log from
                       RAM: tools/memscan -r 0x3e000000 0x100000 > /tmp/ramoops.bin

Source code and licences: LICENSES/NOTICE.txt.
EOF
sed -i "s/@KV@/$KV/" "$P/README.txt"
if [ $SGX_OPEN = 1 ]; then
	cat >> "$P/LICENSES/NOTICE.txt" <<'EOF'
mainline/sgx-open/powervr_sgx.ko
                 powervr_sgx, the open PowerVR SGX DRM driver (github.com/The1TrueJoe/powervr_sgx,
                 GPL-2.0-only, Linux-GPL-2.0.txt), with this project's MT5398 changes
                 (src/mainline/sgx-open/patches/); built by third_party/build-sgx-open.sh.
mainline/sgx-open/{gpu-sched,drm_exec,drm_gpuvm,drm_shmem_helper}.ko
                 Linux's DRM helpers, from the kernel above (GPL-2.0, Linux-GPL-2.0.txt).
mainline/sgx-open/sgx544mp1_ukernel.bin
                 The open SGX microkernel from the same project (MIT, powervr_sgx-MIT.txt), built
                 for one core.
mainline/sgx-open/armel/
                 Mesa 26.2.5 (mesa3d.org; MIT and the other licences in Mesa-license.rst) with that
                 project's sgx driver and patches (MIT, powervr_sgx-MIT.txt).
mainline/sgx-open/sgxopen.sh
                 This project (MIT, ncplus-MIT.txt), src/mainline/sgx-open/.
EOF
	python3 -I - "$P/README.txt" <<'PY'
import sys
p = sys.argv[1]
s = open(p).read()
anchor = "  netcast/mainline/pvrtest runs it at every boot.\n"
assert s.count(anchor) == 1
s = s.replace(anchor, anchor + """  On trial: an open driver (powervr_sgx and Mesa, netcast/mainline/sgx-open), which needs none of LG's
  libraries. "gpu_driver open" in rc.local draws Kodi with it; LG's stays the default. One driver a boot
  (no netcast/mainline/pvrtest with it). A test, as root:
      sh /mnt/stick/netcast/mainline/sgx-open/sgxopen.sh test
  Results go to sgxopen.log beside it.
""")
open(p, "w").write(s)
PY
fi

# --- zip (plain files for FAT; debian.img is > 2 GB, so the archive is ZIP64) ---
python3 -I - "$S" "$ZIP" <<'PY'
import os, sys, zipfile
src, zp = sys.argv[1], sys.argv[2]
with zipfile.ZipFile(zp, "w", zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as z:
    for root, dirs, files in os.walk(src):
        dirs.sort()
        for f in sorted(files):
            full = os.path.join(root, f)
            z.write(full, os.path.relpath(full, src))
PY
rm -rf "$S"
ls -la "$ZIP"
python3 -I -c 'import sys, zipfile; [print("%11d  %s" % (i.file_size, i.filename)) for i in zipfile.ZipFile(sys.argv[1]).infolist()]' "$ZIP"
