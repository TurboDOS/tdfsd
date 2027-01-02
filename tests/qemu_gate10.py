"""Long names gate: programs of the 8086 slave with files that have long names.

    python3 tests/qemu_gate10.py CMDDIR [--ne2k | --eboot | --virtio | --vboot]

B: has ` long` in tdfsd.conf, C: is the same directory without it.  DIR, TYPE,
COPY, RENAME, DELETE and CD use the short names of B:, and the host must keep
the long ones, also when a program saves a file by replacing it.
"""
import glob
import os
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from qemu_smoke import ETHER, Console, free_port, slave_qemu_args, system_file, transport_conf  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LONG, SHORT = "This is a really long filename.txt", "TH~71T37.TXT"


def main():
    eport = free_port() if ETHER else None
    tmp = tempfile.mkdtemp(prefix="tdfsd-gate10-")
    a, b, sysdir = (os.path.join(tmp, d) for d in ("A", "B", "sys"))
    for d in (a, sysdir, os.path.join(b, "Letters to the bank")):
        os.makedirs(d)
    for f in glob.glob(os.path.join(sys.argv[1], "*.CMD")):
        shutil.copy(f, a)
    shutil.copy(system_file(eport), sysdir)

    def write(name, text):
        with open(os.path.join(b, name), "w") as f:
            f.write(text + "\r\n")

    def read(name):
        with open(os.path.join(b, name)) as f:
            return f.read().split("\x1a")[0].strip()

    def files():
        return sorted(os.listdir(b))

    write(LONG, "the long one")
    write("Letters to the bank/" + LONG, "dear bank")
    write("PLAIN.TXT", "the plain one")
    lport, cport = free_port(), free_port()
    conf = os.path.join(tmp, "tdfsd.conf")
    with open(conf, "w") as f:
        f.write("listen = 127.0.0.1:%d\nsysdir = %s\ndrive A = %s\ndrive B = %s long\ndrive C = %s\n" % (lport, sysdir, a, b, b))
        f.write(transport_conf(eport))
    log = open(os.path.join(tmp, "tdfsd.log"), "w")
    td = subprocess.Popen([os.path.join(ROOT, "tdfsd"), "-c", conf, "-v"], stderr=log)
    time.sleep(0.3)
    qemu = subprocess.Popen(slave_qemu_args(cport, lport, eport))
    failures = []

    def check(what, ok):
        print("%-50s %s" % (what, "ok" if ok else "FAILED"))
        if not ok:
            failures.append(what)

    def run(cmd, expect, there=True):
        mark = len(con.text)
        con.type(cmd + "\r")
        con.read_until("}", 60, mark + len(cmd))
        out = con.text[mark:]
        check(cmd, (expect in out) == there)
        if failures:
            print(out)

    try:
        con = Console(cport)
        con.read_until("}", 60)
        run("DIR B:", "TH~71T37")
        run("DIR C:", "TH~71T37", False)
        run("DIR C:", "PLAIN")
        run("TYPE B:" + SHORT, "the long one")
        run("TYPE C:" + SHORT, "the long one", False)
        run("COPY B:PLAIN.TXT B:NEW.$$$ ;N", "copied")
        run("RENAME B:%s B:TH~71T37.BAK" % SHORT, "renamed")
        run("RENAME B:NEW.$$$ B:" + SHORT, "renamed")
        check("saved with its long name", read(LONG) == "the plain one" and read("TH~71T37.BAK") == "the long one")
        run("DELETE B:%s ;N" % SHORT, "deleted")
        check("the long one is gone", LONG not in files())
        run("COPY B:TH~71T37.BAK B:%s ;N" % SHORT, "copied")
        check("a new one with the name", read(LONG) == "the long one")
        from_list = [w.rstrip(".") for w in con.text.split() if w.startswith("LE~")]
        check("the directory is in DIR", bool(from_list))
        if from_list:
            run("CD B:" + from_list[0], "ot found", False)
            run("TYPE B:" + SHORT, "dear bank")
            run("CD B:", from_list[0])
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
    print("long names gate passed")
    shutil.rmtree(tmp)


if __name__ == "__main__":
    main()
