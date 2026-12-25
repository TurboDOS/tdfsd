"""Link-layer and download tests for tdfsd, run against a real tdfsd process.

    python3 tests/test_link.py        (from the repository root, after make)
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


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class ServerTest(unittest.TestCase):
    """Starts one tdfsd for the tests of a class; conf is its tdfsd.conf."""
    conf = ""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="tdfsd-test-")
        cls.image = bytes((i * 7 + 3) & 0xFF for i in range(300))
        with open(os.path.join(cls.tmp, "osslaveq.sys"), "wb") as f:
            f.write(cls.image)
        with open(os.path.join(cls.tmp, "tdfsd.conf"), "w") as f:
            f.write(cls.conf)
        cls.port = free_port()
        cls.log = open(os.path.join(cls.tmp, "tdfsd.log"), "w")
        cls.proc = subprocess.Popen(
            [os.path.join(ROOT, "tdfsd"), "-l", "127.0.0.1:%d" % cls.port, "-s", cls.tmp, "-vv",
             "-c", os.path.join(cls.tmp, "tdfsd.conf")],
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

    def tearDown(self):
        self.p.close()


class TdfsdTest(ServerTest):
    def setUp(self):
        self.p = P.Peer(self.port)
        self.p.handshake()

    def test_hello_payload(self):
        q = P.Peer(self.port)
        t, seq, pl = q.expect(P.HELLO)
        ver, flags, node, boot, yours = struct.unpack("<BBHIH", pl)
        self.assertEqual((ver, node, yours), (3, 0x0101, 0))
        # without an answer the server repeats its HELLO about once a second
        t, seq, pl2 = q.expect(P.HELLO, timeout=2.0)
        self.assertEqual(pl, pl2)
        q.close()

    def test_data_before_hello(self):
        """After a restart of tdfsd the driver sends its request again before
        it has seen our HELLO: no answer until it has."""
        msg = P.message(pid=0, oid=0, opr=0, body=b"Q")
        q = P.Peer(self.port)
        q.send(P.DATA, 0, msg)
        q.expect(P.HELLO)
        self.assertIsNone(q.recv_frame(timeout=0.4, auto=False))
        q.hello(seq=1)
        self.assertIsNone(q.recv_frame(timeout=0.2, auto=False))
        self.assertEqual(len(q.request(msg)), 139)
        q.close()
        # a boot loader that knows no HELLO
        q = P.Peer(self.port)
        time.sleep(1.6)
        self.assertEqual(len(q.request(msg)), 139)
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


RECORD = P.message(pid=0, oid=0, opr=0, body=b"Q")     # answer: 128 bytes, MSGLEN 8B
SUFFIX = P.message(pid=0, oid=0, opr=0, body=b"\x05")  # answer: 1 byte, MSGLEN 0C


class LongPauseTest(ServerTest):
    """A side that stands still for seconds (a paused machine, a stalled disk).
    Whatever happens, a program must get the answer to its own request or an
    error; never another request's answer, and never nothing."""

    def setUp(self):
        self.p = P.Driver(self.port)

    def halt(self):
        """tdfsd stands still, as with a stalled disk; the driver does not."""
        os.kill(self.proc.pid, signal.SIGSTOP)
        self.addCleanup(os.kill, self.proc.pid, signal.SIGCONT)

    def resume(self):
        os.kill(self.proc.pid, signal.SIGCONT)

    def answer(self, msg, n):
        """The answer to msg, asking again when TurboDOS reports an error."""
        for _ in range(3):
            r = self.p.call(msg, timeout=5)
            self.assertIsNotNone(r, "lost answer: the program would hang")
            if r != "crash":
                self.assertEqual(r[0], n, "wrong answer: it belongs to another request")
                return
        self.fail("no answer after three tries")

    def test_paused_machine_gets_its_answers(self):
        """The machine stands still for longer than the 8 s after which tdfsd
        used to forget the link, then goes on where it was."""
        self.answer(SUFFIX, 12)  # the driver's last accepted seq is now 0
        self.assertEqual(self.p.lastrx, 0)
        time.sleep(10)
        self.answer(SUFFIX, 12)
        self.answer(RECORD, 0x8B)

    def test_answer_survives_a_pause(self):
        """The pause comes between the request and its answer."""
        self.answer(SUFFIX, 12)
        self.p.send(P.DATA, self.p.txseq, RECORD)
        time.sleep(10)
        r = self.p.reply(5)
        self.assertIsNotNone(r, "lost answer: the program would hang")
        self.assertEqual(r[0], 0x8B)
        self.p.txseq ^= 1
        self.answer(SUFFIX, 12)
        self.assertEqual(self.p.crashes, 0)

    def test_unacknowledged_answer_is_not_dropped(self):
        """Nothing tdfsd sends arrives for 5 s (more than 6 sends)."""
        self.answer(SUFFIX, 12)
        self.p.send(P.DATA, self.p.txseq, RECORD)
        end = time.time() + 5
        while time.time() < end:
            self.p.recv_frame(max(0, end - time.time()), auto=False)
        self.p.txseq ^= 1  # its ACK is taken as seen, only the answer is not
        r = self.p.reply(5)
        self.assertIsNotNone(r, "lost answer: the program would hang")
        self.assertEqual(r[0], 0x8B)

    def test_request_given_up_while_tdfsd_stood_still(self):
        """The driver gave up a request; tdfsd finds its copies afterwards."""
        self.answer(SUFFIX, 12)
        self.halt()
        self.assertFalse(self.p.transmit(RECORD))
        self.resume()
        time.sleep(1)
        self.answer(SUFFIX, 12)
        self.answer(RECORD, 0x8B)

    def test_next_request_waits_behind_one_given_up(self):
        """The same, but the next request is already on the line as well."""
        self.answer(SUFFIX, 12)
        self.halt()
        self.assertFalse(self.p.transmit(RECORD))
        self.p.send(P.DATA, self.p.txseq, SUFFIX)
        self.resume()
        self.answer(SUFFIX, 12)
        self.answer(RECORD, 0x8B)

    def test_short_stall_costs_nothing(self):
        """The driver is still trying when tdfsd goes on: no error at all."""
        self.answer(SUFFIX, 12)
        self.halt()
        for _ in range(4):
            self.p.send(P.DATA, self.p.txseq, RECORD)
            time.sleep(0.5)
        self.resume()
        self.answer(RECORD, 0x8B)
        self.answer(SUFFIX, 12)
        self.assertEqual(self.p.crashes, 0)

    def test_request_given_up_on_a_broken_line(self):
        """tdfsd got the request, but nothing it sent came back; the driver
        gave up and sends another request with the same sequence bit."""
        self.answer(SUFFIX, 12)
        for _ in range(3):
            self.p.send(P.DATA, self.p.txseq, RECORD)
            time.sleep(0.5)
        while self.p.recv_frame(0.1, auto=False):
            pass
        self.answer(SUFFIX, 12)
        self.answer(RECORD, 0x8B)


