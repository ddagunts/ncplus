#!/usr/bin/env python3
"""tunerdecode.py trace.txt [--from US] [--to US] [--polls]
Turn a /proc/nctuner log (src/kmod/nctuner.c) into a replay program, one operation per line:
  W reg val..        demodulator register write (ICtrlBus_RiscDemWrite)
  R reg val..        register read (status register 7 left out unless --polls)
  C cmd[8] -> rsp[8] mailbox command (+0x4c0) and the reply read after it (+0x4c8)
  L addr len         firmware load (ICtrlBus_Risc_LoadCode; consecutive calls merged)
  I2C ch dev w|r ..  SIF transfer (buses 1, 2 and 4 left out unless --polls)
  GPIO num val       GPIO_Output / GPIO_SetOut
  > fn args          DTD_* marker
"""
import argparse, re

def load(p):
    for l in open(p):
        if l.startswith("#"): continue
        head, _, data = l.partition(" : ")
        f = head.split()
        if len(f) < 14: continue
        yield dict(us=int(f[0]), fn=f[3], a=[int(x, 16) for x in f[4:12]], ret=f[13],
                   data=[int(x, 16) for x in data.split()])

def hx(b): return " ".join("%02x" % x for x in b)

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("trace"); ap.add_argument("--from", dest="lo", type=int, default=0)
    ap.add_argument("--to", dest="hi", type=int, default=1 << 62); ap.add_argument("--polls", action="store_true")
    a = ap.parse_args()
    out, cmd, load_run = [], None, None
    def flush_load():
        nonlocal load_run
        if load_run:
            out.append((load_run[0], "L %x %d calls=%d first=%s" % (load_run[1], load_run[2], load_run[3], load_run[4])))
            load_run = None
    for e in load(a.trace):
        if not a.lo <= e["us"] <= a.hi: continue
        fn, r = e["fn"], e["a"]
        if fn != "ICtrlBus_Risc_LoadCode": flush_load()
        if fn == "ICtrlBus_RiscDemWrite":
            out.append((e["us"], "W %03x %s" % (r[1], hx(e["data"]))))
        elif fn == "ICtrlBus_RiscDemRead":
            if r[1] == 7 and not a.polls: continue
            out.append((e["us"], "R %03x %s" % (r[1], hx(e["data"]))))
        elif fn == "ICtrlBus_Risc_HostWriteCmd":
            if cmd: out.append((cmd[0], "C %s -> (no reply)" % hx(cmd[1])))
            cmd = (e["us"], e["data"])
        elif fn == "ICtrlBus_Risc_HostReadRsp":
            c = hx(cmd[1]) if cmd else "?"
            out.append((cmd[0] if cmd else e["us"], "C %s -> %s" % (c, hx(e["data"]))))
            cmd = None
        elif fn == "ICtrlBus_Risc_LoadCode":
            if load_run: load_run[2] += r[3] & 0xffff; load_run[3] += 1
            else: load_run = [e["us"], r[1], r[3] & 0xffff, 1, hx(e["data"][:8])]
        elif fn.startswith("SIF"):
            ch, dev = r[0], r[2]
            if ch != 3 and not a.polls: continue
            sub = (" sub=%x" % r[4]) if r[3] else ""
            out.append((e["us"], "I2C %d %02x %s%s %s" % (ch, dev >> 1, "r" if "Read" in fn else "w", sub, hx(e["data"]))))
        elif fn in ("GPIO_Output", "GPIO_SetOut"):
            v = e["data"][0] if fn == "GPIO_Output" and e["data"] else r[1]
            out.append((e["us"], "GPIO %d %s ret=%s" % (r[0] - (1 << 32) if r[0] >> 31 else r[0], v, e["ret"])))
        elif fn.startswith("DTD_") or fn.startswith("Tuner"):
            if fn in ("DTD_GetSync", "DTD_TunerGetSync") and not a.polls: continue
            out.append((e["us"], "> %s %s = %s" % (fn, " ".join("%x" % x for x in r[:4]), e["ret"])))
    flush_load()
    if cmd: out.append((cmd[0], "C %s -> (no reply)" % hx(cmd[1])))
    for us, s in sorted(out, key=lambda x: x[0]):
        print("%10d %s" % (us, s))

if __name__ == "__main__":
    main()
