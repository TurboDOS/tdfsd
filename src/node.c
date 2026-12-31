/*
 * node.c - network addresses of the machines on tdfsd's circuit, and
 * passing messages between them.  See docs/link-protocol.md, "Addressing".
 *
 * Every machine tdfsd serves is on one circuit, the high byte of tdfsd's
 * own address.  A machine either claims a node in its HELLO or asks for one
 * (flag LK_HF_ASSIGN); tdfsd then gives it its pinned node (peer = ...),
 * the node it had before (nodefile), or the next free one.  A message whose
 * MSGDID names another machine is passed to that machine's link unchanged.
 */
#include "tdfsd.h"

#include <stdlib.h>
#include <string.h>
#include <strings.h>

#define MAXREC 256

/* Nodes remembered from earlier assignments: identity -> node. */
static struct {
    uint16_t node;
    char ident[96];
} rec[MAXREC];
static int nrec;

/* "mac 52:54:00:00:01:02" or "tty /dev/ttyS0"; "" for a TCP peer, which
   has no identity that survives a reconnect. */
static void link_ident(struct link *lk, char *out, size_t n)
{
    if (lk->fd < 0)
        snprintf(out, n, "mac %02x:%02x:%02x:%02x:%02x:%02x", lk->peer_mac[0], lk->peer_mac[1],
                 lk->peer_mac[2], lk->peer_mac[3], lk->peer_mac[4], lk->peer_mac[5]);
    else if (lk->is_tty)
        snprintf(out, n, "tty %s", lk->peername);
    else
        out[0] = 0;
}

/* Lower-case the MAC so "mac 52:54:00:..." matches however it was typed. */
static int norm_ident(const char *in, char *out, size_t n)
{
    char kind[8], id[90];
    if (sscanf(in, "%7s %89s", kind, id) != 2)
        return -1;
    if (!strcasecmp(kind, "mac")) {
        unsigned m[6];
        if (sscanf(id, "%x:%x:%x:%x:%x:%x", &m[0], &m[1], &m[2], &m[3], &m[4], &m[5]) != 6)
            return -1;
        snprintf(out, n, "mac %02x:%02x:%02x:%02x:%02x:%02x", m[0], m[1], m[2], m[3], m[4], m[5]);
    } else if (!strcasecmp(kind, "tty"))
        snprintf(out, n, "tty %s", id);
    else
        return -1;
    return 0;
}

static int on_circuit(uint16_t node)
{
    uint16_t base = cfg.local_node ? cfg.local_node : cfg.node;
    return (node >> 8) == (base >> 8) && (node & 0xFF) != 0 && node != base;
}

/* peer = 0x0114 mac 02:00:12:6c:00:01 */
int node_parse_pin(const char *v)
{
    char *end;
    long node = strtol(v, &end, 0);
    if (end == v || !on_circuit((uint16_t)node) || cfg.npin >= 64)
        return -1;
    if (norm_ident(end, cfg.pin[cfg.npin].ident, sizeof(cfg.pin[0].ident)))
        return -1;
    cfg.pin[cfg.npin++].node = (uint16_t)node;
    return 0;
}

static void save(void)
{
    if (!cfg.nodefile[0])
        return;
    char tmp[1100];
    snprintf(tmp, sizeof(tmp), "%s.tmp", cfg.nodefile);
    FILE *f = fopen(tmp, "w");
    if (!f) {
        logmsg(0, "nodes: cannot write %s", tmp);
        return;
    }
    fprintf(f, "# tdfsd: nodes handed out on the fly (node, identity); rewritten by tdfsd\n");
    for (int i = 0; i < nrec; i++) {
        struct link *lk = link_by_node(rec[i].node);
        if (lk)
            fprintf(f, "0x%04X %s  # up: link %d %s\n", rec[i].node, rec[i].ident, lk->id, lk->peername);
        else
            fprintf(f, "0x%04X %s\n", rec[i].node, rec[i].ident);
    }
    fclose(f);
    rename(tmp, cfg.nodefile);
}

void node_load(void)
{
    if (!cfg.nodefile[0])
        return;
    FILE *f = fopen(cfg.nodefile, "r");
    if (!f)
        return;
    char line[256];
    while (fgets(line, sizeof(line), f) && nrec < MAXREC) {
        char *h = strchr(line, '#');
        if (h)
            *h = 0;
        char *end;
        long node = strtol(line, &end, 0);
        if (end == line || !on_circuit((uint16_t)node))
            continue;
        if (norm_ident(end, rec[nrec].ident, sizeof(rec[0].ident)))
            continue;
        rec[nrec++].node = (uint16_t)node;
    }
    fclose(f);
    logmsg(1, "nodes: %d remembered in %s", nrec, cfg.nodefile);
}

