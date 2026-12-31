/*
 * link.c - framing, CRC, stop-and-wait DATA/ACK (ACK carried in DATA from
 * protocol version 2), HELLO and keepalive.
 * See docs/link-protocol.md.
 */
#include "tdfsd.h"

#include <errno.h>
#include <stdlib.h>
#include <string.h>
#include <sys/random.h>
#include <sys/socket.h>
#include <unistd.h>

static uint32_t my_boot_id;

static uint32_t new_boot_id(uint32_t old)
{
    uint32_t id;
    if (getrandom(&id, sizeof(id), 0) != sizeof(id))
        id = ((uint32_t)getpid() + (uint32_t)now_ms()) * 2654435761u;
    while (!id || id == old)
        id++;
    return id;
}

/* Our boot id in the HELLOs that belong to no link.  A link has its own,
   because the sequence state it stands for is the link's. */
uint32_t link_boot_id(void)
{
    if (!my_boot_id)
        my_boot_id = new_boot_id(0);
    return my_boot_id;
}

int link_is_own_boot(uint32_t bid)
{
    struct link *all[MAXLINKS];
    int n = link_list(all, MAXLINKS);
    for (int i = 0; i < n; i++)
        if (all[i]->boot_id == bid)
            return 1;
    return bid == link_boot_id();
}

uint16_t crc16(const uint8_t *p, int n)
{
    uint16_t crc = 0xFFFF;
    while (n-- > 0) {
        crc ^= (uint16_t)(*p++) << 8;
        for (int i = 0; i < 8; i++)
            crc = (crc & 0x8000) ? (uint16_t)((crc << 1) ^ 0x1021) : (uint16_t)(crc << 1);
    }
    return crc;
}

static void out_bytes(struct link *lk, const uint8_t *p, size_t n)
{
    if (lk->olen + n > lk->ocap) {
        size_t cap = lk->ocap ? lk->ocap : 4096;
        while (cap < lk->olen + n)
            cap *= 2;
        lk->obuf = realloc(lk->obuf, cap);
        if (!lk->obuf) {
            perror("realloc");
            exit(1);
        }
        lk->ocap = cap;
    }
    memcpy(lk->obuf + lk->olen, p, n);
    lk->olen += n;
}

static void send_frame(struct link *lk, uint8_t type, uint8_t seq, const uint8_t *payload, int plen)
{
    uint8_t raw[LK_MAXFRAME + 4];
    uint8_t st[2 * (LK_MAXFRAME + 4) + 2];
    int n = 0, m = 0;

    raw[n++] = type;
    raw[n++] = seq;
    if (plen > 0) {
        memcpy(raw + n, payload, plen);
        n += plen;
    }
    if (lk->fd < 0) { /* Ethernet: header, type, seq, length, payload */
        uint8_t e[ETH_HDR + ETH_LINKHDR + LK_MAXFRAME + 64];
        memset(e, 0, sizeof(e));
        memcpy(e, lk->peer_mac, 6);
        memcpy(e + 6, lk->my_mac, 6);
        e[12] = ETH_TDFS >> 8;
        e[13] = ETH_TDFS & 0xFF;
        e[14] = (uint8_t)(plen > 0 ? plen : 0);
        e[15] = 0;
        e[16] = type;
        e[17] = seq;
        if (plen > 0)
            memcpy(e + 18, payload, plen);
        int len = ETH_HDR + ETH_LINKHDR + (plen > 0 ? plen : 0);
        if (len < 60)
            len = 60;
        if (sendto(lk->pkt_fd, e, len, 0, (struct sockaddr *)lk->pkt_addr, lk->pkt_alen) < 0)
            logmsg(1, "link %d: send: %s", lk->id, strerror(errno));
        lk->tx_frames++;
        trace_frame(lk, 'T', raw, n);
        return;
    }
    uint16_t crc = crc16(raw, n);
    raw[n++] = crc >> 8;
    raw[n++] = crc & 0xFF;

    st[m++] = LK_FLAG;
    for (int i = 0; i < n; i++) {
        if (raw[i] == LK_FLAG || raw[i] == LK_ESC) {
            st[m++] = LK_ESC;
            st[m++] = raw[i] ^ 0x20;
        } else
            st[m++] = raw[i];
    }
    st[m++] = LK_FLAG;
    out_bytes(lk, st, m);
    lk->tx_frames++;
    trace_frame(lk, 'T', raw, n - 2);
}

