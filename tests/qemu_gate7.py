"""Gate 7: the console of a slave used from Linux with ATTACH and tdattach.

    python3 tests/qemu_gate7.py TOOLDIR CMDDIR [--ne2k | --virtio | --w53boot]

TOOLDIR is as for scripts/sysgen.sh, CMDDIR holds DIR.CMD and TYPE.CMD. The
script builds the slave system with turbodos/ATTACH.A after USRSUP and
CONAST = 0,(ATTACH), boots one slave and checks scripts/tdattach and the
module itself, function by function.
"""
import importlib.machinery
import importlib.util
import os
import pty
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from qemu_smoke import ETHER, W5300, Console, free_port, slave_qemu_args, transport_conf, w53_patch  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EPORT = free_port() if ETHER else None
SFX = ("5" if W5300 else "V" if "--virtio" in sys.argv else "N") if EPORT else "Q"
TDATTACH = os.path.join(ROOT, "scripts", "tdattach")
LINES = 400     # of LONG.TXT

sys.dont_write_bytecode = True
_ldr = importlib.machinery.SourceFileLoader("tdattach", TDATTACH)
T = importlib.util.module_from_spec(importlib.util.spec_from_loader("tdattach", _ldr))
_ldr.exec_module(T)


def build_system(tools, tmp, sysdir):
    tree = os.path.join(tmp, "src")
    shutil.copytree(os.path.join(ROOT, "scripts"), os.path.join(tree, "scripts"))
    shutil.copytree(os.path.join(ROOT, "turbodos"), os.path.join(tree, "turbodos"))
    gen = os.path.join(tree, "turbodos", "OSSLAVE%s.GEN" % SFX)
    s = open(gen).read()
    s, n = re.subn(r"^(USRSUP[^\n]*\n)", r"\1ATTACH\t\t; remote console\n", s, flags=re.M)
    assert n == 1
    open(gen, "w").write(s)
    with open(gen[:-3] + "PAR", "a") as f:
        f.write("\nCONAST = 0,(ATTACH)\n")
    subprocess.check_call([os.path.join(tree, "scripts", "sysgen.sh"), tools, sysdir, SFX],
                          stdout=subprocess.DEVNULL)
    if W5300:
        w53_patch(os.path.join(sysdir, "OSSLAVE5.SYS"), EPORT)


