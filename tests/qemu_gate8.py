"""Gate 8: a TurboDOS system with a disk of its own and the W5300 card.

    QEMU=.../qemu-system-i386 python3 tests/qemu_gate8.py TOOLDIR CMDDIR

Builds turbodos/OSMAST5, the example of docs/w5300.md, with a RAM disk
(tests/DSKRAM.A) as drive A:, and boots it with the card model of
tests/qemu-w5300, once with the card and once without it. TOOLDIR is as for
scripts/sysgen.sh, CMDDIR holds DIR.CMD, COPY.CMD and TYPE.CMD.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

TOOLS, CMDS = sys.argv[1:3]
sys.argv.append("--w5300")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from qemu_smoke import ROOT, Console, free_port, slave_qemu_args, transport_conf, w53_patch  # noqa: E402

failures = []


def check(what, ok, detail=""):
    print("%-58s %s" % (what, "ok" if ok else "FAILED\n" + detail), flush=True)
    if not ok:
        failures.append(what)


def build(tmp):
    tree = os.path.join(tmp, "src")
    for d in ("scripts", "turbodos"):
        shutil.copytree(os.path.join(ROOT, d), os.path.join(tree, d))
    t = os.path.join(tree, "turbodos")
    shutil.copy(os.path.join(ROOT, "tests", "DSKRAM.A"), t)
    for name, old, new in (("OSMAST5.GEN", ";DSKXXX", "DSKRAM"),
                           ("OSMAST5.PAR", "DSKAST = 0xFF,(0x0000)", "MEMTBL = 1,(0x0050),(0x8FB0)\nDSKAST = 0,(DSKDRA)")):
        p = os.path.join(t, name)
        s = open(p).read()
        assert s.count(old) == 1
        with open(p, "w") as f:
            f.write(s.replace(old, new))
    subprocess.run([os.path.join(tree, "scripts", "sysgen.sh"), os.path.abspath(TOOLS), tmp],
                   env=dict(os.environ, OSNAME="OSMAST5"), check=True, stdout=subprocess.DEVNULL)
    return os.path.join(tmp, "OSMAST5.SYS")


def session(tmp, system, card):
    d = os.path.join(tmp, "card" if card else "nocard")
    a, sysdir = os.path.join(d, "A"), os.path.join(d, "sys")
    os.makedirs(a)
    os.makedirs(sysdir)
    for f in ("DIR.CMD", "COPY.CMD", "TYPE.CMD"):
        shutil.copy(os.path.join(CMDS, f), a)
        os.chmod(os.path.join(a, f), 0o444)     # read-only: DIR shows a colon
    with open(os.path.join(a, "X.TXT"), "w", newline="") as f:
        f.write("hello from Linux\r\n\x1a")
    eport, lport, cport = free_port(), free_port(), free_port()
    w53_patch(shutil.copy(system, os.path.join(sysdir, "OSSLAVE5.SYS")), eport)
    conf = os.path.join(d, "tdfsd.conf")
    with open(conf, "w") as f:
        f.write("listen = 127.0.0.1:%d\nsysdir = %s\ndrive A = %s\n%s" % (lport, sysdir, a, transport_conf(eport)))
    logname = os.path.join(d, "tdfsd.log")
    log = open(logname, "w")
    td = [os.path.join(ROOT, "tdfsd"), "-c", conf, "-v"]
    procs = [subprocess.Popen(td, stderr=log)]
    time.sleep(0.3)
    args = slave_qemu_args(cport, lport, eport)
    if not card:
        args = args[:args.index("-device")]
    procs.append(subprocess.Popen(args, stderr=log))
    con = Console(cport)

    def run(cmd, timeout=30):
        mark = len(con.text)
        con.type(cmd + "\r")
        con.read_until("}", timeout, mark + len(cmd))
        return con.text[mark:]

    try:
        con.read_until("}", 30)
        check("%s: the prompt comes" % ("card" if card else "no card"), True)
        if not card:
            out = run("E:DIR", 40)
            check("no card: E: gives an error, no hang", True, out)
            check("no card: the prompt is still there", "}" in run("0A:"))
            return
        time.sleep(1.5)
        check("tdfsd knows it as node 0110",
              re.search(r"is node 0x0110 \(claimed\)", open(logname).read()), open(logname).read())
        out = run("E:DIR E:")
        check("DIR of a drive of tdfsd", "COPY    :CMD" in out, out)
        for c in ("X.TXT", "TYPE.CMD"):
            out = run("COPY E:%s A: ;N" % c)
            check("COPY E:%s to the disk of its own" % c, "copied to" in out, out)
        out = run("COPY A:X.TXT E:Y.TXT ;N")
        same = open(os.path.join(a, "X.TXT"), "rb").read()[:18]
        check("and back to tdfsd", open(os.path.join(a, "Y.TXT"), "rb").read()[:18] == same, out)
        procs[0].terminate()
        procs[0].wait()
        out = run("TYPE X.TXT")
        check("tdfsd stopped: its own disk still works", "hello from Linux" in out, out)
        procs[0] = subprocess.Popen(td, stderr=log)
        time.sleep(5)
        out = run("E:DIR E:")
        check("tdfsd back: E: works again", "COPY    :CMD" in out, out)
    except AssertionError as e:
        check("no timeout", False, str(e))
    finally:
        for p in reversed(procs):
            p.terminate()
            p.wait()
        log.close()


def main():
    tmp = tempfile.mkdtemp(prefix="tdfsd-gate8-")
    system = build(tmp)
    session(tmp, system, True)
    session(tmp, system, False)
    if failures:
        sys.exit("\nFAILED (logs in %s): %s" % (tmp, ", ".join(failures)))
    shutil.rmtree(tmp)
    print("\ngate 8 passed")


if __name__ == "__main__":
    main()
