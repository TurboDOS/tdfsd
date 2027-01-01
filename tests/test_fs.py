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


def tcall_msg(fn, f, rec=None, user=0, ch=0, bl=0, fcd=None, opr=1, pid=1):
    """T-function with an FCB (T44-T49; codes from TDXFMT)."""
    fcd = {44: 0x28, 45: 0x28, 46: 0x18, 47: 0x18, 48: 0x18, 49: 0x68}[fn] if fcd is None else fcd
    body = bytearray([0, fn, ch, 0, 0, bl, 0, (user & 0x1F) | 0x20]) + f
    if fcd & 0x10:
        body += (rec or bytes(128)).ljust(128, b"\0")
    return P.message(fcd=fcd, body=body, pid=pid, opr=opr)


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
            cls.spool = os.path.join(cls.tmp, "spool")
            f.write("spooldir = %s\nprinter C = cat > %s/piped.txt\n" % (cls.spool, cls.tmp))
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

    def test_sequential_past_32_mb(self):
        """S2 counts to 255, as in FILMGR: 128 MB, then full, never back to record 0."""
        self.host("BIG.DAT", b"")
        path = os.path.join(self.a, "BIG.DAT")
        for rec in (64 * 4096, 128 * 4096, 0xFFFFF):  # 32 MB, 64 MB, the last one
            with open(path, "wb") as h:
                h.write(b"F" * 128)
                h.truncate(rec * 128)
            al, f, r = self.call(15, fcb("BIG.DAT"))
            f[12], f[14], f[32] = (rec >> 7) & 31, rec >> 12, rec & 127
            al, w, r = self.call(21, bytearray(f), rec=b"W" * 128)
            self.assertEqual(al, 0)
            with open(path, "rb") as h:
                self.assertEqual(h.read(128), b"F" * 128, "record 0 was overwritten")
                h.seek(rec * 128)
                self.assertEqual(h.read(128), b"W" * 128)
            al, f, r = self.call(20, f)
            self.assertEqual((al, r[M_REC:M_REC + 128]), (0, b"W" * 128))
            al, f, r = self.call(20, f)
            self.assertEqual(al, 1)  # end of file
        # no record after the last one, and no wrap to the first
        self.assertEqual(self.call(21, w, rec=b"X" * 128)[0], 1)
        os.unlink(path)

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

    def test_stale_token_sent_again_opens_once(self):
        """A DOS client keeps the FCB it opened with, also after a restart"""
        fds = "/proc/%d/fd" % self.proc.pid
        self.host("STALE2.TXT", b"q" * 256)
        al, f, r = self.call(15, fcb("STALE2.TXT"))
        f[20] ^= 0xFF
        before = len(os.listdir(fds))
        for i in range(600):
            al, g, r = self.call(33, bytearray(f))
            self.assertEqual((al, r[M_REC:M_REC + 128]), (0, b"q" * 128), i)
        self.assertEqual(len(os.listdir(fds)), before + 1)
        self.assertEqual(self.call(16, bytearray(f))[0], 0)
        self.assertEqual(len(os.listdir(fds)), before)

    def test_stale_token_of_a_file_in_a_directory(self):
        self.host("NAME.TXT", b"r" * 128)
        self.host("NEST/DEEP/NAME.TXT", b"d" * 128)
        self.host("OTHER/NAME.TXT", b"o" * 128)
        self.assertEqual(self.fatdir(0, b"/")[0], 0)
        root = self.call(15, fcb("NAME.TXT"))[1]
        self.assertEqual(self.fatdir(0, b"/NEST/DEEP")[0], 0)
        deep = self.call(15, fcb("NAME.TXT"))[1]
        for f in (root, deep):
            f[20] ^= 0xFF
        self.assertEqual(self.fatdir(0, b"/OTHER")[0], 0)
        for f, want in ((deep, b"d"), (root, b"r"), (deep, b"d")):
            al, g, r = self.call(33, bytearray(f))
            self.assertEqual((al, r[M_REC:M_REC + 128]), (0, want * 128))
        os.unlink(os.path.join(self.a, "NEST/DEEP/NAME.TXT"))
        self.assertEqual(self.call(16, bytearray(deep))[0], 0)
        self.assertEqual(self.call(33, bytearray(deep))[0], 0xFF)     # gone, not its namesake
        self.assertEqual(self.fatdir(0, b"/")[0], 0)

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

    def test_load_large_file(self):
        # More records than the starting transmit queue (160): none may be dropped
        data = bytes((i * 7) & 0xFF for i in range(400 * 128))
        self.host("BIG.COM", data)
        body = bytearray([0, 15, 0, 0, 0, 0, 0, 0x20]) + fcb("BIG.COM")
        self.p.send_msg(P.message(fcd=0x68, body=body))
        got = b""
        while True:
            r = self.p.recv_msg()
            if not r[10] & 0x04:
                break
            got += r[M_REC:M_REC + 128]
        self.assertEqual(r[M_AL], 0)
        self.assertEqual(got, data)

    def test_t_functions(self):
        r = self.p.request(tfn(19, dl=0))
        self.assertEqual(r[M_AL], 0x84)
        total, free = struct.unpack_from("<H", r, 0x10)[0], struct.unpack_from("<H", r, 0x0E)[0]
        self.assertGreater(total, 0)
        self.assertLessEqual(free, total)
        r = self.p.request(tfn(19, dl=15))  # no drive P: an error, and room for nothing
        self.assertEqual((r[M_AL], struct.unpack_from("<H", r, 0x0E)[0]), (0xFF, 0))
        r = self.p.request(tfn(21, dl=1, dh=0xFF))
        self.assertEqual((r[M_AL], r[0x10], r[0x11]), (0, 0xFF, 0xFF))  # B: ready, read-only
        r = self.p.request(tfn(21, dl=15, dh=0xFF))
        self.assertEqual(r[0x10], 0)  # P: not ready
        r = self.p.request(tfn(10))
        days = struct.unpack_from("<H", r, 0x10)[0]
        self.assertGreater(days, 28000)  # after 2024
        r = self.p.request(tfn(0, fcd=0x02))
        self.assertEqual(r[M_AL], 0)
        r = self.p.request(tfn(31))
        self.assertEqual(r[M_AL], 0xFF)  # not served

    # ---- phase 3: open modes, locks, T44-T49 -------------------------

    def tcall(self, fn, f, **kw):
        r = self.p.request(tcall_msg(fn, f, **kw))
        return r[M_AL], reply_fcb(r), r

    def test_exclusive_open_conflict(self):
        self.host("excl.dat", bytes(256))
        al, f1, _ = self.call(15, fcb("EXCL.DAT"), opr=1)
        self.assertEqual(al, 0)
        al, _, _ = self.call(15, fcb("EXCL.DAT"), opr=2)
        self.assertEqual(al, 0xFF)  # exclusive by another process
        al, f1b, _ = self.call(15, fcb("EXCL.DAT"), opr=1)
        self.assertEqual(al, 0)  # same owner may reopen
        self.call(16, f1b, opr=1)
        self.call(16, f1, opr=1)
        al, f2, _ = self.call(15, fcb("EXCL.DAT"), opr=2)
        self.assertEqual(al, 0)
        self.call(16, f2, opr=2)

    def test_read_only_opens_share(self):
        self.host("rdo.dat", bytes(256))
        ro = fcb("RDO.DAT", attrs=(6,))  # f6: read-only mode
        al, fa, _ = self.call(15, ro, opr=1)
        self.assertEqual(al, 0)
        al, fb, _ = self.call(15, fcb("RDO.DAT", attrs=(6,)), opr=2)
        self.assertEqual(al, 0)
        al, _, _ = self.call(15, fcb("RDO.DAT"), opr=3)  # exclusive refused
        self.assertEqual(al, 0xFF)
        fa[33:36] = b"\0\0\0"
        al, _, _ = self.call(34, fa, rec=b"x" * 128, opr=1)
        self.assertNotEqual(al, 0)  # no writes in read-only mode
        fa[5] &= 0x7F
        fb[5] &= 0x7F
        self.call(16, fa, opr=1)
        self.call(16, fb, opr=2)

    def test_shared_record_locks(self):
        self.host("shr.dat", bytes(128 * 8))
        sh = lambda: fcb("SHR.DAT", attrs=(5,))  # f5: shared mode
        al, fa, _ = self.call(15, sh(), opr=1)
        self.assertEqual(al, 0)
        al, fb, _ = self.call(15, sh(), opr=2)
        self.assertEqual(al, 0)
        fa[33:36] = b"\x02\0\0"
        al, fa, _ = self.call(42, fa, ch=1, opr=1)  # lock records 2-3
        self.assertEqual(al, 0)
        fb[33:36] = b"\x03\0\0"
        al, _, _ = self.call(42, fb, opr=2)
        self.assertEqual(al, 8)  # locked by another
        al, _, _ = self.call(34, fb, rec=b"B" * 128, opr=2)
        self.assertEqual(al, 8)  # write blocked
        fb[33:36] = b"\x05\0\0"
        al, _, _ = self.call(34, fb, rec=b"B" * 128, opr=2)
        self.assertEqual(al, 0)  # unlocked record is writable
        fa[33:36] = b"\x02\0\0"
        al, _, _ = self.call(34, fa, rec=b"A" * 128, opr=1)
        self.assertEqual(al, 0)  # owner writes its own lock
        al, _, _ = self.call(43, fa, opr=1)  # unlock record 2 only
        self.assertEqual(al, 0)
        fb[33:36] = b"\x02\0\0"
        self.assertEqual(self.call(42, fb, opr=2)[0], 0)
        fb[33:36] = b"\x03\0\0"
        self.assertEqual(self.call(42, fb, opr=2)[0], 8)  # 3 still held
        # all-inclusive lock waits for every other lock to go
        fb[33:36] = b"\xff\xff\xff"
        self.assertEqual(self.call(42, fb, opr=2)[0], 8)
        fa[33:36] = b"\x03\0\0"
        self.call(43, fa, opr=1)
        fb[33:36] = b"\x02\0\0"
        self.call(43, fb, opr=2)
        fb[33:36] = b"\xff\xff\xff"
        self.assertEqual(self.call(42, fb, opr=2)[0], 0)
        fa[33:36] = b"\x06\0\0"
        self.assertEqual(self.call(34, fa, rec=b"A" * 128, opr=1)[0], 8)
        self.call(43, fb, opr=2)
        self.assertEqual(self.call(34, fa, rec=b"A" * 128, opr=1)[0], 0)
        fa[5] &= 0x7F
        fb[5] &= 0x7F
        self.call(16, fa, opr=1)
        self.call(16, fb, opr=2)
        with open(os.path.join(self.a, "shr.dat"), "rb") as f:
            d = f.read()
        self.assertEqual(d[256:384], b"A" * 128)
        self.assertEqual(d[640:768], b"B" * 128)

    def test_lock_suspend_and_t0_release(self):
        self.host("sus.dat", bytes(128 * 4))
        al, fa, _ = self.call(15, fcb("SUS.DAT", attrs=(5,)), opr=1)
        al, fb, _ = self.call(15, fcb("SUS.DAT", attrs=(5,)), opr=2)
        fa[33:36] = b"\x01\0\0"
        self.assertEqual(self.call(42, fa, opr=1)[0], 0)
        fb[33:36] = b"\x01\0\0"
        fb[36] = 0x40  # COMPAT: suspend until the lock is free
        self.p.send_msg(cfn(42, fb, opr=2))
        self.assertIsNone(self.p.recv_msg(timeout=0.5))  # still waiting
        # ending session 1 (T0) releases its files and locks
        r = self.p.request(P.message(fcd=0, body=bytearray([0, 0, 0, 0, 0, 0, 0, 0x20]), opr=1))
        self.assertEqual(r[M_AL], 0)
        r = self.p.recv_msg(timeout=3)
        self.assertEqual(r[0x08], 2)  # OPR of the waiting request
        self.assertEqual(r[M_AL], 0)
        # a new exclusive open by opr 3 fails while opr 2 has it shared
        self.assertEqual(self.call(15, fcb("SUS.DAT"), opr=3)[0], 0xFF)
        fb[5] &= 0x7F  # f5 on close would be a partial close
        self.call(16, fb, opr=2)
        self.assertEqual(self.call(15, fcb("SUS.DAT"), opr=3)[0], 0)

    def lock_and_wait(self, name):
        """Another machine locks record 1 of NAME, ours waits for it."""
        self.host(name.lower(), bytes(128 * 4))
        other = P.Peer(self.port, boot_id=0x22222222)
        self.addCleanup(other.close)
        other.handshake()
        r = other.request(cfn(15, fcb(name, attrs=(5,))))
        self.assertEqual(r[M_AL], 0)
        fa = reply_fcb(r)
        fa[33:36] = b"\x01\0\0"
        self.assertEqual(other.request(cfn(42, fa))[M_AL], 0)
        al, fb, _ = self.call(15, fcb(name, attrs=(5,)))
        self.assertEqual(al, 0)
        fb[33:36] = b"\x01\0\0"
        fb[36] = 0x40  # COMPAT: suspend until the lock is free
        self.p.send_msg(cfn(42, fb))
        self.assertIsNone(self.p.recv_msg(timeout=0.5))  # still waiting
        return other

    def assert_woken(self):
        r = self.p.recv_msg(timeout=3)
        self.assertIsNotNone(r, "the waiting lock request was not answered")
        self.assertEqual(r[M_AL], 0)

    def test_lock_suspend_and_disconnect(self):
        self.lock_and_wait("SUSD.DAT").close()
        self.assert_woken()

    def test_lock_suspend_and_restart(self):
        """The holder restarts: a new boot id on the same connection."""
        self.lock_and_wait("SUSR.DAT").hello(seq=0, boot_id=0x33333333)
        self.assert_woken()

    # ---- FIFO files ---------------------------------------------------

    def fifo(self, name, disk=1, suspend=0, size=3):
        """Make a FIFO the way FIFO.CMD does: header record, then attribute f1."""
        path = os.path.join(self.a, name)
        if os.path.exists(path):
            os.remove(path)
        if not xattrs_ok(self.a):
            self.skipTest("no user xattrs here")
        al, f, _ = self.call(22, fcb(name))
        self.assertEqual(al, 0)
        hdr = struct.pack("<BBHHHH", 0xFF * disk, 0xFF * suspend, size, 0, 0, 0)
        self.assertEqual(self.call(34, f, rec=hdr)[0], 0)
        self.assertEqual(self.call(16, f)[0], 0)
        self.assertEqual(self.call(30, fcb(name, attrs=(1,)))[0], 0)
        return path

    def fifo_open(self, name, opr=1):
        al, f, _ = self.call(15, fcb(name), opr=opr)
        self.assertEqual(al, 0)
        self.assertTrue(f[1] & 0x80)  # DO and SEND look for f1 here
        return f

    def header(self, path):
        with open(path, "rb") as g:
            return struct.unpack("<BBHHHH", g.read(10))

    def t0(self, opr):
        r = self.p.request(P.message(fcd=0, body=bytearray([0, 0, 0, 0, 0, 0, 0, 0x20]), opr=opr))
        self.assertEqual(r[M_AL], 0)

    def test_fifo_order_wrap_and_codes(self):
        path = self.fifo("RING.DO")
        w, r = self.fifo_open("RING.DO", 1), self.fifo_open("RING.DO", 2)
        self.assertEqual(self.call(20, r, opr=2)[0], 1)  # empty
        for n in range(3):
            self.assertEqual(self.call(21, w, rec=b"job%d" % n)[0], 0)
        self.assertEqual(self.call(21, w, rec=b"no")[0], 2)  # full
        self.assertEqual(self.header(path)[2:], (3, 3, 0, 3))
        al, f, m = self.call(20, r, opr=2)
        self.assertEqual((al, m[M_REC:M_REC + 4]), (0, b"job0"))
        self.assertEqual(f, r)  # a FIFO does not move the FCB
        self.assertEqual(self.call(21, w, rec=b"job3")[0], 0)  # goes to record 1
        self.assertEqual(self.header(path)[2:], (3, 3, 1, 1))
        got = [self.call(20, r, opr=2)[2][M_REC:M_REC + 4] for _ in range(3)]
        self.assertEqual(got, [b"job1", b"job2", b"job3"])
        self.assertEqual(self.header(path)[2:], (3, 0, 0, 0))
        self.assertEqual(self.call(20, r, opr=2)[0], 1)
        # random access sees the file itself: record 0 is the header
        self.assertEqual(self.call(33, r, opr=2)[2][M_REC:M_REC + 4], b"\xff\0\3\0")

    def test_fifo_open_make_delete_load(self):
        path = self.fifo("KEEP.DO")
        w = self.fifo_open("KEEP.DO", 1)
        self.assertEqual(self.call(21, w, rec=b"stays")[0], 0)
        al, f, _ = self.call(22, fcb("KEEP.DO"), opr=2)  # make opens it
        self.assertEqual(al, 0)
        self.assertEqual(self.header(path)[3], 1)
        self.call(16, w)
        self.call(16, f, opr=2)
        self.call(19, fcb("KEEP.DO"))  # delete skips FIFOs
        self.assertTrue(os.path.exists(path))
        body = bytearray([0, 15, 0, 0, 0, 0, 0, 0x20]) + fcb("KEEP.DO")
        self.assertEqual(self.p.request(P.message(fcd=0x28, body=body))[M_AL], 0xFF)  # T15 load
        self.assertEqual(self.header(path)[3], 1)
        # a file with f1 but no header is not opened
        self.host("nohdr.do", b"")
        self.assertEqual(self.call(30, fcb("NOHDR.DO", attrs=(1,)))[0], 0)
        self.assertEqual(self.call(15, fcb("NOHDR.DO"))[0], 0xFF)

    def test_fifo_ram_type_holds_127(self):
        path = self.fifo("RAM.DO", disk=0, size=500)
        w = self.fifo_open("RAM.DO")
        for n in range(127):
            self.assertEqual(self.call(21, w, rec=b"%d" % n)[0], 0)
        self.assertEqual(self.call(21, w)[0], 2)
        self.assertEqual(self.header(path)[2:], (500, 127, 0, 127))

    def test_fifo_reader_waits(self):
        self.fifo("WAIT.DO", suspend=1)
        w = self.fifo_open("WAIT.DO", 1)
        r2, r3 = self.fifo_open("WAIT.DO", 2), self.fifo_open("WAIT.DO", 3)
        now = bytearray(r2)
        now[5] |= 0x80  # f5: do not wait
        self.assertEqual(self.call(20, now, opr=2)[0], 1)
        self.p.send_msg(cfn(20, r2, opr=2))
        self.p.send_msg(cfn(20, r3, opr=3))
        self.assertIsNone(self.p.recv_msg(timeout=0.3))
        for opr, job in ((2, b"one"), (3, b"two")):  # first come, first served
            self.assertEqual(self.call(21, w, rec=job)[0], 0)
            m = self.p.recv_msg()
            self.assertEqual((m[0x08], m[M_AL], m[M_REC:M_REC + 3]), (opr, 0, job))
        self.assertIsNone(self.p.recv_msg(timeout=0.3))

    def test_fifo_multi_record_read_waits_for_the_rest(self):
        self.fifo("MULTI.DO", suspend=1)
        w, r = self.fifo_open("MULTI.DO", 1), self.fifo_open("MULTI.DO", 2)
        self.call(21, w, rec=b"a")
        self.p.send_msg(cfn(20, r, opr=2, ch=2))
        got = [self.p.recv_msg()]
        self.assertIsNone(self.p.recv_msg(timeout=0.3))
        for x in (b"b", b"c"):
            self.assertEqual(self.call(21, w, rec=x)[0], 0)
            got.append(self.p.recv_msg())
        self.assertEqual([bytes(m[M_REC:M_REC + 1]) for m in got], [b"a", b"b", b"c"])
        self.assertEqual([m[10] & 4 for m in got], [4, 4, 0])  # continuation flag

    def test_fifo_writer_waits_for_room(self):
        path = self.fifo("FULL.DO", suspend=1, size=2)
        w, r = self.fifo_open("FULL.DO", 1), self.fifo_open("FULL.DO", 2)
        for x in (b"a", b"b"):
            self.assertEqual(self.call(21, w, rec=x)[0], 0)
        now = bytearray(w)
        now[5] |= 0x80
        self.assertEqual(self.call(21, now, rec=b"x")[0], 2)
        # a two-record write: both parts wait, and stay in order
        self.p.send_msg(cfn(21, w, rec=b"c", fcd=FMT[21] | 4))
        self.p.send_msg(cfn(21, w, rec=b"d"))
        self.assertIsNone(self.p.recv_msg(timeout=0.3))
        self.assertEqual(self.call(20, r, opr=2)[2][M_REC:M_REC + 1], b"a")
        self.assertIsNone(self.p.recv_msg(timeout=0.3))  # room for one only
        self.p.send_msg(cfn(20, r, opr=2))
        m = {x[0x08]: x for x in (self.p.recv_msg(), self.p.recv_msg())}
        self.assertEqual(m[2][M_REC:M_REC + 1], b"b")
        self.assertEqual(m[1][M_AL], 0)
        self.assertEqual(self.header(path)[3], 2)
        got = [self.call(20, r, opr=2)[2][M_REC:M_REC + 1] for _ in range(2)]
        self.assertEqual(got, [b"c", b"d"])

    def test_fifo_waiting_reader_that_ends_takes_nothing(self):
        path = self.fifo("GONE.DO", suspend=1)
        w = self.fifo_open("GONE.DO", 1)
        # ended by T0, by a new request of the same process, by a lost link
        self.p.send_msg(cfn(20, self.fifo_open("GONE.DO", 2), opr=2))
        self.t0(2)
        self.p.send_msg(cfn(20, self.fifo_open("GONE.DO", 3), opr=3))
        self.call(17, fcb("GONE.DO"), opr=3)
        other = P.Peer(self.port)
        other.handshake()
        f = reply_fcb(other.request(cfn(15, fcb("GONE.DO"))))
        other.send_msg(cfn(20, f))
        other.close()
        time.sleep(0.2)
        self.assertEqual(self.call(21, w, rec=b"job")[0], 0)
        self.assertIsNone(self.p.recv_msg(timeout=0.3))
        self.assertEqual(self.header(path)[3], 1)
        r = self.fifo_open("GONE.DO", 4)
        self.assertEqual(self.call(20, r, opr=4)[2][M_REC:M_REC + 3], b"job")

    def test_delete_refused_while_open_by_other(self):
        self.host("busy.dat", bytes(128))
        al, fa, _ = self.call(15, fcb("BUSY.DAT"), opr=1)
        self.assertEqual(self.call(19, fcb("BUSY.DAT"), opr=2)[0], 0xFF)
        self.assertTrue(os.path.exists(os.path.join(self.a, "busy.dat")))
        self.assertEqual(self.call(19, fcb("BUSY.DAT"), opr=1)[0], 0)  # own handle closed
        self.assertFalse(os.path.exists(os.path.join(self.a, "busy.dat")))

    def test_t44_t45_vectors_and_lengths(self):
        self.host("t44.dat", bytes(300))
        # AR|DW (0x01|0x40): read, deny writers
        al, fa, _ = self.tcall(44, fcb("T44.DAT"), ch=0x41, bl=1, opr=1)
        self.assertEqual(al, 0)
        self.assertEqual(fa[32], 300 % 128)  # S1 into CR
        al, fx, _ = self.tcall(44, fcb("T44.DAT"), ch=0x41, bl=0xFF, opr=2)
        self.assertEqual(al, 0)  # read + deny write is compatible with itself
        self.assertEqual(struct.unpack("<I", bytes(fx[32:36]))[0], 300)
        al, _, _ = self.tcall(44, fcb("T44.DAT"), ch=0x04, opr=3)  # AC: write
        self.assertEqual(al, 0xFF)  # writers denied
        self.call(16, fa, opr=1)
        self.call(16, fx, opr=2)
        al, fc, _ = self.tcall(45, fcb("T45.DAT"), ch=0x05, opr=1)  # make, AR|AC shared
        self.assertEqual(al, 0)
        self.assertEqual(self.call(21, fc, rec=b"q" * 128, opr=1)[0], 0)
        self.call(16, fc, opr=1)
        self.assertEqual(os.path.getsize(os.path.join(self.a, "T45.DAT")), 128)

    def test_t46_t49_regions_and_length(self):
        self.host("reg.dat", bytes(1000))
        al, fa, _ = self.call(15, fcb("REG.DAT", attrs=(5,)), opr=1)
        al, fb, _ = self.call(15, fcb("REG.DAT", attrs=(5,)), opr=2)
        region = struct.pack("<II", 100, 50)
        self.assertEqual(self.tcall(46, fa, rec=region, opr=1)[0], 0)
        self.assertEqual(self.tcall(46, fb, rec=struct.pack("<II", 140, 20), opr=2)[0], 0xFF)
        self.assertEqual(self.tcall(46, fb, rec=struct.pack("<II", 150, 20), opr=2)[0], 0)
        self.assertEqual(self.tcall(47, fa, rec=struct.pack("<II", 100, 49), opr=1)[0], 0xFF)
        self.assertEqual(self.tcall(47, fa, rec=region, opr=1)[0], 0)
        self.assertEqual(self.tcall(46, fb, rec=struct.pack("<II", 140, 5), opr=2)[0], 0)
        al, _, r = self.tcall(49, fa, opr=1)
        self.assertEqual(al, 0)
        self.assertEqual(struct.unpack("<I", r[M_REC:M_REC + 4])[0], 1000)
        self.assertEqual(self.tcall(48, fa, rec=struct.pack("<I", 777), opr=1)[0], 0)
        self.assertEqual(os.path.getsize(os.path.join(self.a, "reg.dat")), 777)
        with open(os.path.join(self.tmp, "tdfsd.log")) as f:
            names = [l.split(": ", 1)[1][:19] for l in f if ": T48 " in l or ": T49 " in l]
        self.assertEqual(names[-2:], ["T49 get file length", "T48 set file length"])
        fa[5] &= 0x7F
        fb[5] &= 0x7F
        self.call(16, fa, opr=1)
        self.call(16, fb, opr=2)

    # ---- phase 4: printing -------------------------------------------

    def jobs(self):
        if not os.path.isdir(self.spool):
            return []
        return sorted(f for f in os.listdir(self.spool) if f.endswith(".prn"))

    def wait_jobs(self, before, n=1):
        for _ in range(50):
            new = [f for f in self.jobs() if f not in before]
            if len(new) >= n:
                return new
            time.sleep(0.05)
        return [f for f in self.jobs() if f not in before]

    def lst(self, dl, dh=0, data=b"", opr=1):
        body = bytearray([0, 32, 0, dl, dh, 0, 0, 0x20]) + data.ljust(128, b"\0")
        return self.p.request(P.message(fcd=0x10, body=body, opr=opr))

    def test_list_out_job(self):
        before = self.jobs()
        self.assertEqual(self.lst(6, data=b"Hello ")[M_AL], 0)
        self.assertEqual(self.lst(0)[M_AL], 0)  # flush
        self.assertEqual(self.lst(7, data=b"world\r\n")[M_AL], 0)
        self.assertEqual(self.lst(3, dh=1, data=b"BBB", opr=2)[M_AL], 0)  # printer B, other process
        self.assertEqual(self.jobs(), before)  # nothing finished yet
        self.assertEqual(self.lst(0xFF)[M_AL], 0)  # end of job
        new = self.wait_jobs(before)
        self.assertEqual(len(new), 1)
        self.assertTrue(new[0].startswith("A-"))
        with open(os.path.join(self.spool, new[0]), "rb") as f:
            self.assertEqual(f.read(), b"Hello world\r\n")
        # T0 of process 2 ends its printer B job
        before = self.jobs()
        self.p.request(P.message(fcd=0, body=bytearray([0, 0, 0, 0, 0, 0, 0, 0x20]), opr=2))
        new = self.wait_jobs(before)
        self.assertEqual(len(new), 1)
        self.assertTrue(new[0].startswith("B-"))

    def test_queue_file_and_delete(self):
        text = b"".join(b"line %d\r\n" % i for i in range(30))
        data = text + b"\x1a" * ((-len(text)) % 128)
        self.host("-PRINTA.001", data)
        f = fcb("-PRINTA.001")
        f[14:16] = struct.pack("<H", 0x0101)  # S2/RC: the drive's owner
        before = self.jobs()
        body = bytearray([0, 30, 0, 0, 0, 0x80, 0, 0x20]) + f  # BL bit 7: delete
        r = self.p.request(P.message(fcd=0x08, body=body))
        self.assertEqual(r[M_AL], 0)
        new = self.wait_jobs(before)
        self.assertEqual(len(new), 1)
        with open(os.path.join(self.spool, new[0]), "rb") as g:
            self.assertEqual(g.read(), text)
        self.assertFalse(os.path.exists(os.path.join(self.a, "-PRINTA.001")))
        # not ours: S2/RC names another node
        self.host("KEEP.TXT", b"x\r\n")
        f = fcb("KEEP.TXT")
        f[14:16] = struct.pack("<H", 0x0100)
        body = bytearray([0, 30, 0, 0, 0, 0, 0, 0x20]) + f
        self.assertEqual(self.p.request(P.message(fcd=0x08, body=body))[M_AL], 0xFF)
        # queue C has a print command: the job is piped and removed
        f = fcb("KEEP.TXT")
        f[14:16] = struct.pack("<H", 0x0101)
        body = bytearray([0, 30, 0, 0, 0, 0, 2, 0x20]) + f  # BH = queue C
        self.assertEqual(self.p.request(P.message(fcd=0x08, body=body))[M_AL], 0)
        piped = os.path.join(self.tmp, "piped.txt")
        for _ in range(50):
            if os.path.exists(piped) and os.path.getsize(piped) and not [j for j in self.jobs() if j.startswith("C-")]:
                break
            time.sleep(0.05)
        with open(piped, "rb") as g:
            self.assertEqual(g.read(), b"x\r\n")
        self.assertEqual([j for j in self.jobs() if j.startswith("C-")], [])
        self.assertTrue(os.path.exists(os.path.join(self.a, "KEEP.TXT")))

    def test_despool_mode(self):
        def t29(ch, dl, dh):
            body = bytearray([0, 29, ch, dl, dh, 0, 0, 0x20])
            r = self.p.request(P.message(fcd=0, body=body))
            return r[M_AL], r[0x10], r[0x11]
        self.assertEqual(t29(3, 0xFF, 0xFF), (0, 0, 4))  # printer D serves queue D
        self.assertEqual(t29(3, 1, 2)[0], 0)  # suspend, serve queue B
        self.assertEqual(t29(3, 0xFF, 0xFF), (0, 1, 2))
        self.assertEqual(t29(3, 0, 4)[0], 0)
        # queue E has no printer when printer E goes off line: held, then released
        self.assertEqual(t29(4, 0xFF, 0)[0], 0)
        self.host("HOLD.TXT", b"held\r\n")
        f = fcb("HOLD.TXT")
        f[14:16] = struct.pack("<H", 0x0101)
        before = self.jobs()
        body = bytearray([0, 30, 0, 0, 0, 0, 4, 0x20]) + f  # queue E
        self.assertEqual(self.p.request(P.message(fcd=0x08, body=body))[M_AL], 0)
        held = os.path.join(self.spool, "held")
        self.assertEqual(len([x for x in os.listdir(held) if x.startswith("E-")]), 1)
        self.assertEqual(self.jobs(), before)
        self.assertEqual(t29(5, 0xFF, 5)[0], 0)  # printer F now serves queue E
        new = self.wait_jobs(before)
        self.assertEqual(len(new), 1)
        self.assertTrue(new[0].startswith("F-"))
        self.assertEqual(os.listdir(held), [])
        t29(4, 0xFF, 5)
        t29(5, 0xFF, 6)

    def fatdir(self, sub, path=b""):
        """T41 module FATDIR (base function 1) on drive A: AL, record"""
        body = bytearray([0, 41, 0x10, 0, 0, 1 + sub, 0, 0x20]) + path.ljust(128, b"\0")
        r = self.p.request(P.message(fcd=0x50, body=body))
        return r[M_AL], bytes(r[0x13:]).split(b"\0")[0]

    def test_chdir_not_into_user_areas(self):
        for d in ("5", "31", "32", "05", "5X", "SUB/5"):
            os.makedirs(os.path.join(self.a, d))
        for d in (b"5", b"/5", b"A:/31", b"SUB/../5"):
            self.assertEqual(self.fatdir(0, d)[0], 0xFF, d)
            self.assertEqual(self.fatdir(1), (0, b"\\"), d)
        for d in (b"32", b"05", b"5X", b"SUB/5"):       # no user areas
            self.assertEqual(self.fatdir(0, b"/" + d)[0], 0, d)
            self.assertEqual(self.fatdir(1), (0, b"\\" + d.replace(b"/", b"\\")), d)
        self.assertEqual(self.fatdir(0, b"/")[0], 0)

    def test_directory_changes_not_in_user_areas(self):
        """MKDIR, RMDIR and the move don't look at the user number, so user areas are not for them"""
        move = lambda old, new: self.fatdir(7, old.ljust(64, b"\0") + new)[0]
        for path, data in (("X.TXT", b"zero"), ("7/X.TXT", b"seven"), ("7/SUB/Y.TXT", b"sub"),
                           ("77/X.TXT", b"no area"), ("DIR/7/X.TXT", b"no area")):
            self.host(path, data)
        os.makedirs(os.path.join(self.a, "8"))

        def tree():
            return sorted(os.path.join(d, n) for d, dirs, files in os.walk(self.a) for n in dirs + files)
        before = tree()
        for old, new in ((b"/7/X.TXT", b"/OUT.TXT"), (b"/X.TXT", b"/7/IN.TXT"), (b"X.TXT", b"DIR/../7/IN.TXT"),
                         (b"/7/SUB/Y.TXT", b"/OUT.TXT"), (b"/7/X.TXT", b"/7/Z.TXT"), (b"A:/7/X.TXT", b"/OUT.TXT")):
            self.assertEqual(move(old, new), 3, (old, new))
        for old, new in ((b"/7", b"/SEVEN"), (b"/DIR", b"/9"), (b"/DIR", b"/8")):       # a whole area
            self.assertEqual(move(old, new), 5, (old, new))
        for sub, path, al in ((3, b"/7/NEW", 3), (3, b"/9", 5), (4, b"/7/SUB", 3), (4, b"/8", 5)):
            self.assertEqual(self.fatdir(sub, path)[0], al, (sub, path))
        self.assertEqual(tree(), before)
        # Other directories, also with such names
        self.assertEqual(move(b"/77/X.TXT", b"/DIR/7/Z.TXT"), 0)
        self.assertEqual(move(b"/DIR/7/X.TXT", b"/77/X.TXT"), 0)
        self.assertEqual(move(b"/X.TXT", b"/77/X.TXT"), 5)                # there is one
        self.assertEqual(self.fatdir(3, b"/DIR/9")[0], 0)
        self.assertEqual(self.fatdir(4, b"/DIR/9")[0], 0)
        self.assertEqual(self.fatdir(3, b"/33")[0], 0)
        self.assertEqual(self.fatdir(4, b"/33")[0], 0)

    def test_directory_of_one_process(self):
        """FATDIR function 0 with DH = 1: the directory is only for this process"""
        for d in ("OWN1", "OWN2", "ALL"):
            os.makedirs(os.path.join(self.a, d))
            with open(os.path.join(self.a, d, f"IN{d}.TXT"), "wb") as f:
                f.write(b"x" * 128)

        def on(opr, sub, path=b"", dh=0):
            body = bytearray([0, 41, 0x10, 0, dh, 1 + sub, 0, 0x20]) + path.ljust(128, b"\0")
            r = self.p.request(P.message(fcd=0x50, body=body, opr=opr))
            return r[M_AL], r[0x0F], bytes(r[0x13:]).split(b"\0")[0]
        self.assertEqual(on(1, 0, b"/ALL")[:2], (0, 0))
        self.assertEqual(on(7, 1)[2], b"\\ALL")               # all share one, as ever
        self.assertEqual(on(7, 0, b"/OWN1", 1)[:2], (0, 2))
        self.assertEqual(on(8, 0, b"/OWN2", 1)[:2], (0, 2))
        self.assertEqual(on(7, 0, b"/NOSUCH", 1)[0], 0xFF)
        dirs = lambda: [on(p, 1)[2] for p in (1, 7, 8, 9)]
        self.assertEqual(dirs(), [b"\\ALL", b"\\OWN1", b"\\OWN2", b"\\ALL"])
        for opr, name in ((1, "INALL"), (7, "INOWN1"), (8, "INOWN2")):      # files too
            for other in ("INALL", "INOWN1", "INOWN2"):
                al, f, _ = self.call(15, fcb(other + ".TXT"), opr=opr)
                self.assertEqual(al == 0, other == name, (opr, other))
                if al == 0:
                    self.call(16, f, opr=opr)
        self.p.request(P.message(fcd=0, body=bytes([0, 0, 0, 0, 0, 0, 0, 0x20]), opr=7))   # T0
        self.assertEqual(on(1, 0, b"/")[0], 0)
        self.assertEqual(dirs(), [b"\\", b"\\OWN1", b"\\OWN2", b"\\"])
        for opr in (7, 8):
            self.assertEqual(on(opr, 0, b"/", 1)[0], 0)

    def test_free_space_over_128_mb(self):
        """FATDIR function 2 with DH = 1: free space and size in K"""
        def probe(drive, dh):
            body = bytearray([0, 41, 0x10 | drive, 0, dh, 3, 0, 0x20]) + b"\xAA" * 128
            r = self.p.request(P.message(fcd=0x50, body=body))
            self.assertEqual(r[M_AL], 0)
            return bytes(r[0x13:0x13 + 128])
        self.assertIn(probe(0, 0), (b"", b"\xAA" * 128))      # as before: no record
        sv = os.statvfs(self.a)
        rec = probe(0, 1)
        free, total = struct.unpack_from("<II", rec)
        self.assertEqual(total, min(sv.f_blocks * sv.f_frsize // 1024, 0xFFFFFFFF))
        self.assertLess(abs(free - min(sv.f_bavail * sv.f_frsize // 1024, 0xFFFFFFFF)), 65536)
        self.assertEqual(rec[8:], b"\xAA" * 120)
        self.assertEqual(struct.unpack_from("<I", probe(1, 1))[0], 0)  # B: is read-only

    def test_unreach_forgets_the_node(self):
        """A master sends UNREACH for a CPU of its own that it starts again"""
        def on(oid, sub, path=b""):
            body = bytearray([0, 41, 0x10, 0, 0, sub, 0, 0x20]) + path.ljust(128, b"\0")
            r = self.p.request(P.message(oid=oid, fcd=0x50, body=body))
            return r[M_AL], bytes(r[0x13:]).split(b"\0")[0]

        os.makedirs(os.path.join(self.a, "GONE"))
        for oid in (0x0201, 0x0202):
            self.assertEqual(on(oid, 1, b"/GONE")[0], 0)
            self.assertEqual(on(oid, 2), (0, b"\\GONE"))
        self.p.send(P.UNREACH, 0, bytes([0x01, 0x02]))
        self.assertEqual(on(0x0201, 2), (0, b"\\"))
        self.assertEqual(on(0x0202, 2), (0, b"\\GONE"))

    def test_queue_validate_only(self):
        f = fcb("????????.???")
        body = bytearray([0, 30, 0, 0, 0, 0xFF, 0, 0x20]) + f  # BL = -1: check only
        self.assertEqual(self.p.request(P.message(fcd=0x08, body=body))[M_AL], 0)

if __name__ == "__main__":
    unittest.main(verbosity=2)