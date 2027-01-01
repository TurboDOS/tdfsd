"""Phase 4 gate: printing and real serial lines.

    python3 tests/qemu_gate4.py CMDDIR

CMDDIR holds the TurboDOS .CMD files (QUEUE, PRINT, PRINTER, COPY, DIR).  Part 1
boots a slave over TCP and checks that printed output lands in the tdfsd
spool directory:

  QUEUE LINUX.TXT             T30 from tdfsd drive A:
  LSTTEST                     list output in spool mode (-PRINT-A.nnn + T30)
  DIR LINUX.TXT ;L            the same from DIR, and nothing on the console
  PRINT P=A, LSTTEST          direct mode to a remote printer (T32)
  PRINT Q=B                   queue validation (T30 with BL=-1)
  PRINTER B Q=A, LSTTEST      queue B has no printer: job held ...
  PRINTER B Q=B               ... and released to printer B

Part 2 runs tdfsd on a serial line only (-l none -y PTY): QEMU's COM2 is a
pseudo-terminal, the slave boots over it and copies a 200 KB file.
"""
import glob
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from qemu_smoke import Console, free_port  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
IMG = os.path.join(ROOT, "build", "tdosboot.img")


def qemu_args(cport, link):
    return ["qemu-system-i386", "-machine", "isapc", "-cpu", "486", "-m", "4", "-display", "none",
            "-drive", "file=%s,format=raw,if=floppy,snapshot=on" % IMG, "-boot", "a", "-monitor", "none",
            "-serial", "tcp:127.0.0.1:%d,server=on,wait=off" % cport] + link


def main():
    cmddir = sys.argv[1]
    tmp = tempfile.mkdtemp(prefix="tdfsd-gate4-")
    a, b, sysdir, spool = (os.path.join(tmp, d) for d in ("A", "B", "sys", "spool"))
    for d in (a, b, sysdir):
        os.makedirs(d)
    for f in glob.glob(os.path.join(cmddir, "*.CMD")):
        shutil.copy(f, a)
    subprocess.check_call([os.path.join(ROOT, "tests", "build-cmd.sh"), "lsttest"], stdout=subprocess.DEVNULL)
    shutil.copy(os.path.join(ROOT, "build", "LSTTEST.CMD"), a)
    shutil.copy(os.path.join(ROOT, "build", "OSSLAVEQ.SYS"), sysdir)
    linux = b"".join(b"Line %03d written on Linux\r\n" % i for i in range(40))
    with open(os.path.join(a, "LINUX.TXT"), "wb") as f:
        f.write(linux + b"\x1a" * ((-len(linux)) % 128))
    with open(os.path.join(a, "MID.DAT"), "wb") as f:
        f.write(os.urandom(200 * 1024))
    lst = b"LSTTEST line 1\r\nLSTTEST line 2\r\nLSTTEST line 3\r\n\x0c"
    conf = os.path.join(tmp, "tdfsd.conf")
    with open(conf, "w") as f:
        f.write("sysdir = %s\ndrive A = %s\ndrive B = %s\nspooldir = %s\n" % (sysdir, a, b, spool))
    failures = []
    procs = []

    def check(what, ok, detail=""):
        print("%-44s %s" % (what, "ok" if ok else "FAILED"))
        if not ok:
            failures.append("%s\n%s" % (what, detail))

    def run(con, cmd, expect=None, timeout=60):
        mark = len(con.text)
        t0 = time.time()
        con.type(cmd + "\r")
        con.read_until("}", timeout, mark + len(cmd))
        out = con.text[mark:]
        check("%-32s %5.1fs" % (cmd, time.time() - t0), expect is None or expect in out, out)
        return out

    def jobs(d=spool):
        return sorted(x for x in os.listdir(d) if x.endswith(".prn")) if os.path.isdir(d) else []

    def new_job(before, prefix, want):
        for _ in range(40):
            new = [x for x in jobs() if x not in before]
            if new:
                break
            time.sleep(0.05)
        ok = len(new) == 1 and new[0].startswith(prefix) and open(os.path.join(spool, new[0]), "rb").read() == want
        check("  job %s" % (new[0] if new else "(none)"), ok, repr(new))

    def stop():
        for p in reversed(procs):
            p.terminate()
            p.wait()
        procs.clear()

    try:
        # part 1: printing over TCP
        lport, cport = free_port(), free_port()
        log = open(os.path.join(tmp, "tdfsd.log"), "w")
        procs.append(subprocess.Popen([os.path.join(ROOT, "tdfsd"), "-c", conf, "-l", "127.0.0.1:%d" % lport, "-v"],
                                      stderr=log))
        time.sleep(0.3)
        procs.append(subprocess.Popen(qemu_args(cport, [
            "-chardev", "socket,id=tdfs,host=127.0.0.1,port=%d,reconnect=1,nodelay=on" % lport,
            "-serial", "chardev:tdfs"])))
        con = Console(cport)
        con.read_until("}", 60)
        before = jobs()
        run(con, "QUEUE LINUX.TXT", "queued")
        new_job(before, "A-", linux)
        before = jobs()
        run(con, "LSTTEST")
        new_job(before, "A-", lst)
        check("  spool file removed from A:", not glob.glob(os.path.join(a, "-PRINT*")), str(os.listdir(a)))
        before = jobs()
        out = run(con, "DIR LINUX.TXT ;L")
        for _ in range(40):
            new = [x for x in jobs() if x not in before]
            if new:
                break
            time.sleep(0.05)
        text = open(os.path.join(spool, new[0])).read() if new else ""
        check("  job of DIR", "LINUX   .TXT" in text and "1 FILE" in text and "LINUX   .TXT" not in out, text + out)
        run(con, "PRINT P=A", "PRINTER A")
        before = jobs()
        run(con, "LSTTEST")
        new_job(before, "A-", lst)
        run(con, "PRINT Q=B", "QUEUE B")
        run(con, "PRINTER B Q=A", "QUEUE A")
        before = jobs()
        run(con, "LSTTEST")
        held = jobs(os.path.join(spool, "held"))
        check("  job held for queue B", jobs() == before and len(held) == 1 and held[0].startswith("B-"), repr(held))
        run(con, "PRINTER B Q=B", "QUEUE B")
        new_job(before, "B-", lst)
        stop()
        log.close()

        # part 2: tdfsd on a serial line (a pty) only
        cport = free_port()
        q = subprocess.Popen(qemu_args(cport, ["-serial", "pty"]), stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True)
        procs.append(q)
        pty = re.search(r"(/dev/pts/\d+)", q.stdout.readline()).group(1)
        log = open(os.path.join(tmp, "tdfsd-tty.log"), "w")
        procs.append(subprocess.Popen([os.path.join(ROOT, "tdfsd"), "-c", conf, "-l", "none", "-y", pty, "-v"],
                                      stderr=log))
        con = Console(cport)
        t0 = time.time()
        con.read_until("}", 60)
        check("boot over %s (%.1fs)" % (pty, time.time() - t0), True)
        run(con, "COPY MID.DAT B: ;N", "copied", 120)
        check("  MID.DAT copy identical",
              open(os.path.join(a, "MID.DAT"), "rb").read() == open(os.path.join(b, "MID.DAT"), "rb").read())
        stop()
        log.close()
    except AssertionError as e:
        failures.append(str(e))
    finally:
        stop()
    if failures:
        print("\nFAILURES (logs in %s):" % tmp)
        for f in failures:
            print("-", f)
        sys.exit(1)
    shutil.rmtree(tmp)
    print("\nphase 4 gate passed")


if __name__ == "__main__":
    main()
