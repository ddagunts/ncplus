#!/bin/sh
# Warm-boot the mainline kernel through nckexec. Lives in <stick>/netcast/mainline/ next to
# nckexec.ko, Image and mt5398-lg-netcast.dtb (third_party/build-mainline.sh); ncpreflight is
# found in ../tools.
#
#   sh fire.sh probe                          # stage + OSD dry run, nothing is booted
#   nohup sh fire.sh go >/dev/null 2>&1 &     # boot it (irreversible until power-cycle)
#   sh fire.sh boot                           # "go", from LG's extra_conf at every boot
#
# Every run (once ncpreflight says ok) also makes sure LG's /mnt/cache/browser/extra_conf
# starts "fire.sh boot" at every boot, so Linux starts by itself whenever the stick is in
# (see "Autostart" below; a file named noautostart at the root of the stick skips it).
#
# "probe" loads nckexec (which reads the Image and DTB into staging pages), asks it to decode
# OSD plane 3 exactly as the real fire would, logs the result to fire.log and unloads again.
# "go" does the same staging, then hands over. If nckexec refuses (OSD not in the expected
# state, CPU1 offline, ...) the stock system keeps running and fire.log says why.
#
# nckexec takes the panel over from LG's compositor, whose OSD is only in a known state while
# an app window is up (on plane 3 or, seen on other screens than HOME, plane 2). If none is
# (nothing loaded, e.g. after a return from mainline), both modes first start ncboot, a "Starting Linux" splash app (run through
# run-app.sh, found next to this script or in ../tools or ../apps), and wait until it shows.
#
# The panel keeps the refresh rate it has at the jump. "go" first sets it to 60 Hz with ncrate
# (found next to this script or in ../tools); NETCAST_HZ=50 or NETCAST_HZ=keep in the
# environment choose otherwise. If the rate can't be set the boot goes on at the rate there is
# (fire.log says so); if nckexec then refuses, the old rate is put back. "probe" only
# reports the rate.
#
# Sound: the TV speakers only play Linux's audio if one of LG's audio decoders was playing
# when it jumped, as LG does on its HOME screen and live input (they play the current input),
# but not in an app such as LG's media player once playback stopped. So both modes first
# press the remote's HOME key (nckey, in ../tools) and wait 8 s; whether that opens HOME or
# goes back to the live input, the input then plays. NETCAST_HOME=0 skips it.
#
# Tuner: LG sets the tuner path up only when it first plays the antenna input after power-on.
# If it hasn't yet (its front-end power-down bit is still set), both modes first press the TV
# key and wait 10 s, so Live TV locks under Linux. NETCAST_TVKEY=0 skips it.
#
# fire-history.log (next to this script) gets a line per step, synced at once: after a TV
# that froze, it shows how far fire.sh got. nckexec starts the watchdog at the point of no
# return, so a hang after that resets the TV into LG's software in about 2.5 min; the next
# run then adds nckexec's "last fire" line (how far that fire got, kept in the RAM hole).
#
# Updates: if netcast-update (in Debian) staged a new release in <stick>/netcast.new, both
# modes first swap it in (the current folder becomes netcast.old) and run its fire.sh.
#
# WARNING: never boot a different (non-stock) kernel on a TV that doesn't pass ncpreflight.
# A kernel that misbehaves can leave it permanently unbootable. This script refuses unless
# ncpreflight says ok; don't bypass it.
K=$(cd "$(dirname "$0")" && pwd)
MODE=${1:-}
case "$MODE" in probe|go|boot) ;; *) echo "usage: fire.sh probe|go|boot" >&2; exit 2;; esac
HZ=${NETCAST_HZ:-60}
case "$HZ" in 60|50|keep) ;; *) echo "fire.sh: NETCAST_HZ must be 60, 50 or keep" >&2; exit 2;; esac
HIST="$K/fire-history.log"
hist() {
	echo "$(date '+%F %T') up $(cut -d' ' -f1 /proc/uptime)s $MODE: $*" >> "$HIST"
	sync
}
if [ -f "$HIST" ] && [ "$(wc -l < "$HIST")" -gt 400 ]; then
	tail -n 200 "$HIST" > "$HIST.tmp" && mv "$HIST.tmp" "$HIST"
fi
hist "start"

# one fire.sh at a time (the boot-time one and one started by hand, say). An update's fire.sh
# keeps the pid (exec), so it passes.
LOCK=/tmp/ncplus-fire.lock
if ! mkdir $LOCK 2>/dev/null; then
	p=$(cat $LOCK/pid 2>/dev/null)
	if [ -n "$p" ] && [ "$p" != $$ ] && kill -0 "$p" 2>/dev/null; then
		echo "fire.sh: another fire.sh is running (pid $p)" >&2
		hist "another fire.sh is running (pid $p)"
		exit 1
	fi
