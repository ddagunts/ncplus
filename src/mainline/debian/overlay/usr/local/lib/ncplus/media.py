#!/usr/bin/python3
"""ncplus-media: the Media Center, a full-screen music and movie player for the TV's remote.

Run it as /usr/local/bin/ncplus-media: that wrapper turns the panel back on however this
program ends, and brings a running copy to the front over D-Bus without starting Python. One
copy runs, and stays: Exit hides it, and starting it again (desktop icon, the remote's Home key)
brings it back at once, on its top menu.

    ncplus-media               start, or show the running one
    ncplus-media --autostart   at an Xfce login (/etc/xdg/autostart): waits for rc.local's
                               settings and does nothing if rc.local said "media_center off"
    ncplus-media --session     the Media Center session (media-session): the same wait, then
                               xfwm4 for the windows, Home from any of them, and on Exit the
                               Xfce desktop in this X session; logging out of it comes back here

Settings: /run/ncplus-media.conf ($NCPLUS_MEDIA_CONF), written by the media_* helpers that
rc.local can call (/usr/local/lib/ncplus/rclocal-helpers.sh). One tab-separated setting per line:
    autostart  on|off
    folder     <name>  <path>                          (none: /mnt/share and /mnt)
    key        red|green|yellow|blue|guide|tv|favourites  <action>   (ACTIONS below; tv: Live TV)
    gpu        ddk|open                                  (Kodi's GPU stack; ddk by default)
The screen timer's and the visualizer's settings are kept in ~/.config/ncplus/media-state.

Playback is GStreamer's playbin, as in Parole: H.264 is decoded by mt5398-vdec and shown full
screen on the video plane by netcastsink (the kernel turns the desktop off meanwhile, so
nothing of this window shows over a movie); music goes to PipeWire.

Live TV: the channels ncplus-tvscan (tvscan.py) found, played by playbin as dvb://<name>
(dvbbasebin, which reads the same channel list); MPEG-2 is decoded by mt5398-vdec too.

Kodi: the top menu's Kodi entry starts it (ncplus-kodi, through sudo: Debian's armel Kodi
in its own root, kodi.img on the stick, drawn by the SGX544 on vt8; video files go to
kodi-video.py, the hardware decoder and the video plane) and hides us; when it ends (its power
menu's Exit) we come back. The entry shows when the stick has kodi.img and the GPU's files:
with the DDK 1.9 stack, the default, pvr/libgbm.so.1 and pvr/lib (fire.sh); with the open one
(rc.local's "gpu_driver open", on trial), sgx-open/ (powervr_sgx and Mesa). Kodi has the
remote meanwhile, Home included.

HDMI n: mt5398-vplane shows the input on the video plane itself (its sysfs "hdmi", writable by
group video through a udev rule), the desktop off; Back leaves. No sound from HDMI yet.

Keys are matched by X key code (evdev code + 8), the remote's keymap being lg-micom-ir.c.
On the Xfce desktop the panel's volume plugin grabs the media keys (Play, ...) and sends them
to MPRIS players, so the player is also on D-Bus as org.mpris.MediaPlayer2.ncplus_media; in
the Media Center session, without the panel, they come to our window. The panel's plugin is
also what turns the volume keys into the speakers' volume: in our session we take them for
the whole screen instead (Session, Volume: wpctl, in steps of VOLUME_STEP).
"""
import colorsys
import ctypes
import fcntl
import hashlib
import math
import urllib.parse
import os
import random
import re
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
import warnings

import cairo
import gi
gi.require_version('Gdk', '3.0')
gi.require_version('Gtk', '3.0')
gi.require_version('Gst', '1.0')
gi.require_version('GstVideo', '1.0')
gi.require_version('GdkPixbuf', '2.0')
from gi.repository import Gdk, GdkPixbuf, Gio, GLib, GObject, Gst, GstVideo, Gtk, Pango  # noqa: E402
try:
	gi.require_version('GdkX11', '3.0')
	from gi.repository import GdkX11  # noqa: E402,F401	(Gdk.Window.get_xid)
except (ValueError, ImportError):
	GdkX11 = None
try:
	gi.require_version('GstTag', '1.0')
	from gi.repository import GstTag  # noqa: E402	(language names of audio tracks)
except (ValueError, ImportError):
	GstTag = None
try:
	gi.require_version('Keybinder', '3.0')
	from gi.repository import Keybinder  # noqa: E402	(Home from any window, in our session)
except (ValueError, ImportError):
	Keybinder = None

CONF = os.environ.get('NCPLUS_MEDIA_CONF', '/run/ncplus-media.conf')
RCLOCAL = '/mnt/stick/rc.local'
APP_ID = 'org.ncplus.Media'
DPMS_FLAG = os.path.join(os.environ.get('XDG_RUNTIME_DIR', '/tmp'), 'ncplus-media.dpms')
STATE = os.path.join(os.environ.get('XDG_CONFIG_HOME') or os.path.expanduser('~/.config'),
		     'ncplus', 'media-state')
SCREEN_TIMES = [0, 5, 10, 15, 30]	# screen timer choices, minutes without a key (0: off)
PEEK = 30			# a dark screen lights for this many seconds when the song changes
CACHE = os.path.join(os.environ.get('XDG_CACHE_HOME') or os.path.expanduser('~/.cache'), 'ncplus')
LOG = os.path.join(CACHE, 'media.log')
ART_DIR = os.path.join(CACHE, 'art')	# album art at ART px, so a share's 3000 px JPEG is read once
ART_KEEP = 400			# pictures kept there, the most recently used
LISTINGS_KEPT = 32		# folders whose listing is kept, so Back shows the folder at once
TERMINAL = ['xfce4-terminal', '--maximize', '--font=DejaVu Sans Mono 16']	# read from the sofa
KODI = ['sudo', '-n', '/usr/local/sbin/ncplus-kodi']
KODI_NEEDS = {	# by GPU stack (rc.local's gpu_driver)
	'ddk': ['/mnt/stick/netcast/mainline/kodi.img', '/mnt/stick/netcast/mainline/pvr/libgbm.so.1',
		'/mnt/stick/netcast/mainline/pvr/lib/libsrv_um.so'],	# LG's GPU libraries (fire.sh)
	'open': ['/mnt/stick/netcast/mainline/kodi.img', '/mnt/stick/netcast/mainline/sgx-open/sgxopen.sh',
		 '/mnt/stick/netcast/mainline/sgx-open/powervr_sgx.ko',
		 '/mnt/stick/netcast/mainline/sgx-open/armel/libgbm.so.1'],
}
VOLUME_STEP = 5			# % a volume key moves, as the panel's volume plugin does
ART = 440			# album art, pixels square
IMAGE_EXT = {'jpg', 'jpeg', 'png', 'webp', 'bmp', 'gif'}
ART_NAMES = ('cover', 'folder', 'front', 'albumart', 'album')	# preferred, in this order
SPECTRUM_BANDS = 256		# the spectrum element's bands, grouped into VIZ_BARS
VIZ_INTERVAL = 50		# ms between spectrum updates
VIZ_SHARE = 0.5			# of the main thread the visualizers' drawing may take: the rest
				# is for the keys (each frame waits until its cost has passed again)
VIZ_STYLES = [('bars', 'Bars'), ('scope', 'Scope'), ('mirror', 'Mirror'), ('fire', 'Fire')]
VIZ_CHOICES = [v for v, _ in VIZ_STYLES] + ['cycle', 'off']	# what Yellow steps through
VIZ_NAMES = dict(VIZ_STYLES, cycle='Cycle', off='Off')
VIZ_CYCLE = 20			# s of each style in Cycle
FULL_PATTERNS = [('vortex', 'Vortex'), ('stars', 'Starfield'), ('kaleido', 'Kaleidoscope'),
		 ('lava', 'Lava lamp'), ('rings', 'Pulse'), ('tunnel', 'Tunnel')]
FULL_CHOICES = [p for p, _ in FULL_PATTERNS] + ['cycle']	# what Yellow steps through there
FULL_NAMES = dict(FULL_PATTERNS, cycle='Cycle')
FULL_CYCLE = 30			# s of each full-screen pattern in Cycle
FULL_W, FULL_H = 480, 270	# the full-screen visuals' own size: X scales it to the screen
SCOPE_FRAMES = 576		# samples across the scope (13 ms at 44.1 kHz), every other drawn
NO_PICTURE_AFTER = 8		# s of movie with no frame shown: say why and stop
TVSCAN = os.environ.get('NCPLUS_TVSCAN', '/usr/local/lib/ncplus/tvscan.py')
DVB_ADAPTER = '/dev/dvb/adapter0'
VPLANE_SYSFS = '/sys/bus/platform/drivers/mt5398-vplane'	# its device's hdmi, hdmi_ports, desktop
FRONTEND = '/dev/dvb/adapter0/frontend0'
TV_CHANNELS = os.path.join(os.environ.get('XDG_CONFIG_HOME') or os.path.expanduser('~/.config'),
			   'gstreamer-1.0', 'dvb-channels.conf')	# tvscan.py's list, dvbbasebin's file
EXIT_REMOTE = 3		# a second copy handed over to the running one: the wrapper leaves things be

AUDIO_EXT = {'mp3', 'flac', 'ogg', 'oga', 'opus', 'm4a', 'm4b', 'aac', 'wav', 'wma', 'ape', 'mka',
	     'aiff', 'aif', 'alac', 'mpc', 'wv', 'mp2', 'ac3', 'dts', 'dsf', 'dff', 'tta', 'spx', 'au'}
VIDEO_EXT = {'mp4', 'm4v', 'mkv', 'avi', 'mov', 'ts', 'm2ts', 'mts', 'webm', 'wmv', 'mpg',
	     'mpeg', 'flv', '3gp', 'vob', 'ogv', 'divx', 'xvid', 'asf', 'f4v', 'ogm', 'rm', 'rmvb'}

# X key codes (evdev + 8) of the remote's keys, and of a PC keyboard's same keys
KEYCODES = {
	111: 'up', 116: 'down', 113: 'left', 114: 'right',
	36: 'ok', 104: 'ok',			# Return, KP_Enter
	9: 'back', 22: 'back',			# Esc (remote: Back), BackSpace
	182: 'exit',				# KEY_EXIT
	180: 'home',				# KEY_HOMEPAGE (Home / Smart)
	215: 'play', 172: 'playpause', 65: 'playpause',	# KEY_PLAY, KEY_PLAYPAUSE, space
	127: 'pause', 136: 'stop',		# KEY_PAUSE (Pause), KEY_STOP (Cancel)
	176: 'rew', 216: 'ff',			# KEY_REWIND, KEY_FASTFORWARD
	173: 'prev', 171: 'next',		# KEY_PREVIOUSSONG, KEY_NEXTSONG (keyboards)
	112: 'pgup', 117: 'pgdn',		# CH+ / CH-
	121: 'mute', 122: 'voldown', 123: 'volup',	# KEY_MUTE, KEY_VOLUMEDOWN, KEY_VOLUMEUP
	67: 'red', 68: 'green', 69: 'yellow', 70: 'blue',	# F1-F4
	191: 'info', 192: 'guide', 193: 'tv', 194: 'favourites',	# F13-F16
}
COLOURS = [('red', '#e5534b'), ('green', '#57ab5a'), ('yellow', '#e0b03a'), ('blue', '#4a8fe7')]
BINDABLE = [c for c, _ in COLOURS] + ['guide', 'tv', 'favourites']
DEFAULT_KEYS = {'red': 'backlight', 'green': 'screentimer', 'yellow': 'visualizer', 'blue': 'exit',
		'tv': 'livetv'}

# action name -> button label; what each does is MediaCenter.act_<name>
ACTIONS = {
	'backlight': 'Screen off',
	'screentimer': 'Screen timer',	# off, 5, 10, 15, 30 min: the button shows which
	'visualizer': 'Visualizer',	# VIZ_CHOICES: the button shows which
	'exit': 'Exit to desktop',
	'home': 'Top menu',
	'livetv': 'Live TV',
	'playpause': 'Play / Pause',
	'none': None,
}

CSS = b"""
window, .page { background-color: #0d1117; color: #e6edf3; }
window.visual { background-color: transparent; }
scrolledwindow, viewport { background-color: transparent; border: none; }
* { font-family: "DejaVu Sans"; }
.header { padding: 36px 72px 12px 72px; }
.title { font-size: 40px; font-weight: bold; }
.clock { font-size: 34px; color: #9aa4ae; }
.where { font-size: 26px; color: #9aa4ae; padding: 0 72px 16px 72px; }
list { background-color: transparent; }
list row { padding: 12px 28px; margin: 3px 56px; border-radius: 14px; font-size: 34px;
	   color: #e6edf3; background-color: transparent; outline-width: 0; }
list row:focus, list row:selected:focus { background-color: #2f81f7; color: #ffffff; }
list row:selected { background-color: #1f2a37; }
.icon { min-width: 64px; color: #9aa4ae; }
list row:focus .icon, list row:focus .dim { color: #ffffff; }
.dim { color: #8b949e; font-size: 26px; }
.other { color: #8b949e; }
list row:focus .other { color: #ffffff; }
.empty { font-size: 30px; color: #8b949e; padding: 40px 72px; }
.np-title { font-size: 54px; font-weight: bold; }
.np-artist { font-size: 40px; color: #c9d1d9; }
.np-album { font-size: 32px; color: #9aa4ae; }
.np-time { font-size: 32px; color: #c9d1d9; }
.np-state { font-size: 32px; color: #e0b03a; font-weight: bold; }
.np-detail { font-size: 22px; color: #8b949e; }
.mv-status { font-size: 28px; color: #9aa4ae; padding: 8px 0; }
.details { background-color: #0d1117; }
.sig { font-size: 36px; color: #e6edf3; }
.hint { font-size: 26px; color: #8b949e; }
progressbar trough { min-height: 14px; border-radius: 7px; background-color: #30363d; border: none; }
progressbar progress { min-height: 14px; border-radius: 7px; background-color: #2f81f7; border: none; }
.bar { padding: 16px 72px 36px 72px; }
.bar button { font-size: 28px; padding: 10px 28px; border-radius: 14px; color: #e6edf3;
	      background-image: none; background-color: #1f2a37; border: 2px solid #30363d;
	      box-shadow: none; text-shadow: none; outline-width: 0; }
.bar button:focus { background-color: #2f81f7; border-color: #ffffff; color: #ffffff; }
.dialog-q { font-size: 48px; font-weight: bold; }
.dialog button { font-size: 36px; padding: 16px 56px; border-radius: 14px; color: #e6edf3;
		 background-image: none; background-color: #1f2a37; border: 2px solid #30363d;
		 box-shadow: none; text-shadow: none; outline-width: 0; }
.dialog button:focus { background-color: #2f81f7; border-color: #ffffff; color: #ffffff; }
.toast { font-size: 30px; background-color: rgba(30, 36, 44, 0.95); color: #ffffff;
	 padding: 18px 36px; border-radius: 14px; margin-bottom: 140px; }
"""


def log(*a):
	print('ncplus-media:', *a, file=sys.stderr, flush=True)
	try:
		os.makedirs(os.path.dirname(LOG), exist_ok=True)
		with open(LOG, 'a', encoding='utf-8', errors='replace') as f:
			print(time.strftime('%Y-%m-%d %H:%M:%S'), *a, file=f)
	except OSError:
		pass


def start_log():
	"""A fresh ~/.cache/ncplus/media.log when the old one has grown."""
	try:
		os.makedirs(os.path.dirname(LOG), exist_ok=True)
		if os.path.getsize(LOG) > 512 * 1024:
			os.replace(LOG, LOG + '.old')
	except OSError:
		pass


def gst_iter(it):
	"""The objects of a Gst.Iterator."""
	out = []
	while it is not None:
		res, val = it.next()
		if res == Gst.IteratorResult.OK:
			out.append(val.get_value() if isinstance(val, GObject.Value) else val)
		elif res == Gst.IteratorResult.RESYNC:
			it.resync()
			out = []
		else:
			break
	return out


def folder_art(folder):
	"""The picture file of an album's folder: cover.jpg, folder.jpg, ... or any picture in it."""
	try:
		names = [n for n in os.listdir(folder) if not n.startswith('.') and
			 n.rsplit('.', 1)[-1].lower() in IMAGE_EXT and '.' in n]
	except OSError:
		return None
	if not names:
		return None

	def rank(n):
		stem = n.rsplit('.', 1)[0].casefold()
		for i, want in enumerate(ART_NAMES):
			if stem == want or stem.startswith(want):
				return (i, natural_key(n))
		if 'cover' in stem or 'front' in stem:
			return (len(ART_NAMES), natural_key(n))
		return (len(ART_NAMES) + 1, natural_key(n))
	return os.path.join(folder, min(names, key=rank))


def pixbuf_from_file(path, size=ART):
	try:
		return GdkPixbuf.Pixbuf.new_from_file_at_scale(path, size, size, True)
	except GLib.Error as e:
		log('album art %s: %s' % (ui(path), e.message))
		return None