static int pinned_to_other(uint16_t node, const char *ident)
{
    for (int i = 0; i < cfg.npin; i++)
        if (cfg.pin[i].node == node && strcmp(cfg.pin[i].ident, ident))
            return 1;
    return 0;
}

static int remembered_for_other(uint16_t node, const char *ident)
{
    for (int i = 0; i < nrec; i++)
        if (rec[i].node == node && strcmp(rec[i].ident, ident))
            return 1;
    return 0;
}

static void remember(uint16_t node, const char *ident)
{
    if (!ident[0])
        return;
    int i;
    for (i = 0; i < nrec; i++)
        if (!strcmp(rec[i].ident, ident))
            break;
    if (i == nrec) {
        if (nrec == MAXREC) /* forget the oldest */
            memmove(rec, rec + 1, sizeof(rec[0]) * --nrec);
        i = nrec++;
        snprintf(rec[i].ident, sizeof(rec[i].ident), "%s", ident);
    }
    rec[i].node = node;
    /* a node belongs to one identity */
    for (int j = 0; j < nrec; j++)
        if (j != i && rec[j].node == node) {
            memmove(rec + j, rec + j + 1, sizeof(rec[0]) * (nrec - j - 1));
            nrec--;
            if (j < i)
                i--;
            j--;
        }
}

static uint16_t pick(struct link *lk, const char *ident)
{
    if (ident[0]) {
        for (int i = 0; i < cfg.npin; i++)
            if (!strcmp(cfg.pin[i].ident, ident)) {
                struct link *o = link_by_node(cfg.pin[i].node);
                if (!o || o == lk)
                    return cfg.pin[i].node;
                logmsg(0, "link %d: pinned node 0x%04X is held by link %d", lk->id, cfg.pin[i].node, o->id);
            }
    }
    /* a peer that says HELLO again keeps the node it already has */
    if (lk->node && !lk->node_claimed && !pinned_to_other(lk->node, ident))
        return lk->node;
    if (ident[0]) {
        for (int i = 0; i < nrec; i++)
            if (!strcmp(rec[i].ident, ident) && !link_by_node(rec[i].node) &&
                !pinned_to_other(rec[i].node, ident))
                return rec[i].node;
    }
    /* next free; first one nobody has had, else one only remembered */
    for (int pass = 0; pass < 2; pass++)
        for (unsigned n = cfg.assign_lo; n && n <= cfg.assign_hi; n++)
            if (on_circuit((uint16_t)n) && !link_by_node((uint16_t)n) &&
                !pinned_to_other((uint16_t)n, ident) && (pass || !remembered_for_other((uint16_t)n, ident)))
                return (uint16_t)n;
    return 0;
}

void node_hello(struct link *lk, int version, int flags, uint16_t node)
{
    char ident[96];
    link_ident(lk, ident, sizeof(ident));
    uint16_t want = 0;
    int claimed = 0;

    if (flags & LK_HF_ASSIGN) {
        want = pick(lk, ident);
        if (!want)
            logmsg(0, "link %d: no free node for %s", lk->id, lk->peername);
    } else if (node != NODE_ANY && on_circuit(node)) {
        struct link *o = link_by_node(node);
        if (o && o != lk)
            logmsg(0, "link %d: %s claims node 0x%04X, but link %d (%s) has it; link stays private",
                   lk->id, lk->peername, node, o->id, o->peername);
        else {
            want = node;
            claimed = 1;
        }
    }
    (void)version;
    if (want == lk->node)
        return;
    if (lk->node)
        node_release(lk);
    lk->node = want;
    lk->node_claimed = claimed;
    if (want) {
        logmsg(0, "link %d: %s is node 0x%04X (%s)", lk->id, lk->peername, want,
               claimed ? "claimed" : "assigned");
        if (!claimed)
            remember(want, ident);
        save();
    }
}

/* The link lost its machine (restart, silence, disconnect): tell every
   other machine, so requests waiting on that node end as a crash. */
void node_release(struct link *lk)
{
    if (!lk->node)
        return;
    uint16_t node = lk->node;
    lk->node = 0;
    logmsg(1, "link %d: node 0x%04X released", lk->id, node);
    struct link *all[MAXLINKS];
    int n = link_list(all, MAXLINKS);
    for (int i = 0; i < n; i++)
        if (all[i] != lk && !all[i]->is_uplink && all[i]->node)
            link_send_unreach(all[i], node);
    save();
}

