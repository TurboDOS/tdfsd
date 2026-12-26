"""Phase 6 gate: the boot id in the driver's HELLO.

    python3 tests/qemu_gate6.py CMDDIR [--ne2k | --eboot | --virtio | --vboot]

tdfsd tells a restarted slave from one that was only out of reach by the boot
id, so the id must be a random one of four bytes and must stay the same while
TurboDOS runs. The script boots a slave, looks at its id, stops tdfsd for long
enough that the driver takes it for lost and says HELLO again, and checks that
tdfsd keeps the slave's sessions. CMDDIR holds DIR.CMD.
"""
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from qemu_smoke import Console, ROOT, free_port, slave_qemu_args, system_file, transport_conf  # noqa: E402


def main():
    ether = any(a in sys.argv for a in ("--ne2k", "--eboot", "--virtio", "--vboot"))
    eport = free_port() if ether else None
    tmp = tempfile.mkdtemp(prefix="tdfsd-gate6-")
    a, sysdir = os.path.join(tmp, "A"), os.path.join(tmp, "sys")
    os.makedirs(a)
    os.makedirs(sysdir)
    shutil.copy(next(os.path.join(sys.argv[1], f) for f in os.listdir(sys.argv[1]) if f.upper() == "DIR.CMD"), a)
    shutil.copy(system_file(eport), sysdir)
    lport, cport = free_port(), free_port()
    conf, logpath = os.path.join(tmp, "tdfsd.conf"), os.path.join(tmp, "tdfsd.log")
    with open(conf, "w") as f:
        f.write("listen = 127.0.0.1:%d\nsysdir = %s\ndrive A = %s\n%s" % (lport, sysdir, a, transport_conf(eport)))
    log = open(logpath, "w")
    procs = [subprocess.Popen([os.path.join(ROOT, "tdfsd"), "-c", conf, "-vv"], stderr=log)]
    time.sleep(0.3)
    failures = []

    def check(what, ok, detail=""):
        print("%-60s %s" % (what, "ok" if ok else "FAILED " + detail))
        if not ok:
            failures.append(what)

    def logtext():
        with open(logpath) as f:
            return f.read()

    try:
        procs.append(subprocess.Popen(slave_qemu_args(cport, lport, eport)))
        con = Console(cport)
        con.read_until("}", 60)
        time.sleep(1)
        before = logtext()
        boot = int(re.findall(r"boot id ([0-9A-F]{8})", before)[-1], 16)  # the last: the loader has its own
        # those two came from CRASHN once, which is zero
        check("boot id %08X is random in its middle bytes" % boot, boot & 0xFFFF00)
        procs[0].send_signal(signal.SIGSTOP)
        time.sleep(7)
        procs[0].send_signal(signal.SIGCONT)
        time.sleep(4)
        new = logtext()[len(before):]
        check("no restart seen after a pause of tdfsd", "restarted" not in new and "sessions dropped" not in new,
              "\n" + new)
        mark = len(con.text)
        con.type("DIR A:\r")
        con.read_until("}", 30, mark)
        check("DIR works after it", "DIR" in con.text[mark + 7:], con.text[mark:])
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
    print("\nphase 6 gate passed")


if __name__ == "__main__":
    main()
