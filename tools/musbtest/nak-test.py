#!/usr/bin/env python3
"""Before/after test of musb's NAK timeout restart (PIO), on the TV, as root.

    python3 -I nak-test.py DIR            one restart injected into each tagged transfer
    python3 -I nak-test.py --real DIR DIR2   real timeouts: two sticks behind a hub

DIR (and DIR2) are folders on SPARE sticks, on a different USB port than the boot stick: the
"before" half can stall or reset the stick it writes to. Needs the test kernel (nak-test.patch):
nak_test 1 restarts as the unpatched driver does, 2 as the patched one. Both act only on the
USB bus of DIR. Only this script's scratch files are written.
"""
import ctypes
import fcntl
import mmap
import os
import re
import struct
import subprocess
import sys
import threading
import time

P = "/sys/module/musb_hdrc/parameters/"
MAGIC = b"MUSB-NAK-RESTART-TEST"
PAGE, SECT = 4096, 512


def param(name, val=None):
    if val is None:
        return int(open(P + name).read())
    with open(P + name, "w") as f:
        f.write(str(val))


def usb_of(path):
    """(block device name, USB bus number) that a folder is on."""
    st = os.stat(path)
    d = os.path.realpath("/sys/dev/block/%d:%d" % (os.major(st.st_dev), os.minor(st.st_dev)))
    name = os.path.basename(d)
    while d != "/":
        if os.path.exists(d + "/busnum"):
            return name, int(open(d + "/busnum").read())
        d = os.path.dirname(d)
    sys.exit("%s is not on a USB disk" % path)


