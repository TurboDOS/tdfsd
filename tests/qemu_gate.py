"""Phase 2 gate: run TurboDOS commands in the QEMU slave against tdfsd drives.

    python3 tests/qemu_gate.py CMDDIR

CMDDIR holds the TurboDOS .CMD files (DIR, TYPE, COPY, RENAME, DELETE, SET,
SHOW ...).  The script builds a scratch A: (the .CMD files, a text file, a
600 KB data file and RANDTEST.CMD) and an empty B:, boots the slave from
build/tdosboot.img and build/OSSLAVEQ.SYS, then runs:

  DIR, TYPE, COPY A: -> B: and back (600 KB, so extents and S2 are used),
  COPY into user area 3, RENAME, SET ;+R / ;-R, DELETE (refused, then done),
  SHOW, SET ;+G and TYPE from user 3, and RANDTEST on B:.

Every copy is compared byte-for-byte with the host files.
"""
import glob
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from qemu_smoke import Console, free_port  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def main():
    cmddir = sys.argv[1]
    tmp = tempfile.mkdtemp(prefix="tdfsd-gate-")
    a, b, sysdir = (os.path.join(tmp, d) for d in ("A", "B", "sys"))
    for d in (a, b, sysdir):
        os.makedirs(d)
    for f in glob.glob(os.path.join(cmddir, "*.CMD")):
        shutil.copy(f, a)
    subprocess.check_call([os.path.join(ROOT, "tests", "build-randtest.sh")], stdout=subprocess.DEVNULL)
    shutil.copy(os.path.join(ROOT, "build", "RANDTEST.CMD"), a)
    shutil.copy(os.path.join(ROOT, "build", "OSSLAVEQ.SYS"), sysdir)
    with open(os.path.join(a, "BIG.DAT"), "wb") as f:
        f.write(b"".join(struct.pack("<I", i) * 32 for i in range(4800)))
    with open(os.path.join(a, "LINUX.TXT"), "wb") as f:
        f.write(b"".join(b"Line %03d written on Linux\r\n" % i for i in range(40)))
    lport, cport = free_port(), free_port()
    conf = os.path.join(tmp, "tdfsd.conf")
    with open(conf, "w") as f:
        f.write("listen = 127.0.0.1:%d\nsysdir = %s\ndrive A = %s\ndrive B = %s\n" % (lport, sysdir, a, b))
    logpath = os.path.join(tmp, "tdfsd.log")
    log = open(logpath, "w")
    td = subprocess.Popen([os.path.join(ROOT, "tdfsd"), "-c", conf, "-v"], stderr=log)
    time.sleep(0.3)
    qemu = subprocess.Popen([
        "qemu-system-i386", "-machine", "isapc", "-cpu", "486", "-m", "4", "-display", "none",
        "-drive", "file=%s,format=raw,if=floppy" % os.path.join(ROOT, "build", "tdosboot.img"),
        "-boot", "a", "-monitor", "none",
        "-serial", "tcp:127.0.0.1:%d,server=on,wait=off" % cport,
        "-chardev", "socket,id=tdfs,host=127.0.0.1,port=%d,reconnect=1,nodelay=on" % lport,
        "-serial", "chardev:tdfs"])
    failures = []
    con = None

    def run(cmd, expect=None, timeout=60):
        mark = len(con.text)
        t0 = time.time()
        con.type(cmd + "\r")
        con.read_until("}", timeout, mark + len(cmd))
        out = con.text[mark:]
        ok = expect is None or expect in out
        print("%-32s %5.1fs  %s" % (cmd, time.time() - t0, "ok" if ok else "FAILED"))
        if not ok:
            failures.append("%s: %r not in output:\n%s" % (cmd, expect, out))
        return out

    def same(x, y):
        ok = open(x, "rb").read() == open(y, "rb").read()
        print("%-32s        %s" % ("compare " + os.path.relpath(y, tmp), "ok" if ok else "FAILED"))
        if not ok:
            failures.append("%s differs from %s" % (y, x))

    try:
        con = Console(cport)
        t0 = time.time()
        con.read_until("}", 60)
        print("booted in %.1f s" % (time.time() - t0))
        run("DIR", "DIR     :CMD")
        run("TYPE LINUX.TXT", "Line 039 written on Linux")
        t0 = time.time()
        run("COPY BIG.DAT B: ;N", "copied to", 300)
        print("    600 KB in %.0f s" % (time.time() - t0))
        same(os.path.join(a, "BIG.DAT"), os.path.join(b, "BIG.DAT"))
        run("COPY B:BIG.DAT A:BIG2.DAT ;N", "copied to", 300)
        same(os.path.join(a, "BIG.DAT"), os.path.join(a, "BIG2.DAT"))
        run("COPY LINUX.TXT 3B: ;N", "copied to")
        same(os.path.join(a, "LINUX.TXT"), os.path.join(b, "3", "LINUX.TXT"))
        run("COPY LINUX.TXT B:NOTE.TXT ;N", "copied to")
        run("RENAME B:NOTE.TXT B:HI.TXT", "renamed to")
        same(os.path.join(a, "LINUX.TXT"), os.path.join(b, "HI.TXT"))
        run("SET B:HI.TXT ;+R", "set to")
        run("DELETE B:HI.TXT ;N", "read only")
        run("SHOW B:HI.TXT", "attributes:   R")
        run("SET B:HI.TXT ;-R", "set to")
        run("DELETE B:HI.TXT ;N", "deleted")
        if os.path.exists(os.path.join(b, "HI.TXT")):
            failures.append("B:HI.TXT still on the host after DELETE")
        run("SET *.CMD ;+GN")
        run("SET LINUX.TXT ;+G", "set to")
        run("3A:")
        run("TYPE LINUX.TXT", "Line 039 written on Linux")
        run("0B:")
        run("A:RANDTEST", "RANDTEST PASSED")
        run("0A:")
        run("DIR B:", "BIG     .DAT")
    except AssertionError as e:
        failures.append(str(e))
    finally:
        qemu.terminate()
        qemu.wait()
        td.terminate()
        td.wait()
        log.close()
    if failures:
        print("\n".join(failures))
        print("files kept in", tmp)
        sys.exit(1)
    print("phase 2 gate passed")
    shutil.rmtree(tmp)


if __name__ == "__main__":
    main()
