#!/usr/bin/env python3
"""hdmidiff.py <dirA1> <dirA2> <dirB1> <dirB2> [page...]: words steady in both reads of A and of B
that differ between A and B (tools/vplanerecon.sh snapshots, tv_dump/vplane/)."""
import os, sys

def load(f):
    w = {}
    for l in open(f):
        a, r = l.split(':', 1)
        a = int(a, 16)
        b = r.split()[:16]
        for i in range(len(b) // 4):
            w[a + 4 * i] = int(''.join(reversed(b[4 * i:4 * i + 4])), 16)
    return w

a1, a2, b1, b2, *pages = sys.argv[1:]
pages = pages or sorted(f[:-4] for f in os.listdir(a1) if f.startswith('0x'))
for pg in pages:
    A1, A2, B1, B2 = (load(os.path.join(d, pg + '.txt')) for d in (a1, a2, b1, b2))
    for k in sorted(A1):
        if A1[k] == A2.get(k) and B1.get(k) == B2.get(k) and A1[k] != B1.get(k):
            print('%08x  %08x  %08x' % (k, A1[k], B1[k]))
