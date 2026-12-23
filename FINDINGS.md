# Findings

Technical notes on LG NetCast 4.x TVs with the MediaTek MT5398, gathered for this project: LG's own system
first, then the hand-over to mainline, then the hardware under mainline. Everything was found on one TV
(NetCast 4.5, firmware v04.03.10). Addresses are physical unless stated otherwise. GPU detail is in
[docs/sgx544.md](docs/sgx544.md).

Sources: LG's binaries on the TV (RELEASE, the TV process, is 19 MB and **not stripped**; so is the MediaTek
driver module `dtv_driver_adpt.ko`), LG's GPL source drop, and live reads. LG ships no headers.

## Ground rules on LG's system

- **Never write to the TV's eMMC**: a modified system partition can leave the TV permanently unbootable. Use
  only the USB stick (vfat, exec allowed) and tmpfs `/tmp` (354 MB). Upload with `tools/push.sh`, through a
  temporary BusyBox ftpd confined to the stick.
- Indirect flash writers to avoid: `gst-launch` (`GST_REGISTRY=/mnt/flash/data/...`), `gdb`
  (`GDB_ROOT=/mnt/lg/cmn_data`), LG's crash dumps (`/mnt/lg/cmn_data/*_pid*.txt`, `exc_log_*`), app store
  installs, and `/etc/checker.sh` (an MTK firmware installer).
