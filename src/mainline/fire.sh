#!/bin/sh
# Warm-boot the mainline kernel through nckexec. Lives in <stick>/netcast/mainline/ next to
# nckexec.ko, Image and mt5398-lg-netcast.dtb (third_party/build-mainline.sh); ncpreflight is
# found in ../tools.
#
#   sh fire.sh probe                          # stage + OSD dry run, nothing is booted
#   nohup sh fire.sh go >/dev/null 2>&1 &     # boot it (irreversible until power-cycle)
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
case "$MODE" in probe|go) ;; *) echo "usage: fire.sh probe|go" >&2; exit 2;; esac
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
	"$NCRATE" "$HZ" > $RATELOG 2>&1
	r=$?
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
