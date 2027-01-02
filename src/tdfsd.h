/*
 * tdfsd - TurboDOS file server for Linux.
 *
 * Shared definitions.  See docs/link-protocol.md for the wire protocol.
 */
#ifndef TDFSD_H
#define TDFSD_H

#include <stdint.h>
#include <stdio.h>

/* ---- link protocol ---------------------------------------------------- */

#define LK_FLAG 0x7E
#define LK_ESC 0x7D

#define FT_DATA 0x01
#define FT_ACK 0x02
#define FT_HELLO 0x03
#define FT_PING 0x04
#define FT_PONG 0x05
#define FT_UNREACH 0x06 /* version 3: payload = a node address tdfsd cannot reach */

#define LK_VERSION 3 /* 2: DATA frames may carry an ACK (seq bits 7, 6); 3: node assignment, UNREACH */
#define LK_PIGGY 0x80
#define LK_PIGGY_SEQ 0x40
#define LK_ACKNOW 0x20 /* sender has more DATA queued: ACK at once */
#define LK_HF_POLLED 0x01 /* HELLO flag: peer runs the link only during its own requests */
#define LK_HF_ASSIGN 0x02 /* HELLO flag: peer asks tdfsd for a node */
#define LK_HF_SERVER 0x04 /* HELLO flag: sender is a tdfsd server */
#define LK_HF_CTRL 0x08   /* HELLO flag: sender is (or probes as) the segment controller */
#define NODE_ANY 0x0100   /* placeholder address: "no node of my own" */
#define LK_MAXFRAME 196   /* type + seq + payload + crc, unstuffed */
#define LK_MAXMSG 184     /* largest TurboDOS message (MSGLEN 0xB8) */
#define LK_RETRY_MS 500
#define LK_MAXSENDS 6
#define LK_QUICK 3        /* Ethernet: resends that come sooner, before the normal ones */
#define LK_QUICK_MS 80    /* longer than a driver holds back an ACK (40 ms) */
#define LK_HELLO_MS 1000
#define LK_IDLE_MS 2000
#define LK_MAXPINGS 3
#define LK_SLOW_MS 2000    /* between sends after the first LK_MAXSENDS */
#define LK_FRESH_MS 200    /* input read longer ago than this is read again before a reply goes */
#define LK_SETTLE_MS 500   /* peer heard again: time its driver gets to hand on what it holds */
#define LK_NEW_MS 1500     /* new link: DATA before the peer's HELLO is ignored for so long */
#define LK_TXQ 160 /* starting transmit queue: a 128-record read is queued at once */
#define LK_TXQ_MAX 16384 /* the queue grows up to this: a load file streams every record */

/* Ethernet transport (docs/link-protocol.md, "Ethernet"): the same frames
 * without stuffing and CRC, after a 14-byte header with this EtherType. */
#define ETH_TDFS 0x88B5
#define ETH_HDR 14
#define ETH_LINKHDR 4 /* payload length (word), type, seq */

/* ---- TurboDOS message layout (offsets without the 4 linkage bytes) ----- */

#define M_LEN 0x00 /* MSGLEN */
#define M_DID 0x01 /* destination address (word) */
#define M_PID 0x03 /* process id */
#define M_SID 0x04 /* source address (word) */
#define M_OID 0x06 /* originator address (word) */
#define M_OPR 0x08 /* originator process id */
#define M_LVL 0x09 /* forwarding level */
#define M_FCD 0x0A /* format code */
#define M_AL 0x0B  /* body: AL */
#define M_CL 0x0C  /* CL = function number */
#define M_CH 0x0D
#define M_DL 0x0E
#define M_DH 0x0F
#define M_BL 0x10
#define M_BH 0x11
#define M_USR 0x12 /* user number (bits 0-4) and flags (bit 5 = T-function) */
#define M_FCB 0x13 /* 36-byte FCB, then the COMPAT byte */
#define M_REC 0x38 /* 128-byte record when the message has an FCB part */
#define M_HDRLEN 11

