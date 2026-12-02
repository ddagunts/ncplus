#!/usr/bin/python3
"""ncplus-media: the Media Center, a full-screen music and movie player for the TV's remote.

Run it as /usr/local/bin/ncplus-media: that wrapper turns the panel back on however this
program ends. One copy runs; starting it again (desktop icon, the remote's Home key) brings the
running one to the front, on its top menu.

    ncplus-media               start, or show the running one
    ncplus-media --autostart   at login (/etc/xdg/autostart): waits for rc.local's settings
                               and does nothing if rc.local said "media_center off"

Settings: /run/ncplus-media.conf ($NCPLUS_MEDIA_CONF), written by the media_* helpers that
rc.local can call (/usr/local/lib/ncplus/rclocal-helpers.sh). One tab-separated setting per line:
    autostart  on|off
    folder     <name>  <path>                          (none: /mnt/share and /mnt)
    key        red|green|yellow|blue|guide|tv|favourites  <action>   (ACTIONS below)
The screen timer's setting is kept in ~/.config/ncplus/media-state.

Playback is GStreamer's playbin, as in Parole: H.264 is decoded by mt5398-vdec and shown full
screen on the video plane by netcastsink (the kernel turns the desktop off meanwhile, so
nothing of this window shows over a movie); music goes to PipeWire.

Keys are matched by X key code (evdev code + 8), the remote's keymap being lg-micom-ir.c.
The panel's volume plugin grabs the media keys (Play, ...) and sends them to MPRIS players,
so the player is also on D-Bus as org.mpris.MediaPlayer2.ncplus_media.
"""
import os
import re
import subprocess
import sys
import time

import gi
gi.require_version('Gdk', '3.0')
gi.require_version('Gtk', '3.0')
gi.require_version('Gst', '1.0')
from gi.repository import Gdk, Gio, GLib, Gst, Gtk, Pango  # noqa: E402

CONF = os.environ.get('NCPLUS_MEDIA_CONF', '/run/ncplus-media.conf')
RCLOCAL = '/mnt/stick/rc.local'
APP_ID = 'org.ncplus.Media'
DPMS_FLAG = os.path.join(os.environ.get('XDG_RUNTIME_DIR', '/tmp'), 'ncplus-media.dpms')
STATE = os.path.join(os.environ.get('XDG_CONFIG_HOME') or os.path.expanduser('~/.config'),
		     'ncplus', 'media-state')
SCREEN_TIMES = [0, 5, 10, 15, 30]	# screen timer choices, minutes without a key (0: off)
PEEK = 30			# a dark screen lights for this many seconds when the song changes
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
	67: 'red', 68: 'green', 69: 'yellow', 70: 'blue',	# F1-F4
	191: 'info', 192: 'guide', 193: 'tv', 194: 'favourites',	# F13-F16
}
COLOURS = [('red', '#e5534b'), ('green', '#57ab5a'), ('yellow', '#e0b03a'), ('blue', '#4a8fe7')]
BINDABLE = [c for c, _ in COLOURS] + ['guide', 'tv', 'favourites']
DEFAULT_KEYS = {'red': 'backlight', 'green': 'screentimer', 'blue': 'exit'}

# action name -> button label; what each does is MediaCenter.act_<name>
ACTIONS = {
	'backlight': 'Screen off',
	'screentimer': 'Screen timer',	# off, 5, 10, 15, 30 min: the button shows which
	'exit': 'Exit to desktop',
	'home': 'Top menu',
	'playpause': 'Play / Pause',
	'none': None,
}

