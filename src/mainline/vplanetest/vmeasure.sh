#!/bin/sh
# vmeasure.sh <label> [clip]: measure one video playback on the video plane (as root on the TV,
# Debian; 1080p phase A).
#
# Zeroes the mt5398-vdec and mt5398-vplane debugfs counters, then
#   - with [clip]: plays it through playbin + netcastsink as user tv on the desktop's display and
#     PulseAudio (the same sinks Parole uses), with gst-launch -m;
#   - without: waits up to 3 minutes for a playback started by hand (Parole).
# While it plays: vmstat 1 and top -H every 5 s. It ends when the video plane gets no new frame
# for 3 s (or after 120 s). Results go to /var/tmp/vmeasure/<label>/ (the player, user tv, writes there too); one summary line on stdout:
#   label jobs busy-us untile-us tile-us tile-us-max queued tiled flips vp-dropped nofree
#   lat-us-avg lat-us-max sink-rendered sink-dropped cpu-idle%
# NETCASTSINK_DEADLINE_MS / _IO_MODE / _QOS are passed on to the player when set.
set -u
label=${1:?usage: vmeasure.sh <label> [clip]}
clip=${2:-}
D=/sys/kernel/debug
VD=$D/mt5398-vdec/stats VP=$D/mt5398-vplane/stats
O=/var/tmp/vmeasure/$label
grep -q '^jobs' $VD 2>/dev/null && grep -q '^queued' $VP 2>/dev/null ||
	{ echo "no phase A counters in $VD / $VP: load the new modules (vinstall.sh)" >&2; exit 1; }
rm -rf $O && mkdir -p $O && chmod 777 $O

# value after key $1 in file $2
get() { tr ' ' '\n' < $2 | awk -v k="$1" 'p { print; exit } $0 == k { p = 1 }'; }
queued() { cat $VP > $O/.vp; get queued $O/.vp; }

echo 0 > $VD
echo 0 > $VP
gpid=
if [ -n "$clip" ]; then
	[ -r "$clip" ] || { echo "no $clip" >&2; exit 1; }
	uid=$(id -u tv)
	runuser -u tv -- env DISPLAY=:0 XDG_RUNTIME_DIR=/run/user/$uid \
		NETCASTSINK_STATS=$O/sink.txt GST_DEBUG=netcastsink:4 GST_DEBUG_FILE=$O/gst-debug.txt \
		${NETCASTSINK_DEADLINE_MS:+NETCASTSINK_DEADLINE_MS=$NETCASTSINK_DEADLINE_MS} \
		${NETCASTSINK_IO_MODE:+NETCASTSINK_IO_MODE=$NETCASTSINK_IO_MODE} \
		${NETCASTSINK_QOS:+NETCASTSINK_QOS=$NETCASTSINK_QOS} \
		gst-launch-1.0 -m playbin uri="file://$clip" video-sink=netcastsink > $O/gst.txt 2>&1 &
	gpid=$!
else
	echo "waiting for a playback (start the clip in Parole)..." >&2
fi

t=0
while [ "$(queued)" = 0 ]; do
	sleep 1; t=$((t + 1))
	[ $t -lt 180 ] || { echo "no playback started" >&2; exit 1; }
	[ -z "$gpid" ] || kill -0 $gpid 2>/dev/null || { echo "player exited, see $O/gst.txt" >&2; exit 1; }
done
vmstat 1 > $O/vmstat.txt 2>&1 &
vpid=$!
top -b -H -d 5 > $O/top.txt 2>&1 &
tpid=$!

last=-1 same=0 t=0
while [ $same -lt 3 ] && [ $t -lt 120 ]; do
	sleep 1; t=$((t + 1))
	q=$(queued)
	if [ "$q" = "$last" ]; then same=$((same + 1)); else same=0; last=$q; fi
done
cat $VD > $O/vdec.txt
cat $VP > $O/vplane.txt
kill $vpid $tpid 2>/dev/null
if [ -n "$gpid" ]; then
	# EOS ends it; a stalled one is stopped (gst-launch -e not needed: nothing is recorded)
	sleep 2
	kill -INT $gpid 2>/dev/null
	wait $gpid 2>/dev/null
fi
sleep 1
grep -E 'rendered' $O/sink.txt 2>/dev/null | tail -1 > $O/.sink
# CPU idle: mean of vmstat's "id" column over the playback, first sample (since boot) skipped
idle=$(awk 'NR == 2 { for (i = 1; i <= NF; i++) if ($i == "id") c = i; next }
	    NR > 3 && c && $c ~ /^[0-9]+$/ { s += $c; n++ } END { if (n) printf "%d", s / n; else print "-" }' $O/vmstat.txt)
v() { x=$(get $1 $2); echo ${x:--}; }
echo "$label $(v jobs $O/vdec.txt) $(v busy-us-avg $O/vdec.txt) $(v untile-us-avg $O/vdec.txt)" \
	"$(v tile-us-avg $O/vplane.txt) $(v tile-us-max $O/vplane.txt) $(v queued $O/vplane.txt)" \
	"$(v tiled $O/vplane.txt) $(v flips $O/vplane.txt) $(v dropped $O/vplane.txt) $(v nofree $O/vplane.txt)" \
	"$(v lat-us-avg $O/vplane.txt) $(v lat-us-max $O/vplane.txt)" \
	"$(v rendered $O/.sink) $(v dropped $O/.sink) $idle" | tee $O/summary.txt
