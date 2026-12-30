#!/usr/bin/env python3
"""Set the network addresses in a W5300 boot loader or system file.

    patch-w53.py FILE [mac=02:00:54:44:53:01] [ip=192.168.0.53]
                 [mask=255.255.255.0] [gw=192.168.0.1] [port=7012]
                 [server=192.168.0.22] [sport=7011] [base=0x300]

FILE is a TurboDOS system with the driver CKTW53 (OSSLAVE5.SYS), the boot
loader BOOTW53 (tdosbootW53.img, bootserW53.bin), or W53TEST.CMD. Without
settings the script shows what is in FILE. It changes nothing else, and refuses
a file in which it does not find the block of addresses.
"""
import socket
import struct
import sys

FMT = "<6s4s4s4sH4sHH"          # in the order the names stand below
NAMES = ["mac", "ip", "mask", "gw", "port", "server", "sport", "base"]
MARK = b"W53CONF:"              # stands before the block, but not in BOOTW53


def find(data):
    """Offset of the block of addresses."""
    at = data.find(MARK)
    if at >= 0:
        return at + len(MARK)
    if b"TurboDOS W5300 boot" in data[:2048]:
        return 2012
    sys.exit("no W5300 address block in this file")


def pack(name, text):
    if name == "mac":
        b = bytes.fromhex(text.replace(":", "").replace("-", ""))
        if len(b) != 6 or b[0] & 1:
            sys.exit("mac: six bytes, the first one even")
        return b
    if name in ("ip", "mask", "gw", "server"):
        return socket.inet_aton(text)
    return int(text, 0)


def show(name, v):
    if name == "mac":
        return ":".join("%02X" % b for b in v)
    if name in ("ip", "mask", "gw", "server"):
        return socket.inet_ntoa(v)
    return "0x%X" % v if name == "base" else str(v)


def main():
    if len(sys.argv) < 2 or sys.argv[1] in ("-h", "--help"):
        sys.exit(__doc__)
    path = sys.argv[1]
    data = bytearray(open(path, "rb").read())
    at = find(data)
    val = list(struct.unpack_from(FMT, data, at))
    for a in sys.argv[2:]:
        name, _, text = a.partition("=")
        if name not in NAMES or not text:
            sys.exit("not a setting: " + a)
        try:
            val[NAMES.index(name)] = pack(name, text)
        except (ValueError, OSError):
            sys.exit("bad value: " + a)
    try:
        struct.pack_into(FMT, data, at, *val)
    except struct.error:
        sys.exit("a port or base address is out of range")
    if len(sys.argv) > 2:
        with open(path, "wb") as f:
            f.write(data)
    for n, v in zip(NAMES, val):
        print("%-7s %s" % (n, show(n, v)))


if __name__ == "__main__":
    main()