fi
echo $$ > $LOCK/pid

# An update that netcast-update (in Debian) staged in netcast.new beside the netcast folder:
# netcast becomes netcast.old (netcast-update --rollback stages it again) and netcast.new
# becomes netcast, then the new fire.sh runs. Only if netcast.new/UPDATE-READY is there
# (netcast-update writes it last) and so is every file a jump needs.
install_update() {
	S=${K%/netcast/mainline}
	[ "$S" != "$K" ] && [ -f "$S/netcast.new/UPDATE-READY" ] || return 0
	for f in VERSION mainline/fire.sh mainline/nckexec.ko mainline/Image \
		mainline/mt5398-lg-netcast.dtb mainline/debian.img tools/ncpreflight; do
		if [ ! -s "$S/netcast.new/$f" ]; then
			echo "fire.sh: the update in netcast.new has no $f: not installed" >&2
			hist "update in netcast.new not installed: no $f"
			return 0
		fi
	done
	from=$(cat "$S/netcast/VERSION" 2>/dev/null)
	to=$(cat "$S/netcast.new/VERSION")
	echo "fire.sh: installing $to (was ${from:-unknown})"
	if [ -e "$S/netcast.old" ] && ! rm -rf "$S/netcast.old"; then
		hist "update not installed: can't remove netcast.old"
		return 0
	fi
	cp "$HIST" "$S/netcast.new/mainline/" 2>/dev/null
	if ! mv "$S/netcast" "$S/netcast.old"; then
		hist "update not installed: can't rename netcast"
		return 0
	fi
	sync
	# a power cut right here leaves netcast.old and netcast.new: rename netcast.new to netcast
	if ! mv "$S/netcast.new" "$S/netcast"; then
		mv "$S/netcast.old" "$S/netcast"
		sync
		hist "update not installed: can't rename netcast.new"
		return 0
	fi
	rm -f "$S/netcast/UPDATE-READY"
	sync
	hist "installed $to (was ${from:-unknown}, now in netcast.old)"
	export NETCAST_UPDATED="$to"
	exec sh "$K/fire.sh" "$@"
}
[ -n "${NETCAST_UPDATED:-}" ] || install_update "$@"

for f in nckexec.ko Image mt5398-lg-netcast.dtb; do
	[ -s "$K/$f" ] || { echo "fire.sh: missing $K/$f" >&2; exit 1; }
done
NCRATE=
for d in "$K" "$K/../tools"; do [ -x "$d/ncrate" ] && NCRATE=$d/ncrate && break; done
PREFLIGHT=
for d in "$K" "$K/../tools"; do [ -x "$d/ncpreflight" ] && PREFLIGHT=$d/ncpreflight && break; done
NCKEY= MEMSCAN=
for d in "$K" "$K/../tools"; do [ -z "$NCKEY" ] && [ -x "$d/nckey" ] && NCKEY=$d/nckey; done
for d in "$K" "$K/../tools"; do [ -z "$MEMSCAN" ] && [ -x "$d/memscan" ] && MEMSCAN=$d/memscan; done
[ -n "$PREFLIGHT" ] || { echo "fire.sh: ncpreflight not found: refusing" >&2; exit 1; }
if ! RESULT=$("$PREFLIGHT" 2>&1) || [ "$RESULT" != "preflight: ok" ]; then
	echo "fire.sh: ${RESULT:-preflight failed}: refusing to boot another kernel" >&2
	exit 1
fi

