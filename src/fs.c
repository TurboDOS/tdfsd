/*
 * fs.c - serve TurboDOS file requests from Linux directories.
 *
 * Every request arrives as a NETREQ message: registers, user byte, the
 * caller's FCB and (for writes) a 128-byte record.  The reply is built in
 * place, the same way NETSVC does it: the message is copied, its FCB and
 * record are updated, MSGFCD gets the reply bit, and MSGLEN is set from the
 * reply bits 5 (FCB) and 6 (record).
 *
 * Host layout: remote drive X is a directory, user 0 is that directory and
 * user n (1-31) is its subdirectory "n".  Host names that fit 8.3 are shown
 * in upper case and matched without regard to case.  Others are left out, or
 * get a calculated short name on a drive with "long" in its line of the
 * configuration (names.c).  Attributes f1-f4, t2
 * and t3 live in the user.turbodos.attr xattr (the emu2-cpm86 format); t1
 * (read-only) is the host write permission.
 *
 * The directory is synthesized with 2K blocks and 16-bit block numbers, so
 * EXM=0 and each directory entry is one 16K logical extent.  That keeps FCB
 * extent arithmetic and directory listings consistent.
 *
 * FIFO files (attribute f1) work as in FFOMGR: record 0 is the header, the
 * rest a ring of records.  The header in the file is the only state.
 */
#include "fs.h"

#include <ctype.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/random.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <sys/types.h>
#include <sys/xattr.h>
#include <time.h>
#include <unistd.h>

/* ---- handles ----------------------------------------------------------- */

static struct handle handles[NHANDLES];
static uint16_t gen_counter;
static uint64_t lru_clock;

/* ---- sessions ---------------------------------------------------------- */

static struct session *sessions;

/* Per-(link, originator_node) current working directory per drive.
 * Persists across T0 process exits; cleared on link/node reset.
 * A process (OPR) that asks for it, FATDIR 0 with DH = 1, gets directories of
 * its own on the drives in `own`. All others share those of the node. */
struct cwd_node {
    struct cwd_node *next;
    int link;
    uint16_t oid;
    int opr;      /* or CWD_SHARED */
    uint16_t own; /* drives, one bit each */
    char rel[16][REL_MAX]; /* "" = drive root, else e.g. "JRL" or "JRL/SUB" */
};

static struct cwd_node *cwds;

const char *cwd_get(int link, uint16_t oid, int opr, int drv)
{
    const char *shared = "";
    if (drv < 0 || drv > 15)
        return "";
    for (struct cwd_node *c = cwds; c; c = c->next)
        if (c->link == link && c->oid == oid && (c->own & (1 << drv))) {
            if (c->opr == opr)
                return c->rel[drv];
            if (c->opr == CWD_SHARED)
                shared = c->rel[drv];
        }
    return shared;
}

void cwd_set(int link, uint16_t oid, int opr, int drv, const char *rel)
{
    if (drv < 0 || drv > 15)
        return;
    for (struct cwd_node *c = cwds; c; c = c->next) {
        if (c->link == link && c->oid == oid && c->opr == opr) {
            c->own |= 1 << drv;
            snprintf(c->rel[drv], sizeof(c->rel[drv]), "%s", rel);
            return;
        }
    }
    struct cwd_node *c = calloc(1, sizeof(*c));
    if (!c)
        return;
    c->link = link;
    c->oid = oid;
    c->opr = opr;
    c->own = 1 << drv;
    snprintf(c->rel[drv], sizeof(c->rel[drv]), "%s", rel);
    c->next = cwds;
    cwds = c;
}

static void cwd_free_link(int link)
{
    for (struct cwd_node **pp = &cwds; *pp;) {
        if ((*pp)->link == link) {
            struct cwd_node *d = *pp;
            *pp = d->next;
            free(d);
        } else
            pp = &(*pp)->next;
    }
}

static void cwd_free_node(int link, uint16_t oid)
{
    for (struct cwd_node **pp = &cwds; *pp;) {
        if ((*pp)->link == link && (*pp)->oid == oid) {
            struct cwd_node *d = *pp;
            *pp = d->next;
            free(d);
        } else
            pp = &(*pp)->next;
    }
}

static struct session *session_get(struct link *lk, const uint8_t *q, int create)
{
    uint8_t key[5] = {q[M_OID], q[M_OID + 1], q[M_OPR], q[M_LVL], 0};
    for (struct session *s = sessions; s; s = s->next)
        if (s->link == lk->id && !memcmp(s->key, key, 5))
            return s;
    if (!create)
        return NULL;
    struct session *s = calloc(1, sizeof(*s));
    if (!s)
        return NULL;
    s->link = lk->id;
    memcpy(s->key, key, 5);
    s->next = sessions;
    sessions = s;
    return s;
}

/* a lock was released or a FIFO changed: retry the requests that wait */
static int wake_pending;

void fifo_changed(void)
{
    wake_pending = 1;
}

void handle_close(struct handle *h)
{
    if (!h->used)
        return;
    if (h->nlocks || h->all_lock || h->deny || h->wlock)
        wake_pending = 1;
    close(h->fd);
    free(h->locks);
    h->locks = NULL;
    h->nlocks = h->caplocks = 0;
    h->used = 0;
}

static int same_owner(const struct handle *a, const struct handle *b)
{
    return a->link == b->link && !memcmp(a->sess, b->sess, 5);
}

static int same_file(const struct handle *a, const struct handle *b)
{
    return a->dev == b->dev && a->ino == b->ino;
}

/* Is the file at PATH open by anyone but (link, key)? */
int open_by_other(const char *path, int link, const uint8_t *key)
{
    struct stat st;
    if (stat(path, &st))
        return 0;
    for (int i = 0; i < NHANDLES; i++) {
        struct handle *h = &handles[i];
        if (h->used && h->dev == st.st_dev && h->ino == st.st_ino && !(h->link == link && !memcmp(h->sess, key, 5)))
            return 1;
    }
    return 0;
}

/* Is it open through LONGNAME? */
int open_by_path(const char *path)
{
    struct stat st;
    if (stat(path, &st))
        return 0;
    for (int i = 0; i < NHANDLES; i++)
        if (handles[i].used && handles[i].bypath && handles[i].dev == st.st_dev && handles[i].ino == st.st_ino)
            return 1;
    return 0;
}

/* PATH after FROM has become TO.  0 if it isn't FROM or in it. */
static int moved(const char *path, const char *from, const char *to, char *out, size_t n)
{
    size_t len = strlen(from);
    if (strncmp(path, from, len) || (path[len] && path[len] != '/'))
        return 0;
    return (size_t)snprintf(out, n, "%s%s", to, path + len) < n;
}

/* The file or directory FROM is called TO now: files that are open and
 * current directories go along. */
void path_moved(const char *from, const char *to)
{
    char path[sizeof(cfg.drive[0]) + REL_MAX + 1], out[PATH_MAX];
    for (int i = 0; i < NHANDLES; i++)
        if (handles[i].used && moved(handles[i].path, from, to, out, sizeof(out)))
            strcpy(handles[i].path, out);
    for (struct cwd_node *c = cwds; c; c = c->next)
        for (int drv = 0; drv < 16; drv++) {
            size_t root = strlen(cfg.drive[drv]);
            if (!root || !c->rel[drv][0])
                continue;
            snprintf(path, sizeof(path), "%.1023s/%.1023s", cfg.drive[drv], c->rel[drv]);
            if (moved(path, from, to, out, sizeof(out)) && !strncmp(out, cfg.drive[drv], root) && out[root] == '/')
                snprintf(c->rel[drv], sizeof(c->rel[drv]), "%s", out + root + 1);
        }
}

/* Close this owner's handles on PATH (implicit close before delete etc.) */
void close_own(const char *path, int link, const uint8_t *key)
{
    struct stat st;
    if (stat(path, &st))
        return;
    for (int i = 0; i < NHANDLES; i++) {
        struct handle *h = &handles[i];
        if (h->used && h->dev == st.st_dev && h->ino == st.st_ino && h->link == link && !memcmp(h->sess, key, 5))
            handle_close(h);
    }
}

/* Requests that wait: for a lock (COMPAT "suspend" flag), or for a FIFO in
 * suspend mode to have a record or room */
struct pend {
    struct pend *next;
    struct link *lk;
    int len;
    uint8_t msg[LK_MAXMSG];
};
static struct pend *pending;

static int pend_of(const struct pend *p, int link, const uint8_t *key)
{
    return p->lk->id == link && !memcmp(p->msg + M_OID, key, 2) && p->msg[M_OPR] == key[2] && p->msg[M_LVL] == key[3];
}

static int pend_add(struct link *lk, const uint8_t *msg, int len)
{
    struct pend *p = calloc(1, sizeof(*p)), **pp = &pending;
    if (!p)
        return 0;
    p->lk = lk;
    p->len = len;
    memcpy(p->msg, msg, (size_t)len);
    while (*pp)
        pp = &(*pp)->next;
    *pp = p;
    return 1;
}

static void pend_drop(int link, const uint8_t *key)
{
    for (struct pend **pp = &pending; *pp;) {
        struct pend *p = *pp;
        if (pend_of(p, link, key)) {
            *pp = p->next;
            free(p);
        } else
            pp = &p->next;
    }
}

static void session_free(struct session *s)
{
    pend_drop(s->link, s->key);
    prt_session_end(s->link, s->key);
    ln_session_end(s);
    for (int i = 0; i < NHANDLES; i++)
        if (handles[i].used && handles[i].link == s->link && !memcmp(handles[i].sess, s->key, 5))
            handle_close(&handles[i]);
    struct session **pp = &sessions;
    while (*pp && *pp != s)
        pp = &(*pp)->next;
    if (*pp)
        *pp = s->next;
    free(s->found);
    free(s);
}

void fs_link_reset(struct link *lk)
{
    for (struct pend **pp = &pending; *pp;) {
        if ((*pp)->lk == lk) {
            struct pend *d = *pp;
            *pp = d->next;
            free(d);
        } else
            pp = &(*pp)->next;
    }
    struct session *s = sessions, *n;
    for (; s; s = n) {
        n = s->next;
        if (s->link == lk->id)
            session_free(s);
    }
    for (int i = 0; i < NHANDLES; i++)
        if (handles[i].used && handles[i].link == lk->id)
            handle_close(&handles[i]);
    cwd_free_link(lk->id);
}

void fs_node_reset(struct link *lk, uint16_t node)
{
    for (struct pend **pp = &pending; *pp;) {
        struct pend *p = *pp;
        uint16_t oid = p->msg[M_OID] | (p->msg[M_OID + 1] << 8);
        if (p->lk == lk && oid == node) {
            *pp = p->next;
            free(p);
        } else
            pp = &(*pp)->next;
    }
    struct session *s = sessions, *n;
    for (; s; s = n) {
        n = s->next;
        uint16_t oid = s->key[0] | (s->key[1] << 8);
        if (s->link == lk->id && oid == node)
            session_free(s);
    }
    for (int i = 0; i < NHANDLES; i++) {
        uint16_t oid = handles[i].sess[0] | (handles[i].sess[1] << 8);
        if (handles[i].used && handles[i].link == lk->id && oid == node)
            handle_close(&handles[i]);
    }
    cwd_free_node(lk->id, node);
}

/* ---- names ------------------------------------------------------------- */

static int has_wild(const uint8_t *n)
{
    for (int i = 0; i < 11; i++)
        if ((n[i] & 0x7F) == '?')
            return 1;
    return 0;
}

static int match11(const uint8_t *pat, const uint8_t *name)
{
    for (int i = 0; i < 11; i++) {
        int p = toupper(pat[i] & 0x7F);
        if (p != '?' && p != (name[i] & 0x7F))
            return 0;
    }
    return 1;
}

int user_dir(int drv, int user, const char *cwd, char *out, size_t n)
{
    if (drv < 0 || drv > 15 || !cfg.drive[drv][0])
        return -1;
    if (user == 0) {
        if (cwd && cwd[0])
            snprintf(out, n, "%s/%s", cfg.drive[drv], cwd);
        else
            snprintf(out, n, "%s", cfg.drive[drv]);
    } else
        snprintf(out, n, "%s/%d", cfg.drive[drv], user);
    return 0;
}

unsigned attr_get(const char *path)
{
    uint8_t b = 0;
    if (getxattr(path, XATTR_NAME, &b, 1) != 1)
        return 0;
    return b & 0x3F;
}

int attr_set(const char *path, unsigned bits)
{
    uint8_t b = bits & 0x3F;
    if (!b) {
        if (removexattr(path, XATTR_NAME) && errno != ENODATA && errno != ENOTSUP)
            return -1;
        return 0;
    }
    return setxattr(path, XATTR_NAME, &b, 1, 0) ? -1 : 0;
}

/* The last-record byte count of an empty file.  TurboDOS/PC stores the user
 * number a sub-directory entry points to there (C30 with f6), and a host
 * file of 0 bytes has no last record to hold it. */
