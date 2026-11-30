#!/bin/bash
# Build GStreamer's v4l2codecs plugin (v4l2slh264dec & co.) 1.26.2 for Debian trixie armhf with
# the upstream fixes in v4l2codecs-patches/:
#   src/mainline/gst/build-v4l2codecs.sh   -> third_party/mainline/out/libgstv4l2codecs.so
#
# Why: trixie's 1.26.2 negotiates while decodebin (playbin, Parole) hasn't linked the decoder's
# src pad yet. The allocation query then finds no GstVideoMeta and, at 1080p (1088 coded lines),
# the decoder copies every frame into system memory ("GstVideoMeta support required, copying
# frames") and never re-checks. The copy costs a 3 MB pass per frame and makes v4l2sink's
# dmabuf-import impossible inside playbin. Debian carries no v4l2codecs patches, so upstream
# 1.26.2 plus these is the installed plugin with the fix.
#
# Same approach as build.sh: trixie's armhf -dev packages unpacked (not installed) in
# third_party/dl/gstdev, the kernel's toolchain, the libraries only linked against.
set -euo pipefail
TOP="$(cd "$(dirname "$0")/../../.." && pwd)"
DL="$TOP/third_party/dl/gstdev"
OUT="$TOP/third_party/mainline/out"
B="$TOP/third_party/mainline/v4l2codecs-build"
CC="$TOP/third_party/kernel/armv7-eabihf--glibc--stable-2018.11-1/bin/arm-linux-gcc"
M=https://deb.debian.org/debian/pool/main
GPB=gst-plugins-bad-1.26.2
GPB_SHA256=cb116bfc3722c2de53838899006cafdb3c7c0bc69cd769b33c992a8421a9d844
DEBS=(
	"g/gstreamer1.0/libgstreamer1.0-dev_1.26.2-2_armhf.deb"
	"g/gstreamer1.0/libgstreamer1.0-0_1.26.2-2_armhf.deb"
	"g/gst-plugins-base1.0/libgstreamer-plugins-base1.0-dev_1.26.2-1+deb13u2_armhf.deb"
	"g/gst-plugins-base1.0/libgstreamer-plugins-base1.0-0_1.26.2-1+deb13u2_armhf.deb"
	"g/gst-plugins-bad1.0/libgstreamer-plugins-bad1.0-dev_1.26.2-3+deb13u3_armhf.deb"
	"g/gst-plugins-bad1.0/libgstreamer-plugins-bad1.0-0_1.26.2-3+deb13u3_armhf.deb"
	"libg/libgudev/libgudev-1.0-dev_238-6_armhf.deb"
	"libg/libgudev/libgudev-1.0-0_238-6_armhf.deb"
	"g/glib2.0/libglib2.0-0t64_2.84.4-3~deb13u5_armhf.deb"
	"g/glib2.0/libgio-2.0-dev_2.84.4-3~deb13u5_armhf.deb"
)
[ -x "$CC" ] || { echo "no $CC: run third_party/build-mainline.sh first" >&2; exit 1; }
mkdir -p "$DL/root" "$OUT"
for d in "${DEBS[@]}"; do
	f="$DL/${d##*/}"
	[ -f "$f" ] || curl -sSfL -o "$f" "$M/$d"
	dpkg-deb -x "$f" "$DL/root"
done
T="$DL/$GPB.tar.xz"
[ -f "$T" ] || curl -sSfL -o "$T" "https://gstreamer.freedesktop.org/src/gst-plugins-bad/$GPB.tar.xz"
echo "$GPB_SHA256  $T" | sha256sum -c --quiet

rm -rf "$B" && mkdir -p "$B"
# the decoder base classes' headers: libgstcodecs is internal, Debian installs no headers for it
# (none of Debian's patches touch them, so they match the installed library)
tar -C "$B" -xf "$T" "$GPB/sys/v4l2codecs" "$GPB/gst-libs/gst/codecs"
V="$B/$GPB/sys/v4l2codecs"
for p in "$TOP"/src/mainline/gst/v4l2codecs-patches/*.patch; do
	patch -d "$B/$GPB" -p3 -s --no-backup-if-mismatch < "$p"
done
# what meson's config.h would say for these sources (Debian's package name and origin)
cat > "$V/config.h" <<'EOF'
#define PACKAGE "gst-plugins-bad"
#define VERSION "1.26.2"
#define GST_PACKAGE_NAME "GStreamer Bad Plug-ins (Debian), with ncplus v4l2codecs fixes"
#define GST_PACKAGE_ORIGIN "https://github.com/ddagunts/ncplus"
#define GST_API_VERSION "1.0"
#define GST_LICENSE "LGPL"
#define HAVE_MAKEDEV_IN_MKDEV 0
#define HAVE_MAKEDEV_IN_SYSMACROS 1
#define HAVE_MAKEDEV_IN_TYPES 0
EOF
R="$DL/root/usr"
L="$R/lib/arm-linux-gnueabihf"
"$CC" -shared -fPIC -O2 -Wall -Wno-unused-parameter -DHAVE_CONFIG_H \
	-I"$V" -I"$B/$GPB/gst-libs" -I"$R/include/gstreamer-1.0" -I"$R/include/glib-2.0" -I"$L/glib-2.0/include" \
	-I"$R/include/gudev-1.0" \
	"$V"/plugin.c "$V"/gstv4l2codecallocator.c "$V"/gstv4l2codecav1dec.c "$V"/gstv4l2codecdevice.c \
	"$V"/gstv4l2codech264dec.c "$V"/gstv4l2codech265dec.c "$V"/gstv4l2codecmpeg2dec.c \
	"$V"/gstv4l2codecpool.c "$V"/gstv4l2codecvp8dec.c "$V"/gstv4l2codecvp9dec.c \
	"$V"/gstv4l2decoder.c "$V"/gstv4l2format.c "$V"/gstv4l2codecalphadecodebin.c \
	-o "$OUT/libgstv4l2codecs.so" \
	-L"$L" -Wl,--allow-shlib-undefined -Wl,-rpath-link,"$L" -Wl,--as-needed \
	"$L/libgstcodecs-1.0.so.0" "$L/libgstvideo-1.0.so.0" "$L/libgstallocators-1.0.so.0" \
	"$L/libgstpbutils-1.0.so.0" "$L/libgstbase-1.0.so.0" "$L/libgstreamer-1.0.so.0" \
	"$L/libgudev-1.0.so.0" "$L/libgobject-2.0.so.0" "$L/libglib-2.0.so.0"
ls -la "$OUT/libgstv4l2codecs.so"
