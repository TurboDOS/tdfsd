"""Link-layer and download tests for tdfsd, run against a real tdfsd process.

    python3 tests/test_link.py        (from the repository root, after make)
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


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class TdfsdTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="tdfsd-test-")
        cls.image = bytes((i * 7 + 3) & 0xFF for i in range(300))
        with open(os.path.join(cls.tmp, "osslaveq.sys"), "wb") as f:
            f.write(cls.image)
        cls.port = free_port()
        cls.log = open(os.path.join(cls.tmp, "tdfsd.log"), "w")
        cls.proc = subprocess.Popen(
            [os.path.join(ROOT, "tdfsd"), "-l", "127.0.0.1:%d" % cls.port, "-s", cls.tmp, "-vv",
             "-c", "/dev/null"],
            stderr=cls.log)
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", cls.port), timeout=0.2).close()
                break
            except OSError:
                time.sleep(0.05)

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait()
        cls.log.close()
        if os.environ.get("KEEP"):
            print("logs in", cls.tmp)
        else:
            shutil.rmtree(cls.tmp)

    def setUp(self):
        self.p = P.Peer(self.port)
        self.p.handshake()

    def tearDown(self):
        self.p.close()

    def test_hello_payload(self):
        q = P.Peer(self.port)
        t, seq, pl = q.expect(P.HELLO)
        ver, flags, node, boot, yours = struct.unpack("<BBHIH", pl)
        self.assertEqual((ver, node, yours), (3, 0x0101, 0))
        # without an answer the server repeats its HELLO about once a second
        t, seq, pl2 = q.expect(P.HELLO, timeout=2.0)
        self.assertEqual(pl, pl2)
        q.close()

    def test_piggyback_ack(self):
        """Version 2 peer: the reply DATA carries the ACK of the request, and
        the next request carries the ACK of the reply; no ACK frames."""
        q = P.Peer(self.port)
        q.expect(P.HELLO)
        q.send(P.HELLO, 1, struct.pack("<BBHI", 2, 0, q.node, 0x2222))
        seq, data = 0, b""
        pending = None  # seq of the last reply, to ACK on the next DATA
        for _ in range(4):
            s = seq if pending is None else seq | 0x80 | (pending << 6)
            q.send(P.DATA, s, P.message(pid=0, oid=0, opr=0, body=b"Q"))
            f = q.recv_frame(auto=False)
            self.assertIsNotNone(f)
            self.assertEqual(f[0], P.DATA, "expected the reply, not a separate ACK")
            self.assertEqual(f[1] & 0x80, 0x80)
            self.assertEqual((f[1] >> 6) & 1, seq)
            pending = f[1] & 1
            data += f[2][11:]
            seq ^= 1
        self.assertEqual(data[:300], self.image)
        # a lone ACK for the last reply: nothing is resent
        q.send(P.ACK, pending)
        self.assertIsNone(q.recv_frame(timeout=0.8, auto=False))
        q.close()

    def test_ping(self):
        self.p.send(P.PING, 0)
        self.p.expect(P.PONG)

    def test_suffix_query(self):
        r = self.p.request(P.message(pid=0, oid=0, opr=0, body=b"\x05"))
        self.assertEqual(r[0], 12)
        self.assertEqual(r[11:12], b"Q")
        self.assertEqual(r[10], 0x80)
        did, sid = struct.unpack_from("<H", r, 1)[0], struct.unpack_from("<H", r, 4)[0]
        self.assertEqual((did, sid), (0x0100, 0x0101))

    def test_download(self):
        data = b""
        for _ in range(10):
            r = self.p.request(P.message(pid=0, oid=0, opr=0, body=b"Q"))
            if r[0] == 12:
                self.assertEqual(r[11], 0)  # system drive A
                break
            self.assertEqual(r[0], 0x8B)
            data += r[11:]
        self.assertEqual(data[:300], self.image)
        self.assertEqual(len(data), 384)
        self.assertEqual(data[300:], bytes(84))
        # a second boot starts again from record 0
        r = self.p.request(P.message(pid=0, oid=0, opr=0, body=b"Q"))
        self.assertEqual(r[11:11 + 128], self.image[:128])

    def test_missing_image(self):
        r = self.p.request(P.message(pid=0, oid=0, opr=0, body=b"Z"))
        self.assertEqual(r[0], 12)

    def test_search_gets_not_found(self):
        fcb = bytes([1]) + b"???????????" + bytes(24) + b"\x00"
        body = bytes([0, 17, 0, 0, 0, 0, 0, 0]) + fcb
        r = self.p.request(P.message(fcd=0x08 | 0x40 | 0x01, body=body))
        self.assertEqual(r[0], 0x13)
        self.assertEqual(r[10], 0x89)  # request FCD + reply bit, no record
        self.assertEqual(r[11], 0xFF)  # AL
        self.assertEqual(r[12], 17)    # CL echoed

    def test_duplicate_data_is_acked_not_executed(self):
        msg = P.message(pid=0, oid=0, opr=0, body=b"\x05")
        self.p.request(msg)
        seq = self.p.txseq ^ 1  # the seq just used
        self.p.send(P.DATA, seq, msg)
        t, s, pl = self.p.expect(P.ACK)
        self.assertEqual(s, seq)
        self.assertIsNone(self.p.recv_frame(timeout=0.8))

    def test_retransmit_until_acked(self):
        self.p.send(P.DATA, self.p.txseq, P.message(pid=0, oid=0, opr=0, body=b"\x05"))
        first = None
        t0 = time.time()
        while True:
            f = self.p.recv_frame(timeout=3, auto=False)
            self.assertIsNotNone(f)
            if f[0] == P.DATA:
                if first is None:
                    first = f
                else:
                    self.assertEqual(f, first)
                    break
        self.assertGreater(time.time() - t0, 0.4)
        self.p.send(P.ACK, first[1])
        self.assertIsNone(self.p.recv_frame(timeout=0.8, auto=False))

    def test_bad_crc_ignored(self):
        self.p.send(P.PING, 0, corrupt=True)
        self.assertIsNone(self.p.recv_frame(timeout=0.5))
        self.p.send(P.PING, 0)
        self.p.expect(P.PONG)

    def test_stuffed_bytes(self):
        # body bytes 7E and 7D must survive stuffing in both directions
        r = self.p.request(P.message(pid=0x7E, oid=0x7D7E, opr=0x7D, body=b"\x05"))
        self.assertEqual(r[3], 0x7E)
        self.assertEqual(struct.unpack_from("<H", r, 6)[0], 0x7D7E)

    def test_peer_restart_resets_sequence(self):
        msg = P.message(pid=0, oid=0, opr=0, body=b"\x05")
        self.p.request(msg)  # uses seq 0, server remembers 0
        self.p.hello(seq=0, boot_id=0xCAFEBABE)
        self.p.expect(P.HELLO)
        self.p.txseq = 0
        self.p.last_rx_seq = None
        r = self.p.request(msg)  # seq 0 again must not be taken as a duplicate
        self.assertEqual(r[0], 12)


if __name__ == "__main__":
    unittest.main(verbosity=2)
