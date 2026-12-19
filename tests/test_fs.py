"""File-function tests for tdfsd: the Python peer plays a TurboDOS requester
and sends NETREQ-format messages, as NETREQ/NETLOD build them.

    python3 tests/test_fs.py        (from the repository root, after make)
"""
import os
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import peer as P  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# MSGFCD codes from MSGFMT (CP1FMT / TDXFMT)
FMT = {15: 0x28, 16: 0x28, 17: 0x68, 18: 0x68, 19: 0x08, 20: 0x68, 21: 0x38, 22: 0x28, 23: 0x08,
       30: 0x08, 33: 0x68, 34: 0x38, 35: 0x28, 36: 0x28, 40: 0x38, 42: 0x28, 43: 0x28}
M_AL, M_FCB, M_REC = 0x0B, 0x13, 0x38


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def fcb(name, drive=1, ex=0, cr=0, rr=0, attrs=()):
    """36-byte FCB + COMPAT byte for NAME.TYP on remote drive (1 = A)."""
    if "." in name:
        n, t = name.split(".")
    else:
        n, t = name, ""
    b = bytearray(37)
    b[0] = drive
    b[1:12] = (n.ljust(8) + t.ljust(3)).encode()
    for a in attrs:  # 1-based FCB byte offsets to flag
        b[a] |= 0x80
    b[12] = ex
    b[32] = cr
    b[33:36] = struct.pack("<I", rr)[:3]
    return b


def cfn(fn, f, rec=None, user=0, ch=0, fcd=None, pid=1, opr=1):
    fcd = FMT[fn] if fcd is None else fcd
    body = bytearray([0, fn, ch, 0, 0, 0, 0, user & 0x1F])
    body += f
    if fcd & 0x10:
        body += (rec or bytes(128)).ljust(128, b"\0")
    return P.message(fcd=fcd, body=body, pid=pid, opr=opr)


def tfn(fn, dl=0, dh=0, user=0, fcd=0, extra=b""):
    body = bytearray([0, fn, 0, dl, dh, 0, 0, (user & 0x1F) | 0x20]) + extra
    return P.message(fcd=fcd, body=body)


def reply_fcb(r):
    return bytearray(r[M_FCB:M_FCB + 37])


def xattrs_ok(path):
    try:
        os.setxattr(path, "user.tdfsd.test", b"1")
        os.removexattr(path, "user.tdfsd.test")
        return True
    except OSError:
        return False


class FsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="tdfsd-fs-")
        cls.a = os.path.join(cls.tmp, "A")
        cls.b = os.path.join(cls.tmp, "B")
        os.makedirs(cls.a)
        os.makedirs(cls.b)
        cls.port = free_port()
        conf = os.path.join(cls.tmp, "tdfsd.conf")
        with open(conf, "w") as f:
            f.write("listen = 127.0.0.1:%d\nsysdir = %s\ndrive A = %s\ndrive B = %s ro\n"
                    % (cls.port, cls.tmp, cls.a, cls.b))
        cls.log = open(os.path.join(cls.tmp, "tdfsd.log"), "w")
        cls.proc = subprocess.Popen([os.path.join(ROOT, "tdfsd"), "-c", conf, "-vv"], stderr=cls.log)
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

    def host(self, name, data=None, d=None):
        path = os.path.join(d or self.a, name)
        if data is not None:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            if os.path.exists(path):
                os.chmod(path, 0o644)
            with open(path, "wb") as f:
                f.write(data)
        return path

    def call(self, fn, f, **kw):
        r = self.p.request(cfn(fn, f, **kw))
        return r[M_AL], reply_fcb(r), r

    # ---- open / read --------------------------------------------------

    def test_open_read_lowercase_host_file(self):
        data = bytes(range(200))
        self.host("hello.txt", data)
        al, f, r = self.call(15, fcb("HELLO.TXT"))
        self.assertEqual(al, 0)
        self.assertEqual(f[15], 2)  # RC
        self.assertEqual(f[16:18], b"TD")  # handle token
        al, f, r = self.call(20, f)
        self.assertEqual(al, 0)
        self.assertEqual(r[M_REC:M_REC + 128], data[:128])
        self.assertEqual(f[32], 1)
        al, f, r = self.call(20, f)
        self.assertEqual(r[M_REC:M_REC + 72], data[128:])
        self.assertEqual(r[M_REC + 72:M_REC + 128], b"\x1a" * 56)
        al, f, r = self.call(20, f)
        self.assertEqual(al, 1)  # EOF
        self.assertFalse(r[10] & 0x40)  # no record in the reply
        self.assertEqual(r[0], 0x13 + 0x25)
        al, f, r = self.call(16, f)
        self.assertEqual(al, 0)

    def test_open_missing(self):
        al, f, r = self.call(15, fcb("NOPE.DAT"))
        self.assertEqual(al, 0xFF)

    def test_open_last_byte_count(self):
        self.host("COUNT.TXT", b"x" * 300)
        al, f, r = self.call(15, fcb("COUNT.TXT", cr=0xFF))
        self.assertEqual(al, 0)
        self.assertEqual(f[32], 300 % 128)

    def test_unserved_drive(self):
        al, f, r = self.call(15, fcb("X.Y", drive=5))
        self.assertEqual(al, 0xFF)

    # ---- make / write --------------------------------------------------

    def test_make_write_close(self):
        al, f, r = self.call(22, fcb("NEW.DAT"))
        self.assertEqual(al, 0)
        recs = [bytes([i]) * 128 for i in range(3)]
        for rec in recs:
            al, f, r = self.call(21, f, rec=rec)
            self.assertEqual(al, 0)
        self.assertEqual(f[32], 3)
        self.assertEqual(f[15], 3)
        al, f, r = self.call(16, f)
        with open(self.host("NEW.DAT"), "rb") as h:
            self.assertEqual(h.read(), b"".join(recs))
        al, f, r = self.call(22, fcb("NEW.DAT"))
        self.assertEqual(al, 0xFF)  # exists

    def test_multi_record_write_continuations(self):
        al, f, r = self.call(22, fcb("MULTI.DAT"))
        # NETWRF: one message per record, continuation bit on all but the last,
        # the client advances CR itself; one reply at the end
        for i in range(4):
            last = i == 3
            f[32] = i
            self.p.send_msg(cfn(21, f, rec=bytes([0x40 + i]) * 128, ch=3,
                                fcd=0x38 | (0 if last else 0x04)))
            if not last:
                self.assertIsNone(self.p.recv_msg(timeout=0.3))
        r = self.p.recv_msg()
        self.assertEqual(r[M_AL], 0)
        self.assertEqual(reply_fcb(r)[32], 4)
        with open(self.host("MULTI.DAT"), "rb") as h:
            self.assertEqual(h.read(), b"".join(bytes([0x40 + i]) * 128 for i in range(4)))

    def test_multi_record_read(self):
        data = b"".join(bytes([i]) * 128 for i in range(5))
        self.host("FIVE.DAT", data)
        al, f, r = self.call(15, fcb("FIVE.DAT"))
        self.p.send_msg(cfn(20, f, ch=3))  # 4 records
        got = []
        while True:
            r = self.p.recv_msg()
            self.assertIsNotNone(r)
            self.assertEqual(r[M_AL], 0)
            got.append(r[M_REC:M_REC + 128])
            if not r[10] & 0x04:
                break
        self.assertEqual(b"".join(got), data[:512])
        self.assertEqual(reply_fcb(r)[32], 4)
        # 4 more: only one left, then EOF ends the transfer
        f = reply_fcb(r)
        self.p.send_msg(cfn(20, f, ch=3))
        r1 = self.p.recv_msg()
        self.assertTrue(r1[10] & 0x04)
        self.assertEqual(r1[M_REC:M_REC + 128], data[512:])
        r2 = self.p.recv_msg()
        self.assertEqual(r2[M_AL], 1)
        self.assertFalse(r2[10] & 0x44)

    def test_read_only_drive(self):
        self.host("RO.TXT", b"r" * 128, d=self.b)
        al, f, r = self.call(15, fcb("RO.TXT", drive=2))
        self.assertEqual(al, 0)
        al, f, r = self.call(21, f, rec=b"w" * 128)
        self.assertEqual(al, 2)
        al, f, r = self.call(22, fcb("X.TXT", drive=2))
        self.assertEqual(al, 0xFF)

    # ---- random access --------------------------------------------------

    def test_random_and_extents(self):
        nrec = 4700  # about 590 KB: 37 extents, S2 = 1 near the end
        data = bytearray(nrec * 128)
        for i in range(nrec):
            data[i * 128:i * 128 + 4] = struct.pack("<I", i)
        self.host("BIG.DAT", bytes(data))
        al, f, r = self.call(15, fcb("BIG.DAT"))
        self.assertEqual(f[15], 128)
        for rec in (0, 127, 128, 4095, 4096, 4699):
            f[33:36] = struct.pack("<I", rec)[:3]
            al, f, r = self.call(33, f)
            self.assertEqual(al, 0, rec)
            self.assertEqual(struct.unpack_from("<I", r, M_REC)[0], rec)
            ext = rec // 128
            self.assertEqual((f[12], f[14], f[32]), (ext & 31, ext >> 5, rec % 128))
            # a following sequential read re-reads the same record
            al, f2, r2 = self.call(20, bytearray(f))
            self.assertEqual(struct.unpack_from("<I", r2, M_REC)[0], rec)
        f[33:36] = struct.pack("<I", 4700)[:3]
        al, f, r = self.call(33, f)
        self.assertEqual(al, 1)  # unwritten data in the last extent
        f[33:36] = struct.pack("<I", 9000)[:3]
        al, f, r = self.call(33, f)
        self.assertEqual(al, 4)  # unwritten extent
        f[33:36] = struct.pack("<I", 0x100000)[:3]
        al, f, r = self.call(33, f)
        self.assertEqual(al, 6)
        # sequential read across an extent boundary
        f[33:36] = struct.pack("<I", 127)[:3]
        al, f, r = self.call(33, f)
        al, f, r = self.call(20, f)
        al, f, r = self.call(20, f)
        self.assertEqual(struct.unpack_from("<I", r, M_REC)[0], 128)
        self.assertEqual((f[12], f[32]), (1, 1))
        # set random record from the sequential position
        al, f, r = self.call(36, f)
        self.assertEqual(struct.unpack("<I", bytes(f[33:36]) + b"\0")[0], 129)
        # compute file size
        al, f, r = self.call(35, fcb("BIG.DAT"))
        self.assertEqual(struct.unpack("<I", bytes(f[33:36]) + b"\0")[0], 4700)

    def test_write_random_and_size(self):
        al, f, r = self.call(22, fcb("RAND.DAT"))
        f[33:36] = struct.pack("<I", 10)[:3]
        al, f, r = self.call(34, f, rec=b"Z" * 128)
        self.assertEqual(al, 0)
        self.assertEqual(f[32], 10)
        al, f2, r = self.call(35, fcb("RAND.DAT"))
        self.assertEqual(f2[33], 11)
        self.assertEqual(os.path.getsize(self.host("RAND.DAT")), 11 * 128)

    # ---- directory --------------------------------------------------------

    def test_search(self):
        for n in ("s1.lst", "S2.LST", "S3.LST"):
            self.host(n, b"s" * 10)
        self.host("not-8.3-name.lst", b"x")
        f = fcb("S?.LST")
        f[15] = 0  # RC = remote drive number (NETREQ SRCHCM)
        al, f2, r = self.call(17, f)
        names = []
        while al != 0xFF:
            self.assertLess(al, 4)
            e = r[M_REC + 32 * al:M_REC + 32 * al + 32]
            self.assertEqual(e[0], 0)
            names.append(bytes(c & 0x7F for c in e[1:12]).decode())
            self.assertEqual(e[15], 1)  # RC
            al, f2, r = self.call(18, f)
        self.assertEqual(names, ["S1      LST", "S2      LST", "S3      LST"])
        self.assertFalse(r[10] & 0x40)

    def test_search_extents(self):
        self.host("EXT.DAT", bytes(300 * 128))
        f = fcb("EXT.DAT", ex=ord("?"))
        al, f2, r = self.call(17, f)
        ents = []
        while al != 0xFF:
            e = r[M_REC + 32 * al:M_REC + 32 * al + 32]
            ents.append((e[12], e[15]))
            al, f2, r = self.call(18, f)
        self.assertEqual(ents, [(0, 128), (1, 128), (2, 44)])
        al, f2, r = self.call(17, fcb("EXT.DAT"))  # EX = 0: first extent only
        al2, f2, r = self.call(18, fcb("EXT.DAT"))
        self.assertEqual((al, al2), (0, 0xFF))

    def test_user_areas_and_global(self):
        self.host("5/U5.TXT", b"five")
        al, f, r = self.call(15, fcb("U5.TXT"), user=5)
        self.assertEqual(al, 0)
        al, f, r = self.call(15, fcb("U5.TXT"), user=0)
        self.assertEqual(al, 0xFF)
        al, f, r = self.call(22, fcb("MADE.TXT"), user=7)
        self.assertEqual(al, 0)
        self.assertTrue(os.path.exists(os.path.join(self.a, "7", "MADE.TXT")))
        if xattrs_ok(self.a):
            self.host("GLOBAL.CMD", b"g" * 128)
            al, f, r = self.call(15, fcb("GLOBAL.CMD"), user=3)
            self.assertEqual(al, 0xFF)
            al, f, r = self.call(30, fcb("GLOBAL.CMD", attrs=(10,)))  # t2
            al, f, r = self.call(15, fcb("GLOBAL.CMD"), user=3)
            self.assertEqual(al, 0)
            self.assertTrue(f[10] & 0x80)

    def test_rename_delete(self):
        self.host("OLD.TXT", b"o")
        f = fcb("OLD.TXT")
        f[17:28] = b"RENAMED TXT"
        al, f, r = self.call(23, f)
        self.assertEqual(al, 0)
        self.assertTrue(os.path.exists(self.host("RENAMED.TXT")))
        self.assertFalse(os.path.exists(self.host("OLD.TXT")))
        self.host("DEL1.TMP", b"1")
        self.host("del2.tmp", b"2")
        al, f, r = self.call(19, fcb("DEL?.TMP"))
        self.assertEqual(al, 0)
        self.assertFalse(os.path.exists(self.host("DEL1.TMP")))
        self.assertFalse(os.path.exists(self.host("del2.tmp")))
        al, f, r = self.call(19, fcb("DEL?.TMP"))
        self.assertEqual(al, 0xFF)

    def test_set_attributes(self):
        path = self.host("ATTR.TXT", b"a" * 200)
        al, f, r = self.call(30, fcb("ATTR.TXT", attrs=(9,)))  # t1 read-only
        self.assertEqual(al, 0)
        self.assertFalse(os.stat(path).st_mode & stat.S_IWUSR)
        al, f, r = self.call(19, fcb("ATTR.TXT"))
        self.assertEqual(al, 0xFF)  # read-only files are not deleted
        al, f, r = self.call(30, fcb("ATTR.TXT"))
        self.assertTrue(os.stat(path).st_mode & stat.S_IWUSR)
        # f6 + CR: set the last record byte count
        al, f, r = self.call(30, fcb("ATTR.TXT", cr=10, attrs=(6,)))
        self.assertEqual(os.path.getsize(path), 128 + 10)
        if xattrs_ok(self.a):
            al, f, r = self.call(30, fcb("ATTR.TXT", attrs=(1, 11)))  # f1, t3
            self.assertEqual(os.getxattr(path, "user.turbodos.attr"), bytes([0x21]))
            al, f, r = self.call(17, fcb("ATTR.TXT"))
            e = r[M_REC + 32 * al:M_REC + 32 * al + 32]
            self.assertTrue(e[1] & 0x80 and e[11] & 0x80)

    def test_stale_token_reopens_by_name(self):
        self.host("STALE.TXT", b"q" * 256)
        al, f, r = self.call(15, fcb("STALE.TXT"))
        f[20] ^= 0xFF  # break the generation
        f[32] = 1
        al, f, r = self.call(20, f)
        self.assertEqual(al, 0)
        self.assertEqual(r[M_REC:M_REC + 128], b"q" * 128)

    # ---- T-functions --------------------------------------------------------

    def test_load_file(self):
        data = bytes((i * 3) & 0xFF for i in range(3 * 128 + 5))
        self.host("PROG.CMD", data)
        body = bytearray([0, 15, 0, 0, 0, 0, 0, 0x20]) + fcb("PROG.CMD")
        self.p.send_msg(P.message(fcd=0x68, body=body))
        got = b""
        while True:
            r = self.p.recv_msg()
            if not r[10] & 0x04:
                break
            self.assertTrue(r[10] & 0x40)
            got += r[M_REC:M_REC + 128]
        self.assertEqual(r[M_AL], 0)
        self.assertEqual(got[:len(data)], data)
        self.assertEqual(len(got), 4 * 128)

    def test_t_functions(self):
        r = self.p.request(tfn(19, dl=0))
        self.assertEqual(r[M_AL], 0x84)
        total, free = struct.unpack_from("<H", r, 0x10)[0], struct.unpack_from("<H", r, 0x0E)[0]
        self.assertGreater(total, 0)
        self.assertLessEqual(free, total)
        r = self.p.request(tfn(21, dl=1, dh=0xFF))
        self.assertEqual((r[M_AL], r[0x10], r[0x11]), (0, 0xFF, 0xFF))  # B: ready, read-only
        r = self.p.request(tfn(10))
        days = struct.unpack_from("<H", r, 0x10)[0]
        self.assertGreater(days, 28000)  # after 2024
        r = self.p.request(tfn(0, fcd=0x02))
        self.assertEqual(r[M_AL], 0)
        r = self.p.request(tfn(31))
        self.assertEqual(r[M_AL], 0xFF)  # not served


if __name__ == "__main__":
    unittest.main(verbosity=2)