/* A request nobody can serve gets the reply TurboDOS itself gives when a
   machine has no NETSVC (NETMGR NOSVC): the request sent back as a reply
   from the node it was for, continuation bit clear, AL = 0xFF.  A reply
   is never lost in a race the way a crash report could be: NETMGR keeps a
   reply that arrives before the requester waits for it. */
static void no_service(struct link *lk, const uint8_t *q, int len, uint64_t now)
{
    uint8_t r[LK_MAXMSG];
    memcpy(r, q, len);
    r[M_DID] = q[M_SID];
    r[M_DID + 1] = q[M_SID + 1];
    r[M_SID] = q[M_DID];
    r[M_SID + 1] = q[M_DID + 1];
    r[M_FCD] = (uint8_t)((q[M_FCD] & ~FCD_CONT) | FCD_REPLY);
    if (len > M_AL)
        r[M_AL] = 0xFF;
    link_send_msg(lk, r, len, now);
}

/* The link of the machine a message goes to; NULL when it has gone. */
static struct link *route_to(uint16_t did, int reply, uint64_t now)
{
    struct link *to = cfg.route ? link_by_node(did) : NULL;
    if (to) {
        if (!reply)
            to->served = 1; /* somebody waits for it: no long silence any more */
        link_check_silence(to, now);
        to = link_by_node(did);
    }
    return to;
}

/* Pass a message to another machine.  Returns 1 if the message was not
   for tdfsd (passed on, or answered as undeliverable), 0 to serve it here. */
int node_route(struct link *lk, uint8_t *q, int len, uint64_t now)
{
    uint16_t did = q[M_DID] | q[M_DID + 1] << 8;
    int reply = (q[M_FCD] & FCD_REPLY) != 0;

    if (lk->is_uplink) {
        if (did == cfg.node || (did & 0xFF) == 0 || did == cfg.local_node)
            return 0;
        if ((did >> 8) != (cfg.local_node >> 8))
            return 0;
        struct link *to = route_to(did, reply, now);
        if (!to || (!reply && (to->peer_flags & LK_HF_POLLED))) {
            logmsg(1, "link %d: %s for local node 0x%04X: %s", lk->id, reply ? "reply dropped" : "request refused",
                   did, !cfg.route ? "routing is off" : !to ? "no such node" : "node takes no requests");
            if (!reply)
                no_service(lk, q, len, now);
            return 1;
        }
        logmsg(2, "link %d -> link %d: %s 0x%04X -> 0x%04X, %d bytes", lk->id, to->id, reply ? "reply" : "request",
               q[M_SID] | q[M_SID + 1] << 8, did, len);
        link_send_msg(to, q, len, now);
        return 1;
    }

    /* Member's local TCP/serial link addressing the Ethernet segment's circuit */
    if (!cfg.controller && (did >> 8) == (cfg.node >> 8) && (did & 0xFF) != 0 && did != cfg.node) {
        struct link *up = cfg.route ? link_uplink() : NULL;
        if (!up || !up->hello_ok) {
            logmsg(1, "link %d: %s for segment node 0x%04X: %s", lk->id, reply ? "reply dropped" : "request refused",
                   did, !cfg.route ? "routing is off" : "uplink down");
            if (!reply)
                no_service(lk, q, len, now);
            return 1;
        }
        logmsg(2, "link %d -> uplink %d: %s 0x%04X -> 0x%04X, %d bytes", lk->id, up->id, reply ? "reply" : "request",
               q[M_SID] | q[M_SID + 1] << 8, did, len);
        link_send_msg(up, q, len, now);
        return 1;
    }

    if (!lk->node || did == cfg.local_node || (did & 0xFF) == 0 || (did >> 8) != (cfg.local_node >> 8))
        return 0;
    struct link *to = route_to(did, reply, now);
    if (!to || to == lk || (!reply && (to->peer_flags & LK_HF_POLLED))) {
        logmsg(1, "link %d: %s for node 0x%04X: %s", lk->id, reply ? "reply dropped" : "request refused", did,
               !cfg.route ? "routing is off" : !to ? "no such node" : "node takes no requests");
        if (!reply)
            no_service(lk, q, len, now);
        return 1;
    }
    logmsg(2, "link %d -> link %d: %s 0x%04X -> 0x%04X, %d bytes", lk->id, to->id, reply ? "reply" : "request",
           q[M_SID] | q[M_SID + 1] << 8, did, len);
    link_send_msg(to, q, len, now);
    return 1;
}
