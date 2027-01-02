# tdfsd link protocol, version 3

The link carries TurboDOS network messages between one TurboDOS machine
(a QEMU PC, a 16550 UART) and the Linux server `tdfsd` (a TCP socket). It
is a point-to-point byte stream, so the protocol adds framing, a checksum,
acknowledgements and liveness detection. The TurboDOS message itself is
carried unchanged.

## Byte stuffing and framing

```
7E | type | seq | payload ... | crc-hi | crc-lo | 7E
```

* `7E` (FLAG) starts and ends every frame. Back-to-back frames may share one
  FLAG, and any number of FLAGs may appear between frames.
* Inside a frame, a data byte equal to `7E` or `7D` is sent as `7D`
  followed by the byte XOR `20`.
* The CRC is CRC-16/CCITT-FALSE (polynomial `0x1021`, initial value
  `0xFFFF`, no reflection, no final XOR) over the unstuffed `type`, `seq`
  and payload bytes. It is sent high byte first.
* A receiver drops a frame whose CRC is wrong, which is shorter than 4
  bytes (type, seq, CRC), or whose unstuffed length exceeds 196 bytes.

## Frame types

| Type | Name  | seq | Payload |
|------|-------|-----|---------|
| 0x01 | DATA  | bit 0: 0 or 1, alternating per direction; bits 7, 6, 5: see "ACK carried in DATA" | One TurboDOS message: the 11-byte header and body, exactly MSGLEN bytes (at most 184) |
| 0x02 | ACK   | seq of the DATA frame being acknowledged | none |
| 0x03 | HELLO | 0 = please answer, 1 = answer | version (1 byte, 3; boot loaders send 1), flags (1 byte), node address (2 bytes, little endian), boot id (4 bytes); from version 3 tdfsd adds the peer's node (2 bytes, see "Addressing") |
| 0x04 | PING  | 0 | none |
| 0x05 | PONG  | 0 | none |
| 0x06 | UNREACH | 0 | node address (2 bytes): that machine has gone. Version 3 only |

Unknown types are ignored.

## DATA and ACK (stop-and-wait)

* Each side keeps a transmit sequence bit, starting at 0. It sends one DATA
  frame and waits for the ACK with the same seq before sending the next.
  After an ACK it flips the bit.
* With no ACK after 500 ms the sender sends the same frame again. After 6
  sends without an ACK (3 s) the TurboDOS driver gives up and reports the
  peer as crashed. tdfsd goes on, every 2 seconds from then on, until the
  link starts over (see "Long pauses"). On Ethernet tdfsd sends the first
  three copies 80 ms apart and only then every 500 ms: a driver has room for
  one message, and a frame that finds it full is lost.
* The receiver remembers the seq of the last DATA frame it accepted
  ("none" after start-up or a peer restart). A DATA frame with that same seq
  is a duplicate: it is acknowledged again and discarded.
* A receiver acknowledges a new DATA frame only once it has stored it. If it
  has no free buffer it sends nothing, and the sender's retry is the flow
  control.

## ACK carried in DATA (version 2)