/* A DATA frame to a version 2 peer carries a pending ACK in its seq byte. */
static void send_data(struct link *lk, const struct txmsg *m)
{
    uint8_t seq = (uint8_t)lk->txseq;
    if (lk->ack_pending >= 0 && lk->peer_version >= 2) {
        seq |= LK_PIGGY | (lk->ack_pending ? LK_PIGGY_SEQ : 0);
        lk->ack_pending = -1;
        lk->piggy_acks++;
    }
    if (lk->peer_version >= 2 && lk->txq_count > 1)
        seq |= LK_ACKNOW; /* more queued: the peer should not hold its ACK */
    send_frame(lk, FT_DATA, seq, m->data, m->len);
}

/* Version 3 adds the peer's node (0 = none yet, or a private link) after
   the boot id; older peers ignore the extra bytes. */
static void send_hello(struct link *lk, uint8_t seq)
{
    uint32_t bid = lk->boot_id;
    uint16_t my_node = lk->is_uplink ? cfg.node : cfg.local_node;
    uint8_t flags = lk->is_uplink ? LK_HF_SERVER : (LK_HF_SERVER | LK_HF_CTRL);
    uint8_t p[10];
    p[0] = LK_VERSION;
    p[1] = flags;
    p[2] = my_node & 0xFF;
    p[3] = my_node >> 8;
    memcpy(p + 4, &bid, 4);
    p[8] = lk->is_uplink ? 0 : (lk->node & 0xFF);
    p[9] = lk->is_uplink ? 0 : (lk->node >> 8);
    send_frame(lk, FT_HELLO, seq, p, 10);
}

void link_send_hello(struct link *lk, int seq)
{
    send_hello(lk, (uint8_t)seq);
}

/* Take the messages from a node that has gone out of the transmit queue. The
   one that waits for its ACK stays: the peer may have it already. */
static void txq_drop_node(struct link *lk, uint16_t node)
{
    int keep = 0;
    for (int i = 0; i < lk->txq_count; i++) {
        const struct txmsg *m = &lk->txq[(lk->txq_head + i) % lk->txq_cap];
        if ((m->data[M_SID] | (m->data[M_SID + 1] << 8)) == node && !(i == 0 && lk->awaiting_ack))
            continue;
        if (keep != i)
            lk->txq[(lk->txq_head + keep) % lk->txq_cap] = *m;
        keep++;
    }
    if (keep < lk->txq_count)
        logmsg(1, "link %d: %d messages from node 0x%04X dropped", lk->id, lk->txq_count - keep, node);
    lk->txq_count = keep;
}

/* Tell a version 3 peer that a node is gone; its driver reports that node
   as crashed, which ends any request waiting on it. UNREACH overtakes the
   queue, so answers from that node still in it must not follow: the peer
   could take one for the answer to a later request. */
void link_send_unreach(struct link *lk, uint16_t node)
{
    if (lk->peer_version < 3)
        return;
    txq_drop_node(lk, node);
    uint8_t p[2] = {node & 0xFF, node >> 8};
    send_frame(lk, FT_UNREACH, 0, p, 2);
}

void link_init(struct link *lk, int fd, int id, const char *peer)
{
    memset(lk, 0, sizeof(*lk));
    lk->fd = fd;
    lk->id = id;
    snprintf(lk->peername, sizeof(lk->peername), "%s", peer);
    lk->last_rx_seq = -1;
    lk->ack_pending = -1;
    lk->peer_version = 1;
    lk->boot_id = new_boot_id(0);
}

void link_free(struct link *lk)
{
    if (lk->dl)
        fclose(lk->dl);
    free(lk->obuf);
    lk->obuf = NULL;
    free(lk->txq);
    lk->txq = NULL;
    lk->txq_cap = lk->txq_count = lk->txq_head = 0;
}

void link_start(struct link *lk, uint64_t now)
{
    lk->last_rx = now;
    lk->started_at = now;
    lk->ping_at = now + LK_IDLE_MS;
    send_hello(lk, 0);
    lk->hello_at = now + LK_HELLO_MS;
}

