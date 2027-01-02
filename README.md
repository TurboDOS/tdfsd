# tdfsd: a Linux file server for TurboDOS

`tdfsd` lets a TurboDOS 1.43 system running in QEMU use Linux directories as
its drives. TurboDOS sees tdfsd as another master on its network: the QEMU
machine is a diskless TurboDOS slave that boots over a serial link from
tdfsd, and every drive request travels as a native TurboDOS network message.

```
TurboDOS slave in QEMU            Linux
  NETREQ -> NETMGR -> CKTSER  --COM2 / TCP:7010-->  tdfsd -> /srv/tdos/A ...
  console on COM1
```

Besides the serial link, the slave can use an NE2000 or a virtio-net card.
[docs/connecting.md](docs/connecting.md) has a tdfsd config and a QEMU
command line for each method, as well as for real serial lines and real
NE2000 machines.

A Z80 TurboDOS master can use tdfsd too: the
[TurboDOS/RomWBW](https://github.com/TurboDOS/RomWBW) drivers (WBWNET,
circuit driver CKTWBW) put tdfsd drives on RomWBW boards such as the
RC2014 and SC126, over a serial line. That has been tested in SIMH. See
section 5 of [docs/connecting.md](docs/connecting.md).

The plan, with the reasoning behind it, is the "TurboDOS Linux file server
plan" document in the project. The wire protocol is in
[docs/link-protocol.md](docs/link-protocol.md).

## Status

Phases 1 (link up), 2 (core files), 3 (sharing and locks), 4 (printing,
serial lines, speed) and the Ethernet transports (NE2000 and virtio-net,
with Ethernet boot) are done.

* tdfsd serves the file functions NETREQ sends: open, close, make, delete,
  rename, search first/next, set attributes, sequential and random read and
  write (multi-record transfers included), file size, set random record, and
  T15 load file. It also answers the drive and clock T-functions a diskless
  slave sends (T9/T10 date and time from the Linux clock, T11, T19-T21,
  T23-T26, T42). For a drive that it doesn't have, T19 returns 0xFF, which
  `DIR` and `DRIVE` show as "Network error".
* Sharing (phase 3): open modes from f5/f6 and the compatibility flags
  (exclusive, shared, read-only, permissive, mixed-mode) and the T44/T45
  sharing vectors are enforced across slaves; a conflicting open returns
  FF. Shared opens can lock records (C42/C43, all-inclusive lock with
  record FFFFFF, "logical" flag) and byte regions (T46/T47); a write to a
  record another process has locked returns 08. With the suspend flag
  (T13 0x40) a lock request waits until the lock is free. T48/T49 set and
  return the exact byte length. Delete, rename and set-attributes refuse a
  file another process has open. T0 (process end) and a lost link release
  that process's files and locks.
* FIFO files (attribute f1), disk and RAM type, as the `FIFO` command makes
  them: C20 takes the oldest record and C21 appends one, first in, first
  out across all machines. With the suspend mode a read from an empty FIFO
  or a write to a full one waits; f5 in the FCB, or a FIFO without suspend
  mode, gives return code 1 or 2 instead. So `SEND`, `RECEIVE`, `BATCH` and
  `DO` on a FIFO work on tdfsd drives. See "FIFO files" below.
* BOOTSER: a floppy boot loader that downloads `OSSLAVEQ.SYS` over COM2.
* TurboDOS modules for a QEMU PC: `CKTSER` (circuit driver), `CONPC`
  (console on COM1), `NITPC` (init and 50 Hz tick), `MSTPC` (memory table
  and sign-on).
* The slave boots to the `0A}` prompt in about a second and survives a
  tdfsd restart. DIR, TYPE, COPY, RENAME, DELETE, SET and SHOW work on tdfsd
  drives; a 600 KB COPY takes about 17 seconds (about 35 KB/s). It took 75
  seconds until CKTSER and BOOTSER set the 16550 receive trigger to 14
  bytes: QEMU hands a polled guest only as many bytes per pass as the
  trigger level, so a trigger of 1 meant one byte per pass.
* TASM and TLINK run in the slave on a tdfsd drive and build an
  `OSSLAVEQ.SYS` identical to the `scripts/sysgen.sh` build (about 8 s).
* Printing (phase 4), modelled on the TurboDOS despooler (DSPOOL) and
  spooler (SPOOLR), see below.
