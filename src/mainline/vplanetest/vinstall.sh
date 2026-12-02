#!/bin/bash
# vinstall.sh: put freshly built video modules and netcastsink on the TV's Debian and reload the
# modules (from the PC; NETCAST_SSH=root@<TV address> or a user with passwordless sudo, port 2222).
#   mt5398-vdec.ko, mt5398-vplane.ko  from the kernel build tree (third_party/mainline/linux-$KV/kbuild;
#                                     after copying src/mainline/kernel over it and "make modules")
#   libgstnetcastsink.so             from src/mainline/gst/build.sh
#   vmeasure.sh                      to /root/vdec/
# The first install keeps the image's files as *.pre-phase-a. The modules can only be reloaded
# while nothing plays (close Parole first).
set -euo pipefail
TOP="$(cd "$(dirname "$0")/../../.." && pwd)"
. "$TOP/src/mainline/kernel.env"
KB="$TOP/third_party/mainline/linux-$KV/kbuild"
KO="$KB/drivers/media/platform/mediatek/mt5398"
SO="$TOP/third_party/mainline/out/libgstnetcastsink.so"
T=${NETCAST_SSH:?set NETCAST_SSH=root@<TV address>}
SSH=(ssh -p 2222 -o ConnectTimeout=8 "$T")

"${SSH[@]}" "test \"\$(uname -r)\" = $KV" || { echo "the TV isn't running our Debian ($KV)" >&2; exit 1; }
scp -q -P 2222 "$KO/mt5398-vdec.ko" "$KO/mt5398-vplane.ko" "$SO" \
	"$TOP/src/mainline/vplanetest/vmeasure.sh" "$T:/tmp/"
"${SSH[@]}" sudo -n sh -s <<'EOF'
set -e
G=/usr/lib/arm-linux-gnueabihf/gstreamer-1.0/libgstnetcastsink.so
for m in mt5398-vdec mt5398-vplane; do
	p=$(modinfo -n $m)
	[ -e $p.pre-phase-a ] || cp -p $p $p.pre-phase-a
	install -m 644 /tmp/$m.ko $p
done
[ -e $G.pre-phase-a ] || cp -p $G $G.pre-phase-a
install -m 644 /tmp/libgstnetcastsink.so $G
mkdir -p /root/vdec && install -m 755 /tmp/vmeasure.sh /root/vdec/vmeasure.sh
rm -f /tmp/mt5398-vdec.ko /tmp/mt5398-vplane.ko /tmp/libgstnetcastsink.so /tmp/vmeasure.sh
# Parole etc. keep their GStreamer registry: it picks up the changed plugin by its mtime
depmod -a
modprobe -r mt5398-vplane mt5398-vdec 2>/dev/null ||
	{ echo "modules busy (something is playing): installed, not reloaded" >&2; exit 0; }
modprobe mt5398-vdec
modprobe mt5398-vplane
head -2 /sys/kernel/debug/mt5398-vdec/stats /sys/kernel/debug/mt5398-vplane/stats
EOF
