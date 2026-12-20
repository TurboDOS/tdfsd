"""Minimal implementation of the tdfsd link protocol, for tests.

It plays the TurboDOS side: it frames, acknowledges and checks frames
exactly as docs/link-protocol.md describes.
"""
import socket
import struct
import time

FLAG, ESC = 0x7E, 0x7D
DATA, ACK, HELLO, PING, PONG, UNREACH = 1, 2, 3, 4, 5, 6
HF_POLLED, HF_ASSIGN = 1, 2


def crc16(data):
    crc = 0xFFFF
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else (crc << 1)
            crc &= 0xFFFF
    return crc


def frame(ftype, seq, payload=b"", corrupt=False):
    raw = bytes([ftype, seq]) + bytes(payload)
    crc = crc16(raw)
    if corrupt:
        crc ^= 1
    raw += bytes([crc >> 8, crc & 0xFF])
    out = bytearray([FLAG])
    for b in raw:
        if b in (FLAG, ESC):
            out += bytes([ESC, b ^ 0x20])
        else:
            out.append(b)
    out.append(FLAG)
    return bytes(out)


def message(did=0x0101, pid=1, sid=0x0100, oid=0x0100, opr=1, lvl=0, fcd=0, body=b""):
    hdr = struct.pack("<BHBHHBBB", 11 + len(body), did, pid, sid, oid, opr, lvl, fcd)
    return hdr + bytes(body)


class Peer:
    def __init__(self, port, host="127.0.0.1", boot_id=0x12345678, node=0x0100):
        self.sock = socket.create_connection((host, port), timeout=5)
        self.buf = bytearray()
        self.frames = []
        self.txseq = 0
        self.boot_id = boot_id
        self.node = node
        self.last_rx_seq = None
        self.inbox = []

    def close(self):
        self.sock.close()

    def send_raw(self, b):
        self.sock.sendall(b)

    def send(self, ftype, seq, payload=b"", corrupt=False):
        self.send_raw(frame(ftype, seq, payload, corrupt))

    def hello(self, seq=0, boot_id=None, version=1, flags=0):
        if boot_id is not None:
            self.boot_id = boot_id
        self.send(HELLO, seq, struct.pack("<BBHI", version, flags, self.node, self.boot_id))

    def _parse(self):
        while True:
            try:
                start = self.buf.index(FLAG)
            except ValueError:
                self.buf.clear()
                return
            del self.buf[:start]
            # skip runs of flags
            while len(self.buf) > 1 and self.buf[1] == FLAG:
                del self.buf[0]
            try:
                end = self.buf.index(FLAG, 1)
            except ValueError:
                return
            body = self.buf[1:end]
            del self.buf[:end]
            raw = bytearray()
            esc = False
            for b in body:
                if b == ESC:
                    esc = True
                    continue
                raw.append(b ^ 0x20 if esc else b)
                esc = False
            if len(raw) < 4:
                continue
            if crc16(raw[:-2]) != (raw[-2] << 8 | raw[-1]):
                raise AssertionError("bad CRC from server")
            self.frames.append((raw[0], raw[1], bytes(raw[2:-2])))

    def recv_frame(self, timeout=3.0, auto=True):
        """Next frame. With auto, PINGs are answered and DATA is ACKed."""
        deadline = time.time() + timeout
        while True:
            while self.frames:
                f = self.frames.pop(0)
                if auto and f[0] == PING:
                    self.send(PONG, 0)
                    continue
                if auto and f[0] == DATA:
                    self.send(ACK, f[1])
                return f
            left = deadline - time.time()
            if left <= 0:
                return None
            self.sock.settimeout(left)
            try:
                d = self.sock.recv(4096)
            except socket.timeout:
                return None
            if not d:
                raise EOFError("server closed the connection")
            self.buf += d
            self._parse()

    def expect(self, ftype, timeout=3.0, auto=True):
        deadline = time.time() + timeout
        while True:
            f = self.recv_frame(max(0, deadline - time.time()), auto)
            if f is None:
                raise AssertionError("timed out waiting for frame type %d" % ftype)
            if f[0] == ftype:
                return f

    def handshake(self):
        f = self.expect(HELLO)
        assert f[1] == 0, "server HELLO should ask for an answer"
        self.hello(seq=1)
        return f

    def request(self, msg, timeout=3.0):
        """Send one DATA message, wait for its ACK and for the reply DATA."""
        self.send_msg(msg, timeout)
        r = self.recv_msg(timeout)
        if r is None:
            raise AssertionError("timed out waiting for the reply")
        return r

    def send_msg(self, msg, timeout=3.0):
        """Send one DATA message and wait for its ACK only; replies that
        arrive meanwhile are kept for recv_msg."""
        self.send(DATA, self.txseq, msg)
        deadline = time.time() + timeout
        while True:
            f = self.recv_frame(max(0, deadline - time.time()))
            if f is None:
                raise AssertionError("timed out waiting for ACK")
            if f[0] == ACK and f[1] == self.txseq:
                break
            if f[0] == DATA and f[1] != self.last_rx_seq:
                self.last_rx_seq = f[1]
                self.inbox.append(f[2])
        self.txseq ^= 1

    def recv_msg(self, timeout=3.0):
        """Next DATA message from the server, or None."""
        if self.inbox:
            return self.inbox.pop(0)
        deadline = time.time() + timeout
        while True:
            f = self.recv_frame(max(0, deadline - time.time()))
            if f is None:
                return None
            if f[0] == DATA and f[1] != self.last_rx_seq:
                self.last_rx_seq = f[1]
                return f[2]
