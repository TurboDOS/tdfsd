"""End-to-end smoke test: boot the TurboDOS slave in QEMU from tdfsd.

    python3 tests/qemu_smoke.py BOOT.IMG SYSDIR [--restart]

Starts tdfsd and QEMU (COM1 console on a TCP socket, COM2 link to tdfsd),
waits for the TurboDOS prompt, types DIR A:, and checks that the request to
load DIR.CMD reached tdfsd (phase 1 tdfsd answers "not found"). With --restart it also kills and restarts tdfsd and checks
that TurboDOS notices and carries on.
"""
import atexit
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


ETHER = any(a in sys.argv for a in ("--ne2k", "--eboot", "--virtio", "--vboot", "--w5300", "--w53boot"))
VBOOT = "--vboot" in sys.argv  # virtio-net for the boot as well (BOOTVE)
EBOOT = "--eboot" in sys.argv or VBOOT
VIRTIO = "--virtio" in sys.argv or VBOOT
W53BOOT = "--w53boot" in sys.argv  # the W5300 card for the boot as well (BOOTW53)
W5300 = "--w5300" in sys.argv or W53BOOT
QEMU = os.environ.get("QEMU", "qemu-system-i386")  # --w5300 needs the one of tests/qemu-w5300
W53PROPS = os.environ.get("W53PROPS", "")  # faults for the card model, as ",loss=50"
if W53BOOT:
    EBOOT = True


def w53_file(name, eport, index=0):
    """A copy of build/NAME for slave INDEX that finds tdfsd at 127.0.0.1:EPORT."""
    tmp = tempfile.mkdtemp(prefix="tdfsd-w53-")
    atexit.register(shutil.rmtree, tmp, True)
    return w53_patch(shutil.copy(os.path.join(ROOT, "build", name), tmp), eport, index)


def w53_patch(path, eport, index=0):
    subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "patch-w53.py"), path,
                    "server=127.0.0.1", "sport=%d" % eport, "port=%d" % free_udp_port(),
                    "ip=192.168.0.%d" % (53 + index), "mac=02:00:54:44:53:%02X" % (index + 1)],
                   check=True, stdout=subprocess.DEVNULL)
    return path


def free_udp_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def slave_qemu_args(cport, lport, eport=None, index=0, snapshot=True):
    """QEMU command line for a slave: console on COM1 (TCP server CPORT),
    link on COM2 (tdfsd at LPORT). With EPORT the slave boots the N system
    and then talks to tdfsd over an NE2000 whose frames go to tdfsd's
    "ether = udp:127.0.0.1:EPORT" (QEMU -netdev dgram). INDEX makes the
    MAC address unique when several slaves run.  With --eboot on the
    command line the slave also boots over the NE2000 (BOOTNE) and has no
    serial link at all; --vboot does the same over virtio-net (BOOTVE).
    --w5300 and --w53boot (BOOTW53) use the S-100 Ethernet card, of which
    tests/qemu-w5300 adds a model to QEMU."""
    eboot = EBOOT and eport
    virtio = VIRTIO and eport
    img = os.path.join(ROOT, "build", "tdosbootW.img" if virtio and eboot else "tdosbootV.img" if virtio else "tdosbootE.img" if eboot else
                       "tdosbootN.img" if eport else "tdosboot.img")
    if W5300 and eport:
        img = w53_file("tdosbootW53.img", eport, index) if eboot else os.path.join(ROOT, "build", "tdosboot5.img")
    args = [QEMU, "-machine", "pc" if virtio else "isapc", "-cpu", "486", "-m", "4", "-display", "none",
            "-drive", "file=%s,format=raw,if=floppy%s" % (img, ",snapshot=on" if snapshot else ""),
            "-boot", "a", "-monitor", "none",
            "-serial", "tcp:127.0.0.1:%d,server=on,wait=off" % cport]
    if not eboot:
        args += ["-chardev", "socket,id=tdfs,host=127.0.0.1,port=%d,reconnect=1,nodelay=on" % lport,
                 "-serial", "chardev:tdfs"]
    if eport and W5300:
        args += ["-nic", "none", "-device", "w5300_isa,iobase=0x300" + W53PROPS]
    elif eport:
        args += ["-netdev", "dgram,id=n0,local.type=inet,local.host=127.0.0.1,local.port=%d,"
                 "remote.type=inet,remote.host=127.0.0.1,remote.port=%d" % (free_port(), eport),
                 "-device", ("virtio-net-pci,netdev=n0,disable-modern=on,mac=52:54:00:00:02:%02x" if virtio else
                             "ne2k_isa,netdev=n0,iobase=0x300,irq=9,mac=52:54:00:00:01:%02x") % (index + 1)]
    return args


