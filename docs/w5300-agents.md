# W5300 S-100 card: notes for agents

For a coding agent (or a programmer) who has to bring the card up, port the
driver to another board, change it, or find a fault. The guide for people is
[w5300.md](w5300.md): follow its order (switches, tdfsd, `W53TEST`, link) with your
user, and don't repeat its steps from memory. The frames are in
[link-protocol.md](link-protocol.md), "Ethernet" and "Ethernet in UDP (CKTW53)".

## Rules

1. **Never call the driver or a card good without `W53TEST` part 4.** Parts 1 to 3
   pass on a card that loses bytes. On such a card files are damaged silently and
   TurboDOS crashes: UDP's checksum is checked by the chip, before the bytes
   cross the bus.
2. **You can't move cards, jumpers or switches.** Ask the user for one change at a
   time, with the power off, and ask for the full output of `W53TEST` after it.
   Write down switch settings, slot and output together.
3. **Don't write to the user's disks without asking.** Install a new system file
   under a new name, beside the one that works.
4. Say what you ran on the card, what in QEMU, and what you only read. As of the
   first version nothing here had run on a real card.
5. Read the TurboDOS 8086 Implementor's Guide, chapters 2 (Patch Points), 4 (Poll
   Routines) and 5 (Driver Interface) before you change the driver or a
   `.GEN`/`.PAR` file.

## Files

| File | What it is |
|---|---|
| `turbodos/CKTW53.A` | circuit driver: `CKTIN_`, `CKTDR_` and the patch points |
| `turbodos/OSMAST5.GEN/.PAR` | example: a system with its own disks plus the card |
| `turbodos/OSSLAVE5.GEN/.PAR` | diskless slave (PC console, clock and memory table) |
| `boot/bootser.asm`, `%ifdef W5300` | network boot loader BOOTW53 |
| `tests/w53test.asm` | check program `W53TEST.CMD` |
| `tests/w53echo.py` | its partner on Linux, UDP port 7013 |
| `scripts/patch-w53.py` | shows and sets the addresses in a `.SYS`, `.CMD` or boot image |
| `tests/qemu-w5300/` | model of the card for QEMU, and its build script |
| `scripts/make-w53-zip.sh` | the zip package for users of the card |

## The card as software sees it

Eight ports from the base (default 0x300). Always byte `IN` and `OUT`. The even
port holds the high byte, and the high byte goes first, for reads and writes.

| Offset | Register |
|---|---|
| +0, +1 | MR, mode register |
| +2, +3 | IDM_AR, address of the register to use (bit 0 is ignored) |
| +4, +5 | IDM_DR, its data |
| +6 | don't touch: it selects the chip too |
| +7 | card status, reads F0 |

* After a reset write MR = 0x3C01: indirect mode (bit 0), data hold time on
  (bit 10, needed on this card), write fetch delay at its longest. Until then +2 to
  +5 mean something else.
* Software reset: write 0x80 to +1, wait until bit 7 reads 0, write MR again,
  wait until register 0x0FE reads 0x5300.
* Set IDM_AR once and then read or write IDM_DR repeatedly for a FIFO.
* The chip has no EEPROM. MAC and IP address come from software at each start.

Socket 0 registers in use: Sn_MR 200, Sn_CR 202, Sn_IMR 204, Sn_IR 206, Sn_SSR 208,
Sn_PORTR 20A, Sn_DPORTR 212, Sn_DIPR 214/216, Sn_TX_WRSR 220/222, Sn_RX_RSR 228/22A,
Sn_TX_FIFOR 22E, Sn_RX_FIFOR 230. Common: IMR 004, SHAR 008-00C, GAR 010/012, SUBR
014/016, SIPR 018/01A, IDR 0FE.

* Sn_IR shows only events that Sn_IMR enables. The driver enables them there and
  leaves IMR at 0, so that /INT stays idle.
* Received datagram in the FIFO: IP address (4), port (2), length (2), high byte
  first, then the data, padded to an even length. Read it all, then RECV.