/* Time to wait for an ACK after the last send.  The Ethernet drivers have room
   for one message, so a frame that finds it full is lost and must come again
   soon: a DIR on an attached console loses many.  On a serial line a frame
   takes 16 ms, and an early copy would only be in the way. */
static uint64_t retry_ms(const struct link *lk)
{
    int sends = lk->sends;

    if (lk->fd < 0) {
        if (sends <= LK_QUICK)
            return LK_QUICK_MS;
        sends -= LK_QUICK;
    }
    return sends < LK_MAXSENDS ? LK_RETRY_MS : LK_SLOW_MS;
}

static void tx_kick(struct link *lk, uint64_t now)
{
    if (lk->awaiting_ack || lk->txq_count == 0 || lk->tx_hold || lk->restart)
        return;
    lk->tx_since = now;
    send_data(lk, &lk->txq[lk->txq_head]);
    lk->awaiting_ack = 1;
    lk->sends = 1;
    lk->retry_at = now + retry_ms(lk);
}

/* Make room in the transmit queue.  A load file streams the whole file at
   once (up to 512 records for a Z80 program, more for an 8086 one), so a
   fixed queue would drop the end of a large program. */
static int txq_grow(struct link *lk)
{
    int cap = lk->txq_cap ? lk->txq_cap * 2 : LK_TXQ;
    if (cap > LK_TXQ_MAX)
        return -1;
    struct txmsg *q = malloc(sizeof(*q) * cap);
    if (!q)
        return -1;
    for (int i = 0; i < lk->txq_count; i++)
        q[i] = lk->txq[(lk->txq_head + i) % lk->txq_cap];
    free(lk->txq);
    lk->txq = q;
    lk->txq_cap = cap;
    lk->txq_head = 0;
    return 0;
}

int link_send_msg(struct link *lk, const uint8_t *msg, int len, uint64_t now)
{
    if (len < M_HDRLEN || len > LK_MAXMSG) {
        logmsg(0, "link %d: refusing to send message of length %d", lk->id, len);
        return -1;
    }
    if (lk->txq_count == lk->txq_cap && txq_grow(lk) < 0) {
        logmsg(0, "link %d: transmit queue full, message dropped", lk->id);
        return -1;
    }
    struct txmsg *m = &lk->txq[(lk->txq_head + lk->txq_count) % lk->txq_cap];
    m->len = (uint8_t)len;
    memcpy(m->data, msg, len);
    lk->txq_count++;
    tx_kick(lk, now);
    return 0;
}

/* Forget everything in flight; used when the peer restarts or vanishes. */
static void link_reset(struct link *lk, const char *why)
{
    lk->last_rx_seq = -1;
    lk->ack_pending = -1;
    lk->txseq = 0;
    lk->awaiting_ack = 0;
    lk->txq_count = 0;
    lk->txq_head = 0;
    lk->rx_held = 0;
    lk->rx_copies = 0;
    lk->tx_hold = 0;
    lk->restart = LK_RS_NONE;
    lk->served = 0;
    msg_link_reset(lk, why);
}

/* Start the link over although the peer has not restarted.  The peer keeps
   its sequence state and any request it waits for until it sees another boot
   id from us, so it gets one: its driver then reports us as crashed and
   TurboDOS ends the requests.  Until the peer has answered that HELLO nothing
   else counts, in either direction. */
static void link_restart(struct link *lk, const char *why, uint64_t now)
{
    logmsg(0, "link %d: %s, starting over", lk->id, why);
    link_reset(lk, why);
    lk->pings = 0;
    lk->ping_at = now;
    if (lk->peer_version < 2) { /* a boot loader: it knows no HELLO */
        lk->peer_known = 0;
        lk->hello_ok = 0;
        lk->hello_at = now;
        return;
    }
    lk->boot_id = new_boot_id(lk->boot_id);
    lk->hello_ok = 0;
    if (lk->is_uplink) { /* a tdfsd takes it at any time */
        lk->peer_known = 0;
        lk->hello_at = now;
        ether_uplink_reset(lk);
        return;
    }
    lk->restart = LK_RS_SILENT;
}