def pfn_of(addr):
    with open("/proc/self/pagemap", "rb", buffering=0) as f:
        f.seek(addr // PAGE * 8)
        v = struct.unpack("<Q", f.read(8))[0]
    return v & ((1 << 55) - 1) if v >> 63 & 1 else None


class Pool:
    """Locked memory, and pages in it picked by zone (highmem or lowmem)."""

    def __init__(self, mb):
        self.m = mmap.mmap(-1, mb << 20, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)
        self.base = ctypes.addressof(ctypes.c_char.from_buffer(self.m))
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.mlock(ctypes.c_void_p(self.base), ctypes.c_size_t(len(self.m))):
            sys.exit("mlock: errno %d" % ctypes.get_errno())
        t = open("/proc/zoneinfo").read()
        m = re.search(r"zone\s+HighMem.*?start_pfn:\s+(\d+)", t, re.S)
        lowend = int(m.group(1)) if m else 1 << 60
        self.pages = {True: [], False: []}
        for i in range(0, len(self.m), PAGE):
            pfn = pfn_of(self.base + i)
            if pfn is not None:
                self.pages[pfn >= lowend].append((i, pfn))

    def page(self, high):
        while self.pages[high]:
            i, pfn = self.pages[high].pop()
            if pfn_of(self.base + i) == pfn:
                return i, pfn
        sys.exit("no %s page left" % ("highmem" if high else "lowmem"))


def pattern(seed):
    p = bytearray()
    for s in range(PAGE // SECT):
        p += (b"packet %d seed %d |" % (s, seed) * 64)[:SECT]
    p[:len(MAGIC)] = MAGIC
    return bytes(p)


def packets(got, want):
    """What each 512-byte packet holds, as the packet numbers of the original."""
    src = {want[s:s + SECT]: str(s // SECT) for s in range(0, PAGE, SECT)}
    return " ".join(src.get(got[s:s + SECT], "zeros" if got[s:s + SECT] == bytes(SECT) else "??")
                    for s in range(0, PAGE, SECT))


def klog(since):
    out = subprocess.run(["dmesg"], capture_output=True, text=True).stdout
    i = out.rfind(since)
    return [re.sub(r"^\[[^]]*\]\s*", "", l) for l in out[i:].splitlines()[1:]
            if re.search(r"musb nak|usb .*reset|I/O error|sd .*(FAILED|Sense)|Unable to handle", l)]


def mark(text):
    m = "nak-test %d %s" % (os.getpid(), text)
    with open("/dev/kmsg", "w") as f:
        f.write(m + "\n")
    return m


def fibmap(fd, sector):
    buf = bytearray(struct.pack("i", sector))
    fcntl.ioctl(fd, 1, buf)                 # FIBMAP, in units of the filesystem's block size
    return struct.unpack("i", buf)[0]


def raw_blocks(f, count):
    """Device byte offset of each 4 KB block of a file, checked to be contiguous."""
    with open(f, "rb") as o:
        bs = struct.unpack("i", fcntl.ioctl(o.fileno(), 2, b"\0" * 4))[0]
        out = []
        for n in range(count):
            m = [fibmap(o.fileno(), (n * PAGE + k) // bs) for k in range(0, PAGE, bs)]
            if 0 in m or m != list(range(m[0], m[0] + len(m))):
                sys.exit("scratch file is not mapped contiguously")
            out.append(m[0] * bs)
    return out


def remount(path, how):
    subprocess.run(["mount", "-o", "remount," + how, path], check=True)


def inject(path, pool):
    """Injected restarts. The patched half runs first (it is the control), the unpatched OUT
    cases last. Transfers go to the raw blocks of a scratch file, with the filesystem mounted
    read-only meanwhile: if the stick fails, no filesystem write is lost."""
    res = {1: [0, 0, 0], 2: [0, 0, 0]}      # run, wrong, errors
    f = os.path.join(path, "nak-test.bin")
    mnt = path
    while not os.path.ismount(mnt):
        mnt = os.path.dirname(mnt)
    cases = [(2, "IN", False, 1), (2, "IN", False, 2), (2, "IN", False, 5)]
    cases += [(2, "OUT", h, at) for h in (False, True) for at in (1, 2, 5)]
    cases += [(1, "IN", False, 1), (1, "IN", False, 2), (1, "IN", False, 5)]
    cases += [(1, "OUT", h, at) for h in (False, True) for at in (1, 2, 5)]
    with open(f, "wb") as o:
        o.write(b"\xaa" * (len(cases) * PAGE))
        o.flush()
        os.fsync(o.fileno())
    st = os.stat(path)
    dev = "/dev/" + os.path.basename(os.path.realpath("/sys/dev/block/%d:%d" % (os.major(st.st_dev), os.minor(st.st_dev))))
    blocks = raw_blocks(f, len(cases))
    os.sync()
    remount(mnt, "ro")
    fd = os.open(dev, os.O_RDWR | os.O_DIRECT)
    failed = False
    try:
        last = None
        for n, (mode, dirn, high, at) in enumerate(cases):
            if mode != last:
                print("\n== %s ==" % ("BEFORE (unpatched restart)" if mode == 1 else "AFTER (patched)"), flush=True)
                last = mode
            want = pattern(n)
            i, pfn = pool.page(high)
            view = memoryview(pool.m)[i:i + PAGE]
            j, _ = pool.page(False)
            aux = memoryview(pool.m)[j:j + PAGE]
            pos = blocks[n]
            param("nak_test", 0)
            err = None
            try:
                # only ever write where the scratch file is
                os.preadv(fd, [aux], pos)
                if bytes(aux) != b"\xaa" * PAGE:
                    sys.exit("case %d: block is not the scratch file, stopping" % n)
                if dirn == "IN":
                    aux[:] = want
                    os.pwritev(fd, [aux], pos)
                    view[:] = bytes(PAGE)
                else:
                    view[:] = want
            except OSError as e:
                print("stick fails before case %d: %s" % (n, e))
                failed = True
                break
            m = mark("case %d mode %d" % (n, mode))
            param("nak_at", at)
            param("nak_test", mode)
            param("nak_arm", 1)
            t = time.time()
            try:
                (os.preadv if dirn == "IN" else os.pwritev)(fd, [view], pos)
            except OSError as e:
                err = e
            finally:
                armed = param("nak_arm")
                param("nak_arm", 0)
                param("nak_test", 0)
            t = time.time() - t
            got = None
            if not err:
                if dirn == "OUT":
                    try:
                        aux[:] = bytes(PAGE)
                        os.preadv(fd, [aux], pos)
                        got = bytes(aux)
                    except OSError as e:
                        err = e
                else:
                    got = bytes(view)
            log = klog(m)
            hit = any("musb nak: mode" in l for l in log)
            moved = pfn_of(pool.base + i) != pfn
            head = "%-3s %-7s restart after %d: " % (dirn, "highmem" if high else "lowmem", at)
            if not hit or moved or armed:
                print(head + "NOT COUNTED (%s)" % ("page moved" if moved else "no restart happened"), flush=True)
            else:
                res[mode][0] += 1
                bad = got is not None and got != want
                res[mode][1] += bad
                res[mode][2] += bool(err)
                print(head + ("ERROR %s" % err if err else "WRONG DATA, packets: %s" % packets(got, want) if bad else "ok")
                      + ("  (%.1f s)" % t if t > 1 else ""), flush=True)
            for l in log[:12]:
                print("    " + l, flush=True)
            if err:
                print("stopping: case %d, block at %d, %s. Replug the stick, then --check DIR %d" % (n, pos, f, n))
                failed = True
                break
    finally:
        param("nak_test", 0)
        param("nak_arm", 0)
        os.close(fd)
    if not failed:
        remount(mnt, "rw")
        os.unlink(f)
        os.sync()
    print()
    for mode, name in ((1, "before"), (2, "after ")):
        print("%s: %d of %d cases with wrong data, %d I/O errors" % (name, res[mode][1], res[mode][0], res[mode][2]))


def check(path, n, seed):
    """After a replug: what did the failed write of case n leave on the stick?"""
    with open(os.path.join(path, "nak-test.bin"), "rb") as o:
        o.seek(n * PAGE)
        got = o.read(PAGE)
    print("case %d on the stick, packets: %s" % (n, packets(got, pattern(seed))))
    print("first bytes:", got[:40], "same" if got == pattern(seed) else "differs")


CHUNK, NCHUNK = 64 * 1024, 64
WLEN = 63 * SECT        # written one sector into each chunk: the stick's 4 KB boundaries then
                        # fall inside URBs, where a NAK timeout matters


def stick_open(path):
    """Scratch file on a stick, its raw chunks, and the device; filesystem left read-only."""
    f = os.path.join(path, "nak-test.bin")
    mnt = path
    while not os.path.ismount(mnt):
        mnt = os.path.dirname(mnt)
    with open(f, "wb") as o:
        o.write(b"\xaa" * (CHUNK * NCHUNK))
        o.flush()
        os.fsync(o.fileno())
    st = os.stat(path)
    dev = "/dev/" + os.path.basename(os.path.realpath("/sys/dev/block/%d:%d" % (os.major(st.st_dev), os.minor(st.st_dev))))
    b = raw_blocks(f, NCHUNK * CHUNK // PAGE)
    per = CHUNK // PAGE
    chunks = [b[i] for i in range(0, len(b), per)
              if b[i:i + per] == list(range(b[i], b[i] + CHUNK, PAGE))]
    if len(chunks) < 16:
        sys.exit("%s: scratch file is too fragmented" % path)
    os.sync()
    remount(mnt, "ro")
    fd = os.open(dev, os.O_RDWR | os.O_DIRECT)
    buf = mmap.mmap(-1, CHUNK)
    for c in chunks:                        # only ever write where the scratch file is
        os.preadv(fd, [memoryview(buf)[:CHUNK]], c)
        if bytes(buf) != b"\xaa" * CHUNK:
            sys.exit("%s: raw blocks are not the scratch file, stopping" % path)
    return dict(path=path, f=f, mnt=mnt, dev=dev, fd=fd, chunks=chunks)


def stick_phase(st, k, tag, seconds, out):
    """Write for a while, reading each piece straight back. Stops at the first I/O error."""
    w, r = mmap.mmap(-1, CHUNK), mmap.mmap(-1, CHUNK)
    wrong = n = 0
    err = ""
    first = ""
    end = time.time() + seconds
    try:
        while time.time() < end:
            c = st["chunks"][n % len(st["chunks"])] + SECT
            data = b"".join((b"%s stick%d #%d s%d|" % (tag, k, n, x) * SECT)[:SECT] for x in range(WLEN // SECT))
            w[:WLEN] = data
            os.pwritev(st["fd"], [memoryview(w)[:WLEN]], c)
            r[:] = bytes(CHUNK)
            os.preadv(st["fd"], [memoryview(r)[:WLEN]], c)
            got = bytes(r[:WLEN])
            n += 1
            if got != data:
                wrong += 1
                if not first:
                    bad = [x for x in range(WLEN // SECT) if got[x * SECT:(x + 1) * SECT] != data[x * SECT:(x + 1) * SECT]]
                    g = got[bad[0] * SECT:(bad[0] + 1) * SECT]
                    first = "write #%d: %d of %d sectors wrong, first s%d holds %r" % (n - 1, len(bad), WLEN // SECT, bad[0], bytes(g[:24]))
    except OSError as e:
        err = "%s in write/read #%d" % (e, n)
    out[k] = (n, wrong, err, first)


def real(paths, pool):
    """Two sticks on one shared endpoint, busy at once: real NAK timeouts. The patched half
    runs before the unpatched one, after a control without sharing."""
    sticks = [stick_open(p) for p in paths]
    failed = False
    for name, mode, mux in (("control: patched, own endpoints", 2, 0),
                            ("AFTER:   patched, shared endpoint", 2, 1),
                            ("BEFORE:  unpatched, shared endpoint", 1, 1)):
        param("nak_real", 0)
        param("nak_test", mode)
        param("nak_mux", mux)
        m = mark("real %s" % name)
        out = {}
        tag = name[:6].strip().encode()
        th = [threading.Thread(target=stick_phase, args=(st, k, tag, 40, out), daemon=True)
              for k, st in enumerate(sticks)]
        [t.start() for t in th]
        [t.join(240) for t in th]
        hung = any(t.is_alive() for t in th)
        param("nak_mux", 0)
        param("nak_test", 0)
        print("\n== %s ==\n%d real mid-transfer NAK timeouts" % (name, param("nak_real")), flush=True)
        for k, st in enumerate(sticks):
            n, wrong, err, first = out.get(k, (0, 0, "no result (hung)", ""))
            print("%s: %d writes read back, %d wrong, %s" % (st["path"], n, wrong, err or "no I/O error"))
            if first:
                print("    " + first)
            failed = failed or bool(err)
        for l in klog(m)[:14]:
            print("    " + l, flush=True)
        if failed or hung:
            print("stopping after an I/O error: the scratch files are left on the sticks")
            if hung:
                param("nak_bus", 0)
                sys.stdout.flush()
                os._exit(1)
            break
    for st in sticks:
        os.close(st["fd"])
        if not failed:
            remount(st["mnt"], "rw")
            os.unlink(st["f"])
    if not failed:
        os.sync()


def main():
    args = [a for a in sys.argv[1:] if a != "--real"]
    is_real = "--real" in sys.argv[1:]
    if os.geteuid():
        sys.exit("run as root")
    if sys.argv[1:2] == ["--check"]:         # --check DIR CASE [SEED]
        n = int(sys.argv[3])
        return check(sys.argv[2], n, int(sys.argv[4]) if len(sys.argv) > 4 else n)
    if not os.path.exists(P + "nak_test"):
        sys.exit("this is not the NAK test kernel")
    if len(args) != (2 if is_real else 1):
        sys.exit(__doc__)
    boot, bootbus = usb_of("/mnt/stick")
    disks = [usb_of(a) for a in args]
    print("boot stick %s on USB bus %d" % (boot, bootbus))
    for a, (name, bus) in zip(args, disks):
        print("test folder %s: %s on USB bus %d" % (a, name, bus))
        if bus == bootbus:
            sys.exit("that is the boot stick's bus: use another USB port")
        if os.path.exists(os.path.join(a, "nak-test.bin")):
            sys.exit("%s/nak-test.bin exists" % a)
    if is_real and (disks[0][1] != disks[1][1] or disks[0][0] == disks[1][0]):
        sys.exit("--real needs two different sticks behind one hub")
    os.sync()
    with open("/proc/sys/vm/drop_caches", "w") as f:
        f.write("1")
    pool = Pool(160)
    print("pages: %d highmem, %d lowmem" % (len(pool.pages[True]), len(pool.pages[False])))
    param("nak_bus", disks[0][1])
    try:
        real(args, pool) if is_real else inject(args[0], pool)
    finally:
        for k in ("nak_test", "nak_arm", "nak_mux", "nak_bus"):
            param(k, 0)


if __name__ == "__main__":
    main()
