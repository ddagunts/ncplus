#!/bin/bash
# Build the open PowerVR SGX stack for the MT5398 TV's SGX544MP1: powervr_sgx (an open DRM
# driver), its open microkernel and Mesa's sgx gallium driver. It is the test alternative to the
# DDK 1.9 stack (pvrsrvkm and LG's libraries, third_party/build-sgx.sh), which stays the default.
# ncplus picks it per stick (gpu_driver open in rc.local); docs/sgx544.md has the details.
#
#   third_party/build-sgx-open.sh [kmod] [ukernel] [mesa]   # default: all three
#
# Runs in the netcast-sgxopen image (src/mainline/sgx-open/Containerfile):
#   podman build -t localhost/netcast-sgxopen -f src/mainline/sgx-open/Containerfile .
#   podman run --rm -v $PWD:$PWD:z -w $PWD localhost/netcast-sgxopen \
#       third_party/build-sgx-open.sh
#
# Source: github.com/The1TrueJoe/powervr_sgx at $PIN (its dev branch, 2026-12-27), cloned into
# third_party/sgx-open (a git work tree, branch "netcast"), then:
#   src/mainline/sgx-open/patches/*.patch  our changes (git am), exported from that branch:
#                                         the MT5398 glue (pvrsgx_of.c), the one-core
#                                         microkernel (UK_CORES=1), mt5398-osd for Mesa's kmsro
# The kernel needs CONFIG_DRM_MT5398_GPU_HELPERS=m (src/mainline/patches/0013): the DRM helpers
# powervr_sgx links against (gpu-sched, drm_exec, drm_gpuvm, drm_shmem_helper), which nothing
# built in selects. Mesa's tarball is fetched into third_party/dl/mesa (mesa/VERSION's sha256).
#
# Output: third_party/mainline/out/sgx-open/, everything for <stick>/netcast/mainline/sgx-open/:
#   powervr_sgx.ko, gpu-sched.ko, drm_exec.ko, drm_gpuvm.ko, drm_shmem_helper.ko
#   powervr_sgx_t.ko             the same driver built to take over from a wedged powervr_sgx
#                                (sgxopen.sh takeover; docs/sgx544.md)
#   sgx544mp1_ukernel.bin        the microkernel (powervr_sgx/sgx544mp1_ukernel.bin to the driver)
#   armel/                       Mesa for Kodi's armel root: libEGL.so.1, libGLESv2.so.2,
#                                libgbm.so.1, libgallium-*.so, gbm/dri_gbm.so, sgx_frame_test,
#                                sgx_hwt (the winsys tests), built for /usr/local/lib/netcast-gpu
#   sgxopen.sh                   loads it on the TV (src/mainline/sgx-open/sgxopen.sh)
# and third_party/mainline/out/sgx-open-licenses/ (upstream's and Mesa's licence texts, for
# build/package-debian.sh).
# SGX_OPEN_FRESH=1: build from a new clone (third_party/mainline/sgx-open-fresh, replaced each
# time) with only the exported patches, not from the work tree: checks that they apply.
# SGX_OPEN_URL: where to clone from (file://$PWD/powervr_sgx: a local checkout).
set -euo pipefail

