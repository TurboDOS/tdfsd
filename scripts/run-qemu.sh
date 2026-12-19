#!/bin/sh
# Boot the diskless TurboDOS slave in QEMU. tdfsd must already be running.
#   scripts/run-qemu.sh [BOOTIMG] [TDFSD_PORT]
# COM1 (the TurboDOS console) is this terminal; Ctrl-A X quits QEMU.
img=${1:-build/tdosboot.img}
port=${2:-7010}
# nodelay=on matters: without it Nagle plus delayed ACKs add ~40 ms per
# message.  QEMU 9.2 renamed the socket option reconnect=<s> to reconnect-ms=<ms>.
set -- $(qemu-system-i386 --version | sed -n 's/.*version \([0-9]*\)\.\([0-9]*\).*/\1 \2/p')
if [ "${1:-0}" -gt 9 ] || { [ "${1:-0}" -eq 9 ] && [ "${2:-0}" -ge 2 ]; }; then
    rc="reconnect-ms=1000"
else
    rc="reconnect=1"
fi
exec qemu-system-i386 -machine isapc -cpu 486 -m 4 -display none \
    -drive file="$img",format=raw,if=floppy -boot a \
    -serial mon:stdio \
    -chardev socket,id=tdfs,host=127.0.0.1,port="$port",$rc,nodelay=on \
    -serial chardev:tdfs