def art_for(folder):
	"""The album art of a folder, at ART px; in a thread (it reads the share). A picture once
	scaled is kept in ART_DIR, by its path, size and time, so the next time reads ~40 KB of
	the stick rather than the share's original (often a few MB)."""
	f = folder_art(folder)
	if not f:
		return None
	try:
		st = os.stat(f)
	except OSError:
		return None
	key = hashlib.sha1(os.fsencode(f) + b'\0%d\0%d' % (st.st_size, st.st_mtime_ns)).hexdigest()
	kept = os.path.join(ART_DIR, key)	# JPEG, or PNG for a picture with transparency
	if os.path.exists(kept):
		try:
			pb = GdkPixbuf.Pixbuf.new_from_file(kept)
			os.utime(kept)		# recently used: pruned last
			return pb
		except (GLib.Error, OSError):
			pass
	pb = pixbuf_from_file(f)
	if pb:
		try:
			os.makedirs(ART_DIR, exist_ok=True)
			tmp = '%s.%d.tmp' % (kept, threading.get_ident())
			if pb.get_has_alpha():
				pb.savev(tmp, 'png', ['compression'], ['1'])
			else:
				pb.savev(tmp, 'jpeg', ['quality'], ['92'])
			os.replace(tmp, kept)
		except (GLib.Error, OSError) as e:
			log('album art cache:', e)
	return pb


def prune_art():
	"""ART_DIR down to its ART_KEEP most recently used pictures (in a thread, at start)."""
	try:
		with os.scandir(ART_DIR) as it:
			files = [(e.stat().st_mtime, e.path) for e in it if e.is_file()]
	except OSError:
		return
	files.sort(reverse=True)
	for _, path in files[ART_KEEP:]:
		try:
			os.unlink(path)
		except OSError:
			pass


def pixbuf_from_sample(sample, size=ART):
	"""A picture in the file's tags (GStreamer image sample)."""
	try:
		buf = sample.get_buffer()
		data = buf.extract_dup(0, buf.get_size())
		loader = GdkPixbuf.PixbufLoader()

		def prepared(ld, w, h):
			k = min(1.0, size / max(w, h, 1))
			ld.set_size(max(1, int(w * k)), max(1, int(h * k)))
		loader.connect('size-prepared', prepared)
		loader.write(data)
		loader.close()
		return loader.get_pixbuf()
	except (GLib.Error, TypeError, AttributeError) as e:
		log('album art in tags:', e)
		return None


def rounded(cr, x, y, w, h, r):
	cr.new_sub_path()
	cr.arc(x + w - r, y + r, r, -1.5708, 0)
	cr.arc(x + w - r, y + h - r, r, 0, 1.5708)
	cr.arc(x + r, y + h - r, r, 1.5708, 3.1416)
	cr.arc(x + r, y + r, r, 3.1416, 4.7124)
	cr.close_path()


class ArtView(Gtk.DrawingArea):
	"""The album's picture, or a placeholder."""

	def __init__(self):
		super().__init__()
		self.pixbuf = None
		self.set_size_request(ART, ART)
		self.connect('draw', self.on_draw)

	def set(self, pixbuf):
		self.pixbuf = pixbuf
		self.queue_draw()

	def on_draw(self, w, cr):
		a = self.get_allocation()
		side = min(a.width, a.height)
		x, y = (a.width - side) / 2, (a.height - side) / 2
		rounded(cr, x, y, side, side, 24)
		cr.clip()
		pb = self.pixbuf
		if pb:
			k = max(side / pb.get_width(), side / pb.get_height())	# fill the square
			cr.translate(x + (side - pb.get_width() * k) / 2, y + (side - pb.get_height() * k) / 2)
			cr.scale(k, k)
			Gdk.cairo_set_source_pixbuf(cr, pb, 0, 0)
			cr.paint()
			return False
		cr.set_source_rgb(0.12, 0.16, 0.22)
		cr.paint()
		cr.set_source_rgba(0.6, 0.7, 0.8, 0.35)
		cr.select_font_face('DejaVu Sans')
		cr.set_font_size(side * 0.45)
		ext = cr.text_extents('♫')
		cr.move_to(x + (side - ext.width) / 2 - ext.x_bearing, y + (side - ext.height) / 2 - ext.y_bearing)
		cr.show_text('♫')
		return False


class Budgeted:
	"""A drawing that takes at most VIZ_SHARE of the main thread, whatever the CPU makes of
	it: after a frame that took t, the next waits until t / VIZ_SHARE since that one began.
	Sound that comes meanwhile only moves the levels; the keys get the time between."""
	next_frame = 0.0

	def request_draw(self):
		if time.perf_counter() >= self.next_frame:
			self.queue_draw()

	def spent(self, t0):
		self.next_frame = t0 + (time.perf_counter() - t0) / VIZ_SHARE


def log_edges(n, lo=1, hi=SPECTRUM_BANDS * 0.8):
	"""n log-spaced groups of the spectrum's bands (~ 86 Hz .. 17 kHz at 44.1 kHz), at least
	one band each."""
	edges = []
	for i in range(n + 1):
		e = int(round(lo * (hi / lo) ** (i / n)))
		edges.append(max(e, edges[-1] + 1) if edges else e)
	return edges


def fire_palette(n=64):
	"""The page's background, then dark red, orange, yellow and white."""
	stops = [(0.0, (0.05, 0.07, 0.09)), (0.25, (0.45, 0.02, 0.02)), (0.5, (0.9, 0.25, 0.02)),
		 (0.75, (1.0, 0.75, 0.1)), (1.0, (1.0, 1.0, 0.9))]
	pal = []
	for i in range(n):
		t = i / (n - 1)
		for (t0, c0), (t1, c1) in zip(stops, stops[1:]):
			if t <= t1:
				f = (t - t0) / (t1 - t0)
				pal.append(tuple(a + (b - a) * f for a, b in zip(c0, c1)))
				break
	return pal


class Visualizer(Budgeted, Gtk.DrawingArea):
	"""Music visualizers in the WinAmp manner, from GStreamer's spectrum element
	(SPECTRUM_BANDS linear bands, grouped log-spaced) and the sound itself (set_wave):
	    bars    rainbow spectrum bars with falling peaks, bass on the left
	    scope   an oscilloscope: the waveform as a glowing line in shifting colours
	    mirror  bars from the middle out, bass in the centre, mirrored up and down
	    fire    a spectrogram scrolling to the left, bass at the bottom, in flame colours
	Cycle (VIZ_CYCLE s each) is set_style(..., cycle=True)."""

	BARS = {'bars': 16, 'mirror': 20, 'fire': 50, 'scope': 0}
	FIRE_COL = 4			# px of the fire per update: ~ 20 s across the screen

	def __init__(self):
		super().__init__()
		self.style = 'bars'
		self.cycle = False
		self.cycle_at = 0
		self.edges = {s: log_edges(n) for s, n in self.BARS.items() if n}
		self.colours = []	# bars: (bottom, top) colour of each, red (bass) to violet (treble)
		for i in range(self.BARS['bars']):
			hue = 0.83 * i / (self.BARS['bars'] - 1)
			self.colours.append((colorsys.hsv_to_rgb(hue, 0.95, 0.9),
					     colorsys.hsv_to_rgb((hue + 0.07) % 1, 0.55, 1.0)))
		self.palette = fire_palette()
		self.fire = None	# the fire's ring: an image as wide as the area
		self.fire_x = 0		# where its next column goes
		self.wave = None
		self.clear()
		self.connect('draw', self.on_draw)

	def set_style(self, style, cycle=False):
		self.cycle = cycle
		self.cycle_at = time.monotonic() + VIZ_CYCLE
		if style != self.style:
			self.style = style
			self.clear()

	def clear(self):
		n = self.BARS[self.style]
		self.levels = [0.0] * n
		self.peaks = [0.0] * n
		self.wave = None
		self.fire = None
		self.queue_draw()

	def feed(self, mags):
		if len(mags) < SPECTRUM_BANDS:
			return
		if self.cycle and time.monotonic() >= self.cycle_at:
			i = [s for s, _ in VIZ_STYLES].index(self.style)
			self.set_style(VIZ_STYLES[(i + 1) % len(VIZ_STYLES)][0], cycle=True)
		edges = self.edges.get(self.style)
		if edges:
			fall = 0.6 if self.style == 'fire' else 0.75
			for i in range(len(self.levels)):
				v = min(1.0, max(0.0, (max(mags[edges[i]:edges[i + 1]]) + 72) / 62))
				self.levels[i] = max(v, self.levels[i] * fall)
				self.peaks[i] = max(self.levels[i], self.peaks[i] - 0.02)
			if self.style == 'fire':
				self.fire_column()
		self.request_draw()

	def set_wave(self, wave):
		"""Samples of the sound playing now, -1 .. 1."""
		if self.style == 'scope':
			self.wave = wave

	def on_draw(self, w, cr):
		t0 = time.perf_counter()
		a = self.get_allocation()
		getattr(self, 'draw_' + self.style)(cr, a.width, a.height, time.monotonic())
		self.spent(t0)
		return False

	def draw_bars(self, cr, w, h, now):
		gap = 18
		bw = (w - gap * (len(self.levels) - 1)) / len(self.levels)
		top = h - 10
		for i, (v, pk) in enumerate(zip(self.levels, self.peaks)):
			x = i * (bw + gap)
			lo, hi = self.colours[i]
			bh = max(6.0, v * top)
			rounded(cr, x, h - bh, bw, bh, min(8, bw / 2))
			# the bar's colour, lighter towards the top of the area (so a loud bar ends brighter)
			g = cairo.LinearGradient(0, h, 0, h - top)
			g.add_color_stop_rgb(0, *lo)
			g.add_color_stop_rgb(1, *hi)
			cr.set_source(g)
			cr.fill()
			if pk > 0.02:
				cr.rectangle(x, h - pk * top - 8, bw, 5)
				cr.set_source_rgb(*hi)
				cr.fill()

	def draw_mirror(self, cr, w, h, now):
		n = len(self.levels)
		gap = 10
		bw = (w - gap * (2 * n - 1)) / (2 * n)
		mid = h / 2
		shift = now * 0.04		# the colours turn slowly
		for i, v in enumerate(self.levels):
			bh = max(4.0, v * (h - 4))
			r, g, b = colorsys.hsv_to_rgb((shift + i / (2 * n)) % 1, 0.85, 0.6 + 0.4 * v)
			cr.set_source_rgb(r, g, b)
			for x in (w / 2 + gap / 2 + i * (bw + gap), w / 2 - gap / 2 - bw - i * (bw + gap)):
				rounded(cr, x, mid - bh / 2, bw, bh, min(6, bw / 2, bh / 2))
				cr.fill()

	def draw_scope(self, cr, w, h, now):
		mid = h / 2
		wave = self.wave or [0.0, 0.0]
		step = w / (len(wave) - 1)
		amp = (mid - 3) * 1.4
		cr.move_to(0, mid - max(-mid, min(mid, wave[0] * amp)))
		for i in range(1, len(wave)):
			cr.line_to(i * step, mid - max(-mid, min(mid, wave[i] * amp)))
		hues = [colorsys.hsv_to_rgb((now * 0.08 + k / 6) % 1, 0.8, 1.0) for k in range(7)]
		glow = cairo.LinearGradient(0, 0, w, 0)	# a rainbow across, turning
		line = cairo.LinearGradient(0, 0, w, 0)
		for k, c in enumerate(hues):
			glow.add_color_stop_rgba(k / 6, *c, 0.25)
			line.add_color_stop_rgb(k / 6, *c)
		cr.set_line_join(cairo.LINE_JOIN_ROUND)
		cr.set_antialias(cairo.ANTIALIAS_FAST)	# half the time of the default, looks the same
		cr.set_source(glow)
		cr.set_line_width(9)
		cr.stroke_preserve()
		cr.set_source(line)
		cr.set_line_width(3)
		cr.stroke()

	def fire_column(self):
		a = self.get_allocation()
		if a.width < 10 or a.height < 10:
			return
		if self.fire is None or self.fire.get_width() != a.width or self.fire.get_height() != a.height:
			self.fire = cairo.ImageSurface(cairo.FORMAT_RGB24, a.width, a.height)
			cr = cairo.Context(self.fire)
			cr.set_source_rgb(*self.palette[0])
			cr.paint()
			self.fire_x = 0
		cr = cairo.Context(self.fire)
		n = len(self.levels)
		bh = a.height / n
		top = len(self.palette) - 1
		for j, v in enumerate(self.levels):
			cr.set_source_rgb(*self.palette[int(v * top)])
			cr.rectangle(self.fire_x, a.height - (j + 1) * bh, self.FIRE_COL, bh + 1)
			cr.fill()
		self.fire_x += self.FIRE_COL
		if self.fire_x + self.FIRE_COL > a.width:
			self.fire_x = 0

	def draw_fire(self, cr, w, h, now):
		if self.fire is None:
			return
		# the ring: what is right of the next column is older, shown first
		p = self.fire_x
		cr.set_source_surface(self.fire, w - p, 0)
		cr.paint()
		cr.set_source_surface(self.fire, -p, 0)
		cr.rectangle(0, 0, w - p, h)
		cr.fill()


