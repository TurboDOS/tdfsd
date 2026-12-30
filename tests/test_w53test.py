"""W53TEST.CMD on the W5300 model, and CKTW53 with a missing or failing card.

    QEMU=.../qemu-system-i386 python3 tests/test_w53test.py CMDDIR

QEMU is the build of tests/qemu-w5300. A serial TurboDOS slave (OSSLAVEQ) runs
W53TEST against a card that works, one that loses bytes (slip), and none;
then OSSLAVE5 is started without a card. CMDDIR holds DIR.CMD.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from qemu_smoke import QEMU, ROOT, Console, free_port, free_udp_port  # noqa: E402

PATCH = os.path.join(ROOT, "scripts", "patch-w53.py")
failures = []


def check(what, ok, detail=""):
    print("%-58s %s" % (what, "ok" if ok else "FAILED\n" + detail), flush=True)
    if not ok:
        failures.append(what)


class Lab:
    """tdfsd, and one slave whose COM2 is its link; card = -device options."""
    def __init__(self, suffix, card, cmddir):
        self.tmp = tempfile.mkdtemp(prefix="tdfsd-w53test-")
        a = os.path.join(self.tmp, "A")
        os.makedirs(a)
        shutil.copy(os.path.join(cmddir, "DIR.CMD"), a)
        shutil.copy(os.path.join(ROOT, "build", "W53TEST.CMD"), a)
        shutil.copy(os.path.join(ROOT, "build", "OSSLAVE%s.SYS" % suffix), self.tmp)
        self.eport, lport, cport = free_udp_port(), free_port(), free_port()
        subprocess.check_call([sys.executable, PATCH, os.path.join(a, "W53TEST.CMD"), "server=127.0.0.1",
                               "sport=%d" % self.eport, "port=%d" % free_udp_port()], stdout=subprocess.DEVNULL)
        conf = os.path.join(self.tmp, "tdfsd.conf")
        with open(conf, "w") as f:
            f.write("listen = 127.0.0.1:%d\nsysdir = %s\nsuffix = %s\ndrive A = %s\nether = udp:127.0.0.1:%d\n"
                    % (lport, self.tmp, suffix, a, self.eport))
        self.log = open(os.path.join(self.tmp, "tdfsd.log"), "w")
        self.procs = [subprocess.Popen([os.path.join(ROOT, "tdfsd"), "-c", conf, "-v"], stderr=self.log)]
        time.sleep(0.3)
        img = "tdosboot.img" if suffix == "Q" else "tdosboot%s.img" % suffix
        self.procs.append(subprocess.Popen(
            [QEMU, "-machine", "isapc", "-cpu", "486", "-m", "4", "-display", "none", "-monitor", "none",
             "-drive", "file=%s,format=raw,if=floppy,snapshot=on" % os.path.join(ROOT, "build", img), "-boot", "a",
             "-serial", "tcp:127.0.0.1:%d,server=on,wait=off" % cport,
             "-chardev", "socket,id=tdfs,host=127.0.0.1,port=%d,reconnect=1,nodelay=on" % lport,
             "-serial", "chardev:tdfs", "-nic", "none"] + card, stderr=self.log))
        self.con = Console(cport)

    def run(self, cmd, timeout=60):
        mark = len(self.con.text)
        self.con.type(cmd + "\r")
        self.con.read_until("}", timeout, mark + len(cmd))
        return self.con.text[mark:]

    def close(self):
        for p in reversed(self.procs):
            p.terminate()
            p.wait()
        self.log.close()
        shutil.rmtree(self.tmp)


def main():
    cmds = sys.argv[1]
    card = ["-device", "w5300_isa,iobase=0x340"]
    lab = Lab("Q", card, cmds)
    lab.con.read_until("}", 30)
    out = lab.run("W53TEST 340")
    check("a good card, no w53echo.py", "3. tdfsd answers" in out and "4. Not done" in out, out)
    echo = subprocess.Popen([sys.executable, os.path.join(ROOT, "tests", "w53echo.py")], stdout=subprocess.DEVNULL)
    time.sleep(0.5)
    out = lab.run("W53TEST 340")
    check("a good card", "lost 0, wrong 0" in out and "The card is good." in out, out)
    out = lab.run("W53TEST")
    check("no card at that address", "no card at this address" in out and "W53TEST failed" in out, out)
    lab.close()

    lab = Lab("Q", ["-device", "w5300_isa,iobase=0x300,slip=1000000"], cmds)
    lab.con.read_until("}", 30)
    out = lab.run("W53TEST")
    check("a card that loses bytes after FF", "Data was damaged" in out, out)
    lab.close()
    echo.terminate()
    echo.wait()

    lab = Lab("5", [], cmds)            # CKTW53 without its card
    lab.con.read_until("Lodden Services", 30)
    mark = len(lab.con.text)
    lab.con.read_until("}", 30, mark)
    lab.close()
    check("CKTW53 without a card: the prompt still comes", True)
    if failures:
        sys.exit("\nFAILED: " + ", ".join(failures))
    print("\nW53TEST test passed")


if __name__ == "__main__":
    main()