/* A new link whose peer has not said HELLO yet: when tdfsd itself has just
   restarted, a DATA frame is a request from before, sent again.  The driver
   reports the crash when it sees our HELLO and TurboDOS ends the request, but
   an answer already sent would wait there and be taken as the answer to a
   later request.  The driver sends it again after its HELLO.  A boot loader
   may not answer HELLO at all, so this ends after LK_NEW_MS. */
static int link_new(const struct link *lk, uint64_t now)
{
    return !lk->peer_known && !lk->is_uplink && now < lk->started_at + LK_NEW_MS;
}

static void got_ack(struct link *lk, int seq, uint64_t now)
{
    if (lk->awaiting_ack && seq == lk->txseq) {
        lk->awaiting_ack = 0;
        lk->txseq ^= 1;
        lk->txq_head = (lk->txq_head + 1) % lk->txq_cap;
        lk->txq_count--;
        tx_kick(lk, now);
    }
}

static void frame_in(struct link *lk, uint64_t now)
{
    int n = lk->rlen;
    if (lk->overflow || n < 4) {
        if (n > 0 || lk->overflow)
            lk->bad_frames++;
        return;
    }
    uint16_t crc = crc16(lk->rbuf, n - 2);
    if (lk->rbuf[n - 2] != (crc >> 8) || lk->rbuf[n - 1] != (crc & 0xFF)) {
        lk->bad_frames++;
        logmsg(2, "link %d: bad CRC on %d-byte frame", lk->id, n);
        return;
    }
    n -= 2;
    lk->rx_frames++;
    trace_frame(lk, 'R', lk->rbuf, n);

    uint8_t type = lk->rbuf[0], seq = lk->rbuf[1];
    uint8_t *pl = lk->rbuf + 2;
    int plen = n - 2;

    lk->last_rx = now;
    lk->pings = 0;
    lk->ping_at = now + LK_IDLE_MS;
    if (lk->restart == LK_RS_SILENT) {
        /* The driver may hold a message from before, one it has not handed to
           TurboDOS yet.  It must be gone when the crash report comes, or it
           would be taken as the answer to a later request. */
        lk->restart = LK_RS_SETTLE;
        lk->hello_at = now + LK_SETTLE_MS;
    }

    switch (type) {
    case FT_DATA:
        if (lk->restart || link_new(lk, now))
            return;
        if (seq & LK_PIGGY)
            got_ack(lk, (seq & LK_PIGGY_SEQ) ? 1 : 0, now);
        seq &= 1;
        if (seq == lk->last_rx_seq) {
            /* A TurboDOS driver gives a request up after LK_MAXSENDS sends and
               uses its seq again for the next one.  An answer sent now would
               be taken as the answer to that next request. */
            if (lk->peer_version >= 2 && !(lk->peer_flags & LK_HF_SERVER)) {
                if (plen != lk->rx.len || memcmp(pl, lk->rx.data, plen)) {
                    link_restart(lk, "the peer gave a request up and sent another", now);
                    return;
                }
                if (++lk->rx_copies >= LK_MAXSENDS) {
                    link_restart(lk, "the peer has given a request up", now);
                    return;
                }
            }
            if (!lk->rx_held && !lk->tx_hold)
                send_frame(lk, FT_ACK, seq, NULL, 0); /* duplicate */
            return;
        }
        if (plen < M_HDRLEN || pl[M_LEN] != plen) {
            logmsg(0, "link %d: DATA frame with %d bytes but MSGLEN %d, ignored", lk->id, plen,
                   plen > 0 ? pl[M_LEN] : -1);
            return;
        }
        lk->last_rx_seq = seq;
        lk->rx.len = (uint8_t)plen;
        memcpy(lk->rx.data, pl, plen);
        lk->rx_copies = 1;
        lk->rx_held = 1; /* link_run executes it */
        break;
    case FT_ACK:
        if (lk->restart)
            return;
        got_ack(lk, seq, now);
        break;
    case FT_HELLO: {
        if (plen < 8)
            return;
        uint32_t boot;
        memcpy(&boot, pl + 4, 4);
        uint16_t node = pl[2] | (pl[3] << 8);
        if (lk->restart && boot == lk->peer_boot) {
            if (lk->restart != LK_RS_HELLO || seq == 0)
                return; /* not the answer to our new boot id */
            lk->restart = LK_RS_NONE;
            logmsg(1, "link %d: peer has started over", lk->id);
        }
        if (!lk->peer_known || boot != lk->peer_boot) {
            logmsg(1, "link %d: peer node 0x%04X %s (boot id %08X, protocol %d)", lk->id, node,
                   lk->peer_known ? "restarted" : "up", boot, pl[0]);
            if (lk->peer_known)
                link_reset(lk, "peer restarted");
            else
                lk->last_rx_seq = -1;
            lk->peer_known = 1;
            lk->peer_boot = boot;
        }
        lk->peer_version = pl[0];
        lk->peer_flags = pl[1];
        lk->hello_ok = 1;
        if (lk->is_uplink) {
            if (plen >= 10) {
                uint16_t got = pl[8] | (pl[9] << 8);
                if (got == cfg.node)
                    logmsg(1, "link %d: controller 0x%04X confirmed node 0x%04X", lk->id, node, got);
                else if (got == 0)
                    logmsg(0, "link %d: controller 0x%04X did not accept node 0x%04X (conflict?)", lk->id, node,
                           cfg.node);
            }
            if (seq == 0)
                send_hello(lk, 1);
            break;
        }
        uint16_t had = lk->node;
        node_hello(lk, pl[0], pl[1], node);
        /* answer, and tell the peer its node even when it did not ask for
           an answer (it answered our HELLO before it had a node) */
        if (seq == 0 || lk->node != had)
            send_hello(lk, 1);
        break;
    }
    case FT_UNREACH: {
        if (plen < 2)
            return;
        uint16_t lost = pl[0] | (pl[1] << 8);
        logmsg(1, "link %d: node 0x%04X unreachable", lk->id, lost);
        fs_node_reset(lk, lost);
        if (lk->is_uplink) {
            struct link *all[MAXLINKS];
            int cnt = link_list(all, MAXLINKS);
            for (int i = 0; i < cnt; i++)
                if (!all[i]->is_uplink && all[i]->node)
                    link_send_unreach(all[i], lost);
        }
        break;
    }
    case FT_PING:
        send_frame(lk, FT_PONG, 0, NULL, 0);
        break;
    case FT_PONG:
        break;
    default:
        logmsg(2, "link %d: unknown frame type 0x%02X ignored", lk->id, type);
        break;
    }
}