#define XATTR_LRBC "user.turbodos.lrbc"

static uint8_t lrbc_get(const char *path)
{
    uint8_t b = 0;
    if (getxattr(path, XATTR_LRBC, &b, 1) != 1)
        return 0;
    return b;
}

int host_ro(const struct stat *st)
{
    return !(st->st_mode & S_IWUSR);
}

/* Find the host file for an exact (no wildcard) name.  An exact upper-case
 * host name wins over other case variants. */
static int find_file(int drv, int user, const char *cwd, const uint8_t *n11, char *path, size_t plen)
{
    char dir[PATH_MAX - 300], want[16];
    if (user_dir(drv, user, cwd, dir, sizeof(dir)) || !name11_to_host(n11, want))
        return -1;
    snprintf(path, plen, "%s/%s", dir, want);
    struct stat st;
    if (stat(path, &st) == 0 && S_ISREG(st.st_mode))
        return 0;
    DIR *d = opendir(dir);
    if (!d)
        return -1;
    struct dirent *e;
    int found = -1;
    while ((e = readdir(d))) {
        if (strcasecmp(e->d_name, want))
            continue;
        snprintf(path, plen, "%s/%s", dir, e->d_name);
        if (stat(path, &st) == 0 && S_ISREG(st.st_mode)) {
            found = 0;
            break;
        }
    }
    closedir(d);
    char name[256];
    if (found && cfg.drive_long[drv] && !dir_find_short(dir, n11, name) && name[0] != '.') {
        snprintf(path, plen, "%s/%s", dir, name);
        if (stat(path, &st) == 0 && S_ISREG(st.st_mode))
            found = 0;
    }
    return found;
}

/* ---- names that come back ------------------------------------------------ */

/* WordStar and many others write a new file, rename the old one to .BAK or
 * delete it, and give the new one the old name.  They only know the short
 * name, so the long one would be lost.  As in Windows, it comes back if the
 * short one does, in the same directory and within 15 seconds. */
#define GONE_MS 15000
#define NGONE 16
static struct {
    dev_t dev;
    ino_t ino;
    uint64_t at;
    uint8_t n11[11];
    char name[256];
} gone[NGONE];

/* The file NAME of DIR was deleted or has another name now */
void name_gone(const char *dir, const char *name)
{
    uint8_t n11[11];
    struct stat st;
    if (fcb_name(name, n11) || name[0] == '.' || stat(dir, &st))
        return;
    int k = 0;
    for (int i = 1; i < NGONE; i++)
        if (gone[i].at < gone[k].at)
            k = i;
    gone[k].dev = st.st_dev;
    gone[k].ino = st.st_ino;
    gone[k].at = now_ms();
    memcpy(gone[k].n11, n11, 11);
    snprintf(gone[k].name, sizeof(gone[k].name), "%s", name);
}

/* NAME is going to be made in DIR: the long name for it, if one has just gone */
static void name_back(const char *dir, char name[256])
{
    uint8_t n11[11];
    struct stat st;
    if (!host_to_11(name, n11) || stat(dir, &st))
        return;
    int k = -1;
    for (int i = 0; i < NGONE; i++)
        if (gone[i].at && now_ms() - gone[i].at < GONE_MS && gone[i].dev == st.st_dev && gone[i].ino == st.st_ino &&
            !memcmp(gone[i].n11, n11, 11) && (k < 0 || gone[i].at > gone[k].at))
            k = i;
    if (k < 0)
        return;
    char path[PATH_MAX + 260];
    snprintf(path, sizeof(path), "%s/%s", dir, gone[k].name);
    if (lstat(path, &st) && errno == ENOENT)
        snprintf(name, 256, "%s", gone[k].name);
    gone[k].at = 0;
}

/* As find_file, plus global files (t2) under user 0. *guser gets the user
 * the file was found under. */
/* .CMD, .386 or .EXE: what the command line searches for (attribute bits masked) */
static int is_program(const uint8_t *n11)
{
    char t[4];
    for (int i = 0; i < 3; i++)
        t[i] = (char)toupper(n11[8 + i] & 0x7F);
    t[3] = 0;
    return !strcmp(t, "CMD") || !strcmp(t, "386") || !strcmp(t, "EXE");
}

static int find_open(int drv, int user, const char *cwd, const uint8_t *n11, char *path, size_t plen, int *guser)
{
    *guser = user;
    if (find_file(drv, user, cwd, n11, path, plen) == 0)
        return 0;
    /* A: root fallback for programs while in a subdirectory (like FATMGR's
     * DOOPNC): commands such as DIR.CMD stay reachable after CD/TPC3. */
    if (user == 0 && drv == 0 && cwd && cwd[0] && is_program(n11) &&
        find_file(drv, 0, "", n11, path, plen) == 0)
        return 0;
    if (user != 0 && find_file(drv, 0, "", n11, path, plen) == 0 && (attr_get(path) & A_T2)) {
        *guser = 0;
        return 0;
    }
    return -1;
}

/* ---- directory listing ------------------------------------------------- */

struct fent {
    uint8_t user;
    uint8_t name[11];
    uint32_t nrec;
    uint8_t lastbytes;
    unsigned attr;
    int ro;
};

static int fent_cmp(const void *a, const void *b)
{
    const struct fent *x = a, *y = b;
    if (x->user != y->user)
        return x->user - y->user;
    return memcmp(x->name, y->name, 11);
}

/* All files of one user area that programs with FCBs can see; appends to *v. */
static void list_user(int drv, int user, const char *cwd, struct fent **v, int *n, int *cap)
{
    char dir[PATH_MAX];
    struct dname *names;
    int count = user_dir(drv, user, cwd, dir, sizeof(dir)) ? -1 : dir_names(dir, 1, &names);
    if (count < 0)
        return;
    for (int i = 0; i < count; i++) {
        const struct dname *x = &names[i];
        if (x->hidden || !(x->fits || cfg.drive_long[drv]))
            continue;
        char p[PATH_MAX + 260];
        snprintf(p, sizeof(p), "%s/%s", dir, x->name);
        if (*n == *cap) {
            *cap = *cap ? *cap * 2 : 64;
            *v = realloc(*v, (size_t)*cap * sizeof(**v));
        }
        struct fent *f = &(*v)[(*n)++];
        f->user = (uint8_t)user;
        memcpy(f->name, x->n11, 11);
        uint64_t recs = ((uint64_t)x->st.st_size + 127) / 128;
        f->nrec = recs > MAXREC ? MAXREC : (uint32_t)recs;
        f->lastbytes = x->st.st_size ? (uint8_t)(x->st.st_size % 128) : lrbc_get(p);
        f->attr = attr_get(p);
        f->ro = host_ro(&x->st);
    }
    dir_names_free(names, count);
}

static void name_attrs(uint8_t *n11, unsigned attr, int ro)
{
    static const uint8_t pos[6] = {0, 1, 2, 3, 9, 10}; /* f1-f4, t2, t3 */
    for (int i = 0; i < 6; i++)
        if (attr & (1u << i))
            n11[pos[i]] |= 0x80;
    if (ro)
        n11[8] |= 0x80;
}

static unsigned attrs_from_name(const uint8_t *n11)
{
    static const uint8_t pos[6] = {0, 1, 2, 3, 9, 10};
    unsigned a = 0;
    for (int i = 0; i < 6; i++)
        if (n11[pos[i]] & 0x80)
            a |= 1u << i;
    return a;
}

/* Directory entries of one file: one per 16K extent.  With 2K blocks and
 * more than 255 blocks, a directory entry maps 8 blocks = 16K (EXM=0). */
static int file_entries(const struct fent *f, struct dirent32 *out, uint16_t *blk)
{
    uint32_t nx = f->nrec ? (f->nrec + 127) / 128 : 1;
    if (out) {
        for (uint32_t x = 0; x < nx; x++) {
            uint8_t *e = out[x].e;
            memset(e, 0, 32);
            e[0] = f->user;
            memcpy(e + 1, f->name, 11);
            name_attrs(e + 1, f->attr, f->ro);
            e[F_EX] = x & 0x1F;
            e[F_S2] = (uint8_t)(x >> 5);
            uint32_t rc = f->nrec - x * 128;
            if (f->nrec == 0)
                rc = 0;
            e[F_RC] = rc > 128 ? 128 : (uint8_t)rc;
            if (x == nx - 1)
                e[F_S1] = f->lastbytes;
            for (int b = 0; b < (e[F_RC] + 15) / 16; b++) {
                uint16_t n = (*blk)++;
                if (*blk == 0)
                    *blk = 16;
                e[F_D0 + 2 * b] = n & 0xFF;
                e[F_D0 + 2 * b + 1] = n >> 8;
            }
        }
    }
    return (int)nx;
}

/* The volume label TurboDOS keeps in directory entry 0 (first byte 0xE5,
 * RC 0xFF, linear directory).  Its name is the host directory's name. */
static void volume_label(int drv, uint8_t *e)
{
    memset(e, 0, 32);
    e[0] = 0xE5;
    memset(e + 1, ' ', 11);
    const char *b = strrchr(cfg.drive[drv], '/');
    b = b && b[1] ? b + 1 : cfg.drive[drv];
    for (int i = 0; i < 11 && b[i]; i++)
        e[1 + i] = (uint8_t)toupper((unsigned char)b[i]) & 0x7F;
    e[F_RC] = 0xFF;
}

/* ---- FCB helpers -------------------------------------------------------- */

static uint32_t fcb_rr(const uint8_t *fcb)
{
    return fcb[F_R0] | (fcb[F_R0 + 1] << 8) | ((uint32_t)fcb[F_R0 + 2] << 16);
}

static void fcb_set_rr(uint8_t *fcb, uint32_t r)
{
    fcb[F_R0] = r & 0xFF;
    fcb[F_R0 + 1] = (r >> 8) & 0xFF;
    fcb[F_R0 + 2] = (r >> 16) & 0xFF;
}

/* S2 is a full byte, as in FILMGR: 256 * 32 extents = 128 MB */
static uint32_t fcb_seqpos(const uint8_t *fcb)
{
    uint32_t ext = (uint32_t)fcb[F_S2] * 32 + (fcb[F_EX] & 0x1F);
    return ext * 128 + fcb[F_CR];
}

static void fcb_set_pos(uint8_t *fcb, uint32_t rec, uint32_t nrec)
{
    /* after the last record: CR = 128 in the last extent, not back to 0 */
    uint32_t ext = rec < MAXREC ? rec / 128 : MAXREC / 128 - 1;
    fcb[F_EX] = ext & 0x1F;
    fcb[F_S2] = (uint8_t)(ext >> 5);
    fcb[F_CR] = rec < MAXREC ? rec % 128 : 128;
    int64_t rc = (int64_t)nrec - (int64_t)ext * 128;
    fcb[F_RC] = rc <= 0 ? 0 : rc > 128 ? 128 : (uint8_t)rc;
}

/* ---- handles ------------------------------------------------------------ */

static struct handle *token_handle(const uint8_t *fcb)
{
    if (fcb[F_D0] != TOKEN0 || fcb[F_D0 + 1] != TOKEN1)
        return NULL;
    int i = fcb[F_D0 + 2] | (fcb[F_D0 + 3] << 8);
    uint16_t g = fcb[F_D0 + 4] | (fcb[F_D0 + 5] << 8);
    if (i >= NHANDLES || !handles[i].used || handles[i].gen != g)
        return NULL;
    return &handles[i];
}

void put_token(uint8_t *fcb, struct handle *h)
{
    int i = (int)(h - handles);
    memset(fcb + F_D0, 0, 16);
    fcb[F_D0] = TOKEN0;
    fcb[F_D0 + 1] = TOKEN1;
    fcb[F_D0 + 2] = i & 0xFF;
    fcb[F_D0 + 3] = i >> 8;
    fcb[F_D0 + 4] = h->gen & 0xFF;
    fcb[F_D0 + 5] = h->gen >> 8;
    fcb[F_D0 + 6] = (uint8_t)h->user;
    fcb[F_D0 + 7] = (uint8_t)(h->acc | h->deny << 2 | h->mode);
    for (int k = 0; k < 4; k++)
        fcb[F_D0 + 8 + k] = (uint8_t)(h->ino >> (8 * k));
    fcb[F_D0 + 12] = strchr(h->path + strlen(cfg.drive[h->drv]) + 1, '/') && !h->user;
}