* Real serial lines: `tty = /dev/ttyS0 115200` or `-y /dev/ttyS0:115200`
  serves a TurboDOS machine on a serial port, one machine per line, beside
  or instead of TCP (`listen = none`). The line is opened raw 8N1 (add
  `rtscts` for hardware flow control) and reopened if it goes away.

### How drives map to Linux

* `drive X = /path` in the config file serves remote drive X from that
  directory; add ` ro` at the end of the line to serve it read-only.
* User 0 is the directory itself, user n (1-31) its subdirectory `n`,
  created on the first write.
  Other subdirectories belong to user 0 and are entered with `CD`. `CD 5`
  in the root of a drive is refused: use `5:` for the files of user 5.
  `MKDIR`, `RMDIR` and moving a file by its path don't reach the user areas
  either.
* Host names that fit 8.3 appear in upper case and match without regard to
  case; other names are hidden, unless the drive has `long` (below). A partial last record reads as padding with
  ^Z, and COPY's exact byte count (C30 with f6) trims the host file to the
  true length.
* **Long names for old programs.** With ` long` at the end of the line of a
  drive, also together with ` ro`, every file has a name that fits an FCB:
  `The quarterly report.txt` is shown as `TH~` and five letters or digits. It
  is calculated from the long name alone, so it is the same at any time and on
  any server. Nothing is stored. Two files with one short name are both hidden,
  and a file whose own name is such a name wins from a long one. A program that saves by
  deleting or renaming the file and making a new one gives the new one the long
  name again, for 15 seconds after the old one has gone. It is off at first, because
  `DIR *.*`, `COPY *.*` and `DELETE *.*` reach more files with it.
* **Long names for new programs.** The module `LONGNAME` of T-function 41 has
  files and directories by path, with their real names of up to 255
  characters, on every drive and without a setting. TurboDOS-Zig uses it. See
  docs/link-protocol.md.
* The current directory has at most 63 characters, which is what GETCWD
  (FATDIR function 1) can return. A directory with a long name has its short
  one there on every drive. `CD` refuses a directory that doesn't fit.
* t1 (read-only) is the host write permission. f1-f4, t2 (global) and t3
  (archived) are kept in the `user.turbodos.attr` xattr, the same format as
  emu2-cpm86, so the filesystem needs user xattrs (ext4, xfs, btrfs).
* The directory TurboDOS sees is synthesized: 2K blocks, one directory
  entry per 16K extent, a volume label named after the host directory, and
  free space from `statvfs`. T-function 19 can't say more than 128 MB with 2K
  blocks. Function 2 of FATDIR with DH = 1 returns the real free space and size
  in K (at most 4 TB), and `DIR` shows it. An older `DIR` shows 131,068K.
* The current directory of each drive (FATDIR function 0) belongs to the machine:
  all its processes share it. With DH = 1 it is only for the process that asks, and
  the reply has DH = 2. TurboDOS-Zig uses this, so that each session has its own.
  It goes with a restart of tdfsd or of the machine, and not with the end of a
  program.
* Open files are tracked by a token tdfsd stores in the FCB allocation map.
  After a tdfsd restart an old token reopens the file by name, once: a
  client that keeps sending the old token gets the same handle.
  The token holds the inode number, so a file that was opened in a
  directory (FATDIR) is found there again and not taken for a namesake.

### FIFO files

The FIFO is an ordinary host file: record 0 is the TurboDOS header (type,
mode, sizes, last record read and written), the rest a ring of records.
tdfsd updates the header with every read and write, so a FIFO and its
records survive a tdfsd restart. Differences from a TurboDOS master:

* A RAM FIFO has the same 127-record limit, but its records are kept in the
  file and are not lost when the last user closes it.
* A FIFO is always opened shared, whatever the open mode, so a reader that
  waits doesn't keep writers out ("FIFO file not found" in `SEND`).
* A FIFO can't be loaded as a program (T15), and one without a valid header
  can't be opened.

As on TurboDOS, `DELETE` skips FIFOs: clear the attribute first (`SET NAME.TYP ;-F`).

### NE2000 (Ethernet) transport

`CKTNE2` is a polled NE2000 (DP8390) circuit driver that sends the link
frames in raw Ethernet frames (see the link protocol, "Ethernet").
`OSSLAVEN.SYS` is the slave built with it (`scripts/sysgen.sh TOOLDIR build
N`), and `build/tdosbootN.img` (`scripts/build-boot.sh build N`) boots it:
the download still runs over the serial link, then the system talks to tdfsd
over Ethernet only. In QEMU the card is `ne2k_isa` at 0x300 with
`-netdev dgram` to tdfsd's `ether = udp:127.0.0.1:PORT`; on a real network
tdfsd uses `ether = eth0` (raw socket, needs CAP_NET_RAW). A 600 KB COPY
took about 1.9 s (about 315 KB/s) with link protocol version 1, against 17.5 s on serial; see "Link speed" below for the current figures.

