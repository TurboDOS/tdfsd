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

Phase 1 (link up) is done:

* tdfsd: link layer (framing, CRC, ACK and retry, HELLO, PING), frame trace,
  slave OS download, and a decoded log line for every request. File requests
  are answered "not found" until phase 2.
* BOOTSER: a floppy boot loader that downloads `OSSLAVEQ.SYS` over COM2.
* TurboDOS modules for a QEMU PC: `CKTSER` (circuit driver), `CONPC`
  (console on COM1), `NITPC` (init and 50 Hz tick), `MSTPC` (memory table
  and sign-on).
* The slave boots to the `0A}` prompt in about 6 seconds, and survives a
  tdfsd restart.

## Layout

| Path | Contents |
| --- | --- |
| `src/` | tdfsd (C) |
| `boot/bootser.asm` | boot loader (NASM) |
| `turbodos/` | TASM sources of the PC modules, `OSSLAVEQ.GEN` / `.PAR` |
| `scripts/` | `build-boot.sh`, `sysgen.sh`, `run-qemu.sh` |
| `tests/` | `test_link.py` (protocol tests against tdfsd), `qemu_smoke.py` (boot test), `peer.py` |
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
  -chardev socket,id=tdfs,host=127.0.0.1,port=7010,reconnect-ms=1000 \
  -serial chardev:tdfs
```

QEMU before 9.2 spells the option `reconnect=1`; the script picks the right
one.

## Testing

```sh
make test                                        # link protocol, no QEMU
python3 tests/qemu_smoke.py build/tdosboot.img /srv/tdos/sys --restart
```

## tdfsd options

| Option | Meaning |
| --- | --- |
| `-c FILE` | configuration file (default `/etc/tdfsd.conf` if present) |
| `-l HOST:PORT` | listen address, default `127.0.0.1:7010` |
| `-s DIR` | directory holding `OSSLAVEx.SYS` |
| `-v`, `-vv`, `-vvv` | log requests, link events, every frame |
| `-t FILE` | append every frame to FILE |