/* mode byte as kept in the token: access (bits 0-1), deny (2-3), flags */
struct handle *handle_new(struct link *lk, struct session *s, const char *path, int drv, int user,
                                 uint8_t modebyte, int check)
{
    struct handle *h = NULL;
    for (int i = 0; i < NHANDLES && !h; i++)
        if (!handles[i].used)
            h = &handles[i];
    if (!h) { /* evict the least recently used plain open: its FCB reopens by name */
        for (int i = 0; i < NHANDLES; i++) {
            struct handle *c = &handles[i];
            if (c->deny || c->nlocks || c->all_lock || c->wlock)
                continue;
            if (!h || c->lru < h->lru)
                h = c;
        }
        if (!h) {
            logmsg(0, "out of file handles");
            errno = ENFILE;
            return NULL;
        }
        handle_close(h);
    }
    int writable = 1;
    int fd = open(path, O_RDWR | O_CLOEXEC);
    if (fd < 0 && (errno == EACCES || errno == EROFS || errno == EPERM)) {
        writable = 0;
        fd = open(path, O_RDONLY | O_CLOEXEC);
    }
    if (fd < 0)
        return NULL;
    struct stat st;
    if (fstat(fd, &st)) {
        close(fd);
        return NULL;
    }
    if (host_ro(&st))
        writable = 0; /* t1, even for root */
    struct handle n;
    memset(&n, 0, sizeof(n));
    n.used = 1;
    n.fd = fd;
    n.writable = writable && !cfg.drive_ro[drv];
    n.acc = modebyte & 3;
    n.deny = (modebyte >> 2) & 3;
    n.mode = modebyte & (MODE_PERM | MODE_SHARED);
    if (!n.writable && (n.acc & ACC_W)) { /* read-only file: read-only mode */
        n.acc = ACC_R;
        n.deny = 0;
        n.mode &= ~MODE_SHARED;
    }
    n.dev = st.st_dev;
    n.ino = st.st_ino;
    n.drv = drv;
    n.user = user;
    n.fifo = (attr_get(path) & A_F1) != 0;
    if (n.fifo) { /* always shared: a reader that waits must not keep writers out */
        n.acc = n.writable ? ACC_R | ACC_W : ACC_R;
        n.deny = 0;
        n.mode = 0;
    }
    n.link = lk->id;
    if (s)
        memcpy(n.sess, s->key, 5);
    if (check) {
        for (int i = 0; i < NHANDLES; i++) {
            struct handle *o = &handles[i];
            if (!o->used || !same_file(o, &n) || same_owner(o, &n))
                continue;
            if ((n.acc & o->deny) || (o->acc & n.deny)) {
                logmsg(1, "%s: open refused, in use by link %d", path, o->link);
                close(fd);
                errno = EBUSY;
                return NULL;
            }
        }
    }
    *h = n;
    if (!gen_counter) /* a token from before a restart must not fit a new handle */
        if (getrandom(&gen_counter, sizeof(gen_counter), GRND_NONBLOCK) < 0)
            gen_counter = (uint16_t)time(NULL);
    h->gen = ++gen_counter;
    h->lru = ++lru_clock;
    snprintf(h->path, sizeof(h->path), "%s", path);
    return h;
}

static uint32_t token_ino(const uint8_t *fcb)
{
    return fcb[F_D0 + 8] | fcb[F_D0 + 9] << 8 | fcb[F_D0 + 10] << 16 | (uint32_t)fcb[F_D0 + 11] << 24;
}

/* Is PATH the file that the token in the FCB was made for? */
static int token_fits(const uint8_t *fcb, const char *path)
{
    struct stat st;
    return !stat(path, &st) && S_ISREG(st.st_mode) && (uint32_t)st.st_ino == token_ino(fcb);
}

/* Look for the token's file in the directories under DIR.  LEFT limits how
 * many are read, because every other client waits meanwhile.  Its name may be
 * a calculated one, even where those aren't shown: LONGNAME opens all files. */
static int token_search(const uint8_t *fcb, char *dir, size_t n, int depth, int *left)
{
    DIR *d = depth > 16 || --*left < 0 ? NULL : opendir(dir);
    if (!d)
        return -1;
    size_t len = strlen(dir);
    struct dirent *e;
    int rc = -1;
    while (rc && (e = readdir(d))) {
        struct stat st;
        uint8_t n11[11];
        if (!strcmp(e->d_name, ".") || !strcmp(e->d_name, "..") ||
            snprintf(dir + len, n - len, "/%s", e->d_name) >= (int)(n - len))
            continue;
        fcb_name(e->d_name, n11);
        if (match11(fcb + 1, n11) && token_fits(fcb, dir))
            rc = 0;
        else if (e->d_name[0] != '.' && *left > 0 &&
                 (e->d_type == DT_DIR || (e->d_type == DT_UNKNOWN && !lstat(dir, &st) && S_ISDIR(st.st_mode))))
            rc = token_search(fcb, dir, n, depth + 1, left);
    }
    closedir(d);
    if (rc)
        dir[len] = 0;
    return rc;
}

/* The same in one directory only */
static int token_in(const uint8_t *fcb, int drv, int user, const char *cwd, char *path, size_t n)
{
    int left = 1;
    return user_dir(drv, user, cwd, path, n) ? -1 : token_search(fcb, path, n, 0, &left);
}

/* A requester may keep its old token and send it every time (a DOS client
 * after a restart of tdfsd).  This finds the handle that its first request
 * reopened, so that the file isn't opened again for each one. */
static struct handle *byname_handle(struct link *lk, struct session *s, int drv, uint32_t ino, uint8_t mode)
{
    if (!s)
        return NULL;
    for (int i = 0; i < NHANDLES; i++) {
        struct handle *h = &handles[i];
        if (h->used && h->byname == (mode | 0x100) && h->drv == drv && (uint32_t)h->ino == ino && h->link == lk->id && !memcmp(h->sess, s->key, 5))
            return h;
    }
    return NULL;
}

/* The handle for an open FCB: its token, or a reopen by name when the
 * token is stale (server restart, eviction). */
struct handle *fcb_handle(struct link *lk, struct session *s, uint8_t *fcb, int drv, int user, const char *cwd)
{
    struct handle *h = token_handle(fcb);
    if (h && h->drv == drv) {
        h->lru = ++lru_clock;
        return h;
    }
    int is_token = fcb[F_D0] == TOKEN0 && fcb[F_D0 + 1] == TOKEN1;
    uint8_t mode = is_token ? fcb[F_D0 + 7] : (ACC_R | ACC_W);
    if (is_token && (h = byname_handle(lk, s, drv, token_ino(fcb), mode)) != NULL) {
        h->lru = ++lru_clock;
        put_token(fcb, h);
        return h;
    }
    char path[PATH_MAX];
    int guser;
    int gone = find_open(drv, user, cwd, fcb + 1, path, sizeof(path), &guser);
    int tuser = fcb[F_D0 + 6] & 0x1F;
    if (is_token && (gone || !token_fits(fcb, path)) &&
        (!token_in(fcb, drv, tuser, cwd, path, sizeof(path)) || !token_in(fcb, drv, tuser, "", path, sizeof(path)))) {
        guser = tuser;
        gone = 0;
    } else if (is_token && (gone || !token_fits(fcb, path)) && fcb[F_D0 + 12] != 1) {
        /* not in a directory: don't take a namesake in the current one */
        gone = find_open(drv, user, "", fcb + 1, path, sizeof(path), &guser);
    } else if (is_token && (gone || !token_fits(fcb, path))) {
        /* opened in a directory (FATDIR) that isn't the current one now */
        int left = 10000;
        guser = 0;
        snprintf(path, sizeof(path), "%s", cfg.drive[drv]);
        gone = token_search(fcb, path, sizeof(path), 0, &left);
    }
    if (gone)
        return NULL;
    struct stat st;
    if (!stat(path, &st) && (h = byname_handle(lk, s, drv, (uint32_t)st.st_ino, mode)) != NULL) {
        h->lru = ++lru_clock;
        put_token(fcb, h);
        return h;
    }
    h = handle_new(lk, s, path, drv, guser, mode, 0);
    if (h) {
        h->byname = mode | 0x100;
        put_token(fcb, h);
        logmsg(2, "reopened %s by name", path);
    }
    return h;
}

static uint32_t handle_nrec(struct handle *h, uint8_t *lastbytes)
{
    struct stat st;
    if (fstat(h->fd, &st))
        return 0;
    if (lastbytes)
        *lastbytes = (uint8_t)(st.st_size % 128);
    uint64_t r = ((uint64_t)st.st_size + 127) / 128;
    return r > MAXREC ? MAXREC : (uint32_t)r;
}

static int rec_read(struct handle *h, uint32_t rec, uint8_t *buf)
{
    ssize_t n = pread(h->fd, buf, 128, (off_t)rec * 128);
    if (n <= 0)
        return 1;
    if (n < 128)
        memset(buf + n, 0x1A, 128 - (size_t)n);
    return 0;
}

void clear_archive(struct handle *h)
{
    unsigned a = attr_get(h->path);
    if (a & A_T3)
        attr_set(h->path, a & ~A_T3);
}

/* 8 if another owner's lock or open mode stops this open writing REC */
int write_blocked(struct handle *h, uint32_t rec)
{
    for (int i = 0; i < NHANDLES; i++) {
        struct handle *o = &handles[i];
        if (!o->used || o == h || !same_file(o, h) || same_owner(o, h))
            continue;
        if (o->all_lock || ((h->mode & MODE_PERM) && ((o->deny & ACC_W) || o->wlock)))
            return 8;
        for (int k = 0; k < o->nlocks; k++)
            if (!o->locks[k].bytes && rec >= o->locks[k].start && rec < o->locks[k].start + o->locks[k].len)
                return 8;
    }
    return 0;
}

static int rec_write(struct handle *h, uint32_t rec, const uint8_t *buf)
{
    if (!h->writable || (!(h->acc & ACC_W) && !(h->mode & MODE_PERM)))
        return 2;
    int b = write_blocked(h, rec);
    if (b)
        return b;
    if (h->mode & MODE_PERM)
        h->wlock = 1;
    if (pwrite(h->fd, buf, 128, (off_t)rec * 128) != 128) {
        logmsg(0, "%s: write failed: %s", h->path, strerror(errno));
        return 2;
    }
    clear_archive(h);
    return 0;
}

/* ---- FIFO files ----------------------------------------------------------- */

/* Header, record 0 (Programmer's Guide, FIFO Files): type (0 = RAM), mode
 * (0 = error code, FF = suspend), then the words maximum size, current size,
 * last record read and last record written.  A RAM FIFO holds at most 127
 * records, as in TurboDOS, but is kept in the file like a disk FIFO. */
struct fifo {
    uint8_t b[10];
    unsigned max, cur, rd, wr;
};

#define FIFO_WAIT 0x100 /* not a return code: the request has to wait */

static int fifo_load(struct handle *h, struct fifo *f)
{
    if (pread(h->fd, f->b, sizeof(f->b), 0) != (ssize_t)sizeof(f->b))
        return -1;
    f->max = f->b[2] | f->b[3] << 8;
    f->cur = f->b[4] | f->b[5] << 8;
    f->rd = f->b[6] | f->b[7] << 8;
    f->wr = f->b[8] | f->b[9] << 8;
    if (f->b[0] == 0 && f->max > 127)
        f->max = 127;
    return f->cur > f->max ? -1 : 0;
}

static int fifo_store(struct handle *h, struct fifo *f)
{
    if (f->cur == 0) /* empty: start over */
        f->rd = f->wr = 0;
    unsigned v[3] = {f->cur, f->rd, f->wr};
    for (int i = 0; i < 3; i++) {
        f->b[4 + 2 * i] = v[i] & 0xFF;
        f->b[5 + 2 * i] = v[i] >> 8;
    }
    if (pwrite(h->fd, f->b, sizeof(f->b), 0) != (ssize_t)sizeof(f->b)) {
        logmsg(0, "%s: FIFO header write failed: %s", h->path, strerror(errno));
        return -1;
    }
    wake_pending = 1;
    return 0;
}

/* C20 on a FIFO: take the oldest record.  NOWAIT: interface attribute f5. */
static int fifo_read(struct handle *h, uint8_t *buf, int nowait)
{
    struct fifo f;
    if (!h->writable || fifo_load(h, &f))
        return 0xFF;
    if (f.cur == 0)
        return f.b[1] && !nowait ? FIFO_WAIT : 1;
    f.rd = f.rd >= f.max ? 1 : f.rd + 1;
    if (rec_read(h, f.rd, buf)) {
        logmsg(0, "%s: FIFO record %u is missing", h->path, f.rd);
        return 0xFF;
    }
    f.cur--;
    return fifo_store(h, &f) ? 0xFF : 0;
}

/* C21 on a FIFO: append a record. */
static int fifo_write(struct handle *h, const uint8_t *buf, int nowait)
{
    struct fifo f;
    if (!h->writable)
        return 2;
    if (fifo_load(h, &f))
        return 0xFF;
    if (f.cur >= f.max)
        return f.b[1] && !nowait ? FIFO_WAIT : 2;
    f.wr = f.wr >= f.max ? 1 : f.wr + 1;
    if (pwrite(h->fd, buf, 128, (off_t)f.wr * 128) != 128) {
        logmsg(0, "%s: write failed: %s", h->path, strerror(errno));
        return 2;
    }
    f.cur++;
    if (fifo_store(h, &f))
        return 2;
    clear_archive(h);
    return 0;
}