CSS = b"""
window, .page { background-color: #0d1117; color: #e6edf3; }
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
.np-title { font-size: 60px; font-weight: bold; }
.np-artist { font-size: 40px; color: #c9d1d9; }
.np-album { font-size: 32px; color: #9aa4ae; }
.np-time { font-size: 32px; color: #c9d1d9; }
.np-state { font-size: 32px; color: #e0b03a; font-weight: bold; }
.np-detail { font-size: 24px; color: #8b949e; }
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
	c = {'autostart': True, 'folders': [], 'keys': dict(DEFAULT_KEYS)}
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
	if not c['folders']:
		c['folders'] = default_folders()
	return c


def default_folders(share='/mnt/share', drives='/mnt'):
	"""/mnt/share (what rc.local mounts) and all of /mnt."""
	return [('Share', share), ('All drives', drives)]


def load_state():
	st = {'screen_timer': 0}
	try:
		with open(STATE, encoding='utf-8') as f:
			for ln in f.read().splitlines():
				k, _, v = ln.partition('\t')
				if k == 'screen_timer' and v.isdecimal() and int(v) in SCREEN_TIMES:
					st[k] = int(v)
	except OSError:
		pass
	return st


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
		bus = self.pb.get_bus()
		bus.add_signal_watch()
		bus.connect('message', self.on_message)

	def play(self, path, video):
		self.pb.set_state(Gst.State.NULL)
		self.video = video
		self.tags = {}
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
		self.pb.set_property('uri', Gst.filename_to_uri(path))
		self.paused = False
		self.active = True
		if self.pb.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
			self.active = False
			return False
		return True

	def stop(self):
		self.pb.set_state(Gst.State.NULL)
		self.active = False
		self.paused = False

	def toggle(self):
		if not self.active:
			return
		self.paused = not self.paused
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

	def on_message(self, bus, msg):
		t = msg.type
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
			self.app.on_tags()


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
		self.dpms_off = False
		self.conf = load_conf()
		self.backlight = Backlight()
		self.queue = []			# music: the audio files of one folder
		self.track = -1
		self.movie = None
		self.root = None		# (name, path) of the folder opened from the top menu
		self.cwd = None
		self.focus_memory = {}		# folder -> name of the row last focused in it
		self.page = 'home'
		self.toast_id = 0

	# ---- start ------------------------------------------------------------------------------

	def do_command_line(self, cl):
		args = cl.get_arguments()[1:]
		if self.win is None:
			self.autostarted = '--autostart' in args
			self.build()
			self.player = Player(self)
			self.mpris = Mpris(self)
			self.win.show_all()		# first: a hidden row can't take the focus
			if not os.environ.get('NCPLUS_MEDIA_WINDOW'):	# no mouse pointer over it
				gw = self.win.get_window()
				gw.set_cursor(Gdk.Cursor.new_for_display(gw.get_display(), Gdk.CursorType.BLANK_CURSOR))
			self.show_home()
			if self.autostarted:
				GLib.timeout_add_seconds(2, self.watch_conf, time.monotonic() + 120)
		else:
			self.win.present()
			self.wake()
			if self.page == 'movie':
				self.stop_movie()
			self.show_home()
		return EXIT_REMOTE if cl.get_is_remote() else 0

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
		win.connect('delete-event', lambda *a: (self.quit_app(), True)[1])

		overlay = Gtk.Overlay()
		win.add(overlay)
		outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
		outer.get_style_context().add_class('page')
		overlay.add(outer)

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
		outer.pack_start(self.stack, True, True, 0)

		self.home_list, sw = self.make_list(self.on_home_row)
		self.stack.add_named(sw, 'home')
		self.browse_list, sw = self.make_list(self.on_browse_row)
		self.stack.add_named(sw, 'browser')
		self.stack.add_named(self.build_playing(), 'playing')
		self.stack.add_named(self.build_movie(), 'movie')
		self.stack.add_named(self.build_confirm(), 'confirm')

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
		self.toast_label.get_style_context().add_class('toast')
		self.toast_label.set_halign(Gtk.Align.CENTER)
		self.toast_label.set_valign(Gtk.Align.END)
		self.toast_label.set_no_show_all(True)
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
			lab.set_max_width_chars(48)
		else:
			lab.set_ellipsize(Pango.EllipsizeMode.END)
		return lab

	def build_playing(self):
		box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
		box.set_valign(Gtk.Align.CENTER)
		box.set_margin_start(160)
		box.set_margin_end(160)
		self.np_state = self.label('np-state')
		self.np_title = self.label('np-title', wrap=True)
		self.np_artist = self.label('np-artist')
		self.np_album = self.label('np-album')
		self.np_progress = Gtk.ProgressBar()
		self.np_progress.set_margin_top(24)
		self.np_time = self.label('np-time')
		self.np_detail = self.label('np-detail', wrap=True)
		self.np_detail.set_no_show_all(True)
		hint = self.label('hint', 'OK pause   ◀ ▶ seek   CH +/− or ⏪ ⏩ track   '
				  'Back browse   Info details')
		hint.set_margin_top(36)
		for w in (self.np_state, self.np_title, self.np_artist, self.np_album, self.np_progress,
			  self.np_time, self.np_detail, hint):
			box.pack_start(w, False, False, 0)
		return box

	def build_movie(self):
		box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
		box.set_valign(Gtk.Align.CENTER)
		box.set_margin_start(160)
		box.set_margin_end(160)
		self.mv_state = self.label('np-state')
		self.mv_title = self.label('np-title', wrap=True)
		self.mv_time = self.label('np-time')
		hint = self.label('hint', 'OK pause   ◀ ▶ 10 s   ▲ ▼ 1 min   '
				  '⏪ ⏩ 30 s   Back stop', wrap=True)
		hint.set_margin_top(36)
		for w in (self.mv_state, self.mv_title, self.mv_time, hint):
			box.pack_start(w, False, False, 0)
		return box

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
		self.confirm_yes.connect('clicked', lambda b: self.quit_app())
		self.confirm_no = Gtk.Button(label='Cancel')
		self.confirm_no.connect('clicked', lambda b: self.cancel_confirm())
		row.pack_start(self.confirm_yes, False, False, 0)
		row.pack_start(self.confirm_no, False, False, 0)
		box.pack_start(row, False, False, 0)
		return box

	# ---- pages ------------------------------------------------------------------------------

	def set_page(self, name):
		self.page = name
		self.stack.set_visible_child_name(name)
		self.bar.set_visible(name != 'confirm')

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
		for name, path in self.conf['folders']:
			rows.append(row_box('▸', name, path))
			self.home_items.append(('folder', (name, path)))
		rows.append(row_box('⏻', 'Exit to desktop'))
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
		elif what == 'folder':
			self.root = data
			self.open_folder(data[1])
		elif what == 'exit':
			self.ask_exit()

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

	def open_folder(self, path, focus_name=None):
		try:
			dirs, files = self.list_folder(path)
		except OSError as e:
			self.toast("Can't open %s: %s" % (path, e.strerror or e))
			return False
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
		return True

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
			if not self.open_folder(parent, name):
				self.show_home()

	def back_to_browser(self):
		if self.cwd and self.open_folder(self.cwd):
			return
		self.show_home()

	# ---- music ------------------------------------------------------------------------------

	def play_music(self, folder, start_name=None):
		try:
			_, files = self.list_folder(folder)
		except OSError as e:
			self.toast("Can't open %s: %s" % (folder, e.strerror or e))
			return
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
		self.refresh_playing()
		self.mpris.changed()
		if self.dark:			# the song changed: show it for a moment
			self.peek()
			if self.page in ('home', 'browser'):
				self.show_playing()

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
		if self.player.video and self.movie:
			return ui(os.path.splitext(os.path.basename(self.movie))[0])
		if 0 <= self.track < len(self.queue):
			return ui(os.path.splitext(os.path.basename(self.queue[self.track]))[0])
		return ''

	def show_playing(self):
		if not self.queue:
			self.show_home()
			return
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
		self.movie = path
		if not self.player.play(path, video=True):
			self.toast("Can't play %s" % os.path.basename(path))
			return
		self.set_dpms(False)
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
		self.mv_time.set_text('%s  /  %s' % (fmt_time(p.position()), fmt_time(p.duration())))

	def stop_movie(self):
		self.player.stop()
		self.set_dpms(True)
		self.last_active = time.monotonic()	# the screen timer starts again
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
			self.back_to_browser()
		elif self.track + 1 < len(self.queue):
			self.track += 1
			self.start_track()
		else:
			self.player.stop()
			self.mpris.changed()
			self.refresh_playing()
			self.np_state.set_text('End of the folder')

	def on_error(self, message):
		self.toast("Can't play this: %s" % message)
		if self.page == 'movie' or self.movie:
			self.stop_movie()
			self.back_to_browser()
		elif self.track + 1 < len(self.queue):
			self.track += 1
			self.start_track()
		else:
			self.mpris.changed()
			self.refresh_playing()

	def on_tags(self):
		if self.page == 'playing':
			self.refresh_playing()

	def tick(self):
		now = time.monotonic()
		minutes = self.state['screen_timer']
		if self.peek_until:
			if now >= self.peek_until:
				self.go_dark()
		elif (minutes and not self.dark and self.page != 'movie'
		      and not (self.player.active and self.player.video)
		      and now - self.last_active >= minutes * 60):
			if not self.go_dark():
				self.last_active = now	# no backlight here: don't try every second
		if self.page == 'playing':
			self.refresh_playing()
		elif self.page == 'movie':
			self.refresh_movie()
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
		focus = win.get_focus()
		in_bar = focus is not None and focus.get_parent() is self.bar
		if in_bar and key in ('up', 'back'):
			self.focus_page()
			return True
		if key == 'home':
			if self.page == 'movie':
				self.stop_movie()
			self.show_home()
			return True
		if key == 'exit':
			self.ask_exit()
			return True
		if key == 'info':
			if self.page == 'playing':
				self.np_detail.set_visible(not self.np_detail.get_visible())
			return True
		if key in ('pause', 'playpause') or (key == 'play' and self.page in ('playing', 'movie')):
			self.mpris_method('PlayPause' if key != 'pause' else 'Pause', ())
			return True
		if key == 'stop':
			self.mpris_method('Stop', ())
			return True
		handler = getattr(self, 'key_' + self.page)
		return bool(handler(key, in_bar))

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
		elif key == 'play' and not self.player.active:
			self.start_track()
		return True

	def key_movie(self, key, in_bar):
		if in_bar:
			return False
		steps = {'left': -10, 'right': 10, 'down': -60, 'up': 60, 'rew': -30, 'ff': 30}
		if key == 'back':
			self.stop_movie()
			self.back_to_browser()
		elif key == 'ok':
			self.mpris_method('PlayPause', ())
		elif key in steps:
			self.player.seek(steps[key])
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
		if method in ('PlayPause', 'Play', 'Pause'):
			if p.active and (method == 'PlayPause' or (method == 'Play') == p.paused):
				p.toggle()
			elif not p.active and method != 'Pause' and self.queue:
				self.start_track()
		elif method == 'Stop':
			if self.page == 'movie' or p.video:
				self.stop_movie()
				self.back_to_browser()
			else:
				p.stop()
		elif method == 'Next':
			self.step_track(1)
		elif method == 'Previous':
			self.step_track(-1)
		elif method == 'Seek' and params:
			p.seek(params[0] / 1e6)
		elif method == 'Raise':
			self.win.present()
		elif method == 'Quit':
			self.quit_app()
		self.mpris.changed()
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

	def act_exit(self):
		self.ask_exit()

	def act_home(self):
		if self.page == 'movie':
			self.stop_movie()
		self.show_home()

	def act_playpause(self):
		self.mpris_method('PlayPause', ())

	def go_dark(self):
		self.peek_until = 0
		if not self.dark and self.backlight.set(False):
			self.dark = True
		return self.dark

	def wake(self):
		self.peek_until = 0
		if self.dark:
			self.backlight.set(True)
			self.dark = False

	def peek(self):
		"""Light a dark screen for PEEK seconds."""
		if self.dark and self.backlight.set(True):
			self.dark = False
			self.peek_until = time.monotonic() + PEEK

	def ask_exit(self):
		if self.page == 'confirm':
			return
		self.before_confirm = self.page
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

	def quit_app(self):
		if getattr(self, 'player', None):
			self.player.stop()
		self.set_dpms(True)
		self.wake()
		self.quit()

	def toast(self, text):
		text = ui(text)
		log(text)
		self.toast_label.set_text(text)
		self.toast_label.show()
		self.toast_id += 1
		n = self.toast_id
		GLib.timeout_add_seconds(4, lambda: (self.toast_id == n and self.toast_label.hide(), False)[1])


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
	if '--autostart' in sys.argv[1:]:
		wait_for_rclocal()
		if not load_conf()['autostart']:
			log('media_center off in rc.local: not starting')
			return 0
	Gst.init(None)
	return MediaCenter().run(sys.argv)


if __name__ == '__main__':
	sys.exit(main())
