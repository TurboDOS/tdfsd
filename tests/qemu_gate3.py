"""Phase 3 gate: a TurboDOS build inside the slave, and two slaves sharing a
locked record.

    python3 tests/qemu_gate3.py TOOLDIR

TOOLDIR holds TASM.CMD, TLINK.CMD and the distribution .O modules (STDSLAVE.O
included) serialized for this TLINK, as for scripts/sysgen.sh.  The script:

  1. copies TOOLDIR and turbodos/ (CKTSER, CONPC, NITPC, MSTPC, OSSLAVEQ.GEN/
     .PAR) to a scratch B:, boots one slave, runs TASM on the four modules and
     TLINK OSSLAVEQ.SYS there, and compares the result with
     build/OSSLAVEQ.SYS (the scripts/sysgen.sh build);
  2. boots a second slave and runs build/LOCKTEST.CMD on both: slave 1 holds
     record 1 of LK.DAT, slave 2 sees 08 for lock and write of that record and
     00 for record 2, then waits on the lock in suspend mode until slave 1
     lets go.
"""
import glob
import os
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from qemu_smoke import Console, free_port  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def qemu(lport, cport):
    return subprocess.Popen([
        "qemu-system-i386", "-machine", "isapc", "-cpu", "486", "-m", "4", "-display", "none",
        "-drive", "file=%s,format=raw,if=floppy,snapshot=on" % os.path.join(ROOT, "build", "tdosboot.img"),
        "-boot", "a", "-monitor", "none",
        "-serial", "tcp:127.0.0.1:%d,server=on,wait=off" % cport,
        "-chardev", "socket,id=tdfs,host=127.0.0.1,port=%d,reconnect=1,nodelay=on" % lport,
        "-serial", "chardev:tdfs"])


def main():
    tools = sys.argv[1]
    tmp = tempfile.mkdtemp(prefix="tdfsd-gate3-")
    a, b, sysdir = (os.path.join(tmp, d) for d in ("A", "B", "sys"))
    for d in (a, b, sysdir):
        os.makedirs(d)
    for pat in ("*.O", "TASM.CMD", "TLINK.CMD"):
        for f in glob.glob(os.path.join(tools, pat)):
            shutil.copy(f, b)
    for m in ("CKTSER.A", "CONPC.A", "NITPC.A", "MSTPC.A", "OSSLAVEQ.GEN", "OSSLAVEQ.PAR"):
        shutil.copy(os.path.join(ROOT, "turbodos", m), b)
    subprocess.check_call([os.path.join(ROOT, "tests", "build-cmd.sh"), "locktest"], stdout=subprocess.DEVNULL)
    shutil.copy(os.path.join(ROOT, "build", "LOCKTEST.CMD"), a)
    shutil.copy(os.path.join(ROOT, "build", "OSSLAVEQ.SYS"), sysdir)
    lport = free_port()
    conf = os.path.join(tmp, "tdfsd.conf")
    with open(conf, "w") as f:
        f.write("listen = 127.0.0.1:%d\nsysdir = %s\ndrive A = %s\ndrive B = %s\n" % (lport, sysdir, a, b))
    log = open(os.path.join(tmp, "tdfsd.log"), "w")
    td = subprocess.Popen([os.path.join(ROOT, "tdfsd"), "-c", conf, "-v"], stderr=log)
    time.sleep(0.3)
    failures = []
    procs = [td]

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

    try:
        c1p = free_port()
        procs.append(qemu(lport, c1p))
        con1 = Console(c1p)
        con1.read_until("}", 60)

        # 1. build the slave OS inside the slave
        run(con1, "B:")
        for m in ("CKTSER", "CONPC", "NITPC", "MSTPC"):
            run(con1, "TASM %s.A" % m, "No errors", 300)
        run(con1, "TLINK OSSLAVEQ.SYS", "Writing", 300)
        built = os.path.join(b, "OSSLAVEQ.SYS")
        check("OSSLAVEQ.SYS identical to the sysgen.sh build",
              os.path.exists(built) and open(built, "rb").read() ==
              open(os.path.join(ROOT, "build", "OSSLAVEQ.SYS"), "rb").read())

        # 2. two slaves, one locked record
        c2p = free_port()
        procs.append(qemu(lport, c2p))
        con2 = Console(c2p)
        con2.read_until("}", 60)
        run(con1, "A:")
        run(con2, "A:")
        mark1 = len(con1.text)
        con1.type("LOCKTEST H\r")
        con1.read_until("HELD", 30, mark1)
        check("slave 1 holds record 1", True)
        run(con2, "LOCKTEST T", "08 08 00")
        mark2 = len(con2.text)
        con2.type("LOCKTEST W\r")
        time.sleep(3)
        check("slave 2 waits for the lock", "LOCK" not in con2.text[mark2:], con2.text[mark2:])
        con1.type("x")
        con1.read_until("}", 30, mark1 + 12)
        check("slave 1 released", "RELEASED" in con1.text[mark1:], con1.text[mark1:])
        con2.read_until("}", 30, mark2 + 12)
        out = con2.text[mark2:]
        check("slave 2 gets the lock and writes", "LOCK 00 00" in out, out)
        data = open(os.path.join(a, "LK.DAT"), "rb").read()
        check("LK.DAT record 1 = W, record 2 = T",
              data[128:256] == b"W" * 128 and data[256:384] == b"T" * 128, repr(data[128:136] + data[256:264]))
    except AssertionError as e:
        failures.append(str(e))
    finally:
        for p in reversed(procs):
            p.terminate()
            p.wait()
        log.close()
    if failures:
        print("\nFAILURES (logs in %s):" % tmp)
        for f in failures:
            print("-", f)
        sys.exit(1)
    shutil.rmtree(tmp)
    print("\nphase 3 gate passed")


if __name__ == "__main__":
    main()