* To send: port and address, the words into the FIFO, the exact byte count into
  Sn_TX_WRSR, SEND, and wait for SEND_OK (10) or TIMEOUT (08, no ARP answer) before
  the next one.

Known hazards of the hardware:

* **Slipping FIFO.** The card's logic makes the read strobe from the bus signal
  pDBIN alone. In a slot far from the CPU a FIFO read could end late after a low
  byte of FF, and the next word was lost. Delays between the reads did not help;
  the slot next to the CPU did. Software can't repair it. The driver only gets the
  FIFO back in step (it reopens the socket when a header makes no sense or tdfsd
  stops answering).
* **Mode register reads 3A03, id never 5300**: an open D1 trace, once.
* **/INT is driven, not open collector**: never share its VI line.
* Someone may tell you the centre pin of K2 is ground. In the schematic it drives
  the module's reset. Leave K2 fitted.

## How the driver works

* `CKTIN_` runs in HDWNIT with interrupts off. It links a poll routine; that
  routine reads frames, answers HELLO and PING, sends ACKs and watches the peer.
  `CKTDR_` follows the guide: CL=0 receive, CL=1 send, AL=-1 and DX = node after a
  crash.
* From the board it needs only `TICCNT#` counting (so `DLYTIC#` called at 50 to 60
  Hz). It uses no PC hardware and no 80186 instruction.
* `TXBUSY` keeps the poll routine and a sender apart. No interrupt routine touches
  the chip, so the chip is used with interrupts on.
* **Two HELLOs.** Without a clock chip the boot id could be the same as at the last
  start, and tdfsd would keep old files open. So the first HELLO's answer is only
  taken as a sign of life; the id then changes and HELLO is said again 0.2 s later.
  tdfsd logs one "restarted" line for it. Keep this if you change the start-up.
* It takes a frame only from `PEERIP`:`PEERPT`, for its own MAC address, with a
  length that fits.
* No card or no server: `W5UP` or `PEERUP` stays 0, drives of tdfsd give an error,
  the rest of the system runs. It looks for the card again every second.
* The frame logic (FRAMEIN, FDATA, FACK, FHELLO, TIMERS, SNDCTL, PIGGY, SEND) is
  the one of `CKTNE2`. A protocol change goes into all of them.

Patch points: `W5BASE`, `W5TAKE`, `W5MAC`, `W5IP`, `W5MASK`, `W5GW`, `W5PORT`,
`PEERIP`, `PEERPT`, `PEERAD` (0x0101), `HELNOD`. The block from `W5MAC` to `W5BASE`
follows the text `W53CONF:`, which `patch-w53.py` looks for: keep text and order.

## Adding it to a board

Ask the user for the `.GEN` and `.PAR` file of the system that runs now, and for
the source of its `HDWNIT`. Then:

1. Find out the package. STDSINGL and STDSPOOL have no network: change to STDMASTR.
2. `.GEN`: add `NETREQ`, `NETLOD`, `MSGFMT` (masters), `NETFWD`, and `CKTW53`.
3. `HDWNIT`: `CALL CKTINA#` after the console is initialised (`CKTINB#` if another
   circuit driver stands before it in the `.GEN`).
4. `.PAR`: `NMBCKT`, `CKTAST`, `HELNOD`, `DEFDID`, `DSKAST` and the `W5` lines, as in
   `OSMAST5.PAR`. **Every entry of `CKTAST` up to `NMBCKT` must name a driver**:
   TurboDOS starts a receive process for each, and an entry with address 0 makes it
   jump to 0.
5. `DEFDID` = the machine's own node, or a machine with disks won't start while
   tdfsd is down.
6. A fixed `HELNOD` must equal the node in `CKTAST`. With `HELNOD = (0x0100)` tdfsd
   assigns a node and the driver writes it into `CKTAST` (used by OSSLAVE5).
7. Memory: `OSMLEN` must have room for the network's buffers; `OSMAST5` uses 24 KB.
   Check that the system still fits below its memory table.

