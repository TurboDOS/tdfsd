# Using a machine's console from Linux: ATTACH and tdattach

`tdattach` shows the console of a TurboDOS machine in a Linux terminal and
types on it. It needs no telnet port, serial cable or screen: it joins tdfsd
as one more machine and calls the module ATTACH in the other machine with
T-function 41. The machine's own console keeps working meanwhile, and both
see everything.

ATTACH was written in 1985 by Lodden Technology, Ltd., for System Manager.
`turbodos/ATTACH.A` is version 2 of its 8086 module. `tdattach` also works
with the old module (V1.2), without what is new in version 2.

## Putting ATTACH into a system

It is not in the systems this repository builds, because it lets every
machine on the network use the console. Two lines add it:

| File | Line |
| --- | --- |
| `OSSLAVEx.GEN`, after `USRSUP` | `ATTACH` |
| `OSSLAVEx.PAR` | `CONAST = 0,(ATTACH)` |

Then run `scripts/sysgen.sh` as usual. The system grows by about 1 KB. The
system also needs USRSUP and NETSVC, which the slaves here have.

ATTACH stands in for the console driver in CONAST and passes everything on
to the real one, `CONDRA`. The first byte of CONAST is still the channel for
that driver. ATTACH serves one console.

`ATTTMO` is a patch point: a client that has not called for that many clock
ticks is detached (default 500, 10 seconds at 50 Hz; 0 means never).

## tdattach

It is a Python 3 script without other requirements.

```sh
scripts/tdattach 0121                     # use the console of node 0121
scripts/tdattach -c 'DIR A:' 0121         # type a line, print the answer, end
scripts/tdattach --status 0121            # is somebody attached?
scripts/tdattach -n 3 0329                # session 3 of a machine with several
```

The node is hexadecimal, as in `.PAR` files, or a circuit letter and a decimal
number, as with ATTACH.COM: `B33` is `0121`. tdfsd logs the node of every
machine that connects (`is node 0x0121 (assigned)`); a `peer` line or
`nodefile` in tdfsd.conf keeps it the same.

If it does not connect:

* `cannot reach tdfsd ... Connection refused`: that tdfsd takes no TCP
  connections. Set `listen = 127.0.0.1:7010` in its configuration and restart
  it. The restart interrupts every machine it serves.
* `no machine 0332`: no machine has that node, or its system lacks NETSVC.
  Look for `is node` in tdfsd's log, and don't convert the number: node `0320`
  is `D32` in the letter form, not `0332`.

| Option | Meaning |
| --- | --- |
| `-s HOST:PORT` | tdfsd's TCP address (its `listen`), default `127.0.0.1:7010` |
| `-c LINE` | type LINE and Return, print what comes until the next prompt. May be repeated |
| `-p REGEX`, `-t SEC` | with `-c`: what a prompt looks like at the end of the output (default the TurboDOS prompt, such as `0A}` or `0C>`), and how long to wait for it (60 s) |
| `--status` | only say whether somebody is attached, and which node. With several sessions: list them |
| `-f` | end the session of whoever is attached, then attach. With several sessions: take the one of `-n` from whoever has it |
| `-n N`, `--new`, `--as NAME` | see [Machines with several sessions](#machines-with-several-sessions) |
| `-e KEY` | the escape key, default `^]` |
| `-b KEY` | what the Backspace key types, default `^H`. `-b ^?` sends DEL, for programs that want it |
| `--attention KEY` | the attention key of a machine with the old module, default `^S` |

The Backspace key of a Linux terminal sends DEL (7FH). tdattach sends Ctrl-H
(08H) in its place, because some CP/M programs take DEL for a teletype's rubout:
MBASIC prints the deleted characters again instead of erasing them. The
TurboDOS prompt takes either.

On a terminal every other key goes to the machine unchanged, except the escape
key, Ctrl-]:

