#!/bin/sh
# Boot the diskless TurboDOS slave in QEMU. tdfsd must already be running.
#   scripts/run-qemu.sh [BOOTIMG] [TDFSD_PORT] [ETHER_PORT [MAC]]
# COM1 (the TurboDOS console) is this terminal; Ctrl-A X quits QEMU.
# With ETHER_PORT the machine gets an NE2000 (ne2k_isa, 0x300) whose frames
# go as UDP datagrams to tdfsd's "ether = udp:127.0.0.1:ETHER_PORT"; boot
# build/tdosbootN.img (OSSLAVEN.SYS) to use it, or tdosbootE.img to boot
# over it too. VIRTIO=1 gives a legacy virtio-net instead (-machine pc,
# boot tdosbootV.img for OSSLAVEV.SYS, or tdosbootW.img to boot over
# virtio-net too).
img=${1:-build/tdosboot.img}
port=${2:-7010}
eport=$3
mac=${4:-52:54:00:00:01:01}
net=
if [ -n "$eport" ]; then
    lport=$(python3 -c 'import socket; s=socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')
    dev="ne2k_isa,netdev=n0,iobase=0x300,irq=9,mac=$mac"
    [ -n "$VIRTIO" ] && dev="virtio-net-pci,netdev=n0,disable-modern=on,mac=$mac"
    net="-netdev dgram,id=n0,local.type=inet,local.host=127.0.0.1,local.port=$lport,remote.type=inet,remote.host=127.0.0.1,remote.port=$eport -device $dev"
fi
# nodelay=on matters: without it Nagle plus delayed ACKs add ~40 ms per
# message.  QEMU 9.2 renamed the socket option reconnect=<s> to reconnect-ms=<ms>.
set -- $(qemu-system-i386 --version | sed -n 's/.*version \([0-9]*\)\.\([0-9]*\).*/\1 \2/p')
if [ "${1:-0}" -gt 9 ] || { [ "${1:-0}" -eq 9 ] && [ "${2:-0}" -ge 2 ]; }; then
    rc="reconnect-ms=1000"
else
    rc="reconnect=1"
fi
machine=isapc
[ -n "$VIRTIO" ] && [ -n "$eport" ] && machine=pc
exec qemu-system-i386 -machine $machine -cpu 486 -m 4 -display none \
    -drive file="$img",format=raw,if=floppy -boot a \
    -serial mon:stdio \
    -chardev socket,id=tdfs,host=127.0.0.1,port="$port",$rc,nodelay=on \
    -serial chardev:tdfs $net