/* ---- request context ------------------------------------------------------ */

int drive_ok(int drv)
{
    return drv >= 0 && drv < 16 && cfg.drive[drv][0];
}

#define M_EXCL (ACC_R | ACC_W | (ACC_R | ACC_W) << 2)
#define M_SHARED (ACC_R | ACC_W | MODE_SHARED)
#define M_PERM (ACC_R | MODE_PERM)

static uint8_t m_readonly(const uint8_t *fcb)
{
    return (fcb[F_COMPAT] & 0x10) ? ACC_R : (ACC_R | ACC_W << 2); /* mixed-mode flag */
}

/* Open mode from the interface attributes f5/f6 and the COMPAT flags
 * (Programmer's Guide, File Locks). */
static uint8_t open_mode(const uint8_t *fcb, int make)
{
    int f5 = (fcb[5] & 0x80) != 0, f6 = (fcb[6] & 0x80) != 0;
    int perm = (fcb[F_COMPAT] & 0x80) != 0;
    if (make)
        return f5 ? M_SHARED : perm ? M_PERM : M_EXCL;
    if (!f6)
        return f5 ? M_SHARED : perm ? M_PERM : M_EXCL;
    if (!f5)
        return m_readonly(fcb);
    return perm ? M_EXCL : m_readonly(fcb);
}

/* T44/T45 sharing vector: DR DW DC DP | AR AW AC AP */
uint8_t share_mode(uint8_t v)
{
    uint8_t m = 0;
    if (v & 0x0B)
        m |= ACC_R;
    if (v & 0x04)
        m |= ACC_W;
    if (v & 0x80)
        m |= ACC_R << 2;
    if (v & 0x40)
        m |= ACC_W << 2;
    if (!(m & 3))
        m |= ACC_R;
    if ((m & ACC_W) && !(m & (ACC_W << 2)))
        m |= MODE_SHARED;
    return m;
}

static int c_open(struct rq *q)
{
    uint8_t *fcb = q->fcb;
    char path[PATH_MAX];
    int guser;
    if (!drive_ok(q->drv) || has_wild(fcb + 1))
        return 0xFF;
    if (find_open(q->drv, q->user, q->cwd, fcb + 1, path, sizeof(path), &guser))
        return 0xFF;
    struct handle *old = token_handle(fcb);
    if (old && !strcmp(old->path, path))
        handle_close(old);
    uint8_t mode = q->fn == 44 ? share_mode(q->r[M_CH]) : open_mode(fcb, 0);
    struct handle *h = handle_new(q->lk, q->s, path, q->drv, guser, mode, 1);
    if (!h)
        return 0xFF;
    struct fifo ff;
    if (h->fifo && (q->load || fifo_load(h, &ff))) { /* bad header, or a program load */
        handle_close(h);
        return 0xFF;
    }
    uint8_t last = 0;
    uint32_t nrec = handle_nrec(h, &last);
    if (nrec == 0)
        last = lrbc_get(path); /* a sub-directory entry: its user number */
    uint32_t ext = (uint32_t)fcb[F_S2] * 32 + (fcb[F_EX] & 0x1F);
    if (q->fn != 44)
        ext = fcb[F_EX] & 0x1F; /* C15 zeroes S2; T44 does not */
    if (ext > 0 && ext * 128 >= nrec) {
        handle_close(h);
        return 0xFF;
    }
    int want_bytes = fcb[F_CR] == 0xFF;
    /* names come back with their directory attributes, interface bits kept */
    for (int i = 1; i <= 11; i++)
        fcb[i] = (uint8_t)toupper(fcb[i] & 0x7F) | ((i >= 5 && i <= 8) ? (fcb[i] & 0x80) : 0);
    struct stat st;
    stat(path, &st);
    name_attrs(fcb + 1, attr_get(path), host_ro(&st));
    fcb[F_S1] = 0;
    uint8_t cr = fcb[F_CR];
    fcb_set_pos(fcb, ext * 128, nrec);
    fcb[F_CR] = want_bytes ? last : cr;
    if (q->fn == 44 && q->r[M_BL] == 1)
        fcb[F_CR] = last;
    if (q->fn == 44 && q->r[M_BL] == 0xFF) {
        struct stat hs;
        fstat(h->fd, &hs);
        uint32_t len = hs.st_size > 0xFFFFFFFF ? 0xFFFFFFFF : (uint32_t)hs.st_size;
        fcb[F_CR] = len & 0xFF;
        fcb[F_R0] = (len >> 8) & 0xFF;
        fcb[F_R0 + 1] = (len >> 16) & 0xFF;
        fcb[F_R0 + 2] = (len >> 24) & 0xFF;
    }
    put_token(fcb, h);
    return 0;
}

static int c_make(struct rq *q)
{
    uint8_t *fcb = q->fcb;
    char dir[PATH_MAX - 300], name[256], path[PATH_MAX];
    if (!drive_ok(q->drv) || cfg.drive_ro[q->drv] || has_wild(fcb + 1))
        return 0xFF;
    if (!name11_to_host(fcb + 1, name) || user_dir(q->drv, q->user, q->cwd, dir, sizeof(dir)))
        return 0xFF;
    char tmp[PATH_MAX];
    if (find_file(q->drv, q->user, q->cwd, fcb + 1, tmp, sizeof(tmp)) == 0) /* exists */
        return q->fn == 22 && (attr_get(tmp) & A_F1) ? c_open(q) : 0xFF;
    if (q->user)
        mkdir(dir, 0777);
    name_back(dir, name);
    snprintf(path, sizeof(path), "%s/%s", dir, name);
    int fd = open(path, O_RDWR | O_CREAT | O_EXCL | O_CLOEXEC, 0666);
    if (fd < 0) {
        logmsg(0, "%s: create failed: %s", path, strerror(errno));
        return 0xFF;
    }
    close(fd);
    uint8_t mode = q->fn == 45 ? share_mode(q->r[M_CH]) : open_mode(fcb, 1);
    struct handle *h = handle_new(q->lk, q->s, path, q->drv, q->user, mode, 1);
    if (!h)
        return 0xFF;
    for (int i = 1; i <= 11; i++)
        fcb[i] = (uint8_t)toupper(fcb[i] & 0x7F) | ((i >= 5 && i <= 8) ? (fcb[i] & 0x80) : 0);
    uint32_t ext = (uint32_t)(q->fn == 45 ? fcb[F_S2] : 0) * 32 + (fcb[F_EX] & 0x1F);
    uint8_t cr = fcb[F_CR];
    fcb[F_S1] = 0;
    fcb_set_pos(fcb, ext * 128, 0);
    fcb[F_CR] = cr;
    put_token(fcb, h);
    return 0;
}

static int c_close(struct rq *q)
{
    uint8_t *fcb = q->fcb;
    struct handle *h = token_handle(fcb);
    if (h) {
        if (!(fcb[5] & 0x80)) /* f5 = partial close: stay open */
            handle_close(h);
        return 0;
    }
    if (fcb[F_D0] == TOKEN0 && fcb[F_D0 + 1] == TOKEN1 &&
        (h = byname_handle(q->lk, q->s, q->drv, token_ino(fcb), fcb[F_D0 + 7])) != NULL) {
        if (!(fcb[5] & 0x80))
            handle_close(h);
        return 0;
    }
    char path[PATH_MAX];
    int guser;
    if (drive_ok(q->drv) && !has_wild(fcb + 1) && find_open(q->drv, q->user, q->cwd, fcb + 1, path, sizeof(path), &guser) == 0)
        return 0;
    guser = fcb[F_D0 + 6] & 0x1F;
    if (drive_ok(q->drv) && fcb[F_D0] == TOKEN0 && fcb[F_D0 + 1] == TOKEN1 &&
        (!token_in(fcb, q->drv, guser, q->cwd, path, sizeof(path)) || !token_in(fcb, q->drv, guser, "", path, sizeof(path))))
        return 0;
    return 0xFF;
}


static int c_delete(struct rq *q)
{
    uint8_t *fcb = q->fcb;
    if (!drive_ok(q->drv) || cfg.drive_ro[q->drv])
        return 0xFF;
    if (fcb[5] & 0x80)
        return 0; /* f5: XFCB-only delete, a no-op */
    char dir[PATH_MAX - 300];
    struct dname *v;
    int done = 0, n = user_dir(q->drv, q->user, q->cwd, dir, sizeof(dir)) ? -1 : dir_names(dir, 1, &v);
    for (int i = 0; i < n; i++) {
        char path[PATH_MAX];
        if (v[i].hidden || !(v[i].fits || cfg.drive_long[q->drv]) || !match11(fcb + 1, v[i].n11) || host_ro(&v[i].st))
            continue;
        snprintf(path, sizeof(path), "%s/%s", dir, v[i].name);
        if (attr_get(path) & A_F1)
            continue;
        if (open_by_other(path, q->lk->id, q->s->key)) {
            logmsg(1, "%s: in use, not deleted", path);
            continue;
        }
        close_own(path, q->lk->id, q->s->key);
        if (unlink(path) == 0) {
            done++;
            name_gone(dir, v[i].name);
            logmsg(2, "deleted %s", path);
        } else
            logmsg(0, "%s: delete failed: %s", path, strerror(errno));
    }
    if (n >= 0)
        dir_names_free(v, n);
    return done ? 0 : 0xFF;
}

static int c_rename(struct rq *q)
{
    uint8_t *fcb = q->fcb;
    char from[PATH_MAX], to[PATH_MAX], dir[PATH_MAX - 300], name[256], tmp[PATH_MAX];
    if (!drive_ok(q->drv) || cfg.drive_ro[q->drv] || has_wild(fcb + 1) || has_wild(fcb + 17))
        return 0xFF;
    if (find_file(q->drv, q->user, q->cwd, fcb + 1, from, sizeof(from)))
        return 0xFF;
    if (!name11_to_host(fcb + 17, name) || user_dir(q->drv, q->user, q->cwd, dir, sizeof(dir)))
        return 0xFF;
    struct stat st;
    if (stat(from, &st) || host_ro(&st))
        return 0xFF;
    const char *old = strrchr(from, '/') + 1;
    uint8_t n11[11];
    if (find_file(q->drv, q->user, q->cwd, fcb + 17, tmp, sizeof(tmp)) == 0) {
        if (strcmp(tmp, from))
            return 0xFF; /* new name exists */
        if (!host_to_11(old, n11))
            return 0; /* the short name that it has already */
    }
    name_back(dir, name);
    snprintf(to, sizeof(to), "%s/%s", dir, name);
    if (open_by_other(from, q->lk->id, q->s->key))
        return 0xFF;
    close_own(from, q->lk->id, q->s->key);
    if (rename(from, to)) {
        logmsg(0, "rename %s -> %s failed: %s", from, to, strerror(errno));
        return 0xFF;
    }
    name_gone(dir, old);
    unsigned a = attr_get(to);
    if (a & A_T3)
        attr_set(to, a & ~A_T3);
    return 0;
}

/* Sets the attributes (A_*), and t1 as the write permission.  A read-only
 * file takes no xattr, so it has to be writable in between. */
void set_read_only(const char *path, const struct stat *st, int ro, unsigned attr)
{
    mode_t m = st->st_mode & 07777;
    if (ro)
        m &= ~(mode_t)0222;
    else
        m |= S_IWUSR | ((m & S_IRGRP) ? S_IWGRP : 0);
    if ((m & S_IWUSR) && m != (st->st_mode & 07777))
        chmod(path, m);
    if (attr != attr_get(path) && attr_set(path, attr))
        logmsg(0, "%s: cannot store attributes: %s", path, strerror(errno));
    if (!(m & S_IWUSR) && m != (st->st_mode & 07777))
        chmod(path, m);
}

