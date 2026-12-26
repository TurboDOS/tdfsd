"""Node assignment and routing between machines (docs/link-protocol.md,
"Addressing"), run against a real tdfsd process.

    python3 tests/test_route.py        (from the repository root, after make)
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


def tfunc(fn, did, sid, pid=1):
    """A T-function request: registers AL CL CH DL DH BL BH, then user/flags."""
    body = bytes([0, fn, 0, 0, 0, 0, 0, 0x20])
    return P.message(did=did, pid=pid, sid=sid, oid=sid, body=body)


class Tdfsd:
    def __init__(self, conf=""):
        self.tmp = tempfile.mkdtemp(prefix="tdfsd-route-")
        self.port = free_port()
        cfgfile = os.path.join(self.tmp, "tdfsd.conf")
        with open(cfgfile, "w") as f:
            f.write(conf)
        self.log = open(os.path.join(self.tmp, "tdfsd.log"), "w")
        self.proc = subprocess.Popen(
            [os.path.join(ROOT, "tdfsd"), "-l", "127.0.0.1:%d" % self.port, "-s", self.tmp, "-vv",
             "-c", cfgfile], stderr=self.log)
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=0.2).close()
                break
            except OSError:
                time.sleep(0.05)

    def stop(self):
        self.proc.terminate()
        self.proc.wait()
        self.log.close()
        if os.environ.get("KEEP"):
            print("logs in", self.tmp)
        else:
            shutil.rmtree(self.tmp)


class Machine(P.Peer):
    """A version 3 peer: asks for a node (node=None) or claims one."""

    def __init__(self, port, node=None, boot_id=None, flags=0):
        super().__init__(port, boot_id=boot_id or int.from_bytes(os.urandom(4), "little"),
                         node=P_ANY if node is None else node)
        self.flags = flags | (P.HF_ASSIGN if node is None else 0)
        self.unreach = []
        self.acked = False
        self.expect(P.HELLO)
        self.hello(seq=1, version=3, flags=self.flags)
        self.assigned = self.wait_node()

    def wait_node(self, timeout=2.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            f = self.recv_frame(max(0, deadline - time.time()))
            if f and f[0] == P.HELLO and len(f[2]) >= 10:
                node = struct.unpack("<H", f[2][8:10])[0]
                if node:
                    return node
        return 0

    def _pump(self, timeout):
        """Handle one frame: ACKs (also carried in DATA), DATA, UNREACH."""
        f = self.recv_frame(timeout, auto=False)
        if f is None:
            return False
        t, seq, pl = f
        if t == P.PING:
            self.send(P.PONG, 0)
        elif t == P.ACK and seq == self.txseq:
            self.acked = True
        elif t == P.DATA:
            if seq & 0x80 and ((seq >> 6) & 1) == self.txseq:
                self.acked = True
            self.send(P.ACK, seq & 1)
            if (seq & 1) != self.last_rx_seq:
                self.last_rx_seq = seq & 1
                self.inbox.append(pl)
        elif t == P.UNREACH:
            self.unreach.append(struct.unpack("<H", pl)[0])
        return True

    def send_msg(self, msg, timeout=3.0):
        self.acked = False
        self.send(P.DATA, self.txseq, msg)
        deadline = time.time() + timeout
        while not self.acked:
            if time.time() >= deadline:
                raise AssertionError("timed out waiting for ACK")
            self._pump(deadline - time.time())
        self.txseq ^= 1

    def recv_msg(self, timeout=3.0):
        deadline = time.time() + timeout
        while not self.inbox and time.time() < deadline:
            self._pump(deadline - time.time())
        return self.inbox.pop(0) if self.inbox else None

    def request(self, msg, timeout=3.0):
        self.send_msg(msg, timeout)
        r = self.recv_msg(timeout)
        if r is None:
            raise AssertionError("timed out waiting for the reply")
        return r

    def expect_unreach(self, timeout=2.0):
        deadline = time.time() + timeout
        while not self.unreach and time.time() < deadline:
            self._pump(deadline - time.time())
        if not self.unreach:
            raise AssertionError("no UNREACH")
        return self.unreach.pop(0)


P_ANY = 0x0100


class RouteTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = Tdfsd("assign = 0x0120-0x0122\n")

    @classmethod
    def tearDownClass(cls):
        cls.srv.stop()

    def test_assign_unique(self):
        a = Machine(self.srv.port)
        b = Machine(self.srv.port)
        try:
            self.assertTrue(0x0120 <= a.assigned <= 0x0122)
            self.assertTrue(0x0120 <= b.assigned <= 0x0122)
            self.assertNotEqual(a.assigned, b.assigned)
        finally:
            a.close()
            b.close()

    def test_hello_again_keeps_node(self):
        a = Machine(self.srv.port)
        try:
            for _ in range(3):
                a.hello(seq=0, version=3, flags=a.flags)  # asks for an answer
                self.assertEqual(a.wait_node(), a.assigned, "a repeated HELLO keeps the node")
        finally:
            a.close()

    def test_request_and_reply_between_machines(self):
        a = Machine(self.srv.port)
        b = Machine(self.srv.port)
        try:
            q = tfunc(41, did=b.assigned, sid=a.assigned) + b"x" * 20
            q = bytes([len(q)]) + q[1:]
            a.send_msg(q)
            got = b.recv_msg()
            self.assertEqual(got, q, "B gets A's request unchanged")
            r = bytearray(got)
            r[1:3] = struct.pack("<H", a.assigned)
            r[4:6] = struct.pack("<H", b.assigned)
            r[10] |= 0x80
            b.send_msg(bytes(r))
            self.assertEqual(a.recv_msg(), bytes(r), "A gets B's reply unchanged")
        finally:
            a.close()
            b.close()

    def test_tdfsd_still_serves(self):
        a = Machine(self.srv.port)
        try:
            r = a.request(tfunc(10, did=0x0101, sid=a.assigned))
            self.assertEqual(struct.unpack("<H", r[1:3])[0], a.assigned)
            self.assertTrue(r[10] & 0x80)
        finally:
            a.close()

    def assert_no_service(self, r, frm, to):
        """The reply NETMGR gives without NETSVC: from the node asked, AL = FF."""
        did, pid, sid = struct.unpack("<HBH", r[1:6])
        self.assertEqual((did, sid), (to, frm))
        self.assertTrue(r[10] & 0x80)
        self.assertEqual(r[11], 0xFF)

    def test_unknown_node(self):
        a = Machine(self.srv.port)
        try:
            r = a.request(tfunc(41, did=0x0150, sid=a.assigned))
            self.assert_no_service(r, 0x0150, a.assigned)
            self.assertEqual(a.unreach, [])
        finally:
            a.close()

    def test_claim_and_conflict(self):
        c = Machine(self.srv.port, node=0x0105)
        d = Machine(self.srv.port, node=0x0105)
        try:
            self.assertEqual(c.assigned, 0x0105)
            self.assertEqual(d.assigned, 0, "a second claim of the same node stays private")
        finally:
            c.close()
            d.close()

    def test_legacy_peer_is_private(self):
        """A version 2 driver that says 0x0100 keeps today's private link:
        every request is tdfsd's, whatever its MSGDID."""
        p = P.Peer(self.srv.port)
        p.handshake()
        try:
            r = p.request(tfunc(10, did=0x0150, sid=0x0100))
            self.assertTrue(r[10] & 0x80)
        finally:
            p.close()

    def test_machine_gone(self):
        a = Machine(self.srv.port)
        b = Machine(self.srv.port)
        gone = b.assigned
        b.close()
        try:
            self.assertEqual(a.expect_unreach(), gone)
            self.assert_no_service(a.request(tfunc(41, did=gone, sid=a.assigned)), gone, a.assigned)
        finally:
            a.close()

    def test_no_old_answers_after_unreach(self):
        """Answers of a machine that has gone, still queued behind one without
        its ACK, do not follow UNREACH. Those of other machines do."""
        a, b, c = (Machine(self.srv.port) for _ in range(3))
        gone = b.assigned
        try:
            def answer(m, n):
                r = bytearray(tfunc(41, did=a.assigned, sid=m.assigned))
                r[10] |= 0x80
                r[14] = n
                m.send_msg(bytes(r))
            for n in range(4):      # a acknowledges none of them yet
                answer(b, n)
            answer(c, 77)
            b.close()
            time.sleep(0.3)
            got = []
            while (m := a.recv_msg(1.0)) is not None:
                got.append((m[4] | m[5] << 8, m[14]))
            self.assertEqual(a.expect_unreach(), gone)
            self.assertEqual(got, [(gone, 0), (c.assigned, 77)])
        finally:
            a.close()
            c.close()

    def test_silent_server_is_reported(self):
        """A machine that others use gets no long silence: whoever waits for
        its answer is told after the PINGs, and the next request is refused."""
        a, b = Machine(self.srv.port), Machine(self.srv.port)
        gone = b.assigned
        try:
            a.send_msg(tfunc(41, did=gone, sid=a.assigned))
            self.assertEqual(a.expect_unreach(timeout=11), gone)
            self.assert_no_service(a.request(tfunc(41, did=gone, sid=a.assigned)), gone, a.assigned)
        finally:
            a.close()
            b.close()

    def test_polled_peer_takes_no_requests(self):
        a = Machine(self.srv.port)
        pc = Machine(self.srv.port, flags=P.HF_POLLED)
        try:
            r = a.request(tfunc(41, did=pc.assigned, sid=a.assigned))
            self.assertEqual(r[11], 0xFF)
        finally:
            a.close()
            pc.close()


