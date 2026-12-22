#!/usr/bin/python3
"""ncplus-tvscan: finds the ATSC channels the antenna gets and writes them for GStreamer.

    ncplus-tvscan              scan RF channels 2-36, write the channel list
    ncplus-tvscan 14 36        scan from RF 14 to 36 (US channel numbers)
    ncplus-tvscan --rf 36      only RF 36 (as a frequency, 605 MHz)

The list goes to ~/.config/gstreamer-1.0/dvb-channels.conf (GStreamer's place for it, DVBv5
format), one entry per virtual channel, named like "7.1 WJLA". playbin plays one as
dvb://7.1%20WJLA. Progress goes to stdout, one line per RF channel:
    rf <n> <MHz> none|lock <number> <name> ...

It talks to /dev/dvb/adapter0 with the DVB ioctls (the frontend's properties, the demux's
section filters), so nothing else may use the tuner meanwhile. The channels come from the
ATSC Terrestrial Virtual Channel Table (PSIP, PID 0x1ffb, table 0xc8): numbers, short names
and, in its service location descriptors, the PIDs; PAT and PMT fill in what that leaves out.
"""
import ctypes
import fcntl
import os
import select
import struct
import sys
import time

ADAPTER = os.environ.get('NCPLUS_DVB_ADAPTER', '/dev/dvb/adapter0')
CONF = os.path.join(os.environ.get('XDG_CONFIG_HOME') or os.path.expanduser('~/.config'),
		    'gstreamer-1.0', 'dvb-channels.conf')
LOCK_WAIT = 2.0			# s for the demodulator to lock
TABLE_WAIT = 3.0		# s for a table (PSIP's VCT comes about every 400 ms)


def ioc(d, t, nr, size):
	return d << 30 | size << 16 | ord(t) << 8 | nr


# struct dtv_property (packed): its union is 48 bytes and a pointer, 52 on 32-bit ARM
class DtvProperty(ctypes.Structure):
	_pack_ = 1
	_fields_ = [('cmd', ctypes.c_uint32), ('reserved', ctypes.c_uint32 * 3),
		    ('data', ctypes.c_uint8 * (52 if ctypes.sizeof(ctypes.c_void_p) == 4 else 56)),
		    ('result', ctypes.c_int)]


class DtvProperties(ctypes.Structure):
	_fields_ = [('num', ctypes.c_uint32), ('props', ctypes.POINTER(DtvProperty))]


FE_SET_PROPERTY = ioc(1, 'o', 82, ctypes.sizeof(DtvProperties))
FE_READ_STATUS = ioc(2, 'o', 69, 4)
DTV_TUNE, DTV_CLEAR, DTV_FREQUENCY, DTV_MODULATION, DTV_DELIVERY_SYSTEM = 1, 2, 3, 4, 17
SYS_ATSC, VSB_8 = 11, 7
FE_HAS_LOCK = 0x10

DMX_SET_FILTER = ioc(1, 'o', 43, 60)
DMX_STOP = ioc(0, 'o', 42, 0)
DMX_CHECK_CRC, DMX_IMMEDIATE_START = 1, 4


def rf_mhz(ch):
	"""Centre frequency of a US broadcast channel."""
	if ch <= 4:
		return 57 + 6 * (ch - 2)
	if ch <= 6:
		return 79 + 6 * (ch - 5)
	if ch <= 13:
		return 177 + 6 * (ch - 7)
	return 473 + 6 * (ch - 14)


def tune(fe, hz):
	vals = [(DTV_CLEAR, 0), (DTV_DELIVERY_SYSTEM, SYS_ATSC), (DTV_FREQUENCY, hz),
		(DTV_MODULATION, VSB_8), (DTV_TUNE, 0)]
	arr = (DtvProperty * len(vals))()
	for p, (cmd, v) in zip(arr, vals):
		p.cmd = cmd
		struct.pack_into('<I', p.data, 0, v)
	props = DtvProperties(len(vals), ctypes.cast(arr, ctypes.POINTER(DtvProperty)))
	fcntl.ioctl(fe, FE_SET_PROPERTY, props)	# OSError: scan_one() skips the channel


def status(fe):
	buf = bytearray(4)
	try:
		fcntl.ioctl(fe, FE_READ_STATUS, buf)
	except OSError:			# the demodulator didn't answer this time: no lock yet
		return 0
	return struct.unpack('<I', buf)[0]


