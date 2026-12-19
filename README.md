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

The plan, with the reasoning behind it, is the "TurboDOS Linux file server
plan" document in the project. The wire protocol is in
[docs/link-protocol.md](docs/link-protocol.md).

## Status

Phases 1 (link up) and 2 (core files) are done.

* tdfsd serves the file functions NETREQ sends: open, close, make, delete,
  rename, search first/next, set attributes, sequential and random read and
  write (multi-record transfers included), file size, set random record, and
  T15 load file. It also answers the drive and clock T-functions a diskless
  slave sends (T9/T10 date and time from the Linux clock, T11, T19-T21,
  T23-T26, T42). Record locks (C42/C43) succeed without locking until
  phase 3.
* BOOTSER: a floppy boot loader that downloads `OSSLAVEQ.SYS` over COM2.
* TurboDOS modules for a QEMU PC: `CKTSER` (circuit driver), `CONPC`
  (console on COM1), `NITPC` (init and 50 Hz tick), `MSTPC` (memory table
  and sign-on).
* The slave boots to the `0A}` prompt in about a second and survives a
  tdfsd restart. DIR, TYPE, COPY, RENAME, DELETE, SET and SHOW work on tdfsd
  drives; a 600 KB COPY takes about 75 seconds (about 8 KB/s).

### How drives map to Linux

* `drive X = /path` in the config file serves remote drive X from that
  directory; add ` ro` at the end of the line to serve it read-only.
* User 0 is the directory itself, user n (1-31) its subdirectory `n`,
  created on the first write.
* Host names that fit 8.3 appear in upper case and match without regard to
  case; other names are hidden. A partial last record reads as padding with
  ^Z, and COPY's exact byte count (C30 with f6) trims the host file to the
  true length.
* t1 (read-only) is the host write permission. f1-f4, t2 (global) and t3
  (archived) are kept in the `user.turbodos.attr` xattr, the same format as
  emu2-cpm86, so the filesystem needs user xattrs (ext4, xfs, btrfs).
* The directory TurboDOS sees is synthesized: 2K blocks, one directory
  entry per 16K extent, a volume label named after the host directory, and
  free space from `statvfs` (capped at 128 MB, the most a 2K-block TurboDOS
  disk can hold).
* Open files are tracked by a token tdfsd stores in the FCB allocation map.
  After a tdfsd restart an old token reopens the file by name.

### Known limits

* DIR prints the year 2026 as `<6`: the 1986 DIR only expects 19xx dates.
* Linux programs should not change a file while TurboDOS has it open.

## Layout

| Path | Contents |
| --- | --- |
| `src/` | tdfsd (C) |
| `boot/bootser.asm` | boot loader (NASM) |
| `turbodos/` | TASM sources of the PC modules, `OSSLAVEQ.GEN` / `.PAR` |
| `scripts/` | `build-boot.sh`, `sysgen.sh`, `run-qemu.sh` |
| `tests/` | `test_link.py` (protocol), `test_fs.py` (file functions), `peer.py` (Python requester), `qemu_smoke.py` (boot and restart), `qemu_gate.py` (phase 2 commands in QEMU), `randtest.asm` (random-access test program) |
| `docs/link-protocol.md` | link protocol |

## Building

```sh
make                                  # tdfsd
scripts/build-boot.sh                 # build/tdosboot.img (needs nasm)
EMU=/path/to/emu2 scripts/sysgen.sh /path/to/tools   # build/OSSLAVEQ.SYS
```

`sysgen.sh` runs TurboDOS `TASM`, `PACKAGE` and `TLINK` under the
emu2-cpm86 emulator. The tools directory needs `TASM.CMD`, `TLINK.CMD`,
`PACKAGE.CMD`, the distribution `.O` modules reserialized to TLINK's origin
(the origin 0x18 set), and `pkg/STDSLAVE.PKG` from the TurboDOS86 repository.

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

## Testing

```sh
make test                                        # protocol and file functions, no QEMU
python3 tests/qemu_smoke.py build/tdosboot.img /srv/tdos/sys --restart
python3 tests/qemu_gate.py /path/to/turbodos/cmds      # DIR, COPY ... in QEMU
```

`qemu_gate.py` needs the TurboDOS `.CMD` files (DIR, TYPE, COPY, RENAME,
DELETE, SET, SHOW) and `nasm` for `RANDTEST.CMD`. It builds scratch drives,
copies a 600 KB file both ways and compares every copy with the host file.

```
```

## tdfsd options

| Option | Meaning |
| --- | --- |
| `-c FILE` | configuration file (default `/etc/tdfsd.conf` if present) |
| `-l HOST:PORT` | listen address, default `127.0.0.1:7010` |
| `-s DIR` | directory holding `OSSLAVEx.SYS` |
| `-v`, `-vv`, `-vvv` | log requests; also each record transferred; also every frame |
| `-t FILE` | append every frame to FILE |