# Autostart: LG's system runs /mnt/cache/browser/extra_conf (as user browser) at every boot.
# Every run makes sure it ends with the block below, which starts "fire.sh boot" from the stick
# through a setuid copy of /bin/su, and that the copy is there. These two are the only files
# fire.sh writes on the TV's flash, and only when they aren't right yet: extra_conf is
# backed up to the root of the stick first (extra_conf.orig once, extra_conf.bak each time),
# keeps everything else except other lines that start a netcast/mainline/fire.sh (an older,
# hand-written autostart), and is replaced by rename. A file named noautostart at the root of
# the stick makes "boot" stop there.
EXTRA=/mnt/cache/browser/extra_conf
SU=/mnt/lg/cmn_data/browser/su
AUTO_BEGIN="# ncplus autostart: begin"
AUTO_END="# ncplus autostart: end"
STICK=${K%/netcast/mainline}
auto_block() {
	cat <<EOF
$AUTO_BEGIN (netcast/mainline/fire.sh on the USB stick keeps this block as it is)
# Starts Linux from the stick at every boot: "fire.sh boot" as root, through $SU.
# A file named noautostart at the root of the stick skips it.
(
	n=0
	while [ \$n -lt 60 ]; do
		for f in /mnt/usb/usb*/Drive*/netcast/mainline/fire.sh; do
			if [ -f "\$f" ]; then
				$SU -c "sh \$f boot"
				exit 0
			fi
		done
		n=\$((n + 1))
		sleep 2
	done
) </dev/null >/dev/null 2>&1 &
$AUTO_END
EOF
}
su_ok() {
	[ -f $SU ] && [ ! -L $SU ] || return 1
	set -- $(ls -ln $SU)
	[ "$1" = -rwsr-xr-x ] && [ "$3" = 0 ] && [ "$(wc -c < $SU)" = "$(wc -c < /bin/su)" ]
}
ensure_autostart() {
	[ "$(id -u)" = 0 ] && [ -d "${EXTRA%/*}" ] || return 0
	if ! su_ok; then
		mkdir -p "${SU%/*}"
		if cp /bin/su $SU.ncplus && chown 0:0 $SU.ncplus && chmod 4755 $SU.ncplus && sync &&
			mv $SU.ncplus $SU && sync; then
			hist "autostart: copied /bin/su to $SU (4755)"
		else
			rm -f $SU.ncplus
			hist "autostart: copying /bin/su to $SU failed"
		fi
	fi
	rest=
	[ -f $EXTRA ] && rest=$(sed -e "/^$AUTO_BEGIN/,/^$AUTO_END/d" -e '\#netcast/mainline/fire\.sh#d' $EXTRA)
	if [ -n "$rest" ]; then
		new=$(printf '%s\n%s' "$rest" "$(auto_block)")
	else
		new=$(printf '#!/bin/sh\n%s' "$(auto_block)")
	fi
	[ -f $EXTRA ] && [ "$(cat $EXTRA)" = "$new" ] && return 0
	if [ -f $EXTRA ]; then
		[ -f "$STICK/extra_conf.orig" ] || cp $EXTRA "$STICK/extra_conf.orig"
		cp $EXTRA "$STICK/extra_conf.bak" || { hist "autostart: no backup of extra_conf: not changed"; return 0; }
		cp -p $EXTRA $EXTRA.ncplus
	else
		: > $EXTRA.ncplus && chmod 755 $EXTRA.ncplus
	fi
	if printf '%s\n' "$new" > $EXTRA.ncplus && sync && mv $EXTRA.ncplus $EXTRA && sync; then
		hist "autostart: extra_conf updated (the old one in extra_conf.bak at the root of the stick)"
	else
		rm -f $EXTRA.ncplus
		hist "autostart: writing extra_conf failed"
	fi
}
ensure_autostart
if [ "$MODE" = boot ] && [ -e "$STICK/noautostart" ]; then
	hist "noautostart on the stick: staying in LG's system"
	exit 0
fi

# The TV's own OpenGL ES userspace (PowerVR DDK 1.9, LG's build) for the mainline SGX driver:
# copied from this TV's read-only lglib onto the stick once, never shipped by us.
PVRLIB="$K/pvr/lib"
if [ ! -s "$PVRLIB/libsrv_um.so" ] && [ -d /mnt/lg/res/lglib ]; then
	mkdir -p "$PVRLIB"
	for f in pvrsrvinit libsrv_um.so libsrv_init.so libIMGegl.so libEGL.so.1.4 \
		libGLESv2.so.2.0 libGLESv1_CM.so.1.1 libglslcompiler.so libusc.so libpvr2d.so \
		libpvrPVR2D_NullWSEGL.so libPVRScopeServices.so; do
		[ -f "/mnt/lg/res/lglib/$f" ] && cp "/mnt/lg/res/lglib/$f" "$PVRLIB/"
	done
	sync
fi