| Keys | Meaning |
| --- | --- |
| Ctrl-] `a` | attention: drops what was typed ahead and stops the program at the machine's own attention character. Then Ctrl-C aborts and Ctrl-Q goes on, as on any TurboDOS console |
| Ctrl-] `l` | lock the machine's own console until you detach: it shows nothing and takes no input |
| Ctrl-] `d` | detach |
| Ctrl-] Ctrl-] | send Ctrl-] itself |

The exit status is 0, or 1 when something went wrong, for example when there
was no prompt in time.

## Machines with several sessions

The Min-eZ system `TDATT` (`Min-Ez/` in TurboDOS/TurboDOS_Z80) has sessions
without a terminal, only for people who attach. Its module `EZATT` takes the
place of ATTACH and has version 3 of the calls.

* `tdattach NODE` goes back to the session you left, or else gives you the first
  free one. It finds yours by your name: your login, or `--as NAME`, of which 8
  characters count. `--new` gives a free one in any case, `-n N` session N.
* After Ctrl-] `d`, or when the connection is lost, the session goes on, with
  the program that runs in it. The last 255 characters of output wait for you.
* It is free for others after `LOGOFF`, when nobody is attached. Until then
  another name gets it only with `-f -n N`. The name is no protection, because
  `--as` takes any: log off when you are done.
* There is no local console, so Ctrl-] `l` does nothing.

## TurboDOS-Zig

There the program `ATTACHD` is the module, a service that is off until the services file
starts it (`docs/TURBODOS_ZIG_ATTACH.md` in TurboDOS/TurboDOS-Zig). It has sessions too, and
differs from `TDATT` in this:

* Each `tdattach` gets a new session, which begins with LOGON. When you have logged on, it
  offers you the sessions of that user id that go on. `-n N` goes to session N at once, and
  `--new` asks nothing. `--as` and `-f` have no effect.
* For a user with a password, `-c` needs a prompt that matches the questions as well:
  `-p '[0-9]+[A-P]}|: ' -c ann -c secret -c DIR`.
* `--status` tells no names.
* When the session ends (LOGOFF) or its user leaves it with Ctrl-S `D`, tdattach ends with
  status 0. With `-c` it does so only when the last command was `LOGOFF`: after any other the
  prompt was to come back.

## Who may attach

Nobody is asked for a password, except on TurboDOS-Zig, where every session begins with
LOGON. Whoever can open tdfsd's TCP port or runs a program on a machine of the network can
attach to every machine that has ATTACH, and is then logged on as whoever is logged on
there. Sessions of their own can start with LOGON, which asks for a password (`TDATT` does).
Nothing is encrypted. Keep `listen` on `127.0.0.1` (the default) or behind a firewall. The
local console does not
show that somebody is attached, but everything they do appears on it unless
they lock it.

## Behaviour to know about

* The machine keeps up to 127 characters of output for the client. When they
  are not fetched, the program waits. A client that dies stops it for at most
  `ATTTMO` ticks.
* Up to 127 characters can be typed ahead. More are refused, and tdattach
  sends them again.
* The screen from before the attach is not shown. Press Return for a prompt.
* `-c` types into whatever is running. It is meant for a machine that is at
  the prompt.
* `ATTACH.A` is for 1.43 and later (8086). The Z80 version is `ATTACH.MAC` in
  TurboDOS/TurboDOS_Z80.
* ATTACH.COM of System Manager calls the module only while its menu is closed.
  With this module, 10 seconds in its menu end the session; a larger `ATTTMO`
  gives more time.

## The calls

The header of `turbodos/ATTACH.A` describes the T-functions, that of `EZATT.MAC`
version 3.
When a session of TurboDOS-Zig has ended, function 1 answers FF with `END` and a zero in the
record, after the last output. The other modules leave the record as it was.
`tests/test_attach.py` tests tdattach against a simulated machine, and
`tests/qemu_gate7.py` tests both in QEMU.