`build/tdosbootE.img` (`scripts/build-boot.sh build E`) is BOOTNE: the same
loader built with `-DNE2K`, which downloads `OSSLAVEN.SYS` over the NE2000,
so the machine needs no serial link at all.

### virtio-net transport

`CKTVIO` drives QEMU's legacy virtio-net (`-machine pc`, `-device
virtio-net-pci,disable-modern=on`) with the same Ethernet frames. It finds
the device with the PCI BIOS (INT 1Ah), so it needs no 32-bit
instructions, and keeps its rings and buffers at physical 0x88000-0x9E7FF,
which `OSSLAVEV.PAR` leaves out of the memory table (TPA top 0x8800). A
legacy device sets the queue size itself (QEMU 10 gives 1024 entries,
older versions 256), so the rings are laid out for the size it reports, up
to 1024.
`OSSLAVEV.SYS` (`sysgen.sh TOOLDIR build V`) boots over serial with
`tdosbootV.img` (`build-boot.sh build V`), or over virtio-net itself with
`tdosbootW.img` (`build-boot.sh build W`, BOOTVE: the loader built with
`-DVIRTIO`, rings at physical 0x70000-0x7FFFF and buffers at
0x86000-0x888FF, device reset before the
jump). It is QEMU-only; the NE2000 is the path for real machines.

### S-100 Ethernet card (WIZnet W5300)

`CKTW53` is the driver for the S-100 card with a W5300, for any 8086 TurboDOS
machine. The chip does UDP/IP, so tdfsd serves it with `ether = udp:ADDRESS:7011`,
without root rights. `W53TEST.CMD` checks the card first. So far this has run on
a model of the card in QEMU only. [docs/w5300.md](docs/w5300.md) is the guide from
the switches to the first COPY, [docs/w5300-agents.md](docs/w5300-agents.md) the
one for agents, and `scripts/make-w53-zip.sh` packs everything a user of the card
needs into one zip.

### Interrupts

The drivers are polled: their poll routines do all the work. Their
devices also raise an interrupt, only to wake the CPU when the dispatcher
halts while idle, as a dispatcher with an idle HLT does. `WAKIRQ` in NITPC
points the IRQ at a handler that only acknowledges the 8259s, and unmasks
it. CONPC uses IRQ 4 (`CONIRQ`), CKTSER IRQ 3 and CKTNE2 IRQ 9 (`CKTIRQ`).
These are patch points, and 0xFF leaves that device without an interrupt.
CKTVIO has none. With the stock dispatcher, which never halts, the
interrupts change nothing.

### Link speed

Since link protocol version 2 a DATA frame carries the ACK of the frame it
answers, so a request and its reply are two frames instead of four (see the
link protocol, "ACK carried in DATA"). In QEMU without KVM a 600 KB COPY
now takes about 1.7-1.9 s on either card and about 17 s on serial. What is
left is mostly the guest itself: about 110-150 us of emulated TurboDOS work
per 128-byte record, against about 25 us in tdfsd.

### Printing

A slave prints in two ways, and both end up in the spool directory
(`spooldir`, default `<sysdir>/spool`) as
`<printer>-YYYYMMDD-HHMMSS-n.prn`:

* Spool mode (TurboDOS's default, and `QUEUE file`): the slave writes
  `-PRINT-A.nnn` on its spool drive (a tdfsd drive) and queues it with T30.
  tdfsd copies the file to the spool directory, stopping at the first ^Z
  or trailing NUL padding of the last record, and deletes it when the slave
  asked for that.
* Direct mode (`PRINT P=A`): the characters arrive in T32 messages; the job
  ends at end-of-print (program exit, T28) or when the process ends (T0).

`printer A = lpr -P office` pipes each job of printer A into that command
(through `sh -c`) and removes the file when it exits 0. Queues follow
DSPOOL: each printer serves one queue (T29, `PRINTER B Q=A`; at start
printer X serves queue X), a job goes to the first printer serving its
queue, and a queue no printer serves holds its jobs in `spooldir/held`
until `PRINTER` assigns one. The de-spool mode (suspend, begin over,
terminate) is stored and reported but has nothing to act on, because a job
is handed to Linux as soon as it is queued.

### Machines talking to each other

Every machine tdfsd serves is on one TurboDOS circuit, and tdfsd is its
switch. A driver at protocol version 3 asks tdfsd for a node in its HELLO
(or claims one it was built with), and a message whose MSGDID names another
machine is passed to that machine unchanged. So a machine can map a drive
letter to another machine's local disk (`DSKAST` entry `8A,(0121)`), print
on its printers, use its queues, or call its `USRFCN` with T-function 41
and CH = -2. The machine that serves needs NETSVC in its system. The
details, and the `assign`, `peer`, `nodefile` and `route` settings, are in
[docs/link-protocol.md](docs/link-protocol.md) under "Addressing". The slaves include NETSVC and USRSUP for this;
`turbodos/T41ECHO.A` is a sample USRSUP module, and `tests/qemu_gate5.py`
has two slaves call each other with it. Older drivers keep a private link,
as before.

### Drives of a session

The slaves link the module `DRVTBL` of TurboDOS86. The session then has its
own drive table, a list of the user areas that a normal user may change to,
and a search drive. `DSKAST` stays the table of the machine, so a drive that
the session changes or has offline is still written and served. Privileged
users may change them, and any program while nobody is logged on; a log-off
puts everything back. The calls are at the top of
[`DRVTBL.A`](https://github.com/TurboDOS/TurboDOS86/blob/main/DRVTBL.A).
The command is `MOUNT`, from `cmds/` of TurboDOS86 (`MOUNT O: AS A: ON 0102`),
and `DIR` shows where a drive is. `tests/qemu_gate9.py` tests both the calls and
the command.

tdfsd itself doesn't know about these limits: what a machine may reach is
set by the `drive` lines of its configuration.

### A machine's console on Linux

`scripts/tdattach` uses the console of a TurboDOS machine from a Linux
terminal or script, through tdfsd. The machine needs the module
`turbodos/ATTACH.A` in its system. See [docs/attach.md](docs/attach.md).

### Known limits

* DIR prints the year 2026 as `<6`: the 1986 DIR only expects 19xx dates.
* Linux programs should not change a file while TurboDOS has it open.
* Locks live in tdfsd's memory: a tdfsd restart drops them (open files
  reopen by name, unlocked).
* A machine that goes away without restarting (switched off, unplugged) keeps
  its open files and locks for 2 minutes, in case it is only paused. Set
  `silence` in tdfsd.conf to change that.
* Up to 512 files open at once across all slaves.

## Layout

| Path | Contents |
| --- | --- |
| `src/` | tdfsd (C) |
| `boot/bootser.asm` | boot loader (NASM) |
| `turbodos/` | TASM sources of the PC modules (`CKTSER` serial, `CKTNE2` NE2000, `CKTVIO` virtio-net, `CKTW53` W5300 card, `ATTACH` remote console), `OSSLAVEQ` / `N` / `V` / `5` `.GEN` / `.PAR`, `OSMAST5` (example with its own disks) |
| `scripts/` | `build-boot.sh`, `sysgen.sh`, `run-qemu.sh`, `tdattach` (a machine's console on Linux), `patch-w53.py` and `make-w53-zip.sh` (W5300 card) |
| `tests/` | `test_link.py` (protocol), `test_fs.py` (file functions), `test_ether.py` (Ethernet transport, UDP and raw on `lo`), `peer.py` (Python requester), `qemu_smoke.py` (boot and restart), `qemu_gate.py` (phase 2 commands in QEMU), `qemu_gate3.py` (build in the slave, two slaves and a lock), `qemu_gate4.py` (printing, serial line), `qemu_gate5.py` (two slaves call each other with T-function 41), `qemu_gate6.py` (boot id, and a pause of tdfsd), `qemu_gate7.py` (ATTACH and tdattach), `qemu_gate8.py`, `qemu_gate9.py` (`DRVTBL`, with a RAM disk), `qemu_gate10.py` (files with long names), `test_w53test.py`, `w53test.asm`, `w53echo.py`, `qemu-w5300/` (W5300 card), `test_route.py` (nodes and routing), `test_attach.py` (tdattach), `test_names.py` (long names and `LONGNAME`), `randtest.asm` / `locktest.asm` / `drvtst.asm` / `lsttest.asm` / `t41call.asm` / `delay.asm` (test programs, built with `build-cmd.sh`) |
| `docs/link-protocol.md` | link protocol |
| `docs/w5300.md`, `docs/w5300-agents.md` | the S-100 card with a W5300: guide for people, notes for agents |
| `docs/attach.md` | ATTACH and tdattach: a machine's console on Linux |
| `AGENTS.md` | notes for coding agents (CLAUDE.md imports it) |
| `docs/connecting.md` | how to connect a slave: serial, NE2000, virtio-net (configs and QEMU commands) |

## Building

```sh
make                                  # tdfsd
scripts/build-boot.sh                 # build/tdosboot.img (needs nasm)
export EMU=/path/to/emu2
TOOLS=/path/to/cmds /path/to/TurboDOS86/build/build-dist.sh /tmp/dist   # TurboDOS modules
scripts/sysgen.sh /tmp/dist           # build/OSSLAVEQ.SYS
```

`sysgen.sh` runs TurboDOS `TASM`, `PACKAGE` and `TLINK` under the
emu2-cpm86 emulator. Its tools directory is made by `build/build-dist.sh` in the
[TurboDOS86](https://github.com/TurboDOS/TurboDOS86) repository, which assembles
the TurboDOS modules from source. That script needs only `TASM.CMD`,
`TLINK.CMD` and `PACKAGE.CMD`, in the directory `TOOLS`.

## Running

```sh
mkdir -p /srv/tdos/sys && cp build/OSSLAVEQ.SYS /srv/tdos/sys/
./tdfsd -s /srv/tdos/sys -v &          # or -c tdfsd.conf, see tdfsd.conf.example
scripts/run-qemu.sh                   # console in this terminal, Ctrl-A X quits
```

The QEMU command it runs:

```sh
qemu-system-i386 -machine isapc -cpu 486 -m 4 -display none \
  -drive file=build/tdosboot.img,format=raw,if=floppy -boot a \
  -serial mon:stdio \
  -chardev socket,id=tdfs,host=127.0.0.1,port=7010,reconnect-ms=1000,nodelay=on \
  -serial chardev:tdfs