def wait_lock(fe, secs=LOCK_WAIT):
	end = time.time() + secs
	while time.time() < end:
		if status(fe) & FE_HAS_LOCK:
			return True
		time.sleep(0.1)
	return False


def sections(pid, table, secs=TABLE_WAIT, want=None):
	"""Sections of one table (CRC checked) until all of its section numbers came, or secs
	passed: {section number: bytes}. want(section) may refuse a section (another program)."""
	got, last = {}, None
	fd = os.open(ADAPTER + '/demux0', os.O_RDWR | os.O_NONBLOCK)
	try:
		filt = bytearray(48)
		filt[0], filt[16] = table, 0xff
		try:
			fcntl.ioctl(fd, DMX_SET_FILTER, struct.pack(
				'<H48s2xII', pid, bytes(filt), int(secs * 1000),
				DMX_CHECK_CRC | DMX_IMMEDIATE_START))
		except OSError as e:	# no hardware filter for it (memory, all in use)
			print('pid 0x%x: %s' % (pid, e), file=sys.stderr, flush=True)
			return None
		end = time.time() + secs
		while time.time() < end and (last is None or len(got) <= last):
			r, _, _ = select.select([fd], [], [], max(0, end - time.time()))
			if not r:
				break
			try:
				s = os.read(fd, 4096)
			except OSError:		# a timeout or an overflow: keep trying until the end
				continue
			if len(s) < 12 or (want and not want(s)):
				continue
			got[s[6]] = s
			last = s[7]
	finally:
		os.close(fd)
	return got if last is not None and len(got) > last else (got or None)


def descriptors(b):
	i = 0
	while i + 2 <= len(b):
		tag, n = b[i], b[i + 1]
		yield tag, b[i + 2:i + 2 + n]
		i += 2 + n


def parse_vct(secs):
	"""[channel] from the TVCT's sections: dict with major, minor, name, program, pids."""
	chans = []
	for s in (secs or {}).values():
		n, i = s[9], 10
		for _ in range(n):
			if i + 32 > len(s) - 4:
				break
			name = s[i:i + 14].decode('utf-16-be', 'replace').rstrip('\0 ')
			major = (s[i + 14] & 0x0f) << 6 | s[i + 15] >> 2
			minor = (s[i + 15] & 0x03) << 8 | s[i + 16]
			program = s[i + 24] << 8 | s[i + 25]
			hidden = s[i + 26] & 0x10
			service = s[i + 27] & 0x3f
			dlen = (s[i + 30] & 0x03) << 8 | s[i + 31]
			c = {'major': major, 'minor': minor, 'name': name, 'program': program,
			     'service': service, 'video': None, 'audio': []}
			for tag, d in descriptors(s[i + 32:i + 32 + dlen]):
				if tag == 0xa1 and len(d) >= 3:		# service location
					for k in range(d[2]):
						e = d[3 + 6 * k:9 + 6 * k]
						if len(e) < 6:
							break
						st, pid = e[0], (e[1] & 0x1f) << 8 | e[2]
						if st in (0x02, 0x1b) and c['video'] is None:
							c['video'] = pid
						elif st in (0x81, 0x87, 0x03, 0x04, 0x0f):
							c['audio'].append(pid)
			i += 32 + dlen
			if not hidden and service in (0x02, 0x03):	# digital TV, audio-only
				chans.append(c)
	return chans


def pmt_pids(program):
	"""(video, [audio]) from the PAT and that program's PMT."""
	pat = sections(0, 0x00)
	pmt_pid = None
	for s in (pat or {}).values():
		for i in range(8, len(s) - 4, 4):
			if (s[i] << 8 | s[i + 1]) == program:
				pmt_pid = (s[i + 2] & 0x1f) << 8 | s[i + 3]
	if pmt_pid is None:
		return None, []
	pmt = sections(pmt_pid, 0x02, want=lambda s: (s[3] << 8 | s[4]) == program)
	video, audio = None, []
	for s in (pmt or {}).values():
		i = 12 + ((s[10] & 0x0f) << 8 | s[11])
		while i + 5 <= len(s) - 4:
			st, pid = s[i], (s[i + 1] & 0x1f) << 8 | s[i + 2]
			n = (s[i + 3] & 0x0f) << 8 | s[i + 4]
			if st in (0x02, 0x1b) and video is None:
				video = pid
			elif st in (0x81, 0x87, 0x03, 0x04, 0x0f):
				audio.append(pid)
			i += 5 + n
	return video, audio


