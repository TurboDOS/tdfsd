"""Gate 9: the drives, user areas and search drive of a session (DRVTBL).

    python3 tests/qemu_gate9.py TOOLDIR CMDDIR

Builds turbodos/OSMAST5 with the serial link, the RAM disk tests/DSKRAM.A as
drive A: and the module DRVTBL of TurboDOS86, and boots it. Nobody is logged on
at the start: build/DRVTST.CMD does what LOGON would do. TOOLDIR is as for
scripts/sysgen.sh, CMDDIR holds DIR.CMD, TYPE.CMD and DO.CMD, and MOUNT.CMD of
TurboDOS86 cmds/ (without it, no checks of MOUNT and the heading of DIR). Needs
nasm.
"""
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time

TOOLS, CMDS = sys.argv[1:3]
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from qemu_smoke import ROOT, Console, free_port, slave_qemu_args  # noqa: E402

failures = []
MOUNT = os.path.exists(os.path.join(CMDS, "MOUNT.CMD"))


def check(what, ok, detail=""):
    print("%-58s %s" % (what, "ok" if ok else "FAILED\n" + detail), flush=True)
    if not ok:
        failures.append(what)


def build(tmp, sysdir):
    tree = os.path.join(tmp, "src")
    for d in ("scripts", "turbodos"):
        shutil.copytree(os.path.join(ROOT, d), os.path.join(tree, d))
    t = os.path.join(tree, "turbodos")
    shutil.copy(os.path.join(ROOT, "tests", "DSKRAM.A"), t)
    with open(os.path.join(t, "OSMAST5.GEN")) as f:
        gen = f.read()
    for old, new in (("\nCKTW53", "\nCKTSER"), (";DSKXXX", "DSKRAM")):
        assert gen.count(old) == 1, old
        gen = gen.replace(old, new)
    with open(os.path.join(t, "OSMAST5.GEN"), "w") as f:
        f.write(gen)
    with open(os.path.join(t, "OSMAST5.PAR")) as f:
        par = [s for s in f.read().split("\n") if not s.startswith(("W5", "PEER"))]
    with open(os.path.join(t, "OSMAST5.PAR"), "w") as f:
        f.write("\n".join(par).replace("DSKAST = 0xFF,(0x0000)", "MEMTBL = 1,(0x0050),(0x8FB0)\nDSKAST = 0,(DSKDRA)")
                .replace("AUTUSR = 0x80", "AUTUSR = 0xFF"))
    subprocess.run([os.path.join(tree, "scripts", "sysgen.sh"), os.path.abspath(TOOLS), tmp],
                   env=dict(os.environ, OSNAME="OSMAST5"), check=True, stdout=subprocess.DEVNULL)
    shutil.copy(os.path.join(tmp, "OSMAST5.SYS"), os.path.join(sysdir, "OSSLAVEQ.SYS"))


