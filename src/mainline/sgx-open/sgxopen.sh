#!/bin/sh
# The open SGX544 stack under Debian: powervr_sgx, its open microkernel and Mesa's sgx driver
# (third_party/build-sgx-open.sh), on trial beside the DDK 1.9 stack (pvr/pvrtest.sh), which
# stays the default. ncplus-kodi runs it when rc.local says gpu_driver open; by hand:
#
#   sudo sh /mnt/stick/netcast/mainline/sgx-open/sgxopen.sh [identify|hw|load|test|takeover]
#     identify  powervr_sgx.sgx544_bringup=0: the reset released, the IDs read, the reset held
#               again, the GPU refused (the module stays loaded, unbound)
#     hw        =1: bound with no microkernel and no render node (debugfs: its registers, the
#               event timer, one EDM task)
#     load      =2, the default: the microkernel started and the render node registered; Mesa
#               copied to /run/sgx-open/armel (what ncplus-kodi binds into Kodi's root)
#     test      load, then upstream's winsys frame test (no Mesa) and sgxgltest (pvr/, the
#               DDK's GLES2 test) on Mesa's EGL; frames to sgx-open/frame-open.ppm
#     takeover  after an oops wedged powervr_sgx (a kernel thread died holding it: rmmod and
#               unbind hang or refuse) and a reboot is out: powervr_sgx_t.ko, the same driver
#               under another name, frees its interrupt handler and takes the GPU over until
#               the next boot, its device nodes out of /dev/dri; then the tests, as test. From
#               then on load and test use powervr_sgx_t (so does ncplus-kodi). Never rmmod
#               powervr_sgx_t: the dead thread holds DRM's own unplug SRCU, so every DRM
#               unplug on that boot waits forever (the rmmod with it)
# identify and hw unload a powervr_sgx loaded in another mode first.
# Lives on the stick as <stick>/netcast/mainline/sgx-open/sgxopen.sh, with the modules, the
# microkernel and Mesa, so it changes without a new debian.img. Logs to the kernel log (ramoops:
# tools/ramlog.py from stock) and to <stick>/netcast/mainline/sgx-open/sgxopen.log.
# One driver a boot: it refuses while pvrsrvkm (the DDK's) is loaded. The tests run on the
# armel userspace in kodi.img (libdrm, expat, libstdc++), mounted read-only for them.
# The watchdog is armed: a GPU or bus hang resets the TV to stock.
M=/mnt/stick/netcast/mainline
O=$M/sgx-open
R=/run/sgx-open
A=$R/armel
MODE=${1:-load}
exec >> "$O/sgxopen.log" 2>&1
log() { echo "sgxopen: $*"; echo "sgxopen: $*" > /dev/kmsg; }
fail() { log "FAIL: $*"; sync; exit 1; }
kmsg() { dmesg | grep -v 'sgxopen:' | grep -i -E 'powervr|pvrsgx|sgx' | tail -${1:-20} | while read -r l; do log "dmesg: $l"; done; }
loaded() { grep -q "^$1 " /proc/modules; }
drv() { basename "$(readlink -f "$1/device/driver" 2>/dev/null)"; }
# the render node $MOD registered, or nothing
node() {
	for d in /sys/class/drm/renderD*; do
		[ "$(drv "$d")" = "$MOD" ] && echo "/dev/dri/$(basename "$d")" && return 0
	done
	return 1
}

case $MODE in
identify) BRINGUP=0 ;;
hw) BRINGUP=1 ;;
load|test|takeover) BRINGUP=2 ;;
*) echo "sgxopen.sh: identify, hw, load, test or takeover, not \"$MODE\"" >&2; exit 2 ;;
esac
# the stand-in, once it has the GPU, until the next boot
MOD=powervr_sgx
if [ "$MODE" = takeover ] || loaded powervr_sgx_t; then
	MOD=powervr_sgx_t
	case $MODE in identify|hw) echo "sgxopen.sh: powervr_sgx_t has the GPU until the next boot" >&2; exit 2 ;; esac
fi
log "start $MODE $(date) kernel $(uname -r) driver $MOD"
for f in drm_exec drm_gpuvm gpu-sched drm_shmem_helper $MOD; do
	[ -f "$O/$f.ko" ] || fail "no $O/$f.ko"
done
[ -f "$O/sgx544mp1_ukernel.bin" ] || fail "no $O/sgx544mp1_ukernel.bin"
grep -q '^pvrsrvkm ' /proc/modules && fail "the DDK's pvrsrvkm is loaded: one driver a boot (reboot without $M/pvrtest)"