class FullViz(Budgeted, Gtk.DrawingArea):
	"""The full-screen visuals, in the manner of WinAmp's AVS and MilkDrop: each frame is drawn
	at FULL_W x FULL_H, on top of the last frame zoomed, turned and faded a little (the trails
	and tunnels come from that), and X scales it up to the screen. feed() takes the sound and
	asks for a draw: the frame is made there, one per screen update however many came between
	(the TV can't always keep up with VIZ_INTERVAL), and moves by the time gone since the last
	one, so the motion keeps its pace. The scope's samples come with set_wave."""

	def __init__(self):
		super().__init__()
		self.front = cairo.ImageSurface(cairo.FORMAT_RGB24, FULL_W, FULL_H)
		self.back = cairo.ImageSurface(cairo.FORMAT_RGB24, FULL_W, FULL_H)
		self.pattern = FULL_PATTERNS[0][0]
		self.cycle = False
		self.cycle_at = 0
		self.edges = log_edges(32)
		self.levels = [0.0] * 32
		self.bass = self.mid = self.treble = 0.0
		self.bass_avg = 0.0
		self.beat_at = 0.0
		self.beat = False
		self.wave = None
		self.t = 0.0			# s of frames drawn: the patterns' own clock
		self.fresh = False		# sound came since the last frame: make a new one
		self.drawn_at = 0.0		# when the last frame was made
		self.f = 1.0			# this frame's time, in VIZ_INTERVALs: how far things move
		self.stars = []
		self.rings = []
		self.name = ''			# the pattern's name, shown for a moment
		self.name_until = 0
		self.song = ('', '')		# title and artist, shown for a moment
		self.song_until = 0
		self.connect('draw', self.on_draw)

	def set_pattern(self, pattern, cycle=False):
		self.cycle = cycle
		self.cycle_at = time.monotonic() + FULL_CYCLE
		self.pattern = pattern
		self.name = FULL_NAMES[pattern] + ('   (Cycle)' if cycle else '')
		self.name_until = time.monotonic() + 3
		self.stars = []
		self.rings = []

	def step(self, d):
		names = [p for p, _ in FULL_PATTERNS]
		self.set_pattern(names[(names.index(self.pattern) + d) % len(names)], self.cycle)

	def announce(self, title, artist):
		self.song = (title, artist)
		self.song_until = time.monotonic() + 5

	def set_wave(self, wave):
		self.wave = wave

	def feed(self, mags):
		if len(mags) < SPECTRUM_BANDS:
			return
		now = time.monotonic()
		if self.cycle and now >= self.cycle_at:
			self.step(1)
		e = self.edges
		lv = self.levels
		for i in range(32):
			v = min(1.0, max(0.0, (max(mags[e[i]:e[i + 1]]) + 70) / 60))
			lv[i] = max(v, lv[i] * 0.7)
		self.bass = sum(lv[0:4]) / 4
		self.mid = sum(lv[8:18]) / 10
		self.treble = sum(lv[20:32]) / 12
		# a beat: the energy below ~260 Hz well above its average of the last second or so
		energy = sum(10 ** (m / 10) for m in mags[0:3])
		if energy > 1.6 * self.bass_avg and energy > 1e-5 and now - self.beat_at > 0.25:
			self.beat_at = now
			self.beat = True	# until a frame shows it
		self.bass_avg = self.bass_avg * 0.92 + energy * 0.08
		self.fresh = True
		self.request_draw()

	def clear(self):
		for s in (self.front, self.back):
			cr = cairo.Context(s)
			cr.set_source_rgb(0, 0, 0)
			cr.paint()
		self.levels = [0.0] * 32
		self.wave = None
		self.fresh = False
		self.drawn_at = 0.0
		self.queue_draw()

	def frame(self, f):
		"""The next frame, f VIZ_INTERVALs after the last."""
		W, H = FULL_W, FULL_H
		self.f = f
		zoom, turn, keep = getattr(self, 'move_' + self.pattern)()
		zoom, turn, keep = zoom ** f, turn * f, keep ** f
		if zoom == 1 and turn == 0:	# the last frame stays where it is: fade it in place
			cr = cairo.Context(self.front)
		else:				# a copy (what it doesn't cover is black), then the fade
			cr = cairo.Context(self.back)
			cr.save()
			cr.translate(W / 2, H / 2)
			cr.rotate(turn)
			cr.scale(zoom, zoom)
			cr.translate(-W / 2, -H / 2)
			cr.set_source_surface(self.front, 0, 0)
			cr.get_source().set_filter(cairo.FILTER_BILINEAR)
			cr.set_operator(cairo.OPERATOR_SOURCE)
			cr.paint()
			cr.restore()
			self.front, self.back = self.back, self.front
		cr.set_source_rgba(0, 0, 0, 1 - keep)
		cr.paint()
		getattr(self, 'draw_' + self.pattern)(cr, W, H)
		self.beat = False

	def hue(self, offset=0.0, s=0.85, v=1.0):
		return colorsys.hsv_to_rgb((self.t * 0.05 + offset) % 1, s, v)

	def wave_or_levels(self, n):
		"""n values -1..1: the scope's samples, or (without them) the spectrum, mirrored."""
		w = self.wave
		if w and len(w) >= n:
			k = len(w) / n
			return [max(-1.0, min(1.0, w[int(i * k)] * 1.6)) for i in range(n)]
		lv = self.levels
		return [lv[int(abs(i - n / 2) / (n / 2) * 31)] * (1 if i % 2 else -1) for i in range(n)]

	# ---- the patterns: move_<name>() -> (zoom, turn, how much of the last frame stays),
	#      draw_<name>(cr, W, H) on top of it

	def move_vortex(self):
		return 1.03 + 0.05 * self.bass, 0.012 + 0.04 * self.mid, 0.94

	def draw_vortex(self, cr, W, H):
		"""A ring that is the waveform, spiralling out."""
		w = self.wave_or_levels(96)
		r0 = 28 + 40 * self.bass
		for i, v in enumerate(w + w[:1]):
			a = i / 96 * 2 * math.pi
			r = r0 + v * 26
			(cr.line_to if i else cr.move_to)(W / 2 + r * math.cos(a), H / 2 + r * math.sin(a))
		cr.set_source_rgb(*self.hue())
		cr.set_line_width(2 + 3 * self.beat)
		cr.stroke()

	def move_stars(self):
		return 1.0, 0.0, 0.7

	def draw_stars(self, cr, W, H):
		"""Flying through stars, faster with the bass."""
		speed = (0.012 + 0.07 * self.bass + 0.05 * self.beat) * self.f
		while len(self.stars) < 160:
			self.stars.append([random.uniform(-1, 1), random.uniform(-1, 1), random.uniform(0.2, 1.0)])
		cx, cy, k = W / 2, H / 2, W * 0.3
		near, far = [], []
		for s in self.stars:
			x, y, z = s
			z2 = z - speed
			if z2 <= 0.02:
				s[:] = [random.uniform(-1, 1), random.uniform(-1, 1), 1.0]
				continue
			s[2] = z2
			a = (cx + x / z * k, cy + y / z * k, cx + x / z2 * k, cy + y / z2 * k)
			if not (0 <= a[2] < W and 0 <= a[3] < H):
				s[:] = [random.uniform(-1, 1), random.uniform(-1, 1), 1.0]
				continue
			(near if z2 < 0.4 else far).append(a)
		for group, width, light in ((far, 1.0, 0.55), (near, 2.0, 1.0)):
			for x0, y0, x1, y1 in group:
				cr.move_to(x0, y0)
				cr.line_to(x1, y1)
			r, g, b = self.hue(0.5, s=0.35 * self.treble + 0.1, v=light)
			cr.set_source_rgb(r, g, b)
			cr.set_line_width(width)
			cr.stroke()

	def move_kaleido(self):
		return 0.97, 0.02 + 0.03 * self.bass, 0.9

	def draw_kaleido(self, cr, W, H):
		"""The spectrum as spikes in six mirrored slices, flowing inwards."""
		cr.save()
		cr.translate(W / 2, H / 2)
		cr.set_line_width(3)
		cr.set_line_cap(cairo.LINE_CAP_ROUND)
		for seg in range(6):
			cr.save()
			cr.rotate(seg * math.pi / 3)
			if seg % 2:
				cr.scale(1, -1)
			for i in range(0, 32, 2):
				v = self.levels[i]
				if v < 0.05:
					continue
				a = (i / 32) * math.pi / 3
				r0, r1 = 30 + 60 * self.levels[i + 1], 40 + v * 110
				cr.move_to(r0 * math.cos(a), r0 * math.sin(a))
				cr.line_to(r1 * math.cos(a), r1 * math.sin(a))
				cr.set_source_rgb(*self.hue(i / 40))
				cr.stroke()
			cr.restore()
		cr.restore()

	def move_lava(self):
		return 1.01, 0.0, 0.85

	def draw_lava(self, cr, W, H):
		"""Glowing blobs drifting about, swelling with their part of the sound."""
		cr.set_operator(cairo.OPERATOR_ADD)
		t = self.t
		for i in range(5):
			x = W / 2 + math.sin(t * (0.31 + 0.07 * i) + i * 1.3) * W * 0.38
			y = H / 2 + math.cos(t * (0.23 + 0.05 * i) + i * 2.1) * H * 0.38
			v = sum(self.levels[i * 6:i * 6 + 6]) / 6
			r = 18 + 70 * v
			c = self.hue(i / 5, s=0.9, v=0.35 + 0.4 * v)
			g = cairo.RadialGradient(x, y, 0, x, y, r)
			g.add_color_stop_rgb(0, *c)
			g.add_color_stop_rgb(1, 0, 0, 0)
			cr.set_source(g)
			cr.arc(x, y, r, 0, 2 * math.pi)
			cr.fill()
		cr.set_operator(cairo.OPERATOR_OVER)

	def move_rings(self):
		return 1.0, 0.0, 0.8

	def draw_rings(self, cr, W, H):
		"""A sun with the spectrum for rays, sending out a ring at each beat."""
		cx, cy = W / 2, H / 2
		r0 = 22 + 26 * self.bass
		if self.beat:
			self.rings.append([r0, self.t])
		cr.set_line_width(3)
		for ring in self.rings:
			ring[0] += 5 * self.f
			cr.arc(cx, cy, ring[0], 0, 2 * math.pi)
			cr.set_source_rgb(*self.hue(ring[1] * 0.3, v=max(0.0, 1 - ring[0] / 280)))
			cr.stroke()
		self.rings = [r for r in self.rings if r[0] < 280]
		cr.set_line_width(4)
		for i in range(32):
			for side in (1, -1):	# bass at the top, treble at the bottom, mirrored
				aa = -math.pi / 2 + side * (i + 0.5) / 32 * math.pi
				r1 = r0 + 6 + self.levels[i] * 90
				cr.move_to(cx + (r0 + 4) * math.cos(aa), cy + (r0 + 4) * math.sin(aa))
				cr.line_to(cx + r1 * math.cos(aa), cy + r1 * math.sin(aa))
			cr.set_source_rgb(*self.hue(i / 32))
			cr.stroke()
		cr.arc(cx, cy, r0, 0, 2 * math.pi)
		cr.set_source_rgb(*self.hue(0.1, s=0.6))
		cr.fill()

	def move_tunnel(self):
		return 1.07, 0.006 * math.sin(self.t * 0.7), 0.93

	def draw_tunnel(self, cr, W, H):
		"""The waveform across the middle, carried outwards: a tunnel of sound."""
		w = self.wave_or_levels(80)
		x0, span = W * 0.3, W * 0.4
		for i, v in enumerate(w):
			(cr.line_to if i else cr.move_to)(x0 + span * i / 79, H / 2 + v * H * 0.12)
		cr.set_source_rgb(*self.hue())
		cr.set_line_width(2)
		cr.stroke()
		if self.beat:
			cr.rectangle(W * 0.35, H * 0.35, W * 0.3, H * 0.3)
			cr.set_source_rgb(*self.hue(0.5))
			cr.stroke()

	def on_draw(self, w, cr):
		t0 = time.perf_counter()
		now = time.monotonic()
		if self.fresh:
			dt = min(0.15, now - self.drawn_at) if self.drawn_at else VIZ_INTERVAL / 1000
			self.drawn_at = now
			self.fresh = False
			self.t += dt
			self.frame(dt / (VIZ_INTERVAL / 1000))
		a = self.get_allocation()
		cr.save()
		cr.scale(a.width / FULL_W, a.height / FULL_H)
		cr.set_source_surface(self.front, 0, 0)
		cr.get_source().set_filter(cairo.FILTER_BILINEAR)
		cr.set_operator(cairo.OPERATOR_SOURCE)	# a copy, not a blend: a third of the time
		cr.paint()
		cr.restore()
		cr.select_font_face('DejaVu Sans', cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
		if now < self.name_until:
			self.text(cr, self.name, 60, 90, 40, min(1.0, self.name_until - now))
		if now < self.song_until:
			alpha = min(1.0, self.song_until - now)
			self.text(cr, self.song[0], 60, a.height - 110, 52, alpha)
			self.text(cr, self.song[1], 60, a.height - 50, 36, alpha * 0.8)
		self.spent(t0)
		return False

	@staticmethod
	def text(cr, s, x, y, size, alpha):
		if not s:
			return
		cr.set_font_size(size)
		cr.move_to(x + 3, y + 3)
		cr.text_path(s)
		cr.set_source_rgba(0, 0, 0, alpha * 0.7)
		cr.fill()
		cr.move_to(x, y)
		cr.set_source_rgba(1, 1, 1, alpha)
		cr.show_text(s)


def natural_key(name):
	return [int(t) if t.isdecimal() else t for t in re.split(r'(\d+)', name.casefold())]


def ui(s):
	"""Text fit to show: a file name that isn't UTF-8 (a share mounted with another charset)
	comes from Python with escapes that GTK refuses."""
	return s.encode('utf-8', 'surrogateescape').decode('utf-8', 'replace')


def kind_of(name):
	ext = name.rsplit('.', 1)[-1].lower() if '.' in name else ''
	return 'audio' if ext in AUDIO_EXT else 'video' if ext in VIDEO_EXT else None


def fmt_time(ns):
	if ns is None or ns < 0:
		return '--:--'
	s = ns // Gst.SECOND
	return '%d:%02d:%02d' % (s // 3600, s // 60 % 60, s % 60) if s >= 3600 else '%d:%02d' % (s // 60, s % 60)


def load_conf():
	"""The settings rc.local wrote, with the defaults for what it didn't say."""
	c = {'autostart': True, 'folders': [], 'keys': dict(DEFAULT_KEYS), 'gpu': 'ddk'}
	try:
		with open(CONF, encoding='utf-8', errors='replace') as f:
			lines = f.read().splitlines()
	except OSError:
		lines = []
	for ln in lines:
		f = ln.split('\t')
		if f[0] == 'autostart' and len(f) > 1:
			c['autostart'] = f[1].strip() != 'off'
		elif f[0] == 'folder' and len(f) > 2:
			c['folders'].append((f[1].strip(), f[2].strip()))
		elif f[0] == 'key' and len(f) > 2:
			key, action = f[1].strip().lower(), f[2].strip().lower()
			if key in BINDABLE and action in ACTIONS:
				c['keys'][key] = action
			else:
				log('ignored setting:', ln)
		elif f[0] == 'gpu' and len(f) > 1:
			if f[1].strip() in KODI_NEEDS:
				c['gpu'] = f[1].strip()
			else:
				log('ignored setting:', ln)
	if not c['folders']:
		c['folders'] = default_folders()
	return c


def default_folders(share='/mnt/share', drives='/mnt'):
	"""/mnt/share (what rc.local mounts) and all of /mnt."""
	return [('Share', share), ('All drives', drives)]


def load_state():
	st = {'screen_timer': 0, 'visualizer': 'bars', 'fullscreen': 'cycle', 'audio_lang': '',
	      'tv_channel': ''}
	try:
		with open(STATE, encoding='utf-8') as f:
			for ln in f.read().splitlines():
				k, _, v = ln.partition('\t')
				if k == 'screen_timer' and v.isdecimal() and int(v) in SCREEN_TIMES:
					st[k] = int(v)
				elif k == 'visualizer' and v in VIZ_CHOICES:
					st[k] = v
				elif k == 'fullscreen' and v in FULL_CHOICES:
					st[k] = v
				elif k == 'audio_lang' and v.isalpha() and len(v) <= 8:
					st[k] = v
				elif k == 'tv_channel':
					st[k] = v
	except OSError:
		pass
	return st


def load_channels(path=TV_CHANNELS):
	"""The names of the channels in tvscan.py's list, in its order ("5.1 WTTG", ...)."""
	kf = GLib.KeyFile()
	try:
		kf.load_from_file(path, GLib.KeyFileFlags.NONE)
	except GLib.Error:
		return []
	return list(kf.get_groups()[0])


def lang_key(code):
	"""An audio track's language tag, as ISO 639-1 where there is one ('eng' and 'en' both
	'en'), so that films tagged either way match."""
	code = (code or '').strip().lower()
	if code in ('und', 'mis', 'zxx', 'unknown'):	# undetermined, uncoded, no language
		return ''
	if code and GstTag is not None:
		code = GstTag.tag_get_language_code_iso_639_1(code) or code
	return code


def lang_name(code):
	"""'English' for 'en'; the code itself if GStreamer doesn't know it."""
	if code and GstTag is not None:
		return GstTag.tag_get_language_name(code) or code
	return code


def save_state(st):
	try:
		os.makedirs(os.path.dirname(STATE), exist_ok=True)
		with open(STATE, 'w', encoding='utf-8') as f:
			for k, v in st.items():
				f.write('%s\t%s\n' % (k, v))
	except OSError as e:
		log('state:', e)


def guarded(fn):
	"""A list's handler: a failure shows on the screen instead of doing nothing."""
	def run(self, *a):
		try:
			return fn(self, *a)
		except Exception as e:		# noqa: BLE001
			import traceback
			traceback.print_exc()
			self.toast('Error: %s' % e)
	return run


class Backlight:
	"""The panel backlight (lg-micom-bl: /sys/class/backlight/micom), on or off."""

	def __init__(self):
		self.path = None
		try:
			for d in sorted(os.listdir('/sys/class/backlight')):
				self.path = '/sys/class/backlight/%s/bl_power' % d
				break
		except OSError:
			pass

	def set(self, on):
		if not self.path:
			return False
		try:
			with open(self.path, 'w') as f:
				f.write('0' if on else '4')
			return True
		except OSError as e:
			log('backlight:', e)
			return False


class Player:
	"""playbin, for one file at a time."""

	def __init__(self, app):
		self.app = app
		self.pb = Gst.ElementFactory.make('playbin', 'player')
		self.video = False
		self.paused = False
		self.active = False
		self.tags = {}
		self.art_sample = None		# a picture in the tags
		self.xid = None			# the movie page's X window, for a sink that wants one
		self.spectrum_gen = 0		# bumped at a stop or pause: drops the bars still waiting
		self.spectrum = None		# the spectrum element (posts only while a visualizer shows)
		self.want_wave = False		# the scope is showing: pass the sound's samples on
		self.segment = None		# of the sound at the spectrum element, for running times
		self.wave_fmt = None		# (array type code, scale to -1..1, bytes, channels)
		self.wave_next = 0		# running time of the next samples to pass on
		self.audio_chosen = False	# this file's audio track was picked (by language or a key)
		self.count_ts = False		# Live TV's signal page: count the packets dvbsrc reads
		self.ts = [0, 0]		# packets, and those marked damaged (streaming thread)
		self.pb.connect('source-setup', self.on_source_setup)
		# streaming thread: the file's audio tracks are known, or one more was found
		self.pb.connect('audio-changed', lambda pb: GLib.idle_add(self.app.on_audio_changed))
		bus = self.pb.get_bus()
		bus.add_signal_watch()
		bus.connect('message', self.on_message)
		bus.enable_sync_message_emission()
		bus.connect('sync-message::element', self.on_sync_message)

	def play(self, path, video):
		self.pb.set_state(Gst.State.NULL)
		self.video = video
		self.tags = {}
		self.art_sample = None
		self.audio_chosen = False
		flags = os.environ.get('NCPLUS_MEDIA_FLAGS')
		# video + audio only: no subtitle overlay, deinterlacer or colour balance, which would
		# put a CPU conversion between the hardware decoder and the video plane
		self.pb.set_property('flags', int(flags, 0) if flags else (0x3 if video else 0x2))
		if video:
			name = os.environ.get('NCPLUS_MEDIA_VIDEOSINK')	# e.g. fakesink, for testing
			sink = Gst.ElementFactory.make(name) if name else (
				Gst.ElementFactory.make('netcastsink') or Gst.ElementFactory.make('autovideosink'))
		else:
			sink = Gst.ElementFactory.make('fakesink')
		self.pb.set_property('video-sink', sink)
		self.pb.set_property('audio-filter', None if video else self.visualizer_input())
		self.pb.set_property('uri', path if '://' in path else Gst.filename_to_uri(path))
		self.paused = False
		self.active = True
		if self.pb.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
			self.active = False
			return False
		return True

	def on_source_setup(self, pb, src):
		"""A channel's dvbbasebin: a probe on its dvbsrc, for the signal page."""
		f = src.get_factory()
		if not f or f.get_name() != 'dvbbasebin':
			return
		for e in gst_iter(src.iterate_elements()):
			ef = e.get_factory()
			if ef and ef.get_name() == 'dvbsrc':
				e.get_static_pad('src').add_probe(Gst.PadProbeType.BUFFER, self.on_ts_probe)

	def on_ts_probe(self, pad, info):
		if self.count_ts:
			buf = info.get_buffer()
			n, bad = ts_errors(buf.extract_dup(0, buf.get_size()))
			self.ts[0] += n
			self.ts[1] += bad
		return Gst.PadProbeReturn.OK

	def stop(self):
		self.pb.set_state(Gst.State.NULL)
		self.active = False
		self.paused = False
		self.spectrum_gen += 1

	def visualizer_input(self):
		"""The visualizers' audio filter: audioconvert ! (S16LE or F32LE, interleaved) !
		spectrum, with a probe on the spectrum's input for the scope's samples."""
		spec = Gst.ElementFactory.make('spectrum')
		conv = Gst.ElementFactory.make('audioconvert')
		caps = Gst.ElementFactory.make('capsfilter')
		if not (spec and conv and caps):
			return spec
		spec.set_property('bands', SPECTRUM_BANDS)
		spec.set_property('interval', VIZ_INTERVAL * Gst.MSECOND)
		spec.set_property('threshold', -80)
		spec.set_property('post-messages', self.app.spectrum_wanted())
		self.spectrum = spec
		caps.set_property('caps', Gst.Caps.from_string(
			'audio/x-raw, format=(string){ S16LE, F32LE }, layout=(string)interleaved'))
		b = Gst.Bin.new('visualizer-input')
		for e in (conv, caps, spec):
			b.add(e)
		conv.link(caps)
		caps.link(spec)
		b.add_pad(Gst.GhostPad.new('sink', conv.get_static_pad('sink')))
		b.add_pad(Gst.GhostPad.new('src', spec.get_static_pad('src')))
		self.segment = None
		self.wave_fmt = None
		self.wave_next = 0
		spec.get_static_pad('sink').add_probe(
			Gst.PadProbeType.BUFFER | Gst.PadProbeType.EVENT_DOWNSTREAM, self.on_audio_probe)
		return b

	def on_audio_probe(self, pad, info):
		"""In the streaming thread: keeps the segment and format, and passes on SCOPE_FRAMES
		samples (the first channel) every VIZ_INTERVAL ms while the scope shows."""
		if info.type & Gst.PadProbeType.BUFFER:
			if self.want_wave and self.wave_fmt and self.segment is not None:
				self.take_wave(info.get_buffer())
			return Gst.PadProbeReturn.OK
		ev = info.get_event()
		if ev is None:
			pass
		elif ev.type == Gst.EventType.SEGMENT:
			self.segment = ev.parse_segment()
			self.wave_next = 0
		elif ev.type == Gst.EventType.CAPS:
			st = ev.parse_caps().get_structure(0)
			ok, ch = st.get_int('channels')
			fmt = {'S16LE': ('h', 1 / 32768, 2), 'F32LE': ('f', 1.0, 4)}.get(st.get_string('format'))
			self.wave_fmt = fmt + (ch,) if ok and ch > 0 and fmt else None
		return Gst.PadProbeReturn.OK

	def take_wave(self, buf):
		if buf.pts == Gst.CLOCK_TIME_NONE:
			return
		rt = self.segment.to_running_time(Gst.Format.TIME, buf.pts)
		if rt == Gst.CLOCK_TIME_NONE or rt < self.wave_next:
			return
		self.wave_next = rt + VIZ_INTERVAL * Gst.MSECOND
		code, scale, size, ch = self.wave_fmt
		n = min(SCOPE_FRAMES, buf.get_size() // (size * ch))
		if n < 32:
			return
		data = buf.extract_dup(0, n * size * ch)
		wave = [v * scale for v in memoryview(data).cast(code)[::ch * 2].tolist()]
		GLib.idle_add(self.at_running_time, rt, self.app.on_wave, wave)

	def show_spectrum(self, st, mags):
		"""The spectrum element posts as it analyses, ahead of the sound by the audio sink's
		buffer (a few hundred ms with pulsesink): show the bars when their sound plays."""
		ok, rt = st.get_uint64('running-time')
		ok2, dur = st.get_uint64('duration')
		self.at_running_time(rt + dur // 2 if ok and ok2 else None, self.app.on_spectrum, mags)

	def at_running_time(self, rt, fn, arg):
		"""fn(arg) when the pipeline's clock reaches running time rt (at once if it has, or if
		rt is None); dropped if playback stops or pauses meanwhile."""
		delay = 0
		clock = self.pb.get_clock()
		if rt is not None and clock is not None:
			delay = (rt - (clock.get_time() - self.pb.get_base_time())) // Gst.MSECOND
		if delay <= 5 or delay > 3000:
			fn(arg)
			return False
		gen = self.spectrum_gen

		def later():
			if gen == self.spectrum_gen and not self.paused:
				fn(arg)
			return False
		GLib.timeout_add(delay, later)
		return False

	def toggle(self):
		if not self.active:
			return
		self.paused = not self.paused
		self.spectrum_gen += 1
		self.pb.set_state(Gst.State.PAUSED if self.paused else Gst.State.PLAYING)

	def position(self):
		ok, pos = self.pb.query_position(Gst.Format.TIME)
		return pos if ok else None

	def duration(self):
		ok, dur = self.pb.query_duration(Gst.Format.TIME)
		return dur if ok and dur > 0 else None

	def seek(self, seconds):
		pos, dur = self.position(), self.duration()
		if pos is None:
			return
		t = max(0, pos + seconds * Gst.SECOND)
		if dur is not None:
			t = min(t, max(0, dur - 2 * Gst.SECOND))
		self.pb.seek_simple(Gst.Format.TIME, Gst.SeekFlags.FLUSH | Gst.SeekFlags.KEY_UNIT, t)

	def audio_tracks(self):
		"""[(language, label)] of the file's audio tracks, in playbin's order: language as
		lang_key(), label like 'English, AC-3, Commentary'."""
		tracks = []
		for i in range(self.pb.get_property('n-audio')):
			tl = self.pb.emit('get-audio-tags', i)

			def tag(name, tl=tl):
				ok, v = tl.get_string(name) if tl is not None else (False, None)
				return v.strip() if ok and v else ''
			lang = lang_key(tag('language-code'))
			parts = [lang_name(lang) or tag('language-name') or 'Unknown language']
			codec = re.sub(r'\s*\(.*\)$', '', tag('audio-codec'))	# 'AC-3 (ATSC A/52)': 'AC-3'
			parts += [v for v in (codec, tag('title')) if v and v not in parts]
			tracks.append((lang, ', '.join(parts)))
		return tracks

	def audio_track(self):
		return self.pb.get_property('current-audio')

	def set_audio_track(self, i):
		self.pb.set_property('current-audio', i)

	def on_sync_message(self, bus, msg):
		"""A sink that draws in a window (netcastsink without the video plane: ximagesink)
		draws in the movie page. Streaming thread."""
		if self.xid and GstVideo.is_video_overlay_prepare_window_handle_message(msg):
			GstVideo.VideoOverlay.set_window_handle(msg.src, self.xid)

	def report(self):
		"""What plays the movie, and how many frames reached the screen."""
		r = {'decoders': [], 'sink': None, 'caps': None, 'rendered': None, 'dropped': None}
		try:
			self.fill_report(r)
		except Exception as e:		# noqa: BLE001: only a diagnosis, never in the way
			log('report:', repr(e))
		return r

	def fill_report(self, r):
		for e in gst_iter(self.pb.iterate_recurse()):
			f = e.get_factory() if isinstance(e, Gst.Element) else None
			klass = (f.get_metadata('klass') or '') if f else ''
			if 'Decoder' in klass and 'Video' in klass and 'Bin' not in klass:
				r['decoders'].append(f.get_name())
		vs = self.pb.get_property('video-sink')
		sink = vs
		if isinstance(vs, Gst.Bin):
			sinks = gst_iter(vs.iterate_sinks())
			sink = sinks[0] if sinks else vs
		if sink is not None:
			f = sink.get_factory()
			r['sink'] = f.get_name() if f else sink.get_name()
			pad = sink.get_static_pad('sink')
			caps = pad.get_current_caps() if pad else None
			if caps and caps.get_size():
				st = caps.get_structure(0)
				ok_w, w = st.get_int('width')
				ok_h, h = st.get_int('height')
				fmt = st.get_string('format')
				r['caps'] = '%s %dx%d' % (fmt or st.get_name(), w, h) if ok_w and ok_h else st.to_string()
			try:
				stats = sink.get_property('stats')
				ok, r['rendered'] = stats.get_uint64('rendered')
				ok, r['dropped'] = stats.get_uint64('dropped')
			except (TypeError, AttributeError):
				pass
		return r

	def on_message(self, bus, msg):
		t = msg.type
		if t == Gst.MessageType.ELEMENT:
			st = msg.get_structure()
			if st is not None and st.get_name() == 'spectrum':
				m = SPECTRUM_RE.search(st.to_string())
				if m:
					try:
						mags = [float(x) for x in m.group(1).split(',')]
					except ValueError:
						return
					self.show_spectrum(st, mags)
			return
		if t == Gst.MessageType.EOS:
			self.app.on_eos()
		elif t == Gst.MessageType.ERROR:
			err, dbg = msg.parse_error()
			log('playback error:', err.message, dbg or '')
			self.stop()
			self.app.on_error(err.message)
		elif t == Gst.MessageType.TAG:
			tl = msg.parse_tag()
			for name in ('title', 'artist', 'album', 'audio-codec', 'video-codec', 'bitrate'):
				ok, v = (tl.get_uint(name) if name == 'bitrate' else tl.get_string(name))
				if ok and v and name not in self.tags:
					self.tags[name] = v
			if self.art_sample is None and not self.video:
				for name in ('image', 'preview-image'):
					ok, sample = tl.get_sample(name)
					if ok and sample:
						self.art_sample = sample
						break
			self.app.on_tags()


SPECTRUM_RE = re.compile(r'magnitude=\(float\)[{<]([^}>]*)[}>]')

MPRIS_XML = """<node>
 <interface name="org.mpris.MediaPlayer2">
  <method name="Raise"/><method name="Quit"/>
  <property name="CanQuit" type="b" access="read"/>
  <property name="CanRaise" type="b" access="read"/>
  <property name="HasTrackList" type="b" access="read"/>
  <property name="Identity" type="s" access="read"/>
  <property name="DesktopEntry" type="s" access="read"/>
  <property name="SupportedUriSchemes" type="as" access="read"/>
  <property name="SupportedMimeTypes" type="as" access="read"/>
 </interface>
 <interface name="org.mpris.MediaPlayer2.Player">
  <method name="Next"/><method name="Previous"/><method name="Pause"/>
  <method name="PlayPause"/><method name="Stop"/><method name="Play"/>
  <method name="Seek"><arg direction="in" name="Offset" type="x"/></method>
  <method name="SetPosition"><arg direction="in" name="TrackId" type="o"/><arg direction="in" name="Position" type="x"/></method>
  <method name="OpenUri"><arg direction="in" name="Uri" type="s"/></method>
  <property name="PlaybackStatus" type="s" access="read"/>
  <property name="Rate" type="d" access="read"/>
  <property name="Metadata" type="a{sv}" access="read"/>
  <property name="Volume" type="d" access="read"/>
  <property name="Position" type="x" access="read"/>
  <property name="MinimumRate" type="d" access="read"/>
  <property name="MaximumRate" type="d" access="read"/>
  <property name="CanGoNext" type="b" access="read"/>
  <property name="CanGoPrevious" type="b" access="read"/>
  <property name="CanPlay" type="b" access="read"/>
  <property name="CanPause" type="b" access="read"/>
  <property name="CanSeek" type="b" access="read"/>
  <property name="CanControl" type="b" access="read"/>
 </interface>
</node>"""
MPRIS_PATH = '/org/mpris/MediaPlayer2'


class Mpris:
	"""The media keys, as the panel's volume plugin sends them (it grabs them from X)."""

	def __init__(self, app):
		self.app = app
		self.conn = None
		self.node = Gio.DBusNodeInfo.new_for_xml(MPRIS_XML)
		Gio.bus_own_name(Gio.BusType.SESSION, 'org.mpris.MediaPlayer2.ncplus_media',
				 Gio.BusNameOwnerFlags.NONE, self.on_bus, None, None)

	def on_bus(self, conn, name):
		self.conn = conn
		for iface in self.node.interfaces:
			try:
				conn.register_object(MPRIS_PATH, iface, self.on_call, self.on_get, None)
			except GLib.Error as e:
				log('MPRIS:', e.message)

	def on_call(self, conn, sender, path, iface, method, params, inv):
		a = self.app
		GLib.idle_add(lambda: (a.mpris_method(method, params.unpack()), False)[1])
		inv.return_value(None)

	def status(self):
		p = self.app.player
		return 'Stopped' if not p.active else 'Paused' if p.paused else 'Playing'

	def metadata(self):
		a = self.app
		md = {'mpris:trackid': GLib.Variant('o', '/org/ncplus/track/%d' % max(a.track, 0))}
		if a.player.active:
			md['xesam:title'] = GLib.Variant('s', a.player.tags.get('title') or a.now_name())
			if a.player.tags.get('artist'):
				md['xesam:artist'] = GLib.Variant('as', [a.player.tags['artist']])
			if a.player.tags.get('album'):
				md['xesam:album'] = GLib.Variant('s', a.player.tags['album'])
		return md

	def on_get(self, conn, sender, path, iface, prop):
		a = self.app
		b = lambda v: GLib.Variant('b', v)
		vals = {
			'CanQuit': b(True), 'CanRaise': b(True), 'HasTrackList': b(False),
			'Identity': GLib.Variant('s', 'Media Center'),
			'DesktopEntry': GLib.Variant('s', 'ncplus-media'),
			'SupportedUriSchemes': GLib.Variant('as', ['file']),
			'SupportedMimeTypes': GLib.Variant('as', []),
			'PlaybackStatus': GLib.Variant('s', self.status()),
			'Rate': GLib.Variant('d', 1.0), 'MinimumRate': GLib.Variant('d', 1.0),
			'MaximumRate': GLib.Variant('d', 1.0), 'Volume': GLib.Variant('d', 1.0),
			'Metadata': GLib.Variant('a{sv}', self.metadata()),
			'Position': GLib.Variant('x', (a.player.position() or 0) // 1000),
			'CanGoNext': b(a.queue_len() > 1), 'CanGoPrevious': b(a.queue_len() > 1),
			'CanPlay': b(True), 'CanPause': b(True), 'CanSeek': b(True), 'CanControl': b(True),
		}
		return vals.get(prop)

	def changed(self):
		if not self.conn:
			return
		props = {'PlaybackStatus': GLib.Variant('s', self.status()),
			 'Metadata': GLib.Variant('a{sv}', self.metadata())}
		try:
			self.conn.emit_signal(None, MPRIS_PATH, 'org.freedesktop.DBus.Properties',
					      'PropertiesChanged',
					      GLib.Variant('(sa{sv}as)', ('org.mpris.MediaPlayer2.Player', props, [])))
		except GLib.Error as e:
			log('MPRIS:', e.message)


TS_HIGH = bytes(range(0x80, 0x100))


def ts_errors(d):
	"""(packets, packets the demodulator marked damaged) in a run of 188-byte transport stream
	packets: the transport error bit is the top bit of each packet's second byte."""
	off = d.find(b'\x47')
	while 0 <= off and off + 188 < len(d) and d[off + 188] != 0x47:
		off = d.find(b'\x47', off + 1)
	if off < 0:
		return 0, 0
	n = (len(d) - off) // 188
	second = d[off + 1:off + n * 188:188]
	return n, n - len(second.translate(None, TS_HIGH))


class Frontend:
	"""The tuner's figures, read beside dvbsrc (which has the frontend open to tune; a reader
	may only ask): lock, and the RF level the si2157 driver reads from the tuner every 2 s
	(DVBv5 DTV_STAT_SIGNAL_STRENGTH, in dBm)."""
	FE_READ_STATUS = (2 << 30) | (4 << 16) | (ord('o') << 8) | 69
	FE_HAS_LOCK = 0x10
	DTV_STAT_SIGNAL_STRENGTH = 62
	FE_SCALE_DECIBEL = 1
	# struct dtv_property (packed): cmd, reserved[3], a union of 48 bytes and a pointer, result
	PROP = 16 + 48 + ctypes.sizeof(ctypes.c_void_p) + 4

	def __init__(self):
		self.fd = os.open(FRONTEND, os.O_RDONLY | os.O_NONBLOCK)
		self.prop = ctypes.create_string_buffer(self.PROP)
		size = struct.calcsize('IP')		# struct dtv_properties: num, props
		self.FE_GET_PROPERTY = (2 << 30) | (size << 16) | (ord('o') << 8) | 83

	def close(self):
		os.close(self.fd)

	def locked(self):
		buf = bytearray(4)
		fcntl.ioctl(self.fd, self.FE_READ_STATUS, buf)
		return bool(int.from_bytes(buf, 'little') & self.FE_HAS_LOCK)

	def strength(self):
		"""The RF level in dBm, or None if the tuner hasn't measured it."""
		ctypes.memset(self.prop, 0, self.PROP)
		struct.pack_into('<I', self.prop, 0, self.DTV_STAT_SIGNAL_STRENGTH)
		arg = bytearray(struct.pack('IP', 1, ctypes.addressof(self.prop)))
		fcntl.ioctl(self.fd, self.FE_GET_PROPERTY, arg)
		raw = self.prop.raw
		if raw[16] < 1 or raw[17] != self.FE_SCALE_DECIBEL:	# stats len, stat[0].scale
			return None
		return struct.unpack_from('<q', raw, 18)[0] / 1000


def hdmi_attr(name):
	"""The path of the video plane's sysfs attribute @name, or None."""
	try:
		for d in os.listdir(VPLANE_SYSFS):
			p = os.path.join(VPLANE_SYSFS, d, name)
			if os.path.exists(p):
				return p
	except OSError:
		pass
	return None


def hdmi_ports():
	p = hdmi_attr('hdmi_ports')
	try:
		with open(p) as f:
			return int(f.read())
	except (TypeError, OSError, ValueError):
		return 0


def row_box(icon, text, dim=None, faint=False):
	box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
	i = Gtk.Label(label=icon, xalign=0.5)
	i.get_style_context().add_class('icon')
	box.pack_start(i, False, False, 0)
	t = Gtk.Label(label=ui(text), xalign=0)
	t.set_ellipsize(Pango.EllipsizeMode.END)
	if faint:
		t.get_style_context().add_class('other')
	box.pack_start(t, True, True, 0)
	if dim:
		d = Gtk.Label(label=ui(dim), xalign=1)
		d.set_ellipsize(Pango.EllipsizeMode.START)
		d.set_max_width_chars(40)
		d.get_style_context().add_class('dim')
		box.pack_end(d, False, False, 0)
	row = Gtk.ListBoxRow()
	row.add(box)
	return row


def running_here(pid, name):
	"""pid is a live (not a zombie) program called name on our X display."""
	try:
		with open('/proc/%d/stat' % pid) as f:
			stat = f.read()		# pid (comm) state ...
		comm = stat[stat.index('(') + 1:stat.rindex(')')]
		state = stat[stat.rindex(')') + 1:].split()[0]
		if comm != name or state in ('Z', 'X'):
			return False
		with open('/proc/%d/environ' % pid, 'rb') as f:
			env = f.read().split(b'\0')
	except (OSError, IndexError):
		return False

	def display(d):			# :0 and :0.0 (its screen 0) are the same display
		return re.sub(rb'\.\d+$', b'', d)
	ours = display(os.fsencode(os.environ.get('DISPLAY', '')))
	return any(e.startswith(b'DISPLAY=') and display(e[8:]) == ours for e in env)


def own_processes(name):
	"""The pids of this user's programs called name, on our X display."""
	uid = os.getuid()
	for d in os.listdir('/proc'):
		if not d.isdigit():
			continue
		try:
			if os.stat('/proc/' + d).st_uid != uid:
				continue
		except OSError:
			continue
		if running_here(int(d), name):
			yield int(d)


def own_process(name):
	return next(own_processes(name), None)


class Volume:
	"""The speakers' volume, for the volume keys where no panel plugin takes them (Session):
	PipeWire's default sink through wpctl, in a thread of its own (a wpctl takes ~50 ms on
	the TV: the remote stays quick, and a held key's repeats add up rather than queue up)."""

	SINK = '@DEFAULT_AUDIO_SINK@'

	def __init__(self, app):
		self.app = app
		self.lock = threading.Lock()
		self.pending = 0		# volume steps not yet sent, + up, - down
		self.mute = False		# a mute toggle not yet sent
		self.busy = False

	def key(self, what):
		with self.lock:
			if what == 'mute':
				self.mute = not self.mute
			else:
				self.pending += 1 if what == 'volup' else -1
			if self.busy:
				return
			self.busy = True
		threading.Thread(target=self.run, daemon=True).start()

	def wpctl(self, *args):
		try:
			r = subprocess.run(['wpctl'] + list(args), capture_output=True, text=True, timeout=5)
		except (OSError, subprocess.TimeoutExpired) as e:
			log('wpctl:', e)
			return None
		if r.returncode:
			log('wpctl %s: %s' % (' '.join(args), r.stderr.strip()))
			return None
		return r.stdout

	def run(self):
		while True:
			with self.lock:
				steps, mute = self.pending, self.mute
				self.pending, self.mute = 0, False
				if not steps and not mute:
					self.busy = False
					break
			if mute:
				self.wpctl('set-mute', self.SINK, 'toggle')
			if steps:
				# up to 100%, and up unmutes, as the panel's plugin does
				self.wpctl('set-volume', '-l', '1.0', self.SINK,
					   '%d%%%s' % (abs(steps) * VOLUME_STEP, '+' if steps > 0 else '-'))
				if steps > 0:
					self.wpctl('set-mute', self.SINK, '0')
		out = self.wpctl('get-volume', self.SINK)	# "Volume: 0.35" or "Volume: 0.35 [MUTED]"
		m = re.match(r'Volume: ([0-9.]+)', out or '')
		if m:
			text = 'Muted' if '[MUTED]' in out else 'Volume %d%%' % round(float(m.group(1)) * 100)
			GLib.idle_add(lambda: (self.app.toast(text, seconds=2, quiet=True), False)[1])


class Session:
	"""The Media Center session (media-session runs us with --session), without the desktop:
	xfwm4 alone, so our window is full screen and what we open (Terminal) gets a frame and
	the focus, and the remote's Home taken for the whole screen (Keybinder: Xfce's shortcuts
	don't run here), so it comes back from any window, and so are the volume keys (Volume:
	the panel's volume plugin did that on the desktop). Exit starts the Xfce desktop in this X
	session (startxfce4; our xfwm4 makes way for its own). When that ends (Log Out), our
	xfwm4 and the Media Center come back."""

	VOLUME_KEYS = {'XF86AudioRaiseVolume': 'volup', 'XF86AudioLowerVolume': 'voldown',
		       'XF86AudioMute': 'mute'}

	def __init__(self, app):
		self.app = app
		self.wm = None			# our xfwm4 (Popen)
		self.desktop = None		# startxfce4 (Popen), or the pid of an xfce4-session found
		self.home_bound = False
		self.volume_bound = False
		self.volume = Volume(app)
		if Keybinder:
			Keybinder.init()
		pid = own_process('xfce4-session')	# restarted after a crash, under the desktop
		if pid:
			self.desktop = pid
		else:
			self.start_wm()
			self.bind_home(True)
			self.bind_volume(True)

	def start_wm(self):
		try:			# --replace: an xfwm4 left by a copy of ours that crashed
			self.wm = subprocess.Popen(['xfwm4', '--replace', '--compositor=off'],
						   stdin=subprocess.DEVNULL)
		except OSError as e:
			log('xfwm4:', e)

	def stop_wm(self):
		if self.wm is None:
			return
		self.wm.terminate()
		try:
			self.wm.wait(timeout=5)
		except subprocess.TimeoutExpired:
			self.wm.kill()
			self.wm.wait()
		self.wm = None

	def bind_home(self, on):
		if Keybinder is None or on == self.home_bound:
			return
		if on:
			self.home_bound = Keybinder.bind('XF86HomePage', lambda *a: self.app.home_from_anywhere(
				Keybinder.get_current_event_time()))
			if not self.home_bound:
				log("Home: can't take the key for the whole screen")
		else:
			Keybinder.unbind('XF86HomePage')	# keybinder_unbind_all, as GI names it
			self.home_bound = False

	def bind_volume(self, on):
		if Keybinder is None or on == self.volume_bound:
			return
		if on:
			ok = [Keybinder.bind(k, lambda _k, what=what: self.volume.key(what))
			      for k, what in self.VOLUME_KEYS.items()]
			self.volume_bound = any(ok)
			if not all(ok):
				log("volume keys: can't take them all for the whole screen")
		else:
			for k in self.VOLUME_KEYS:
				Keybinder.unbind(k)
			self.volume_bound = False

	def desktop_running(self):
		d = self.desktop
		if d is None:
			return False
		if isinstance(d, int):
			return running_here(d, 'xfce4-session')
		return d.poll() is None

	def start_desktop(self):
		"""Exit: the Xfce desktop, with the session's environment, but it won't start another
		Media Center at its login (NCPLUS_MEDIA_RESIDENT: the wrapper's --autostart leaves)."""
		if self.desktop_running():
			return True
		self.bind_home(False)		# Xfce's own shortcut has it then
		self.bind_volume(False)		# and the panel's volume plugin these
		self.stop_wm()
		env = dict(os.environ, NCPLUS_MEDIA_RESIDENT='1')
		env.pop('NCPLUS_SESSION', None)
		env.setdefault('XDG_CURRENT_DESKTOP', 'XFCE')
		try:
			self.desktop = subprocess.Popen(['startxfce4'], env=env, stdin=subprocess.DEVNULL)
		except OSError as e:
			log('startxfce4:', e)
			self.desktop = None
			self.start_wm()
			self.bind_home(True)
			self.bind_volume(True)
			return False
		log('desktop started')
		return True

	def check(self):
		"""Once a second (tick): the desktop has ended (Log Out): back to the Media Center."""
		if self.desktop is None or self.desktop_running():
			return
		self.desktop = None
		log('desktop ended')
		self.start_wm()
		self.bind_home(True)
		self.bind_volume(True)
		self.app.bring_back()
		threading.Thread(target=self.after_desktop, daemon=True).start()	# not in Home's way

	# what Xfce started that outlives its Log Out (~30 MB on the TV), and that a fresh
	# Media Center session doesn't run: its autostart programs, and the user services D-Bus
	# started for the desktop (they start again on demand)
	DESKTOP_LEFTOVERS = ('blueman-applet', 'blueman-tray')
	DESKTOP_SERVICES = ('thunar.service', 'xfce4-notifyd.service', 'obex.service')

	def after_desktop(self):
		for name in self.DESKTOP_LEFTOVERS:
			for pid in own_processes(name):
				try:
					os.kill(pid, signal.SIGTERM)
				except OSError:
					pass
		try:
			subprocess.run(['systemctl', '--user', 'stop', *self.DESKTOP_SERVICES],
				       timeout=15, check=False, stdin=subprocess.DEVNULL)
		except (OSError, subprocess.SubprocessError) as e:
			log('systemctl:', e)

	def stop(self):
		self.bind_home(False)
		self.bind_volume(False)
		self.stop_wm()


class MediaCenter(Gtk.Application):

	def __init__(self):
		super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
		self.win = None
		self.autostarted = False
		self.touched = False		# a key was pressed: rc.local can't take the start back now
		self.dark = False		# we turned the backlight off
		self.peek_until = 0		# lit for a moment (the song changed): dark again then
		self.last_active = time.monotonic()	# the last key, for the screen timer
		self.state = load_state()
		self.art_cache = {}		# folder -> its picture (pixbuf or None)
		self.art_pending = set()	# folders whose picture a thread is getting
		self.art_from_tags = False
		self.listings = {}		# folder -> (dirs, files), the last LISTINGS_KEPT listed
		self.listing = 0		# bumped by each listing started and each page change
		self.children = []		# programs we started (Terminal, ...): reaped by tick
		self.kodi = None		# Kodi (Popen) while it runs, we hidden
		self.kodi_started = 0
		self.session = None		# Session, in the Media Center session (--session)
		self.hidden = False		# Exit: the window is hidden, we stay for the next Home
		self.movie_t0 = 0		# when the movie started, for the no-picture check
		self.movie_checked = False
		self.dpms_off = False
		self.conf = load_conf()
		self.backlight = Backlight()
		self.queue = []			# music: the audio files of one folder
		self.track = -1
		self.movie = None
		self.channel = None		# Live TV: the channel playing
		self.hdmi = 0			# the HDMI input shown, from 1
		self.details_on = False		# Info in a movie: the desktop over it, with details
		self.frontend = None		# ... and on a channel, the tuner's figures (Frontend)
		self.ts_seen = []		# ... and (packets, damaged) a second, the last few
		self.ts_last = [0, 0]		# the packet counts at the last refresh
		self.was_live = False		# what stop_movie() stopped was a channel
		self.scan = None		# Live TV: the running channel scan (Popen)
		self.scan_status = ''
		self.scan_found = 0
		self.channels = []		# the channel list's rows
		self.root = None		# (name, path) of the folder opened from the top menu
		self.cwd = None
		self.focus_memory = {}		# folder -> name of the row last focused in it
		self.page = 'home'
		self.toast_id = 0

	# ---- start ------------------------------------------------------------------------------

	def do_command_line(self, cl):
		args = cl.get_arguments()[1:]
		if self.win is None:
			self.autostarted = '--autostart' in args or '--session' in args
			if '--session' in args:
				self.session = Session(self)	# xfwm4 first, so it is up when we show
			threading.Thread(target=prune_art, daemon=True).start()
			self.build()
			self.player = Player(self)
			self.mpris = Mpris(self)
			self.win.show_all()		# first: a hidden row can't take the focus
			self.player.xid = self.video_xid()
			if not os.environ.get('NCPLUS_MEDIA_WINDOW'):	# no mouse pointer over it
				gw = self.win.get_window()
				gw.set_cursor(Gdk.Cursor.new_for_display(gw.get_display(), Gdk.CursorType.BLANK_CURSOR))
			self.show_home()
			if self.autostarted:
				GLib.timeout_add_seconds(2, self.watch_conf, time.monotonic() + 120)
		else:
			self.bring_back()
		return EXIT_REMOTE if cl.get_is_remote() else 0

	def do_activate(self):
		"""org.freedesktop.Application.Activate: the wrapper's quick way to show us (gdbus)."""
		if self.win is not None:
			self.bring_back()

	def bring_back(self):
		"""Home, the desktop icon, or the desktop ended: the window back, on its top menu."""
		self.hidden = False
		self.win.present()
		self.wake()
		if self.page == 'movie':
			self.stop_movie()
		self.show_home()

	def home_from_anywhere(self, when):
		"""Home, taken for the whole screen (Session): as in our window, and from another
		(Terminal) back to ours."""
		self.touched = True
		self.last_active = time.monotonic()
		self.win.present_with_time(when)
		if self.hidden:
			self.bring_back()
		elif self.dark:
			self.wake()
		else:
			self.peek_until = 0
			self.home_key()

	def watch_conf(self, until):
		"""rc.local may get to "media_center off" only after this started: honour it, unless
		someone already uses the remote."""
		if self.touched or time.monotonic() > until:
			return False
		c = load_conf()
		if not c['autostart']:
			log('rc.local says media_center off: quitting')
			self.quit_app()
			return False
		if c != self.conf:
			self.conf = c
			self.update_bar()
			if self.page == 'home':
				self.show_home()
		return True

	def build(self):
		prov = Gtk.CssProvider()
		prov.load_from_data(CSS)
		Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), prov,
							 Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
		s = Gtk.Settings.get_default()
		s.set_property('gtk-application-prefer-dark-theme', True)
		s.set_property('gtk-enable-animations', False)

		win = Gtk.ApplicationWindow(application=self, title='Media Center')
		self.win = win
		size = os.environ.get('NCPLUS_MEDIA_WINDOW')	# e.g. 1920x1080: a window, for testing
		if size:
			w, h = (int(x) for x in size.split('x'))
			win.set_default_size(w, h)
		else:
			win.set_decorated(False)
			win.fullscreen()
		win.connect('key-press-event', self.on_key)
		win.connect('delete-event', lambda *a: (self.leave(), True)[1])

		# The window takes the screen's size, whatever its content asks for: no text can widen it
		guard = Gtk.ScrolledWindow()
		guard.set_policy(Gtk.PolicyType.EXTERNAL, Gtk.PolicyType.EXTERNAL)
		guard.set_shadow_type(Gtk.ShadowType.NONE)
		win.add(guard)
		overlay = Gtk.Overlay()
		guard.add(overlay)
		guard.get_child().set_shadow_type(Gtk.ShadowType.NONE)
		outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
		outer.get_style_context().add_class('page')
		overlay.add(outer)
		self.outer = outer

		hdr = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
		hdr.get_style_context().add_class('header')
		self.title_label = Gtk.Label(label='Media Center', xalign=0)
		self.title_label.set_ellipsize(Pango.EllipsizeMode.END)
		self.title_label.get_style_context().add_class('title')
		hdr.pack_start(self.title_label, True, True, 0)
		self.clock = Gtk.Label()
		self.clock.get_style_context().add_class('clock')
		hdr.pack_end(self.clock, False, False, 0)
		outer.pack_start(hdr, False, False, 0)
		self.where = Gtk.Label(xalign=0)
		self.where.set_ellipsize(Pango.EllipsizeMode.START)
		self.where.get_style_context().add_class('where')
		outer.pack_start(self.where, False, False, 0)
		self.tick_clock()
		GLib.timeout_add_seconds(15, self.tick_clock)

		self.stack = Gtk.Stack()
		self.stack.set_transition_type(Gtk.StackTransitionType.NONE)
		self.stack.set_hhomogeneous(False)
		self.stack.set_vhomogeneous(False)
		outer.pack_start(self.stack, True, True, 0)

		self.home_list, sw = self.make_list(self.on_home_row)
		self.stack.add_named(sw, 'home')
		self.browse_list, sw = self.make_list(self.on_browse_row)
		self.stack.add_named(sw, 'browser')
		self.stack.add_named(self.build_playing(), 'playing')
		self.stack.add_named(self.build_movie(), 'movie')
		self.tv_list, sw = self.make_list(self.on_tv_row)
		self.stack.add_named(sw, 'tv')
		self.stack.add_named(self.build_confirm(), 'confirm')
		self.stack.add_named(self.build_hdmi(), 'hdmi')

		self.bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=24)
		self.bar.get_style_context().add_class('bar')
		outer.pack_end(self.bar, False, False, 0)
		self.bar_buttons = {}
		for colour, rgb in COLOURS:
			b = Gtk.Button()
			lab = Gtk.Label()
			b.add(lab)
			b.connect('clicked', lambda _b, c=colour: self.colour_key(c))
			b.set_no_show_all(True)
			self.bar.pack_start(b, False, False, 0)
			self.bar_buttons[colour] = (b, lab, rgb)

		self.toast_label = Gtk.Label()
		self.toast_label.set_line_wrap(True)
		self.toast_label.set_max_width_chars(70)
		self.toast_label.get_style_context().add_class('toast')
		self.toast_label.set_halign(Gtk.Align.CENTER)
		self.toast_label.set_valign(Gtk.Align.END)
		self.toast_label.set_no_show_all(True)
		self.fullviz = FullViz()	# over everything but the toasts, when shown
		self.fullviz.set_no_show_all(True)
		overlay.add_overlay(self.fullviz)
		overlay.add_overlay(self.toast_label)
		GLib.timeout_add_seconds(1, self.tick)

	def make_list(self, on_activate):
		lb = Gtk.ListBox()
		lb.set_selection_mode(Gtk.SelectionMode.BROWSE)
		lb.set_activate_on_single_click(True)
		lb.connect('row-activated', on_activate)
		sw = Gtk.ScrolledWindow()
		sw.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
		sw.add(lb)
		lb.set_focus_vadjustment(sw.get_vadjustment())
		return lb, sw

	def label(self, cls, text='', wrap=False):
		lab = Gtk.Label(label=text)
		lab.get_style_context().add_class(cls)
		lab.set_justify(Gtk.Justification.CENTER)
		if wrap:
			lab.set_line_wrap(True)
			lab.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
		lab.set_ellipsize(Pango.EllipsizeMode.END)
		lab.set_max_width_chars(20)	# natural width; it still takes all it is given
		return lab

	def build_playing(self):
		page = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=28)
		page.set_margin_start(120)
		page.set_margin_end(120)
		page.set_margin_top(8)
		top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=64)
		top.set_vexpand(True)
		self.art = ArtView()
		self.art.set_valign(Gtk.Align.CENTER)
		top.pack_start(self.art, False, False, 0)
		info = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
		info.set_valign(Gtk.Align.CENTER)
		info.set_hexpand(True)
		self.np_state = self.label('np-state')
		self.np_title = self.label('np-title', wrap=True)
		self.np_title.set_lines(3)
		self.np_artist = self.label('np-artist')
		self.np_album = self.label('np-album')
		self.np_progress = Gtk.ProgressBar()
		self.np_progress.set_margin_top(20)
		self.np_time = self.label('np-time')
		self.np_detail = self.label('np-detail', wrap=True)
		self.np_detail.set_lines(4)
		self.np_detail.set_no_show_all(True)
		for w in (self.np_state, self.np_title, self.np_artist, self.np_album, self.np_progress,
			  self.np_time, self.np_detail):
			if isinstance(w, Gtk.Label):
				w.set_xalign(0)
				w.set_justify(Gtk.Justification.LEFT)
			info.pack_start(w, False, False, 0)
		top.pack_start(info, True, True, 0)
		page.pack_start(top, True, True, 0)
		self.viz = Visualizer()
		self.viz.set_size_request(-1, 150)
		self.viz.set_no_show_all(True)		# hidden when the visualizer is off
		page.pack_start(self.viz, False, False, 0)
		self.apply_visualizer()
		hint = self.label('hint', 'OK pause    ◀ ▶ seek    CH +/− or ◀◀ ▶▶ track    '
				  '▲ full screen    Back browse    Info details', wrap=True)
		page.pack_start(hint, False, False, 0)
		return page

	def build_movie(self):
		"""The video plane shows the movie in place of the whole desktop. Without it, the sink
		draws in video_area (an X window of its own)."""
		box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
		self.video_area = Gtk.DrawingArea()
		self.video_area.set_vexpand(True)
		self.video_area.connect('draw', lambda w, cr: (cr.set_source_rgb(0, 0, 0), cr.paint(), False)[2])
		overlay = Gtk.Overlay()
		overlay.add(self.video_area)
		overlay.add_overlay(self.build_details())
		box.pack_start(overlay, True, True, 0)
		row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=32)
		row.set_halign(Gtk.Align.CENTER)
		self.mv_title = self.label('mv-status')
		self.mv_state = self.label('mv-status')
		self.mv_time = self.label('mv-status')
		for w in (self.mv_title, self.mv_state, self.mv_time):
			row.pack_start(w, False, False, 0)
		box.pack_start(row, False, False, 0)
		return box

	def build_details(self):
		"""Info in a movie: shown on the desktop, which the video plane switches on over the
		picture for it (sysfs "desktop"); the picture and sound go on underneath."""
		ev = Gtk.EventBox()
		ev.get_style_context().add_class('details')
		ev.set_no_show_all(True)
		box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=22)
		box.set_valign(Gtk.Align.CENTER)
		box.set_halign(Gtk.Align.CENTER)
		box.set_size_request(1100, -1)
		self.det_title = self.label('np-title')
		self.det_lock = self.label('np-state')
		self.det_strength = self.label('sig')
		self.det_strength_bar = Gtk.ProgressBar()
		self.det_errors = self.label('sig', wrap=True)
		self.det_stream = self.label('np-detail', wrap=True)
		self.det_stream.set_lines(4)
		self.det_hint = self.label('hint')
		self.det_signal = (self.det_lock, self.det_strength, self.det_strength_bar, self.det_errors)
		for w in (self.det_title, self.det_lock, self.det_strength, self.det_strength_bar,
			  self.det_errors, self.det_stream, self.det_hint):
			box.pack_start(w, False, False, 0)
		self.det_stream.set_margin_top(20)
		ev.add(box)
		self.details = ev
		self.det_box = box
		return ev

	def set_details(self, on):
		"""Info in a movie or on a channel: the page of details over the picture, or off."""
		p = hdmi_attr('desktop')
		try:
			with open(p, 'w') as f:
				f.write('1\n' if on else '0\n')
		except (TypeError, OSError) as e:
			log('desktop %d:' % on, e)
			if on:
				return
		self.details_on = on
		self.player.count_ts = on and self.channel is not None
		self.ts_seen = []
		if self.frontend:
			self.frontend.close()
			self.frontend = None
		if not on:
			self.details.hide()
			return
		if self.channel:
			try:
				self.frontend = Frontend()
			except OSError as e:
				log('frontend:', e)
		live = self.channel is not None
		self.det_hint.set_text('Info or Back: the picture    CH+ CH−: the next channel' if live
				       else 'Info, OK or Back: the picture')
		self.ts_last = list(self.player.ts)
		self.refresh_details()
		self.det_box.show_all()		# the EventBox is no-show-all: show_all() on it does nothing
		self.details.show()
		for w in self.det_signal:
			w.set_visible(live)

	def refresh_details(self):
		"""Every second while the details show."""
		p = hdmi_attr('desktop')
		try:			# a new stream (CH+/CH-) starts with the desktop off again
			with open(p) as f:
				off = f.read().strip() == '0'
			if off and self.player.active:
				with open(p, 'w') as f:
					f.write('1\n')
		except (TypeError, OSError):
			pass
		self.det_title.set_text(self.channel or os.path.basename(self.movie or ''))
		self.det_stream.set_text(self.describe(self.player.report()))
		if not self.channel:
			return
		fe = self.frontend
		try:
			locked = fe.locked() if fe else None
			dbm = fe.strength() if fe else None
		except OSError as e:
			log('frontend:', e)
			locked = dbm = None
		self.det_lock.set_text('Locked' if locked else 'No lock' if locked is not None else '')
		if dbm is None:
			self.det_strength.set_text('Signal strength: not measured')
			self.det_strength_bar.set_fraction(0)
		else:
			# the si2157 driver's own scale for the old API: -100 dBm empty, -20 dBm full
			self.det_strength.set_text('Signal strength  %.0f dBm' % dbm)
			self.det_strength_bar.set_fraction(min(max((dbm + 100) / 80, 0), 1))
		now = list(self.player.ts)
		self.ts_seen = (self.ts_seen + [(now[0] - self.ts_last[0], now[1] - self.ts_last[1])])[-3:]
		self.ts_last = now
		n = sum(a for a, _ in self.ts_seen)
		bad = sum(b for _, b in self.ts_seen)
		if not n:
			self.det_errors.set_text('No packets arriving')
		elif not bad:
			self.det_errors.set_text('No damaged packets')
		else:
			self.det_errors.set_text('Damaged packets  %.1f %%  (%d of %d, last %d s)' % (
				100 * bad / n, bad, n, len(self.ts_seen)))

	def video_xid(self):
		if GdkX11 is None:
			return None
		gw = self.video_area.get_window()
		if gw is None or not hasattr(gw, 'get_xid'):
			return None
		gw.ensure_native()
		return gw.get_xid()

	def build_confirm(self):
		box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=48)
		box.set_valign(Gtk.Align.CENTER)
		box.get_style_context().add_class('dialog')
		box.pack_start(self.label('dialog-q', 'Exit to the desktop?'), False, False, 0)
		box.pack_start(self.label('hint', 'Open the Media Center again with Home on the remote, '
					  'or its icon on the desktop.', wrap=True), False, False, 0)
		row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=48)
		row.set_halign(Gtk.Align.CENTER)
		self.confirm_yes = Gtk.Button(label='Exit')
		self.confirm_yes.connect('clicked', lambda b: self.leave())
		self.confirm_no = Gtk.Button(label='Cancel')
		self.confirm_no.connect('clicked', lambda b: self.cancel_confirm())
		row.pack_start(self.confirm_yes, False, False, 0)
		row.pack_start(self.confirm_no, False, False, 0)
		box.pack_start(row, False, False, 0)
		return box

	# ---- pages ------------------------------------------------------------------------------

	def set_page(self, name):
		if self.hdmi and name != 'hdmi':
			self.set_hdmi(0)
		self.listing += 1		# a folder still being listed won't take over now
		self.page = name
		self.fullviz.hide()
		self.paint_direct(False)
		self.stack.set_visible_child_name(name)
		self.bar.set_visible(name != 'confirm')
		self.update_spectrum()

	def fill(self, lb, rows, focus_index=0):
		for child in lb.get_children():
			lb.remove(child)
		for r in rows:
			lb.add(r)
		lb.show_all()
		if rows:
			r = lb.get_row_at_index(min(max(focus_index, 0), len(rows) - 1))
			lb.select_row(r)
			r.grab_focus()

	def show_home(self):
		self.conf = load_conf()
		self.update_bar()
		rows, self.home_items = [], []
		if self.player.active and not self.player.video:
			rows.append(row_box('♪', 'Now Playing', self.now_name()))
			self.home_items.append(('playing', None))
		if os.path.exists(DVB_ADAPTER):
			n = len(load_channels())
			rows.append(row_box('▶', 'Live TV', 'scanning for channels' if self.scan else
					    '%d channels' % n if n else 'no channels yet: scan for them'))
			self.home_items.append(('tv', None))
		for port in range(1, hdmi_ports() + 1):
			rows.append(row_box('▭', 'HDMI %d' % port))
			self.home_items.append(('hdmi', port))
		for name, path in self.conf['folders']:
			rows.append(row_box('▸', name, path))
			self.home_items.append(('folder', (name, path)))
		if all(os.path.exists(f) for f in KODI_NEEDS[self.conf['gpu']] + KODI[2:]):
			rows.append(row_box('◆', 'Kodi', 'its power menu\'s Exit comes back here' +
					    ('  ·  open GPU driver, on trial' if self.conf['gpu'] == 'open' else '')))
			self.home_items.append(('kodi', None))
		if shutil.which(TERMINAL[0]):
			rows.append(row_box('⌨', 'Terminal', 'for a keyboard  ·  Home comes back here'))
			self.home_items.append(('terminal', None))
		rows.append(row_box('↩', 'Exit to desktop'))
		self.home_items.append(('exit', None))
		focus = 0
		if self.root:
			focus = next((i for i, it in enumerate(self.home_items) if it[1] == self.root), 0)
		self.title_label.set_text('Media Center')
		self.where.set_text('')
		self.set_page('home')
		self.fill(self.home_list, rows, focus)

	@guarded
	def on_home_row(self, lb, row):
		what, data = self.home_items[row.get_index()]
		if what == 'playing':
			self.show_playing()
		elif what == 'tv':
			self.show_tv()
		elif what == 'hdmi':
			self.show_hdmi(data)
		elif what == 'folder':
			self.root = data
			self.open_folder(data[1])
		elif what == 'kodi':
			self.open_kodi()
		elif what == 'terminal':
			self.open_terminal()
		elif what == 'exit':
			self.ask_exit()

	def open_terminal(self):
		"""A terminal window over ours (maximized: the window manager's frame shows how to
		close it); we stay behind it, and Home comes back."""
		env = dict(os.environ)
		env.pop('NCPLUS_SESSION', None)
		try:
			self.children.append(subprocess.Popen(TERMINAL, cwd=os.path.expanduser('~'), env=env,
							      stdin=subprocess.DEVNULL, start_new_session=True))
		except OSError as e:
			self.toast("Can't start the terminal: %s" % (e.strerror or e))

	def open_kodi(self):
		"""Kodi full screen, we hidden: what plays stops (one player for the speakers and the
		video plane at a time), and Home is Kodi's (its own Home screen) until it ends; then
		tick brings us back. It is on vt8, so X (we) gets no keys meanwhile: Kodi has the
		remote, the volume keys too (Kodi's own volume)."""
		if self.kodi is not None and self.kodi.poll() is None:
			return
		env = dict(os.environ)
		env.pop('NCPLUS_SESSION', None)
		try:
			with open(LOG, 'ab') as out:	# ncplus-kodi's and kodi-video.py's messages
				self.kodi = subprocess.Popen(KODI, cwd=os.path.expanduser('~'), env=env,
							     stdin=subprocess.DEVNULL, stdout=out, stderr=out,
							     start_new_session=True)
		except OSError as e:
			self.kodi = None
			self.toast("Can't start Kodi: %s" % (e.strerror or e))
			return
		log('Kodi started')
		self.kodi_started = time.monotonic()
		self.stop_all()
		self.show_home()
		self.hidden = True
		self.win.hide()
		self.update_spectrum()
		if self.session:
			self.session.bind_home(False)

	def kodi_ended(self):
		rc = self.kodi.returncode
		log('Kodi ended with %s' % rc)
		self.kodi = None
		if rc and time.monotonic() - self.kodi_started < 120:
			GLib.timeout_add(1500, lambda: self.toast("Kodi didn't start (%s). Details: "
								 "~/.cache/ncplus/media.log" % rc, 8) and False)
		if self.session and not self.session.desktop_running():
			self.session.bind_home(True)
		if self.hidden and not (self.session and self.session.desktop_running()):
			self.bring_back()

	def list_folder(self, path):
		dirs, files = [], []
		with os.scandir(path) as it:
			for e in it:
				if e.name.startswith('.'):
					continue
				try:
					if e.is_dir():
						dirs.append(e.name)
					else:
						files.append(e.name)
				except OSError:
					pass
		return sorted(dirs, key=natural_key), sorted(files, key=natural_key)

	def list_async(self, path, done, failed=None, quiet=False):
		"""done(dirs, files) with the folder's listing, made in a thread: a share can take
		seconds to answer, and the remote's keys would wait for it. failed(error) if it can't
		be read (default: say so). A page change before it comes (a key) drops it; after half a
		second without it, a toast says that it is coming, unless quiet."""
		self.listing += 1
		n = self.listing
		path = os.path.normpath(path)
		wait = [None]			# the toast_id of "Opening ..."

		def finish(res):
			if wait[0] is not None and wait[0] == self.toast_id:
				self.toast_label.hide()
			if not isinstance(res, OSError):	# kept even if dropped: Back may want it
				self.listings.pop(path, None)
				self.listings[path] = res
				while len(self.listings) > LISTINGS_KEPT:
					self.listings.pop(next(iter(self.listings)))
			if n != self.listing:
				return False
			if not isinstance(res, OSError):
				done(*res)
			elif failed:
				failed(res)
			elif not quiet:
				self.toast("Can't open %s: %s" % (path, res.strerror or res))
			return False

		def work():
			try:
				res = self.list_folder(path)
			except OSError as e:
				res = e
			GLib.idle_add(finish, res)

		def slow():
			if n == self.listing:
				self.toast('Opening %s ...' % os.path.basename(path), 60, quiet=True)
				wait[0] = self.toast_id
			return False
		threading.Thread(target=work, daemon=True).start()
		if not quiet:
			GLib.timeout_add(500, slow)

	def open_folder(self, path, focus_name=None, failed=None):
		"""The folder's page: from the listing we have at once (and again if it changed by
		the time a fresh one comes), else when list_async brings it."""
		path = os.path.normpath(path)
		kept = self.listings.get(path)
		if kept is None:
			self.list_async(path, lambda d, f: self.show_folder(path, d, f, focus_name), failed)
			return

		def fresh(dirs, files):
			if (dirs, files) != kept and self.page == 'browser' and self.cwd == path:
				it = self.browse_focused()
				self.show_folder(path, dirs, files, it[1] if it else None)
		self.show_folder(path, *kept, focus_name)
		self.list_async(path, fresh, failed=lambda e: None, quiet=True)

	def show_folder(self, path, dirs, files, focus_name=None):
		self.cwd = path
		self.browse_items = [('dir', d) for d in dirs] + [(kind_of(f) or 'other', f) for f in files]
		icons = {'dir': '▸', 'audio': '♪', 'video': '▶', 'other': ''}
		rows = [row_box(icons[k], os.path.splitext(n)[0] if k in ('audio', 'video') else n,
				faint=k == 'other') for k, n in self.browse_items]
		if not rows:
			rows = [Gtk.ListBoxRow()]
			lab = Gtk.Label(label='Empty folder  (Back to go up)', xalign=0)
			lab.get_style_context().add_class('empty')
			rows[0].add(lab)
		self.title_label.set_text(ui(self.root[0] if os.path.normpath(path) == os.path.normpath(self.root[1])
					     else os.path.basename(path)))
		self.where.set_text(self.where_text(path))
		focus_name = focus_name or self.focus_memory.get(path)
		idx = next((i for i, (_, n) in enumerate(self.browse_items) if n == focus_name), 0)
		self.set_page('browser')
		self.fill(self.browse_list, rows, idx)

	def where_text(self, path):
		"""A folder as "Music  /  Album": from the top-menu entry it was opened from."""
		if self.root:
			name, root = self.root
			rel = os.path.relpath(path, root)
			if rel == '.':
				return ui(name)
			if not rel.startswith('..'):
				return ui(name + '  /  ' + rel.replace(os.sep, '  /  '))
		return ui(path)

	def browse_focused(self):
		row = self.browse_list.get_selected_row()
		if row is None or not self.browse_items:
			return None
		return self.browse_items[row.get_index()]

	def remember_focus(self):
		it = self.browse_focused()
		if it and self.cwd:
			self.focus_memory[self.cwd] = it[1]

	@guarded
	def on_browse_row(self, lb, row):
		if not self.browse_items:
			return
		kind, name = self.browse_items[row.get_index()]
		self.remember_focus()
		path = os.path.join(self.cwd, name)
		if kind == 'dir':
			self.open_folder(path)
		elif kind == 'audio':
			self.play_music(self.cwd, name)
		elif kind == 'video':
			self.play_movie(path)
		else:
			self.toast('Not a music or video file')

	def browse_up(self):
		self.remember_focus()
		if self.cwd is None or os.path.normpath(self.cwd) == os.path.normpath(self.root[1]):
			self.show_home()
		else:
			parent, name = os.path.split(os.path.normpath(self.cwd))
			self.open_folder(parent, name, failed=lambda e: self.show_home())

	def back_to_browser(self):
		if self.cwd:
			self.open_folder(self.cwd, failed=lambda e: self.show_home())
		else:
			self.show_home()

	def leave_movie(self):
		"""After a movie or a channel: back to the folder, or to the channel list."""
		if self.was_live:
			self.show_tv()
		else:
			self.back_to_browser()

	# ---- HDMI inputs --------------------------------------------------------------------------

	def build_hdmi(self):
		"""Black: the video plane shows the input in place of the whole desktop."""
		area = Gtk.DrawingArea()
		area.connect('draw', lambda w, cr: (cr.set_source_rgb(0, 0, 0), cr.paint(), False)[2])
		return area

	def set_hdmi(self, port):
		"""Show HDMI input @port (0: none). False if the driver refused."""
		p = hdmi_attr('hdmi')
		try:
			with open(p, 'w') as f:
				f.write('%d\n' % port)
		except (TypeError, OSError) as e:
			log('hdmi %d:' % port, e)
			if port:
				self.toast("Can't show HDMI %d: %s" % (port, getattr(e, 'strerror', None) or e))
			return False
		self.hdmi = port
		return True

	def show_hdmi(self, port):
		if self.player.active:
			self.stop_movie() if self.player.video else self.player.stop()
		self.set_page('hdmi')
		self.title_label.set_text('HDMI %d' % port)
		self.where.set_text('')
		self.bar.set_visible(False)
		self.win.set_focus(None)
		if not self.set_hdmi(port):
			self.show_home()
			return
		self.set_dpms(False)		# no screen blanking while an input shows
		self.toast('HDMI %d   Back returns' % port, seconds=3)

	def key_hdmi(self, key, in_bar):
		if key == 'back':
			self.set_hdmi(0)
			self.set_dpms(True)
			self.show_home()
			return True
		return True			# nothing else here: keys don't reach the hidden menus

	# ---- live TV ----------------------------------------------------------------------------

	def show_tv(self):
		self.channels = load_channels()
		rows = [row_box('▶', name) for name in self.channels]
		rows.append(row_box('⟳', 'Scanning for channels…' if self.scan else 'Scan for channels',
				    self.scan_status if self.scan else
				    'about two minutes; replaces the list' if self.channels else
				    'about two minutes', faint=bool(self.scan)))
		focus = self.channels.index(self.state['tv_channel']) \
			if self.state['tv_channel'] in self.channels else 0
		self.title_label.set_text('Live TV')
		self.where.set_text(self.scan_status if self.scan else
				    '' if self.channels else 'No channels yet: scan for them with the antenna connected')
		self.set_page('tv')
		self.fill(self.tv_list, rows, focus)

	@guarded
	def on_tv_row(self, lb, row):
		i = row.get_index()
		if i < len(self.channels):
			self.play_channel(self.channels[i])
		elif not self.scan:
			self.start_scan()

	def play_channel(self, name):
		if self.scan:
			self.toast('Wait for the channel scan to finish')
			return
		self.wake()
		self.queue, self.track = [], -1
		self.movie, self.channel = None, name
		self.state['tv_channel'] = name
		save_state(self.state)
		if not self.player.play('dvb://' + urllib.parse.quote(name), video=True):
			self.channel = None
			self.toast("Can't play %s" % name)
			return
		self.set_dpms(False)
		self.movie_t0 = time.monotonic()
		self.movie_checked = False
		self.title_label.set_text(name)
		self.where.set_text('Live TV')
		self.mv_title.set_text(name)
		self.set_page('movie')
		self.win.set_focus(None)
		self.refresh_movie()
		self.mpris.changed()

	def step_channel(self, step):
		chans = load_channels()
		if not chans:
			return
		i = chans.index(self.channel) if self.channel in chans else -step
		self.play_channel(chans[(i + step) % len(chans)])

	def start_scan(self):
		if self.player.active and self.player.video:
			self.stop_movie()
		try:
			self.scan = subprocess.Popen([sys.executable, TVSCAN], stdout=subprocess.PIPE,
						     stderr=subprocess.STDOUT, text=True, bufsize=1)
		except OSError as e:
			self.toast("Can't scan: %s" % e)
			return
		self.scan_found = 0
		self.scan_status = 'Looking for the first channel…'
		GLib.io_add_watch(self.scan.stdout, GLib.PRIORITY_DEFAULT, GLib.IO_IN | GLib.IO_HUP,
				  self.on_scan_output)
		if self.page == 'tv':
			self.show_tv()

	def on_scan_output(self, f, cond):
		line = f.readline() if cond & GLib.IO_IN else ''
		if line:
			log('tvscan:', line.rstrip())
			w = line.split(None, 4)
			if w[:1] == ['rf'] and len(w) >= 4:
				if w[3] == 'lock' and len(w) > 4:
					self.scan_found += len(w[4].split(' | '))
				self.scan_status = 'RF channel %s of 36 (%s MHz): %d TV channels found' % (
					w[1], w[2], self.scan_found)
			elif w[:1] == ['error']:
				self.toast("Can't scan: %s" % line.split(None, 1)[-1].strip(), seconds=8)
			if self.page == 'tv':
				self.where.set_text(self.scan_status)
			return True
		self.scan.wait()
		self.scan = None
		n = len(load_channels())
		self.toast('Scan done: %d channels' % n if n else
			   'No channels found: is the antenna connected?', seconds=6)
		if self.page == 'tv':
			self.show_tv()
		elif self.page == 'home':
			self.show_home()
		return False

	def key_tv(self, key, in_bar):
		if key == 'back' and not in_bar:
			self.show_home()
			return True
		return False

	# ---- music ------------------------------------------------------------------------------

	def play_music(self, folder, start_name=None):
		folder = os.path.normpath(folder)
		kept = self.listings.get(folder)
		if kept:
			self.start_music(folder, kept[1], start_name)
		else:
			self.list_async(folder, lambda d, f: self.start_music(folder, f, start_name))

	def start_music(self, folder, files, start_name):
		self.queue = [os.path.join(folder, f) for f in files if kind_of(f) == 'audio']
		if not self.queue:
			self.toast('No music in this folder')
			return
		names = [os.path.basename(p) for p in self.queue]
		self.track = names.index(start_name) if start_name in names else 0
		self.movie = None
		self.start_track()
		self.show_playing()

	def queue_len(self):
		return len(self.queue) if self.player.active and not self.player.video else 0

	def start_track(self):
		path = self.queue[self.track]
		if not self.player.play(path, video=False):
			self.toast("Can't play %s" % os.path.basename(path))
		self.np_detail.set_text(ui(path))
		self.art_from_tags = False
		self.show_art(os.path.dirname(path))
		self.viz.clear()
		if self.page == 'visual':
			self.announce_song()
		self.refresh_playing()
		self.mpris.changed()
		if self.dark:			# the song changed: show it for a moment
			self.peek()
			if self.page in ('home', 'browser'):
				self.show_playing()

	def show_art(self, folder):
		"""The folder's picture: at once if we have it, else from a thread (art_for), unless
		the tags brought one first or the song moved to another folder meanwhile."""
		if folder in self.art_cache:
			self.art.set(self.art_cache[folder])
			return
		self.art.set(None)
		if folder in self.art_pending:
			return
		self.art_pending.add(folder)

		def got(pb):
			self.art_pending.discard(folder)
			self.art_cache[folder] = pb
			if (not self.art_from_tags and 0 <= self.track < len(self.queue) and
			    os.path.dirname(self.queue[self.track]) == folder):
				self.art.set(pb)
			return False
		threading.Thread(target=lambda: GLib.idle_add(got, art_for(folder)), daemon=True).start()

	def step_track(self, d):
		if not self.queue or self.player.video:
			return
		if d < 0 and (self.player.position() or 0) > 3 * Gst.SECOND:
			self.player.seek(-10 ** 6)	# Previous after 3 s: back to the start of this one
			return
		t = self.track + d
		if 0 <= t < len(self.queue):
			self.track = t
			self.start_track()

	def now_name(self):
		if self.player.video and self.channel:
			return self.channel
		if self.player.video and self.movie:
			return ui(os.path.splitext(os.path.basename(self.movie))[0])
		if 0 <= self.track < len(self.queue):
			return ui(os.path.splitext(os.path.basename(self.queue[self.track]))[0])
		return ''

	def show_playing(self):
		if not self.queue:
			self.show_home()
			return
		if self.page == 'visual':
			self.player.want_wave = False	# until on_spectrum says what the page needs
		self.title_label.set_text('Now Playing')
		self.where.set_text(self.where_text(os.path.dirname(self.queue[self.track])))
		self.set_page('playing')
		self.win.set_focus(None)
		self.refresh_playing()

	def refresh_playing(self):
		p = self.player
		if not self.queue:
			return
		self.np_title.set_text(p.tags.get('title') or self.now_name())
		self.np_artist.set_text(p.tags.get('artist', ''))
		album = p.tags.get('album', '')
		self.np_album.set_text(('%s   ·   ' % album if album else '') +
				       'Track %d of %d' % (self.track + 1, len(self.queue)))
		self.np_state.set_text('Paused' if p.active and p.paused else
				       'Stopped' if not p.active else 'Playing')
		pos, dur = p.position(), p.duration()
		self.np_time.set_text('%s  /  %s' % (fmt_time(pos), fmt_time(dur)))
		self.np_progress.set_fraction(min(1.0, pos / dur) if pos and dur else 0.0)
		codec = ' · '.join(str(x) for x in (p.tags.get('audio-codec'),
			('%d kbit/s' % (p.tags['bitrate'] // 1000)) if p.tags.get('bitrate') else None) if x)
		self.np_detail.set_text(ui(self.queue[self.track]) + ('\n' + codec if codec else ''))

	# ---- movies -----------------------------------------------------------------------------

	def play_movie(self, path):
		self.wake()
		self.queue, self.track = [], -1
		self.movie, self.channel = path, None
		if not self.player.play(path, video=True):
			self.toast("Can't play %s" % os.path.basename(path))
			return
		self.set_dpms(False)
		self.movie_t0 = time.monotonic()
		self.movie_checked = False
		self.title_label.set_text(self.now_name())
		self.where.set_text(self.where_text(os.path.dirname(path)))
		self.mv_title.set_text(self.now_name())
		self.set_page('movie')
		self.win.set_focus(None)
		self.refresh_movie()
		self.mpris.changed()

	def refresh_movie(self):
		p = self.player
		self.mv_state.set_text('Paused' if p.paused else 'Playing')
		self.mv_time.set_text('Live' if self.channel else
				      '%s  /  %s' % (fmt_time(p.position()), fmt_time(p.duration())))

	def describe(self, r):
		codec = self.player.tags.get('video-codec')
		tracks, cur = self.player.audio_tracks(), self.player.audio_track()
		audio = ('; audio %d of %d: %s' % (cur + 1, len(tracks), tracks[cur][1])
			 if 0 <= cur < len(tracks) else '')
		return 'video %s, %s, decoded by %s, shown by %s: %s frames shown, %s dropped%s' % (
			codec or '?', r['caps'] or 'no picture format yet', ', '.join(r['decoders']) or 'nothing',
			r['sink'] or '?', r['rendered'], r['dropped'], audio)

	def step_audio(self, step):
		"""CH+/CH- in a movie: the next or previous audio track. Its language is kept for the
		next films (on_audio_changed). The desktop, and so the toast, is off while the video
		plane shows the movie: the sound itself says which track it is."""
		p = self.player
		tracks = p.audio_tracks()
		if len(tracks) < 2:
			self.toast('This movie has only one audio track' if tracks else 'No audio track')
			return
		i = (max(p.audio_track(), 0) + step) % len(tracks)
		p.set_audio_track(i)
		p.audio_chosen = True
		lang, label = tracks[i]
		if lang:
			self.state['audio_lang'] = lang
			save_state(self.state)
		self.toast('Audio %d of %d: %s' % (i + 1, len(tracks), label))

	def on_audio_changed(self):
		"""A movie's audio tracks are known (or one more was found): play the one in the
		language last chosen with CH+/CH-, if the file has it and no key chose one already."""
		p, want = self.player, self.state.get('audio_lang')
		if not (p.active and p.video and want) or p.audio_chosen:
			return False
		tracks, cur = p.audio_tracks(), p.audio_track()
		if 0 <= cur < len(tracks) and tracks[cur][0] == want:
			return False
		for i, (lang, label) in enumerate(tracks):
			if lang == want:
				p.set_audio_track(i)
				p.audio_chosen = True
				log('audio track %d of %d: %s (the language last chosen)' % (i + 1, len(tracks), label))
				break
		return False

	def check_movie(self):
		"""A few seconds in: did any frame reach the screen? If not, say why and stop, rather
		than leaving a black screen."""
		p = self.player
		if self.movie_checked or not p.active or not p.video or p.paused:
			return
		pos = p.position() or 0
		waited = time.monotonic() - self.movie_t0
		if pos < NO_PICTURE_AFTER * Gst.SECOND and waited < 3 * NO_PICTURE_AFTER:
			return
		self.movie_checked = True
		r = p.report()
		log('movie %s: %s' % (self.channel or ui(self.movie or ''), self.describe(r)))
		if r['rendered'] == 0:
			soft = [d for d in r['decoders'] if d.startswith('avdec_')]
			why = ('It is decoded on the CPU (%s), which is too slow for it: only H.264 and '
			       'MPEG-2 are decoded by the TV.' % soft[0]) if soft else (
				'No frame reached the screen: the signal may be too weak.' if self.channel else
				'No frame reached the screen.')
			self.stop_movie()
			self.leave_movie()
			self.toast('No picture from this movie (%s). %s  Details: %s' % (
				self.player.tags.get('video-codec') or 'video', why,
				LOG.replace(os.path.expanduser('~'), '~')), seconds=12)

	def stop_movie(self):
		if self.details_on:
			self.set_details(False)
		if self.player.active and self.player.video:
			log('movie stopped: %s' % self.describe(self.player.report()))
		self.player.stop()
		self.set_dpms(True)
		self.last_active = time.monotonic()	# the screen timer starts again
		self.was_live, self.channel = self.channel is not None, None
		self.mpris.changed()
		movie, self.movie = self.movie, None
		if movie:
			self.focus_memory[os.path.dirname(movie)] = os.path.basename(movie)

	def set_dpms(self, on):
		"""No screen blanking (X's DPMS, 20 idle minutes) during a movie."""
		if on == (not self.dpms_off):
			return
		try:
			subprocess.run(['xset', '+dpms' if on else '-dpms'], timeout=5, check=False)
		except (OSError, subprocess.SubprocessError) as e:
			log('xset:', e)
		self.dpms_off = not on
		try:
			if on:
				os.unlink(DPMS_FLAG)
			else:
				open(DPMS_FLAG, 'w').close()
		except OSError:
			pass

	# ---- player events ----------------------------------------------------------------------

	def on_eos(self):
		if self.player.video:
			self.stop_movie()
			self.leave_movie()
		elif self.track + 1 < len(self.queue):
			self.track += 1
			self.start_track()
		else:
			self.player.stop()
			self.mpris.changed()
			if self.page == 'visual':
				self.show_playing()
			self.refresh_playing()
			self.np_state.set_text('End of the folder')

	def on_error(self, message):
		self.toast("Can't play this: %s" % message)
		if self.page == 'movie' or self.movie or self.channel:
			self.stop_movie()
			self.leave_movie()
		elif self.track + 1 < len(self.queue):
			self.track += 1
			self.start_track()
		else:
			self.mpris.changed()
			self.refresh_playing()

	def spectrum_wanted(self):
		"""A visualizer shows: each spectrum message is 256 numbers parsed here, 20 times a
		second, for nothing on the other pages, with the screen dark or the window hidden."""
		return (not self.hidden and not self.dark and
			(self.page == 'visual' or (self.page == 'playing' and self.state['visualizer'] != 'off')))

	def update_spectrum(self):
		spec = getattr(getattr(self, 'player', None), 'spectrum', None)
		if spec is not None:
			on = self.spectrum_wanted()
			if spec.get_property('post-messages') != on:
				spec.set_property('post-messages', on)

	def on_spectrum(self, mags):
		if self.dark or self.player.paused:
			return
		if self.page == 'visual':
			self.fullviz.feed(mags)
			self.player.want_wave = True
			return
		showing = self.page == 'playing' and self.state['visualizer'] != 'off'
		if showing:
			self.viz.feed(mags)
		self.player.want_wave = showing and self.viz.style == 'scope'

	def on_wave(self, wave):
		if self.dark:
			return
		if self.page == 'visual':
			self.fullviz.set_wave(wave)
		elif self.page == 'playing':
			self.viz.set_wave(wave)

	def show_visual(self):
		"""The full-screen visuals, over the whole window (Back leaves)."""
		self.page = 'visual'
		self.win.set_focus(None)
		self.fullviz.clear()
		self.apply_fullscreen(announce=False)
		self.announce_song()
		self.paint_direct(True)
		self.fullviz.show()
		self.update_spectrum()

	def paint_direct(self, on):
		"""While the full-screen visuals cover the window, each of their frames is all GTK
		draws: not the page under them, no background first, and straight into the window
		rather than into a copy of the screen put there after (each of those a pass over
		1920x1080 that the TV's CPU makes, for every frame)."""
		self.outer.set_child_visible(not on)
		ctx = self.win.get_style_context()
		(ctx.add_class if on else ctx.remove_class)('visual')
		with warnings.catch_warnings():
			warnings.simplefilter('ignore', DeprecationWarning)
			self.win.set_double_buffered(not on)

	def apply_fullscreen(self, announce=True):
		f = self.state['fullscreen']
		if f == 'cycle':
			self.fullviz.set_pattern(self.fullviz.pattern, cycle=True)
		else:
			self.fullviz.set_pattern(f)
		if not announce:
			self.fullviz.name_until = time.monotonic() + 3

	def announce_song(self):
		p = self.player
		self.fullviz.announce(p.tags.get('title') or self.now_name(), p.tags.get('artist', ''))

	def apply_visualizer(self):
		v = self.state['visualizer']
		self.update_spectrum()
		if v == 'off':
			self.viz.hide()		# on_spectrum stops the scope's samples
			return
		if v == 'cycle':
			self.viz.set_style(self.viz.style, cycle=True)
		else:
			self.viz.set_style(v)
		self.viz.show()

	def on_tags(self):
		p = self.player
		if p.art_sample is not None and not self.art_from_tags and not p.video:
			self.art_from_tags = True
			pb = pixbuf_from_sample(p.art_sample)
			if pb:
				self.art.set(pb)
		if self.page == 'playing':
			self.refresh_playing()
		elif self.page == 'visual' and time.monotonic() < self.fullviz.song_until:
			self.announce_song()		# the title from the tags, which come after the start

	def tick(self):
		self.children = [c for c in self.children if c.poll() is None]
		if self.kodi is not None and self.kodi.poll() is not None:
			self.kodi_ended()
		if self.session:
			self.session.check()
		self.update_spectrum()
		if self.hidden:
			return True
		now = time.monotonic()
		minutes = self.state['screen_timer']
		if self.peek_until:
			if now >= self.peek_until:
				self.go_dark()
		elif (minutes and not self.dark and self.page not in ('movie', 'visual', 'hdmi')
		      and not (self.player.active and self.player.video)
		      and now - self.last_active >= minutes * 60):
			if not self.go_dark():
				self.last_active = now	# no backlight here: don't try every second
		if self.page == 'playing':
			self.refresh_playing()
		elif self.page == 'movie':
			self.refresh_movie()
			self.check_movie()
			if self.details_on:
				self.refresh_details()
		return True

	def tick_clock(self):
		self.clock.set_text(time.strftime('%H:%M'))
		return True

	# ---- keys -------------------------------------------------------------------------------

	def on_key(self, win, ev):
		key = KEYCODES.get(ev.hardware_keycode)
		self.touched = True
		self.last_active = time.monotonic()
		if self.dark:
			self.wake()		# any key lights the screen, and does only that
			return True
		self.peek_until = 0		# lit for a song change: a key keeps it lit
		if key is None:
			return False
		if key in BINDABLE:
			self.colour_key(key)
			return True
		if key in ('volup', 'voldown', 'mute'):
			if self.session:	# taken for the whole screen, unless Keybinder couldn't
				self.session.volume.key(key)
			return bool(self.session)	# on the desktop the panel's plugin has them
		focus = win.get_focus()
		in_bar = focus is not None and focus.get_parent() is self.bar
		if in_bar and key in ('up', 'back'):
			self.focus_page()
			return True
		if key == 'home':
			self.home_key()
			return True
		if key == 'exit':
			self.ask_exit()
			return True
		if key == 'info':
			if self.page == 'playing':
				self.np_detail.set_visible(not self.np_detail.get_visible())
			elif self.page == 'visual':
				self.announce_song()
			elif self.page == 'movie' and self.player.active:
				self.set_details(not self.details_on)
			return True
		if key in ('pause', 'playpause') or (key == 'play' and self.page in ('playing', 'visual', 'movie')):
			self.mpris_method('PlayPause' if key != 'pause' else 'Pause', ())
			return True
		if key == 'stop':
			self.mpris_method('Stop', ())
			return True
		handler = getattr(self, 'key_' + self.page)
		return bool(handler(key, in_bar))

	def home_key(self):
		if self.page == 'movie':
			self.stop_movie()
		if self.page == 'hdmi':
			self.set_dpms(True)
		self.show_home()

	def key_home(self, key, in_bar):
		if key == 'back' and not in_bar:
			if self.player.active and not self.player.video:
				self.show_playing()
			return True
		if key in ('rew', 'prev', 'pgup') and self.queue_len():
			self.step_track(-1)
			return True
		if key in ('ff', 'next', 'pgdn') and self.queue_len():
			self.step_track(1)
			return True
		return False

	def key_browser(self, key, in_bar):
		if key == 'back':
			self.browse_up()
			return True
		if key == 'play' and not in_bar:
			it = self.browse_focused()
			if it and it[0] == 'dir':
				self.remember_focus()
				self.play_music(os.path.join(self.cwd, it[1]))
			elif it:
				self.on_browse_row(self.browse_list, self.browse_list.get_selected_row())
			return True
		if key in ('rew', 'prev'):
			self.step_track(-1)
			return True
		if key in ('ff', 'next'):
			self.step_track(1)
			return True
		return False

	def key_playing(self, key, in_bar):
		if in_bar:
			return False
		if key == 'back':
			self.back_to_browser()
		elif key == 'ok':
			self.mpris_method('PlayPause', ())
		elif key in ('left', 'right'):
			self.player.seek(-10 if key == 'left' else 10)
			GLib.timeout_add(300, lambda: (self.refresh_playing(), False)[1])
		elif key in ('rew', 'prev', 'pgup'):
			self.step_track(-1)
		elif key in ('ff', 'next', 'pgdn'):
			self.step_track(1)
		elif key == 'down':
			self.focus_bar()
		elif key == 'up' and self.player.active:
			self.show_visual()
		elif key == 'play' and not self.player.active:
			self.start_track()
		return True

	def key_visual(self, key, in_bar):
		if key == 'back':
			self.show_playing()
		elif key == 'ok':
			self.mpris_method('PlayPause', ())
		elif key in ('left', 'right'):
			self.player.seek(-10 if key == 'left' else 10)
		elif key in ('rew', 'prev', 'pgup'):
			self.step_track(-1)
		elif key in ('ff', 'next', 'pgdn'):
			self.step_track(1)
		elif key in ('up', 'down'):
			self.fullviz.step(1 if key == 'down' else -1)
			if self.state['fullscreen'] != 'cycle':	# a pattern of its own: keep it
				self.state['fullscreen'] = self.fullviz.pattern
				save_state(self.state)
		return True

	def key_movie(self, key, in_bar):
		if in_bar:
			return False
		if self.details_on and (key == 'back' or (key == 'ok' and not self.channel)):
			self.set_details(False)
			return True
		steps = {'left': -10, 'right': 10, 'down': -60, 'up': 60, 'rew': -30, 'ff': 30}
		if self.channel:		# live TV: CH+/CH- the channel, Up/Down the audio track
			if key == 'back':
				self.stop_movie()
				self.leave_movie()
			elif key in ('pgup', 'pgdn', 'next', 'prev'):
				self.step_channel(1 if key in ('pgup', 'next') else -1)
			elif key in ('up', 'down'):
				self.step_audio(1 if key == 'up' else -1)
			return True
		if key == 'back':
			self.stop_movie()
			self.back_to_browser()
		elif key == 'ok':
			self.mpris_method('PlayPause', ())
		elif key in steps:
			self.player.seek(steps[key])
		elif key in ('pgup', 'pgdn'):
			self.step_audio(1 if key == 'pgup' else -1)
		return True

	def key_confirm(self, key, in_bar):
		if key == 'back':
			self.cancel_confirm()
			return True
		return False

	def focus_page(self):
		if self.page == 'home':
			r = self.home_list.get_selected_row()
			(r or self.home_list).grab_focus()
		elif self.page == 'browser':
			r = self.browse_list.get_selected_row()
			(r or self.browse_list).grab_focus()
		elif self.page == 'tv':
			r = self.tv_list.get_selected_row()
			(r or self.tv_list).grab_focus()
		else:
			self.win.set_focus(None)

	def focus_bar(self):
		for colour, _ in COLOURS:
			b = self.bar_buttons[colour][0]
			if b.get_visible():
				b.grab_focus()
				return

	def mpris_method(self, method, params):
		p = self.player
		if method in ('PlayPause', 'Play', 'Pause', 'Stop', 'Next', 'Previous'):
			self.last_active = time.monotonic()	# the remote's media keys come this way
			self.wake()
		if method in ('PlayPause', 'Play', 'Pause') and self.channel:
			pass			# live TV doesn't pause
		elif method in ('PlayPause', 'Play', 'Pause'):
			if p.active and (method == 'PlayPause' or (method == 'Play') == p.paused):
				p.toggle()
			elif not p.active and method != 'Pause' and self.queue:
				self.start_track()
		elif method == 'Stop':
			if self.page == 'movie' or p.video:
				self.stop_movie()
				self.leave_movie()
			else:
				p.stop()
		elif method == 'Next':
			self.step_track(1)
		elif method == 'Previous':
			self.step_track(-1)
		elif method == 'Seek' and params:
			p.seek(params[0] / 1e6)
		elif method == 'Raise':
			self.bring_back()
		elif method == 'Quit':
			self.quit_app()
		self.mpris.changed()
		if p.paused or not p.active:
			self.viz.clear()
		if self.page == 'visual':	# the picture stops with the sound: say why
			self.fullviz.name = 'Paused' if p.paused else ''
			self.fullviz.name_until = float('inf') if p.paused else 0
			self.fullviz.queue_draw()
		if self.page == 'playing':
			self.refresh_playing()
		elif self.page == 'movie':
			self.refresh_movie()

	# ---- actions (colour keys) --------------------------------------------------------------

	def update_bar(self):
		for colour, (b, lab, rgb) in self.bar_buttons.items():
			action = self.conf['keys'].get(colour, 'none')
			text = ACTIONS.get(action)
			if action == 'screentimer':
				m = self.state['screen_timer']
				text = 'Screen timer: %s' % ('%d min' % m if m else 'off')
			elif action == 'visualizer':
				text = 'Visualizer: %s' % VIZ_NAMES[self.state['visualizer']]
			if text:
				lab.set_markup('<span foreground="%s">●</span>  %s' % (rgb, GLib.markup_escape_text(text)))
				b.show()
				b.get_child().show()
			else:
				b.hide()

	def colour_key(self, key):
		action = self.conf['keys'].get(key, 'none')
		getattr(self, 'act_' + action)()

	def act_none(self):
		pass

	def act_backlight(self):
		if not self.go_dark():
			self.toast("Can't switch the screen off here")

	def act_screentimer(self):
		m = self.state['screen_timer']
		i = SCREEN_TIMES.index(m) if m in SCREEN_TIMES else 0
		m = SCREEN_TIMES[(i + 1) % len(SCREEN_TIMES)]
		self.state['screen_timer'] = m
		save_state(self.state)
		self.last_active = time.monotonic()
		self.update_bar()
		self.toast('The screen turns off after %d minutes without a key' % m if m else
			   'Screen timer off')

	def act_visualizer(self):
		if self.page == 'visual':
			f = self.state['fullscreen']
			self.state['fullscreen'] = FULL_CHOICES[(FULL_CHOICES.index(f) + 1) % len(FULL_CHOICES)]
			save_state(self.state)
			if self.state['fullscreen'] == 'cycle':	# from the pattern showing
				self.fullviz.set_pattern(self.fullviz.pattern, cycle=True)
			else:
				self.apply_fullscreen()
			return
		v = self.state['visualizer']
		v = VIZ_CHOICES[(VIZ_CHOICES.index(v) + 1) % len(VIZ_CHOICES)]
		self.state['visualizer'] = v
		save_state(self.state)
		self.apply_visualizer()
		self.update_bar()
		self.toast('Visualizer: %s' % {'cycle': 'a new one every %d seconds' % VIZ_CYCLE,
					       'off': 'off'}.get(v, VIZ_NAMES[v]))

	def act_exit(self):
		self.ask_exit()

	def act_home(self):
		if self.page == 'movie':
			self.stop_movie()
		self.show_home()

	def act_livetv(self):
		if self.page == 'movie':
			self.stop_movie()
		if os.path.exists(DVB_ADAPTER):
			self.show_tv()
		else:
			self.toast('No TV tuner here')

	def act_playpause(self):
		self.mpris_method('PlayPause', ())

	def go_dark(self):
		self.peek_until = 0
		if not self.dark and self.backlight.set(False):
			self.dark = True
			self.update_spectrum()
		return self.dark

	def wake(self):
		self.peek_until = 0
		if self.dark:
			self.backlight.set(True)
			self.dark = False
			self.update_spectrum()

	def peek(self):
		"""Light a dark screen for PEEK seconds."""
		if self.dark and self.backlight.set(True):
			self.dark = False
			self.peek_until = time.monotonic() + PEEK
			self.update_spectrum()

	def ask_exit(self):
		if self.page == 'confirm':
			return
		self.before_confirm = 'playing' if self.page == 'visual' else self.page
		if self.page == 'movie':
			self.stop_movie()
			self.before_confirm = 'browser'
		self.title_label.set_text('Media Center')
		self.where.set_text('')
		self.set_page('confirm')
		self.confirm_yes.grab_focus()

	def cancel_confirm(self):
		prev = getattr(self, 'before_confirm', 'home')
		if prev == 'browser':
			self.back_to_browser()
		elif prev == 'playing':
			self.show_playing()
		else:
			self.show_home()

	def stop_all(self):
		if self.scan:
			self.scan.terminate()
		if self.hdmi:
			self.set_hdmi(0)
		if getattr(self, 'player', None):
			self.player.stop()
			self.mpris.changed()
		self.set_dpms(True)
		self.wake()

	def leave(self):
		"""Exit: what plays stops and the window hides, but we stay, so that Home brings us
		back at once (Python and GTK take seconds to start on the TV). In our own session the
		desktop starts."""
		self.stop_all()
		self.show_home()		# where Home comes back to; and the spectrum stops
		self.hidden = True
		self.win.hide()
		self.update_spectrum()
		if self.session:
			try:
				ok = self.session.start_desktop()
			except Exception as e:	# noqa: BLE001	a hidden window and nothing else: a black TV
				log('desktop:', e)
				ok = False
			if not ok:
				self.bring_back()
				self.toast("Can't start the desktop")

	def quit_app(self):
		self.stop_all()
		if self.session:
			self.session.stop()
		self.quit()

	def toast(self, text, seconds=4, quiet=False):
		text = ui(text)
		if not quiet:
			log(text)
		self.toast_label.set_text(text)
		self.toast_label.show()
		self.toast_id += 1
		n = self.toast_id
		GLib.timeout_add_seconds(seconds, lambda: (self.toast_id == n and self.toast_label.hide(), False)[1])


def wait_for_rclocal():
	"""At login: rc.local's media_* lines decide whether to start. netcast-rclocal empties
	/run/ncplus-media.conf before it runs rc.local; give it up to a minute to get there."""
	if not os.path.exists(RCLOCAL):
		return
	end = time.monotonic() + 60
	while not os.path.exists(CONF) and time.monotonic() < end:
		time.sleep(1)
	time.sleep(3)		# the media_* lines are usually at the top: let it get past them


def main():
	if '--autostart' in sys.argv[1:] or '--session' in sys.argv[1:]:
		wait_for_rclocal()
		if not load_conf()['autostart']:	# --session: media-session starts Xfce then
			log('media_center off in rc.local: not starting')
			return 0
	Gst.init(None)
	start_log()
	return MediaCenter().run(sys.argv)


if __name__ == '__main__':
	sys.exit(main())
