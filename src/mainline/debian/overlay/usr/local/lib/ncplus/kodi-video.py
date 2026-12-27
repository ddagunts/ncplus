#!/usr/bin/python3 -I
"""kodi-video.py SOCKET: plays the video files Kodi hands over, as the Media Center does.

Kodi runs in its own armel root (ncplus-kodi), where its player decodes video on the CPU:
too slow for HD. Its playercorefactory.xml gives video files to kodi-play instead, which
sends the path here, over SOCKET (in /run, which the root shares), and waits for one line
back: "end" (the film ended), "stopped" (Back or Stop) or "error <why>". We play it with
playbin, video and audio only: mt5398-vdec decodes H.264 and MPEG-2, netcastsink shows the
picture on the video plane, and while it streams the kernel switches the desktop plane, on
which Kodi draws, off. Sound goes to PipeWire.

While a film plays, the remote (and any keyboard) is ours: Kodi gets no keys until it ends.
Kodi grabs them (EVIOCGRAB, in its libinput's open_restricted) and has no way to let go, so we
take a duplicate of its file (pidfd_getfd: same user, no Yama), release its grab through it,
grab our own, and at the end give Kodi its grab back.
    OK, Play/Pause    pause / play         Left / Right     10 s back / on
    Down / Up         60 s back / on       << / >>          30 s back / on
    Back, Stop, Exit, Home                 stop (back to Kodi)
    Vol+ / Vol- / Mute                     the speakers' volume (wpctl), as in the Media Center
Nothing is drawn over the film (the desktop plane is off), so there is no on-screen display.

ncplus-kodi starts this as the desktop user before Kodi, and stops it after.
"""
import ctypes
import fcntl
import os
import socket
import stat
import struct
import subprocess
import sys
import time
import traceback

import gi
gi.require_version('Gst', '1.0')
from gi.repository import GLib, Gst

EVIOCGRAB = 0x40044590			# _IOW('E', 0x90, int)
EV_KEY = 1
SYS_PIDFD_GETFD = 438			# the same number on every architecture
libc = ctypes.CDLL(None, use_errno=True)
EVENT = struct.Struct('@llHHi')		# struct input_event: timeval, type, code, value
VOLUME_STEP = 5

# evdev key codes: the remote's (src/mainline/kernel/drivers/media/rc/lg-micom-ir.c) and a
# keyboard's same keys, as media.py's KEYCODES has them
KEYS = {
	28: 'ok', 96: 'ok', 57: 'playpause', 164: 'playpause', 207: 'play', 119: 'pause',
	105: 'left', 106: 'right', 108: 'down', 103: 'up', 168: 'rew', 208: 'ff',
	1: 'stop', 14: 'stop', 128: 'stop', 174: 'stop', 172: 'stop',
	113: 'mute', 114: 'voldown', 115: 'volup',
}
STEPS = {'left': -10, 'right': 10, 'down': -60, 'up': 60, 'rew': -30, 'ff': 30}


def log(*a):
	print('kodi-video:', *a, file=sys.stderr, flush=True)


def keyboards():
	"""/dev/input/eventN of every device with a kbd handler (the remote, USB keyboards)."""
	devs = []
	try:
		with open('/proc/bus/input/devices') as f:
			blocks = f.read().split('\n\n')
	except OSError:
		return devs
	for b in blocks:
		for line in b.splitlines():
			if line.startswith('H: Handlers='):
				h = line.split('=', 1)[1].split()
				if 'kbd' in h:
					devs += ['/dev/input/' + x for x in h if x.startswith('event')]
	return devs