## Boot loader

`boot/bootser.asm` with `-DW5300` is a PC boot sector. For another board keep the
W5300 part and the protocol and replace these:

| PC part | Replace with |
|---|---|
| INT 13h at `start` (reads 4 sectors to 9000:0000) | whatever puts the 2 KB image at `RUNSEG`:0, or nothing in a ROM (then move `TXB`, `RXB`, `EFB` and the variables to RAM) |
| `uart_init`, `uart_put`, `putc1` (COM1 at 3F8) | the board's console output, or a plain `ret` |
| `ticks` (BIOS count at 0:046C, 18.2 Hz) | a counter that runs at about that rate |
| ports 70, 71, 43, 40 at `hello` (boot id) | any value that changes from start to start |
| `RUNSEG` 9000, `LOADSEG` 0050 | RAM that is free; `LOADSEG` must match the first region of `MEMTBL` |

The addresses are at fixed offsets of the 2 KB image (2012 to 2039);
`patch-w53.py` sets them. The loader leaves them in the chip, where `CKTW53` takes
them over when `W5TAKE` = 0xFF. Other builds of `bootser.asm` must stay byte for byte
the same: keep changes under `%ifdef W5300`.

## tdfsd's side

`ether = udp:ADDRESS:7011`, with the address the card talks to, not 0.0.0.0: the
driver checks where an answer comes from. Every source address and port is a link of
its own. `-v` logs requests, `-vv` more, `-t FILE` writes every frame with a time.
There is no authentication: limit the port with the firewall.

Reading the log:

| tdfsd shows | Meaning |
|---|---|
| nothing | no frame arrives: address, firewall, ARP, or the driver's init was never called |
| "peer ... up", then "restarted" within a second | normal start |
| "restarted" again and again | the machine resets, or two machines share a MAC address |
| "resend" often | frames get lost, or the machine is too busy to poll |
| "peer silent" | no answer to PING: machine down, or TurboDOS has crashed |

## Tests

They need the TurboDOS tools (see README.md, "Building") and a QEMU with the card
model, built once from the QEMU source (8.2.2 was used):

```sh
tests/qemu-w5300/build.sh /path/to/qemu-8.2.2
export QEMU=/path/to/qemu-8.2.2/build/qemu-system-i386 EMU=/path/to/emu2
for s in Q 5; do scripts/sysgen.sh TOOLDIR $PWD/build $s; done
for s in Q 5 W53; do scripts/build-boot.sh build $s; done
tests/build-cmd.sh w53test
python3 tests/test_w53test.py CMDDIR                # W53TEST on a good, a bad and no card
python3 tests/qemu_gate8.py TOOLDIR CMDDIR          # OSMAST5 with a disk of its own
python3 tests/qemu_gate.py CMDDIR --w5300           # commands, 600 KB copies; serial boot
python3 tests/qemu_gate.py CMDDIR --w53boot         # the same, booted over the card
python3 tests/qemu_gate3.py TOOLDIR --w53boot       # two machines, locks
python3 tests/qemu_gate5.py TOOLDIR --w53boot       # machines call each other
python3 tests/qemu_gate6.py CMDDIR --w5300          # boot id, pause of tdfsd
python3 tests/qemu_gate7.py TOOLDIR CMDDIR --w53boot   # ATTACH
W53PROPS=,loss=300 python3 tests/qemu_gate.py CMDDIR --w53boot   # one datagram in 300 lost
```

The model prints a line "w5300: ..." for each thing a real chip would not
forgive. There must be none, except with `slip`. It is written from
WIZnet's published driver code and notes on one card, not from measurements, so it
can be wrong where the chip is surprising.

## Not done

* No run on a real card yet.
* Interrupts: the driver polls. The chip can wake a system through /INT if that is
  ever wanted; a driver interrupt routine must follow chapter 4 of the guide.
* A checksum in the frames, which would find bytes lost between the chip and the
  CPU. It needs a small addition to tdfsd and the link protocol.