A TurboDOS exchange is a request and its reply, so in version 1 every
exchange cost four frames: request, ACK, reply, ACK. Between two version 2
sides (each has seen the other's HELLO with version 2 or more) a DATA frame
may carry the ACK of a DATA frame going the other way, in its seq byte:

| Bit | Meaning |
|-----|---------|
| 0   | this frame's sequence bit |
| 5   | the sender has more DATA queued: acknowledge this frame at once |
| 6   | the seq being acknowledged (valid when bit 7 is set) |
| 7   | this frame also acknowledges a DATA frame |

* A receiver acts on bits 7 and 6 exactly as on an ACK frame, before it
  looks at the DATA itself. Only an ACK that has not been sent yet is carried
  in this way.
* tdfsd answers most requests at once, so it carries the ACK in the reply.
  If a request produces no reply straight away (it waits for a lock or for a
  record in a FIFO, for example), tdfsd sends a plain ACK.
* The TurboDOS drivers hold an ACK for up to 2 ticks (40 ms) so that the next
  request can carry it, and send a plain ACK after that. A DATA frame with
  bit 5 set, or a duplicate, is acknowledged at once. tdfsd sets bit 5 when it
  has more messages queued for that link, as when it sends a program in
  several records.
* A version 1 side never sets bits 5-7 and is always sent plain ACKs. The
  boot loaders are version 1.

An exchange now costs two frames: request (carrying the ACK of the previous
reply) and reply (carrying the ACK of the request).

## HELLO and peer restarts

* Each side picks a boot id when it starts (tdfsd: random, and its own for
  every link; TurboDOS: from the PIT counter and the CMOS clock). It sends HELLO with seq 0 when it starts
  and when a TCP connection opens, and repeats it every second until it gets
  any HELLO back.
* A side receiving HELLO with seq 0 answers with HELLO seq 1.
* When a HELLO carries a boot id different from the last one seen from that
  peer, the peer has restarted. The receiver then sets its "last accepted
  seq" to none and its transmit seq to 0, and discards any DATA frame it was
  retrying. tdfsd drops every session of that link; the TurboDOS driver
  reports the peer as crashed once.
* tdfsd ignores DATA on a new link until the peer's HELLO has come, for at most
  1.5 seconds. After a restart of tdfsd such a frame is a request from before,
  sent again. The driver sends it once more after the crash report; an answer
  that came before the report would be taken as the answer to a later request,
  and a program would read the wrong records. A boot loader that does not
  answer HELLO is served after that time.
* The boot loader BOOTSER sends HELLO too, with its own boot id, so the
  operating system that follows it is seen as a restart.

## Long pauses

A machine or tdfsd may stand still for many seconds and then go on where it
was: a paused or snapshotted VM, a stalled disk. Each side then still has its
sequence bits, but the other side may have given up in the meantime. Two rules
keep a program from getting no answer, or the answer to another request:

* **Whoever forgets the state of a link takes a new boot id.** The peer then
  forgets its own state too, and TurboDOS ends the requests that wait. tdfsd
  used to forget a link after 8 seconds of silence and kept its boot id, so
  the driver could take the next answer for a duplicate and discard it.
* **An answer to a request that was given up is not sent.** A driver that gave
  up keeps its sequence bit and uses it for the next request; NETMGR gives an
  answer to whoever asks next with the same process id. So a late answer would
  be taken as the answer to that next request.

For this tdfsd does the following, with any driver of version 2 or later:

* It keeps the state of a silent machine, its open files and its locks for
  `silence` seconds (tdfsd.conf, default 120), and goes on sending PING and
  the message that waits for its ACK. A machine that other machines send
  requests to, and a tdfsd on the other end of an uplink, get 8 seconds as
  before: somebody waits for them.
* It reads everything that has arrived before it executes a request, and again
  before it answers one that took long. The request has been given up when it
  has come 6 times, or when another message follows with the same sequence bit.
* To start a link over, it drops the sessions and what is queued, takes a new
  boot id and ignores DATA and ACK. Half a second after it hears the peer
  again it sends HELLO with seq 0, every second until the answer with seq 1.
  The half second lets the driver hand TurboDOS a message it already holds;
  otherwise that message would come after the crash report.

What tdfsd cannot see is a frame that is held up between the two sides, in the
network or in the virtual machine's network card, while both go on. If the
driver gives a request up, sends the next one, and only then the copies of the
first one arrive, tdfsd may have answered the first one by the time it sees the
second. Only the driver can prevent that, by taking a new boot id itself when
it gives up, and ignoring DATA until tdfsd has answered its HELLO.
The drivers do not do this yet.

Between two tdfsd servers on one Ethernet segment both need this version: an
older one that forgets the link keeps its boot id, as before.

## Polled peers (HELLO flags bit 0)

A peer that runs the link only while it has a request of its own in
progress sets bit 0 of the HELLO flags byte. TurboDOS/PC over a DOS packet
driver (TPCPKT) does this: between DOS calls nothing on the PC reads the
network. tdfsd then never sends PING to that peer and never treats its
silence as a restart; the peer's next HELLO with a new boot id still
resets the link. A message that has no ACK is sent until then, however long
that takes. The peer itself still sends PING while it waits for a
reply.

## PING and PONG

* A side that has received nothing for 2 seconds sends PING; the peer answers
  PONG. Any valid frame counts as traffic.
* After 3 PINGs with nothing received (about 8 seconds), a TurboDOS driver
  treats tdfsd as gone, in the same way as a restart. tdfsd waits longer for
  most machines (see "Long pauses").
* A TCP disconnect on the tdfsd side ends the link at once.

## Addressing

Every machine tdfsd serves is on one TurboDOS circuit: the high byte of
tdfsd's own address (`node`, default `0x0101`, so circuit 01). tdfsd is the
switch of that circuit. TurboDOS itself routes only by circuit (NETMGR looks
the MSGDID high byte up in `CKTAST`) and leaves delivery to the right node to
the circuit driver; the drivers send everything to tdfsd, and tdfsd delivers.

### How a machine gets its node

The node is settled by HELLO. The flags byte has four bits:

| Bit | Name | Meaning |
|-----|------|---------|
| 0 | POLLED | see "Polled peers" |
| 1 | ASSIGN | the peer has no node of its own and asks tdfsd for one |
| 2 | SERVER | the sender is a tdfsd server, not a TurboDOS machine |
| 3 | CTRL | the sender is (or probes as) the segment controller |

* **ASSIGN set**: tdfsd gives the peer, in this order, the node a `peer`
  line in tdfsd.conf pins to its identity, the node it had before (the
  `nodefile`), or the lowest free node in the `assign` range (default
  `0x0120-0x01FE`). The identity is the MAC address for Ethernet and the
  device path for a serial line. A TCP peer has none, so it just gets the
  next free node. Nodes handed out are written to `nodefile`, if one is
  set, so a machine gets its node back after a reboot or a tdfsd restart.
* **ASSIGN clear and a node other than `0x0100`**: the peer claims that
  node (a master whose `.PAR` sets it, or a serial slave whose driver has
  its node patched in). tdfsd accepts it unless another link holds it; then
  it logs the conflict and the link stays private.
* **ASSIGN clear and node `0x0100`**: a version 2 driver. The link stays
  private, exactly as before: every message on it is for tdfsd, whatever
  its MSGDID, and no other machine can reach it.

From version 3, tdfsd's HELLO carries two more bytes after the boot id: the
node it has settled for this peer, 0 while there is none or the link is
private. tdfsd sends a HELLO with seq 1 whenever that node changes, also when
the peer's HELLO did not ask for an answer. The driver stores the node in its
own `CKTAST` entry before it lets NETREQ send a request: NETREQ stamps that
address into MSGSID and MSGOID, and the reply mailbox is keyed on it.

### Routing

A message on a link with a node goes by its MSGDID:

* tdfsd's own node, `0x0100`, or another circuit: tdfsd serves it, as
  before.
* Another node on the circuit with a live link: tdfsd passes the message to
  that link unchanged, requests and replies alike (T-function 41 with
  CH = -2, remote drives, printers, queues). The DATA frame is acknowledged
  on the incoming link once it is queued.
* No live link with that node, a request for a polled peer (which never
  serves requests), or `route = tdfsd-only` in tdfsd.conf: tdfsd answers a
  request with the reply TurboDOS gives itself when a machine has no NETSVC
  (NETMGR `NOSVC`): the request sent back as a reply from the node it was
  for, with the continuation bit clear and AL = 0xFF. A reply for such a
  node is dropped. A reply cannot race the requester the way a crash report
  could: NETMGR keeps a reply that arrives before anyone waits for it.

When a link with a node goes away (disconnect, restart, silence), tdfsd
sends UNREACH for that node to every other version 3 peer with a node. The
driver reports that node as crashed (A = -1, DE/DX = the node), so TurboDOS
on each machine ends requests still waiting on it and cleans up after it.
UNREACH is not acknowledged, so it overtakes the messages that still wait to
be sent to that peer. tdfsd takes those from the lost node out of the queue
first: an old answer after UNREACH could be taken for the answer to a later
request. One message may already be on its way and still arrive.

A version 3 peer may send UNREACH too. The master of PC SMP TurboDOS
(`pcsmp/` in TurboDOS86) does so for the node of an application processor
that it starts again. tdfsd then drops what it keeps for that node on that
link: sessions, open files, locks and current directories. Without it the
node would come back in the directory it was in, and its master would look
for `OSSLAVEx.SYS` there. T-function 0 does not do this: it ends one
process, and the current directories belong to the node.

tdfsd keys its own sessions by link as well as by originator, so private
links may all keep using `0x0100`.

## Files with long names

### Short names for long ones

A name that doesn't fit 8.3 gets a short one for programs with FCBs. It is
calculated from the name alone:

1. FNV-1a, 64 bits, over the bytes of the name as it is on the host (UTF-8).
   Then the upper 32 bits are XORed into the lower ones.
2. The result modulo 36^5, as five digits `0` to `9`, `A` to `Z`.
3. The first two characters of the name that an FCB can have, in capitals, `_`
   where there are fewer, then `~` and the five digits. The extension is the
   first three such characters behind the last period.

`This is a really long filename.txt` is `TH~71T37.TXT`. This never changes.

A name that fits 8.3 is its own short name. Where two files of a directory have
the same one, a file whose name fits wins. Without such a file nobody can say
which is meant: neither is shown or opened. A file that no FCB can name is still
there for LONGNAME. Names of two files that differ in capitals only follow the
same rule, and the one in capitals wins.

FCB functions show such files only on a drive with ` long` in tdfsd.conf. GETCWD and
CHDIR of FATDIR use the short names of directories on every drive.

### The module LONGNAME

Files and directories by path. T-function 41 with BL = 0 and `LONGNAME` in the
record returns the base in BL, as for FATDIR: 10h. An older tdfsd says 0FFh in AL. The functions are
base + 0 to 17, with 10h + the drive (0-15) in CH and the record of 128 bytes in both
directions. AL is 0, an error number of Linux, or:

| AL | |
|---|---|
| 1 | NEXT: no more entries |
| 76 | the name fits two files that differ in capitals only |
| 0FEh | parts of the path are missing, after a restart of tdfsd: send it again from the start |
| 0FFh | no such function |

| | Function | Request | Reply |
|---|---|---|---|
| 0 | PUT | [0-1] offset in the text, [2] length, [4...] up to 124 bytes of it | |
| 1 | OPEN | path | [0-25] file, attributes; [32-39] size |
| 2 | DIROPEN | path | [0-24] listing |
| 3 | NEXT | [0-24] listing, [28-31] index, 0 at first | entry, [28-31] next index |
| 4 | DIRCLOSE | [0-24] listing | |
| 5 | STAT | path | entry |
| 6 | STATH | file | entry of an open file |
| 7 | NAME | [0-1] offset | 128 bytes more of the last name or path that was sent |
| 8 | DELETE | path | |
| 9 | RENAME | old path, 0, new path | |
| 10, 11 | MKDIR, RMDIR | path | |
| 12 | CHANGE | path, [6...] change | |
| 13 | CHDIR | path; BH = 1 if it begins with `/` | the short path as an entry has a name |
| 14 | GETCWD | | the long path as an entry has a name |
| 15 | READ | file, [25] length up to 96, [26-31] position | [25] length, [32...] data |
| 16 | WRITE | file, [25] length, [26-31] position, [32...] data | |
| 17 | SETLEN | file, [26-31] new length | |

Numbers have the low byte first.

**A request with a path:** [0-1] length of the whole text, [2] user area, [3] user
area of the new name (RENAME), [4] sharing: the modes of an FCB, [5] flags, [16...] the last 112 bytes of the
text. What is before them goes ahead with PUT. A path has at most 1,023 bytes. It is UTF-8,
with `/`, `.` and `..`, and begins in the current directory of the process, or
with `/` in the root. Periods and spaces at the end of a name don't count.
User areas 1 to 31 have no directories, and their own directories in the root are neither listed
nor found. Flags: 1 make the file if it isn't there, 2 it may not be there, 4 empty it, 8 don't look
for a Global file of user 0.

**How a name is found:** as it is written, then without regard to capitals (two matches are
error 76), then as a short name. A new name is stored as it was typed.

**A file** is its name in an FCB, the user area, and bytes 12 to 24 of the FCB, with the token of
tdfsd. C33 and C34 take the same token and are the way to move whole records: READ and
WRITE are for what doesn't fit them. C16 closes the file, and so does the end of the process.
After a restart of tdfsd the file is opened again, as with an FCB.

**An entry:** [0-7] size, [8] attributes, [10-11] and [12-13] date and time of the last change as FAT has
them, [14-24] short name, blank if it has none, [26-27] length of the name, [32...] the first 96
bytes of it. NAME returns the rest. Attributes: 01h read-only, 02h hidden (f3, or a name
that begins with a period), 04h Global, 10h directory, 20h archive (**clear** when t3 is set), 40h
FIFO, 80h f2 (a sub-directory of TurboDOS/PC).

**A change:** [6] which count: 1 attributes, 2 last change, 8 last access; [7] attributes; [8-9] and
[10-11] date and time of the last change; [12-13] date of the last access.

A listing is made by DIROPEN and doesn't change. What the requester sends back for it holds its
number, the user area and the inode of the directory, so a tdfsd that has started again makes the
same list, in the order of the names, and goes on at the index. A process can have 16 of them, and they end
with the process. RENAME never replaces a file. A file that only the same process has
open can be renamed, and stays open. An open file can't be deleted.

## Slave download

A diskless TurboDOS slave is booted with the download exchange that TurboDOS
masters already implement (NETSVC `SVDNLD`):

1. The boot loader sends a request with MSGLEN 12: the 11-byte header (MSGPID,
   MSGOID and MSGFCD zero) and a 1-byte body holding the download suffix
   character, for example `Q`.
2. tdfsd replies with MSGLEN 0x8B: the header and the next 128-byte record of
   `OSSLAVEQ.SYS`.
3. The loader repeats the request until it gets a reply with MSGLEN 12. That
   reply's body byte is the system drive (0 = A), which the loader passes to
   the operating system in AL.

A request whose body byte is below 0x20 asks for the suffix instead (as the
IMS ARCNET loader does with body byte 5). tdfsd answers with MSGLEN 12 and its
configured default suffix in the body.

The loader stores the records from segment 0x0050 offset 0 upward and then
jumps to 0050:0000.

## Ethernet

The NE2000 driver CKTNE2 (system suffix N) carries the same frames in raw
Ethernet frames instead of a byte stream:

```
dest (6) | source (6) | 88 B5 | length (2, little endian) | type | seq | payload | padding
```

* EtherType `0x88B5` (IEEE "local experimental"). The frame is padded to the
  Ethernet minimum of 60 bytes; `length` is the payload length, so padding is
  never mistaken for payload.
* There is no byte stuffing and no CRC-16: Ethernet has its own frame check.
* Frame types, sequence numbers, ACK, HELLO, PING and their timers are
  as above, except that tdfsd resends sooner at first (see "DATA and ACK").
  Each Ethernet frame holds one link frame.
* The TurboDOS side sends HELLO to the broadcast address until a frame from
  tdfsd arrives, and from then on sends to that frame's source address.
  A controller only broadcasts startup probes; it answers each peer at the
  peer's own address. A member broadcasts HELLO until the controller answers,
  and ignores broadcast frames from other machines.
  So the boot loader and the drivers take only frames addressed to their
  own MAC address, and ignore broadcasts. Otherwise one slave's broadcast
  HELLO would make another slave on the same segment take it for tdfsd.
* tdfsd treats every source address (and, for UDP, every source socket
  address) as its own link, so several machines share one Ethernet port.

tdfsd reaches the frames in one of three ways:

* `ether = udp:HOST:PORT`: each Ethernet frame is one UDP datagram, which is
  what QEMU's `-netdev dgram` sends and expects. tdfsd's address is the `mac`
  setting (default `02:00:54:44:46:53`).
* `ether = mcast:GROUP:PORT`: each Ethernet frame is one UDP multicast
  datagram, matching QEMU's `-netdev socket,mcast=GROUP:PORT`. Multiple VMs
  and multiple tdfsd instances on the same group share a virtual hub.
* `ether = IFNAME`: an AF_PACKET socket on a real interface (needs
  CAP_NET_RAW), using the interface's own address. This is the path for a
  real PC with an NE2000-compatible card on the same Ethernet segment.

### Ethernet in UDP (CKTW53)

`CKTW53`, the driver for the S-100 card with a WIZnet W5300, sends these same
frames in UDP datagrams to `ether = udp:HOST:PORT`, over a real network. So
does CKTW55 in the RomWBW repository. The chip does IP, ARP and the UDP
checksum. HELLO goes to tdfsd's IP address with the broadcast MAC address in
the frame; the driver takes only datagrams that come from that address and
port, with its own MAC address in the frame. tdfsd needs no root rights for
this, and the machines may be on different networks.

A board may have no clock to make a new boot id from. CKTW53 therefore says
HELLO with one boot id, waits for the answer, changes the id and says HELLO
again. Whatever id tdfsd knew, it sees a change and drops the old sessions; its
log shows one "restarted" line at each start.

### Multiple servers on one Ethernet segment

More than one tdfsd may share an Ethernet segment (`mcast:` or `IFNAME`).
Exactly one is the **controller** (`controller = yes`, the default); the
others are **members** (`controller = no`).

* **Controller startup probe:** Before serving any peers on a shared-medium
  Ethernet port, a controller broadcasts `probe` (default 3) `HELLO seq 0`
  frames with `SERVER|CTRL` set, 500 ms apart. If an active controller
  answers (`HELLO seq 1` with `CTRL`), the new controller logs the conflict
  and exits with status 1. If two controllers probe at the same time (or meet
  after a partition heals), the lower MAC wins and the higher MAC exits.
* **Controller runtime:** Once live, the controller answers `CTRL` probes
  with `HELLO seq 1` (`SERVER|CTRL`) without creating a peer link or
  assigning a node. It remains the sole authority for node assignment,
  `nodefile`, boot-loader downloads, and switching messages between nodes.
* **Member:** A member must configure a fixed `node` (not `0xXX00`). It
  never answers broadcast HELLOs from slaves or boot loaders. Instead, it
  maintains a single uplink link per Ethernet port: it broadcasts
  `HELLO seq 0` with `SERVER` set (claiming its configured `node`), locks
  onto the MAC of the answering controller (`CTRL` flag set), and serves its
  drives to any machine whose `.PAR` addresses its node (routed through the
  controller). When `UNREACH` arrives from the controller for a lost node,
  the member drops file/print sessions owned by that node. If the controller
  goes silent for 8 seconds, the member drops uplink sessions and resumes broadcasting
  HELLO.
* **Member's second circuit:** If a member also serves local TCP or serial
  links, those links live on a separate second circuit (`local_node`,
  defaulting to the next circuit, e.g. `0x0201` when `node = 0x0102`), with
  its own `assign` range and `nodefile`. Messages between local links route
  within the second circuit; messages between the second circuit and the
  Ethernet segment's circuit are forwarded over the uplink.

The NE2000 slave can boot over the serial link (BOOTSER with suffix N) or
over Ethernet (BOOTNE, the same loader built with `-DNE2K`), which sends the
download exchange in Ethernet frames. CKTVIO (virtio-net, suffix V) uses
the same frames, each preceded in memory by the 10-byte virtio-net header;
its slave boots over serial or over virtio-net (BOOTVE, the loader built
with `-DVIRTIO`). CKTW53 (suffix 5) has BOOTW53, built with `-DW5300`.
