#!/bin/sh
# kodi-gpu.sh: Kodi drawn by the SGX544 (proof of concept). Run as root on the TV:
#
#   sudo sh kodi-gpu.sh            # Kodi on vt8 until it quits, then back to the desktop (vt7)
#
# Kodi is Debian's armel build, in its own root ($ROOT: 681 MB, 54 min on the TV), made with
#   sudo -E mmdebstrap --mode=root --variant=apt --architectures=armel \
#     --include=kodi,kodi-repository-kodi,dbus,ca-certificates trixie $ROOT
# (needs mmdebstrap and arch-test; armel runs natively on the Cortex-A9).
# LG's GPU libraries are soft-float, so an armhf Kodi can't load them, and kodi:armel can't sit
# beside the armhf image's own Python. It runs with --windowing=gbm, on:
#   - LG's EGL and GLES (/run/pvr, which pvrtest.sh fills from the stick), under the names
#     Debian's Kodi links (libEGL.so.1, libGLESv2.so.2);
#   - our libgbm.so.1 (netcast_gbm.c) and WSEGL (netcast_wsegl.c): Kodi's gbm_surface is a
#     netcast_window, rendered into by the GPU, flipped onto the panel by Kodi itself.
# Sound: Kodi's PulseAudio output, to the image's pipewire-pulse (its PipeWire output would
# need the armel SPA plugins in the root).
# Kodi needs DRM master, which Xorg holds while its VT (7) is in front: switching to vt8
# makes Xorg drop it, and back to vt7 gives the desktop back.
#
# Files: $P/libgbm.so.1 and $P/libpvrEWS_NullWSEGL.so (third_party/build-sgx.sh's out/sgx),
# with P=<stick>/netcast/mainline/pvr.
set -eu
ROOT=${KODI_ROOT:-/opt/kodi-armel}
P=${PVR_DIR:-/mnt/stick/netcast/mainline/pvr}
L=/run/pvr
G=$ROOT/usr/local/lib/netcast-gpu	# inside the root: libgbm, the EGL/GLES names
U=${KODI_USER:-tv}
VT=8

[ "$(id -u)" = 0 ] || { echo "kodi-gpu.sh: run as root" >&2; exit 1; }
[ -x "$ROOT/usr/lib/arm-linux-gnueabi/kodi/kodi.bin" ] || { echo "no armel Kodi in $ROOT" >&2; exit 1; }

# the GPU: driver, microkernel, LG's libraries in /run/pvr
[ -c /dev/pvrsrvkm ] || sh "$P/pvrtest.sh"
[ -c /dev/pvrsrvkm ] || { echo "kodi-gpu.sh: the GPU didn't start: $P/pvrtest.log" >&2; exit 1; }
chgrp video /dev/pvrsrvkm && chmod 660 /dev/pvrsrvkm	# the module makes it root's only
cp "$P/libpvrEWS_NullWSEGL.so" "$L/"		# the WSEGL with the visual IDs
mkdir -p "$G"
cp "$P/libgbm.so.1" "$G/"
ln -sf /run/pvr/libEGL.so.1.4 "$G/libEGL.so.1"
ln -sf /run/pvr/libGLESv2.so.2.0 "$G/libGLESv2.so.2"

# what Kodi reaches outside its root; PipeWire's client settings and the time zones are the
# image's (the root has the armel PipeWire library, not its config package, and no tzdata)
MOUNTS="dev proc sys run tmp home mnt usr/share/pipewire usr/share/zoneinfo"
for d in $MOUNTS; do
	mkdir -p "$ROOT/$d"
	mountpoint -q "$ROOT/$d" || mount --rbind "/$d" "$ROOT/$d"
done
cp /etc/resolv.conf "$ROOT/etc/resolv.conf" 2>/dev/null || true
cp /etc/localtime "$ROOT/etc/localtime" 2>/dev/null || true
# Kodi's settings: the image's (dirty regions 3: the whole screen on a change, nothing when
# idle; 1 and 2 would ask EGL for preserved buffers, which LG's EGL doesn't offer)
cp /usr/share/kodi/system/advancedsettings.xml "$ROOT/usr/share/kodi/system/" 2>/dev/null ||
	rm -f "$ROOT/usr/share/kodi/system/advancedsettings.xml"
[ -f /usr/share/kodi/system/keymaps/ncplus-remote.xml ] &&
	cp /usr/share/kodi/system/keymaps/ncplus-remote.xml "$ROOT/usr/share/kodi/system/keymaps/"

vt() { if command -v chvt >/dev/null; then chvt "$1"; else busybox chvt "$1"; fi; }	# no kbd
# afterwards, however it ends: the desktop back, and the mounts gone (a later rm -rf of the
# root mustn't go through them into /home and /dev)
cleanup() {
	vt 7
	for d in $MOUNTS; do
		! mountpoint -q "$ROOT/$d" || umount -R "$ROOT/$d"
	done
}
trap cleanup EXIT

uid=$(id -u "$U") gid=$(id -g "$U") groups=$(id -G "$U" | tr ' ' ,)
home=$(getent passwd "$U" | cut -d: -f6)
vt $VT
rc=0
env -i HOME="$home" USER="$U" LANG=C.UTF-8 PATH=/usr/sbin:/usr/bin:/sbin:/bin \
	XDG_RUNTIME_DIR=/run/user/$uid DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/$uid/bus \
	LD_LIBRARY_PATH=/usr/local/lib/netcast-gpu:/run/pvr \
	${NETCAST_GBM_DEBUG:+NETCAST_GBM_DEBUG=1} ${NETCAST_WSEGL_DEBUG:+NETCAST_WSEGL_DEBUG=1} \
	chroot "$ROOT" setpriv --reuid="$uid" --regid="$gid" --groups="$groups" \
	/usr/lib/arm-linux-gnueabi/kodi/kodi.bin --windowing=gbm --audio-backend=pulseaudio "$@" \
	</dev/null || rc=$?
echo "kodi-gpu.sh: Kodi ended with $rc"
exit $rc