# A stalled disk inside one request: the next fread takes as many seconds as
# the file $TDFSD_STALL says.
STALL = """
#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>
size_t fread(void *p, size_t s, size_t n, FILE *f)
{
    size_t (*real)(void *, size_t, size_t, FILE *) = dlsym(RTLD_NEXT, "fread");
    const char *name = getenv("TDFSD_STALL");
    int stall = 0;
    double t = 0;
    FILE *c = fopen(name, "r");
    if (c) {
        stall = fscanf(c, "%lf", &t) == 1;
        fclose(c);
        unlink(name);
    }
    if (stall)
        usleep((useconds_t)(t * 1e6));
    return real(p, s, n, f);
}
"""


class SlowRequestTest(ServerTest):
    """The request itself takes long, and so does its answer."""

    @classmethod
    def setUpClass(cls):
        cls.shim = tempfile.mkdtemp(prefix="tdfsd-stall-")
        src, lib = os.path.join(cls.shim, "stall.c"), os.path.join(cls.shim, "stall.so")
        cls.stall = os.path.join(cls.shim, "stall")
        with open(src, "w") as f:
            f.write(STALL)
        subprocess.check_call(["cc", "-shared", "-fPIC", "-o", lib, src, "-ldl"])
        os.environ.update(LD_PRELOAD=lib, TDFSD_STALL=cls.stall)
        try:
            super().setUpClass()
        finally:
            del os.environ["LD_PRELOAD"], os.environ["TDFSD_STALL"]

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(cls.shim)

    def setUp(self):
        self.p = P.Driver(self.port)
        self.assertEqual(self.p.call(SUFFIX)[0], 12)

    def slow(self, seconds):
        with open(self.stall + ".new", "w") as f:
            f.write(str(seconds))
        os.rename(self.stall + ".new", self.stall)

    def test_answer_that_comes_too_late(self):
        """The driver gave up; the late answer must not reach a program."""
        self.slow(4)
        self.assertEqual(self.p.call(RECORD), "crash")
        for _ in range(3):
            r = self.p.call(SUFFIX, timeout=5)
            self.assertIsNotNone(r, "lost answer: the program would hang")
            if r != "crash":
                break
        self.assertEqual(r[0], 12, "wrong answer: it belongs to another request")

    def test_answer_that_comes_in_time(self):
        self.slow(1.8)
        self.assertEqual(self.p.call(RECORD)[0], 0x8B)
        self.assertEqual(self.p.call(SUFFIX)[0], 12)
        self.assertEqual(self.p.crashes, 0)


class SilenceTest(ServerTest):
    """A machine silent for longer than tdfsd waits (silence = 5 here)."""
    conf = "silence = 5\n"

    def setUp(self):
        self.p = P.Driver(self.port)

    def test_forgotten_machine_is_told(self):
        """The driver learns it once and goes on without a lost answer."""
        for start in (SUFFIX, RECORD):  # leave the driver on either seq
            self.assertNotIn(self.p.call(start), (None, "crash"))
            seen = self.p.crashes
            time.sleep(8)
            r = self.p.call(SUFFIX, timeout=5)
            if r == "crash":
                r = self.p.call(SUFFIX, timeout=5)
            self.assertIsNotNone(r, "lost answer: the program would hang")
            self.assertEqual(r[0], 12)
            self.assertEqual(self.p.crashes, seen + 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
