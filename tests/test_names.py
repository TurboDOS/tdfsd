"""Tests for long names: calculated short names for programs with FCBs, and the
module LONGNAME.  As tests/test_fs.py, a Python peer is the requester.

    python3 tests/test_names.py        (from the repository root, after make)
"""
import os
import shutil
import struct
import subprocess
import tempfile
import time
import unittest

import test_fs as T
from test_fs import M_AL, P, fcb

LONG = "This is a really long filename.txt"
M_DH = 0x0F

# These results are fixed for ever: programs and lists have such names.
SHORT = {
    LONG: "TH~71T37.TXT",
    "This is a really long filename 2.txt": "TH~8ICPX.TXT",
    "Quarterly Report.txt": "QU~CUKJC.TXT",
    "index.html": "IN~OEBOI.HTM",
}

(PUT, OPEN, DIROPEN, NEXT, DIRCLOSE, STAT, STATH, NAME, DELETE, RENAME, MKDIR, RMDIR, CHANGE, CHDIR, GETCWD, READ,
 WRITE, SETLEN) = range(18)
OK, NOENT, BADF, ACCES, BUSY, EXIST, NOTDIR, ISDIR, INVAL, FBIG, ROFS, NAMELEN, NOTEMPTY, TWO = (
    0, 2, 9, 13, 16, 17, 20, 21, 22, 27, 30, 36, 39, 76)
AGAIN, END = 0xFE, 1
MAKE, NEW, EMPTY = 1, 2, 4
R, W, RW = 0x01, 0x44, 0x45         # sharing vectors: read; write, others may read


def dotted(n11):
    n11 = n11.decode()
    return (n11[:8].rstrip() + "." + n11[8:].rstrip()).rstrip(".")


class Entry:
    def __init__(self, rec, name):
        self.size, self.attr, _, self.date, self.time = struct.unpack_from("<QBBHH", rec)
        self.short, self.name = dotted(rec[14:25]), name
        self.next = struct.unpack_from("<I", rec, 28)[0]


