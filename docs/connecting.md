# Connecting a TurboDOS slave to tdfsd

A slave can reach tdfsd in four ways: a serial link, an NE2000 Ethernet card,
a virtio-net card, or any network card whose boot ROM can start the PC over
PXE. An S-100 machine with the WIZnet W5300 card has its own guide,
[w5300.md](w5300.md). Section 5 covers a Z80 TurboDOS master on RomWBW,
which reaches tdfsd over a serial link. Each way has its own system file and boot image. One
tdfsd can serve all of them at once, because every boot loader asks for its
own system file by suffix.

| Method | System | Boot image | Boots over | QEMU machine |
|---|---|---|---|---|
| Serial | `OSSLAVEQ.SYS` | `tdosboot.img` | serial | `isapc` |
| NE2000 | `OSSLAVEN.SYS` | `tdosbootN.img` | serial | `isapc` |
| NE2000, Ethernet boot | `OSSLAVEN.SYS` | `tdosbootE.img` | NE2000 | `isapc` |
| virtio-net | `OSSLAVEV.SYS` | `tdosbootV.img` | serial | `pc` |
| virtio-net, virtio boot | `OSSLAVEV.SYS` | `tdosbootW.img` | virtio-net | `pc` |
| W5300 card | `OSSLAVE5.SYS` | `tdosboot5.img` | serial | `isapc`, see [w5300-agents.md](w5300-agents.md) |
| W5300 card, Ethernet boot | `OSSLAVE5.SYS` | `tdosbootW53.img` | the card | the same |
| PXE | `OSSLAVEU.SYS` | `bootund.0` (from a TFTP server) | the card's boot ROM | `pc` |

COM1 is the TurboDOS console, except with PXE, where it is the PC's screen
and keyboard. The slave boots to the `0A}`
prompt, and A: is the first `drive` line of the config.

## Building the pieces

```sh
make                                          # tdfsd
scripts/sysgen.sh /path/to/sysgen/tools build Q   # OSSLAVEQ.SYS (serial)
scripts/sysgen.sh /path/to/sysgen/tools build N   # OSSLAVEN.SYS (NE2000)
scripts/sysgen.sh /path/to/sysgen/tools build V   # OSSLAVEV.SYS (virtio-net)
scripts/sysgen.sh /path/to/sysgen/tools build U   # OSSLAVEU.SYS (PXE)
for s in Q N E V W U; do scripts/build-boot.sh build $s; done   # boot images
```

The tools directory for sysgen.sh comes from `build/build-dist.sh` in the
TurboDOS86 repository; both need the emu2 emulator (see the README,
"Building"). Copy each `OSSLAVEx.SYS` you use into tdfsd's `sysdir`.

The examples share this base config, `/srv/tdos/tdfsd.conf`:

```
node     = 0x0101
sysdir   = /srv/tdos/sys          # the OSSLAVEx.SYS files
sysdrive = A
drive A  = /srv/tdos/A            # TurboDOS commands
drive B  = /srv/tdos/B
```

Start tdfsd with `./tdfsd -c /srv/tdos/tdfsd.conf -v` and leave it running.

## 1. Serial

### In QEMU

QEMU connects the slave's COM2 to tdfsd's TCP port. Add to the config:

```
listen = 127.0.0.1:7010
```

Then boot the slave:

```sh
scripts/run-qemu.sh build/tdosboot.img 7010
```

This is the same as the following command. On QEMU before 9.2, write
`reconnect=1` in place of `reconnect-ms=1000`:

```sh
qemu-system-i386 -machine isapc -cpu 486 -m 4 -display none \
    -drive file=build/tdosboot.img,format=raw,if=floppy -boot a \
    -serial mon:stdio \
    -chardev socket,id=tdfs,host=127.0.0.1,port=7010,reconnect-ms=1000,nodelay=on \
    -serial chardev:tdfs
```

Keep `nodelay=on`. Without it, every message waits about 40 ms. Press
Ctrl-A X to quit QEMU.

### On a real serial line

Connect the TurboDOS machine's COM2 to a serial port on the Linux machine,
with a null-modem cable. Then add to the config:

```
tty = /dev/ttyS0 115200           # add rtscts for hardware flow control
listen = none                     # only if you want no TCP at all
```