class NoRouteTest(unittest.TestCase):
    def test_tdfsd_only(self):
        srv = Tdfsd("route = tdfsd-only\n")
        try:
            a = Machine(srv.port)
            b = Machine(srv.port)
            r = a.request(tfunc(41, did=b.assigned, sid=a.assigned))
            self.assertEqual(r[11], 0xFF)
            self.assertIsNone(b.recv_msg(timeout=0.5))
            a.close()
            b.close()
        finally:
            srv.stop()


def free_udp_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class EtherNodeTest(unittest.TestCase):
    """Fixed nodes by MAC (peer = ...) and remembered nodes (nodefile)."""

    def start(self):
        conf = ("listen = none\nsysdir = %s\nether = udp:127.0.0.1:%d\nassign = 0x0120-0x0130\n"
                "peer = 0x0114 mac 52:54:00:AA:00:14\nnodefile = %s\n" % (self.tmp, self.eport, self.nodefile))
        cfgfile = os.path.join(self.tmp, "tdfsd.conf")
        with open(cfgfile, "w") as f:
            f.write(conf)
        log = open(os.path.join(self.tmp, "tdfsd.log"), "a")
        proc = subprocess.Popen([os.path.join(ROOT, "tdfsd"), "-c", cfgfile, "-vv"], stderr=log)
        log.close()
        time.sleep(0.3)
        return proc

    def stop(self, proc):
        proc.terminate()
        proc.wait()

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tdfsd-enode-")
        self.eport = free_udp_port()
        self.nodefile = os.path.join(self.tmp, "nodes")

    def tearDown(self):
        if os.environ.get("KEEP"):
            print("logs in", self.tmp)
        else:
            shutil.rmtree(self.tmp)

    def node_of(self, mac):
        """Send a version 3 HELLO asking for a node from MAC; return the node."""
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind(("127.0.0.1", 0))
        s.connect(("127.0.0.1", self.eport))
        mac = bytes.fromhex(mac.replace(":", ""))
        pl = struct.pack("<BBHI", 3, P.HF_ASSIGN, 0x0100, int.from_bytes(os.urandom(4), "little"))
        f = b"\xff" * 6 + mac + b"\x88\xb5" + struct.pack("<HBB", len(pl), P.HELLO, 0) + pl
        s.send(f.ljust(60, b"\0"))
        end = time.time() + 2
        try:
            while time.time() < end:
                s.settimeout(max(0.01, end - time.time()))
                try:
                    r = s.recv(2048)
                except socket.timeout:
                    break
                n, t, seq = struct.unpack("<HBB", r[14:18])
                if r[0:6] == mac and t == P.HELLO and n >= 10:
                    node = struct.unpack("<H", r[18 + 8:18 + 10])[0]
                    if node:
                        return node
            return 0
        finally:
            s.close()

    def test_pinned_and_remembered(self):
        proc = self.start()
        try:
            self.assertEqual(self.node_of("52:54:00:aa:00:14"), 0x0114)
            first = self.node_of("52:54:00:aa:00:01")
            self.assertEqual(first, 0x0120)
        finally:
            self.stop(proc)
        with open(self.nodefile) as f:
            self.assertIn("0x0120 mac 52:54:00:aa:00:01", f.read())
        proc = self.start()
        try:
            # a new machine first: it must not take the remembered node
            self.assertEqual(self.node_of("52:54:00:aa:00:02"), 0x0121)
            self.assertEqual(self.node_of("52:54:00:aa:00:01"), 0x0120)
        finally:
            self.stop(proc)


if __name__ == "__main__":
    unittest.main()