/* One Ethernet link frame: payload length (word), type, seq, payload. */
void link_input_packet(struct link *lk, const uint8_t *f, int n, uint64_t now)
{
    if (n < ETH_LINKHDR) {
        lk->bad_frames++;
        return;
    }
    int plen = f[0] | f[1] << 8;
    if (plen > n - ETH_LINKHDR || plen + 2 > LK_MAXFRAME - 2) {
        lk->bad_frames++;
        return;
    }
    lk->rbuf[0] = f[2];
    lk->rbuf[1] = f[3];
    memcpy(lk->rbuf + 2, f + ETH_LINKHDR, plen);
    uint16_t crc = crc16(lk->rbuf, plen + 2); /* frame_in checks it again */
    lk->rbuf[plen + 2] = crc >> 8;
    lk->rbuf[plen + 3] = crc & 0xFF;
    lk->rlen = plen + 4;
    lk->overflow = 0;
    frame_in(lk, now);
}

void link_input(struct link *lk, const uint8_t *p, size_t n, uint64_t now)
{
    for (size_t i = 0; i < n; i++) {
        uint8_t c = p[i];
        if (c == LK_FLAG) {
            if (lk->in_frame && (lk->rlen > 0 || lk->overflow))
                frame_in(lk, now);
            lk->in_frame = 1;
            lk->rlen = 0;
            lk->esc = 0;
            lk->overflow = 0;
            continue;
        }
        if (!lk->in_frame)
            continue;
        if (c == LK_ESC) {
            lk->esc = 1;
            continue;
        }
        if (lk->esc) {
            c ^= 0x20;
            lk->esc = 0;
        }
        if (lk->rlen < (int)sizeof(lk->rbuf))
            lk->rbuf[lk->rlen++] = c;
        if (lk->rlen > LK_MAXFRAME)
            lk->overflow = 1;
    }
}