def transport_conf(eport):
    """tdfsd config lines for the transport chosen by slave_qemu_args."""
    if not eport:
        return ""
    return "suffix = %s\nether = udp:127.0.0.1:%d\n" % ("5" if W5300 else "V" if VIRTIO else "N", eport)


def system_file(eport):
    if W5300 and eport:
        return w53_file("OSSLAVE5.SYS", eport)
    return os.path.join(ROOT, "build", ("OSSLAVEV.SYS" if VIRTIO else "OSSLAVEN.SYS") if eport else "OSSLAVEQ.SYS")


class Console:
    def __init__(self, port):
        for _ in range(100):
            try:
                self.s = socket.create_connection(("127.0.0.1", port), timeout=1)
                break
            except OSError:
                time.sleep(0.1)
        self.text = ""

    def read_until(self, want, timeout, start=0):
        end = time.time() + timeout
        while want not in self.text[start:]:
            left = end - time.time()
            if left <= 0:
                raise AssertionError("timed out waiting for %r; console so far:\n%s" % (want, self.text))
            self.s.settimeout(left)
            try:
                d = self.s.recv(4096)
            except socket.timeout:
                continue
            if not d:
                raise AssertionError("console closed")
            self.text += d.decode("latin-1")
        return self.text

    def type(self, line):
        for ch in line:
            self.s.sendall(ch.encode())
            time.sleep(0.02)


def start_tdfsd(port, sysdir, log):
    return subprocess.Popen([os.path.join(ROOT, "tdfsd"), "-l", "127.0.0.1:%d" % port, "-s", sysdir,
                             "-c", "/dev/null", "-vv"], stderr=log)


def main():
    img, sysdir = sys.argv[1], sys.argv[2]
    restart = "--restart" in sys.argv
    lport, cport = free_port(), free_port()
    logpath = os.path.join(os.path.dirname(os.path.abspath(img)), "tdfsd-smoke.log")
    log = open(logpath, "w")
    tdfsd = start_tdfsd(lport, sysdir, log)
    time.sleep(0.3)
    qemu = subprocess.Popen([
        "qemu-system-i386", "-machine", "isapc", "-cpu", "486", "-m", "4", "-display", "none",
        "-drive", "file=%s,format=raw,if=floppy" % img, "-boot", "a", "-monitor", "none",
        "-serial", "tcp:127.0.0.1:%d,server=on,wait=off" % cport,
        "-chardev", "socket,id=tdfs,host=127.0.0.1,port=%d,reconnect=1,nodelay=on" % lport,
        "-serial", "chardev:tdfs"])
    ok = False
    try:
        con = Console(cport)
        t0 = time.time()
        con.read_until("}", 60)
        print("booted to the prompt in %.1f s" % (time.time() - t0))
        mark = len(con.text)
        con.type("DIR A:\r")
        con.read_until("}", 30, mark)
        time.sleep(0.5)
        log.flush()
        if "open file A:DIR     .CMD" not in open(logpath).read():
            raise AssertionError("tdfsd never saw the request to load DIR.CMD")
        print("loading DIR.CMD from A: reached tdfsd")
        if restart:
            tdfsd.terminate()
            tdfsd.wait()
            time.sleep(1)
            tdfsd = start_tdfsd(lport, sysdir, log)
            time.sleep(4)  # QEMU reconnects within a second; HELLO follows
            mark = len(con.text)
            con.type("TYPE X\r")
            con.read_until("}", 30, mark)
            time.sleep(0.5)
            log.flush()
            after = open(logpath).read().rsplit("connection from", 1)[-1]
            if "open file A:TYPE    .CMD" not in after:
                raise AssertionError("no request reached the restarted tdfsd")
            print("tdfsd restart survived; console after restart:", repr(con.text[mark:]))
        ok = True
    finally:
        qemu.terminate()
        qemu.wait()
        tdfsd.terminate()
        tdfsd.wait()
        log.close()
        try:
            print("---- console ----")
            print(con.text)
        except NameError:
            pass
        print("---- tdfsd log:", logpath)
        print(open(logpath).read())
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
