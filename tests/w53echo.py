#!/usr/bin/env python3
"""Send back every datagram that W53TEST.CMD sends (part 4 of that test).

    w53echo.py [PORT]           (default 7013)

Run it on the Linux machine that runs tdfsd while W53TEST runs on the S-100
machine, and stop it with Ctrl-C.
"""
import socket
import sys

port = int(sys.argv[1]) if len(sys.argv) > 1 else 7013
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.bind(("0.0.0.0", port))
print("w53echo: waiting for datagrams on UDP port %d, Ctrl-C stops" % port, flush=True)
seen = 0
try:
    while True:
        data, peer = s.recvfrom(2048)
        if not seen:
            print("w53echo: the first one came from %s:%d" % peer, flush=True)
        seen += 1
        s.sendto(data, peer)
except KeyboardInterrupt:
    print("\nw53echo: %d datagrams sent back" % seen)