```

QEMU before 9.2 spells the option `reconnect=1`; the script picks the right
one. Keep `nodelay=on`: without it Nagle's algorithm and delayed ACKs add
about 40 ms to every message, which makes file transfers about 8 times
slower.

For the NE2000 and virtio-net transports, booting over Ethernet, real serial
lines and real networks, see [docs/connecting.md](docs/connecting.md).

## Testing

```sh
make test                                        # protocol and file functions, no QEMU
python3 tests/qemu_smoke.py build/tdosboot.img /srv/tdos/sys --restart
python3 tests/qemu_gate.py /path/to/turbodos/cmds      # DIR, COPY ... in QEMU
python3 tests/qemu_gate3.py /path/to/sysgen/tools      # TASM/TLINK in QEMU, two-slave locks
python3 tests/qemu_gate4.py /path/to/turbodos/cmds     # printing, serial line (pty)
python3 tests/qemu_gate7.py /path/to/sysgen/tools /path/to/turbodos/cmds   # ATTACH and tdattach
python3 tests/qemu_gate.py /path/to/turbodos/cmds --ne2k     # phase 2 gate over NE2000
python3 tests/qemu_gate3.py /path/to/sysgen/tools --ne2k     # phase 3 gate over NE2000
# --eboot: NE2000 with Ethernet boot (no serial link); --virtio: virtio-net; --vboot: virtio-net with virtio boot
```

The W5300 tests need a QEMU with a model of the card: see
[docs/w5300-agents.md](docs/w5300-agents.md), "Tests".

`qemu_gate.py` needs the TurboDOS `.CMD` files (DIR, TYPE, COPY, RENAME,
DELETE, SET, SHOW) and `nasm` for `RANDTEST.CMD`. It builds scratch drives,
copies a 600 KB file both ways and compares every copy with the host file.

`qemu_gate3.py` takes the same tool directory as `scripts/sysgen.sh`
(TASM.CMD, TLINK.CMD and the serialized .O modules). It needs
`build/OSSLAVEQ.SYS` from `sysgen.sh` to compare against, and boots two
slaves at once.

## tdfsd options

| Option | Meaning |
| --- | --- |
| `-c FILE` | configuration file (default `/etc/tdfsd.conf` if present) |
| `-l HOST:PORT` | listen address, default `127.0.0.1:7010`; `none` for serial lines only |
| `-y TTY[:BAUD]` | also serve the serial line TTY (default 115200 baud); repeatable |
| `-s DIR` | directory holding `OSSLAVEx.SYS` |
| `-v`, `-vv`, `-vvv` | log requests; also each record transferred; also every frame |
| `-t FILE` | append every frame to FILE |