class NamesTest(unittest.TestCase):
    """Drive A has the setting, B is the same directory without it, C is read-only"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tdfsd-names-")
        self.a = os.path.join(self.tmp, "A")
        os.mkdir(self.a)
        self.port = T.free_port()
        with open(os.path.join(self.tmp, "conf"), "w") as f:
            f.write(f"listen = 127.0.0.1:{self.port}\nsysdir = {self.tmp}\n"
                    f"drive A = {self.a} long\ndrive B = {self.a}\ndrive C = {self.a} long ro\n")
        self.log = open(os.path.join(self.tmp, "log"), "a")
        self.start()

    def start(self):
        self.proc = subprocess.Popen([os.path.join(T.ROOT, "tdfsd"), "-c", os.path.join(self.tmp, "conf"), "-vv"],
                                     stderr=self.log)
        for _ in range(100):
            try:
                self.p = P.Peer(self.port)
                break
            except OSError:
                time.sleep(0.02)
        self.p.handshake()

    def stop(self):
        self.p.close()
        self.proc.terminate()
        self.proc.wait()

    def tearDown(self):
        self.stop()
        self.log.close()
        shutil.rmtree(self.tmp)

    def host(self, name, data=b"x"):
        path = os.path.join(self.a, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        return path

    def files(self, d=""):
        return sorted(os.listdir(os.path.join(self.a, d)))

    # programs with FCBs

    def call(self, fn, f, **kw):
        r = self.p.request(T.cfn(fn, f, **kw))
        return r[M_AL], T.reply_fcb(r), r

    def search(self, drive=1, user=0):
        names, fn = [], 17
        while True:
            al, _, r = self.call(fn, fcb("????????.???", drive=drive), user=user)
            if al == 0xFF:
                return sorted(names)
            e = r[T.M_REC + al * 32:][:32]
            names.append(dotted(bytes(c & 0x7F for c in e[1:12])))
            fn = 18

    def rename(self, old, new, drive=1):
        f = fcb(old, drive=drive)
        f[16:28] = fcb(new)[:12]
        return self.call(23, f)[0]

    def fatdir(self, sub, rec=b"", drive=0, dh=0, opr=1):
        body = bytearray([0, 41, 0x10 | drive, 0, dh, 1 + sub, 0, 0x20]) + rec.ljust(128, b"\0")
        r = self.p.request(P.message(fcd=0x50, body=body, opr=opr))
        return r[M_AL], bytes(r[0x13:0x13 + 128])

    def fat_list(self, drive=0, dir_id=0xFFFF):
        out, i = [], 0
        while True:
            rec = struct.pack("<HB11s8xH", i, 0x37, b"?" * 11, dir_id)
            al, r = self.fatdir(5, rec, drive)
            if al:
                return out
            i = struct.unpack_from("<H", r)[0]
            out.append(dotted(r[2:13]))

    # LONGNAME

    def ln(self, fn, rec=b"", drive=0, opr=1, user=0):
        body = bytearray([0, 41, 0x10 | drive, 0, 0, 0x10 + fn, 0, 0x20]) + bytes(rec).ljust(128, b"\0")
        r = self.p.request(P.message(fcd=0x50, body=body, opr=opr))
        return r[M_AL], bytes(r[0x13:0x13 + 128])

    def path(self, fn, path, user=0, sharing=0, flags=0, args=b"", new=None, user2=0, **kw):
        text = path if isinstance(path, bytes) else path.encode()
        if new is not None:
            text += b"\0" + new.encode()
        before = max(len(text) - 112, 0)
        for at in range(0, before, 124):
            part = text[at:min(at + 124, before)]
            self.assertEqual(self.ln(PUT, struct.pack("<HBx", at, len(part)) + part, **kw)[0], 0)
        head = struct.pack("<HBBBB10s", len(text), user, user2, sharing, flags, args)
        return self.ln(fn, head + text[before:], **kw)

    def rest(self, rec, **kw):
        n = struct.unpack_from("<H", rec, 26)[0]
        name = rec[32:32 + min(n, 96)]
        while len(name) < n:
            name += self.ln(NAME, struct.pack("<H", len(name)), **kw)[1][:n - len(name)]
        return name.decode(errors="surrogateescape")

    def stat(self, path, **kw):
        al, rec = self.path(STAT, path, **kw)
        return al or Entry(rec, self.rest(rec))

    def list(self, path="/", **kw):
        al, rec = self.path(DIROPEN, path, **kw)
        if al:
            return al
        num, i, out = rec[:25], 0, []
        while True:
            al, rec = self.ln(NEXT, num + struct.pack("<3xI", i))
            if al:
                self.assertEqual(al, END)
                self.assertEqual(self.ln(DIRCLOSE, num)[0], 0)
                return out
            out.append(Entry(rec, self.rest(rec)))
            i = out[-1].next

    def open(self, path, sharing=R, flags=0, **kw):
        al, rec = self.path(OPEN, path, sharing=sharing, flags=flags, **kw)
        self.assertEqual(al, 0, path)
        return rec[:25]

    def read(self, h, at=0, n=96, **kw):
        al, rec = self.ln(READ, h + bytes([n]) + at.to_bytes(6, "little"), **kw)
        return al or rec[32:32 + rec[25]]

    def write(self, h, at, data, **kw):
        return self.ln(WRITE, h + bytes([len(data)]) + at.to_bytes(6, "little") + data, **kw)[0]

    def close(self, h, opr=1, drive=1):
        f = bytearray(37)
        f[0], f[1:12], f[16:29] = drive, h[:11], h[12:25]
        return self.call(16, f, opr=opr)[0]

    # ---- short names ---------------------------------------------------

    def test_short_names_are_fixed(self):
        for name in SHORT:
            self.host(name)
        self.assertEqual(self.search(), sorted(SHORT.values()))
        self.assertEqual(sorted(self.fat_list()), sorted(SHORT.values()))
        self.assertEqual({e.name: e.short for e in self.list()}, SHORT)
        # Without the setting nothing changes for old programs, LONGNAME has all
        self.assertEqual(self.search(drive=2), [])
        self.assertEqual(self.fat_list(drive=1), [])
        self.assertEqual(self.call(15, fcb("TH~71T37.TXT", drive=2))[0], 0xFF)
        self.assertEqual({e.name for e in self.list(drive=1)}, set(SHORT))

    def test_old_program_uses_long_named_file(self):
        self.host(LONG, b"a" * 128 + b"b" * 128)
        al, f, _ = self.call(15, fcb("TH~71T37.TXT"))
        self.assertEqual(al, 0)
        self.assertEqual(self.call(20, f)[2][T.M_REC:][:128], b"a" * 128)
        self.assertEqual(self.call(34, fcb_at(f, 1), rec=b"c" * 128)[0], 0)
        self.assertEqual(self.call(16, f)[0], 0)
        with open(os.path.join(self.a, LONG), "rb") as h:
            self.assertEqual(h.read(), b"a" * 128 + b"c" * 128)
        # There is such a file already
        self.assertEqual(self.call(22, fcb("TH~71T37.TXT"))[0], 0xFF)
        self.assertEqual(self.rename("TH~71T37.TXT", "TH~71T37.TXT"), 0)
        self.assertEqual(self.files(), [LONG])
        self.assertEqual(self.call(19, fcb("TH~71T37.TXT"), fcd=0x08)[0], 0)
        self.assertEqual(self.files(), [])

    def test_two_with_one_short_name(self):
        """Nobody can say which one is meant, so neither is shown, and nothing is deleted"""
        self.host(LONG)
        self.host("TH~71T37.TXT", b"fits")
        self.assertEqual(self.search(), ["TH~71T37.TXT"])
        al, f, _ = self.call(15, fcb("TH~71T37.TXT"))
        self.assertEqual(self.call(20, f)[2][T.M_REC:][:4], b"fits")
        self.call(16, f)
        self.assertEqual({e.name: e.short for e in self.list()}, {LONG: "", "TH~71T37.TXT": "TH~71T37.TXT"})
        self.assertEqual(self.call(19, fcb("????????.???"), fcd=0x08)[0], 0)
        self.assertEqual(self.files(), [LONG])

    def test_dot_files_stay_hidden(self):
        self.host(".a long hidden name")
        self.assertEqual(self.search(), [])
        self.assertEqual(self.fat_list(), [])
        e, = self.list()
        self.assertEqual((e.name, e.short, e.attr & 2), (".a long hidden name", "", 2))
        self.assertEqual(self.call(19, fcb("????????.???"), fcd=0x08)[0], 0xFF)

    def test_save_keeps_the_long_name(self):
        """An editor renames the old file to .BAK, or deletes it, and gives the new one its name"""
        self.host(LONG, b"old")
        for step in ("rename", "delete"):
            self.assertEqual(self.call(22, fcb("WORK.$$$"))[0], 0)
            if step == "rename":
                self.assertEqual(self.rename("TH~71T37.TXT", "TH~71T37.BAK"), 0)
            else:
                self.assertEqual(self.call(19, fcb("TH~71T37.TXT"), fcd=0x08)[0], 0)
            self.assertEqual(self.rename("WORK.$$$", "TH~71T37.TXT"), 0)
            self.assertEqual(self.files(), sorted([LONG, "TH~71T37.BAK"]))
        self.assertEqual(self.call(19, fcb("TH~71T37.TXT"), fcd=0x08)[0], 0)
        self.assertEqual(self.call(22, fcb("TH~71T37.TXT"))[0], 0)
        self.assertIn(LONG, self.files())
        # Without the setting the file was never there for such a program
        self.assertEqual(self.call(22, fcb("TH~71T37.TXT", drive=2))[0], 0)
        self.assertIn("TH~71T37.TXT", self.files())

    def test_directories_by_their_short_name(self):
        self.host(f"{LONG}/{LONG}", b"deep")
        for drive in (0, 1):    # CHDIR and GETCWD work together, whatever the setting
            self.assertEqual(self.fatdir(0, f"/{LONG}".encode(), drive)[0], 0)
            al, cwd = self.fatdir(1, drive=drive)
            self.assertEqual(cwd.split(b"\0")[0], b"\\TH~71T37.TXT")
            self.assertEqual(self.fatdir(0, b"/", drive)[0], 0)
            self.assertEqual(self.fatdir(0, cwd, drive)[0], 0)
        self.assertEqual(self.search(), ["TH~71T37.TXT"])
        self.assertEqual(self.search(drive=2), [])
        self.assertEqual(self.fatdir(0, b"/")[0], 0)
        move = b"/TH~71T37.TXT/TH~71T37.TXT".ljust(64, b"\0") + b"/UP.TXT"
        self.assertEqual(self.fatdir(7, move)[0], 0)
        self.assertEqual(self.files(), [LONG, "UP.TXT"])
        self.assertEqual(self.fatdir(4, b"/TH~71T37.TXT", 1)[0], 3)
        self.assertEqual(self.fatdir(4, b"/TH~71T37.TXT")[0], 0)
        self.assertEqual(self.files(), ["UP.TXT"])

    def test_chdir_only_where_getcwd_can_return_it(self):
        """A path that is cut leads to another directory, and COPY and DELETE go back there"""
        deep = "/".join(f"DIR{i:05}" for i in range(7))    # 62 characters, and one for the slash
        os.makedirs(os.path.join(self.a, deep, "X"))
        self.assertEqual(self.fatdir(0, b"/" + deep.encode())[0], 0)
        self.assertEqual(self.fatdir(1)[1].split(b"\0")[0], b"\\" + deep.replace("/", "\\").encode())
        self.assertEqual(self.fatdir(0, b"X")[0], 0xFF)
        self.assertEqual(self.fatdir(1)[1].split(b"\0")[0], b"\\" + deep.replace("/", "\\").encode())
        self.assertEqual(self.path(CHDIR, "X")[0], NAMELEN)
        # A name of 64 characters or more was cut too
        os.mkdir(os.path.join(self.a, "N" * 63))
        self.assertEqual(self.fatdir(0, b"/" + b"N" * 70)[0], 0xFF)

    def test_open_after_a_restart(self):
        self.host(f"Deep down/{LONG}", b"0" * 128 + b"1" * 128)
        self.assertEqual(self.path(CHDIR, "/Deep down")[0], 0)
        h = self.open(LONG, RW)
        _, f, _ = self.call(15, fcb("TH~71T37.TXT"))
        self.stop()
        self.start()
        self.assertEqual(self.read(h, 128, 1), b"1")
        self.assertEqual(self.write(h, 128, b"2"), 0)
        self.assertEqual(self.call(33, fcb_at(f, 1))[2][T.M_REC:][:2], b"21")
        self.assertEqual(self.path(DELETE, f"/Deep down/{LONG}")[0], BUSY)
        self.assertEqual(self.close(h), 0)
        self.assertEqual(self.path(DELETE, f"/Deep down/{LONG}")[0], 0)

    def test_listing_after_a_restart(self):
        for i in range(30):
            self.host(f"a/b/File {i:02}")
        self.host("3/Of user 3")
        for path, user, want in (("/a/b", 0, self.files("a/b")), ("/", 3, ["Of user 3"]), ("/", 0, ["a"])):
            al, rec = self.path(DIROPEN, path, user=user)
            self.assertEqual(al, 0)
            num, i, names = rec[:25] + bytes(3), bytes(4), []
            while not al:
                if len(names) in (0, 12):
                    self.stop()
                    self.start()
                al, rec = self.ln(NEXT, num + i)
                names.append(self.rest(rec))
                i = rec[28:32]
            self.assertEqual((al, names[:-1]), (END, want))
        self.assertEqual(self.path(DIROPEN, "/a/b")[0], 0)
        rec = self.path(DIROPEN, "/a/b")[1]
        self.stop()
        os.rename(os.path.join(self.a, "a/b"), os.path.join(self.a, "moved"))
        self.start()
        self.assertEqual(self.ln(NEXT, rec[:25] + bytes(7))[0], 0)
        self.stop()
        os.rename(os.path.join(self.a, "moved"), self.a + "-gone")
        self.start()
        self.assertEqual(self.ln(NEXT, rec[:25] + bytes(7))[0], 5)

    # ---- LONGNAME -------------------------------------------------------

    def test_lookup(self):
        r = self.p.request(P.message(fcd=0x50, body=bytearray([0, 41, 0, 0, 0, 0, 0, 0x20]) + b"LONGNAME".ljust(128)))
        self.assertEqual(r[M_AL], 0x10)

    def test_names_in_paths(self):
        self.host("Sub Dir/Übung 1.txt", b"12345")
        self.host("same", b"1")
        self.host("SAME", b"22")
        self.host("Same", b"333")
        for p in ("/Sub Dir/Übung 1.txt", "SUB DIR/übung 1.TXT", "./Sub Dir/../sub dir//Übung 1.txt. "):
            self.assertEqual(self.stat(p).name, "Übung 1.txt", p)
        self.assertEqual(self.stat("/SUB DIR/" + self.stat("/Sub Dir/Übung 1.txt").short).size, 5)
        self.assertEqual([self.stat(n).size for n in ("same", "SAME", "Same")], [1, 2, 3])
        self.assertEqual(self.stat("sAME"), TWO)
        self.assertEqual(self.path(OPEN, "sAME", sharing=RW, flags=MAKE)[0], TWO)
        self.assertEqual(sorted((e.name, e.short) for e in self.list() if e.size),
                         [("SAME", "SAME"), ("Same", ""), ("same", "")])
        for p, al in (("/no", NOENT), ("/no/x", NOENT), ("/same/x", NOTDIR), ("/same/", NOTDIR), ("/a:b", INVAL),
                      ("/a*", INVAL), ("/" + "n" * 256, NAMELEN), ("/Sub Dir/.TPCDOT", INVAL), ("", INVAL)):
            self.assertEqual(self.stat(p), al, p)
        for p in ("/", ".", "Sub Dir/.."):
            e = self.stat(p)
            self.assertEqual((e.name, e.attr, e.size), ("", 0x10, 0), p)
        self.assertEqual(self.stat("/../../same").size, 1)

    def test_long_paths_and_names(self):
        names = ["ä" * 127, "n" * 255, "m" * 250]
        deep = "/".join(names)
        self.assertEqual(self.path(MKDIR, names[0])[0], 0)
        self.assertEqual(self.path(MKDIR, "/".join(names[:2]))[0], 0)
        h = self.open("/" + deep, RW, MAKE)
        self.assertEqual(self.write(h, 0, b"deep"), 0)
        self.assertEqual(self.stat(deep).name, names[2])
        self.assertEqual(self.path(CHDIR, "/".join(names[:2]))[0], 0)
        al, rec = self.ln(GETCWD)
        self.assertEqual(self.rest(rec), "/" + "/".join(names[:2]))
        self.assertEqual(self.stat(names[2]).size, 4)
        self.close(h)
        self.assertEqual(self.path(RENAME, names[2], new="/" + "/".join(names[:2] + ["q" * 200]))[0], 0)
        self.assertEqual([e.name for e in self.list(".")], ["q" * 200])

    def test_parts_missing(self):
        """tdfsd started again between the parts of a path: the requester starts again"""
        text = b"/" + b"n" * 200
        self.assertEqual(self.ln(STAT, struct.pack("<H14x", len(text)) + text[-112:])[0], AGAIN)
        self.assertEqual(self.ln(PUT, struct.pack("<HBx", 124, 5) + b"12345")[0], AGAIN)
        self.assertEqual(self.ln(NEXT, b"\1\2\3\4" + bytes(21))[0], 5)

    def test_open_make_read_write(self):
        h = self.open("/New file.txt", RW, MAKE | NEW)
        self.assertEqual(self.path(OPEN, "/New file.txt", sharing=RW, flags=MAKE | NEW)[0], EXIST)
        self.assertEqual(self.write(h, 5, b"hello"), 0)         # a gap becomes zeros
        self.assertEqual(self.read(h), b"\0" * 5 + b"hello")
        self.assertEqual(self.read(h, 10), b"")
        self.assertEqual(self.ln(SETLEN, h + b"\0" + (7).to_bytes(6, "little"))[0], 0)
        al, rec = self.ln(STATH, h)
        self.assertEqual((al, Entry(rec, "").size, self.rest(rec)), (0, 7, "New file.txt"))
        big = 5 << 30
        self.assertEqual(self.write(h, big, b"end"), 0)         # over 4 GB
        self.assertEqual(self.stat("New file.txt").size, big + 3)
        self.assertEqual(self.read(h, big + 1), b"nd")
        self.assertEqual(self.close(h), 0)
        self.assertEqual(self.read(h[:14] + b"\xff\xff" + h[16:20] + b"\xff\xff\xff\xff" + h[24:]), BADF)
        h = self.open("new FILE.txt", RW, MAKE | EMPTY)
        self.assertEqual(self.files(), ["New file.txt"])
        self.assertEqual(self.stat("New file.txt").size, 0)
        self.assertEqual(self.close(h), 0)
        h = self.open("New file.txt", R)
        self.assertEqual(self.write(h, 0, b"x"), BADF)
        for p, al in (("/", ISDIR), ("/no/x", NOENT), ("/x/", ISDIR), ("/5", ACCES), ("/a?", INVAL)):
            self.assertEqual(self.path(OPEN, p, sharing=RW, flags=MAKE)[0], al, p)
        self.assertEqual(self.path(OPEN, "/New file.txt", sharing=RW, drive=2)[0], ROFS)
        self.assertEqual(self.path(OPEN, "/x", flags=MAKE, drive=2)[0], ROFS)
        os.chmod(os.path.join(self.a, "New file.txt"), 0o444)
        self.assertEqual(self.path(OPEN, "/New file.txt", sharing=RW)[0], ACCES)
        self.assertEqual(self.path(DELETE, "/New file.txt")[0], ACCES)

    def test_records_with_the_same_token(self):
        """C33 and C34 are quicker, and work with a file that LONGNAME has opened"""
        h = self.open("/Records.data", RW, MAKE)
        f = bytearray(37)
        f[0], f[1:12], f[16:29] = 1, h[:11], h[12:25]
        for i in range(3):
            self.assertEqual(self.call(34, fcb_at(f, i), rec=bytes([i]) * 128)[0], 0)
        self.assertEqual(self.read(h, 127, 2), b"\0\1")
        self.assertEqual(self.call(33, fcb_at(f, 2))[2][T.M_REC:][:128], b"\2" * 128)
        self.assertEqual(self.close(h), 0)

    def test_sharing(self):
        self.host("Shared file", b"1")
        h = self.open("Shared file", RW)
        for fn, kw in ((OPEN, dict(sharing=RW)), (DELETE, {}), (RENAME, dict(new="other")), (CHANGE, {})):
            self.assertEqual(self.path(fn, "Shared file", opr=2, **kw)[0], BUSY, fn)
        other = self.open("Shared file", R, opr=2)
        self.assertEqual(self.path(DELETE, "Shared file")[0], BUSY)
        self.p.request(P.message(fcd=0, body=bytes([0, 0, 0, 0, 0, 0, 0, 0x20]), opr=2))    # T0
        self.assertEqual(self.path(DELETE, "Shared file")[0], BUSY)       # by path: not the own one either
        self.assertEqual(self.close(h), 0)
        self.assertEqual(self.path(DELETE, "Shared file")[0], 0)
        self.assertTrue(other)

    def test_names_change(self):
        self.host("one", b"1")
        self.host("Dir A/in it", b"2")
        ren = lambda old, new, **kw: self.path(RENAME, old, new=new, **kw)[0]
        self.assertEqual(ren("one", "One"), 0)                            # other capitals
        self.assertEqual(ren("ONE", "Dir A/IN IT"), EXIST)
        self.assertEqual(ren("One", "Dir A"), EXIST)
        self.assertEqual(ren("One", "/"), EXIST)
        self.assertEqual(ren("One", "no/x"), NOENT)
        self.assertEqual(ren("One", "x/"), NOTDIR)
        self.assertEqual(ren("One", "/7"), ACCES)
        self.assertEqual(ren("Dir A", "Dir A/below"), INVAL)
        h = self.open("Dir A/in it", RW)
        self.assertEqual(self.path(CHDIR, "Dir A")[0], 0)
        self.assertEqual(ren("/Dir A", "/Dir B"), 0)                      # open files and CWD go along
        self.assertEqual(self.write(h, 0, b"3"), 0)
        self.assertEqual(self.rest(self.ln(GETCWD)[1]), "/Dir B")
        self.assertEqual(self.stat("in it").size, 1)
        self.close(h)
        self.assertEqual(ren("in it", "/Dir B/It is a longer name.text"), 0)
        self.assertEqual(ren("It is a longer name.text", self.stat("It is a longer name.text").short), 0)
        self.assertEqual(self.files("Dir B"), ["It is a longer name.text"])
        self.assertEqual(self.path(RMDIR, "/Dir B")[0], NOTEMPTY)
        self.assertEqual(self.path(DELETE, "/Dir B")[0], ISDIR)
        self.assertEqual(self.path(RMDIR, "/One")[0], NOTDIR)
        self.assertEqual(self.path(MKDIR, "/dir b")[0], EXIST)
        self.assertEqual(self.path(MKDIR, "/5")[0], ACCES)
        self.assertEqual(self.path(MKDIR, "/Dir C/")[0], 0)
        self.assertEqual(self.path(RMDIR, "/DIR c")[0], 0)
        self.assertEqual(self.path(MKDIR, "/x", drive=2)[0], ROFS)
        self.assertEqual(self.files(), ["Dir B", "One"])

    def test_attributes_and_dates(self):
        if not T.xattrs_ok(self.a):
            self.skipTest("no xattrs here")
        path = self.host("A file with attributes")
        change = lambda what, attr=0, date=0, time=0: self.path(
            CHANGE, "A file with attributes", args=struct.pack("<BBHHH", what, attr, date, time, 0))[0]
        self.assertEqual(self.stat("A file with attributes").attr, 0x20)
        for attr in (0x00, 0xA7, 0x41, 0x20):
            self.assertEqual(change(1, attr), 0)
            self.assertEqual(self.stat("A file with attributes").attr, attr)
        date, when = 45 << 9 | 7 << 5 | 9, 13 << 11 | 30 << 5 | 20
        self.assertEqual(change(2, 0, date, when), 0)
        e = self.stat("A file with attributes")
        self.assertEqual((e.date, e.time, e.attr), (date, when, 0x20))
        self.assertEqual(time.localtime(os.stat(path).st_mtime)[:6], (2025, 7, 9, 13, 30, 40))

    def test_user_areas(self):
        h = self.open("My own file", RW, MAKE, user=3)
        self.assertEqual(self.write(h, 0, b"3"), 0)
        self.assertEqual(self.close(h), 0)
        self.assertEqual(self.files("3"), ["My own file"])
        self.assertEqual([e.name for e in self.list("/", user=3)], ["My own file"])
        self.assertEqual(self.list("/", user=4), [])
        self.host("Dir/3/x")
        self.assertEqual([e.name for e in self.list("/")], ["Dir"])     # no directories of user areas
        self.assertEqual([e.name for e in self.list("/Dir")], ["3"])
        self.assertEqual(self.stat("/3"), NOENT)
        self.assertEqual(self.stat("/3/My own file"), ACCES)
        self.assertEqual(self.list("/3"), ACCES)
        self.assertEqual(self.path(CHDIR, "/3")[0], ACCES)
        self.assertEqual(self.path(RENAME, "/3", new="/x")[0], ACCES)
        self.assertEqual(self.path(RMDIR, "/3")[0], ACCES)
        self.assertEqual(self.path(MKDIR, "x", user=3)[0], ACCES)
        self.assertEqual(self.path(RENAME, "My own file", user=3, new="/Now of 5", user2=5)[0], 0)
        self.assertEqual(self.files("5"), ["Now of 5"])
        if T.xattrs_ok(self.a):
            self.host("A global one", b"all")
            self.assertEqual(self.stat("A global one", user=5), NOENT)
            self.assertEqual(self.path(CHANGE, "A global one", args=b"\1\4")[0], 0)
            self.assertEqual(self.stat("A global one", user=5).size, 3)
            self.assertEqual(self.stat("A global one", user=5, flags=8), NOENT)
            self.assertEqual(self.read(self.open("a GLOBAL one", user=5)), b"all")
            self.assertEqual(self.path(OPEN, "A global one", sharing=RW, user=5)[0], ACCES)
            self.assertEqual(self.path(DELETE, "A global one", user=5)[0], NOENT)

    def test_names_of_linux_that_no_path_can_have(self):
        for name in ("what?", "a: b", b"\xff\xfe latin".decode(errors="surrogateescape"), "ends with a dot."):
            with open(os.path.join(os.fsencode(self.a), os.fsencode(name)), "wb") as f:
                f.write(os.fsencode(name))
        es = self.list()
        self.assertEqual(len(es), 4)
        for e in es:
            self.assertEqual(e.name, e.short)
            self.assertEqual(self.stat(e.name).size, e.size)
            self.assertEqual(self.path(DELETE, e.name)[0], 0)
        self.assertEqual(self.files(), [])

    def test_directory_changes_while_it_is_read(self):
        for i in range(5):
            self.host(f"Entry {i}")
        num = self.path(DIROPEN, "/")[1][:25] + bytes(3)
        al, rec = self.ln(NEXT, num + bytes(4))
        self.assertEqual(self.rest(rec), "Entry 0")
        self.assertEqual(self.ln(NEXT, num + bytes(4))[1][:32], rec[:32])   # the same again
        for i in (0, 1, 3):
            os.remove(os.path.join(self.a, f"Entry {i}"))
        self.host("Entry 9")
        names, i = [], rec[28:32]
        while True:
            al, rec = self.ln(NEXT, num + i)
            if al:
                break
            names.append(self.rest(rec))
            i = rec[28:32]
        self.assertEqual(names, ["Entry 2", "Entry 4"])


def fcb_at(f, rec):
    f = bytearray(f)
    f[33:36] = rec.to_bytes(3, "little")
    return f


if __name__ == "__main__":
    unittest.main(verbosity=2)