def main():
    tools, cmds = (os.path.abspath(a) for a in sys.argv[1:3])
    tmp = tempfile.mkdtemp(prefix="tdfsd-gate7-")
    a, sysdir = os.path.join(tmp, "A"), os.path.join(tmp, "sys")
    for d in (a, sysdir):
        os.makedirs(d)
    build_system(tools, tmp, sysdir)
    for c in ("DIR.CMD", "TYPE.CMD"):
        shutil.copy(os.path.join(cmds, c), a)
    subprocess.check_call([os.path.join(ROOT, "tests", "build-cmd.sh"), "delay"], stdout=subprocess.DEVNULL)
    shutil.copy(os.path.join(ROOT, "build", "DELAY.CMD"), a)
    long_text = "".join("line %04d of the long file, forty characters\r\n" % i for i in range(LINES))
    open(os.path.join(a, "LONG.TXT"), "w", newline="").write(long_text + "\x1a")
    lport = free_port()
    conf = os.path.join(tmp, "tdfsd.conf")
    with open(conf, "w") as f:
        f.write("listen = 127.0.0.1:%d\nsysdir = %s\nsuffix = %s\ndrive A = %s\n" % (lport, sysdir, SFX, a))
        f.write(transport_conf(EPORT))
    logname = os.path.join(tmp, "tdfsd.log")
    log = open(logname, "w")
    procs = [subprocess.Popen([os.path.join(ROOT, "tdfsd"), "-c", conf, "-v"], stderr=log)]
    time.sleep(0.3)
    failures = []
    server = "127.0.0.1:%d" % lport

    def check(what, ok, detail=""):
        print("%-60s %s" % (what, "ok" if ok else "FAILED"))
        if not ok:
            failures.append("%s\n%s" % (what, detail))

    def nodes():
        log.flush()
        return re.findall(r"is node 0x([0-9A-F]{4}) \(assigned\)", open(logname).read())

    def tool(*args, **kw):
        return subprocess.run([TDATTACH, "-s", server, node] + list(args), capture_output=True,
                              timeout=90, stdin=subprocess.DEVNULL, **kw)

    def local(con, cmd, want, timeout=30):
        """Type CMD on the machine's own console and wait for WANT."""
        mark = len(con.text)
        con.type(cmd)
        con.read_until(want, timeout, mark)
        return con.text[mark:]

    def drain(con, quiet=0.5):
        """Read what the console has sent; returns where new text starts."""
        while select.select([con.s], [], [], quiet)[0]:
            con.text += con.s.recv(4096).decode("latin-1")
        return len(con.text)

    def session():
        ses = T.Session(T.Link("127.0.0.1", lport), int(node, 16))
        assert ses.on, "the console is not free"
        return ses

    def gather(ses, seconds, until=None):
        out, end = b"", time.time() + seconds
        while time.time() < end and not (until and until in out):
            d = ses.io()[1]
            out += d
            if not d:
                time.sleep(0.01)
        return out

    def finish(ses):
        ses.end()
        ses.link.close()

    try:
        cp = free_port()
        procs.append(subprocess.Popen(slave_qemu_args(cp, lport, EPORT, 0)))
        con = Console(cp)
        con.read_until("}", 60)
        end = time.time() + 5
        while not nodes() and time.time() < end:
            time.sleep(0.1)
        node = nodes()[0]

        # the console without anybody attached
        check("local console works through ATTACH", "LONG" in local(con, "DIR A:\r", "}"))

        # tdattach from the command line
        r = tool("--status")
        check("tdattach --status: free", r.returncode == 0 and b"version 2, free" in r.stdout, repr(r))
        mark = len(con.text)
        r = tool("-c", "DIR A:")
        check("tdattach -c 'DIR A:' shows the directory", r.returncode == 0 and b"LONG" in r.stdout, repr(r))
        time.sleep(0.3)
        con.read_until("}", 5, mark)
        check("the local console shows the same", con.text[mark:].strip() == r.stdout.decode().strip(),
              con.text[mark:] + "\n---\n" + r.stdout.decode())
        r = tool("-c", "TYPE LONG.TXT")
        check("%d lines arrive complete" % LINES, long_text.encode() in r.stdout, repr(r)[-1000:])
        r = subprocess.run([TDATTACH, "-s", server, "0150", "--status"], capture_output=True)
        check("a node nobody has", r.returncode == 1 and b"no machine 0150" in r.stderr, repr(r))

        # two clients
        s1 = session()
        r = tool("-c", "DIR")
        check("a second client is refused and told who is there",
              r.returncode == 1 and b"attached already by %04X" % s1.link.node in r.stderr, repr(r))
        s1.io(ord("X"))
        out = gather(s1, 5, b"X")
        out += local(con, "\x08DIR A:\r", "}").encode()
        check("local typing works while attached, both are heard", b"X" in out and b"LONG" in out, out)
        seen = gather(s1, 15, b"}")     # a frame resent by tdfsd costs 0.5 s
        check("the client sees what is typed locally", b"LONG" in seen, seen)
        p = subprocess.Popen([TDATTACH, "-s", server, node, "-f", "-c", "DIR A:"], stdout=subprocess.PIPE)
        told = ""
        try:
            gather(s1, 10)
        except T.Failure as e:
            told = str(e)
        out = p.communicate(timeout=60)[0]
        check("-f takes the console over", p.returncode == 0 and b"LONG" in out, out)
        check("the first client is told", "ended the session" in told, told)
        s1.link.close()

        # a client that was replaced without noticing
        s1, s2 = session(), None
        s1.call(0)
        s2 = session()
        s1.on = True
        answers = [s1.call(f, 0xFF)[0] for f in (1, 3, 4, 0)]
        check("a replaced client gets nothing and ends nothing", answers == [0xFF, 0, 0xFF, 0xFE]
              and s2.io()[0], ["%02X" % x for x in answers])
        finish(s2)
        s1.link.close()

        # limits of the buffers, attention
        s1 = session()
        for c in b"DELAY\r":
            s1.io(c)
        gather(s1, 0.5)
        full = [s1.call(1, ord("a") + i % 26)[0] for i in range(140)]
        want = bytes(ord("a") + i % 26 for i in range(127))
        check("typed ahead: 127 characters are taken, the rest refused", full == [0] * 127 + [1] * 13, full)
        out = gather(s1, 10, want)
        check("the program goes on and gets those", want in out, out)
        gather(s1, 0.5)
        s1.io(0x18)
        gather(s1, 0.5)
        for c in b"TYPE LONG.TXT\r":
            s1.io(c)
        first = gather(s1, 10, b"line 0003")
        check("attention is taken", s1.attention(None))
        time.sleep(0.5)
        gather(s1, 0.5)
        still = gather(s1, 1)
        check("attention stops the output", b"line" not in still, still)
        s1.io(3)
        out = gather(s1, 10, b"}")
        check("Ctrl-C aborts the program", out.rstrip().endswith(b"}") and b"line %04d" % (LINES - 1) not in first + out, out)

        # locking the local console
        mark = drain(con)
        s1.lock()
        for c in b"DIR A:\r":
            s1.io(c)
        out = gather(s1, 10, b"}")
        con.type("ignored")
        check("a locked local console shows nothing", b"LONG" in out and drain(con) == mark, con.text[mark:])
        finish(s1)
        con.read_until("ignored", 5, mark)
        check("the detach unlocks it", True)
        local(con, "\x18DIR A:\r", "}")

        # a client that dies in the middle of a long output
        s1 = session()
        for c in b"TYPE LONG.TXT\r":
            s1.io(c)
        gather(s1, 10, b"line 0003")
        mark, t0 = len(con.text), time.time()
        s1.link.sock.close()
        con.read_until("line %04d" % (LINES - 1), 40, mark)
        t = time.time() - t0
        check("a dead client is detached after %.1f s, the program goes on" % t, 8 < t < 25)
        con.read_until("}", 10, con.text.rindex("line %04d" % (LINES - 1)))
        s1 = session()
        check("the console is free again", s1.on)
        finish(s1)

        # a client that was stopped for longer than the timeout
        s1 = session()
        time.sleep(11)
        free = b"free" in tool("--status").stdout
        s1.io(0x18)
        check("a client that was stopped is detached, and goes on later", free and s1.on)
        finish(s1)

        # a client that detaches while the program waits for it
        s1 = session()
        for c in b"TYPE LONG.TXT\r":
            s1.io(c)
        gather(s1, 10, b"line 0003")
        time.sleep(1)
        mark, t0 = len(con.text), time.time()
        finish(s1)
        con.read_until("line %04d" % (LINES - 1), 40, mark)
        check("a detach frees a waiting program at once (%.1f s)" % (time.time() - t0), time.time() - t0 < 9)
        con.read_until("}", 10, con.text.rindex("line %04d" % (LINES - 1)))

        # the calls ATTACH.PAS makes
        k = T.Link("127.0.0.1", lport)
        n, name = int(node, 16), b"ATTACH\0\0"
        base = k.tfunc(n, 41, 0, 0, name)[0]
        al, rec = k.tfunc(n, 41, base, 0xFF, name)
        check("ATTACH.PAS: attach", al == 0xFB and rec[:8] == name, "%02X %r" % (al, rec))
        check("ATTACH.PAS: busy", k.tfunc(n, 41, base, 0xFF, name)[0] == 0xFE)
        out = b""
        for c in b"DIR A:\r" + b"\xff" * 100:
            al, rec = k.tfunc(n, 41, base + 1, c, rec)
            out += rec[1:1 + rec[0]]
            time.sleep(0.01)
        check("ATTACH.PAS: input and output", b"LONG" in out, out)
        mark = len(con.text)
        for c in b"to you":
            k.tfunc(n, 41, base + 2, c, rec)
        con.read_until("to you", 5, mark)
        check("ATTACH.PAS: text for the local console", True)
        check("ATTACH.PAS: detach", k.tfunc(n, 41, base, 0, rec)[0] == 0xFF)
        check("lock and attention need a session",
              (k.tfunc(n, 41, base + 3, 0xFF, rec)[0], k.tfunc(n, 41, base + 4, 0, rec)[0]) == (0, 0xFF))
        k.tfunc(n, 0)
        k.close()

        # tdattach on a terminal
        pid, fd = pty.fork()
        if pid == 0:
            os.execv(TDATTACH, [TDATTACH, "-s", server, node])
        term = b""

        def term_until(want, timeout=20):
            nonlocal term
            end = time.time() + timeout
            while want not in term and time.time() < end:
                if select.select([fd], [], [], 0.1)[0]:
                    try:
                        term += os.read(fd, 4096)
                    except OSError:
                        break
            return want in term

        ok = term_until(b"to detach.")
        os.write(fd, b"DIR A:\r")
        ok = ok and term_until(b"LONG") and term_until(b"}")
        os.write(fd, b"\x1d?")
        ok = ok and term_until(b"d detach")
        check("tdattach on a terminal: command and help", ok, term)
        os.write(fd, b"\x1dd")
        term_until(b"nothing", 2)
        check("Ctrl-] d ends it", os.waitpid(pid, 0)[1] == 0, term)
        check("and leaves the console free", b"free" in tool("--status").stdout)

        p = subprocess.Popen([TDATTACH, "-s", server, node, "-c", "TYPE LONG.TXT"], stdout=subprocess.DEVNULL,
                             stderr=subprocess.PIPE)
        time.sleep(1)
        p.send_signal(signal.SIGTERM)
        err = p.communicate(timeout=20)[1]
        check("a stopped tdattach detaches", p.returncode == 1 and b"stopped by signal" in err
              and b"free" in tool("--status").stdout, err)
        drain(con, 2)
        check("the machine still works", "LONG" in local(con, "DIR A:\r", "}"))
    except (AssertionError, T.Failure, subprocess.TimeoutExpired) as e:
        failures.append("%s: %s" % (type(e).__name__, e))
    finally:
        for p in reversed(procs):
            p.terminate()
            p.wait()
        log.close()
    if failures:
        print("\nFAILURES (logs in %s):" % tmp)
        for f in failures:
            print("-", f if len(f) < 2000 else f[:1000] + "\n  ...\n" + f[-1000:])
        sys.exit(1)
    shutil.rmtree(tmp)
    print("\ngate 7 passed")


if __name__ == "__main__":
    main()