if [ $MOD = powervr_sgx ] && loaded powervr_sgx; then
	cur=$(cat /sys/module/powervr_sgx/parameters/sgx544_bringup 2>/dev/null)
	if [ "$cur" != "$BRINGUP" ]; then
		rmmod powervr_sgx || fail "rmmod powervr_sgx (loaded with sgx544_bringup=$cur)"
		log "unloaded powervr_sgx (sgx544_bringup=$cur)"
	fi
fi
if [ $MOD = powervr_sgx_t ] && ! loaded powervr_sgx_t; then
	loaded powervr_sgx || fail "no powervr_sgx to take over: sgxopen.sh test"
	# Mesa looks for its GPU by the DRM driver's name, which both have
	for d in /sys/class/drm/card* /sys/class/drm/renderD*; do
		[ "$(drv "$d")" = powervr_sgx ] || continue
		rm -f "/dev/dri/$(basename "$d")" && log "took the wedged powervr_sgx's /dev/dri/$(basename "$d") out"
	done
	rm -f /dev/dri/by-path/platform-f0040000.gpu-*
fi
if ! loaded $MOD; then
	if [ -e /sys/bus/platform/drivers/mt5398-sgx/f0040000.gpu ]; then
		echo f0040000.gpu > /sys/bus/platform/drivers/mt5398-sgx/unbind && log "unbound mt5398-sgx"
	fi
	# the microkernel from tmpfs: firmware_class looks in its path first, then /lib/firmware
	mkdir -p "$R/firmware/powervr_sgx"
	cp "$O/sgx544mp1_ukernel.bin" "$R/firmware/powervr_sgx/"
	printf %s "$R/firmware" > /sys/module/firmware_class/parameters/path
	for f in drm_exec drm_gpuvm gpu-sched drm_shmem_helper; do
		loaded "$(echo $f | tr - _)" || insmod "$O/$f.ko" || fail "insmod $f"
	done
	log "insmod $MOD sgx544=1 sgx544_bringup=$BRINGUP"
	insmod "$O/$MOD.ko" sgx544=1 sgx544_bringup=$BRINGUP || fail "insmod $MOD"
	sleep 1
fi
kmsg 30
case $MODE in
identify|hw) log "done"; sync; exit 0 ;;
esac
N=$(node) || fail "no $MOD render node"
log "render node $N"

# Mesa, from tmpfs (exec on the FAT stick depends on its mount options), and the names
# sgxgltest dlopens
if [ ! -f "$A/.copied" ] || [ "$O/armel/libgallium-"*.so -nt "$A/.copied" ]; then
	rm -rf "$A"
	mkdir -p "$A"
	cp -r "$O/armel/." "$A/" || fail "no $O/armel"
	chmod 755 "$A"/sgx_frame_test "$A"/sgx_hwt
	ln -sf libEGL.so.1 "$A/libEGL.so"
	ln -sf libGLESv2.so.2 "$A/libGLESv2.so"
	touch "$A/.copied"
fi
[ "$MODE" = load ] && { log "done"; sync; exit 0; }

# The tests: on kodi.img's armel userspace, through its own loader
K=$R/root
mkdir -p "$K"
mountpoint -q "$K" || mount -o ro,loop "$M/kodi.img" "$K" || fail "mount $M/kodi.img"
LIB=$K/usr/lib/arm-linux-gnueabi
run() { GBM_BACKENDS_PATH=$A/gbm timeout 120 "$LIB/ld-linux.so.3" --library-path "$A:$LIB" "$@"; }
log "sgx_frame_test -d $N -n 10"
run "$A/sgx_frame_test" -d "$N" -n 10 2>&1 | while read -r l; do log "$l"; done
kmsg 10
if [ -f "$M/pvr/sgxgltest" ]; then
	cp "$M/pvr/sgxgltest" "$R/" && chmod +x "$R/sgxgltest"
	log "sgxgltest (Mesa)"
	run "$R/sgxgltest" -o "$O/frame-open.ppm" 2>&1 | while read -r l; do log "$l"; done
	kmsg 10
	log "sgxgltest -b (Mesa)"
	run "$R/sgxgltest" -b 2>&1 | while read -r l; do log "$l"; done
	kmsg 10
else
	log "no $M/pvr/sgxgltest: GLES2 test skipped"
fi
umount "$K" 2>/dev/null || log "$K stays mounted (in use: a test stuck in the kernel?)"
log "done"
sync