def borrow_grabs(rdevs):
	"""Kodi's files on the devices rdevs, duplicated, its grab released: the duplicates."""
	fds = []
	me = os.getuid()
	for pid in os.listdir('/proc'):
		try:
			if not pid.isdigit() or os.stat('/proc/' + pid).st_uid != me:
				continue
			with open('/proc/%s/comm' % pid) as f:
				if f.read().strip() != 'kodi.bin':
					continue
			pidfd = os.pidfd_open(int(pid))
		except OSError:
			continue
		try:
			for n in os.listdir('/proc/%s/fd' % pid):
				try:
					st = os.stat('/proc/%s/fd/%s' % (pid, n))
				except OSError:
					continue
				if not stat.S_ISCHR(st.st_mode) or st.st_rdev not in rdevs:
					continue
				fd = libc.syscall(SYS_PIDFD_GETFD, pidfd, int(n), 0)
				if fd < 0:
					log("can't borrow Kodi's fd %s: %s" % (n, os.strerror(ctypes.get_errno())))
					continue
				try:
					fcntl.ioctl(fd, EVIOCGRAB, 0)
				except OSError:
					pass		# it had no grab
				fds.append(fd)
		finally:
			os.close(pidfd)
	return fds


def return_grabs(fds):
	for fd in fds:
		try:
			fcntl.ioctl(fd, EVIOCGRAB, 1)
		except OSError:
			pass
		os.close(fd)


