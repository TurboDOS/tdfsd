"""Ethernet transport tests for tdfsd: a Python peer sends link frames in
Ethernet frames (EtherType 0x88B5), inside UDP datagrams as QEMU's
-netdev dgram does, and, when the test runs with CAP_NET_RAW, as raw frames
on the loopback interface.

    python3 tests/test_ether.py        (from the repository root, after make)
"""
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import peer as P  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TDFS_MAC = bytes.fromhex("020054444653")
BCAST = b"\xff" * 6
DATA, ACK, HELLO, PING, PONG = 1, 2, 3, 4, 5


def free_udp_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def eframe(dst, src, ftype, seq, payload=b""):
    f = dst + src + b"\x88\xb5" + struct.pack("<HBB", len(payload), ftype, seq) + payload
    return f.ljust(60, b"\0")


class EtherPeer:
    """One TurboDOS machine on the Ethernet transport."""

    def __init__(self, send, recv, mac, boot_id=0x11223344):
        self.send_raw, self.recv_raw, self.mac = send, recv, mac
        self.boot_id = boot_id
        self.peer = BCAST
        self.txseq = 0
        self.last = None

    def send(self, ftype, seq, payload=b""):
        self.send_raw(eframe(self.peer, self.mac, ftype, seq, payload))

    def recv(self, timeout=2.0):
        """Next link frame addressed to us: (type, seq, payload, src) or None."""
        end = time.time() + timeout
        while time.time() < end:
            f = self.recv_raw(end - time.time())
            if f is None:
                return None
            if len(f) < 18 or f[12:14] != b"\x88\xb5" or f[0:6] != self.mac:
                continue
            n, t, s = struct.unpack("<HBB", f[14:18])
            return t, s, f[18:18 + n], f[6:12]
        return None

    def hello(self):
        self.send(HELLO, 0, struct.pack("<BBHI", 1, 0, 0x0100, self.boot_id))
        while True:
            fr = self.recv()
            assert fr, "no HELLO answer"
            if fr[0] == HELLO:
                self.peer = fr[3]
                return fr

    def request(self, msg):
        self.send(DATA, self.txseq, msg)
        got_ack, reply = False, None
        while not (got_ack and reply):
            fr = self.recv()
            assert fr, "timed out"
            t, s, pl, _ = fr
            if t == ACK and s == self.txseq:
                got_ack = True
            elif t == DATA:
                self.send(ACK, s)
                if s != self.last:
                    self.last = s
                    reply = pl
        self.txseq ^= 1
        return reply


def open_msg(name, opr=1):
    n, t = name.split(".")
    fcb = bytearray(37)
    fcb[0] = 1
    fcb[1:12] = (n.ljust(8) + t.ljust(3)).encode()
    fcb[6] |= 0x80  # f6: read-only open, so several machines may open it
    body = bytearray([0, 15, 0, 0, 0, 0, 0, 0]) + fcb
    return P.message(fcd=0x28, body=body, opr=opr)