static int c_setattr(struct rq *q)
{
    uint8_t *fcb = q->fcb;
    char path[PATH_MAX];
    if (!drive_ok(q->drv) || cfg.drive_ro[q->drv] || has_wild(fcb + 1))
        return 0xFF;
    if (find_file(q->drv, q->user, q->cwd, fcb + 1, path, sizeof(path)))
        return 0xFF;
    if (open_by_other(path, q->lk->id, q->s->key))
        return 0xFF;
    close_own(path, q->lk->id, q->s->key);
    struct stat st;
    if (stat(path, &st))
        return 0xFF;
    mode_t m = st.st_mode & 07777;
    if (fcb[9] & 0x80)
        m &= ~(mode_t)0222;
    else
        m |= S_IWUSR | ((m & S_IRGRP) ? S_IWGRP : 0);
    /* a read-only file takes no xattr: make it writable first */
    if ((m & S_IWUSR) && m != (st.st_mode & 07777))
        chmod(path, m);
    if (attr_set(path, attrs_from_name(fcb + 1)))
        logmsg(0, "%s: cannot store attributes: %s", path, strerror(errno));
    /* before the mode change: a read-only file takes no xattr */
    if (fcb[6] & 0x80) { /* f6: set the last record byte count */
        uint8_t cnt = fcb[F_CR];
        off_t size = st.st_size;
        if (size == 0) {
            if (cnt ? setxattr(path, XATTR_LRBC, &cnt, 1, 0)
                    : (removexattr(path, XATTR_LRBC) && errno != ENODATA && errno != ENOTSUP))
                logmsg(0, "%s: cannot store the byte count: %s", path, strerror(errno));
        } else if (cnt > 0 && cnt < 128) {
            off_t full = ((size + 127) / 128) * 128;
            if (truncate(path, full - 128 + cnt))
                logmsg(0, "%s: truncate failed: %s", path, strerror(errno));
        }
    }
    if (!(m & S_IWUSR) && m != (st.st_mode & 07777))
        chmod(path, m);
    return 0;
}

static int c_filesize(struct rq *q)
{
    char path[PATH_MAX];
    int guser;
    if (!drive_ok(q->drv) || has_wild(q->fcb + 1))
        return 0xFF;
    if (find_open(q->drv, q->user, q->cwd, q->fcb + 1, path, sizeof(path), &guser))
        return 0xFF;
    struct stat st;
    if (stat(path, &st))
        return 0xFF;
    uint64_t r = ((uint64_t)st.st_size + 127) / 128;
    fcb_set_rr(q->fcb, r > MAXREC ? MAXREC : (uint32_t)r);
    return 0;
}

static int c_setrandom(struct rq *q)
{
    fcb_set_rr(q->fcb, fcb_seqpos(q->fcb));
    return 0;
}

static int c_readseq(struct rq *q)
{
    uint8_t *fcb = q->fcb;
    if (!drive_ok(q->drv))
        return 0xFF;
    if (fcb[F_CR] > 128)
        return 0x80;
    struct handle *h = fcb_handle(q->lk, q->s, fcb, q->drv, q->user, q->cwd);
    if (!h)
        return 0xFF;
    if (h->fifo)
        return fifo_read(h, q->rec, fcb[5] & 0x80);
    uint32_t nrec = handle_nrec(h, NULL);
    uint32_t rec = fcb_seqpos(fcb);
    if (rec >= nrec || rec >= MAXREC) {
        fcb_set_pos(fcb, rec, nrec);
        return 1;
    }
    if (rec_read(h, rec, q->rec))
        return 1;
    fcb_set_pos(fcb, rec + 1, nrec);
    return 0;
}

static int c_writeseq(struct rq *q)
{
    uint8_t *fcb = q->fcb;
    if (!drive_ok(q->drv))
        return 0xFF;
    if (fcb[F_CR] > 128)
        return 0x80;
    struct handle *h = fcb_handle(q->lk, q->s, fcb, q->drv, q->user, q->cwd);
    if (!h)
        return 0xFF;
    if (h->fifo)
        return fifo_write(h, q->rec, fcb[5] & 0x80);
    uint32_t rec = fcb_seqpos(fcb);
    if (rec >= MAXREC)
        return 1;
    int rc = rec_write(h, rec, q->rec);
    if (rc)
        return rc;
    fcb_set_pos(fcb, rec + 1, handle_nrec(h, NULL));
    return 0;
}

static int c_readrand(struct rq *q)
{
    uint8_t *fcb = q->fcb;
    if (!drive_ok(q->drv))
        return 0xFF;
    uint32_t rec = fcb_rr(fcb);
    if (rec >= MAXREC)
        return 6;
    struct handle *h = fcb_handle(q->lk, q->s, fcb, q->drv, q->user, q->cwd);
    if (!h)
        return 0xFF;
    uint32_t nrec = handle_nrec(h, NULL);
    if (rec >= nrec) {
        /* unwritten extent if the record's extent is past the last one */
        uint32_t lastext = nrec ? (nrec - 1) / 128 : 0;
        int r = (rec / 128 > lastext) ? 4 : 1;
        fcb_set_pos(fcb, rec, nrec);
        return r;
    }
    if (rec_read(h, rec, q->rec))
        return 1;
    fcb_set_pos(fcb, rec, nrec);
    return 0;
}

static int c_writerand(struct rq *q)
{
    uint8_t *fcb = q->fcb;
    if (!drive_ok(q->drv))
        return 0xFF;
    uint32_t rec = fcb_rr(fcb);
    if (rec >= MAXREC)
        return 6;
    struct handle *h = fcb_handle(q->lk, q->s, fcb, q->drv, q->user, q->cwd);
    if (!h)
        return 0xFF;
    int rc = rec_write(h, rec, q->rec);
    if (rc)
        return rc;
    if (h->fifo) /* perhaps the header */
        wake_pending = 1;
    fcb_set_pos(fcb, rec, handle_nrec(h, NULL));
    return 0;
}

static void lock_add(struct handle *h, uint64_t start, uint64_t len, int bytes)
{
    if (h->nlocks == h->caplocks) {
        h->caplocks = h->caplocks ? h->caplocks * 2 : 8;
        h->locks = realloc(h->locks, (size_t)h->caplocks * sizeof(*h->locks));
    }
    h->locks[h->nlocks++] = (struct lock){start, len, bytes};
}

/* C42 lock / C43 unlock: CH+1 records from the random record number. */
static int c_lock(struct rq *q, int unlock)
{
    uint8_t *fcb = q->fcb;
    struct handle *h = fcb_handle(q->lk, q->s, fcb, q->drv, q->user, q->cwd);
    if (!h)
        return 0xFF;
    if (!(h->mode & MODE_SHARED))
        return 0; /* only honoured for shared opens */
    uint32_t rec = fcb_rr(fcb);
    uint32_t count = (uint32_t)q->r[M_CH] + 1;
    if (rec == 0xFFFFFF) { /* all-inclusive lock */
        if (unlock) {
            if (h->all_lock)
                wake_pending = 1;
            h->all_lock = 0;
            return 0;
        }
        for (int i = 0; i < NHANDLES; i++) {
            struct handle *o = &handles[i];
            if (o->used && o != h && same_file(o, h) && !same_owner(o, h) && (o->all_lock || o->nlocks))
                return 8;
        }
        h->all_lock = 1;
        return 0;
    }
    if (rec >= MAXREC)
        return 6;
    if (!(fcb[F_COMPAT] & 0x08)) /* not "logical": position the file */
        fcb_set_pos(fcb, rec, handle_nrec(h, NULL));
    uint64_t a = rec, b = (uint64_t)rec + count;
    if (unlock) {
        for (int k = 0; k < h->nlocks;) {
            struct lock *l = &h->locks[k];
            uint64_t ls = l->start, le = l->start + l->len;
            if (l->bytes || le <= a || ls >= b) {
                k++;
                continue;
            }
            wake_pending = 1;
            if (ls < a && le > b) { /* split */
                l->len = a - ls;
                lock_add(h, b, le - b, 0);
                k++;
            } else if (ls < a) {
                l->len = a - ls;
                k++;
            } else if (le > b) {
                l->start = b;
                l->len = le - b;
                k++;
            } else
                h->locks[k] = h->locks[--h->nlocks];
        }
        return 0;
    }
    for (int i = 0; i < NHANDLES; i++) {
        struct handle *o = &handles[i];
        if (!o->used || o == h || !same_file(o, h) || same_owner(o, h))
            continue;
        if (o->all_lock)
            return 8;
        for (int k = 0; k < o->nlocks; k++)
            if (!o->locks[k].bytes && o->locks[k].start < b && o->locks[k].start + o->locks[k].len > a)
                return 8;
    }
    lock_add(h, a, count, 0);
    return 0;
}

/* T46 lock / T47 unlock region: byte offset and length at the DMA address. */
static int t_region(struct rq *q, int unlock)
{
    struct handle *h = fcb_handle(q->lk, q->s, q->fcb, q->drv, q->user, q->cwd);
    if (!h)
        return 0xFF;
    uint64_t off = q->rec[0] | q->rec[1] << 8 | q->rec[2] << 16 | (uint64_t)q->rec[3] << 24;
    uint64_t len = q->rec[4] | q->rec[5] << 8 | q->rec[6] << 16 | (uint64_t)q->rec[7] << 24;
    if (unlock) {
        for (int k = 0; k < h->nlocks; k++)
            if (h->locks[k].bytes && h->locks[k].start == off && h->locks[k].len == len) {
                h->locks[k] = h->locks[--h->nlocks];
                wake_pending = 1;
                return 0;
            }
        return 0xFF;
    }
    for (int i = 0; i < NHANDLES; i++) {
        struct handle *o = &handles[i];
        if (!o->used || o == h || !same_file(o, h) || same_owner(o, h))
            continue;
        for (int k = 0; k < o->nlocks; k++)
            if (o->locks[k].bytes && o->locks[k].start < off + len && o->locks[k].start + o->locks[k].len > off)
                return 0xFF;
    }
    lock_add(h, off, len, 1);
    return 0;
}

/* T48 set / T49 return the exact byte length (32 bits at the DMA address) */
static int t_length(struct rq *q, int set)
{
    struct handle *h = fcb_handle(q->lk, q->s, q->fcb, q->drv, q->user, q->cwd);
    if (!h)
        return 0xFF;
    if (set) {
        uint32_t len = q->rec[0] | q->rec[1] << 8 | q->rec[2] << 16 | (uint32_t)q->rec[3] << 24;
        if (!h->writable || ftruncate(h->fd, len))
            return 0xFF;
        clear_archive(h);
        return 0;
    }
    struct stat st;
    if (fstat(h->fd, &st))
        return 0xFF;
    uint32_t len = st.st_size > 0xFFFFFFFF ? 0xFFFFFFFF : (uint32_t)st.st_size;
    memset(q->rec, 0, 128);
    q->rec[0] = len & 0xFF;
    q->rec[1] = (len >> 8) & 0xFF;
    q->rec[2] = (len >> 16) & 0xFF;
    q->rec[3] = (len >> 24) & 0xFF;
    return 0;
}

/* Search for First: collect every matching directory entry now. */
static int c_search(struct rq *q, int first)
{
    struct session *s = q->s;
    uint8_t *fcb = q->fcb;
    if (first) {
        free(s->found);
        s->found = NULL;
        s->nfound = s->pos = 0;
        int all = fcb[F_DR] == '?';
        int drv = all ? fcb[F_RC] & 0x0F : q->drv;
        if (!drive_ok(drv))
            return 0xFF;
        struct fent *v = NULL;
        int n = 0, cap = 0;
        if (all) {
            for (int u = 0; u < 32; u++)
                list_user(drv, u, u == 0 ? q->cwd : "", &v, &n, &cap);
        } else
            list_user(drv, q->user, q->cwd, &v, &n, &cap);
        if (n)
            qsort(v, (size_t)n, sizeof(*v), fent_cmp);
        int total = 0;
        for (int i = 0; i < n; i++)
            total += file_entries(&v[i], NULL, NULL);
        struct dirent32 *ents = calloc((size_t)total + 2, sizeof(*ents));
        struct dirent32 *tmp = calloc(8193, sizeof(*tmp));
        uint16_t blk = 16; /* after the directory blocks */
        int k = 0;
        if (all) /* drive '?': entry 0 is the volume label */
            volume_label(drv, ents[k++].e);
        for (int i = 0; i < n; i++) {
            if (!all && !match11(fcb + 1, v[i].name))
                continue;
            int nx = file_entries(&v[i], NULL, NULL);
            struct dirent32 *e = nx <= 8192 ? tmp : calloc((size_t)nx, sizeof(*e));
            file_entries(&v[i], e, &blk);
            for (int x = 0; x < nx; x++) {
                if (!all) {
                    if (fcb[F_EX] != '?' && (e[x].e[F_EX] != (fcb[F_EX] & 0x1F)))
                        continue;
                    if (fcb[F_EX] != '?' && fcb[F_S2] != '?' && e[x].e[F_S2] != fcb[F_S2])
                        continue;
                }
                ents[k++] = e[x];
            }
            if (e != tmp)
                free(e);
        }
        free(tmp);
        free(v);
        s->found = ents;
        s->nfound = k;
    }
    if (s->pos >= s->nfound)
        return 0xFF;
    int idx = s->pos++;
    int slot = idx & 3;
    memset(q->rec, 0xE5, 128);
    memcpy(q->rec + slot * 32, s->found[idx].e, 32);
    return slot;
}

/* ---- T-functions --------------------------------------------------------- */

