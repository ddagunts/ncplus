#!/usr/bin/env python3
"""Before/after test of the musb PIO scatter-gather offset bug, on the TV, as root.

    python3 -I sgoff-test.py [scratch file]      # default /mnt/stick/netcast/sgoff-test.bin

Needs the test kernel (sgoff-test.patch): its musb_hdrc.sgoff_test parameter selects what is
sent for writes that start with a magic tag, and only those:
    1 = the address the unpatched driver uses ("before"), 2 = the patched one ("after").
So the only thing that can be written wrongly is this script's own scratch file.

Each case is one O_DIRECT write from a buffer at some offset into a page, read back with
O_DIRECT into another buffer and compared. A case counts only if the buffer's page is in
highmem (the bug needs that) both before and after the write.
"""
import ctypes
import mmap
import os
import platform
import re
import struct
import subprocess
import sys

PARAM = "/sys/module/musb_hdrc/parameters/sgoff_test"
MAGIC = b"MUSB-SG-OFFSET-TEST"
PAGE, SECT = 4096, 512
# (offset in page, length). The last two land past the page with the old code.
CASES = [(0x000, 4096), (0x000, 512), (0x200, 512), (0x400, 512), (0x600, 512),
         (0x200, 1024), (0x200, 1536), (0x800, 512), (0xe00, 512)]


def lowmem_end():
    """End of the kernel's lowmem in bytes of RAM, from /proc/zoneinfo (HighMem start_pfn)."""
    text = open("/proc/zoneinfo").read()
    m = re.search(r"zone\s+HighMem.*?start_pfn:\s+(\d+)", text, re.S)
    if not m or not re.search(r"zone\s+HighMem.*?present\s+[1-9]", text, re.S):
        sys.exit("no HighMem zone: the bug can't show on this kernel")
    return int(m.group(1))


def pfn_of(addr):
    with open("/proc/self/pagemap", "rb", buffering=0) as f:
        f.seek(addr // PAGE * 8)
        v = struct.unpack("<Q", f.read(8))[0]
    if not v >> 63 & 1:
        return None
    return v & ((1 << 55) - 1)


def highmem_page(lowend):
    """An anonymous, locked page that is in highmem."""
    libc = ctypes.CDLL(None, use_errno=True)
    for _ in range(2000):
        m = mmap.mmap(-1, PAGE, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)
        m[:] = bytes(PAGE)
        c = ctypes.c_char.from_buffer(m)
        addr = ctypes.addressof(c)
        libc.mlock(ctypes.c_void_p(addr), ctypes.c_size_t(PAGE))
        pfn = pfn_of(addr)
        if pfn is not None and pfn >= lowend:
            return m, addr, c
        keep.append((m, c))     # hold the lowmem page so that the next one differs
    sys.exit("got no highmem page in 2000 tries")


keep = []


def fill(off, length):
    """A page whose every sector says where it is; the one at off starts with the magic."""
    page = bytearray()
    for s in range(0, PAGE, SECT):
        page += (b"page+0x%03x " % s * 64)[:SECT]
    page[off:off + len(MAGIC)] = MAGIC
    return bytes(page)


def where(sector, page, off):
    """Describe a sector read back: which part of the source page it holds."""
    for s in range(0, PAGE, SECT):
        if sector == page[s:s + SECT]:
            return "page+0x%03x" % s
    if sector == bytes(SECT):
        return "zeros"
    return "other data (%s...)" % sector[:12].hex()


def set_mode(n):
    with open(PARAM, "w") as f:
        f.write(str(n))


def klog(marker):
    out = subprocess.run(["dmesg"], capture_output=True, text=True).stdout.splitlines()
    for i in range(len(out) - 1, -1, -1):
        if marker in out[i]:
            return [l for l in out[i + 1:] if "musb sgoff" in l]
    return []


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else "/mnt/stick/netcast/sgoff-test.bin"
    if os.geteuid():
        sys.exit("run as root")
    if not os.path.exists(PARAM):
        sys.exit("no %s: this is not the test kernel" % PARAM)
    if os.path.exists(path):
        sys.exit("%s exists: remove it or name another scratch file" % path)
    lowend = lowmem_end()
    print("kernel %s %s; HighMem starts at pfn 0x%x" % (platform.release(), platform.version(), lowend))
    with open(path, "wb") as f:
        f.write(b"\xaa" * (64 * 1024))
        f.flush()
        os.fsync(f.fileno())
    fd = os.open(path, os.O_RDWR | os.O_DIRECT)
    rbuf = mmap.mmap(-1, 2 * PAGE)
    wrong = {1: 0, 2: 0}
    done = {1: 0, 2: 0}
    faults = {1: 0, 2: 0}
    try:
        for mode, name in ((1, "BEFORE (old address)"), (2, "AFTER (patched)")):
            print("\n== %s ==" % name)
            for n, (off, length) in enumerate(CASES):
                m, addr, c = highmem_page(lowend)
                page = fill(off, length)
                m[:] = page
                pfn = pfn_of(addr)
                mark = "sgoff-test %d mode %d case %d" % (os.getpid(), mode, n)
                with open("/dev/kmsg", "w") as k:
                    k.write(mark + "\n")
                # sector n*8 of the file: erase with a known pattern first (untagged, buffer 0xaa)
                pos = n * PAGE
                m2 = mmap.mmap(-1, PAGE)
                m2[:] = b"\xaa" * PAGE
                os.pwritev(fd, [m2], pos)
                set_mode(mode)
                try:
                    w = os.pwritev(fd, [memoryview(m)[off:off + length]], pos)
                finally:
                    set_mode(0)
                pfn2 = pfn_of(addr)
                # one sector may be all that was written; read back the whole block, uncached
                r = os.preadv(fd, [memoryview(rbuf)[:PAGE]], pos)
                if w != length or r != PAGE:
                    sys.exit("short I/O: wrote %d of %d, read %d" % (w, length, r))
                log = klog(mark)
                if pfn2 != pfn or pfn < lowend:
                    print("off 0x%03x len %4d: page moved or not highmem, not counted" % (off, length))
                    continue
                got = bytes(rbuf[:length])
                bad = [s for s in range(0, length, SECT) if got[s:s + SECT] != page[off + s:off + s + SECT]]
                done[mode] += 1
                wrong[mode] += bool(bad)
                print("off 0x%03x len %4d: %s" % (off, length, "ok" if not bad else "WRONG DATA ON THE STICK"))
                for s in bad:
                    print("    sector %d: expected page+0x%03x, stick has %s"
                          % (s // SECT, off + s, where(got[s:s + SECT], page, off)))
                if bytes(rbuf[length:PAGE]) != b"\xaa" * (PAGE - length):
                    print("    bytes after the write changed as well")
                for l in log:
                    print("    " + re.sub(r"^\[[^]]*\]\s*", "", l))
                faults[mode] += any("FAULTS" in l for l in log)
                if not log:
                    print("    (no kernel line: the write didn't take the sg path)")
    finally:
        set_mode(0)
        os.close(fd)
        os.unlink(path)
        os.sync()
    print("\nbefore: %d of %d cases wrong on the stick, %d more would have oopsed (old address faults; right data sent instead)"
          % (wrong[1], done[1], faults[1]))
    print("after:  %d of %d cases wrong on the stick" % (wrong[2], done[2]))


if __name__ == "__main__":
    main()
