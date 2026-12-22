#!/bin/bash
# tunertrace.sh: drive src/kmod/nctuner.ko on the TV's stock firmware (telnet, tools/tv.py).
#   tunertrace.sh load              push nctuner.ko to <stick>/netcast/tuner/ and insmod it
#   tunertrace.sh snap <label>      dump CKGEN/pinmux/GPIO, PDWNC and the demodulator's registers
#   tunertrace.sh on | off          patch / unpatch (on clears the log)
#   tunertrace.sh get <label>       save /proc/nctuner, fetch everything to tv_dump/tuner/<label>/
#   tunertrace.sh unload            rmmod
# Recon only: the module touches RAM, a reboot removes it.
set -e
S=$(cd "$(dirname "$0")" && pwd)
R=$(cd "$S/.." && pwd)
T="python3 -I $S/tv.py"
TV=$(python3 -I -c 'import sys; sys.path.insert(0, sys.argv[1]); import tv; print(tv.tv_host())' "$S")
root() { $T 'ls -d /mnt/usb/usb*/Drive*/netcast 2>/dev/null | head -1'; }
P=/sys/module/nctuner/parameters
case "$1" in
load)
	"$S/push.sh" tuner "$R/src/kmod/nctuner.ko"
	D=$(root)/tuner
	$T "insmod $D/nctuner.ko; dmesg | grep nctuner | tail -60" 60 ;;
snap)
	[ -n "$2" ] || { echo "label?"; exit 1; }
	D=$(root)/tuner/$2
	# CKGEN (clocks, pinmux, GPIO), PDWNC (GPIO, SIF 3/4), the SIF master page, the demodulator below its load port (through the driver)
	$T "mkdir -p $D; for r in 'm f000d000 1000' 'm f0028000 1000' 'm f0029000 400' 'd 0 4b0'; do echo \$r > /proc/nctuner_rd && { echo \"## \$r\"; cat /proc/nctuner_rd; }; done > $D/regs.txt; wc -l $D/regs.txt" 120 ;;
on|off)
	$T "echo $([ "$1" = on ] && echo 1 || echo 0) > $P/on; cat $P/on; head -1 /proc/nctuner" 60 ;;
get)
	[ -n "$2" ] || { echo "label?"; exit 1; }
	D=$(root)/tuner/$2
	$T "mkdir -p $D; cat /proc/nctuner > $D/trace.txt; dmesg > $D/dmesg.txt; wc -l $D/trace.txt" 120
	O=$R/tv_dump/tuner/$2; mkdir -p "$O"
	$T "cd / && (tcpsvd -E 0.0.0.0 2121 ftpd '$(root)' </dev/null >/dev/null 2>&1 &); usleep 400000" >/dev/null
	for f in trace.txt dmesg.txt regs.txt; do curl -sS --ftp-pasv -u anonymous:x -o "$O/$f" "ftp://$TV:2121/tuner/$2/$f" || true; done
	$T "killall tcpsvd" >/dev/null || true
	ls -l "$O" ;;
unload)
	$T "rmmod nctuner; dmesg | tail -5" 60 ;;
*)
	sed -n '2,8p' "$0"; exit 1 ;;
esac