static void blocks_info(int drv, uint16_t *total, uint16_t *freeb)
{
    struct statvfs sv;
    uint64_t t = 65535, f = 65535;
    if (drive_ok(drv) && statvfs(cfg.drive[drv], &sv) == 0) {
        t = (uint64_t)sv.f_blocks * sv.f_frsize / 2048;
        f = (uint64_t)sv.f_bavail * sv.f_frsize / 2048;
    }
    if (t > 65535)
        t = 65535;
    if (t < 256) /* keep 16-bit block numbers, so EXM stays 0 */
        t = 256;
    if (f > t)
        f = t;
    if (f > 65534) /* DIR reads 0xFFFF free blocks as "DISK READ ONLY" */
        f = 65534;
    if (cfg.drive_ro[drv & 15])
        f = 0;
    *total = (uint16_t)t;
    *freeb = (uint16_t)f;
}

static void put_word(uint8_t *p, unsigned v)
{
    p[0] = v & 0xFF;
    p[1] = (v >> 8) & 0xFF;
}

/* FATDIR function 2 with DH = 1: free space and size of the drive in K, 32 bits
 * each. T19 can't say more than 128 MB. A size of 0 means "not available", as
 * in systems without this call. */
static void space_info(int drv, uint8_t *rec)
{
    struct statvfs sv;
    uint64_t t = 0, f = 0;
    if (statvfs(cfg.drive[drv], &sv) == 0) {
        t = (uint64_t)sv.f_blocks * sv.f_frsize / 1024;
        f = cfg.drive_ro[drv] ? 0 : (uint64_t)sv.f_bavail * sv.f_frsize / 1024;
    }
    if (t > 0xFFFFFFFF)
        t = 0xFFFFFFFF;
    if (f > t)
        f = t;
    put_word(rec + 0, f & 0xFFFF);
    put_word(rec + 2, (f >> 16) & 0xFFFF);
    put_word(rec + 4, t & 0xFFFF);
    put_word(rec + 6, (t >> 16) & 0xFFFF);
}

/* ---- FATDIR (T-function 41) native Linux directory support ---------------- */

#define FATDIR_BASE 1
#define MAX_DIRIDS 256

struct dirid_ent {
    int used;
    int drv;
    char rel[REL_MAX];
};

static struct dirid_ent dirids[MAX_DIRIDS];
static int dirid_rr = 1;

static uint16_t dirid_get(int drv, const char *rel)
{
    if (!rel || !rel[0])
        return 0;
    for (int i = 1; i < MAX_DIRIDS; i++)
        if (dirids[i].used && dirids[i].drv == drv && !strcmp(dirids[i].rel, rel))
            return (uint16_t)i;
    for (int i = 1; i < MAX_DIRIDS; i++) {
        if (!dirids[i].used) {
            dirids[i].used = 1;
            dirids[i].drv = drv;
            snprintf(dirids[i].rel, sizeof(dirids[i].rel), "%s", rel);
            return (uint16_t)i;
        }
    }
    int slot = dirid_rr++;
    if (dirid_rr >= MAX_DIRIDS)
        dirid_rr = 1;
    dirids[slot].used = 1;
    dirids[slot].drv = drv;
    snprintf(dirids[slot].rel, sizeof(dirids[slot].rel), "%s", rel);
    return (uint16_t)slot;
}

static const char *dirid_lookup(int drv, uint16_t id, const char *fallback)
{
    if (id == 0xFFFF)
        return fallback ? fallback : "";
    if (id == 0)
        return "";
    if (id < MAX_DIRIDS && dirids[id].used && dirids[id].drv == drv)
        return dirids[id].rel;
    return NULL;
}

void dos_time(time_t t, uint16_t *ftime, uint16_t *fdate)
{
    struct tm tm;
    localtime_r(&t, &tm);
    int yr = tm.tm_year - 80;
    if (yr < 0)
        yr = 0;
    if (yr > 127)
        yr = 127;
    *ftime = (uint16_t)((tm.tm_hour << 11) | (tm.tm_min << 5) | (tm.tm_sec >> 1));
    *fdate = (uint16_t)((yr << 9) | ((tm.tm_mon + 1) << 5) | tm.tm_mday);
}

static uint8_t fat_entry_attr(const char *path, const struct stat *st)
{
    uint8_t da = 0;
    if (host_ro(st))
        da |= 0x01;
    if (S_ISDIR(st->st_mode))
        return da | 0x10;
    unsigned a = attr_get(path);
    if (a & 0x04) /* f3 -> hidden */
        da |= 0x02;
    if (a & 0x08) /* f4 -> system */
        da |= 0x04;
    if (!(a & A_T3)) /* t3 clear -> archive */
        da |= 0x20;
    return da;
}

/* With SHORTS a calculated short name is found too */
static int fat_find_child(const char *dir, const char *want, int shorts, char *found, size_t flen)
{
    char full[PATH_MAX];
    struct stat st;
    snprintf(full, sizeof(full), "%s/%s", dir, want);
    if (stat(full, &st) == 0 && (S_ISREG(st.st_mode) || S_ISDIR(st.st_mode))) {
        snprintf(found, flen, "%s", want);
        return 0;
    }
    DIR *d = opendir(dir);
    if (!d)
        return -1;
    struct dirent *e;
    int rc = -1;
    while ((e = readdir(d))) {
        if (!strcmp(e->d_name, ".") || !strcmp(e->d_name, ".."))
            continue;
        if (strcasecmp(e->d_name, want))
            continue;
        snprintf(full, sizeof(full), "%s/%s", dir, e->d_name);
        if (stat(full, &st) == 0 && (S_ISREG(st.st_mode) || S_ISDIR(st.st_mode))) {
            snprintf(found, flen, "%s", e->d_name);
            rc = 0;
            break;
        }
    }
    closedir(d);
    uint8_t n11[11];
    if (rc && shorts && host_to_11(want, n11) && !dir_find_short(dir, n11, found)) {
        snprintf(full, sizeof(full), "%s/%s", dir, found);
        if (stat(full, &st) == 0 && (S_ISREG(st.st_mode) || S_ISDIR(st.st_mode)))
            rc = 0;
    }
    return rc;
}

static void fat_host_dir(int drv, const char *rel, char *out, size_t n)
{
    if (rel && rel[0])
        snprintf(out, n, "%s/%s", cfg.drive[drv], rel);
    else
        snprintf(out, n, "%s", cfg.drive[drv]);
}

/* Is rel, relative to the drive root, in the directory of user 1-31
 * (user_dir)?  Those files are reached with the user number, not with a path. */
int is_user_area(const char *rel)
{
    char *end;
    if (rel[0] < '1' || rel[0] > '9')
        return 0;
    long user = strtol(rel, &end, 10);
    return user <= 31 && (*end == 0 || *end == '/');
}

static int fat_resolve_dir(int drv, const char *cwd, const char *in, char *out_rel, size_t outsz)
{
    char rel[REL_MAX];
    const char *p = in;
    if (isalpha((unsigned char)p[0]) && p[1] == ':')
        p += 2;
    if (*p == '\\' || *p == '/') {
        rel[0] = 0;
        while (*p == '\\' || *p == '/')
            p++;
    } else {
        snprintf(rel, sizeof(rel), "%s", cwd ? cwd : "");
    }
    while (*p) {
        char comp[256];
        size_t k = 0;
        while (*p && *p != '\\' && *p != '/') {
            if (k + 1 == sizeof(comp))
                return -1;
            comp[k++] = *p++;
        }
        comp[k] = 0;
        while (*p == '\\' || *p == '/')
            p++;
        if (k == 0 || !strcmp(comp, "."))
            continue;
        if (!strcmp(comp, "..")) {
            char *sl = strrchr(rel, '/');
            if (sl)
                *sl = 0;
            else
                rel[0] = 0;
            continue;
        }
        char dir[PATH_MAX - 300], found[256], full[PATH_MAX];
        fat_host_dir(drv, rel, dir, sizeof(dir));
        if (fat_find_child(dir, comp, 1, found, sizeof(found))) /* GETCWD returns short names */
            return -1;
        snprintf(full, sizeof(full), "%s/%s", dir, found);
        struct stat st;
        if (stat(full, &st) || !S_ISDIR(st.st_mode))
            return -1;
        size_t rlen = strlen(rel);
        size_t flen = strlen(found);
        if (rlen + (rlen ? 1 : 0) + flen + 1 > sizeof(rel))
            return -1;
        if (rlen)
            strcat(rel, "/");
        strcat(rel, found);
    }
    snprintf(out_rel, outsz, "%s", rel);
    return 0;
}

static int fat_split_path(int drv, const char *cwd, const char *in, char *parent_rel, size_t psz, char *leaf, size_t lsz)
{
    const char *p = in;
    if (isalpha((unsigned char)p[0]) && p[1] == ':')
        p += 2;
    const char *last = NULL;
    for (const char *s = p; *s; s++)
        if (*s == '\\' || *s == '/')
            last = s;
    const char *lname;
    if (last) {
        char pfx[256];
        size_t plen = (size_t)(last - p);
        if (plen == 0)
            strcpy(pfx, "/");
        else {
            if (plen >= sizeof(pfx))
                return -1;
            memcpy(pfx, p, plen);
            pfx[plen] = 0;
        }
        if (fat_resolve_dir(drv, cwd, pfx, parent_rel, psz))
            return -1;
        lname = last + 1;
    } else {
        snprintf(parent_rel, psz, "%s", cwd ? cwd : "");
        lname = p;
    }
    if (!lname[0] || !strcmp(lname, ".") || !strcmp(lname, ".."))
        return -1;
    uint8_t n11[11];
    if (!host_to_11(lname, n11) || has_wild(n11))
        return -1;
    char norm[16];
    if (!name11_to_host(n11, norm))
        return -1;
    snprintf(leaf, lsz, "%s", norm);
    return 0;
}

/* As fat_split_path, for MKDIR, RMDIR and the move, which don't look at the
 * user number: 3 for a path into a user area (as CHDIR, it isn't there), 5
 * for the directory of a user area itself. */
static int fat_split_change(int drv, const char *cwd, const char *in, char *parent_rel, size_t psz, char *leaf,
                            size_t lsz)
{
    if (fat_split_path(drv, cwd, in, parent_rel, psz, leaf, lsz) || is_user_area(parent_rel))
        return 3;
    return !parent_rel[0] && is_user_area(leaf) ? 5 : 0;
}

struct fat_ent {
    uint8_t n11[11];
    uint8_t attr;
    uint16_t ftime;
    uint16_t fdate;
    uint32_t size;
};

static int fat_dofind(int drv, const char *cwd, uint8_t *rec)
{
    uint16_t start_idx = rec[0] | (rec[1] << 8);
    uint8_t sattr = rec[2];
    uint8_t pat[11];
    memcpy(pat, rec + 3, 11);
    uint16_t dir_id = rec[22] | (rec[23] << 8);
    const char *rel = dirid_lookup(drv, dir_id, cwd);
    if (!rel)
        return 0xFF;
    uint16_t out_id = dirid_get(drv, rel);

    if (sattr == 0x08) {
        if (start_idx > 0)
            return 0xFF;
        uint8_t vol[11];
        memset(vol, ' ', 11);
        memcpy(vol, "TDFSD", 5);
        vol[6] = (uint8_t)('A' + drv);
        if (!match11(pat, vol))
            return 0xFF;
        put_word(rec + 0, 1);
        memcpy(rec + 2, vol, 11);
        rec[13] = 0x08;
        memset(rec + 14, 0, 8);
        put_word(rec + 22, out_id);
        return 0;
    }

    char dir[PATH_MAX];
    fat_host_dir(drv, rel, dir, sizeof(dir));
    struct dname *names;
    int count = dir_names(dir, 0, &names);
    if (count < 0)
        return 0xFF;
    struct fat_ent *v = calloc((size_t)count + 2, sizeof(*v));
    if (!v) {
        dir_names_free(names, count);
        return 0xFF;
    }
    int n = 0;
    if (rel[0]) {
        /* Subdirectories expose "." and ".." entries first */
        struct stat st;
        uint16_t ft = 0, fd = 0x0021;
        if (stat(dir, &st) == 0)
            dos_time(st.st_mtime, &ft, &fd);
        for (; n < 2; n++) {
            memset(v[n].n11, ' ', 11);
            memset(v[n].n11, '.', (size_t)n + 1);
            v[n].attr = 0x10;
            v[n].ftime = ft;
            v[n].fdate = fd;
        }
    }
    for (int i = 0; i < count; i++) {
        const struct dname *x = &names[i];
        if (x->hidden || x->name[0] == '.' || !(x->fits || cfg.drive_long[drv]))
            continue; /* not .TPCDOT, .TPCDOTDOT and host dotfiles */
        char full[PATH_MAX + 260];
        snprintf(full, sizeof(full), "%s/%s", dir, x->name);
        struct fat_ent *fe = &v[n++];
        memcpy(fe->n11, x->n11, 11);
        fe->attr = fat_entry_attr(full, &x->st);
        dos_time(x->st.st_mtime, &fe->ftime, &fe->fdate);
        fe->size = S_ISDIR(x->st.st_mode) ? 0 : (x->st.st_size > 0xFFFFFFFF ? 0xFFFFFFFF : (uint32_t)x->st.st_size);
    }
    dir_names_free(names, count);

    int rc = 0xFF;
    for (int i = start_idx; i < n; i++) {
        if (((~sattr) & v[i].attr & 0x16) != 0)
            continue;
        if (!match11(pat, v[i].n11))
            continue;
        put_word(rec + 0, (unsigned)(i + 1));
        memcpy(rec + 2, v[i].n11, 11);
        rec[13] = v[i].attr;
        put_word(rec + 14, v[i].ftime);
        put_word(rec + 16, v[i].fdate);
        put_word(rec + 18, v[i].size & 0xFFFF);
        put_word(rec + 20, (v[i].size >> 16) & 0xFFFF);
        put_word(rec + 22, out_id);
        rc = 0;
        break;
    }
    free(v);
    return rc;
}

