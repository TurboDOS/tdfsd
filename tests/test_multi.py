"""Multiple tdfsd servers on one Ethernet segment (mcast: transport):
controller startup probe & conflict resolution, member mode, routed file access
through the controller, UNREACH session cleanup, and member second circuit.

    python3 tests/test_multi.py        (from the repository root, after make)
"""
import os
import shutil
import signal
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
TDFSD = os.path.join(ROOT, "tdfsd")
BCAST = b"\xff" * 6
DATA, ACK, HELLO, PING, PONG, UNREACH = 1, 2, 3, 4, 5, 6
HF_ASSIGN = 0x02
HF_SERVER = 0x04
HF_CTRL = 0x08


def free_udp_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def free_tcp_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def eframe(dst, src, ftype, seq, payload=b""):
    f = dst + src + b"\x88\xb5" + struct.pack("<HBB", len(payload), ftype, seq) + payload
    return f.ljust(60, b"\0")


def open_msg(name, did, sid, opr=1, readonly=False):
    n, t = name.split(".")
    fcb = bytearray(37)
    fcb[0] = 1
    fcb[1:12] = (n.ljust(8) + t.ljust(3)).encode()
    if readonly:
        fcb[6] |= 0x80
    body = bytearray([0, 15, 0, 0, 0, 0, 0, 0]) + fcb
    return P.message(did=did, sid=sid, oid=sid, fcd=0x28, body=body, opr=opr)


def make_mcast_sock(group, port):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, "SO_REUSEPORT"):
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    s.bind(("", port))
    mreq = struct.pack("4s4s", socket.inet_aton(group), socket.inet_aton("0.0.0.0"))
    try:
        s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
    except OSError:
        mreq = struct.pack("4s4s", socket.inet_aton(group), socket.inet_aton("127.0.0.1"))
        s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton("127.0.0.1"))
    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
    return s


class McastSlave:
    """A simulated version-3 TurboDOS machine on a multicast Ethernet hub."""

    def __init__(self, group, port, mac, boot_id=None):
        self.group, self.port, self.mac = group, port, mac
        self.boot_id = boot_id or int.from_bytes(os.urandom(4), "little")
        self.sock = make_mcast_sock(group, port)
        self.peer = BCAST
        self.txseq = 0
        self.last = None
        self.node = 0

    def close(self):
        self.sock.close()

    def send(self, ftype, seq, payload=b""):
        self.sock.sendto(eframe(self.peer, self.mac, ftype, seq, payload), (self.group, self.port))

    def recv(self, timeout=2.0):
        end = time.time() + timeout
        while time.time() < end:
            self.sock.settimeout(max(0.01, end - time.time()))
            try:
                f, _ = self.sock.recvfrom(2048)
            except socket.timeout:
                return None
            if len(f) < 18 or f[12:14] != b"\x88\xb5" or f[0:6] != self.mac:
                continue
            n, t, s = struct.unpack("<HBB", f[14:18])
            return t, s, f[18:18 + n], f[6:12]
        return None

    def connect(self):
        """Broadcast HELLO with ASSIGN and wait for the controller's answer."""
        self.send(HELLO, 0, struct.pack("<BBHI", 3, HF_ASSIGN, 0x0100, self.boot_id))
        end = time.time() + 3.0
        while time.time() < end:
            fr = self.recv(end - time.time())
            if not fr:
                break
            t, s, pl, src = fr
            if t == HELLO and len(pl) >= 10:
                self.peer = src
                flags = pl[1]
                node = struct.unpack("<H", pl[8:10])[0]
                if node:
                    self.node = node
                    return flags, src, node
        raise AssertionError("timed out waiting for controller HELLO + node")

    def request(self, msg, timeout=3.0):
        self.send(DATA, self.txseq, msg)
        got_ack, reply = False, None
        end = time.time() + timeout
        while not (got_ack and reply):
            fr = self.recv(max(0.05, end - time.time()))
            assert fr, "timed out waiting for reply"
            t, s, pl, _ = fr
            if t == ACK and s == self.txseq:
                got_ack = True
            elif t == DATA:
                if s & 0x80 and ((s >> 6) & 1) == self.txseq:
                    got_ack = True
                self.send(ACK, s & 1)
                if (s & 1) != self.last:
                    self.last = s & 1
                    reply = pl
            elif t == PING:
                self.send(PONG, 0)
        self.txseq ^= 1
        return reply


