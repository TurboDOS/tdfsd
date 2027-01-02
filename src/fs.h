/*
 * fs.h - what fs.c and longname.c share.
 */
#ifndef FS_H
#define FS_H

#include "names.h"
#include "tdfsd.h"

#include <limits.h>
#include <sys/types.h>

#define XATTR_NAME "user.turbodos.attr"
#define A_F1 0x01 /* FIFO */
#define A_T2 0x10 /* global */
#define A_T3 0x20 /* archived */

#define MAXREC 0x100000u /* 1,048,576 records = 128 MB */
#define NHANDLES 512
#define TOKEN0 'T'
#define TOKEN1 'D'

/* FCB field offsets (from the drive byte) */
#define F_DR 0
#define F_EX 12
#define F_S1 13
#define F_S2 14
#define F_RC 15
#define F_D0 16
#define F_CR 32
#define F_R0 33
#define F_COMPAT 36

/* Open modes as access and deny bits: exclusive = access RW deny RW,
 * shared = access RW, read-only = access R deny W (deny nothing with the
 * mixed-mode COMPAT flag), permissive = access R plus a write lock taken on
 * the first write.  Two opens of one file by different owners conflict when
 * one's access meets the other's deny. */
#define ACC_R 1
#define ACC_W 2
#define MODE_PERM 0x10   /* permissive */
#define MODE_SHARED 0x20 /* record locks honoured */

struct lock {
    uint64_t start, len;
    int bytes; /* 0 = 128-byte records (C42), 1 = byte region (T46) */
};

struct handle {
    int used;
    uint16_t gen;
    int fd;
    int writable; /* host fd opened O_RDWR, file and drive writable */
    uint8_t acc, deny, mode;
    int wlock;    /* permissive: this open has written */
    int all_lock; /* C42 all-inclusive lock */
    int byname;   /* reopened for a stale token: its mode byte + 100h */
    int bypath;   /* opened with LONGNAME */
    int fifo;     /* attribute f1: C20/C21 take and append records */
    struct lock *locks;
    int nlocks, caplocks;
    dev_t dev;
    ino_t ino;
    int drv, user;
    int link;     /* owner: link id and session key */
    uint8_t sess[5];
    uint64_t lru;
    char path[PATH_MAX];
};

struct dirent32 {
    uint8_t e[32];
};

struct session {
    struct session *next;
    int link;
    uint8_t key[5]; /* OID (2), OPR, LVL, and spare */
    /* search state */
    struct dirent32 *found;
    int nfound, pos;
    /* multi-record write: error reply held until the last message */
    int wr_failed;
    uint8_t wr_reply[LK_MAXMSG];
    struct ln_state *ln; /* longname.c */
};

struct rq {
    struct link *lk;
    struct session *s;
    uint8_t *r;   /* reply being built (a copy of the request) */
    uint8_t *fcb; /* r + M_FCB */
    uint8_t *rec; /* record area of r */
    const char *cwd; /* per-(link, oid, drv) relative subdir, "" = root */
    int drv;      /* remote drive of the FCB, -1 if none */
    int user;
    int fn;
    int load; /* T15: the open and reads of a file load */
};

#define REL_MAX 1024 /* a directory, relative to the root of its drive */
#define CWD_SHARED (-1) /* cwd_set: for all processes of the node */
#define CWD_MAX 63   /* what GETCWD can return, without the 0 */

int drive_ok(int drv);
int user_dir(int drv, int user, const char *cwd, char *out, size_t n);
int is_user_area(const char *rel);
const char *cwd_get(int link, uint16_t oid, int opr, int drv);
void cwd_set(int link, uint16_t oid, int opr, int drv, const char *rel);
int cwd_text(const char *rel, char sep, char out[CWD_MAX + 1]);

unsigned attr_get(const char *path);
int attr_set(const char *path, unsigned bits);
int host_ro(const struct stat *st);
void set_read_only(const char *path, const struct stat *st, int ro, unsigned attr);
void dos_time(time_t t, uint16_t *ftime, uint16_t *fdate);

struct handle *handle_new(struct link *lk, struct session *s, const char *path, int drv, int user, uint8_t modebyte,
                          int check);
struct handle *fcb_handle(struct link *lk, struct session *s, uint8_t *fcb, int drv, int user, const char *cwd);
void handle_close(struct handle *h);
void put_token(uint8_t *fcb, struct handle *h);
uint8_t share_mode(uint8_t v);
int write_blocked(struct handle *h, uint32_t rec);
void clear_archive(struct handle *h);
int open_by_other(const char *path, int link, const uint8_t *key);
int open_by_path(const char *path);
void close_own(const char *path, int link, const uint8_t *key);
void path_moved(const char *from, const char *to);
void fifo_changed(void);

void name_gone(const char *dir, const char *name);

/* longname.c: module LONGNAME for T-function 41 */
#define LONGNAME_BASE 0x10
#define LONGNAME_COUNT 18
int ln_call(struct rq *q, int fn, int drv);
void ln_session_end(struct session *s);

#endif