static int fat_doattr(struct rq *q, int drv, const char *cwd)
{
    uint8_t *rec = q->rec;
    char dir[PATH_MAX - 300], want[16], found[256], full[PATH_MAX];
    fat_host_dir(drv, cwd, dir, sizeof(dir));
    struct stat st;
    int is_dot = dots11(rec);
    if (is_dot) {
        if (!cwd[0])
            return 2;
        snprintf(full, sizeof(full), "%s/%s", dir, is_dot == 1 ? "." : "..");
        if (stat(full, &st))
            return 2;
    } else {
        if (!name11_to_host(rec, want))
            return 2;
        if (fat_find_child(dir, want, cfg.drive_long[drv], found, sizeof(found)))
            return 2;
        snprintf(full, sizeof(full), "%s/%s", dir, found);
        if (stat(full, &st))
            return 2;
    }
    if (q->r[M_DH] == 0) {
        uint16_t ft = 0, fd = 0x0021;
        dos_time(st.st_mtime, &ft, &fd);
        uint32_t sz = S_ISDIR(st.st_mode) ? 0 : (st.st_size > 0xFFFFFFFF ? 0xFFFFFFFF : (uint32_t)st.st_size);
        rec[13] = fat_entry_attr(full, &st);
        put_word(rec + 14, ft);
        put_word(rec + 16, fd);
        put_word(rec + 18, sz & 0xFFFF);
        put_word(rec + 20, (sz >> 16) & 0xFFFF);
        put_word(rec + 22, dirid_get(drv, cwd));
        return 0;
    }
    if (cfg.drive_ro[drv] || S_ISDIR(st.st_mode))
        return 5;
    uint8_t nattr = rec[11] & 0x27;
    unsigned a = attr_get(full);
    a &= ~(unsigned)(0x04 | 0x08 | A_T3);
    if (nattr & 0x02)
        a |= 0x04;
    if (nattr & 0x04)
        a |= 0x08;
    if (!(nattr & 0x20))
        a |= A_T3;
    set_read_only(full, &st, nattr & 0x01, a);
    return 0;
}

static int fat_domvrn(struct rq *q, int drv, const char *cwd)
{
    if (cfg.drive_ro[drv])
        return 5;
    char src_in[64], dst_in[64];
    memcpy(src_in, q->rec, 63);
    src_in[63] = 0;
    memcpy(dst_in, q->rec + 64, 63);
    dst_in[63] = 0;
    char sp_rel[REL_MAX], sleaf[32], dp_rel[REL_MAX], dleaf[256];
    int rc = fat_split_change(drv, cwd, src_in, sp_rel, sizeof(sp_rel), sleaf, sizeof(sleaf));
    if (rc)
        return rc;
    char sdir[PATH_MAX - 300], sfound[256], sfull[PATH_MAX];
    fat_host_dir(drv, sp_rel, sdir, sizeof(sdir));
    if (fat_find_child(sdir, sleaf, cfg.drive_long[drv], sfound, sizeof(sfound)))
        return 2;
    snprintf(sfull, sizeof(sfull), "%s/%s", sdir, sfound);
    rc = fat_split_change(drv, cwd, dst_in, dp_rel, sizeof(dp_rel), dleaf, sizeof(dleaf));
    if (rc)
        return rc;
    char ddir[PATH_MAX - 300], dfound[256], dfull[PATH_MAX];
    uint8_t n11[11];
    fat_host_dir(drv, dp_rel, ddir, sizeof(ddir));
    if (fat_find_child(ddir, dleaf, cfg.drive_long[drv], dfound, sizeof(dfound)) == 0) {
        char existing[PATH_MAX];
        snprintf(existing, sizeof(existing), "%s/%s", ddir, dfound);
        if (strcmp(existing, sfull) != 0)
            return 5;
        if (!host_to_11(dfound, n11))
            return 0; /* the short name that it has already */
    }
    name_back(ddir, dleaf);
    snprintf(dfull, sizeof(dfull), "%s/%s", ddir, dleaf);
    if (open_by_other(sfull, q->lk->id, q->s->key))
        return 5;
    close_own(sfull, q->lk->id, q->s->key);
    if (rename(sfull, dfull))
        return 5;
    path_moved(sfull, dfull);
    name_gone(sdir, sfound);
    return 0;
}

/* A directory as GETCWD returns it: \\LETTERS\\TH~71T37, with the short names of
 * long ones.  -1 if it is too long. */
int cwd_text(const char *rel, char sep, char out[CWD_MAX + 1])
{
    size_t k = 0;
    while (*rel) {
        char comp[256], name[16];
        uint8_t n11[11];
        size_t len = strcspn(rel, "/");
        snprintf(comp, sizeof(comp), "%.*s", (int)len, rel);
        rel += len + (rel[len] == '/');
        fcb_name(comp, n11);
        name11_to_host(n11, name);
        if (k + 1 + strlen(name) > CWD_MAX)
            return -1;
        out[k++] = sep;
        strcpy(out + k, name);
        k += strlen(name);
    }
    if (!k)
        out[k++] = sep;
    out[k] = 0;
    return 0;
}

static int t_userfn(struct rq *q)
{
    char text[CWD_MAX + 1];
    uint8_t *r = q->r;
    uint8_t bl = r[M_BL];
    if ((r[M_FCD] & (FCD_RQFCB | FCD_RPREC)) == (FCD_RQFCB | FCD_RPREC))
        r[M_FCD] |= FCD_RPFCB;
    if (bl == 0) {
        if (!memcmp(q->rec, "FATDIR  ", 8))
            return FATDIR_BASE;
        if (!memcmp(q->rec, "LONGNAME", 8))
            return LONGNAME_BASE;
        return 0;
    }
    int ln = bl >= LONGNAME_BASE && bl < LONGNAME_BASE + LONGNAME_COUNT;
    if (!ln && (bl < FATDIR_BASE || bl >= FATDIR_BASE + 8))
        return 0xFF;
    int sub = bl - FATDIR_BASE;
    int drv = ((r[M_CH] & 0xF0) == 0x10) ? (r[M_CH] & 0x0F) : (r[M_DL] & 0x0F);
    if (!drive_ok(drv))
        return 0xFF;
    uint16_t oid = r[M_OID] | (r[M_OID + 1] << 8);
    const char *cwd = cwd_get(q->lk->id, oid, r[M_OPR], drv);
    if (ln) {
        q->cwd = cwd;
        return ln_call(q, bl - LONGNAME_BASE, drv);
    }

    switch (sub) {
    case 0: { /* CHDIR; DH = 1: only for this process, the reply has DH = 2 */
        int own = r[M_DH] == 1;
        char path[128], new_rel[REL_MAX];
        memcpy(path, q->rec, 127);
        path[127] = 0;
        if (fat_resolve_dir(drv, cwd, path, new_rel, sizeof(new_rel)) || is_user_area(new_rel) ||
            cwd_text(new_rel, '/', text)) /* GETCWD can't cut it: programs go back there with CHDIR */
            return 0xFF;
        cwd_set(q->lk->id, oid, own ? r[M_OPR] : CWD_SHARED, drv, new_rel);
        if (own)
            r[M_DH] = 2;
        return 0;
    }
    case 1: { /* GETCWD */
        if (cwd_text(cwd, '\\', text))
            return 0xFF;
        memcpy(q->rec, text, strlen(text) + 1);
        return 0;
    }
    case 2: /* PROBE; DH = 1 also returns the free space and the size in K */
        if (r[M_DH] == 1)
            space_info(drv, q->rec);
        return 0;
    case 3: { /* MKDIR */
        if (cfg.drive_ro[drv])
            return 5;
        char path[128], p_rel[REL_MAX], leaf[32];
        memcpy(path, q->rec, 127);
        path[127] = 0;
        int rc = fat_split_change(drv, cwd, path, p_rel, sizeof(p_rel), leaf, sizeof(leaf));
        if (rc)
            return rc;
        char pdir[PATH_MAX - 300], found[256], full[PATH_MAX];
        fat_host_dir(drv, p_rel, pdir, sizeof(pdir));
        if (fat_find_child(pdir, leaf, cfg.drive_long[drv], found, sizeof(found)) == 0)
            return 5;
        snprintf(full, sizeof(full), "%s/%s", pdir, leaf);
        return mkdir(full, 0777) == 0 ? 0 : 5;
    }
    case 4: { /* RMDIR */
        if (cfg.drive_ro[drv])
            return 5;
        char path[128], p_rel[REL_MAX], leaf[32];
        memcpy(path, q->rec, 127);
        path[127] = 0;
        int rc = fat_split_change(drv, cwd, path, p_rel, sizeof(p_rel), leaf, sizeof(leaf));
        if (rc)
            return rc;
        char pdir[PATH_MAX - 300], found[256], full[PATH_MAX];
        fat_host_dir(drv, p_rel, pdir, sizeof(pdir));
        if (fat_find_child(pdir, leaf, cfg.drive_long[drv], found, sizeof(found)))
            return 3;
        snprintf(full, sizeof(full), "%s/%s", pdir, found);
        struct stat st;
        if (stat(full, &st) || !S_ISDIR(st.st_mode))
            return 3;
        return rmdir(full) == 0 ? 0 : 5;
    }
    case 5: /* DOFIND */
        return fat_dofind(drv, cwd, q->rec);
    case 6: /* DOATTR */
        return fat_doattr(q, drv, cwd);
    case 7: /* DOMVRN */
        return fat_domvrn(q, drv, cwd);
    default:
        return 0xFF;
    }
}

/* Returns AL; may set other registers in the reply. */
/* T30 queue a print file: BH queue, BL user (bit 7 delete after
 * printing), FCB S2/RC = address of the drive's owner (must be us). */
static int t_queue_file(struct rq *q)
{
    uint8_t *fcb = q->fcb;
    char path[PATH_MAX];
    int guser;
    if (q->r[M_BL] == 0xFF) /* validate only (PRINT Q=x): queue and drive */
        return drive_ok(q->drv) ? 0 : 0xFF;
    if ((fcb[F_S2] | fcb[F_S2 + 1] << 8) != cfg.node)
        return 0xFF; /* the file is on another processor */
    int user = q->r[M_BL] & 0x1F;
    if (!drive_ok(q->drv) || has_wild(fcb + 1) || find_open(q->drv, user, q->cwd, fcb + 1, path, sizeof(path), &guser))
        return 0xFF;
    if (prt_queue_file(q->r[M_BH], path))
        return 0xFF;
    if ((q->r[M_BL] & 0x80) && !cfg.drive_ro[q->drv] && !open_by_other(path, q->lk->id, q->s->key)) {
        close_own(path, q->lk->id, q->s->key);
        unlink(path);
    }
    return 0;
}