def start_tdfsd(tmp, name, conf_text):
    cpath = os.path.join(tmp, f"{name}.conf")
    lpath = os.path.join(tmp, f"{name}.log")
    with open(cpath, "w") as f:
        f.write(conf_text)
    lf = open(lpath, "w")
    p = subprocess.Popen([TDFSD, "-c", cpath, "-vv"], stderr=lf)
    return p, lf, lpath


def read_text(path):
    with open(path) as f:
        return f.read()


class MultiTdfsdTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tdfsd-multi-")
        self.procs = []
        self.files = []

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    p.kill()
        for f in self.files:
            f.close()
        if not os.environ.get("KEEP"):
            shutil.rmtree(self.tmp)

    def spawn(self, name, conf_text):
        p, lf, lp = start_tdfsd(self.tmp, name, conf_text)
        self.procs.append(p)
        self.files.append(lf)
        return p, lp

    def test_second_controller_exits(self):
        port = free_udp_port()
        group = "230.0.0.1"
        p1, l1 = self.spawn("ctrl1", f"""
listen = none
node = 0x0101
sysdir = {self.tmp}
ether = mcast:{group}:{port}
mac = 02:00:54:44:00:01
probe = 1
""")
        time.sleep(0.8)  # let ctrl1 finish its 1 probe (500ms) and go live
        self.assertIsNone(p1.poll(), "ctrl1 should be running")

        p2, l2 = self.spawn("ctrl2", f"""
listen = none
node = 0x0101
sysdir = {self.tmp}
ether = mcast:{group}:{port}
mac = 02:00:54:44:00:02
probe = 2
""")
        rc = p2.wait(timeout=4)
        self.assertEqual(rc, 1, "second controller must exit with status 1")
        self.assertIsNone(p1.poll(), "first controller must stay running")
        log2 = read_text(l2)
        self.assertIn("already owns circuit 01", log2)
        log1 = read_text(l1)
        self.assertIn("answered controller probe", log1)
        self.assertNotIn("Ethernet peer", log1)

    def test_simultaneous_controllers_mac_tiebreak(self):
        port = free_udp_port()
        group = "230.0.0.1"
        p1, _ = self.spawn("lo", f"""
listen = none
node = 0x0101
sysdir = {self.tmp}
ether = mcast:{group}:{port}
mac = 02:00:54:44:00:10
probe = 2
""")
        p2, l2 = self.spawn("hi", f"""
listen = none
node = 0x0101
sysdir = {self.tmp}
ether = mcast:{group}:{port}
mac = 02:00:54:44:00:20
probe = 2
""")
        rc2 = p2.wait(timeout=4)
        self.assertEqual(rc2, 1, "higher-MAC controller must lose tiebreak")
        time.sleep(1.2)
        self.assertIsNone(p1.poll(), "lower-MAC controller must win and stay up")
        self.assertIn("already owns circuit 01", read_text(l2))

    def test_member_serves_via_controller_and_unreach_cleans_up(self):
        port = free_udp_port()
        group = "230.0.0.1"
        d_ctrl = os.path.join(self.tmp, "ctrlA")
        d_memb = os.path.join(self.tmp, "membA")
        os.makedirs(d_ctrl)
        os.makedirs(d_memb)
        with open(os.path.join(d_ctrl, "CTRL.TXT"), "wb") as f:
            f.write(b"from controller\r\n")
        with open(os.path.join(d_memb, "MEMB.TXT"), "wb") as f:
            f.write(b"from member\r\n")

        p_ctrl, _ = self.spawn("ctrl", f"""
listen = none
node = 0x0101
sysdir = {self.tmp}
drive A = {d_ctrl}
ether = mcast:{group}:{port}
mac = 02:00:54:44:01:01
probe = 1
""")
        time.sleep(0.8)
        self.assertIsNone(p_ctrl.poll())

        p_memb, l_memb = self.spawn("memb", f"""
listen = none
controller = no
node = 0x0102
sysdir = {self.tmp}
drive A = {d_memb}
ether = mcast:{group}:{port}
mac = 02:00:54:44:01:02
""")
        # Wait for member to bind to controller and get node confirmed
        deadline = time.time() + 4.0
        while time.time() < deadline:
            if "confirmed node 0x0102" in read_text(l_memb):
                break
            time.sleep(0.1)
        self.assertIn("confirmed node 0x0102", read_text(l_memb))

        s1 = McastSlave(group, port, bytes.fromhex("525400001001"))
        s2 = McastSlave(group, port, bytes.fromhex("525400001002"))
        try:
            flags, c_mac, n1 = s1.connect()
            self.assertTrue(flags & HF_CTRL)
            self.assertEqual(c_mac, bytes.fromhex("020054440101"))
            self.assertEqual(n1, 0x0120)

            _, _, n2 = s2.connect()
            self.assertEqual(n2, 0x0121)

            # Slave 1 opens CTRL.TXT on controller (0x0101) -> OK
            r = s1.request(open_msg("CTRL.TXT", did=0x0101, sid=n1, readonly=True))
            self.assertEqual(r[11], 0x00)
            # Slave 1 opens MEMB.TXT on controller (0x0101) -> not found
            r = s1.request(open_msg("MEMB.TXT", did=0x0101, sid=n1, readonly=True))
            self.assertEqual(r[11], 0xFF)
            # Slave 1 opens MEMB.TXT on member (0x0102) exclusively -> OK (routed via controller!)
            r = s1.request(open_msg("MEMB.TXT", did=0x0102, sid=n1, readonly=False))
            self.assertEqual(r[11], 0x00)
            # Slave 2 tries to open MEMB.TXT exclusively on member -> refused (busy/locked)
            r = s2.request(open_msg("MEMB.TXT", did=0x0102, sid=n2, readonly=False))
            self.assertNotEqual(r[11], 0x00)

            # Simulate Slave 1 restart (new boot id -> controller sends UNREACH 0x0120 to member)
            s1.boot_id ^= 0x12345678
            s1.txseq = 0
            s1.last = None
            s1.connect()
            time.sleep(0.3)

            # Now Slave 2 can open MEMB.TXT exclusively on member because UNREACH dropped s1's handle!
            r = s2.request(open_msg("MEMB.TXT", did=0x0102, sid=n2, readonly=False))
            self.assertEqual(r[11], 0x00)
        finally:
            s1.close()
            s2.close()

    def test_paused_tdfsd_is_found_again(self):
        """The member, then the controller, stands still for longer than the
        other waits; machines reach the member's files again afterwards."""
        port, group = free_udp_port(), "230.0.0.1"
        d_memb = os.path.join(self.tmp, "membP")
        os.makedirs(d_memb)
        with open(os.path.join(d_memb, "MEMB.TXT"), "wb") as f:
            f.write(b"from member\r\n")
        p_ctrl, _ = self.spawn("ctrlP", f"""
listen = none
node = 0x0101
sysdir = {self.tmp}
ether = mcast:{group}:{port}
mac = 02:00:54:44:01:01
probe = 1
""")
        time.sleep(0.8)
        p_memb, _ = self.spawn("membP", f"""
listen = none
controller = no
node = 0x0102
sysdir = {self.tmp}
drive A = {d_memb}
ether = mcast:{group}:{port}
mac = 02:00:54:44:01:02
""")
        time.sleep(1.5)
        for n, proc in enumerate((None, p_memb, p_ctrl)):
            if proc:
                proc.send_signal(signal.SIGSTOP)
                time.sleep(12)
                proc.send_signal(signal.SIGCONT)
                time.sleep(4)
            s = McastSlave(group, port, bytes([0x52, 0x54, 0, 0, 0x20, n]))
            try:
                _, _, node = s.connect()
                for _ in range(3):  # leaves the links on either sequence bit
                    r = s.request(open_msg("MEMB.TXT", did=0x0102, sid=node, readonly=True))
                    self.assertEqual(r[11], 0x00, "after the pause of " + ("nobody", "the member", "the controller")[n])
            finally:
                s.close()

    def test_member_second_circuit(self):
        eport = free_udp_port()
        tport = free_tcp_port()
        group = "230.0.0.1"
        d_ctrl = os.path.join(self.tmp, "ctrlA2")
        d_memb = os.path.join(self.tmp, "membA2")
        os.makedirs(d_ctrl)
        os.makedirs(d_memb)
        with open(os.path.join(d_ctrl, "CTRL.TXT"), "wb") as f:
            f.write(b"controller file\r\n")
        with open(os.path.join(d_memb, "MEMB.TXT"), "wb") as f:
            f.write(b"member file\r\n")

        self.spawn("ctrl2c", f"""
listen = none
node = 0x0101
sysdir = {self.tmp}
drive A = {d_ctrl}
ether = mcast:{group}:{eport}
mac = 02:00:54:44:02:01
probe = 1
""")
        time.sleep(0.8)

        _, l_memb = self.spawn("memb2c", f"""
listen = 127.0.0.1:{tport}
controller = no
node = 0x0102
local_node = 0x0201
sysdir = {self.tmp}
drive A = {d_memb}
ether = mcast:{group}:{eport}
mac = 02:00:54:44:02:02
""")
        deadline = time.time() + 4.0
        while time.time() < deadline:
            if "confirmed node 0x0102" in read_text(l_memb):
                break
            time.sleep(0.1)
        self.assertIn("confirmed node 0x0102", read_text(l_memb))

        # Connect a local TCP peer on member's second circuit (0x02xx)
        lp = P.Peer(tport, node=0x0200)
        try:
            lp.expect(P.HELLO)
            lp.hello(seq=1, version=3, flags=HF_ASSIGN)
            assigned = 0
            end = time.time() + 2.0
            while time.time() < end:
                fr = lp.recv_frame(max(0.05, end - time.time()))
                if fr and fr[0] == P.HELLO and len(fr[2]) >= 10:
                    assigned = struct.unpack("<H", fr[2][8:10])[0]
                    if assigned:
                        break
            self.assertEqual(assigned, 0x0220, "local peer should get node on second circuit 0x02")

            def v3_req(msg):
                lp.send(P.DATA, lp.txseq, msg)
                got_ack, reply = False, None
                dl = time.time() + 3.0
                while not (got_ack and reply):
                    fr = lp.recv_frame(max(0.05, dl - time.time()), auto=False)
                    self.assertIsNotNone(fr, "timed out waiting for v3 reply")
                    t, s, pl = fr
                    if t == P.ACK and s == lp.txseq:
                        got_ack = True
                    elif t == P.DATA:
                        if s & 0x80 and ((s >> 6) & 1) == lp.txseq:
                            got_ack = True
                        lp.send(P.ACK, s & 1)
                        if (s & 1) != lp.last_rx_seq:
                            lp.last_rx_seq = s & 1
                            reply = pl
                    elif t == P.PING:
                        lp.send(P.PONG, 0)
                lp.txseq ^= 1
                return reply

            # Local peer opens MEMB.TXT on member's local node (0x0201) -> OK
            r = v3_req(open_msg("MEMB.TXT", did=0x0201, sid=assigned, readonly=True))
            self.assertEqual(r[11], 0x00)
            # Local peer opens CTRL.TXT on Ethernet controller (0x0101) via uplink -> OK!
            r = v3_req(open_msg("CTRL.TXT", did=0x0101, sid=assigned, readonly=True))
            self.assertEqual(r[11], 0x00)
        finally:
            lp.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