Or give the line on the command line: `./tdfsd -c ... -y /dev/ttyS0:115200`.
Each serial line serves one machine. tdfsd reopens the line if it goes away.
The machine boots from a floppy that holds `tdosboot.img`. The loader drives
the UART at 0x2F8 (COM2) at 115200 baud. Its port is a patch word at offset
2040 of `bootser.bin`.

## 2. NE2000 (Ethernet)

### In QEMU, booting over serial

QEMU sends each Ethernet frame to tdfsd as a UDP datagram (`-netdev dgram`).
Add to the config:

```
listen = 127.0.0.1:7010           # for the boot download
ether  = udp:127.0.0.1:7011
```

Then boot:

```sh
scripts/run-qemu.sh build/tdosbootN.img 7010 7011
```

The download runs over COM2. After that, the system talks to tdfsd over the
NE2000 only. The card is `ne2k_isa` at I/O 0x300 (IRQ 9, which is not used).

### In QEMU, booting over Ethernet

```sh
scripts/run-qemu.sh build/tdosbootE.img 7010 7011
```

This machine has no need for the serial link, and `listen` may be left out.
run-qemu.sh still adds COM2, which does no harm. Without the script:

```sh
qemu-system-i386 -machine isapc -cpu 486 -m 4 -display none \
    -drive file=build/tdosbootE.img,format=raw,if=floppy -boot a \
    -serial mon:stdio \
    -netdev dgram,id=n0,local.type=inet,local.host=127.0.0.1,local.port=7012,remote.type=inet,remote.host=127.0.0.1,remote.port=7011 \
    -device ne2k_isa,netdev=n0,iobase=0x300,irq=9,mac=52:54:00:00:01:01
```

Give each slave its own `mac` and its own `local.port`. tdfsd treats each
MAC address as a separate machine.

### On a real network

tdfsd reads and writes raw Ethernet frames (EtherType 0x88B5) on a real
interface. Add to the config:

```
ether = eth0
```

tdfsd needs CAP_NET_RAW for that: run it as root, or give it the capability
once with `sudo setcap cap_net_raw+ep ./tdfsd`. It uses the interface's own
MAC address. The machine needs an NE2000-compatible card at I/O 0x300 in
8-bit mode, and it must be on the same Ethernet segment, because the frames
are not IP and are not routed. Boot it from a floppy that holds
`tdosbootE.img`. If the card is at another address, change the NEBASE patch
word at offset 2038 of `bootserE.bin` and NEBASE in CKTNE2.
Several slaves can share the segment. This has been
tested on QEMU's `lo` and `ne2k_isa` only, not yet on real hardware.

Several tdfsd can share the segment too, but exactly one of them is the
controller (the default), which answers the slaves. Give each of the others
`controller = no` and a `node` of its own:

```
controller = no
node       = 0x0102
ether      = eth0
listen     = none
drive C    = /srv/tdos/C
```

A slave uses such a server's drives when its `.PAR` file names that node in
DSKAST. A second controller finds the first one when it starts, and exits.
See "Multiple servers on one Ethernet segment" in
[link-protocol.md](link-protocol.md).

## 3. virtio-net (QEMU only)

virtio-net needs `-machine pc`, because it is a PCI device. It also needs
`disable-modern=on`, because the driver speaks the legacy virtio interface.
The tdfsd side is the same as for the NE2000:

```
listen = 127.0.0.1:7010           # only for tdosbootV.img
ether  = udp:127.0.0.1:7011
```

### Booting over serial

```sh
VIRTIO=1 scripts/run-qemu.sh build/tdosbootV.img 7010 7011
```

### Booting over virtio-net

```sh
VIRTIO=1 scripts/run-qemu.sh build/tdosbootW.img 7010 7011
```

Without the script:

```sh
qemu-system-i386 -machine pc -cpu 486 -m 4 -display none \
    -drive file=build/tdosbootW.img,format=raw,if=floppy -boot a \
    -serial mon:stdio \
    -netdev dgram,id=n0,local.type=inet,local.host=127.0.0.1,local.port=7012,remote.type=inet,remote.host=127.0.0.1,remote.port=7011 \
    -device virtio-net-pci,netdev=n0,disable-modern=on,mac=52:54:00:00:02:01
```

