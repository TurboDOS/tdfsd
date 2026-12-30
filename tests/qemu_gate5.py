"""Gate 5: two slaves call each other with T-function 41 through tdfsd.

    python3 tests/qemu_gate5.py TOOLDIR [--ne2k | --virtio | --w53boot]

TOOLDIR is as for scripts/sysgen.sh. The script builds the slave system with
the sample user module turbodos/T41ECHO.A added after USRSUP, boots two
slaves, reads the node tdfsd gave each one from its log, and checks:

  1. each slave got its own node;
  2. T41CALL on slave 1 reaches the ECHO module on slave 2 (T-function 41,
     CH = -2, DX = slave 2's node), and the other way round;
  3. a call to a node nobody has gets the no-service reply instead of
     hanging.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from qemu_smoke import ETHER, W5300, Console, free_port, slave_qemu_args, transport_conf, w53_patch  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EPORT = free_port() if ETHER else None
SFX = ("5" if W5300 else "V" if "--virtio" in sys.argv else "N") if EPORT else "Q"


def build_system(tools, tmp, sysdir):
    tree = os.path.join(tmp, "src")
    shutil.copytree(os.path.join(ROOT, "scripts"), os.path.join(tree, "scripts"))
    shutil.copytree(os.path.join(ROOT, "turbodos"), os.path.join(tree, "turbodos"))
    gen = os.path.join(tree, "turbodos", "OSSLAVE%s.GEN" % SFX)
    s = open(gen).read()
    s = re.sub(r"^(USRSUP[^\n]*\n)", r"\1T41ECHO\t\t; sample user module ECHO\n", s, flags=re.M)
    open(gen, "w").write(s)
    subprocess.check_call([os.path.join(tree, "scripts", "sysgen.sh"), tools, sysdir, SFX],
                          stdout=subprocess.DEVNULL)
    if W5300:
        w53_patch(os.path.join(sysdir, "OSSLAVE5.SYS"), EPORT)


def main():
    tools = os.path.abspath(sys.argv[1])
    tmp = tempfile.mkdtemp(prefix="tdfsd-gate5-")
    a, sysdir = os.path.join(tmp, "A"), os.path.join(tmp, "sys")
    for d in (a, sysdir):
        os.makedirs(d)
    build_system(tools, tmp, sysdir)
    subprocess.check_call([os.path.join(ROOT, "tests", "build-cmd.sh"), "t41call"], stdout=subprocess.DEVNULL)
    shutil.copy(os.path.join(ROOT, "build", "T41CALL.CMD"), a)
    lport = free_port()
    conf = os.path.join(tmp, "tdfsd.conf")
    with open(conf, "w") as f:
        f.write("listen = 127.0.0.1:%d\nsysdir = %s\nsuffix = %s\ndrive A = %s\n" % (lport, sysdir, SFX, a))
        f.write(transport_conf(EPORT))
    logname = os.path.join(tmp, "tdfsd.log")
    log = open(logname, "w")
    td = subprocess.Popen([os.path.join(ROOT, "tdfsd"), "-c", conf, "-v"], stderr=log)
    time.sleep(0.3)
    failures = []
    procs = [td]

    def check(what, ok, detail=""):
        print("%-44s %s" % (what, "ok" if ok else "FAILED"))
        if not ok:
            failures.append("%s\n%s" % (what, detail))

    def run(con, cmd, expect=None, timeout=30):
        mark = len(con.text)
        t0 = time.time()
        con.type(cmd + "\r")
        con.read_until("}", timeout, mark + len(cmd))
        out = con.text[mark:]
        check("%-32s %5.1fs" % (cmd, time.time() - t0), expect is None or expect in out, out)
        return out

    def nodes():
        log.flush()
        # the last one of each link: CKTW53 says HELLO twice at start-up
        return list(dict(re.findall(r"link (\d+): .* is node 0x([0-9A-F]{4}) \(assigned\)",
                                    open(logname).read())).values())

    try:
        cons = []
        for i in range(2):
            cp = free_port()
            procs.append(subprocess.Popen(slave_qemu_args(cp, lport, EPORT, i)))
            con = Console(cp)
            con.read_until("}", 60)
            cons.append(con)
            t0 = time.time()
            while len(nodes()) < i + 1 and time.time() - t0 < 5:
                time.sleep(0.1)
        n = nodes()
        check("two slaves, two nodes: %s" % " ".join(n), len(n) == 2 and n[0] != n[1], open(logname).read())
        if len(n) == 2:
            for src, dst in ((0, 1), (1, 0)):
                node = int(n[dst], 16)
                want = "ECHO fn 01 AL 41 BX %04X DX %04X REC %04X" % (node, ~node & 0xFFFF, node)
                run(cons[src], "T41CALL %s" % n[dst], want)
            run(cons[0], "T41CALL 0150", "no service at that node")
            run(cons[0], "T41CALL %s" % n[1], "ECHO fn 01")  # still talking afterwards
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
    print("\ngate 5 passed")


if __name__ == "__main__":
    main()