class Film:
	"""One file on the video plane, for one client."""

	def __init__(self, server, conn, path):
		self.server = server
		self.conn = conn
		self.path = path
		self.done = False
		self.paused = False
		self.inputs = []
		self.kodi_grabs = []
		self.t0 = time.monotonic()
		self.started = False
		self.pb = Gst.ElementFactory.make('playbin')
		self.pb.set_property('flags', 0x3)	# video + audio: nothing between decoder and plane
		self.pb.set_property('video-sink', Gst.ElementFactory.make('netcastsink')
				     or Gst.ElementFactory.make('autovideosink'))
		self.pb.set_property('uri', path if '://' in path else Gst.filename_to_uri(path))
		bus = self.pb.get_bus()
		bus.add_signal_watch()
		self.bus_id = bus.connect('message', self.on_message)
		self.conn_id = GLib.io_add_watch(conn.fileno(), GLib.PRIORITY_DEFAULT,
						 GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR, self.on_conn)
		self.grab()
		log('playing', path)
		if self.pb.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
			GLib.idle_add(self.finish, 'error the player did not start')

	def grab(self):
		devs = keyboards()
		rdevs = set()
		for dev in devs:
			try:
				rdevs.add(os.stat(dev).st_rdev)
			except OSError:
				pass
		self.kodi_grabs = borrow_grabs(rdevs)
		for dev in devs:
			try:
				fd = os.open(dev, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
			except OSError as e:
				log("can't open %s: %s" % (dev, e.strerror))
				continue
			try:
				fcntl.ioctl(fd, EVIOCGRAB, 1)
			except OSError as e:
				log("can't grab %s: %s" % (dev, e.strerror))
			wid = GLib.io_add_watch(fd, GLib.PRIORITY_DEFAULT, GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR,
						self.on_input)
			self.inputs.append((fd, wid))

	def ungrab(self):
		for fd, wid in self.inputs:
			GLib.source_remove(wid)
			try:
				fcntl.ioctl(fd, EVIOCGRAB, 0)
			except OSError:
				pass
			os.close(fd)
		self.inputs = []
		return_grabs(self.kodi_grabs)
		self.kodi_grabs = []

	def on_input(self, fd, cond):
		try:
			data = os.read(fd, EVENT.size * 64)
		except BlockingIOError:
			return True
		except OSError:
			data = b''
		if not data:		# unplugged
			self.inputs = [(f, w) for f, w in self.inputs if f != fd]
			os.close(fd)
			return False
		for i in range(0, len(data) - EVENT.size + 1, EVENT.size):
			_, _, typ, code, value = EVENT.unpack_from(data, i)
			if typ == EV_KEY and value in (1, 2) and code in KEYS:	# press, repeat
				self.key(KEYS[code], value == 2)
		return True

	def key(self, k, repeat):
		if not repeat:
			log('key', k)
		if k in STEPS:
			self.seek(STEPS[k])
		elif k in ('volup', 'voldown'):
			volume('%d%%%s' % (VOLUME_STEP, '+' if k == 'volup' else '-'))
		elif repeat:
			return
		elif k == 'mute':
			volume(None)
		elif k in ('ok', 'playpause', 'play', 'pause'):
			pause = not self.paused if k in ('ok', 'playpause') else k == 'pause'
			if pause != self.paused:
				self.paused = pause
				self.pb.set_state(Gst.State.PAUSED if pause else Gst.State.PLAYING)
		elif k == 'stop':
			self.finish('stopped')

	def seek(self, seconds):
		ok, pos = self.pb.query_position(Gst.Format.TIME)
		if not ok:
			return
		ok, dur = self.pb.query_duration(Gst.Format.TIME)
		t = max(0, pos + seconds * Gst.SECOND)
		if ok and dur > 0:
			t = min(t, max(0, dur - 2 * Gst.SECOND))
		self.pb.seek_simple(Gst.Format.TIME, Gst.SeekFlags.FLUSH | Gst.SeekFlags.KEY_UNIT, t)

	def on_message(self, bus, msg):
		if (msg.type == Gst.MessageType.STATE_CHANGED and msg.src == self.pb and not self.started
		    and msg.parse_state_changed()[1] == Gst.State.PLAYING):
			self.started = True
			log('playing after %.1f s' % (time.monotonic() - self.t0))
		elif msg.type == Gst.MessageType.EOS:
			self.finish('end')
		elif msg.type == Gst.MessageType.ERROR:
			err, dbg = msg.parse_error()
			log('error:', err.message, dbg or '')
			self.finish('error ' + err.message)

	def on_conn(self, fd, cond):
		"""kodi-play went away (Kodi quit, or killed it): stop."""
		try:
			if self.conn.recv(4096):
				return True
		except BlockingIOError:
			return True
		except OSError:
			pass
		self.conn_id = None
		self.finish(None)
		return False

	def finish(self, reply):
		if self.done:
			return False
		self.done = True
		log('done:', reply or 'the client went away')
		self.ungrab()
		self.pb.set_state(Gst.State.NULL)
		bus = self.pb.get_bus()
		bus.disconnect(self.bus_id)
		bus.remove_signal_watch()
		if self.conn_id is not None:
			GLib.source_remove(self.conn_id)
		if reply:
			try:
				self.conn.sendall(reply.encode() + b'\n')
			except OSError:
				pass
		self.conn.close()
		self.server.film = None
		return False


def volume(step):
	"""wpctl, in the background: step '5%+' / '5%-' (up unmutes), or None to toggle mute."""
	sink = '@DEFAULT_AUDIO_SINK@'
	if step is None:
		cmd = 'wpctl set-mute %s toggle' % sink
	else:
		cmd = 'wpctl set-volume -l 1.0 %s %s' % (sink, step)
		if step.endswith('+'):
			cmd += '; wpctl set-mute %s 0' % sink
	subprocess.Popen(['sh', '-c', cmd], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)


class Server:
	def __init__(self, path):
		self.film = None
		try:
			os.unlink(path)
		except FileNotFoundError:
			pass
		self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC)
		self.sock.bind(path)
		self.sock.listen(4)
		GLib.io_add_watch(self.sock.fileno(), GLib.PRIORITY_DEFAULT, GLib.IO_IN, self.on_accept)
		log('ready on', path)

	def on_accept(self, fd, cond):
		conn, _ = self.sock.accept()
		conn.settimeout(5)
		try:
			line = b''
			while not line.endswith(b'\n') and len(line) < 65536:
				d = conn.recv(4096)
				if not d:
					break
				line += d
		except OSError:
			conn.close()
			return True
		path = line.rstrip(b'\n').decode('utf-8', 'surrogateescape')
		conn.setblocking(False)
		if not path:
			conn.close()
			return True
		if self.film:
			self.film.finish('stopped')
		try:
			self.film = Film(self, conn, path)
		except Exception as e:		# a bad URI: tell Kodi, keep serving
			traceback.print_exc()
			try:
				conn.sendall(('error %s\n' % e).encode())
			except OSError:
				pass
			conn.close()
		return True


def main():
	if len(sys.argv) != 2:
		print('usage: kodi-video.py SOCKET', file=sys.stderr)
		return 2
	Gst.init(None)
	Server(sys.argv[1])
	loop = GLib.MainLoop()
	GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, 15, loop.quit)	# SIGTERM: ncplus-kodi's end
	GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, 2, loop.quit)
	loop.run()
	return 0


if __name__ == '__main__':
	sys.exit(main())