# The tuner's ATSC demodulator firmware (MediaTek's, 32 KB: ucCodeImage_98 in LG's driver
# module) for mt5398-dtd: cut out of this TV's module onto the stick once, never shipped by us.
# The initramfs copies it into Debian's /usr/lib/firmware. od and dd only, by the ELF symbol.
u32() { od -A n -t u4 -j "$2" -N 4 "$1" | tr -d ' '; }
u16() { od -A n -t u2 -j "$2" -N 2 "$1" | tr -d ' '; }
dtd_fw() {	# <LG .ko> <out>
	ko=$1; shoff=$(u32 "$ko" 32); shnum=$(u16 "$ko" 48); i=0; symoff=
	while [ "$i" -lt "${shnum:-0}" ]; do
		sh=$((shoff + i * 40))
		if [ "$(u32 "$ko" $((sh + 4)))" = 2 ]; then	# SHT_SYMTAB
			symoff=$(u32 "$ko" $((sh + 16))); symsize=$(u32 "$ko" $((sh + 20)))
			stroff=$(u32 "$ko" $((shoff + $(u32 "$ko" $((sh + 24))) * 40 + 16)))
			break
		fi
		i=$((i + 1))
	done
	[ -n "$symoff" ] || return 1
	# one Elf32_Sym per line: name value size info|other|shndx
	od -A n -t u4 -j "$symoff" -N "$symsize" "$ko" | while read -r name value size info; do
		[ "$size" = 32768 ] || continue
		[ "$(dd if="$ko" bs=1 skip=$((stroff + name)) count=15 2>/dev/null | tr -d '\0')" = ucCodeImage_98 ] || continue
		off=$(($(u32 "$ko" $((shoff + (info >> 16) * 40 + 16))) + value))
		[ $((off % 4)) = 0 ] && dd if="$ko" of="$2" bs=4 skip=$((off / 4)) count=8192 2>/dev/null
		break
	done
	[ "$(wc -c < "$2" 2>/dev/null)" = 32768 ] || { rm -f "$2"; return 1; }
}
DTDFW="$K/firmware/mt5398-dtd.bin"
if [ ! -s "$DTDFW" ] && [ -f /mnt/vendor/dtv_driver_adpt.ko ]; then
	mkdir -p "$K/firmware"
	if dtd_fw /mnt/vendor/dtv_driver_adpt.ko "$DTDFW.new" && mv "$DTDFW.new" "$DTDFW"; then
		hist "tuner: demodulator firmware copied from LG's driver"
	else
		hist "tuner: no demodulator firmware found in /mnt/vendor/dtv_driver_adpt.ko"
	fi
	sync
fi

SPLASH=
FORCED=
RATELOG=/tmp/ncrate.log
rm -f $RATELOG
# what nckexec and ncrate said; nckexec's lines go to the kernel log
save_log() {
	dmesg | grep nckexec > "$K/fire.log"
	[ -f $RATELOG ] && cat $RATELOG >> "$K/fire.log"
}
undo() {
	hist "${1:-gave up}"
	[ -n "$FORCED" ] && "$NCRATE" release "$FORCED" >> $RATELOG 2>&1
	[ -n "$SPLASH" ] && kill "$SPLASH" 2>/dev/null	# SIGTERM: libnc unregisters cleanly
	save_log
	rmmod nckexec 2>/dev/null
	echo 1 > /sys/devices/system/cpu/cpu1/online
	sync
}

grep -q nckexec /proc/modules && rmmod nckexec
sync
# CPU1 stays online: the DTB's nckexec,cpu1-hold has nckexec park it for the mainline SMP
# enable-method (an older DTB without it makes nckexec refuse until CPU1 is offline).
echo 1 > /sys/devices/system/cpu/cpu1/online 2>/dev/null
if ! insmod "$K/nckexec.ko" image="$K/Image" dtb="$K/mt5398-lg-netcast.dtb"; then
	undo
	exit 1
fi
hist "$(dmesg | sed -n 's/.*nckexec: \(last fire: .*\)/\1/p' | tail -n 1)"
GO=/sys/module/nckexec/parameters/go
READY=/tmp/ncboot.ready

# the speaker DAC's source (AUDIO 0xf0005204 bits 2:0; 5 while LG plays an input or a file)
dac0() {
	[ -n "$MEMSCAN" ] || { echo "?"; return; }
	v=$("$MEMSCAN" -r 0xf0005204 4 2>/dev/null | od -A n -t u4 | tr -d ' ')
	[ -n "$v" ] && echo $((v & 7)) || echo "?"
}

# Live TV for the tuner: LG sets the demodulator and its analog front end up only when it first
# plays the antenna input after power-on (the front end's power-down bit, 0xf0061400 bit 0, is
# still set until then). mt5398-dtd powers the front end up itself, but only reaches a full lock
# after LG's own setup, so on a start straight into another input LG is switched to Live TV for
# a few seconds (the TV key). NETCAST_TVKEY=0 skips it.
afe_off() {
	[ -n "$MEMSCAN" ] || return 1
	v=$("$MEMSCAN" -r 0xf0061400 4 2>/dev/null | od -A n -t u4 | tr -d ' ')
	[ -n "$v" ] && [ $((v & 1)) = 1 ]
}
if [ "${NETCAST_TVKEY:-1}" != 0 ] && [ -n "$NCKEY" ] && afe_off; then
	"$NCKEY" 377 > /dev/null 2>&1	# KEY_TV
	sleep 10
	afe_off && hist "TV key: LG's tuner front end still off" || hist "TV key: LG set its tuner up"