def scan_one(fe, ch):
	hz = rf_mhz(ch) * 1000000
	try:
		tune(fe, hz)
	except OSError as e:
		print('rf %d %d error %s' % (ch, rf_mhz(ch), e), file=sys.stderr, flush=True)
		return None
	if not wait_lock(fe):
		return None
	chans = parse_vct(sections(0x1ffb, 0xc8))
	if not chans:			# no PSIP (or it didn't come through): programs from the PAT
		pat = sections(0, 0x00) or {}
		for s in pat.values():
			for i in range(8, len(s) - 4, 4):
				prog = s[i] << 8 | s[i + 1]
				if prog:
					chans.append({'major': ch, 'minor': prog, 'name': '', 'program': prog,
						      'service': 2, 'video': None, 'audio': []})
	for c in chans:
		if c['video'] is None and not c['audio']:
			c['video'], c['audio'] = pmt_pids(c['program'])
		c['rf'], c['hz'] = ch, hz
	return chans


def label(c):
	return ('%d.%d %s' % (c['major'], c['minor'], c['name'])).strip()


def kept_entries(path, lo, hi):
	"""The entries of an earlier list whose RF channel is outside lo..hi, as text blocks."""
	try:
		text = open(path).read()
	except OSError:
		return []
	keep = []
	for block in text.split('\n\n')[1:]:
		rf = [int(x.split()[-1]) for x in block.splitlines() if x.strip().startswith('# RF ')]
		if rf and not lo <= rf[0] <= hi:
			keep.append(block.strip('\n'))
	return keep


def write_conf(chans, lo, hi, path=CONF):
	os.makedirs(os.path.dirname(path), exist_ok=True)
	blocks = kept_entries(path, lo, hi)
	for c in chans:
		b = ['[%s]' % label(c).replace(']', ')'), '\tSERVICE_ID = %d' % c['program']]
		if c['video'] is not None:
			b.append('\tVIDEO_PID = %d' % c['video'])
		if c['audio']:
			b.append('\tAUDIO_PID = %s' % ' '.join(str(p) for p in c['audio']))
		b += ['\tFREQUENCY = %d' % c['hz'], '\tMODULATION = VSB/8',
		      '\tDELIVERY_SYSTEM = ATSC', '\t# RF %d' % c['rf']]
		blocks.append('\n'.join(b))

	def number(block):
		name = block.splitlines()[0].strip('[]').split()[0] if block else ''
		major, _, minor = name.partition('.')
		return (int(major), int(minor or 0)) if major.isdigit() and minor.isdigit() else (9999, 0)
	blocks.sort(key=number)
	# no colon in it: dvbbasebin takes the first line with one for the old ZAP format
	head = '# ATSC channels from ncplus-tvscan, %s' % time.strftime('%Y-%m-%d %Hh%M')
	tmp = path + '.tmp'
	with open(tmp, 'w') as f:
		f.write('\n\n'.join([head] + blocks) + '\n')
	os.replace(tmp, path)
	return len(blocks)


def main(argv):
	lo, hi = 2, 36
	if argv[:1] == ['--rf'] and len(argv) == 2:
		lo = hi = int(argv[1])
	elif len(argv) == 2:
		lo, hi = int(argv[0]), int(argv[1])
	elif argv:
		print(__doc__.strip(), file=sys.stderr)
		return 2
	try:
		fe = os.open(ADAPTER + '/frontend0', os.O_RDWR)
	except OSError as e:
		print('error: %s (in use, or no tuner)' % e, flush=True)
		return 1
	found = []
	try:
		for ch in range(lo, hi + 1):
			chans = scan_one(fe, ch)
			if chans is None:
				print('rf %d %d none' % (ch, rf_mhz(ch)), flush=True)
				continue
			print('rf %d %d lock %s' % (ch, rf_mhz(ch), ' | '.join(label(c) for c in chans)),
			      flush=True)
			found += chans
	finally:
		os.close(fe)
	total = write_conf(found, lo, hi)
	print('done %d found, %d in the list' % (len(found), total), flush=True)
	return 0


if __name__ == '__main__':
	sys.exit(main(sys.argv[1:]))
