"""scripts/tdattach through a real tdfsd, against a simulated machine with
the ATTACH module (turbodos/ATTACH.A). No TurboDOS needed; the module itself
is tested by qemu_gate6.py.

    python3 tests/test_attach.py       (from the repository root, after make)
"""
import os
import re
import struct
import subprocess
import sys
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_route import ROOT, Machine, Tdfsd  # noqa: E402

BASE = 5


class Slave(threading.Thread):
    """A machine that echoes what is typed and prints a prompt after CR."""

    def __init__(self, port, version=2, module=True):
        super().__init__(daemon=True)
        self.m = Machine(port)
        self.version, self.module = version, module
        self.owner = None           # node, 0 = attached but did not say
        self.typed, self.out = b"", bytearray()
        self.refuse = 3             # answer "input buffer full" this often
        self.calls = []
        self.ended = False

    def run(self):
        while not self.ended:
            q = self.m.recv_msg(0.1)
            if q:
                self.m.send_msg(self.answer(bytearray(q)))

    def stop(self):
        self.ended = True
        self.join()
        self.m.close()

    def answer(self, q):
        al, fn, bl, bh = 0, q[0x0C], q[0x10], q[0x11]
        self.calls.append((fn, bl, bh))
        if fn == 41:
            assert q[0x0D] == 0 and len(q) == 0x13 + 128
            rec = q[0x13:]
            if bl == 0:
                al = BASE if self.module and rec[:8] == b"ATTACH\0\0" else 0
            else:
                al = self.function(bl - BASE, bh, rec)
            q[0x13:] = rec
        q[0x0A] |= 0x80
        q[0x0B] = al
        q[1:3], q[4:6] = q[4:6], q[1:3]
        return bytes(q)

    def function(self, fn, bh, rec):
        caller = struct.unpack("<H", rec[4:6])[0] if rec[:4] == b"FROM" and self.version > 1 else 0
        if fn == 0 and bh == 0xFF:
            al = 0xFE
            if self.owner is None:
                self.owner, al = caller, 0xFB
            if caller:
                rec[:14] = b"ATTACH" + struct.pack("<BBHHH", 2, 5, self.owner, self.m.assigned, 500)
            return al
        if self.owner and caller and caller != self.owner:
            return 0xFE if fn == 0 else 0xFF
        if fn == 0:
            self.owner = None
            return 0xFF
        assert fn == 1, fn
        if self.owner is None:
            return 0xFF
        al = 0
        if bh != 0xFF and self.refuse:
            self.refuse -= 1
            al = 1
        elif bh != 0xFF:
            self.typed += bytes([bh])
            self.out += b"\r\n" + b"~}" * 200 + b"\r\n0A}" if bh == 13 else bytes([bh])
        n = min(127, len(self.out))
        rec[0:1 + n] = bytes([n]) + self.out[:n]
        del self.out[:n]
        return al


class AttachTests(unittest.TestCase):
    def setUp(self):
        self.srv = Tdfsd()
        self.addCleanup(self.srv.stop)

    def slave(self, **kw):
        s = Slave(self.srv.port, **kw)
        s.start()
        self.addCleanup(s.stop)
        return s

    def tool(self, node, *args):
        return subprocess.run([os.path.join(ROOT, "scripts", "tdattach"), "-s", "127.0.0.1:%d" % self.srv.port,
                               "%04X" % node] + list(args), capture_output=True, timeout=30, stdin=subprocess.DEVNULL)

    def test_command(self):
        """Input is sent again when refused, the output is complete, and a
        prompt character in the middle does not end the command."""
        for version in (1, 2):
            s = self.slave(version=version)
            r = self.tool(s.m.assigned, "-c", "DIR A:", "-c", "X")
            self.assertEqual((r.returncode, r.stderr), (0, b""))
            self.assertEqual(s.typed, b"DIR A:\rX\r")
            end = b"\r\n" + b"~}" * 200 + b"\r\n0A}"
            self.assertEqual(r.stdout, b"DIR A:" + end + b"X" + end + b"\n")
            self.assertIsNone(s.owner)
            self.assertEqual(s.calls[-2:], [(41, BASE, 0), (0, 0, 0)])

    def test_status_busy_and_force(self):
        s = self.slave()
        r = self.tool(s.m.assigned, "--status")
        self.assertRegex(r.stdout, rb"version 2, free")
        s.owner = 0x0199
        self.assertRegex(self.tool(s.m.assigned, "--status").stdout, rb"in use by 0199")
        r = self.tool(s.m.assigned, "-c", "DIR")
        self.assertEqual((r.returncode, s.owner), (1, 0x0199))
        self.assertIn(b"attached already by 0199", r.stderr)
        self.assertEqual(self.tool(s.m.assigned, "-f", "-c", "DIR").returncode, 0)
        self.assertIsNone(s.owner)

    def test_no_prompt(self):
        s = self.slave()
        r = self.tool(s.m.assigned, "-t", "1", "-p", "never", "-c", "DIR")
        self.assertEqual(r.returncode, 1)
        self.assertIn(b"no prompt within 1 second", r.stderr)
        self.assertIsNone(s.owner)

    def test_nobody_there(self):
        self.assertIn(b"no machine 0150", self.tool(0x0150, "--status").stderr)
        s = self.slave(module=False)
        self.assertIn(b"has no ATTACH module", self.tool(s.m.assigned, "--status").stderr)

    def test_no_server(self):
        r = subprocess.run([os.path.join(ROOT, "scripts", "tdattach"), "-s", "127.0.0.1:1", "0120", "--status"],
                           capture_output=True, timeout=30)
        self.assertEqual(r.returncode, 1)
        self.assertTrue(re.match(rb"tdattach: cannot reach tdfsd at 127.0.0.1:1: ", r.stderr))


if __name__ == "__main__":
    unittest.main()