class EtherTest(unittest.TestCase):
    raw = False

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="tdfsd-eth-")
        cls.a = os.path.join(cls.tmp, "A")
        os.makedirs(cls.a)
        with open(os.path.join(cls.a, "hello.txt"), "wb") as f:
            f.write(b"hi\r\n")
        cls.eport = free_udp_port()
        ether = "lo" if cls.raw else "udp:127.0.0.1:%d" % cls.eport
        conf = os.path.join(cls.tmp, "tdfsd.conf")
        with open(conf, "w") as f:
            # probe = 0: on a raw interface a controller looks for another one
            # for 1.5 s first, and answers no machine until then
            f.write("listen = none\nprobe = 0\nsysdir = %s\ndrive A = %s\nether = %s\n" % (cls.tmp, cls.a, ether))
        cls.log = open(os.path.join(cls.tmp, "tdfsd.log"), "w")
        cls.proc = subprocess.Popen([os.path.join(ROOT, "tdfsd"), "-c", conf, "-vv"], stderr=cls.log)
        time.sleep(0.3)

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait()
        cls.log.close()
        if os.environ.get("KEEP"):
            print("logs in", cls.tmp)
        else:
            shutil.rmtree(cls.tmp)

    def make_peer(self, mac, boot_id=0x11223344):
        if self.raw:
            s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(0x88B5))
            s.bind(("lo", 0))
        else:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.bind(("127.0.0.1", 0))
            s.connect(("127.0.0.1", self.eport))
        self.addCleanup(s.close)

        def recv(timeout):
            s.settimeout(max(timeout, 0.01))
            try:
                return s.recv(2048)
            except socket.timeout:
                return None
        return EtherPeer(s.send, recv, mac, boot_id)

    def test_hello_and_open(self):
        p = self.make_peer(bytes.fromhex("525400000101"))
        fr = p.hello()
        self.assertEqual(fr[3], TDFS_MAC if not self.raw else fr[3])
        r = p.request(open_msg("HELLO.TXT"))
        self.assertEqual(r[0x0B], 0)  # AL
        self.assertEqual(r[0x0A], 0x28 | 0x80)
        r = p.request(open_msg("NOPE.TXT"))
        self.assertEqual(r[0x0B], 0xFF)

    def test_duplicate_data_is_acked_not_rerun(self):
        p = self.make_peer(bytes.fromhex("525400000102"), 0x55667788)
        p.hello()
        msg = open_msg("HELLO.TXT")
        p.request(msg)
        p.txseq ^= 1  # resend the same seq: an ACK, no second reply
        p.send(DATA, p.txseq, msg)
        fr = p.recv()
        self.assertEqual((fr[0], fr[1]), (ACK, p.txseq))
        self.assertIsNone(p.recv(0.3))

    def test_first_resends_come_soon(self):
        p = self.make_peer(bytes.fromhex("525400000105"), 0x66778899)
        p.hello()
        p.send(DATA, p.txseq, open_msg("HELLO.TXT"))
        times, seq = [], None
        while len(times) < 5:  # the reply and four copies, not acknowledged
            fr = p.recv()
            self.assertIsNotNone(fr)
            if fr[0] == DATA:
                times.append(time.time())
                seq = fr[1] if seq is None else seq
                self.assertEqual(fr[1], seq)
        gaps = [b - a for a, b in zip(times, times[1:])]
        for g in gaps[:3]:
            self.assertTrue(0.06 < g < 0.3, gaps)
        self.assertTrue(gaps[3] > 0.4, gaps)
        p.send(ACK, seq)
        self.assertIsNone(p.recv(0.7))

    def test_forty_machines(self):
        """There were places for 16 machines, and the next one got no answer."""
        ps = [self.make_peer(bytes.fromhex("0200000002%02x" % i), 0x5000 + i) for i in range(40)]
        for p in ps:
            p.hello()
        for p in ps:
            r = p.request(open_msg("HELLO.TXT"))
            self.assertEqual(r[11], 0)

    def test_two_machines_are_two_links(self):
        p1 = self.make_peer(bytes.fromhex("525400000103"), 1)
        p2 = self.make_peer(bytes.fromhex("525400000104"), 2)
        p1.hello()
        p2.hello()
        self.assertEqual(p1.request(open_msg("HELLO.TXT"))[0x0B], 0)
        self.assertEqual(p2.request(open_msg("HELLO.TXT"))[0x0B], 0)
        p1.send(PING, 0)
        fr = p1.recv()
        self.assertEqual(fr[0], PONG)
        self.assertIsNone(p2.recv(0.3))  # nothing for the other machine
        with open(os.path.join(self.tmp, "tdfsd.log")) as f:
            log = f.read()
        self.assertIn("52:54:00:00:01:03", log)
        self.assertIn("52:54:00:00:01:04", log)


def raw_ok():
    try:
        s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(0x88B5))
        s.close()
        return True
    except (PermissionError, AttributeError, OSError):
        return False


@unittest.skipUnless(raw_ok(), "raw Ethernet needs CAP_NET_RAW")
class RawEtherTest(EtherTest):
    raw = True


if __name__ == "__main__":
    unittest.main(verbosity=2)