static int t_function(struct rq *q)
{
    uint8_t *r = q->r;
    int dl = r[M_DL];
    uint16_t total, freeb;
    switch (q->fn) {
    case 9: /* set date/time: the Linux clock is not changed */
        return 0;
    case 10: {
        time_t now = time(NULL);
        struct tm tm;
        localtime_r(&now, &tm);
        /* days since 31 Dec 1947 */
        struct tm base = {.tm_year = 47, .tm_mon = 11, .tm_mday = 31, .tm_hour = 12};
        struct tm day = {.tm_year = tm.tm_year, .tm_mon = tm.tm_mon, .tm_mday = tm.tm_mday, .tm_hour = 12};
        long days = (long)((timegm(&day) - timegm(&base)) / 86400);
        put_word(r + M_BL, (unsigned)days);
        r[M_DH] = (uint8_t)tm.tm_hour;
        r[M_DL] = (uint8_t)tm.tm_min;
        r[M_CH] = (uint8_t)tm.tm_sec;
        r[M_CL] = (uint8_t)(now_ms() / 20);
        return 0;
    }
    case 11: /* rebuild disk map */
    case 42: /* reorganize directory */
        return drive_ok(dl) ? 0 : 0xFF;
    case 19:
        r[M_CL] = 8; /* directory blocks */
        if (!drive_ok(dl)) {
            /* No such drive: 0xFF, as for a machine that is not there. CPMSUP and programs that don't look
             * at it count with the rest, so that is the smallest full disk */
            put_word(r + M_DL, 0);
            put_word(r + M_BL, 1);
            return 0xFF;
        }
        blocks_info(dl, &total, &freeb);
        put_word(r + M_DL, freeb);
        put_word(r + M_BL, total);
        return 4 | 0x80; /* 2K blocks, fixed disk */
    case 20:
        blocks_info(dl, &total, &freeb);
        put_word(r + M_CL, 0);
        put_word(r + M_DL, total / 8 ? total / 8 : 1); /* 16K tracks */
        put_word(r + M_BL, 32);                        /* 32 x 512-byte sectors */
        return 2;
    case 21:
        r[M_BL] = drive_ok(dl) ? 0xFF : 0;
        r[M_BH] = drive_ok(dl) && cfg.drive_ro[dl] ? 0xFF : 0;
        return r[M_DH] == 0xFF ? 0 : (drive_ok(dl) ? 0 : 0xFF);
    case 23: /* set buffer parameters */
        return 0;
    case 24:
        r[M_BH] = 8;
        r[M_BL] = 2;
        return 0;
    case 25: /* lock/unlock drive */
    case 26: /* flush/free buffers */
        return 0;
    case 29: /* de-spool mode */
        return prt_despool(r[M_CH], dl, r[M_DH], &r[M_BL], &r[M_BH]);
    case 30:
        return t_queue_file(q);
    case 32: /* network list out */
        return prt_list_out(q->lk->id, q->s->key, r[M_DH], dl, q->rec);
    case 41: /* user-defined function ("FATDIR  ") */
        return t_userfn(q);
    case 44:
        return c_open(q);
    case 45:
        return c_make(q);
    case 46:
        return t_region(q, 0);
    case 47:
        return t_region(q, 1);
    case 48:
        return t_length(q, 1);
    case 49:
        return t_length(q, 0);
    default:
        return -1; /* not served */
    }
}

/* ---- dispatch ------------------------------------------------------------- */

static void set_len(uint8_t *r)
{
    int n = 0x13;
    if (r[M_FCD] & FCD_RPFCB)
        n += 0x25;
    if (r[M_FCD] & FCD_RPREC)
        n += 0x80;
    r[M_LEN] = (uint8_t)n;
}

static void send_reply(struct link *lk, uint8_t *r, uint64_t now)
{
    set_len(r);
    uint8_t out[LK_MAXMSG];
    memcpy(out, r, r[M_LEN]);
    out[M_DID] = r[M_SID];
    out[M_DID + 1] = r[M_SID + 1];
    out[M_SID] = r[M_DID];
    out[M_SID + 1] = r[M_DID + 1];
    out[M_FCD] = r[M_FCD] | FCD_REPLY;
    link_send_msg(lk, out, out[M_LEN], now);
}

static int run_cfn(struct rq *q)
{
    switch (q->fn) {
    case 15:
        return c_open(q);
    case 16:
        return c_close(q);
    case 17:
        return c_search(q, 1);
    case 18:
        return c_search(q, 0);
    case 19:
        return c_delete(q);
    case 20:
        return c_readseq(q);
    case 21:
        return c_writeseq(q);
    case 22:
        return c_make(q);
    case 23:
        return c_rename(q);
    case 30:
        return c_setattr(q);
    case 33:
        return c_readrand(q);
    case 34:
    case 40:
        return c_writerand(q);
    case 35:
        return c_filesize(q);
    case 36:
        return c_setrandom(q);
    case 42:
        return c_lock(q, 0);
    case 43:
        return c_lock(q, 1);
    default:
        return -1;
    }
}

static void log_req(struct link *lk, const uint8_t *q, int tfn, int fn, int al, const char *extra)
{
    char what[32] = "";
    if (q[M_FCD] & FCD_RQFCB)
        fcb_text(q + M_FCB, what, sizeof(what));
    logmsg(1, "link %d: %c%d %s %s user %d -> %02X%s", lk->id, tfn ? 'T' : 'C', fn, fn_name(tfn, fn), what,
           q[M_USR] & 0x1F, al & 0xFF, extra ? extra : "");
}


static void fs_request1(struct link *lk, uint8_t *msg, int len, uint64_t now);

/* Retry the requests that wait, if a lock was released or a FIFO changed.
 * The main loop calls this too: a machine that goes away releases its locks
 * without a request. */
void fs_wake(uint64_t now)
{
    while (wake_pending && pending) {
        wake_pending = 0;
        struct pend *p = pending;
        pending = NULL;
        while (p) {
            struct pend *n = p->next;
            logmsg(2, "link %d: retrying a waiting request", p->lk->id);
            fs_request1(p->lk, p->msg, p->len, now);
            free(p);
            p = n;
        }
    }
    wake_pending = 0;
}

void fs_request(struct link *lk, uint8_t *msg, int len, uint64_t now)
{
    fs_request1(lk, msg, len, now);
    fs_wake(now);
}

static void fs_request1(struct link *lk, uint8_t *msg, int len, uint64_t now)
{
    uint8_t r[LK_MAXMSG];
    memset(r, 0, sizeof(r));
    memcpy(r, msg, (size_t)len);
    int tfn = (msg[M_USR] & 0x20) != 0;
    int fn = msg[M_CL];
    struct rq q = {.lk = lk, .r = r, .fcb = r + M_FCB, .cwd = "", .fn = fn, .user = msg[M_USR] & 0x1F, .drv = -1};
    q.rec = (r[M_FCD] & (FCD_RQFCB | FCD_RPFCB)) ? r + M_REC : r + M_FCB;
    if (r[M_FCD] & FCD_RQFCB) {
        int d = r[M_FCB];
        q.drv = d == '?' ? (r[M_FCB + F_RC] & 0x0F) : d - 1;
        if (q.drv >= 0 && q.drv < 16) {
            uint16_t oid = r[M_OID] | (r[M_OID + 1] << 8);
            q.cwd = cwd_get(lk->id, oid, r[M_OPR], q.drv);
        }
    }
    r[M_FCD] &= ~FCD_REPLY;

    /* T0: end of the session (pid 0xFF = the requester restarted) */
    if (tfn && fn == 0) {
        if (msg[M_PID] == 0xFF) {
            struct session *s = sessions, *n;
            for (; s; s = n) {
                n = s->next;
                if (s->link == lk->id)
                    session_free(s);
            }
        } else {
            struct session *s = session_get(lk, msg, 0);
            if (s)
                session_free(s);
        }
        r[M_AL] = 0;
        log_req(lk, msg, tfn, fn, 0, NULL);
        send_reply(lk, r, now);
        return;
    }

    /* A requester that waits sends nothing but the rest of a multi-record
     * write, which has to wait too.  Anything else means that it gave up. */
    uint8_t key[5] = {msg[M_OID], msg[M_OID + 1], msg[M_OPR], msg[M_LVL], 0};
    const struct pend *last = NULL;
    for (const struct pend *p = pending; p; p = p->next)
        if (pend_of(p, lk->id, key))
            last = p;
    if (last && !tfn && fn == 21 && last->msg[M_CL] == 21 && (last->msg[M_FCD] & FCD_CONT)) {
        pend_add(lk, msg, len);
        return;
    }
    if (last) {
        logmsg(1, "link %d: a waiting request was given up", lk->id);
        pend_drop(lk->id, key);
    }

    q.s = session_get(lk, msg, 1);
    if (!q.s) {
        r[M_AL] = 0xFF;
        send_reply(lk, r, now);
        return;
    }
    struct session *s = q.s;

    if (tfn) {
        if (fn == 15) { /* load file: stream every record, then a final reply */
            r[M_FCB + F_EX] = 0;
            q.fn = 15;
            q.load = 1;
            int al = c_open(&q);
            int nrec = 0;
            if (al == 0) {
                r[M_FCB + F_CR] = 0;
                q.fn = 20;
                while ((al = c_readseq(&q)) == 0) {
                    uint8_t save = r[M_FCD];
                    r[M_FCD] = save | FCD_CONT | FCD_RPREC | FCD_RPFCB;
                    send_reply(lk, r, now);
                    r[M_FCD] = save;
                    nrec++;
                }
                q.fn = 16;
                c_close(&q);
                al = al == 1 ? 0 : 0xFF;
            }
            r[M_AL] = (uint8_t)al;
            r[M_FCD] &= ~(FCD_RPREC | FCD_CONT);
            char extra[32];
            snprintf(extra, sizeof(extra), " (%d records)", nrec);
            log_req(lk, msg, tfn, fn, al, extra);
            send_reply(lk, r, now);
            return;
        }
        int al = t_function(&q);
        if (al < 0) {
            log_req(lk, msg, tfn, fn, 0xFF, " (not served)");
            r[M_AL] = 0xFF;
        } else {
            r[M_AL] = (uint8_t)al;
            log_req(lk, msg, tfn, fn, al, NULL);
        }
        send_reply(lk, r, now);
        return;
    }

    /* multi-record writes: continuation requests get no reply */
    if (fn == 21 || fn == 34 || fn == 40) {
        int cont = (msg[M_FCD] & FCD_CONT) != 0;
        if (s->wr_failed) {
            if (!cont) {
                s->wr_failed = 0;
                send_reply(lk, s->wr_reply, now);
            }
            return;
        }
        int al = run_cfn(&q);
        if (al == FIFO_WAIT) {
            log_req(lk, msg, tfn, fn, 2, " (waiting for room in the FIFO)");
            if (pend_add(lk, msg, len))
                return;
            al = 2;
        }
        r[M_AL] = (uint8_t)al;
        r[M_BL] = (uint8_t)al;
        r[M_BH] = 0;
        if (verbose >= 2 || al)
            log_req(lk, msg, tfn, fn, al, cont ? " (more)" : NULL);
        if (cont) {
            if (al) {
                s->wr_failed = 1;
                r[M_FCD] &= ~FCD_CONT;
                memcpy(s->wr_reply, r, sizeof(r));
            }
            return;
        }
        r[M_FCD] &= ~FCD_CONT;
        send_reply(lk, r, now);
        return;
    }

    /* multi-record reads: CH+1 records, all but the last as continuations */
    if (fn == 20 || fn == 33) {
        int count = msg[M_CH] + 1;
        uint8_t rr[3];
        memcpy(rr, r + M_FCB + F_R0, 3);
        int al = 0, done = 0;
        for (int i = 0; i < count; i++) {
            al = run_cfn(&q);
            if (al == FIFO_WAIT) { /* wait for the records still to come */
                uint8_t m[LK_MAXMSG];
                memcpy(m, msg, (size_t)len);
                memcpy(m + M_FCB, r + M_FCB, 37);
                memcpy(m + M_FCB + F_R0, rr, 3);
                m[M_CH] = (uint8_t)(count - 1 - i);
                log_req(lk, msg, tfn, fn, 1, " (waiting for a FIFO record)");
                if (pend_add(lk, m, len))
                    return;
                al = 1;
            }
            r[M_AL] = (uint8_t)al;
            r[M_BL] = (uint8_t)al;
            r[M_BH] = 0;
            if (al) {
                r[M_FCD] &= ~FCD_RPREC;
                break;
            }
            done++;
            if (i == count - 1)
                break;
            r[M_FCD] |= FCD_CONT;
            send_reply(lk, r, now);
            r[M_FCD] &= ~FCD_CONT;
            uint32_t x = fcb_rr(r + M_FCB) + 1;
            fcb_set_rr(r + M_FCB, x);
        }
        r[M_FCD] &= ~FCD_CONT;
        memcpy(r + M_FCB + F_R0, rr, 3);
        if (verbose >= 2 || al > 1 || (al == 1 && verbose)) {
            char extra[32];
            snprintf(extra, sizeof(extra), " (%d of %d records)", done, count);
            log_req(lk, msg, tfn, fn, al, extra);
        }
        send_reply(lk, r, now);
        return;
    }

    int al = run_cfn(&q);
    if (fn == 42 && al == 8 && (msg[M_FCB + F_COMPAT] & 0x40)) {
        if (pend_add(lk, msg, len)) { /* suspend: answer when the lock can be had */
            log_req(lk, msg, tfn, fn, al, " (waiting for the lock)");
            return;
        }
    }
    if (al < 0) {
        log_req(lk, msg, tfn, fn, 0xFF, " (not served)");
        al = 0xFF;
    } else
        log_req(lk, msg, tfn, fn, al, NULL);
    r[M_AL] = (uint8_t)al;
    r[M_BL] = (uint8_t)al;
    r[M_BH] = 0;
    if ((fn == 17 || fn == 18) && al == 0xFF)
        r[M_FCD] &= ~FCD_RPREC;
    send_reply(lk, r, now);
}