fi

# HOME (or back to the live input): LG then plays the current input on its audio decoders
if [ "${NETCAST_HOME:-1}" != 0 ] && [ -n "$NCKEY" ]; then
	d=$(dac0)
	"$NCKEY" home > /dev/null 2>&1
	sleep 8
	hist "HOME key for sound: speaker DAC source $d -> $(dac0)"
fi

# put ncboot up and wait until it has drawn
start_splash() {
	rm -f $READY
	sh "$RUNAPP" "$NCBOOT" $READY 120 > /tmp/ncboot.log 2>&1 &
	SPLASH=$!	# run-app.sh execs the app: this is its pid
	n=0
	while [ ! -e $READY ]; do
		n=$((n + 1))
		if [ $n -gt 30 ] || ! kill -0 "$SPLASH" 2>/dev/null; then
			echo "fire.sh: ncboot splash did not come up:" >&2
			tail -5 /tmp/ncboot.log >&2
			return 1
		fi
		sleep 1
	done
}

# wait_layer: up to 10 s for LG's 1280x720 layer to show on plane 3 or 2
wait_layer() {
	n=0
	until echo layer > $GO 2>/dev/null; do
		n=$((n + 1))
		[ $n -ge 10 ] && return 1
		sleep 1
	done
}

# set_rate: panel to $HZ, after the splash is up (LG may change the rate with the screen).
# Fails only if the panel must not be handed over now (OSD left faded out: a black screen).
set_rate() {
	if [ -z "$NCRATE" ]; then
		echo "fire.sh: no ncrate: the panel keeps its rate" > $RATELOG
		return 0
	fi
	# what LG's software had, for undo
	FORCED=$("$NCRATE" status 2>/dev/null | sed -n "s/.*LG's driver says \([0-9]*\) Hz.*/\1/p")
	# 2 = it touched nothing: early in LG's boot (autostart) it may not get a clean
	# measurement, which would leave the panel at LG's 50 Hz (and the video plane black)
	for try in 1 2 3; do
		"$NCRATE" "$HZ" > $RATELOG 2>&1
		r=$?
		[ $r = 2 ] && [ "$HZ" != keep ] && [ $try -lt 3 ] || break
		hist "ncrate: $(tail -1 $RATELOG) (try $try, again in 3 s)"
		sleep 3
	done
	cat $RATELOG
	[ $r = 2 ] && FORCED=		# it didn't touch anything
	[ $r != 3 ]
}

give_up() {
	echo "fire.sh: $1" >&2
	hist "$1"
	echo dump > $GO 2>/dev/null		# while the splash is still up
	undo
	tail -8 "$K/fire.log" >&2
	exit 1
}

if ! echo layer > $GO 2>/dev/null; then
	NCBOOT= RUNAPP=
	for d in "$K" "$K/../tools" "$K/../apps"; do
		[ -z "$NCBOOT" ] && [ -x "$d/ncboot" ] && NCBOOT=$d/ncboot
		[ -z "$RUNAPP" ] && [ -f "$d/run-app.sh" ] && RUNAPP=$d/run-app.sh
	done
	if [ -z "$NCBOOT" ] || [ -z "$RUNAPP" ]; then
		echo "fire.sh: no app on screen and no ncboot/run-app.sh to put one up" >&2
		undo
		exit 1
	fi
	echo dump > $GO 2>/dev/null		# the screen fire.sh was started from
	hist "no app on screen: starting the ncboot splash"
	start_splash || give_up "no splash"
	hist "splash up"
	wait_layer || give_up "ncboot is up but LG's layer is on neither plane 3 nor plane 2:"
fi
if [ "$MODE" = probe ]; then
	echo probe > $GO
	[ -n "$NCRATE" ] && "$NCRATE" status > $RATELOG 2>&1
	undo "probe done"
	cat "$K/fire.log"
	exit 0
fi
if [ "$HZ" != keep ]; then
	set_rate || give_up "the rate change left the OSD faded out"
	wait_layer || give_up "LG's layer is gone after the rate change:"
fi
save_log
hist "go"
sleep 1
echo 1 > $GO
# Only reached if nckexec refused before shutting anything down.
undo
exit 1