The driver keeps its rings and buffers at physical 0x88000-0x9E7FF, and
`OSSLAVEV.SYS` leaves that memory out of TurboDOS's memory table. The boot
loader keeps its rings at 0x70000-0x7FFFF and its buffers at
0x86000-0x888FF, and resets the device before it starts TurboDOS. The
rings take room for 1024-entry queues, the size QEMU 10 gives a legacy
virtio-net device.

## 4. Network boot (PXE)

`OSSLAVEU.SYS` uses the UNDI driver in the network card's boot ROM (CKTUND),
so it works with any card that can start the PC over PXE. The PC must boot
in BIOS (legacy, CSM) mode, not UEFI.

A DHCP server and a TFTP server have to hand out `bootund.0`; tdfsd is
neither. dnsmasq can do both, on a network that has no DHCP server yet:

```
interface=eth0
dhcp-range=192.0.2.100,192.0.2.150,12h
enable-tftp
tftp-root=/srv/tftp
dhcp-boot=bootund.0
```

Copy `build/bootund.0` to the TFTP directory. If the network already has a
DHCP server, don't start a second one: set the boot file and the TFTP
server's address there. After the boot ROM has loaded `bootund.0`, everything
else goes to tdfsd directly in raw Ethernet frames, so the config needs the
interface (and tdfsd needs CAP_NET_RAW, see section 2):

```
ether = eth0
```

`scripts/build-boot.sh build P` makes `bootsmp.0`, which loads
`OSSLAVEP.SYS`, the multi-CPU system. It is built in TurboDOS86, see
`pcsmp/README.md` there.

## 5. A Z80 TurboDOS master on RomWBW (RC2014, SC126)

The [TurboDOS/RomWBW](https://github.com/TurboDOS/RomWBW) drivers include
WBWNET, a Z80 TurboDOS 1.43 network master for RomWBW boards. It is not a
diskless slave: it boots from its own disk with OSLOAD and keeps its local
HBIOS disks as A:-E:. Its F:-O: are tdfsd drives A:-J:, and its printer A is
tdfsd's printer A. Its circuit driver CKTWBW is a Z80 port of `CKTSER`,
using link protocol version 2 over any HBIOS serial unit. The machine is
0x0100 and tdfsd is 0x0101, as for the slaves. tdfsd needs no system file
for it.

### On a real serial line

Cable the board's second serial port to Linux and set `CKTUNT` in
`wbwnet.par` to that HBIOS unit (default 1; the console must be another
unit). CKTWBW sets the line to 115200 8N1 at start-up (`CKTCFG`).

```
tty = /dev/ttyUSB0 115200
```

### In SIMH

SIMH AltairZ80 runs RomWBW and has a 6850 ACIA whose line can be a TCP
connection to tdfsd's `listen` port:

```
listen = 127.0.0.1:7010
```

```
set m2sio0 enabled
set m2sio0 iobase=10
attach m2sio0 connect=127.0.0.1:7010;notelnet
d m2sio0 m2inten0 1
```

That needs a RomWBW ROM with the ACIA enabled and a small patch to SIMH's
6850. The ROM config, the patch, a complete script that boots WBWNET and
runs DIR, TYPE and COPY against tdfsd, and the gotchas are in RomWBW's
`docs/simh-test.md`. SIMH has no Z180, so Z180-only code needs real
hardware or EmulatorKit.

## Serving everything at once

```
listen = 127.0.0.1:7010
ether  = udp:127.0.0.1:7011
#ether = eth0                     # a second ether line adds real machines
#tty   = /dev/ttyS0 115200
```

With `sysdir` holding all the system files, one tdfsd serves serial,
NE2000, virtio and PXE slaves side by side (PXE on the real interface). tdfsd supports up to 4 `ether` lines
and 8 `tty` lines.

## Speed

These are times for a 600 KB COPY in QEMU without KVM, using link protocol
version 2:

| Method | 600 KB COPY |
|---|---|
| Serial (TCP) | about 17 s |
| NE2000 | about 1.8 s |
| virtio-net | about 1.8 s |

On the Ethernet cards, most of the time goes to the emulated guest itself.