- Without `ncnetkeep` the TV drops off Wi-Fi for ~5 min every ~20 min ([Wi-Fi drops](#wi-fi-drops-on-lgs-system)).
  Check `uptime` before assuming a reboot.
- LG's BusyBox 1.18 has no `sort`, `md5sum`, `nc`, `wget` or `losetup` (use the static `netcast/busybox`), its
  line editor truncates lines over ~1 KB, and its shell does signed 32-bit arithmetic: `$((0xf0029100))`
  overflows, so build devmem addresses as strings. `pkill -f <name>` from a shell whose command line contains
  the name kills that shell.

# LG's system

## Hardware and OS

| | |
|---|---|
| SoC | MediaTek MT5398, 2x Cortex-A9 @ ~1 GHz, NEON, VFPv3 (no VFPv4) |
| RAM | 726 MB: `0x00000000-0x25ffffff` and `0x40000000-0x487fffff` (highmem under LG) |
| GPU | PowerVR SGX 544MP (`pvrsrvkm`, DDK `1.9@2291151 cobra_lg_linux`) |
| Kernel | Linux 3.0.13 (GCC 4.5.1), built 2017-05-20, `panic=1`, no kexec, no `/dev/watchdog` |
| libc | glibc 2.12.2, ARM EABI5 **soft-float**. Build with `-mcpu=cortex-a9 -mfpu=vfpv3 -mfloat-abi=softfp` |
| Root fs | squashfs, read-only, many squashfs/unionfs mounts under `/mnt` |
| Writable flash | ext4: `/mnt/flash/data`, `/mnt/lg/cmn_data`, `/mnt/appstore`, `/home`, `/mnt/system_app` |

The boot loader passes `root=/dev/mmcblk0p16 rootfstype=squashfs lginit=/dev/mmcblk0p17 bootmode=auto`.
`/etc/rc.d/rc.local` runs `/mnt/lg/lginit/lginit`. A root telnetd on port 23 starts at every boot, and one on
2323 as user `browser`. A load average of ~40 is harmless (MTK kernel threads in D state). Tools on the TV:
BusyBox 1.18.5, `gdb`, `perf`, `dfbinfo`, `gst-launch` 0.10, `gxtest`, `eglinfo`.

## Software stack

- `procmgr` (`lg.service.special.processmanager`/`...gx`) launches apps and assigns windows. Services are
  declared in `/usr/local/bin/svclist*.rc`.
- `fxui` is Adobe Flash (Stagecraft) running LG's home screen. `lb6wk` is LG's WebKitGTK browser on DirectFB,
  which runs NetCast HTML5 apps. Native add-ons are in `/mnt/addon`.
- IPC is D-Bus, wrapped by LG's `libscf`. The system bus socket is in `/usr/local/var/run/dbus`.
- Graphics go through `/dev/mtal` (MediaTek MTAL; `/dev/gfx` links to it) and `/dev/pvrsrvkm`. EGL/GLES are in
  `/mnt/lg/res/lglib`, with the window system `libpvrPVR2D_CobraNetCast40WSEGL.so`. Windows come from LG's HOA
  GX API in `libafopenapi.so`. `libgal.so` and `libmtal.so` in `/mnt/vendor` are MediaTek's graphics and AV
  layers, preloaded into every app.
- App environment (`/proc/<fxui>/environ`): `LD_LIBRARY_PATH` over `/mnt/lg/res/lglib`, `/mnt/vendor`,
  `/usr/local/lib`, `/mnt/addon/lib`; `LD_PRELOAD` of `liblibm.so`, `libgal.so`, `libmtal.so`; crash hooks
  `HOOK_SEGV`, `CRASH_FRAMEWORK`; and `PM_EXECPID`, `PM_SHELLPID`, `PM_EXECPATH`, `PM_EXECARGS`.

## Native GUI recipe

Reverse-engineered from `libafopenapi.so`, `gxtest` and the WSEGL module. `src/libnc/nc.c` implements it.

1. **Environment:** copy it from a running `fxui`, minus `PM_*`, `HOOK_*`, `CRASH_FRAMEWORK`,
   `GLIBC_BACKTRACE`, `LOAD_SYM`, `LOAD_DSYM`, `GDB_ROOT`, `LOCKUP_LEVEL`, `ATTR_*`, `USE_OSAMM`,
   `OSAMEM_SIZE`. Set `PM_EXECPID=$(pidof procmgr)`, `PM_SHELLPID=$$` (then `exec`, so the pid matches),
   `PM_EXECPATH=<binary>`, `PM_EXECARGS="--service lg.service.normal.<name>"`. `HOA_PROC_RegisterService`
   parses `PM_EXECARGS`, not argv, whenever it is set. Use `ulimit -c 0` and a working directory in `/tmp`.
2. **Load** with `dlopen(RTLD_LAZY|RTLD_GLOBAL)`: `libdbus-1.so.3`, `libsqlite3.so.0`, `libexpat.so.1`,
   `libstdc++.so.6`, `libdbgfrwk.so`, then **call `dbgfrwk_init(1, 0)` at once** (its hook table is otherwise
   NULL and a later dlopen jumps to 0), then `libafcommon.so`, `libscf.so`, `libafopenapi.so`, `libEGL.so`,
   `libGLESv2.so`.
3. `libdbgfrwk` installs its own SIGSEGV/SIGBUS handlers and hijacks stdout/stderr: re-install yours after
   every load and log through a `dup(1)` taken at startup.
4. `HOA_PROC_RegisterService(argc, argv, &cb)`, `cb = {int (*msg)(void*); int (*key)(int,int,int,int);
   int (*mouse)(int,int,int,int);}`. Returns 0 on success. It calls `getopt_long`: save `optind`/`opterr`,
   set `optind = 0` around it, and restore them.
5. `HOA_GX_GetWindowID(uint32_t *wid)` gets the window `procmgr` assigned. `HOA_GX_CreateWindow` is a stub
   (-6).
6. EGL: `eglGetDisplay(0)`, an RGBA8888 config with WINDOW_BIT and ES2_BIT, then
   `eglCreateWindowSurface(dpy, cfg, (EGLNativeWindowType)wid, NULL)`: the native window is the HOA window
   ID. The surface is 1280x720.
7. Make it visible: `HOA_GX_GetWindowProperty(wid, prop)`, `prop[1] = 1` (bVisible, in a ~48-byte struct),
   `HOA_GX_SetWindowProperty`, `HOA_GX_RaiseWindow`.

Also: `HOA_PROC_SetReady()` takes no arguments (it coincided with a crash, so libnc calls it only with
`NC_SET_READY`); the message callback's argument is not a safe pointer; `HOA_PROC_UnregisterService()`
returns -1. A GLSL uniform used in both stages at different precisions fails the link.

**procmgr slots leak:** `HOA_PROC_UnregisterService` sends a request procmgr never answers, and
`HOA_PROC_GetRunningProcessCount` grows by one per app run. After about a dozen launches every registration
fails until a power cycle. Not fixed.

## Input

- The remote arrives as evdev on `/dev/input/event2` ("LGE RCU"), injected by `lginput` through uinput:
  arrows, OK = `KEY_ENTER`, Vol 115/114, Mute 113, CH+ 402, **Back 412 (KEY_PREVIOUS)**. Other nodes: event0
  "LGE KEY RETURNPATH", event1 "LGE CURSOR RETURNPATH", event3 "LGE NLP", event4 "Smart Remote RCU Input",
  event5 "LGE Smart Remote - TouchPad", event6 "LG Magic gamepad". RELEASE's key-name table at file offset
  ~0xdd6c14 (`{name, linux_code}`) is the IR-to-evdev map.
- **The HOA key/mouse callbacks never fire** for a self-launched service, so apps read evdev directly. That
  doesn't grab the device, so LG's UI may react to the same keys.

## Display and alpha

- The panel is 1920x1080, but LG's graphics plane is 1280x720, scaled 1.5x in hardware.
  `HOA_GX_SetWindowResolution(wid, 1920, 1080)` returns -1. (The limit is LG's API: mainline drives the plane
  at 1080p, see [Display](#display-mt5398_osd).) 1-pixel detail doesn't survive the scale.
- Our plane is composited over video and LG's UI with **per-pixel alpha**: alpha 0 makes a window invisible,
  partial alpha shows the input through. The SDL driver forces alpha = 1 before each swap.
- PowerVR: upload 1-byte (GL_ALPHA) textures with 4-aligned widths.
- `SDL_CreateRenderer` recreates non-GL windows, so the driver re-shows the HOA window in `CreateWindow`
  (Doom's "sound but no picture" bug).

## Audio

No ALSA playback. PCM goes through MediaTek's GStreamer 0.10 element **`mtkaudiosink`**
(`libgstmtkelements.so`): `render-mode=1` is real output (0, the default, is silent). It accepts
`audio/x-raw-int` at 6-192 kHz. The SDL `netcast` audio driver runs `appsrc ! mtkaudiosink render-mode=1`,
paced ~100 ms ahead. LG's environment points `GST_REGISTRY` at flash: `run-app.sh` copies it to `/tmp` and
sets `GST_REGISTRY_UPDATE=no`.

## Media playback (hardware decode)

`playbin2` with `mtkvideosink` and `mtkaudiosink render-mode=1` decodes on the video plane (LG's patched
playbin hands H.264 straight to the sink). Measured: **H.264 + MP3 in MPEG-TS plays cleanly.** H.264 + AAC in
TS plays video only, MPEG-2 has no decoder in this path, AC-3 fails to negotiate, and **any MP4 fails in
qtdemux**, although `omx_*` elements for those exist. Everything else goes to ffplay (software, NEON): VP9 +
Opus 360p in sync, HEVC 360p too slow. Bus messages: `MSG_TYPE(m) = *(int*)((char*)m + 24)`.

## Remote keys: Back and volume

- libnc maps 412 (Back) to KEY_ESC, so Back is Escape in every app. The SDL driver maps CH+/CH- to
  PageUp/PageDown and the colour keys to F1-F4.
- While our app has focus LG ignores volume keys, so libnc calls LG's API (libbcopenapi), with the convention
  from RELEASE's `UI_GESTURE_CtrlSetVoluem`: `HOA_CTRL_SetVolume(0 /*relative*/, 2, 1, ±1, &newvol)`; absolute
  is `(1, 2, 0, level, NULL)`. `HOA_CTRL_GetCurrentVolume(2, &u8)`; mute `HOA_CTRL_GetMute(&m)` +
  `HOA_CTRL_SetMute(!m, 1)`.

## Screen off, sleep timers, services

- **The backlight is LG's MICOM, not MTK.** `MTPMX_PANEL_EnableBacklightPower` does nothing visible. LG's
  path: `API_DDM_BackLight_OnOff` -> `DDI_GPIO_SetControl(25)` -> `DDI_MICOM_GPIO_SetOutputPort`: an I2C write
  `{0x36 on | 0x37 off, 0, 0}` to the MICOM, captured live with `src/tools/sniff.c`. The `/dev/mtal` SIF
  ioctls: write `0x40200C0B`, read `0x40200C0C`, struct `{bus, kHz, dev, subaddr_len, subaddr, buf*, count,
  pad}` (see [SIF I2C](#sif-i2c) for the bus numbering). `ncscreen` uses it; Wi-Fi stays up.
- **Sleep timers:** RELEASE keeps settings in a RAM shadow at `0x03148440`: Auto Off `+0x936D`, No-signal power
  off `+0x937E`, No-operation standby `+0x9380`. `ncnosleep` zeroes them through ptrace (RAM only) after
  checking the code words; menu setters would also write flash. `/proc/<pid>/mem` needs ptrace on 3.0.
- **Services:** `HOA_PROC_DisableAndStopServices(names, n)` overflows its heap buffer for long lists, so call
  it once per name (`nclite`). Every LG app maps `/mnt/lg/cmn_data/appfrwk_mask` read-write; `run-app.sh`
  points `APPFRWK_MASK_PATH` at `/tmp`.

## Wi-Fi drops on LG's system

The TV was unreachable for ~5 min after every ~20 min up. **The Broadcom firmware (6.30.100.15) drops every
group-addressed frame**: the radio counts them (`rxdfrmmcast`), none reach Linux, and every software counter
is 0 (not a cipher mismatch). So the TV never answers the gateway's ARP refresh, which drops its entry after
20 min (pfSense `max_age` 1200 s), until the next DHCP renew (every 300 s) sends a unicast ARP.

Fix: `ncnetkeep` sends every 30 s a gratuitous ARP, an ARP request for the gateway and a unicast ARP request
to each peer in `/proc/net/arp`. Router-side alternative: a static ARP entry. Diagnostics: `wlq bss`,
`wlq cdiff`, `pktlog`, `tools/netwatch.sh`.

## Flash storage

Read-only dumps: `tools/tv-dump-flash.sh`. They hold per-device keys and LG's code: never publish one.

- eMMC only, `/dev/mmcblk0`, ~3.8 GB, 63 partitions. Writable ext4: p62 (`cmn_data`, `home`, `cache`, `user`,
  `flash/data`), p61 `system_app`, p63 `appstore`, p15 hdcp, p12 ciplus, p31 vcs.
- **PART.INFO** (p2, backup p3): magic `16 07 12 20`, device `mtk3598-emmc`, 96-byte records: `+0x00` name,
  `+0x20` offset and size, `+0x30` filename, `+0x50` image size, `+0x54` version (`0x04031001`), `+0x58` flags,
  `+0x5c` type; CRC over 0x3050 bytes at `+0x3050`. Updatable partitions have two records; the active one has
  flags bit 0 set, and U-Boot builds `root=` etc. from the first active record. The other holds the previous
  firmware.
- The kernel (p21) is an MTK LZ4P container (`tools/unlz4p.py`): a header, the compressed size of each 64 KiB
  block, then raw LZ4 blocks, holding a uImage (load/entry `0x7fc0`) around an ARM `Image` linked at `0x8000`.
  Machine number 5398, ATAGs at 0x100.

## Toolchain, chroot and transfer

- Toolchain: [openlgtv/buildroot-nc4](https://github.com/openlgtv/buildroot-nc4) `2026.08-webos`, NetCast
  variant (GCC 16.2, kernel headers 3.0.13, glibc 2.12.2), relocated to `toolchain/`. **Its own glibc
  segfaults every dynamic binary on the TV**: link against LG's glibc (`tv_dump/glibc/`) with the SDK's newer
  `libgcc_s`/`libstdc++`, and keep symbol versions at `GLIBC_2.4`..`2.12` (`readelf -V`). glibc 2.12 lacks
  `syncfs`, `setns`, `sys/random.h` and `threads.h`; `clock_gettime` needs `-lrt`.
- The optional chroot (`usb/netcast/enter.sh`) loop-mounts `netcast-root.ext4` (ext4 with only features 3.0
  supports) at `/tmp/ncroot` and binds LG's read-only library directories at their own paths. No flash
  partition is mapped in.
- Host tools: `tools/tv.py 'cmd'` (telnet), `tools/pull.sh` (base64 over telnet), `tools/push.sh` (temporary
  ftpd on port 2121, MD5-checked).

## ncplus apps: build notes

- **libnc** (`src/libnc/`): the recipe above, evdev input (rescanned every 2 s), GLES2 2D and FreeType text.
  EGL/GLES2 link against stubs from the TV's export lists with `--allow-shlib-undefined`.
- **SDL2** 2.32 with a `netcast` video and audio driver (`third_party/patches/sdl2-2.32.10-netcast.patch`):
  one 1280x720 window on the HOA window ID, real scancodes (FreeRDP needs them), `SIGTERM` = `SDL_QUIT`,
  `SDL_Log` through libnc (dbgfrwk swallows stderr).
- `run-app.sh` sets HOME/XDG to `netcast/home` on the stick (LG's HOME is flash) and runs from `/tmp`, so app
  paths must be absolute.
- **NetSurf:** its Makefile ignores `HOST` and takes only `CC` (`NETSURF_CONFIG="CC=… CXX=…"`), else it links
  host objects. The TV's zlib is 1.2.3 and it has no expat, so both link statically. `--option=value`
  arguments must come first. HTTPS needs `--ca_bundle`. SIGILLs at startup are OpenSSL probing the CPU.
- **RetroArch:** GLES2 on `sdl_gl`, libstdc++ static (the TV's lacks newer GLIBCXX). Cores take flags in
  CC/CXX (their Makefiles override CFLAGS).
- **FreeRDP 3:** needs SDL2_ttf; `-D__STDC_NO_THREADS__`, LTO off (no `CMAKE_CXX_COMPILER_AR`), and a fake
  `libatomic.so` that is `libatomic.a` (the TV has no libatomic). Not tested on the TV.
- **Qt 6.12** (static, eglfs): the `eglfs_netcast` integration calls `nc_init` and returns `nc_window_id()` as
  the native window; it must never open `/dev/fb0` (base eglfs would blank it). In progress.
- **SMB:** libsmb2 6.3 (SMB2/3, NTLM, no kernel cifs). `smbgw` is a read-only HTTP gateway on 127.0.0.1:8445
  (directory index, HEAD, Range), so Photos, the Player and Music read SMB without SMB code. Music decodes
  with dr_libs (`drflac_open_with_metadata`/`drmp3_init` share one user pointer between I/O and metadata
  callbacks). Apps chain through `/tmp/ncmenu.next`, run by `start.sh`.
- The TV has no internet route and broken DNS; `tools/webtest.sh` serves test pages and media from the stick
  with BusyBox httpd on 127.0.0.1:8090 (it needs a MIME table, or `.mp4` is `text/html`).

## Kernel modules for LG's 3.0.13

- Built against LG's own MT5398 source from the GPL drop, `mt5398_smp_mod_defconfig`, with Bootlin GCC 7.3
  (`third_party/build-deps.sh kmod`). vermagic `3.0.13 SMP preempt mod_unload ARMv7`, no MODVERSIONS.
  `tools/kmod-check.sh` compares `struct module` with LG's `tfat.ko`.
- **LG raised `KEY_MAX` to 0x500**, so `struct input_dev` is 136 bytes larger than vanilla (`open` at 500,
  `dev` at 560, sizeof 776). Modules built against a vanilla tree corrupt it. Other ABI: `CONFIG_HZ=200`,
  HIGHMEM, NR_CPUS 2, PHYS_OFFSET 0. No `%pa`.
- Built into LG's kernel: xpad (Xbox and 360 pads), usbhid, hid-sony. **`xpadone.ko`** adds Xbox One/Series
  wired pads (GIP, interface `ff/47/d0`; the ID table matches vendor + interface, since a bare
  `USB_INTERFACE_INFO` never matches on 3.0).

# Into mainline

## LG GPL source

`NetCast4.0_M_CO_FI_20131031.zip` (opensource.lge.com, ~730 MB, kept outside git): `GPL/kernel-m13.tgz`
(MT5398 linux-3.0.13 plus LG's overlay), `GPL/packing_uboot.tgz` (U-Boot 1.3.4, `board/mt5398`), DirectFB, and
MediaTek's GCC 4.5.1. It is from 2013 and the TV's kernel from 2017, so details can differ; the U-Boot SIF
code turned out wrong for this TV. LG's DirectFB headers (`ddi_gpu.h`) declare a 2D GPU API in
`librpc4dtv.so.1`, unused so far.

## Warm boot: nckexec

`src/kmod/nckexec.c` hands LG's running kernel over to another one in RAM, with no flash write. **Only ever on
a TV that passes `ncpreflight`.**

- **Staging (insmod):** the Image goes into single pages above 16 MB (none in the destination). ATAGs are
  built fresh (CORE, MEM per bank, CMDLINE; busybox insmod drops quotes, so `append=` takes `;`). A DTB
  replaces them for mainline.
- **`go`:** start the PDWNC watchdog (~159 s), `kernel_restart_prepare()` (reboot notifiers and
  `device_shutdown()`, ~80 s on LG's hooks), park CPU1, stop SMP, IRQs off, stop USB DMA (LG's USB driver has
  no shutdown hook) and the GPU, switch the OSD, `setup_mm_for_reboot()`, flush L1 and the PL310. A stub at
  its physical address, using no stack and no kernel code, turns the D-cache off, cleans L1 and the PL310 by
  set/way, turns the MMU and I-cache off, copies the kernel and enters it.
- **PL310:** r3p2, 16-way, at VA `0xf2000000`. `l2x0_base` isn't in kallsyms; its address comes from
  `l2x0_disable`'s literal pool.
- **Progress words** in the CPU1 hold page (`+0xfe0` = `0x5398000N`, `+0xfe4` = ms since start): 1 watchdog
  started, 2 shutdown hooks done, 3 CPU1 parked, 4 SMP stopped, 5 IRQs off and DMA/GPU stopped, 6 OSD
  switched, 7 entering the stub, 8 image copied; mainline writes `0x20`, the initramfs `0x30`. The next insmod
  logs "last fire" into `fire-history.log`. This found a hang in a `pr_emerg()` after `device_shutdown()` (LG's
  serial console): nckexec logs nothing after the shutdown.
- **CPU1:** LG parks it in a WFI loop inside its own kernel text, which the copy overwrites. With the DTB's
  `nckexec,cpu1-hold = <0x0cc1b007 0x3e100000>`, a kthread on CPU1 disables IRQs, leaves the online mask,
  installs the 1:1 map and enters a 320-byte stub at `0x3e100000`. The stub turns caches, MMU and branch
  prediction off, stops CPU1's private timer and GIC CPU interface, writes `0x5398c1a0` (waiting) at `+0xff0`
  and waits in WFE for an entry address at `+0xff4`. Mainline's `platsmp.c` releases it only if the page says
  waiting, otherwise it runs on one core. (Stock's mailbox: entry in BIM `+0x188`, magic `0xffffb007` in
  `+0x68`, `sev`; unused.)
- **The panel:** see [OSD hand-over](#osd-hand-over).
- **Sound:** LG's DSP plays mainline's mixer channel only if one of LG's decoders was running at the jump, so
  `fire.sh` presses HOME first ([Audio](#audio-mixsnd)).

## RAM corruption: the GPU kept running

After the first Debian boots, `dpkg --verify` found files whose data in RAM had changed: 2-3 bytes ticking up.
A scan of zeroed memory found one word counting at 1 kHz, at a different highmem page each boot, at page
offset 0x150, written by something not cache-coherent. On stock, `src/tools/ticscan.c` found the same counter
in LG's GPU structures: it is `SGXMKIF_HOST_CTL.ui32TimeWraps` (at `+0x30` of the struct, with
`ui32uKernelTimerClock` = 324000), incremented by **LG's SGX microkernel timer task, which kept running after
the jump**. Its page tables and code were in RAM Linux reuses, so it could in principle write anywhere.

Fix: nckexec's `sgx_stop()` waits up to 50 ms for core 0's `CLKGATESTATUS` (`0xf0048008`) = 0, then holds
the GPU in reset (`MASTER_SOFT_RESET` `0xf0044080` = `0x1ff`). Afterwards: scans of all RAM found nothing
ticking and `dpkg --verify` was clean. **While the GPU is held in reset, its core bank aborts the bus**: only
the master bank may be read until the reset is released (our pvrsrvkm releases it first, `mt5398_sgx` skips
the core bank).

## OSD hand-over

- LG's UI is a 1280x720 layer that scaler SC3 stretches to 1080p. Scalers SC1/SC2/SC3 at OSD base
  `0xf0021000` + `0x400`/`0x500`/`0x600` serve planes 1/2/3. SC words: `+0` control (bit 2 V-up, 3 V-down,
  4 H-up, 5 H-down, 7 enable), `+4` src (W<<16 | H), `+8` dst, `+0x10`/`+0x14` H-down/H-up step, `+0x18` V
  offsets, `+0x1c` V step (14-bit fixed point). For 1:1, clear the up/down bits and zero steps with src = dst.
- **The OSD fetches a region header from DRAM every frame** (plane `+0x20` mirrors it), so editing it in place
  takes effect. Word 1 bits 23:0 = address bits 27:4 (bits 31:24 mix weight); word 2 bits 25:24 = address
  bits 29:28; word 7 bits 28:27 = bits 31:30 (bits 31:30 mix select). Word 4 = width | height << 12 |
  (pitch / 16) << 23. Word 6 bits 10:0 output height, word 7 bits 10:0 output width. Update strobe: OSD `+0`
  bit 0, then bit 3.
- nckexec (DTB `nckexec,osd-1080`) points the header at a black 1920x1080 ARGB buffer at `0x25800000` (top 8
  MB of bank 0, reserved) with SC3 at 1:1, with interrupts off so LG's vsync handler can't flip back.
- LG's layer is on plane 3 on the home screen but **on plane 2 on other screens**, with plane 3 off. Then
  nckexec writes its own header (in the page after the bitmap, `0x25fe9000`, from a known-good one), points
  plane 3 at it, sets `+8` to `0x0001ffff`, and switches planes 1 and 2 off. `fire.sh` asks nckexec whether a
  usable layer is up (`echo layer > .../go`); if not, it starts `ncboot`, a "Starting Linux" splash window.

# Mainline hardware

## Interrupts, watchdog, TrustZone

- BIM interrupt banks IRQ/MISC/MISC2 at `0x30`/`0x48`/`0x80` (status, enable, clear); MISC and MISC2 cascade
  from IRQ bank bits 30/31.
- Watchdog reset: PDWNC `+0x104` = `0xff000000`, then `+0x100` = 1. A watchdog reset doesn't clear RAM, so
  ramoops (1 MB at `0x3e000000`) survives into LG's system (`memscan`, `tools/ramlog.py`). Debian's
  `systemd-pstore.service` would erase the record and with it the live console zone: the DTB masks it.
- `CC_TRUSTZONE_SUPPORT` keeps `0x3f000000-0x3fffffff` for the secure world: reads bus-error.

## Display: mt5398_osd

`src/mainline/kernel/drivers/gpu/drm/tiny/mt5398_osd.c`: one CRTC and primary plane (XRGB8888, ARGB8888), an
LVDS connector with a fixed 1080p mode, GEM DMA buffers from a 64 MB CMA pool (`osd-pool`). It takes over only
the 1080p state nckexec leaves (refuses others, leaving simplefb), then removes simplefb. The SGX doesn't scan
out: everything on the panel goes through the OSD.

- A flip rewrites header word 1 in place and strobes. The plane enable bit (`+0x300` bit 0) follows the CRTC.
  The fetched-header mirror (`+0x324`) confirms each flip.
- **Blending** (measured with `osdalpha`, boot 15): pixel mix with AlphaSel 3 is correct per-pixel alpha
  (stock's setting, used for ARGB8888); region mix with weight 0xff is opaque (used for XRGB8888); plane `+8`
  scales the alpha. AlphaSel picks the alpha byte; the driver sets it from stock on every flip.
- **vblank:** no OSD vsync interrupt is known. The driver reads the panel raster (PSC `0xf005e300`): totals
  at `+0x0c` (HTOTAL 2200, VTOTAL 1125 = 60 Hz, 1350 = 50 Hz, 1406 = 48 Hz) and the live line counter at
  `+0x80` (low half V, high half H). An hrtimer re-arms itself for a line of the live counter, at the real
  frame time (16.711 ms at "60", i.e. 59.84 Hz), and the latch line is learnt from the first 8 flips. A fixed
  60.000 Hz timer beat against the panel and gave a late frame every few seconds; this gives none. Falls back
  to the fixed timer if the raster looks wrong.
- Weston (DRM backend, pixman) and Xorg's modesetting driver run on it. A "flickering, translucent" picture
  was `modetest -v`, which flips two buffers every vblank.

### Panel refresh rate

The panel keeps the rate LG had at the jump: 50 Hz on the home screen, 60 Hz in LG's photo app. Both use the
same 148.5 MHz clock and 2200-pixel line; only the vertical total changes, plus porches, sync and interrupt
lines. LG's media player forces 60 Hz: `UI_EMF_Play` -> `API_VIDEO_SetFrameRate(1, 60)` -> ... ->
`MTPMX_PANEL_ForceFrameRate(rate)` = `/dev/mtal` ioctl **0x40040d29** (rate by value) -> `vDrvForceFrameRate()`.
The driver keeps the force across recalculations. `src/tools/ncrate.c` makes the same call.

- A switch makes LG fade every OSD plane out for ten vsyncs (`OSD_PLA_Mute()`); a jump in that window boots
  black. `ncrate` waits for the new rate on the line counter and for the fade to end.
- Forcing 50 gives 51.43 Hz (it also starts LG's clock tracking, with no input to track). A bare release
  leaves 48 Hz. The plain `MTPMX_PANEL_SetFrameRate` (0x40040d06) after a release gives 50.00: `ncrate 50`.
- Under mainline, a new vertical total takes effect only after PSC `+0x304` bit 30 is pulsed (LG's
  `vPscSetData`); without it the counter keeps wrapping at the old total and the picture jitters.

## Desktop and image

- Xfce on Xorg's modesetting driver (`/etc/X11/xorg.conf.d/20-netcast.conf`): no glamor, shadow buffer,
  software cursor, xfwm4 compositor off. lightdm logs `tv` in on vt7; tty1 is a root console. A `console` or
  `gfxtest` file in `netcast/mainline` skips lightdm. Swap is zram (lz4, half of RAM).
- `debian.img` is 3 GB (FAT caps files at 4 GB). `build/package-debian.sh` makes the zip: `netcast/mainline/`
  (`fire.sh`, `nckexec.ko`, Image, DTB, `debian.img`), the stock-side tools and licences. The image carries no
  SSH keys (the script refuses one that does); root's keys come from `authorized_keys` on the stick at every
  boot (`netcast-sshkeys`).
- The image installs without Recommends. Two mattered: `linux-sysctl-defaults` (without it,
  `fs.protected_*` were 0 and `ping` failed for `tv`) and `libspa-0.2-bluetooth` (Bluetooth audio). exFAT,
  NTFS3 and FUSE are modules. `vm.min_free_kbytes` = 16384 ([Films from a share](#films-from-a-share)).
  `arp_ignore` 1 and `arp_announce` 2 for two Wi-Fi interfaces on one subnet (untested with two).
- Boot time: 1 min 20 s to graphical.target at 42.7 s of userspace, after `blueman-mechanism` was made
  D-Bus-activated (it took 45 s at boot) and the build started running `ldconfig` and the journal catalog.

## SIF I2C

MediaTek's SIF buses 0 (system), 1 and 2 (second) share **one master at `0xf0029240`** (CTRL0, CTRL1
`+4`, data `+0x10`/`+0x14`); only the pad mux tells them apart, set before every transfer: CKGEN
`0xf000d600` bits 21:20 and 19:18, `0xf000d604` bits 1:0. Bus 0 (osda0) = `d600[19:18]=1`, bus 1 (osda2) =
`d604[1:0]=1`, bus 2 (osda1) = `d600[21:20]=2`, the other two selections clear. **LG's U-Boot source has
`+0x400`/`+0x404` and other bits: wrong for this TV** (corrected from `dtv_driver_adpt.ko`). Buses 3 and 4
are the PDWNC masters (`0xf00281c0`, `0xf0028160`; data at `+0x08`/`+0x0c`, no pad mux); the tuner is on 3.

- CTRL0: CLK_DIV bits 27:16 (SCL = 27 MHz / div), deglitch 15:8 + enable bit 5, SCL/SDA state bits 3/2,
  enable bit 1, clock stretching bit 0. Stock: deglitch 3, open drain, stretching, div reduced by 6.
- CTRL1: TRI bit 0 (busy), mode bits 6:4 (1 start, 2 write, 3 stop, 4 read + NACK, 5 read + ACK), PGLEN
  bits 10:8 (bytes - 1, up to 8), ACK bits 23:16. The same layout as MediaTek's later MT7621 I2C.
- **The `/dev/mtal` SIF ioctls swap buses 1 and 2**, and their second word is kHz, not a divider. So the
  MICOM ("bus 1, 380" in the ioctl) is SIF bus 2 at 380 kHz (LG I2C channel 4).
- `i2c-mt5398-sif.c` serves the main bus from its own node and one adapter per `mediatek,mt5398-sif-bus`
  child, all under one lock.

## MICOM: remote, power, backlight, light sensor

LG's MICOM is I2C client 0x29 (LG's 8-bit 0x52) on SIF bus 2. `lg-micom` holds the client and a lock; the
remote, backlight and light sensor are its children. As stock left the bus: CTRL0 `0041036f` (div 65),
`d600[21:20]` = 2.

- **IR remote** (`MICOM_Task()` in RELEASE): the receiver is wired to the MICOM, which decodes LG's NEC codes
  (address 0x04). LG polls every 40 ms: write `0xc0`, read `{event, code, check}`, with `code + check` =
  0xff. Events: 2 key, 3 repeat, 4 TV button, 5 its repeat. Idle reply `ff ff ff`. The first repeat comes
  350-400 ms after the press, then at most 100 ms apart, so `lg-micom-ir` releases a key 450 ms after a press
  and 250 ms after a repeat. Keymap `rc-lg-netcast`; `debug=1` logs events. Only LG remotes: other codes never
  leave the MICOM, and the SoC's own IR receiver (PDWNC `0xf0028200`) latches nothing.
- **Power:** on Power the MICOM starts a timer and switches the TV off when it runs out. `0x52` cancels it
  (LG sends it before its "switch off?" dialogs). `lg-micom-ir` sends `0x52` on every Power event and reports
  KEY_POWER; logind shuts down, and `lg-micom` ends with `{0x25, 0x00, 0x10}`, LG's cold standby ("REMOTE
  KEY", from `API_DDM_POWER_ShutdownSystem`). If still powered 10 s later the kernel restarts. Not done from
  LG's sequence: eMMC power-off notification, HDMI switch, audio.
- **Backlight on/off:** `{0x37,0,0}` off, `{0x36,0,0}` on, then a 1-byte answer. `/sys/class/backlight/micom`
  `bl_power`; the CRTC's disable/enable switches it, so DPMS darkens the panel.
- **Light sensor** (LG's "Intelligent Sensor"/"Eye Q", `DDI_MICOM_EnableRGBSensor`, `MICOM_GetRGBSensor`):
  type = register 0xf9 (1 byte; unknown registers answer `ff`), data = 0xf8 (6 bytes, three big-endian words
  LG calls R, G, B). Enable: `{0x56, gain, init, gain != 256}`, 200 ms, `{0x78, 1}`; without it, or with
  LG's 3-byte fallback `{0x56, 0x0a, 0x06}`, the words read 0. Gain and init come from a table at
  RELEASE 0xb37b40; this MICOM reports type 0, which LG maps to gain 110, init 110. Readings (green; red stays
  0): dark room 0, rooms 175-750, a hand over it ~100-170, a phone torch 2700. Not calibrated to lux.
  `lg-micom-als` is an IIO driver (`in_intensity_{red,green,blue}_raw`). `netcast-autobrightness` smooths the
  green word over 4 s and maps it on a log scale (40-1500 to brightness 5-60), keeps a manual change as an
  offset, and writes nothing while `bl_power` is off.

## Backlight brightness: scan PWM

The panel's dimming input is **scan PWM channels 1 and 2** (`0xf0034200`, LG's "VBR" ports), and new values
only load after a **pulse of `+0x204` bit 10** (LG's `vDrvSetScanPWMSW` writes the words, then
`vDrvSetScanPWMLatchMode(0)`). `lg-micom-bl` sets the duty in percent (1-100) on both channels and pulses the
latch for 40 ms; 0 is off through the MICOM. systemd-backlight restores the level.

- Registers (base `0xf0034000`): ch1 start/high/low `+0x208/20c/210`, ch2 `+0x214/218/21c` (25-bit, in pixel
  clocks), `+0x220` control (force high/low, polarity), `+0x260` on/off (ch1 bit 27, ch2 bit 28), `+0x204`
  bit 10 latch.
- LG applies its Backlight setting only on a video input. Backlight 100 = 35 % duty, period 1485000; 0 = 4.8 %,
  period 1237500 (half a 1080p60 frame). LG restores its level at boot; the driver keeps the period it finds.
- LG's path: `DDI_PWM_SetVBRPortA/B` -> `MTPWM_*` -> `/dev/mtal` -> `_PmxSetCmdBacklt` ->
  `vDrvSetScanPWM(ch, start, high, low)`. The plain PWM (`0xf0029100` + 0x10 per channel; `BACKLT_SetDimming`)
  isn't used by this panel. Pin mux (`BSP_PinSet`): table at `.rodata+0x4214`; PWM1 and PWM2 pins are in
  function 3, the scan PWM.

## USB: musb

- From LG's `mtk_hcd.c`: four MUSB cores at `0xf0050000 + n*0x1000`, PHYs at `0xf0059800 + n*0x100`, IRQs SPI
  15/11/48/49, 5 TX + 7 RX endpoints, 32-bit read-modify-write register access. `MGC_PhyReset` sets TM1_EN
  (`0x604` bit 0) only while the session opens, and sets the slew rate in PHY `+0x10` (`0x00045511`). On the
  Wi-Fi port (3) it re-applies the OTG bits after 300 ms so the built-in dongle re-enumerates. VBUS: port 0 =
  TCON12 (`0xF000D728`/`D708` bit 21), port 1 = GPIO46 (`D724`/`D704` bit 14), port 3 = ADIN2 (`0xF00280BC`);
  port 2 has no switch.
- **Upstream bug, fixed (patch 0007):** `musb_host.c` adds the scatterlist offset twice for PIO writes
  (`sg_miter.addr` already includes it). Sub-page writes from highmem pages (512-byte FAT sectors, log tails)
  sent wrong data in their first 512 bytes, or faulted from offset 0x800. Verified on the TV with tagged
  O_DIRECT writes: old address 5 of 9 wrong and 2 faults, new 9 of 9 correct.
  `tools/submit-musb-patch.sh` sends it upstream.
- **Second upstream bug, not fixed:** a half-done PIO bulk URB set aside by `musb_bulk_nak_timeout()` restarts
  from byte 0 (OUT) or stores at the buffer start (IN). It needs more busy bulk endpoints on a port than it
  has. With injected restarts the draft fix (`tools/musbtest/0002-musb-nak-restart.patch`) is correct, but
  with real timeouts (two sticks forced onto one endpoint) both sticks hang and `Could not flush host TX1
  fifo` appears either way.

## Audio: MixSnd

LG's audio DSP keeps running after the jump (`dtv_driver_adpt.ko` registers no shutdown hook), and mainline
plays through it.

- DSP memory: ~5 MB in the RAM hole, `0x3ea57200-0x3effff00`. The DSP addresses a 16 MB window at
  `0x3e000000` (pointer words hold the offset << 8). Shared memory at `0x3ec0ca00`. `AUDIO_BASE` =
  `0xf0005000`. Decoder AFIFOs at `0x3ee25f00`, `0x3ee6df00`, `0x3eeb5f00`, `0x3eefdf00` (0x48000 each).
- `mtkaudiosink` feeds a **host software mixer** (`_AudFeedMixSndThread`) that resamples to 48 kHz S16 stereo
  into one of 9 "MixSnd" channels. Each has an 8 KB ring from `0x3ef6bf00` in steps of 0x2000 and a control
  block at `0x3ec0fa00 + n*0x40`: `+0` WP (host), `+4` start, `+8` end, `+0x0c` gain << 8 (unity `0x20000`),
  `+0x10` byte counter, `+0x20` RP (DSP). The DSP stops at WP. Stock plays on **channel 2**, in 256-byte
  units.
- `mt5398-mixsnd.c` (patch 0006) replaces the feed thread for channel 2: an ALSA buffer and a 5 ms hrtimer
  copying whole units into the ring. 48 kHz S16 stereo only. `Master Playback Volume` sets the channel gain
  (0 mute, 1-60 = -59..0 dB, starting at -18 dB); stock leaves about -37 dB. It refuses to probe unless the
  control block still describes that ring and the DSP is running.
- **The speakers carry MixSnd only if one of LG's decoders was playing at the jump.** LG plays its input on
  decoders 0 and 2 on the home screen and live input, but not in its stopped media player, and no setting
  made live afterwards brought sound back. So `fire.sh` presses HOME and waits 8 s. The driver also selects
  the speaker DAC's source: `0xf0005204`, 3 bits per DAC, DAC0 (speakers) = 5, as LG's player does.
- **The DSP stops after about a day if a message isn't answered.** It posts DSP -> ARM messages (AUDIO
  `+0x68` bit 8 = waiting, mailbox `+0x9c`, types 0xf3/0xf6/0xf7) and runs on with one waiting, but stops when
  it has a second. LG's IRQ handler clears `+0x68` bit 8 (write 1) and writes 0 to `+0x9c`. The driver now
  answers them on every tick and every 100 ms when idle, and logs "audio DSP stopped" if channel 2's RP stands
  still for 2 s with data queued. Why the DSP sends them is not known.

## Video

`mt5398-vdec` decodes H.264 and MPEG-2 into tiled frames that `mt5398-vplane` scans out on the video plane (B2R) with no
copy; `netcastsink` and GStreamer's v4l2codecs (patched) drive them.

### LG's crop after a live input

`fire.sh` presses HOME, so LG shows its TV input before the jump and leaves its crop for it in the regen
block: `0xf00231bc` and `0xf00231c0` both `0x000c0015` (21 pixels from the left, 12 lines from the top;
`0xf00231c8` then reads back 1259 x 708). The scaler still scales a 1280 x 720 window, so the picture sat
21 pixels left and 12 lines up: the left and top edges were cut off, and on the right and at the bottom
it showed what follows the picture in memory (a black column, then the next tile row; noise from
whatever lay after the buffer, worse after MPEG-2 sessions). Both words are 0 in all of LG's own player
states; mt5398-vplane now clears them before setting up the path, with the other live-input words.
Writes while the path runs do nothing: the regen import (`0xf00231b0` bit 25) latches only during setup.
Found with a grey frame with a white 2-pixel border: the left line was missing, and the right one sat
inside the panel (2026-12-22).

A digital channel at the jump leaves more: LG starts on its last input, so once Live TV was the last one,
fire.sh's boot-time jump (25 s after power-on) found LG showing an HD channel, and every channel then
played with its lower two thirds garbled, lines out of order, and the sound stopping after a second
(2026-12-23). 15 deinterlacer and scaler words differed from the value all 16 mainline read-backs agree
on (`0xf0023714`, `0xf0024210`..`0xf002455c`, `0xf00252dc`, `0xf0025344`); writing those values while a
channel played fixed the picture at once, and mt5398-vplane now puts them back with the rest (26 words
after such a jump). `0xf00243ac` and `0xf00245a8` differ too but are read-only (status).

### HDMI inputs

Media Center lists "HDMI n" for each port: mt5398-vplane's sysfs `hdmi` (0 off, 1.. the port; group video
through a udev rule) shows the input on the video plane with the desktop off, Back goes back. HDMI 1 and 2
show a laptop's 1080p60 desktop (2026-12-22). HDMI 3, marked MHL, showed nothing even in LG's system.

- LG's receiver keeps running after the jump: LG sets it up at boot whatever input is shown. It sits at
  `0xf002c000`, with its PHY at `0xf0062000`. HDMI goes straight into the main path, not through B2R.
- Showing a port: the port's words, then CKGEN `0xf000d3e0` = 1 (the main path's input clock; 0 for B2R,
  put back by `vplane_path_undo_live`), then the HDMI path table and the usual import triggers.
- The path table (456 words) holds LG's state on HDMI 1: the 1080p and rate tables' addresses plus 47 more
  that differ from LG playing a 1080p60 file. Among them are the input selection `0xf0022420`/`0xf00227fc`,
  the input block's sizes (`0xf00227c0`..`0xf00227e8`) and colour conversion at `0xf0023090`..`0xf002309c`.
  The path is the same on HDMI 1 and 2.
- Per port (143 words): CKGEN `0xf000d3c4`, `0xf000d740`, `0xf000d744`; one PHY block per port at
  `0xf0062000 + 0x100 * port`, and per-port receiver blocks that swap values with the port shown. LG on
  an antenna channel differs from LG on HDMI in only 12 receiver words.
- `src/mainline/vplanetest/mkhdmi.py` generates `mt5398-vplane-path-hdmi.h` from the snapshots
  `tv_dump/vplane/hdmi{1,2,3}{a,b}-stock` and `play1080p60-stock` (`tvin-stock`: LG on an antenna
  channel). `tools/hdmidiff.py` compares two pairs of them. The DT gives the port count
  (`mediatek,hdmi-ports`; other NetCast models have other counts) and the "hdmi"/"hdmi-phy" windows.
- Not done: sources other than 1080p60 (the tables are LG's state for one), following mode changes or a
  replugged cable, sound, HDCP, the MHL port.

### Films at 48 and 50 Hz

mt5398-vplane picks the mode from the frame rate given with `VIDIOC_S_PARM`: 23.976 and 24 fps run B2R at 24 Hz
(2750 x 1125) and the panel at 48 Hz (1406 lines), 25 and 50 fps run both at 50 Hz (1350 lines). A second
after the stream stops it returns to 60 Hz. `match_rate=0` turns it off.

- The words come from LG's own state while playing 24/50/60 Hz files (`tv_dump/vplane/`): eight panel words
  (totals, sync, line targets, and copies of the total in the output stage `0xf00279f4` and MJC
  `0xf0036014`), about 30 path words, B2R timing and clock. `src/mainline/vplanetest/mkrate.py` generates
  `mt5398-vplane-path-rate.h`. New totals need the PSC latch ([Panel refresh rate](#panel-refresh-rate)).
- The panel is not locked to B2R (DDDS closed loop and PSC frame tracking off): at 23.976 fps the panel gains
  a refresh every ~17 s; 24 and 50 are exact to ~1 refresh in 100 s. Measured: 355 of 357 frames shown for
  exactly 2 refreshes, against 2,3,2,3 at 60 Hz.

### MPEG-2

Traced from LG's player with `ncvdec.ko`, which now also patches the VLD/MC/PP/MISC accessors that LG's MPV
code uses (2026-12-19). The VLD parses the whole picture from the first slice start code; the CPU writes one
word for the picture coding extension and the rest is fixed.

- Per picture (`decode_mpeg2()`): VLD reset with VSYS `+0x84` = 1 (H.264: 2), FIFO = the OUTPUT buffer,
  barrel shifter, matrices, then MC references (`+0x000/+0x004` forward, `+0x008/+0x00c` backward, luma >> 9,
  chroma >> 8) and output (`+0x09c/+0x0a0`), the size, start with VLD `+0x08c` = `0x004000ff`. Done is VLD
  `+0x0d4` bit 0 (clear with `0x100`), and it raises the decoder's interrupt.
- VLD `+0x088`: picture_structure << 30, top_field_first << 26, frame_pred_frame_dct << 29, concealment
  << 28, q_scale_type << 27, picture_coding_type << 21, intra_vlc << 20, intra_dc_precision << 18,
  alternate_scan << 17, the four f_codes in the low 16 bits. Found with clips that each change one flag.
- Matrices: VLD `+0x260` = `0x200 + 4i` (intra) or `0x240 + 4i` (non-intra), `+0x264` = four entries in
  zigzag order, then VLD `+0x104 |= 0x100` and `|= 0x200`. A VLD reset goes back to the built-in ones.
- LG also has the PP write a deblocked copy of I and P pictures for display (MC `+0x220..0x264`, `+0x700`,
  PP `+0x030`); B pictures go without. The driver leaves it out: its output is the plain decode.
- LG's search for the first slice (VLD `+0x26c` = `0x01010200`) finds the *next* start code. Our buffers
  start with the slice, so the driver skips the search when the window already shows it (else the first MB
  row was missing).
- An interlaced sequence's 720 lines are 46 MB rows (736): the tiled buffers are 32-line multiples anyway.
- Result: 720p clips with every coding-extension flag, custom matrices and interlaced (frame-picture) coding
  decode with no errors, ±1-3 against ffmpeg (luma PSNR 72-78 dB; the hardware's IDCT is closest to ffmpeg's
  `faani`; MPEG-2 doesn't fix the IDCT bit-exactly). 2.7 ms per picture. H.264 stays bit-exact after it.
- Not done: field pictures (`picture_structure` 1/2, refused), MPEG-1. With GStreamer, the last picture
  before a sequence header switching progressive/interlaced comes out wrong (renegotiation).

### Decoder memory

v4l2slh264dec asks for max DPB + 4 + 8 (v4l2sink) source buffers of 3.13 MB each (1920x1088 tiled, also for
letterboxed films). A 1080p film needs 16-17; the worst case up to 1080p (DPB 16) needs 28, about 112 MB. The
`vdec-pool` CMA is 128 MB (`0x06000000-0x0dffffff`, below the OSD header page). The first film after a boot
can take up to 28 s to start (CMA migration, not verified).

### Films from a share

1080p films over SMB on the built-in Wi-Fi froze for ~35 s at a time:

- **Wi-Fi receive buffers failed** (`page allocation failure: order:0, GFP_ATOMIC` in `brcmf_usb_rx_refill`):
  the free memory was mostly CMA, which atomic allocations can't use. `vm.min_free_kbytes` = 16384 fixed it
  (and raised SMB from 7.5 to 9.0 MB/s).
- **The Wi-Fi firmware's MAC hangs** now and then (`PSM's watchdog has fired!`, about once in 10 h), and the
  link comes back in ~9 s through another AP. Not fixed.
- Left: about one dropped frame a minute and 0.1-0.8 s jitter spikes. Music in the Media Center during a film
  caused 114 PipeWire xruns and a 0.97x film clock (before rtkit was installed).

## Built-in Wi-Fi: brcmfmac

The module is a BCM43236 rev 3 behind Broadcom's USB download boot loader (interface ff/02/ff, EPs 0x81 int,
0x82/0x83 bulk in, 0x04 bulk out). linux-firmware's `brcmfmac43236b.bin` (5.90.188.22) runs on it: 2.4 and
5 GHz, HT40, 37/27 Mbit/s over SSH. Patches 0010/0011 add LG's IDs.

- After a power-on, LG's system has loaded LG's firmware (043e:3005 "BCMUSB 802.11 Wireless Adapter"), which
  resets the chip into the boot loader (043e:3005 "Remote Download Wireless Adapter") about 47 s into our boot.
  brcmfmac declines the first and loads our firmware into the second.
- After `sudo reboot` the module keeps power and our firmware runs on through LG's boot as 043e:0bdc. Patch
  0011 attaches to running firmware from a work item: attaching from the probe inside brcmfmac's
  `module_init` deadlocked on the `brcmfmac-wcc` request until udev killed it (180 s).
- Neither firmware reboots on `DL_REBOOT` or a port reset; only a power cut returns the boot loader. LG's
  driver doesn't know 0bdc, so after a soft reboot into LG's system its Wi-Fi is gone until a cold boot.
- This firmware passes at least some group frames. With two Wi-Fi interfaces on one subnet, ARP flux moves
  all traffic to one; there's no policy routing (`IP_MULTIPLE_TABLES` off).

## Bluetooth

The stack is modules (`btusb` and the vendor helpers, `hidp`, `uhid`), autoloaded by udev. No TV-internal
adapter appears under mainline; a USB dongle works (an Actions 10d7:b012 needs no firmware). Debian has
`bluez` and `blueman`. A BLE keyboard (HOGP via uhid) types fine but reconnects every few seconds, with
"Request attribute has encountered an unlikely error" from bluetoothd; cause unknown. Realtek `rtl_bt`
firmware is in the image (no Realtek dongle tried); Broadcom `.hcd` patches aren't in linux-firmware.

## Tuner

ATSC (8VSB) works: `mt5398-dtd` registers DVB adapter 0 (frontend0, demux0, dvr0), locks a channel in 0.3-0.8
s and passes the transport stream through the SoC's demux, one hardware PID filter per PID asked for. The Media
Center's Live TV scans (`ncplus-tvscan`) and plays `dvb://` channels with MPEG-2 decoded by `mt5398-vdec`. Found by tracing LG's driver on the stock system (`src/kmod/nctuner.c`, hooks on the demod,
SIF and GPIO calls; `tools/tunerdecode.py` turns a trace into a replay list), then a userspace prototype.

- **Tuner: Si2158-B (firmware 4.0b8, already running from LG's boot) at 0x60 on SIF bus 3**, the PDWNC
  master at `0xf00281c0` (data at `+0x08`, not `+0x10`; no pad mux), about 380 kHz. Not bus 1: LG polls 0x64
  and 0x68 there, and 0x60 there is something else. `si2157` drives it warm (no firmware load).
- **Demodulator ("DTD"), `0xf002b000`, MediaTek's, inside the MT5398.** A RISC core runs a 32 KB firmware
  (`ucCodeImage_98` in `/mnt/vendor/dtv_driver_adpt.ko`; fire.sh cuts it out onto the stick, the initramfs
  copies it to `/usr/lib/firmware/mediatek/mt5398-dtd.bin`, never shipped). Byte registers: mask
  `BIT(16 + (reg & 3))` to `+0x4b4`, then the word at `reg & ~3`. Code port: per 8 bytes `+0x4b4` =
  `0x8001000a`, words to `+0x4b0`, wait while `+0x4bc` bit 4. Load: reg 0 bit 3 must be set (LG refuses
  otherwise; stock leaves `0x5d`), then the sequence in `dtd_boot()`; chip ID reg `0xd9` = `0x3e`.
- Mailbox: 8 bytes to `+0x4c0`/`+0x4c4`, byte 7 the command; `+0x4bc` bit 6 until taken; the reply at
  `+0x4c8`/`+0x4cc` with the command in byte 7. Bit 10 ("reply ready", LG waits for it) never sets under Linux;
  the driver takes a changed reply. Status (`0x20`): byte 6 goes 00, 30, 38, 3f; 3f = lock. Tuning is LG's
  8VSB command list: IF (`0x37`, NCO = -((IF kHz << 16) / 125) / 54), connect, reg `0x93e` = 2, IF, acquire
  (`0x19`). The firmware searches by itself.
- Signal figures: `si2157` reads the RF level (TUNER_STATUS, dBm) every 2 s into the DVBv5 stats
  (`DTV_STAT_SIGNAL_STRENGTH`), which a read-only frontend open can ask for beside dvbsrc. The status reply's
  bytes 0-5 (levels and counters, LG says) aren't decoded, so no CNR or BER yet. The Media Center's Info
  counts the transport error bit in the packets dvbsrc reads instead. The video plane's sysfs `desktop`
  shows the OSD over a playing video for that page.
- **LG sets the tuner path up only when it first plays the antenna input after power-on**, and keeps
  it. A jump after a power-on straight into HDMI left a demodulator that never locked, under 7.3.9 and 7.4
  alike. Part of it: the analog front end (IF ADC) is powered down until then, bit 0 of `0xf0061400`
  (`0x00aaa883` off, `...882` on) and bits 2:1 of `0xf0061500` (`0x106` off, `0x100` on); with it off the
  AGC climbs to the top (status byte 0 up to `0xf0`) without a carrier. `mt5398-dtd` powers it up (DT
  reg 1), which brings carrier and brief locks (lock byte up to `0x3e`), not a steady lock. Not the rest:
  Si2158 `0x0707`/`0x0709` (set to LG's values, no change), its GPIOs (already as LG sets them), the pin
  mux at `0xf000d600`, the demod's byte registers `0x060-0x08f` (`0x0f` cold, `0` after), the PDWNC and
  `0xf002f000` words that differ (status: writes don't stick), `0xf000d0c0`/`d0cc` (a clock meter). So
  `fire.sh` switches LG to Live TV with the TV key (377) for 10 s when the front end is still off; after
  that, a steady lock and 41 channels in a scan. Reading the demod's byte registers in bulk (`0x000-0x49f`
  or beyond, through the lane mask) stalls its firmware (status `+0x4bc` = `0x3c8`): reload the driver.
- Unsolved: the firmware sometimes stops taking commands (`+0x4bc` bit 6 stays set) and a driver reload
  doesn't help (the code loads, the first command times out); byte registers then read back junk
  (`0x000` = `0x4c` where it is `0xbf`). Seen after a jump with LG *playing* Live TV, and once 12 s into a
  480i channel whose pipeline failed (the SD bug below, since fixed). Only a power cycle brings it back.
  Reproduced by hopping channels with `playbin` (8 s each, 9 channels on 6 frequencies): stuck at hop 11,
  and at hop 55 with every command spaced 5 ms apart as LG's driver does (so not that). 200 tunes with
  the frontend kept open, no playback, never stuck. With every command and PID change traced (a debug
  build), one stall came at the fifth command of a tune, 0.5 ms after the fourth (`37 37 85 11` taken, `30`
  never), right after the previous player had been killed; the other untraced ones at a status poll. So
  no one command. Once stuck, the whole range (`0xf002b000`, and `0xf002a000` beside it) stops answering:
  byte registers read `0x4c`, word reads return the last value written, and writes, LG's own demod reset
  included (`DTD_ResetDemod`: `+0xe00` = `0x80` then `0x1080`, `+0x4a4`, `+0x0d8`), don't land. LG's driver
  has no SoC-level reset for it (CKGEN `+0x1c0`-`+0x1cc` only for GCPU, TVE, FVR). Status replies often
  come later than the driver's 4 ms wait (`i 30` in the trace: every poll while acquiring, about one in
  six after), so the next command can land while the firmware is still busy with the last; LG waits for
  each reply. Untested as the cause.
  Changing channels the way the Media Center does (one playbin, `NULL` then the next channel, 6 s
  each): stalled at the 88th, with no stop over 2 s. (`gst-launch-1.0` killed with SIGINT sometimes
  never quits, a test-harness problem only.)
- **Most channels are interlaced**, here every SD one (480i at 640, 704 and 852 wide; 25.1 is 640x360) and
  the 1080i networks, all coded as frame pictures. The decoder already handled those; what failed was
  `v4l2sink` asking `mt5398-vplane` for `V4L2_FIELD_INTERLACED` ("does not support interleaved
  interlacing"). The plane now takes the interleaved field orders as whole frames, the two fields woven
  together (no deinterlacing yet). Two more SD failures were in playbin's converters, which made new
  buffers in system memory that `netcastsink`'s `dmabuf-import` refused ("Memory 0 is not of DMABUF"):
  `videoconvert` turned SD's default bt601 into the bt709 `v4l2sink` lists first (the decoder's caps carry
  no colorimetry), and `videoscale` turned non-square pixels (704x480 at 40/33) into square ones
  (704x396). `netcastsink` now leaves colorimetry open in its caps (filling in the default for
  `v4l2sink`), and imports the decoder's buffers only when what arrives is the decoder's output
  unchanged. Of 27 channels tried, all play but the four on RF 34 (continuity errors: reception).
- **The Si2158 must be set as LG does: `DTV_CONFIG_IF_PORT` (0x0702) = 0x0100** (IF output 1, AGC source 1)
  and a 6 MHz IF (0x0706). `si2157` always writes AGC source 0 (nothing locks then, and the wrong value stays
  until LG's next boot resets the tuner) and runs ATSC at 3.25 MHz, so the driver sets both after si2157 and
  tunes again itself. LG's other values (0x0703 = 6, 0x0707 = 0x3394, 0x0709 = 0x11) are already there.
- **LG leaves the demux (`0xf0017000`) running: 8 PID filters on**, whose per-PID processor keeps writing to
  LG's buffers; two PES header rings (`0x0df50040`, `0x0df52040`) are inside the vdec CMA pool. PID index table:
  80 words at `+0xc00`, bit 31 enabled, PID in bits 28:16. `mt5398-dmx` (built in) clears bit 31 of all 80 at
  early_initcall, before CMA hands its pages out, as LG's `_DMX_SetBypassMode` does.
- **Transport stream: only through the demux's per-PID processor.** Bypass mode and the capture ring
  (`+0x5c`..`+0x68`) carry nothing of their own. An entry as LG's `_DMX_SetPid` sets raw TS (type `0x47`):
  index table word = bit 31 | PID << 16 | `0x4120`; processor entry at `0xf0019000 + 96 * i`: word 0 `0x57`
  (bit 4 = on), `+0x10` = ~0, ring start/end (last byte) at `+0x14`/`+0x18`, write pointer `+0x20` (the
  hardware's), read pointer `+0x24` (the host's), a PES header ring at `+0x28`/`+0x2c` (unused for raw TS).
  Whole packets, wrapping cleanly at the end when the ring is a multiple of 188. It reaches DRAM bank 1 (CMA).
- **A pending demux interrupt holds the processor**: status `+0x100`, acknowledged by writing back what
  `+0x140`, `+0x160`, `+0x164`, `+0x180`, `+0x1c0`, `+0x1c4`, `+0x2d4` read (LG's `_DmxIrqHandler`). There is
  no handler under Linux; `mt5398-dtd` polls every tick (10 ms), acks and feeds the software demux. The
  framer routing at `+0x08` is not needed.
- **Status `0x20` can find the firmware busy (`+0x4bc` bit 6 for 50 ms) while it acquires**: reported as
  no lock rather than an error.
- Channels: from PSIP's TVCT (PID `0x1ffb`, table `0xc8`; names, numbers, and PIDs in its service location
  descriptors), PAT and PMT as a fallback; written in DVBv5 format to
  `~/.config/gstreamer-1.0/dvb-channels.conf`. dvbbasebin takes a file for the old ZAP format if the first line
  with a colon comes before the first `[group]` line, so the header has none.
- Reception here is poor: a quarter of the packets carry the transport error indicator after a few seconds,
  and several locked channels never deliver an intact TVCT.
- LG also knows Si2156/2176/2178 and LGDT3305/3306 (not fitted). `nctuner` traces are in `tv_dump/tuner/`.

# Next steps

Only ever boot a new kernel on a TV that passes `ncpreflight`.

- Tuner: an EPG from PSIP; a full-stream filter (PID 0x2000) if the demux has one; analog (the "ATD"
  demodulator) and QAM untested. Media Center froze the TV once on starting a channel (not reproduced).
- HDMI: other source modes, sound, HDCP, the MHL port ([HDMI inputs](#hdmi-inputs)).
- To do: deinterlacing on the path (interlaced video is shown with its fields woven together), SD
  pictures scaled up to the screen (shown at their own size now), and in mt5398-vdec MPEG-2 field
  pictures and H.264 MBAFF/PAFF (no channel here needed them).
- Not working: deinterlacing, MPEG-2 field pictures, interlaced H.264, hardware decoding of anything but
  H.264 and MPEG-2.
- GPU: no desktop integration (X11, Wayland, GBM, Mesa); an accelerated desktop would have to scan GPU memory
  out directly. Open questions in [docs/sgx544.md](docs/sgx544.md).
- Audio: why the DSP sends 0xf3/0xf7 after about a day. Maybe cap the volume range lower (about -15 dB).
  Retest music under a film now that PipeWire runs realtime (rtkit).
- Films from a share: dropped frames and jitter spikes; the PSM watchdog.
- Wi-Fi: why LG's firmware drops group frames; ARP flux with two interfaces.
- musb: the NAK-timeout restart. Send patch 0007 upstream.
- Bluetooth: BLE keyboard reconnects; no Realtek dongle tried.
- Power and display: LG's remaining shutdown steps (eMMC power-off notification, HDMI switch, audio). No
  hardware cursor. No OSD vsync interrupt. `xrgb_mix` untested. The scan PWM at 48/50 Hz isn't a whole
  fraction of the frame (no visible effect looked for).
- Apps: Magic Remote pointer (a radio link, not the MICOM), ScummVM, a file browser.
