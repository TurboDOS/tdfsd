"""scripts/tdattach through a real tdfsd, against a simulated machine with
the ATTACH module (turbodos/ATTACH.A). No TurboDOS needed; the module itself
is tested by qemu_gate7.py.

    python3 tests/test_attach.py       (from the repository root, after make)
"""
import os
import pty
import re
import select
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


class Sessions(Slave):
    """Version 3: sessions 2 to 4, as EZATT of the Min-eZ has them."""

    def __init__(self, port):
        self.s = {n: dict(state=0, node=0, name=b"", out=bytearray(b"half a line\r\n0A}"), lost=0) for n in (2, 3, 4)}
        super().__init__(port, version=3)
        self.refuse = 1

    def describe(self, rec, n, back=0):
        x = self.s.get(n, dict(node=0, name=b"", lost=0))
        rec[:27] = (b"ATTACH" + struct.pack("<BBHHHBBBB", 3, 6, x["node"], self.m.assigned, 600, n if n in self.s else 0,
                                            back | x["lost"] << 1, 3, 2) + x["name"].ljust(8, b"\0") + b"\0")

    def function(self, fn, bh, rec):
        assert rec[:4] == b"FROM"
        node, n, how = struct.unpack("<HBB", rec[4:8])
        name = bytes(rec[8:16]).rstrip(b"\0")
        if fn == 5:
            self.describe(rec, bh)
            return self.s[bh]["state"] if bh in self.s else 0xFF
        if fn == 0 and bh == 0xFF:
            back = 0
            self.over = False
            if n == 0:
                left = [k for k, x in self.s.items() if x["state"] == 2 and x["name"] == name and not how & 1]
                n = (left + [k for k, x in self.s.items() if x["state"] == 0] + [0])[0]
                if not n:
                    self.describe(rec, 0)
                    return 0xFE
                back = bool(left)
            elif n not in self.s:
                self.describe(rec, 0)
                return 0xFD
            elif self.s[n]["state"] == 1 and not how & 2:
                self.describe(rec, n)
                return 0xFE
            elif self.s[n]["state"] == 2 and self.s[n]["name"] != name and not how & 2:
                self.describe(rec, n)
                return 0xFC
            self.s[n].update(state=1, node=node, name=name)
            self.describe(rec, n, back)
            self.s[n]["lost"] = 0
            return 0xFB
        x = self.s.get(n)
        if fn == 1 and self.over and not x["out"]:
            rec[:] = b"END".ljust(128, b"\0")
            return 0xFF
        if not x or x["state"] != 1 or x["node"] != node:
            return 0xFE if fn == 0 else 0xFF
        if fn == 0:
            x.update(state=2, node=0)
            return 0xFF
        assert (fn, bh) == (1, 0xFF)        # characters come in the record
        text, al = bytes(rec[17:17 + rec[16]]), 0
        if text and self.refuse:
            self.refuse, al = self.refuse - 1, 1
        else:
            self.typed += text
            if b"LOGOFF\r" in self.typed or b"KICK\r" in self.typed:    # as ATTACHD of TurboDOS-Zig
                self.over = True
            x["out"] += text.replace(b"\r", b"\r\n0A}")
        k = min(127, len(x["out"]))
        rec[0:1 + k] = bytes([k]) + x["out"][:k]
        del x["out"][:k]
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

    def test_sessions(self):
        """Version 3: a free session, back to one's own, other people's."""
        s = Sessions(self.srv.port)
        s.start()
        self.addCleanup(s.stop)
        ask = lambda *a: self.tool(s.m.assigned, *a)
        self.assertEqual(ask("--status").stdout.count(b": free\n"), 3)
        long = "X" * 100                    # more than fits in one request
        self.assertEqual(ask("--as", "john", "-c", long).stdout, b"half a line\r\n0A}" + long.encode() + b"\r\n0A}\n")
        self.assertEqual(s.typed, long.encode() + b"\r")
        self.assertRegex(ask("--status").stdout, rb"session 2: left by john, still logged on in user area 0")
        s.s[2].update(out=bytearray(b"cut off\r\n0A}"), lost=1)
        self.assertEqual(ask("--as", "john", "-c", "Y").stdout, b"0A}Y\r\n0A}\n")
        ask("--as", "john", "--new", "-c", "")
        self.assertEqual([x["name"] for x in s.s.values()], [b"john", b"john", b""])
        r = ask("--as", "mary", "-n", "2", "-c", "")
        self.assertIn(b"session 2 was left by john", r.stderr)
        self.assertEqual((r.returncode, s.s[2]["state"]), (1, 2))
        self.assertEqual(ask("--as", "mary", "-f", "-n", "2", "-c", "").returncode, 0)
        self.assertEqual(s.s[2]["name"], b"mary")
        self.assertIn(b"has 2 to 4", ask("-n", "1", "-c", "").stderr)
        for x in s.s.values():
            x.update(state=1, node=0x0199)
        self.assertIn(b"session 2 is in use by mary at 0199", ask("-n", "2", "-c", "").stderr)
        self.assertIn(b"no session is free", ask("-c", "").stderr)

    def test_end(self):
        """A session that ends is no error, if nothing else was to be typed."""
        s = Sessions(self.srv.port)
        s.start()
        self.addCleanup(s.stop)
        r = self.tool(s.m.assigned, "-p", "never", "-c", "LOGOFF")
        self.assertEqual((r.returncode, r.stderr), (0, b""))
        self.assertIn(b"LOGOFF\r\n", r.stdout)
        s.typed = b""
        r = self.tool(s.m.assigned, "-p", "never", "-c", "LOGOFF", "-c", "DIR")
        self.assertEqual(r.returncode, 1)
        self.assertIn(b"the session ended after 'LOGOFF'", r.stderr)
        s.typed = b""
        r = self.tool(s.m.assigned, "-p", "never", "-c", "KICK")
        self.assertEqual(r.returncode, 1)
        self.assertIn(b"the session ended after 'KICK'", r.stderr)

    def test_one_session(self):
        s = self.slave()
        self.assertIn(b"has only one session", self.tool(s.m.assigned, "-n", "2", "-c", "").stderr)
        self.assertIsNone(s.owner)

    def test_keys(self):
        """On a terminal Backspace (DEL) types ^H, or what -b says."""
        for args, want in (([], b"AB\x08C\x08"), (["-b", "^?"], b"AB\x7fC\x08")):
            s = self.slave()
            s.refuse = 0
            ours, theirs = pty.openpty()
            p = subprocess.Popen([os.path.join(ROOT, "scripts", "tdattach"), "-s", "127.0.0.1:%d" % self.srv.port,
                                  "%04X" % s.m.assigned] + args, stdin=theirs, stdout=theirs, stderr=theirs)
            os.close(theirs)
            try:
                seen = b""
                while b"to detach." not in seen:
                    self.assertTrue(select.select([ours], [], [], 10)[0], seen)
                    seen += os.read(ours, 1024)
                os.write(ours, b"AB\x7fC\x08\x1dd")
                self.assertEqual(p.wait(10), 0)
            finally:
                p.kill()
                p.wait()
                os.close(ours)
            self.assertEqual(s.typed, want)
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