TOP="$(cd "$(dirname "$0")/.." && pwd)"
PIN=3bbf3c2e983abebbfc1fe5cad232df76b9020f0f
URL=${SGX_OPEN_URL:-https://github.com/The1TrueJoe/powervr_sgx.git}
W="$TOP/third_party/sgx-open"
if [ "${SGX_OPEN_FRESH:-0}" = 1 ]; then
	W="$TOP/third_party/mainline/sgx-open-fresh"
	rm -rf "$W"
fi
SO="$TOP/src/mainline/sgx-open"
. "$TOP/src/mainline/kernel.env"
SRC="$TOP/third_party/mainline/linux-$KV"
KB="$SRC/kbuild"
OUT="$TOP/third_party/mainline/out/sgx-open"
TC="$TOP/third_party/mainline/toolchain/$BOOTLIN/bin/arm-linux-"
BLD="$TOP/third_party/sgx-open-build"	# the assembler, Mesa's tree and its build
STEPS=${*:-kmod ukernel mesa}
J=$(nproc)

if [ ! -d "$W/.git" ]; then
	git init -q "$W"
	git -C "$W" fetch -q "$URL" "$PIN"
	git -C "$W" checkout -q -b netcast "$PIN"
	shopt -s nullglob
	p=("$SO"/patches/*.patch)
	[ ${#p[@]} = 0 ] || git -C "$W" -c user.name=netcast -c user.email=netcast@localhost am -q "${p[@]}"
	shopt -u nullglob
fi
mkdir -p "$OUT" "$BLD" "$OUT-licenses"
cp "$W/LICENSE" "$OUT-licenses/powervr_sgx-LICENSE.txt"
cp "$W/LICENSES/MIT" "$OUT-licenses/powervr_sgx-MIT.txt"

# Mesa's release, unpacked and patched the way upstream's mesa/build.sh does it: the series,
# then the overlay, then the uAPI header. Made again whenever the patches change. The assembler
# is made from its ISA description too.
mesa_tree() {
	. "$W/mesa/VERSION"
	local dl="$TOP/third_party/dl/mesa" tb sum p
	tb="$dl/mesa-$MESA_VERSION.tar.xz"
	T="$BLD/mesa-$MESA_VERSION"
	mkdir -p "$dl"
	[ -f "$tb" ] || { curl -fsSL --retry 5 -o "$tb.part" "$MESA_URL" && mv "$tb.part" "$tb"; }
	echo "$MESA_SHA256  $tb" | sha256sum -c --quiet
	sum=$(cat "$W"/mesa/patches/*.patch "$W"/mesa/patches/local/*.patch | sha256sum | cut -d' ' -f1)
	if [ "$(cat "$T/.sgx-patched" 2>/dev/null)" != "$sum" ]; then
		rm -rf "$T" "$BLD/armel"
		tar -xJf "$tb" -C "$BLD"
		for p in "$W"/mesa/patches/*.patch "$W"/mesa/patches/local/*.patch; do
			patch -d "$T" -p1 --batch --forward -s < "$p"
		done
		echo "$sum" > "$T/.sgx-patched"
	fi
	(cd "$W/mesa/src" && tar cf - .) | (cd "$T/src" && tar xf -)
	cp "$W/drm/powervr_sgx/include/uapi/drm/powervr_sgx_drm.h" "$T/include/drm-uapi/powervr_sgx_drm.h"
	rm -rf "$T/src/sgx/kmd_stream" "$T/src/gallium/winsys/sgx/drm/powervr_sgx_kmd_stream.h"
}

for step in $STEPS; do
case $step in
kmod)
	grep -qx 'CONFIG_DRM_MT5398_GPU_HELPERS=m' "$KB/.config" || {
		echo "$KB: kernel needs CONFIG_DRM_MT5398_GPU_HELPERS=m (third_party/build-mainline.sh)" >&2; exit 1; }
	# Built in a copy under a fixed path (the module keeps its source paths), made to fit the
	# kernel by upstream's compat.sh (it changes nothing on a kernel that needs nothing).
	B=/var/tmp/netcast-sgx-open-build
	rm -rf "$B"
	mkdir -m 700 "$B"
	cp -rL "$W/drm/powervr_sgx" "$B/powervr_sgx"	# -L: some sources are links into docs/
	sh "$W/drm/ci/compat.sh" "$KB" "$B/powervr_sgx"
	# powervr_sgx_t.ko: the same driver as a stand-in for a boot on which powervr_sgx wedged
	# (pvrsgx_of_takeover, sgxopen.sh takeover), under another module, trace system and
	# platform driver name
	cp -r "$B/powervr_sgx" "$B/powervr_sgx_t"
	sed -i 's/^powervr_sgx-/powervr_sgx_t-/; s/+= powervr_sgx\.o$/+= powervr_sgx_t.o/' \
		"$B/powervr_sgx_t/Makefile"
	sed -i 's/^#define TRACE_SYSTEM powervr_sgx$/#define TRACE_SYSTEM powervr_sgx_t/' \
		"$B/powervr_sgx_t/pvrsgx_trace.h"
	# The OF glue's C side: out of tree the kernel's config doesn't define it.
	for v in powervr_sgx powervr_sgx_t; do
		f=-DCONFIG_DRM_POWERVR_SGX_OF=1
		[ $v = powervr_sgx ] || f="$f -DPVRSGX_TAKEOVER=1"
		make -C "$SRC" O="$KB" ARCH=arm CROSS_COMPILE="$TC" M="$B/$v" \
			CONFIG_DRM_POWERVR_SGX=m CONFIG_DRM_POWERVR_SGX_OF=y \
			KCFLAGS="$f" -j"$J" modules
		"${TC}strip" --strip-debug -o "$OUT/$v.ko" "$B/$v/$v.ko"
	done
	rm -rf "$B"
	# its helpers, from the kernel's own build (third_party/build-mainline.sh installs them)
	for m in drivers/gpu/drm/scheduler/gpu-sched.ko drivers/gpu/drm/drm_exec.ko \
		 drivers/gpu/drm/drm_gpuvm.ko drivers/gpu/drm/drm_shmem_helper.ko; do
		"${TC}strip" --strip-debug -o "$OUT/$(basename "$m")" "$KB/$m"
	done
	cp "$SO/sgxopen.sh" "$OUT/"
	;;
ukernel)
	# The assembler (sgx2-asm, USSE2), made from Mesa's ISA description without a Mesa build.
	if [ ! -x "$BLD/asm/sgx2-asm" ]; then
		mesa_tree
		SGX_MESA_TREE="$T" sh "$W/ukernel/sgx-asm.sh" "$BLD/asm" >/dev/null
	fi
	# The SGX544 image with one core (UK_CORES=1: core 0's registers only), wrapped as the
	# .usse file the driver loads. The default (two cores) is checked against upstream's golden
	# first, so the build is upstream's.
	export SGX2_ASM="$BLD/asm/sgx2-asm" SGX_ASM="$BLD/asm/sgx-asm"
	python3 "$W/ukernel/golden/check.py" sgx544
	UK_CORES=1 UK_BUILD_ID="netcast-mp1-${PIN:0:12}" \
		python3 "$W/ukernel/build.py" sgx544 "$BLD/sgx544mp1.img" "$BLD/sgx544mp1.json"
	python3 "$W/drm/tools/mkukfw.py" --check "$BLD/sgx544mp1.usse"
	cp "$BLD/sgx544mp1.usse" "$OUT/sgx544mp1_ukernel.bin"
	;;
mesa)
	mesa_tree

	# armel, for Kodi's root (Debian trixie armel, third_party/build-kodi.sh): Debian's cross
	# compiler and the root's own libraries (libdrm, expat, zlib: :armel packages in the
	# image). The ABI is armel's (soft float); the code is the Cortex-A9's (ARMv7, NEON).
	# Installed for /usr/local/lib/netcast-gpu, where ncplus-kodi binds it into the root.
	O="$BLD/armel"
	mkdir -p "$O"
	cat > "$O/cross.ini" <<-EOF
	[binaries]
	c = ['arm-linux-gnueabi-gcc']
	cpp = ['arm-linux-gnueabi-g++']
	ar = 'arm-linux-gnueabi-ar'
	strip = 'arm-linux-gnueabi-strip'
	pkg-config = 'pkg-config'
	[properties]
	pkg_config_libdir = ['/usr/lib/arm-linux-gnueabi/pkgconfig', '/usr/share/pkgconfig']
	[built-in options]
	c_args = ['-march=armv7-a', '-mtune=cortex-a9', '-mfloat-abi=softfp', '-mfpu=neon']
	cpp_args = ['-march=armv7-a', '-mtune=cortex-a9', '-mfloat-abi=softfp', '-mfpu=neon']
	[host_machine]
	system = 'linux'
	cpu_family = 'arm'
	cpu = 'armv7'
	endian = 'little'
	EOF
	G=/usr/local/lib/netcast-gpu
	# isaspec's encode.py writes the encoders' fields in set order, which follows Python's
	# hash seed: each regeneration was different code (the same encodings) and another
	# libgallium. One seed makes the build reproducible.
	export PYTHONHASHSEED=0
	[ -f "$O/build/build.ninja" ] ||
		meson setup "$O/build" "$T" --cross-file "$O/cross.ini" --buildtype=release \
			--prefix=/usr/local --libdir=lib/netcast-gpu --wrap-mode=nodownload \
			-Dplatforms= -Degl-native-platform=surfaceless -Dglx=disabled -Dglvnd=disabled \
			-Dgallium-drivers=sgx -Dvulkan-drivers= -Dopengl=false \
			-Dgles1=disabled -Dgles2=enabled -Degl=enabled -Dgbm=enabled -Dllvm=disabled \
			-Dvalgrind=disabled -Dlibunwind=disabled \
			-Dlmsensors=disabled -Dzstd=disabled -Dexpat=enabled -Dxmlconfig=enabled \
			-Dc_link_args="-Wl,-rpath,$G" -Dcpp_link_args="-Wl,-rpath,$G"
	ninja -C "$O/build" -j"$J" all src/gallium/winsys/sgx/drm/sgx_frame_test \
		src/gallium/winsys/sgx/drm/sgx_hwt
	rm -rf "$O/install"
	DESTDIR="$O/install" meson install -C "$O/build" --no-rebuild --quiet
	# the real files under their sonames (the stick is FAT: no links)
	rm -rf "$OUT/armel"
	mkdir -p "$OUT/armel/gbm"
	I="$O/install$G"
	for f in libEGL.so.1 libGLESv2.so.2 libgbm.so.1 libgallium-*.so; do
		cp -L "$I"/$f "$OUT/armel/"
	done
	cp -L "$I/gbm/dri_gbm.so" "$OUT/armel/gbm/"
	cp "$T/docs/license.rst" "$OUT-licenses/Mesa-license.rst"
	cp "$O/build/src/gallium/winsys/sgx/drm/sgx_frame_test" \
	   "$O/build/src/gallium/winsys/sgx/drm/sgx_hwt" "$OUT/armel/"
	arm-linux-gnueabi-strip --strip-unneeded "$OUT"/armel/*.so* "$OUT"/armel/gbm/*.so \
		"$OUT"/armel/sgx_frame_test "$OUT"/armel/sgx_hwt
	;;
*)
	echo "build-sgx-open.sh: unknown step $step (kmod, ukernel, mesa)" >&2
	exit 1
	;;
esac
done
ls -la "$OUT"