#define FCD_FIRST 0x01
#define FCD_LAST 0x02
#define FCD_CONT 0x04
#define FCD_RQFCB 0x08
#define FCD_RQREC 0x10
#define FCD_RPFCB 0x20
#define FCD_RPREC 0x40
#define FCD_REPLY 0x80

/* ---- configuration ----------------------------------------------------- */

struct config {
    char listen_host[64];
    int listen_port;
    uint16_t node;        /* our network address */
    char sysdir[1024];    /* where OSSLAVEx.SYS files live */
    char suffix;          /* default download suffix */
    uint8_t sysdrive;     /* system drive reported to slaves (0 = A) */
    char drive[16][1024]; /* host directory per remote drive, "" = none */
    int drive_ro[16];     /* drive served read-only */
    int drive_long[16];   /* programs with FCBs see long-named files by a short name */
    int no_listen;        /* listen = none: serial lines only */
    int ntty;             /* serial lines (tty = /dev/ttyS0 115200 [rtscts]) */
    struct {
        char path[256];
        int baud;
        int rtscts;
    } tty[8];
    int nether;           /* Ethernet ports: ether = udp:HOST:PORT | IFNAME */
    char ether[4][256];
    uint8_t mac[6];       /* tdfsd's Ethernet address */
    char spooldir[1024];  /* finished print jobs; default <sysdir>/spool */
    char printer_cmd[16][1024]; /* command each job is piped into, "" = none */
    uint16_t assign_lo, assign_hi; /* nodes handed out on the fly */
    int assign_set;       /* 1 if assign was set in config */
    int route;            /* 1: pass messages between machines */
    int controller;       /* 1: segment controller (default), 0: member */
    int silence;          /* seconds a machine may be silent before its link starts over */
    int probe;            /* controller startup HELLO probes (default 3) */
    uint16_t local_node;  /* member's local circuit node; == node on controller */
    int local_node_set;   /* 1 if local_node was set in config */
    char nodefile[1024];  /* where assigned nodes are remembered, "" = nowhere */
    int npin;             /* peer = NODE mac|tty ID: fixed nodes */
    struct {
        uint16_t node;
        char ident[96];
    } pin[64];
};

extern struct config cfg;
extern int verbose;
extern FILE *tracef;

/* ---- link state -------------------------------------------------------- */

struct txmsg {
    uint8_t len;
    uint8_t data[LK_MAXMSG];
};

/* struct link.restart */
enum {
    LK_RS_NONE,
    LK_RS_SILENT, /* waiting for the first frame from the peer */
    LK_RS_SETTLE, /* heard it; HELLO follows after LK_SETTLE_MS */
    LK_RS_HELLO,  /* HELLO with the new boot id sent, not answered yet */
};

struct link {
    int fd;               /* byte stream (TCP, tty); -1 for an Ethernet link */
    int pkt_fd;           /* Ethernet links: the shared port socket */
    int pkt_port;         /* index into cfg.ether */
    uint8_t peer_mac[6];
    uint8_t my_mac[6];
    uint8_t pkt_addr[128]; /* sockaddr the peer's frames come from */
    unsigned pkt_alen;
    uint64_t pkt_last;     /* last frame from this peer */
    int id;
    char peername[64];
    int is_tty;           /* a serial line (tty = ...) */
    int is_uplink;        /* member's Ethernet uplink to the segment controller */

    /* network address (docs/link-protocol.md, "Addressing") */
    uint16_t node;        /* the peer's node, 0 = private link (not routed) */
    int node_claimed;     /* the peer chose it (else tdfsd assigned it) */