def main():
    tmp = tempfile.mkdtemp(prefix="tdfsd-gate9-")
    a, b, sysdir = (os.path.join(tmp, d) for d in ("A", "B", "sys"))
    for d in (b, sysdir):
        os.makedirs(d)
    build(tmp, sysdir)
    subprocess.run([os.path.join(ROOT, "tests", "build-cmd.sh"), "drvtst"], check=True, stdout=subprocess.DEVNULL)
    for user in ("", "3", "5", "31"):
        os.makedirs(os.path.join(a, user), exist_ok=True)
        for f in ["DIR.CMD", "TYPE.CMD", "DO.CMD"] + ["MOUNT.CMD"] * MOUNT:
            shutil.copy(os.path.join(CMDS, f), os.path.join(a, user))
        shutil.copy(os.path.join(ROOT, "build", "DRVTST.CMD"), os.path.join(a, user))
    for name, text in ((a + "/3/USER3.TXT", "user 3"), (b + "/B.TXT", "this is B"),
                       (a + "/OUT.DO", "DO F:IN"), (b + "/IN.DO", "DRVTST 0 1 F FF,0 1 0 FF")):
        with open(name, "w", newline="") as f:
            f.write(text + "\r\n\x1a")
    lport, cport, mport = free_port(), free_port(), free_port()
    conf = os.path.join(tmp, "tdfsd.conf")
    with open(conf, "w") as f:
        f.write("listen = 127.0.0.1:%d\nsysdir = %s\ndrive A = %s\ndrive B = %s\n" % (lport, sysdir, a, b))
    log = open(os.path.join(tmp, "tdfsd.log"), "w")
    procs = [subprocess.Popen([os.path.join(ROOT, "tdfsd"), "-c", conf, "-v"], stderr=log)]
    time.sleep(0.3)
    args = slave_qemu_args(cport, lport)
    args[args.index("-monitor") + 1] = "tcp:127.0.0.1:%d,server=on,wait=off" % mport
    procs.append(subprocess.Popen(args, stderr=log))
    con = Console(cport)

    def run(cmd, until="}"):
        mark = len(con.text)
        con.type(cmd + "\r")
        con.read_until(until, 30, mark + len(cmd))
        return con.text[mark:]

    def tst(what, steps, *want):
        out = run("DRVTST " + steps)
        check(what, "=" + " =".join(want) in " ".join(out.split()), out)
        return out

    def missing(what, drive):
        out = run("TYPE %s:X" % drive, "Abort)")
        check(what, "Not ready error" in out, out)
        time.sleep(0.5)         # keys are dropped until it waits for the answer
        run("A")

    def on_disk():
        """How much of KEPT.DAT is on the RAM disk itself, not in the buffers."""
        ram = os.path.join(tmp, "ram")
        with socket.create_connection(("127.0.0.1", mport)) as m:
            m.sendall(b'pmemsave 0x90000 0x10000 "%s"\n' % ram.encode())
            time.sleep(1)
        with open(ram, "rb") as f:
            return f.read().count(b"W" * 128) * 128

    try:
        con.read_until("}", 60)
        run("E:")
        tst("log-on without limits", "P", "00")
        out = tst("read the drives", "0 0", "00 00")
        drives = out.split("=00 ")[1].split("\n")[0].split()
        check("16 of them, E: and F: on tdfsd", len(drives) == 16 and drives[4:6] == ["800101", "810101"], out)
        tst("G: becomes B: of tdfsd", "0 1 12 81 01 01", "00")
        out = run("TYPE G:B.TXT")
        check("and works", "this is B" in out, out)
        for wrong in ("0 80", "0 01", "12 05", "12 90"):
            tst("refused: %s" % wrong, "0 1 " + wrong, "03")
        tst("refused: a local drive offline for the machine", "0 4 0 FF", "03")
        tst("the machine has no G:", "0 3", "00 " + " ".join(drives[:7]))
        tst("the machine gets H:, the session not", "0 4 15 81 01 01,0 0", "00", "00 " + " ".join(drives[:6]))
        tst("the session gets H: too", "0 2,0 0", "00", "00 " + " ".join(drives[:7]) + " 810101")
        tst("the machine as at the start", "0 5,0 2,0 0", "00", "00", "00 " + " ".join(drives))

        for cmd, want in (
                ("DIR E:", "Directory of E:/          TDFSD  remote 0101 A:"), ("DIR A:", "Directory of A:           CP/M   local"),
                ("MOUNT G: AS B: ON 0101", "G: remote 0101 B:, TDFSD, "), ("TYPE G:B.TXT", "this is B"),
                ("DIR G:", "B       .TXT    2K"), ("MOUNT DISPLAY", "G: remote 0101 B:"), ("MOUNT G: OFFLINE", "G: offline"),
                ("DIR G:", "Invalid drive"), ("MOUNT A: AS A: ON B1", "That is a local drive"),
                ("MOUNT G: AS P: ON 0101", "that drive is not ready"), ("DIR G:", "Network error"),
                ("MOUNT G: AS B: ON 01", "Invalid node"), ("MOUNT K: AS B: ON 0101 ;M", "K: remote 0101 B:"),
                ("MOUNT DISPLAY", "K: offline"), ("MOUNT RESTORE", "the machine's"), ("MOUNT DISPLAY", "K: remote 0101 B:"),
                ("MOUNT RESTORE ;M", "at the start"), ("MOUNT RESTORE", "the machine's")) if MOUNT else ():
            out = run(cmd)
            check(cmd, want in out, out)
        if not MOUNT:
            print("no MOUNT.CMD in %s: MOUNT and the heading of DIR are not checked" % CMDS)

        out = run("DO OUT", "=04 =00 ")
        time.sleep(2)
        con.read_until("}", 30, len(con.text) - 4)
        check("a do-file keeps its drive, another one goes", True, out)
        missing("that one is offline", "A")
        tst("and back", "0 2", "00")

        tst("search drive: none", "2 1 0 00,2 0", "00", "00 00")
        tst("search drive: refused", "2 1 0 11", "03")
        tst("search drive: E:", "2 1 0 05,2 0", "00", "00 05")
        run("F:")
        out = run("DRVTST 2 0")
        check("a program from the search drive", "=00 05" in out, out)
        run("E:")

        tst("a local drive offline right after a file is written", "W,0 1 0 FF", "00", "00")
        for _ in range(3):
            run("DIR F:")
        end = time.time() + 30
        while (kept := on_disk()) != 640 and time.time() < end:
            time.sleep(1)
        check("the buffers are still written to it", kept == 640, "%d bytes" % kept)
        missing("the session has no A:", "A")

        tst("log-off, and nothing more from that program", "O,0 1 C FF,0 2", "00", "01", "01")
        run("E:")
        tst("the drives of the machine after it", "0 0", "00 " + " ".join(drives))
        tst("LOGON limits a user, who can not change it",
            "0 1 F FF,1 1 3 03,2 1 0 05,N,0 1 F 81,0 2,1 1 0 00,2 1 0 01,0 4,0 5", *["00"] * 4, *["01"] * 6)
        missing("the user has no F:", "F")
        tst("the user areas: the own one and 3", "1 0", "00 03 05")
        if MOUNT:
            out = run("MOUNT RESTORE")
            check("MOUNT is for privileged users", "Only a privileged user" in out, out)
        for area, prompt in (("0", "5E}"), ("7", "5E}"), ("3", "3E}")):
            out = run(area + ":")
            check("%s: gives %s" % (area, prompt), prompt in out, out)
        out = run("TYPE USER3.TXT")
        check("files of user 3", "user 3" in out, out)
        out = run("5:")
        check("and back", "5E}" in out, out)
        tst("log-off", "O", "00")
        run("E:")
        tst("everything is back", "P,0 0,1 0", "00", "00 " + " ".join(drives))
        tst("log-off with a print job on a drive of the session", "0 1 12 81 01 01,L 6,O", "00", "00")
        jobs = [os.path.join(b, f) for f in os.listdir(b) if f.upper().startswith("-PRINT-")]
        check("the job has ended there", len(jobs) == 1 and open(jobs[0], "rb").read(3) == b"JOB", str(jobs))
    except AssertionError as e:
        check("no timeout", False, str(e))
    finally:
        for p in reversed(procs):
            p.terminate()
            p.wait()
        log.close()
    if failures:
        sys.exit("\nFAILED (logs in %s): %s" % (tmp, ", ".join(failures)))
    shutil.rmtree(tmp)
    print("\ngate 9 passed")


if __name__ == "__main__":
    main()
