# ncplus

Mainline Linux 7.4 and Debian 13 on LG NetCast smart TVs from 2013-2014 (MediaTek MT5398).

![The Media Center playing music, with the Bars visualizer](docs/media/media-center.png)

![Debian 13 with the Xfce desktop on an LG NetCast TV](docs/media/debian-on-lg-netcast.jpg)

The TVs have a dual Cortex-A9, a PowerVR SGX544 and 726 MB of RAM. LG shipped them with Linux 3.0.13 and
glibc 2.12. This project runs a stock Debian armhf on them, with Xfce, Firefox and apt on the TV panel, on
drivers of its own for the display, video decoder, USB, sound, remote, backlight and second CPU. The
[GPU](#gpu) runs OpenGL ES 2 through IMG's kernel driver, ported to Linux 7.4.

> These TVs are easy to brick, permanently. Only boot another kernel on a TV that passes the
> [preflight check](#safety), and read [Safety](#safety) first. No warranty, and no responsibility for
> bricked TVs.

## Getting started

You need a root shell on the TV (telnet, see [openlgtv](https://github.com/openlgtv)), a TV that passes the
[preflight check](#safety), a FAT32 stick of 8 GB or more, and a USB keyboard and mouse.

1. Download `netcast-debian.zip` from the [releases page](https://github.com/ddagunts/ncplus/releases) (or
   [build it](#building)) and extract it to the root of the stick. You get a `netcast` folder and four
   `.example` files.
2. Optionally, copy example files to their real names at the root of the stick and edit the copies. Nothing
   reads the `.example` files themselves.
   - `wifi.conf`: network name and passphrase ([Wi-Fi](#wi-fi))
   - `authorized_keys`: your public SSH key ([SSH](#ssh))
   - `rc.local`: commands to run at every boot ([Boot script](#boot-script-rclocal))
   - `hostname`: the TV's name on the network ([TV name](#tv-name-hostname))
3. Plug the stick into the TV and run this in the TV's root shell:

   ```sh
   cd /mnt/usb/usb*/Drive1/netcast/mainline
   sh fire.sh probe                             # dry run: runs the checks, boots nothing
   nohup sh fire.sh go >/dev/null 2>&1 &        # boots Debian
   ```

The telnet session drops and the desktop (user `tv`) is up in about a minute. From then on Linux starts by
itself whenever the TV is switched on with the stick in ([Autostart](#autostart)). `sudo reboot` goes back to
LG's system, which starts Linux again.

## What works

Tested on one TV (NetCast 4.5, firmware v04.03.10).

| | |
|---|---|
| CPU | both cores |
| Display | 1920x1080, KMS driver with tear-free page flips |
| Sound | TV speakers, 48 kHz stereo, through ALSA and PipeWire |
| USB | all four ports. Drives with FAT, exFAT, NTFS or ext4 |
| Network | USB Ethernet. The built-in Wi-Fi, and AR9170 and RTL8822BU USB Wi-Fi |
| Bluetooth | with a USB dongle. An LE keyboard works |
| GPU | OpenGL ES 2, off-screen and full screen. The desktop is drawn by the CPU |
| Desktop | Xfce on Xorg, Firefox ESR, VLC, compressed swap |
| Media Center | a full-screen music and movie player for the remote, started at boot |
| Video | H.264 and MPEG-2 decoded in hardware and shown on the video plane with no copy, smooth up to 1080p60. Films at 23.976/24 fps switch the panel to 48 Hz, 25/50 fps to 50 Hz. Parole plays files that way. Other codecs on the CPU |
| Network shares | SMB 2.1/3 and NFS (v3, v4) clients |
| Containers | podman and podman-compose, as root or rootless as `tv`. ARM 32-bit (linux/arm/v7) images only |
| Backlight | brightness 1-100, and off. Follows the room light (light sensor) |
| LG remote | an ordinary input device (LG's own remotes only). Power shuts down to standby; three presses within 30 s force it off |
| HDMI inputs | in the Media Center, full screen on the video plane: 1080p60 sources, no sound yet |
| Tuner | ATSC: Live TV in the Media Center (channel scan, MPEG-2 decoded by the TV's hardware); DVB adapter 0 for other tools. MediaTek's demodulator, firmware taken from the TV |
| Reboot, watchdog | both restart LG's system, which then starts Linux again. The kernel log survives in RAM |

Not working: HDMI sound and sources other than 1080p60, deinterlacing (interlaced video plays with its two fields woven together), Live TV after many channel changes (the demodulator can stop until the TV is switched off and on), hardware decoding of codecs other than H.264 and MPEG-2.

## Using it

### Autostart

LG's system runs `/mnt/cache/browser/extra_conf` (the hook that gives you root telnet) at every boot. Every
`fire.sh` run, once the preflight check passes, makes sure that file ends with a block that waits for the
stick and runs `fire.sh boot` as root, through a setuid copy of `su` at `/mnt/lg/cmn_data/browser/su`.

- To stay in LG's system, unplug the stick or put a file named `noautostart` at its root.
- These two files are the only ones `fire.sh` writes on the TV's flash. It saves the old `extra_conf` at the
  root of the stick first (`extra_conf.orig` the first time, `extra_conf.bak` every time). To remove the
  autostart, put `extra_conf.orig` back.

### Updating

**From Debian:** Applications > System > **Check for Updates**, or `netcast-update` in a terminal. It
downloads the release zip and its signature, checks it against the project's key
([`allowed_signers`](src/mainline/debian/overlay/usr/local/share/ncplus/allowed_signers)) and unpacks it into
`netcast.new` (the stick needs about 4 GB free). The next `fire.sh` run renames `netcast` to `netcast.old` and
`netcast.new` to `netcast`. `netcast-update --status` shows the state, `--rollback` stages `netcast.old`
again. If the power fails between the two renames, rename `netcast.new` to `netcast` by hand.

**By hand:** delete the `netcast` folder and extract the new zip. To check the zip first:
`ssh-keygen -Y verify -f allowed_signers -I ncplus-release -n ncplus-release -s netcast-debian.zip.sig < netcast-debian.zip`.

Either way the files at the root of the stick stay: your settings, the TV's SSH host keys (`ssh_host_keys`)
and Bluetooth pairings (`bluetooth.tar`). The new `debian.img` replaces the old one, with everything you
installed or saved in it. Releases up to 1.2 kept host keys and pairings only inside the image; to keep
them, copy them out before updating from one of those (as root):

```sh
mkdir -p /mnt/stick/ssh_host_keys && cp /etc/ssh/ssh_host_*key* /mnt/stick/ssh_host_keys/
tar -c -f /mnt/stick/bluetooth.tar -C /var/lib/bluetooth --exclude='./*/cache' .
```

### SSH

You log in as `root` with a key. Put your public key (`~/.ssh/id_ed25519.pub`) in `authorized_keys` at the
root of the stick, one per line, then `ssh root@<TV address>`. Debian copies the file to root's keys at
every boot; if it holds only comments, the keys already in Debian are kept.

The TV saves its host keys in `ssh_host_keys` on the stick, so they survive updates. They are private keys:
anyone who can read the stick can pose as the TV. Delete the folder to get new ones.

The desktop user `tv` has no password and can't log in over SSH. It has passwordless `sudo`, so if you give
it a password (`sudo passwd tv`), make it a strong one.

### Wi-Fi

The built-in Wi-Fi works (Broadcom BCM43236, 2.4 and 5 GHz). After the TV was switched on it connects about
a minute after the jump, once LG's firmware has reset the module; after `sudo reboot`, within seconds. USB
adapters with an Atheros AR9170 (Netgear WN111v2) or Realtek RTL8822BU (TP-Link Archer T4U v3) work too.
Every Wi-Fi interface joins with the same settings, so unplug an adapter you don't need.

`wifi.conf` at the root of the stick ([example](src/mainline/stick/wifi.conf.example)):

```
ssid=My network
psk=my passphrase
country=US
```

Values are taken as written, without quotes. Leave out `psk` for an open network; `country` is optional. A
file with `network={` in it is used as a complete `wpa_supplicant.conf` (several networks, WPA-Enterprise).
The passphrase is stored unencrypted. Ethernet is preferred when both are connected. In Debian the file is
`/mnt/stick/wifi.conf`; after editing it, replug the adapter or reboot. Log:
`sudo journalctl -b -u 'netcast-wifi@*'`.

### Network shares

```sh
sudo mkdir -p /mnt/share
sudo mount -t cifs //192.168.1.20/music /mnt/share -o username=me,uid=tv,gid=tv    # Samba or Windows
sudo mount -t nfs 192.168.1.20:/export/music /mnt/share                            # NFS
```

SMB 1 isn't built in. To mount at boot, use the [boot script](#boot-script-rclocal), or `/etc/fstab` with
`_netdev,nofail,x-systemd.automount`.

### Boot script (rc.local)

`rc.local` at the root of the stick ([example](src/mainline/stick/rc.local.example)) runs at every boot, as
root, with bash, once the network, Bluetooth and sound services have started. The example has commented-out
recipes: the time zone, mounting a USB disk or a share, the starting speaker volume, and connecting a
Bluetooth keyboard (paired the first time, reconnected at every boot).

Nothing waits for the script, and the network may not be up yet: the recipes wait for it, and put slow
steps in the background. Output goes to `rc.local.log` beside it and to
`sudo journalctl -b -u netcast-rclocal`. To run it again: `sudo systemctl restart netcast-rclocal`.

Paired Bluetooth devices are kept in `bluetooth.tar` at the root of the stick (saved at shutdown, restored at
boot). Delete it to forget them.

### Media Center

A full-screen music and movie player for the remote, started at every boot. Its top menu has the share at
`/mnt/share` and all of `/mnt`; folders are listed as they are, with nothing scanned.

The TV boots to the Media Center alone, without the Xfce desktop (its own session in lightdm: about 80 MB
less memory in use, 218 MB against 297 MB). Exit starts the desktop, and logging out of it comes back to the
Media Center. The Media Center stays loaded while the desktop runs, so Home brings it back at once.

- Arrows and OK choose, Back goes up, Home goes to the top menu. Play on a folder plays its music.
- Music: OK pauses, left/right seek 10 s, CH+/CH- change the song. Now Playing shows the album art and a
  visualizer; Yellow picks it (Bars, Scope, Mirror, Fire, Cycle, Off). Up shows full-screen visuals that move
  with the music.
- Movies play on the video plane: OK pauses, left/right seek 10 s, up/down 1 minute, CH+/CH- change the audio
  track, Back stops. If no frame reaches the screen within seconds (a codec the CPU can't keep up with), it
  stops and says why. `~/.cache/ncplus/media.log` says how each one played.
- Live TV: CH+/CH- change the channel, up/down the audio track. Info shows the signal over the picture (the
  sound goes on): lock, strength in dBm from the tuner, and the share of packets the demodulator marked
  damaged, updated every second, also across CH+/CH-, for aiming an antenna. In a movie, Info shows how it
  plays. Info or Back goes back to the picture.
- Red turns the screen off (any key turns it on). Green is the screen timer (off, 5, 10, 15, 30 minutes).
- Terminal, in the top menu, opens a terminal over it, for a keyboard; Home comes back from it.
- Blue or Exit goes to the desktop; its desktop icon or Home brings it back.

In the boot script, `media_center off` starts the desktop at boot instead, `media_folder <name> <path>` adds folders to
its top menu, and `media_key <key> <action>` remaps the colour keys, Guide, TV and Favourites (the
[example](src/mainline/stick/rc.local.example) lists the actions).

### TV name (hostname)

The TV is called `netcast` on the network. To rename it, put the name in `hostname` at the root of the stick:
letters, digits and `-`, at most 63. It is set before the network starts, so DHCP sends it. An invalid name
is ignored (`sudo journalctl -b -u netcast-hostname` says why).

### Screen and backlight

```sh
DISPLAY=:0 xset dpms force off                           # backlight off until a key or the mouse
DISPLAY=:0 xset dpms 0 0 300                             # idle time before that (default 20 min)
echo 4 | sudo tee /sys/class/backlight/micom/bl_power    # off (the mouse won't wake this one); 0 = on
echo 50 | sudo tee /sys/class/backlight/micom/brightness # 1 (dimmest) to 100
```

The brightness follows the room light, from the TV's light sensor. A level you set by hand stays as an
offset. The range and speed are in `/etc/default/netcast-autobrightness`. For a fixed brightness (kept across
reboots): `sudo systemctl disable --now netcast-autobrightness`.

Linux keeps the refresh rate the panel has at the jump, and `fire.sh` sets 60 Hz first. For 50 Hz, or
whatever LG's system is using, put `NETCAST_HZ=50` (or `NETCAST_HZ=keep`) in front of `fire.sh go`.

## How it boots

LG's system starts normally, and its kernel then hands over to Linux 7.4 in RAM. LG built it without kexec,
so [`nckexec`](src/kmod/nckexec.c) brings its own as a module. `fire.sh` runs the preflight check, makes sure
LG is playing its input (so the speakers carry Linux's sound later), sets the panel's refresh rate with
[`ncrate`](src/tools/ncrate.c), and loads `nckexec`, which stages the kernel in pages above 16 MB. Then
`nckexec`:

1. starts the SoC watchdog (about 159 s), so any hang ends in a reset back to LG's system;
2. runs LG's shutdown hooks (about 80 s);
3. parks the second core in a stub in a reserved page, where mainline's SMP code picks it up;
4. stops what LG's drivers leave running: USB DMA, and the GPU, whose firmware otherwise keeps writing to
   RAM Linux owns;
5. takes the panel: the display engine fetches a small header in RAM every frame, so pointing it at a black
   1920x1080 buffer at 1:1 scale switches the picture without the panel losing sync;
6. flushes the caches, switches the MMU off, copies the kernel to 0x8000 and enters it.

Each step leaves a progress word in a page that survives a reset, and the next `fire.sh` logs how far the
last attempt got in `fire-history.log`. In Linux, the KMS driver
([mt5398_osd.c](src/mainline/kernel/drivers/gpu/drm/tiny/mt5398_osd.c)) takes over that header; a flip
rewrites one word of it. The initramfs finds `debian.img` on the stick, arms the watchdog and starts systemd.
A watchdog reset doesn't clear RAM, so LG's system can read back the dead kernel's log.

The register-level detail is in [FINDINGS.md](FINDINGS.md) and [docs/sgx544.md](docs/sgx544.md).

## GPU

OpenGL ES 2 programs run on the SGX544, render straight into the display's buffers and flip them on the panel
without tearing. This uses IMG's driver: TI's release of the DDK 1.9 kernel module (MIT/GPL-2.0), changed
to match LG's build and ported to 7.4. The OpenGL ES libraries are the TV's own: `fire.sh` copies them to the
stick, and they are never shipped here. An open driver, [powervr_sgx](https://github.com/The1TrueJoe/powervr_sgx)
with Mesa, is on trial beside it (`third_party/build-sgx-open.sh`; `gpu_driver open` in rc.local runs Kodi
on it): [docs/sgx544.md](docs/sgx544.md#the-open-driver-on-trial).

![Kodi's home screen at 1920x1080, drawn on the SGX544 by the open driver (powervr_sgx and Mesa)](docs/media/kodi-open-gpu.png)

Kodi on the open driver, from Kodi's own screenshot: its menus run at about 15 fps there, with Mesa's fence
sync letting the CPU and GPU overlap, against the DDK's 31.

| | |
|---|---|
| APIs | EGL 1.4, OpenGL ES 2.0, GLSL ES 1.00 (`PowerVR SGX 544MP`, build 1.9@2291151) |
| On screen | 1920x1080 full screen, 2-4 KMS buffers rendered without a copy, tear-free flips |
| Fill rate | 550-590 Mpixel/s; 4.0 M triangles/s; a simple 1080p frame in 4 ms |
| Texture upload | 1080p RGBA 24 ms, RGB565 12 ms, 512x512 3.5 ms |
| Readback | slow: 260 ms for a 1280x720 frame |

Limits: LG's libraries are soft-float, so GPU programs must be built for armel (the armel C library is in the
image). There is no X11, Wayland or Mesa support, so no GPU windows on the desktop and no WebGL; on screen
means full screen with the desktop stopped or on another console. A 1080p upload takes longer than a
refresh, which is why the desktop stays on the CPU.

The driver isn't loaded at boot. This loads it, starts the GPU and runs an off-screen test (results in
`pvrtest.log` and `frame.ppm` beside the script); an empty file `netcast/mainline/pvrtest` on the stick runs
it at every boot:

```sh
sudo sh /mnt/stick/netcast/mainline/pvr/pvrtest.sh
sudo sh -c 'cd /run/pvr && LD_LIBRARY_PATH=/run/pvr ./sgxgltest -b'    # benchmark
```

`third_party/build-sgx.sh` also builds `sgxscan`, `sgxupload` and `sgxflip` (animation on the panel, after
`sudo systemctl stop lightdm`). To write your own, start from [`sgxflip.c`](src/mainline/sgx/test/sgxflip.c),
which passes KMS buffers to `eglCreateWindowSurface` in a
[`struct netcast_window`](src/mainline/sgx/wsegl/netcast_window.h).

**Kodi on the GPU**: the Media Center's Kodi entry runs an armel Kodi in its own root (`kodi.img` on the
stick, from `third_party/build-kodi.sh`), whose GBM windowing draws through a small `libgbm` over the same
window code: 1080p at 31 fps in the menus, a third of one core, against both cores on the CPU renderer.
Films go to the hardware decoder and the video plane, as in the Media Center; music plays in Kodi. How it
works and the measurements: [docs/sgx544.md](docs/sgx544.md#kodi-on-the-gpu),
[`ncplus-kodi`](src/mainline/debian/overlay/usr/local/sbin/ncplus-kodi).

## Building

On x86-64 Linux (tested on Debian 13), with `mmdebstrap` and `qemu-user-static`, and the openlgtv toolchain
from [Building ncplus](docs/ncplus.md#building-ncplus):

```sh
third_party/build-deps.sh kmod                # Bootlin toolchain, LG's GPL kernel source, nckexec.ko
third_party/build-mainline.sh                 # Linux (version in src/mainline/kernel.env) + MT5398 drivers
src/mainline/gst/build.sh                     # netcastsink (GStreamer sink for the video plane)
src/mainline/gst/build-v4l2codecs.sh          # GStreamer's hardware decoder plugin, with fixes
TMPDIR=/var/tmp third_party/build-debian.sh   # Debian 13 root image
TMPDIR=/var/tmp third_party/build-kodi.sh     # Kodi's armel root image
third_party/build-sgx.sh                      # GPU module, tests, libgbm
third_party/build-sgx-open.sh                 # optional: the open GPU driver, on trial (in podman: its header)
make -C src                                   # tools for LG's system
build/package-debian.sh                       # -> dist/netcast-debian.zip
```

## ncplus on LG's own system

The project started as native apps on LG's firmware: a launcher, Doom, RetroArch, a video player, a terminal,
a remote-control API with a Home Assistant integration, and more. See [docs/ncplus.md](docs/ncplus.md).

![Doom on an LG NetCast TV: from LG's home screen to Freedoom](docs/media/doom-on-lg-netcast.gif)

## Repository layout

| Path | |
|---|---|
| `src/mainline/` | the Debian system: kernel config, DTS, MT5398 drivers (`kernel/`) and patches, initramfs, Debian overlay, `fire.sh`, the example stick files (`stick/`) |
| `src/mainline/sgx/` | the GPU driver: patches to TI's DDK 1.9, the MT5398 system layer, EGL window system, tests |
| `src/mainline/sgx-open/` | the open GPU driver on trial: patches to powervr_sgx, its build image, `sgxopen.sh` |
| `src/kmod/` | modules for LG's 3.0.13 kernel: `nckexec` (warm boot), `xpadone` |
| `src/tools/` | tools for LG's system: `ncpreflight`, [`ncdebug`](#why-ncdebug-is-included), `ncrate`, `nckey`, `ncapi`, `ncnetkeep`, and reverse-engineering helpers |
| `src/libnc/`, `src/apps/`, `src/qml/`, `package/` | ncplus: the native runtime and apps for LG's system |
| `third_party/` | build scripts (pinned versions and checksums), patches, vendored headers |
| `build/` | package builders |
| `tools/` | host-side helpers (`tv.py`, `push.sh`, `pull.sh`, ...) and the test scripts |
| `custom_components/netcast_plus/` | the Home Assistant integration (tests in `tests/ha/`) |
| `docs/` | [`ncplus.md`](docs/ncplus.md), [`home-assistant.md`](docs/home-assistant.md), [`sgx544.md`](docs/sgx544.md) |
| `FINDINGS.md` | the technical notes |

## Safety

- Nothing here writes the TV's flash apart from the [autostart](#autostart). Kernels start from RAM, Debian
  lives in a file on the stick, and changes to LG's running system are lost at power-off. The other
  exceptions say so: `ncdebug set`/`toggle` write the settings EEPROM, and LG's service menu
  (`nckey instart`) saves what you change in it.
- A kernel that misbehaves can leave these TVs permanently unbootable. `fire.sh` runs `ncpreflight`
  (read-only) first and refuses on a TV that doesn't pass. Most retail sets don't: they are in RELEASE, and
  the check asks for [DEBUG](#what-debug-does). Don't bypass it. For help passing it, join #netcast on the
  openlgtv Discord.  Please DO NOT have your coding agent send messages to the community - keep communications on #netcast human to human.
- The firmware-specific tools check what they're talking to and refuse on other builds.

### What DEBUG does

When the TV starts, its boot loader checks the signatures of LG's software. If a check fails at the factory
setting, RELEASE, it burns a fuse inside the main chip before stopping. The fuse can't be restored, and from
then on a stricter check runs at every start, which can keep the TV from ever starting again. At DEBUG it
stops but **doesn't burn the fuse**.

The boot loader can't tell why a check failed: tampering, an owner experimenting with their own TV, or a
failing memory chip all look the same. In RELEASE each of these can end the life of working hardware.

DEBUG doesn't turn the checks off: a TV that fails one still stops until the cause is fixed, through the
service console on the serial port, which RELEASE locks (and which DEBUG opens to anyone with access to the
inside of the TV). It doesn't undo a fuse already burnt or repair a failing chip. A bad fast-start snapshot
stops a DEBUG TV until it is cleared from the serial console; RELEASE clears it by itself.

This comes from LG's published boot loader source and from reading the TV's boot loader. A failed check was
not provoked on a real TV.

### Why `ncdebug` is included

These TVs are more than ten years old, and their owners should be able to decide what runs on them. The
factory software runs Linux 3.0.13 (upstream fixes ended in 2013) and glibc 2.12 from 2010; LG's last kernel
build on the test TV is from May 2017. A failed check at boot shouldn't permanently damage a TV, whatever
caused it, and the hardware can stay useful with a maintained system.

[`ncdebug`](src/tools/ncdebug.c) reads the TV's debug level and changes it, from a root shell with no
soldering. It contains none of LG's software. `ncdebug status` is read-only. `set` and `toggle` are dry runs
without `--yes`; with it they write one byte of the settings EEPROM, which takes effect at the next power
cycle. It has been tried on one TV: on another model, stop if `status` or the dry run complains. Use it on a
TV you own, at your own risk.

## Credits

[Linux](https://kernel.org) (GPL-2.0) · [Debian](https://www.debian.org) · Imagination Technologies' PowerVR DDK 1.9 kernel module as released by [Texas Instruments](https://git.ti.com/cgit/graphics/omap5-sgx-ddk-linux/) (Dual MIT/GPL-2.0) ·
[Chocolate Doom](https://github.com/chocolate-doom/chocolate-doom) (GPL-2.0) ·
[Freedoom](https://freedoom.github.io) (BSD) ·
[OpenTyrian](https://github.com/opentyrian/opentyrian) (GPL-2.0, Tyrian 2.1 data is a freeware release by its author) ·
[RetroArch](https://www.retroarch.com) and libretro cores (GPL, except that Genesis Plus GX and Snes9x 2005 are non-commercial) · [240p Test Suite](https://github.com/ArtemioUrbina/240pTestSuite) (GPL-2.0) ·
[libsmb2](https://github.com/sahlberg/libsmb2) (LGPL-2.1) · [dr_libs](https://github.com/mackron/dr_libs) (public domain / MIT-0) ·
[LVGL](https://lvgl.io) (MIT) · [libvterm](https://www.leonerd.org.uk/code/libvterm/) (MIT) ·
[FreeRDP](https://www.freerdp.com) (Apache-2.0) · [Qt](https://www.qt.io) (LGPL-3.0) · DejaVu fonts ·
[SDL](https://libsdl.org) and SDL2_ttf (zlib) · [stb](https://github.com/nothings/stb) (public domain) · FreeType ·
[openlgtv / buildroot-nc4](https://github.com/openlgtv/buildroot-nc4) and the openlgtv community.

## License

ncplus's own code is under the [MIT License](LICENSE). Exceptions:

- The kernel modules in `src/kmod/` and the mainline drivers and patches in `src/mainline/` are
  [GPL-2.0](LICENSES/GPL-2.0.txt). The device tree is GPL-2.0 OR MIT.
- The GPU driver's files in `src/mainline/sgx/` are GPL-2.0 OR MIT, like the DDK they patch.
- The patches in `third_party/patches/` follow the license of the project they modify (zlib for SDL, LGPL for
  FFmpeg, GPL-2.0 for NetSurf, LGPL-3.0/GPL for Qt).
- The vendored stb, dr_libs and Khronos headers, and bundled third-party programs, keep their own licenses.
  The USB package lists them in `netcast/LICENSES/`.

LG firmware, libraries, keys and flash dumps are not included here or in the release packages.

Not affiliated with or endorsed by LG Electronics, MediaTek or Imagination Technologies. LG and NetCast are
names or trademarks of LG Electronics, used only to identify the TVs this works with. Other names belong to
their owners. Provided as is, without warranty of any kind. The authors take no responsibility for bricked or
damaged TVs. Use at your own risk.