/* Execute the request that has come and send its reply.  input_at is when
   everything waiting from the peers was last read: the copies of a request
   that the peer has given up are then counted, and link_restart has thrown it
   away.  When the request itself, or another machine's, took long, the reply
   waits until the input has been read again. */
void link_run(struct link *lk, uint64_t input_at)
{
    if (lk->rx_held) {
        struct txmsg m = lk->rx; /* msg_receive may change its copy */
        lk->rx_held = 0;
        lk->tx_hold = 1;
        /* The reply, if msg_receive queues one, carries the ACK. */
        lk->ack_pending = lk->last_rx_seq;
        msg_receive(lk, m.data, m.len, now_ms());
    }
    if (!lk->tx_hold)
        return;
    uint64_t now = now_ms();
    if (now - input_at >= LK_FRESH_MS)
        return;
    lk->tx_hold = 0;
    tx_kick(lk, now);
    if (lk->ack_pending >= 0) {
        send_frame(lk, FT_ACK, (uint8_t)lk->ack_pending, NULL, 0);
        lk->ack_pending = -1;
    }
}

/* Start over a link whose peer has been silent too long.  A paused machine
   (a snapshot, a stalled disk) goes on where it was, so it gets cfg.silence.
   Other machines wait for one that serves them, and a member finds the
   controller again by its HELLOs: those get the time of the PINGs only. */
void link_check_silence(struct link *lk, uint64_t now)
{
    uint64_t limit = (uint64_t)cfg.silence * 1000, pings = LK_IDLE_MS * (LK_MAXPINGS + 1);
    if (!lk->peer_known || lk->restart || (lk->peer_flags & LK_HF_POLLED))
        return;
    if ((lk->served || lk->is_uplink || (lk->peer_flags & LK_HF_SERVER)) && limit > pings)
        limit = pings;
    if (now >= lk->last_rx + limit)
        link_restart(lk, "peer silent, treating it as gone", now);
}

void link_timer(struct link *lk, uint64_t now)
{
    link_check_silence(lk, now);
    if (!lk->hello_ok && lk->restart != LK_RS_SILENT && now >= lk->hello_at) {
        if (lk->restart)
            lk->restart = LK_RS_HELLO;
        send_hello(lk, 0);
        lk->hello_at = now + LK_HELLO_MS;
    }
    if (lk->awaiting_ack && now >= lk->retry_at) {
        /* The peer gets the message however long it takes: dropping it would
           leave a program waiting, and flip the seq behind the peer's back.  A polled peer may be
           away for any time, and does not end its request at a new boot id. */
        if (!(lk->peer_flags & LK_HF_POLLED) && now >= lk->tx_since + (uint64_t)cfg.silence * 1000) {
            link_restart(lk, "no ACK, message dropped", now);
            return;
        }
        send_data(lk, &lk->txq[lk->txq_head]);
        lk->sends++;
        lk->retry_at = now + retry_ms(lk);
        logmsg(lk->sends == LK_MAXSENDS ? 1 : 2, "link %d: resend %d", lk->id, lk->sends);
    }
    if (lk->peer_known && !(lk->peer_flags & LK_HF_POLLED) && now >= lk->ping_at) {
        if (lk->pings++ == LK_MAXPINGS && !lk->restart)
            logmsg(0, "link %d: peer silent for %d s, waiting for it", lk->id,
                   (int)((now - lk->last_rx) / 1000));
        send_frame(lk, FT_PING, 0, NULL, 0);
        lk->ping_at = now + LK_IDLE_MS;
    }
}

uint64_t link_next_deadline(struct link *lk)
{
    uint64_t d = UINT64_MAX;
    if (lk->rx_held || lk->tx_hold)
        return 0; /* link_run has work left */
    if (!lk->hello_ok && lk->restart != LK_RS_SILENT && lk->hello_at < d)
        d = lk->hello_at;
    if (lk->awaiting_ack && lk->retry_at < d)
        d = lk->retry_at;
    if (lk->peer_known && !(lk->peer_flags & LK_HF_POLLED) && lk->ping_at < d)
        d = lk->ping_at;
    return d;
}