    /* receive side */
    uint8_t rbuf[LK_MAXFRAME + 8];
    int rlen;
    int in_frame;
    int esc;
    int overflow;
    int last_rx_seq;      /* -1 = none */
    int ack_pending;      /* -1 = none, else seq of a DATA not yet acknowledged */
    int peer_version;     /* from the peer's HELLO */
    int peer_flags;       /* HELLO flags byte, LK_HF_* */
    struct txmsg rx;      /* the last DATA accepted */
    int rx_held;          /* 1: not executed yet (link_run) */
    int rx_copies;        /* times it has come */

    /* transmit side */
    uint8_t txseq;
    struct txmsg *txq;    /* ring of txq_cap messages, grown as needed */
    int txq_cap;
    int txq_head, txq_count;
    int awaiting_ack;
    int sends;
    uint64_t retry_at;
    uint64_t tx_since;    /* first send of the message that waits for its ACK */
    int tx_hold;          /* 1: a request has been executed, its reply waits (link_run) */

    /* outgoing socket bytes */
    uint8_t *obuf;
    size_t olen, ocap;

    /* liveness */
    uint32_t boot_id;     /* ours on this link: a new one tells the peer to start over */
    int restart;          /* LK_RS_*: the peer has not taken our new boot id yet */
    int served;           /* another machine has sent this one a request */
    uint32_t peer_boot;
    int peer_known;
    int hello_ok;
    uint64_t hello_at;
    uint64_t started_at;
    uint64_t last_rx;
    int pings;
    uint64_t ping_at;

    /* slave download */
    FILE *dl;
    char dl_suffix;
    uint32_t dl_records;

    /* statistics */
    unsigned long rx_frames, tx_frames, bad_frames, piggy_acks;
};

/* link.c */
uint16_t crc16(const uint8_t *p, int n);
uint32_t link_boot_id(void);
void link_init(struct link *lk, int fd, int id, const char *peer);
void link_free(struct link *lk);
void link_input(struct link *lk, const uint8_t *p, size_t n, uint64_t now);
void link_run(struct link *lk, uint64_t input_at);
void link_check_silence(struct link *lk, uint64_t now);
int link_is_own_boot(uint32_t bid);
void link_timer(struct link *lk, uint64_t now);
uint64_t link_next_deadline(struct link *lk);
int link_send_msg(struct link *lk, const uint8_t *msg, int len, uint64_t now);
void link_start(struct link *lk, uint64_t now);
void link_input_packet(struct link *lk, const uint8_t *frame, int n, uint64_t now);
void link_send_unreach(struct link *lk, uint16_t node);
void link_send_hello(struct link *lk, int seq);

/* msg.c */
void msg_receive(struct link *lk, uint8_t *msg, int len, uint64_t now);
void msg_link_reset(struct link *lk, const char *why);
const char *fn_name(int tfn, int fn);
void fcb_text(const uint8_t *fcb, char *out, size_t n);

/* node.c */
void node_load(void);
int node_parse_pin(const char *v);
void node_hello(struct link *lk, int version, int flags, uint16_t node);
void node_release(struct link *lk);
int node_route(struct link *lk, uint8_t *msg, int len, uint64_t now);

/* fs.c */
int prt_list_out(int link, const uint8_t *key, int printer, int dl, const uint8_t *data);
void prt_session_end(int link, const uint8_t *key);
int prt_queue_file(int queue, const char *path);
int prt_despool(int printer, int dl, int dh, uint8_t *bl, uint8_t *bh);
void fs_request(struct link *lk, uint8_t *msg, int len, uint64_t now);
void fs_wake(uint64_t now);
void fs_link_reset(struct link *lk);
void fs_node_reset(struct link *lk, uint16_t node);

/* tdfsd.c */
uint64_t now_ms(void);
void logmsg(int level, const char *fmt, ...) __attribute__((format(printf, 2, 3)));
void trace_frame(struct link *lk, int dir, const uint8_t *f, int n);
struct link *link_by_node(uint16_t node);
struct link *link_uplink(void);
#define MAXLINKS 64 /* machines connected at the same time, over all transports */
int link_list(struct link **out, int max);
void ether_uplink_reset(struct link *lk);

#endif
