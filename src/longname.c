/*
 * longname.c - files and directories by path, with long names: the module
 * LONGNAME for T-function 41.  docs/link-protocol.md describes the messages.
 *
 * Paths and names can be longer than a record.  A requester sends the first
 * parts of a path with PUT and the last one with the request itself, and
 * fetches the rest of a name with NAME.  Files that are open here have the
 * same token as those with an FCB, so C33 and C34 work with them too.
 */
#define _GNU_SOURCE
#include "fs.h"

#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <stdlib.h>
#include <string.h>
#include <sys/random.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

enum {
    LN_PUT,
    LN_OPEN,
    LN_DIROPEN,
    LN_NEXT,
    LN_DIRCLOSE,
    LN_STAT,
    LN_STATH,
    LN_NAME,
    LN_DELETE,
    LN_RENAME,
    LN_MKDIR,
    LN_RMDIR,
    LN_CHANGE,
    LN_CHDIR,
    LN_GETCWD,
    LN_READ,
    LN_WRITE,
    LN_SETLEN,
};

/* Answers in AL: 0, one of Linux's error numbers, or */
#define LN_END 1       /* NEXT: no more entries */
#define LN_TWO 76      /* the name fits two files (ENOTUNIQ) */
#define LN_AGAIN 0xFE  /* parts of the path are missing: start the request again */

#define PATH_LEN 1023
#define TEXT_MAX (2 * PATH_LEN + 1)
#define TAIL 112 /* bytes of the path in a request */
#define PART 124 /* in PUT */
#define HEAD 96  /* bytes of a name in an entry, and of a file in READ and WRITE */
#define DATA 32  /* where they are */
#define FILE_LEN 25 /* a file: its name, user and token */
#define DIR_USER 4  /* a listing: its number, the user and the inode */
#define DIR_INO 5

/* Flags of a request with a path */
#define O_MAKE 0x01
#define O_NEW 0x02     /* with O_MAKE: an error if it is there */
#define O_EMPTY 0x04   /* throw away what is in it */
#define O_NOGLOBAL 0x08 /* don't look for a global file in user 0 */

/* Attributes of an entry, as FAT has them, and two more */
#define E_RO 0x01
#define E_HIDDEN 0x02
#define E_GLOBAL 0x04
#define E_DIR 0x10
#define E_ARCHIVE 0x20
#define E_FIFO 0x40
#define E_F2 0x80 /* TurboDOS/PC: the entry of a sub-directory */

#define A_F2 0x02
#define A_F3 0x04

struct ln_dir {
    struct ln_dir *next;
    uint32_t id;
    int user;
    int root; /* where the directories of the user areas are */
    char *path;
    struct dname *v;
    int n;
};

struct ln_state {
    char text[TEXT_MAX + 1];
    int have; /* bytes of it that have come */
    char out[PATH_LEN + 1]; /* the last name or path that was sent */
    struct ln_dir *dirs;
};

#define MAX_DIRS 16

static unsigned get16(const uint8_t *p)
{
    return p[0] | (unsigned)p[1] << 8;
}

static uint64_t getn(const uint8_t *p, int n)
{
    uint64_t v = 0;
    while (n--)
        v = v << 8 | p[n];
    return v;
}

static void putn(uint8_t *p, uint64_t v, int n)
{
    for (; n > 0; n--, v >>= 8)
        *p++ = (uint8_t)v;
}

static void dir_free(struct ln_dir *d)
{
    dir_names_free(d->v, d->n);
    free(d->path);
    free(d);
}

void ln_session_end(struct session *s)
{
    if (!s->ln)
        return;
    while (s->ln->dirs) {
        struct ln_dir *d = s->ln->dirs;
        s->ln->dirs = d->next;
        dir_free(d);
    }
    free(s->ln);
    s->ln = NULL;
}

/* ---- paths ------------------------------------------------------------------ */

/* Where a path leads.  An error of its last name isn't one of the path: the
 * request can want to make that name. */
struct place {
    int drv, user;
    char rel[REL_MAX];  /* the directory it is in, from the root of the drive (user 0) */
    char dir[PATH_MAX - 300]; /* the same on the host */
    char name[256];     /* "" = that directory itself */
    char path[PATH_MAX];
    int found;
    int slash;          /* the path ends with a slash */
    struct stat st;
};

static int is_ours(const char *name)
{
    return !strcmp(name, ".") || !strcmp(name, "..") || !strcasecmp(name, HOST_DOT) || !strcasecmp(name, HOST_DOTDOT);
}

static int dir_stat(const char *dir, const char *name, struct stat *st)
{
    char path[PATH_MAX];
    snprintf(path, sizeof(path), "%s/%s", dir, name);
    if (is_ours(name) || stat(path, st) || (!S_ISREG(st->st_mode) && !S_ISDIR(st->st_mode)))
        return ENOENT;
    return 0;
}

/* NAME in DIR: as it is written, then without regard to capitals, then as a
 * short name.  Changes NAME to what it is on the host. */
static int lookup(const char *dir, char name[256], struct stat *st)
{
    if (!dir_stat(dir, name, st))
        return 0;
    DIR *d = opendir(dir);
    if (!d)
        return errno == ENOENT ? ENOENT : errno == EACCES ? EACCES : EIO;
    char found[256];
    int n = 0;
    struct dirent *e;
    while (n < 2 && (e = readdir(d)))
        if (name_same(name, e->d_name) && !dir_stat(dir, e->d_name, st)) {
            snprintf(found, sizeof(found), "%s", e->d_name);
            n++;
        }
    closedir(d);
    uint8_t n11[11];
    if (n == 2)
        return LN_TWO;
    if (!n && (!host_to_11(name, n11) || dir_find_short(dir, n11, found)))
        return ENOENT;
    if (dir_stat(dir, found, st))
        return ENOENT;
    strcpy(name, found);
    return 0;
}

/* A name of a path, without the dots and spaces at its end */
static int get_name(const char *p, size_t len, char name[256])
{
    while (len && (p[len - 1] == '.' || p[len - 1] == ' '))
        len--;
    if (len > 255)
        return ENAMETOOLONG;
    memcpy(name, p, len);
    name[len] = 0;
    return name_valid(name) && !is_ours(name) ? 0 : EINVAL;
}

static int place_path(struct place *pl)
{
    int n = pl->name[0] ? snprintf(pl->path, sizeof(pl->path), "%s/%s", pl->dir, pl->name)
                        : snprintf(pl->path, sizeof(pl->path), "%s", pl->dir);
    return n >= (int)sizeof(pl->path) ? ENAMETOOLONG : 0;
}

static int follow_path(struct rq *q, int drv, int user, const char *path, struct place *pl)
{
    memset(pl, 0, sizeof(*pl));
    pl->drv = drv;
    pl->user = user;
    size_t len = strlen(path);
    if (!len)
        return EINVAL;
    pl->slash = path[len - 1] == '/';
    if (path[0] != '/' && user == 0)
        snprintf(pl->rel, sizeof(pl->rel), "%s", q->cwd);
    user_dir(drv, user, pl->rel, pl->dir, sizeof(pl->dir));
    pl->st.st_mode = S_IFDIR;
    pl->found = 1;
    for (const char *p = path;;) {
        p += strspn(p, "/");
        if (!*p)
            break;
        size_t k = strcspn(p, "/");
        if (!pl->found)
            return ENOENT;
        if (!S_ISDIR(pl->st.st_mode))
            return ENOTDIR;
        int up = k == 2 && p[0] == '.' && p[1] == '.';
        if (up && pl->name[0]) {
            pl->name[0] = 0; /* back from the one just found */
        } else if (up) {
            char *sl = strrchr(pl->rel, '/');
            *(sl ? sl : pl->rel) = 0;
            user_dir(drv, user, pl->rel, pl->dir, sizeof(pl->dir));
        } else if (k != 1 || p[0] != '.') {
            if (pl->name[0]) { /* into the one just found */
                size_t n = strlen(pl->rel);
                if (user)
                    return ENOENT; /* no directories in the areas of users 1-31 */
                if (n + 1 + strlen(pl->name) >= sizeof(pl->rel))
                    return ENAMETOOLONG;
                sprintf(pl->rel + n, "%s%s", n ? "/" : "", pl->name);
                pl->name[0] = 0;
                if (is_user_area(pl->rel))
                    return EACCES;
                user_dir(drv, user, pl->rel, pl->dir, sizeof(pl->dir));
            }
            int rc = get_name(p, k, pl->name);
            if (!rc)
                rc = lookup(pl->dir, pl->name, &pl->st);
            if (rc == ENOENT)
                pl->found = 0;
            else if (rc)
                return rc;
        }
        if (!pl->name[0])
            pl->st.st_mode = S_IFDIR;
        p += k;
    }
    if (user && pl->found && pl->name[0] && S_ISDIR(pl->st.st_mode))
        pl->found = 0;
    if (pl->found && pl->slash && !S_ISDIR(pl->st.st_mode))
        return ENOTDIR;
    return place_path(pl);
}

/* As follow_path, for files that are there: a global one of user 0 too */
static int follow_to_read(struct rq *q, int drv, int user, const char *path, int global, struct place *pl)
{
    int rc = follow_path(q, drv, user, path, pl);
    if (rc || pl->found)
        return rc;
    if (!user || !global)
        return ENOENT;
    char name[256];
    snprintf(name, sizeof(name), "%s", pl->name);
    struct place root;
    memset(&root, 0, sizeof(root));
    root.drv = drv;
    user_dir(drv, 0, "", root.dir, sizeof(root.dir));
    if ((rc = lookup(root.dir, name, &root.st)))
        return rc;
    strcpy(root.name, name);
    if ((rc = place_path(&root)))
        return rc;
    if (!S_ISREG(root.st.st_mode) || !(attr_get(root.path) & A_T2))
        return ENOENT;
    root.found = 1;
    *pl = root;
    return 0;
}

/* The directory a path leads to */
static int to_dir(struct place *pl, char rel[REL_MAX])
{
    if (!pl->found)
        return ENOENT;
    if (!S_ISDIR(pl->st.st_mode))
        return ENOTDIR;
    if (snprintf(rel, REL_MAX, "%s%s%s", pl->rel, pl->rel[0] && pl->name[0] ? "/" : "", pl->name) >= REL_MAX)
        return ENAMETOOLONG;
    return !pl->user && is_user_area(rel) ? EACCES : 0;
}

/* The path itself is the directory of a user area, which only tdfsd makes */
static int is_area(const struct place *pl)
{
    return !pl->user && !pl->rel[0] && is_user_area(pl->name);
}

/* ---- entries ----------------------------------------------------------------- */

/* The first bytes of a name.  The requester fetches the others with NAME. */
static void put_name(struct rq *q, const char *name)
{
    char *out = q->s->ln->out;
    snprintf(out, sizeof(q->s->ln->out), "%s", name);
    size_t len = strlen(out);
    putn(q->rec + 26, len, 2);
    memcpy(q->rec + DATA, out, len < HEAD ? len : HEAD);
}

static unsigned entry_attr(const char *path, const char *name, const struct stat *st)
{
    unsigned a = attr_get(path), e = 0;
    if (S_ISDIR(st->st_mode))
        return E_DIR | (host_ro(st) ? E_RO : 0) | (name[0] == '.' ? E_HIDDEN : 0);
    if (host_ro(st))
        e |= E_RO;
    if (a & A_F3 || name[0] == '.')
        e |= E_HIDDEN;
    if (a & A_T2)
        e |= E_GLOBAL;
    if (!(a & A_T3))
        e |= E_ARCHIVE;
    if (a & A_F1)
        e |= E_FIFO;
    if (a & A_F2)
        e |= E_F2;
    return e;
}

/* N11: the short name, NULL if old programs can't reach the file */
static void put_entry(struct rq *q, const char *path, const char *name, const uint8_t *n11, const struct stat *st)
{
    uint16_t time, date;
    char own[16];
    dos_time(st->st_mtime, &time, &date);
    memset(q->rec, 0, 128);
    putn(q->rec, S_ISDIR(st->st_mode) ? 0 : (uint64_t)st->st_size, 8);
    q->rec[8] = (uint8_t)entry_attr(path, name, st);
    putn(q->rec + 10, date, 2);
    putn(q->rec + 12, time, 2);
    memset(q->rec + 14, ' ', 11);
    if (n11)
        memcpy(q->rec + 14, n11, 11);
    if (n11 && !name_valid(name)) { /* no path can have this name */
        name11_to_host(n11, own);
        name = own;
    }
    put_name(q, name);
}

/* The short name of NAME in DIR, if there is one */
static const uint8_t *short_in(const char *dir, const char *name, uint8_t n11[11])
{
    char other[256], want[16];
    struct stat st;
    if (!fcb_name(name, n11))
        return name[0] != '.' && !dir_find_short(dir, n11, other) ? n11 : NULL;
    /* one of several that differ in capitals: programs with FCBs get the first */
    name11_to_host(n11, want);
    if (!strcmp(name, want))
        return n11;
    if (!dir_stat(dir, want, &st))
        return NULL;
    return n11;
}

static int ln_stat(struct rq *q, struct place *pl)
{
    uint8_t n11[11];
    if (is_area(pl) && S_ISDIR(pl->st.st_mode))
        return ENOENT;
    if (!pl->name[0]) { /* a root directory, or a path that ends with . or .. */
        memset(q->rec, 0, 128);
        q->rec[8] = E_DIR;
        memset(q->rec + 14, ' ', 11);
        return 0;
    }
    put_entry(q, pl->path, pl->name, short_in(pl->dir, pl->name, n11), &pl->st);
    return 0;
}

/* ---- directories --------------------------------------------------------------- */

static int by_name(const void *a, const void *b)
{
    const struct dname *x = a, *y = b;
    int c = strcasecmp(x->name, y->name);
    return c ? c : strcmp(x->name, y->name);
}

static int is_dir(const char *path, uint64_t ino)
{
    struct stat st;
    return !stat(path, &st) && S_ISDIR(st.st_mode) && (uint64_t)st.st_ino == ino;
}

/* A list of the directory PATH as it is now.  NEXT looks up the rest. */
static int list_dir(struct ln_state *ln, int drv, const char *path, int user, uint32_t id)
{
    struct stat st;
    int count = 0;
    for (struct ln_dir *d = ln->dirs; d; d = d->next)
        count++;
    if (count >= MAX_DIRS)
        return EMFILE;
    struct ln_dir *d = calloc(1, sizeof(*d));
    if (!d || !(d->path = strdup(path))) {
        free(d);
        return ENOMEM;
    }
    d->n = dir_names(d->path, 0, &d->v);
    if (d->n < 0 && user && errno == ENOENT)
        d->n = 0; /* a user without files */
    if (d->n < 0) {
        int rc = errno == EACCES ? EACCES : EIO;
        d->n = 0;
        dir_free(d);
        return rc;
    }
    if (d->n)
        qsort(d->v, (size_t)d->n, sizeof(*d->v), by_name);
    d->id = id;
    d->user = user;
    d->root = !user && !stat(path, &st) && is_dir(cfg.drive[drv], (uint64_t)st.st_ino);
    d->next = ln->dirs;
    ln->dirs = d;
    return 0;
}

/* The reply is what NEXT and DIRCLOSE send back.  A new tdfsd finds the
 * directory again by it. */
static int ln_diropen(struct rq *q, struct place *pl)
{
    static uint32_t id;
    char rel[REL_MAX];
    int rc = to_dir(pl, rel);
    if (rc)
        return rc;
    if (!id && getrandom(&id, sizeof(id), GRND_NONBLOCK) < 0)
        id = (uint32_t)time(NULL); /* not one of before a restart */
    if (!++id)
        id = 1;
    if ((rc = list_dir(q->s->ln, pl->drv, pl->path, pl->user, id)))
        return rc;
    struct stat st;
    memset(q->rec, 0, 128);
    putn(q->rec, id, 4);
    q->rec[DIR_USER] = (uint8_t)pl->user;
    if (!stat(pl->path, &st))
        putn(q->rec + DIR_INO, (uint64_t)st.st_ino, 8);
    return 0;
}

/* Look for it in the directory PATH and under it, in at most *LEFT directories */
static int find_dir(char *path, size_t n, uint64_t ino, int depth, int *left)
{
    if (is_dir(path, ino))
        return 0;
    DIR *d = depth > 16 || --*left < 0 ? NULL : opendir(path);
    if (!d)
        return -1;
    size_t len = strlen(path);
    struct dirent *e;
    int rc = -1;
    while (rc && *left > 0 && (e = readdir(d))) {
        struct stat st;
        if (!strcmp(e->d_name, ".") || !strcmp(e->d_name, "..") || (e->d_type != DT_DIR && e->d_type != DT_UNKNOWN) ||
            snprintf(path + len, n - len, "/%s", e->d_name) >= (int)(n - len))
            continue;
        if (!lstat(path, &st) && S_ISDIR(st.st_mode))
            rc = find_dir(path, n, ino, depth + 1, left);
    }
    closedir(d);
    if (rc)
        path[len] = 0;
    return rc;
}

/* After a restart of tdfsd: the same list again.  It is sorted by name, so
 * NEXT goes on where it was. */
static int dir_again(struct rq *q, int drv)
{
    char path[PATH_MAX];
    int user = q->rec[DIR_USER], left = 10000;
    uint64_t ino = getn(q->rec + DIR_INO, 8);
    if (!getn(q->rec, 4) || user > 31 || user_dir(drv, user, q->cwd, path, sizeof(path)))
        return EIO;
    if (user ? ino && !is_dir(path, ino) : !is_dir(path, ino)) {
        if (user)
            return EIO;
        snprintf(path, sizeof(path), "%s", cfg.drive[drv]);
        if (find_dir(path, sizeof(path), ino, 0, &left))
            return EIO;
    }
    return list_dir(q->s->ln, drv, path, user, (uint32_t)getn(q->rec, 4));
}

static struct ln_dir **dir_of(struct rq *q)
{
    struct ln_dir **d = &q->s->ln->dirs;
    while (*d && (*d)->id != getn(q->rec, 4))
        d = &(*d)->next;
    return d;
}

static int ln_next(struct rq *q, int drv)
{
    struct ln_dir *d = *dir_of(q);
    uint64_t i = getn(q->rec + 28, 4);
    if (!d) {
        int rc = dir_again(q, drv);
        if (rc)
            return rc;
        d = q->s->ln->dirs;
    }
    for (; i < (uint64_t)d->n; i++) {
        const struct dname *x = &d->v[i];
        struct stat st;
        char path[PATH_MAX];
        if (dir_stat(d->path, x->name, &st) || (S_ISDIR(st.st_mode) && (d->user || (d->root && is_user_area(x->name)))))
            continue;
        uint8_t n11[11];
        const uint8_t *n = x->hidden ? NULL : x->n11;
        if (!n && !name_valid(x->name)) { /* only its short name can say which one */
            if (x->hidden == NAME_CLASH)
                continue;
            memcpy(n11, x->n11, 11);
            n = n11;
        }
        snprintf(path, sizeof(path), "%s/%s", d->path, x->name);
        put_entry(q, path, x->name, n, &st);
        putn(q->rec + 28, i + 1, 4);
        return 0;
    }
    return LN_END;
}

/* ---- files ------------------------------------------------------------------------ */

/* The requester sends this back to say which file it means. */
static void put_file(struct rq *q, struct handle *h)
{
    uint8_t fcb[37] = {0};
    fcb_name(strrchr(h->path, '/') + 1, fcb + 1);
    put_token(fcb, h);
    memcpy(q->rec, fcb + 1, 11);
    q->rec[11] = (uint8_t)h->user;
    memcpy(q->rec + 12, fcb + F_D0, 13);
}

static struct handle *get_file(struct rq *q, int drv)
{
    uint8_t fcb[37] = {0};
    memcpy(fcb + 1, q->rec, 11);
    memcpy(fcb + F_D0, q->rec + 12, 13);
    if (fcb[F_D0] != TOKEN0 || fcb[F_D0 + 1] != TOKEN1)
        return NULL;
    struct handle *h = fcb_handle(q->lk, q->s, fcb, drv, q->rec[11] & 0x1F, q->cwd);
    if (!h)
        return NULL;
    if ((uint32_t)h->ino != (uint32_t)getn(q->rec + 20, 4)) { /* opened again by its name, and it is another file */
        handle_close(h);
        return NULL;
    }
    h->bypath = 1;
    return h;
}

/* Another owner has locked a record from START on */
static int locked_from(struct handle *h, uint64_t start, uint64_t end)
{
    if (start >= end)
        return 0;
    for (uint64_t rec = start / 128; rec <= (end - 1) / 128 && rec < MAXREC; rec++)
        if (write_blocked(h, (uint32_t)rec))
            return 1;
    return 0;
}

static int set_length(struct handle *h, uint64_t len)
{
    struct stat st;
    if (fstat(h->fd, &st))
        return EIO;
    if (len < (uint64_t)st.st_size && locked_from(h, len, (uint64_t)st.st_size))
        return EBUSY;
    if (ftruncate(h->fd, (off_t)len))
        return errno == EFBIG || errno == EINVAL ? EFBIG : errno == ENOSPC || errno == EDQUOT ? ENOSPC : EIO;
    clear_archive(h);
    return 0;
}

static int ln_open(struct rq *q, int user, const char *path, uint8_t sharing, unsigned flags, struct place *pl)
{
    uint8_t mode = share_mode(sharing);
    int drv = pl->drv, rc, made = 0;
    if (((mode & ACC_W) || flags & O_MAKE) && cfg.drive_ro[drv])
        return EROFS;
    if (flags & O_EMPTY && !(mode & ACC_W))
        return EINVAL;
    rc = follow_path(q, drv, user, path, pl);
    if (rc)
        return rc;
    if (!pl->found && flags & O_MAKE) {
        if (pl->slash)
            return EISDIR;
        if (is_area(pl))
            return EACCES;
        if (user)
            mkdir(pl->dir, 0777);
        int fd = open(pl->path, O_RDWR | O_CREAT | O_EXCL | O_CLOEXEC, 0666);
        if (fd < 0)
            return errno == EACCES || errno == ENOSPC || errno == EROFS || errno == ENAMETOOLONG ? errno : EIO;
        close(fd);
        made = 1;
    } else {
        if (pl->found && flags & O_NEW)
            return EEXIST;
        if (!pl->found && (rc = follow_to_read(q, drv, user, path, !(flags & O_NOGLOBAL), pl)))
            return rc;
        if (S_ISDIR(pl->st.st_mode))
            return EISDIR;
        if (attr_get(pl->path) & A_F1)
            return EACCES; /* its records are for C20 and C21 */
        if (mode & ACC_W && (host_ro(&pl->st) || pl->user != user))
            return EACCES;
    }
    struct handle *h = handle_new(q->lk, q->s, pl->path, drv, pl->user, mode, 1);
    if (!h) {
        rc = errno;
        if (made)
            unlink(pl->path);
        return rc == EBUSY ? EBUSY : rc == ENFILE || rc == EMFILE ? EMFILE : rc == EACCES ? EACCES : EIO;
    }
    h->bypath = 1;
    if (mode & ACC_W && !h->writable) {
        handle_close(h);
        return EACCES;
    }
    if (flags & O_EMPTY && (rc = set_length(h, 0))) {
        handle_close(h);
        return rc;
    }
    struct stat st;
    if (fstat(h->fd, &st)) {
        handle_close(h);
        return EIO;
    }
    logmsg(2, "opened %s", pl->path);
    memset(q->rec, 0, 128);
    put_file(q, h);
    q->rec[FILE_LEN] = (uint8_t)entry_attr(pl->path, pl->name, &st);
    putn(q->rec + DATA, (uint64_t)st.st_size, 8);
    return 0;
}

static int ln_read(struct rq *q, struct handle *h)
{
    unsigned len = q->rec[FILE_LEN];
    if (!(h->acc & ACC_R))
        return EBADF;
    ssize_t n = pread(h->fd, q->rec + DATA, len < HEAD ? len : HEAD, (off_t)getn(q->rec + 26, 6));
    if (n < 0)
        return errno == EINVAL ? EINVAL : EIO;
    memset(q->rec + DATA + n, 0, (size_t)(HEAD - n));
    put_file(q, h);
    q->rec[FILE_LEN] = (uint8_t)n;
    return 0;
}

static int ln_write(struct rq *q, struct handle *h, int only_length)
{
    unsigned len = q->rec[FILE_LEN];
    uint64_t at = getn(q->rec + 26, 6);
    if (!(h->acc & ACC_W))
        return EBADF;
    if (!h->writable)
        return cfg.drive_ro[h->drv] ? EROFS : EACCES;
    if (only_length) {
        int rc = set_length(h, at);
        if (!rc)
            put_file(q, h);
        return rc;
    }
    if (len > HEAD)
        return EINVAL;
    if (locked_from(h, at, at + len))
        return EBUSY;
    for (unsigned done = 0; done < len;) {
        ssize_t n = pwrite(h->fd, q->rec + DATA + done, len - done, (off_t)(at + done));
        if (n <= 0) {
            logmsg(0, "%s: write failed: %s", h->path, strerror(errno));
            return errno == EFBIG || errno == EINVAL ? EFBIG : errno == ENOSPC || errno == EDQUOT ? ENOSPC : EIO;
        }
        done += (unsigned)n;
    }
    clear_archive(h);
    put_file(q, h);
    return 0;
}

/* ---- names ------------------------------------------------------------------------- */

/* To change or remove what PL leads to */
static int may_change(struct rq *q, struct place *pl)
{
    if (!pl->found)
        return ENOENT;
    if (!pl->name[0])
        return EINVAL;
    if (is_area(pl))
        return EACCES;
    return S_ISREG(pl->st.st_mode) && open_by_other(pl->path, q->lk->id, q->s->key) ? EBUSY : 0;
}

/* What Linux says about a name, in the numbers that programs know */
static int host_error(const char *what, const char *path)
{
    int e = errno;
    logmsg(1, "%s: %s failed: %s", path, what, strerror(e));
    switch (e) {
    case ENOENT:
    case EACCES:
    case EBUSY:
    case EEXIST:
    case ENOTDIR:
    case EISDIR:
    case EINVAL:
    case ENOSPC:
    case EROFS:
    case ENAMETOOLONG:
    case ENOTEMPTY:
        return e;
    case EPERM:
        return EACCES;
    case EDQUOT:
        return ENOSPC;
    default:
        return EIO;
    }
}

static int ln_delete(struct rq *q, struct place *pl)
{
    if (pl->found && S_ISDIR(pl->st.st_mode))
        return EISDIR;
    int rc = may_change(q, pl);
    if (rc)
        return rc;
    if (host_ro(&pl->st) || attr_get(pl->path) & A_F1)
        return EACCES;
    if (open_by_path(pl->path))
        return EBUSY;
    close_own(pl->path, q->lk->id, q->s->key);
    if (unlink(pl->path))
        return host_error("delete", pl->path);
    if (cfg.drive_long[pl->drv])
        name_gone(pl->dir, pl->name);
    logmsg(2, "deleted %s", pl->path);
    return 0;
}

static int ln_rename(struct rq *q, struct place *from, int user, const char *new)
{
    struct place to;
    int rc = may_change(q, from), is_dir = S_ISDIR(from->st.st_mode);
    if (!rc)
        rc = follow_path(q, from->drv, user, new, &to);
    if (rc)
        return rc;
    if (!to.name[0])
        return to.found ? EEXIST : EINVAL;
    if (to.found && strcmp(to.path, from->path))
        return EEXIST;
    if (is_area(&to) || (is_dir && user))
        return EACCES;
    if (to.slash && !is_dir)
        return ENOTDIR;
    if (to.found) { /* the same file: the new name can have other capitals */
        const char *end = new + strlen(new);
        while (end[-1] == '/')
            end--;
        const char *start = end;
        while (start > new && start[-1] != '/')
            start--;
        if ((rc = get_name(start, (size_t)(end - start), to.name)))
            return rc;
        uint8_t n11[11], own[11];
        if (!fcb_name(from->name, own) && host_to_11(to.name, n11) && !memcmp(own, n11, 11))
            return 0; /* the short name that it has already */
        if ((rc = place_path(&to)))
            return rc;
    }
    if (user)
        mkdir(to.dir, 0777);
    if (rename(from->path, to.path))
        return host_error("rename", from->path);
    path_moved(from->path, to.path);
    if (cfg.drive_long[from->drv] && strcmp(from->path, to.path))
        name_gone(from->dir, from->name);
    return 0;
}

/* REC from 6 on: which ones, attributes, date and time of the last change,
 * date of the last access */
static int ln_change(struct rq *q, struct place *pl, const uint8_t *c)
{
    int rc = may_change(q, pl);
    if (rc)
        return rc;
    if (c[0] & 1 && S_ISREG(pl->st.st_mode)) {
        unsigned a = attr_get(pl->path) & ~(unsigned)(A_F3 | A_T2 | A_T3 | A_F1 | A_F2);
        a |= (c[1] & E_HIDDEN ? A_F3 : 0) | (c[1] & E_GLOBAL ? A_T2 : 0) | (c[1] & E_ARCHIVE ? 0 : A_T3) |
             (c[1] & E_FIFO ? A_F1 : 0) | (c[1] & E_F2 ? A_F2 : 0);
        set_read_only(pl->path, &pl->st, c[1] & E_RO, a);
        fifo_changed();
    }
    struct timespec ts[2] = {{.tv_nsec = UTIME_OMIT}, {.tv_nsec = UTIME_OMIT}};
    unsigned date[2] = {c[0] & 8 ? get16(c + 6) : 0, c[0] & 2 ? get16(c + 2) : 0}, time = get16(c + 4);
    for (int i = 0; i < 2; i++) {
        if (!date[i])
            continue;
        struct tm tm = {.tm_year = (int)(date[i] >> 9) + 80, .tm_mon = (int)(date[i] >> 5 & 15) - 1,
                        .tm_mday = (int)(date[i] & 31), .tm_isdst = -1};
        if (i == 1) {
            tm.tm_hour = (int)(time >> 11);
            tm.tm_min = (int)(time >> 5 & 63);
            tm.tm_sec = (int)(time & 31) * 2;
        }
        ts[i].tv_sec = mktime(&tm);
        ts[i].tv_nsec = 0;
    }
    if ((date[0] || date[1]) && utimensat(AT_FDCWD, pl->path, ts, 0))
        return host_error("date", pl->path);
    return 0;
}

static int ln_mkdir(struct place *pl)
{
    if (pl->user)
        return EACCES;
    if (pl->found)
        return pl->name[0] ? EEXIST : EINVAL;
    if (is_area(pl))
        return EACCES;
    return mkdir(pl->path, 0777) ? host_error("mkdir", pl->path) : 0;
}

static int ln_rmdir(struct rq *q, struct place *pl)
{
    if (pl->found && !S_ISDIR(pl->st.st_mode))
        return ENOTDIR;
    int rc = may_change(q, pl);
    if (rc)
        return rc;
    if (host_ro(&pl->st))
        return EACCES;
    return rmdir(pl->path) ? host_error("rmdir", pl->path) : 0;
}

static int ln_chdir(struct rq *q, struct place *pl)
{
    char rel[REL_MAX], text[CWD_MAX + 1];
    int rc = to_dir(pl, rel);
    if (rc)
        return rc;
    if (cwd_text(rel, '/', text))
        return ENAMETOOLONG; /* FATDIR has to be able to return it */
    cwd_set(q->lk->id, (uint16_t)get16(q->r + M_OID), q->r[M_OPR], pl->drv, rel);
    memset(q->rec, 0, 128);
    put_name(q, text);
    return 0;
}

/* ---- requests ------------------------------------------------------------------------ */

static int ln_put(struct rq *q)
{
    struct ln_state *ln = q->s->ln;
    unsigned at = get16(q->rec), len = q->rec[2];
    if (len > PART || at + len > TEXT_MAX)
        return ENAMETOOLONG;
    if ((int)at > ln->have)
        return LN_AGAIN;
    memcpy(ln->text + at, q->rec + 4, len);
    ln->have = (int)(at + len);
    return 0;
}

/* The path of a request, from the parts that came before and its own */
static int get_text(struct rq *q, unsigned *len)
{
    struct ln_state *ln = q->s->ln;
    *len = get16(q->rec);
    unsigned tail = *len < TAIL ? *len : TAIL;
    int before = (int)(*len - tail), have = ln->have;
    ln->have = 0;
    if (*len > TEXT_MAX)
        return ENAMETOOLONG;
    if (before && before != have)
        return LN_AGAIN;
    memcpy(ln->text + before, q->rec + 16, tail);
    ln->text[*len] = 0;
    return 0;
}

static int path_request(struct rq *q, int fn, int drv)
{
    static struct place pl; /* one request at a time */
    unsigned len;
    uint8_t rec[16];
    int rc = get_text(q, &len);
    if (rc)
        return rc;
    memcpy(rec, q->rec, sizeof(rec));
    const char *text = q->s->ln->text, *new = text + strlen(text) + 1;
    int user = rec[2], two = fn == LN_RENAME;
    if (user > 31 || (two && rec[3] > 31) || (two ? new > text + len : strlen(text) != len))
        return EINVAL;
    if (strlen(text) > PATH_LEN || (two && strlen(new) > PATH_LEN))
        return ENAMETOOLONG;
    if (fn == LN_OPEN) {
        pl.drv = drv;
        return ln_open(q, user, text, rec[4], rec[5], &pl);
    }
    if (fn == LN_STAT)
        rc = follow_to_read(q, drv, user, text, !(rec[5] & O_NOGLOBAL), &pl);
    else if (cfg.drive_ro[drv] && fn != LN_DIROPEN && fn != LN_CHDIR)
        rc = EROFS;
    else
        rc = follow_path(q, drv, user, text, &pl);
    if (rc)
        return rc;
    switch (fn) {
    case LN_DIROPEN:
        return ln_diropen(q, &pl);
    case LN_STAT:
        return ln_stat(q, &pl);
    case LN_DELETE:
        return ln_delete(q, &pl);
    case LN_RENAME:
        return ln_rename(q, &pl, rec[3], new);
    case LN_MKDIR:
        return ln_mkdir(&pl);
    case LN_RMDIR:
        return ln_rmdir(q, &pl);
    case LN_CHANGE:
        return ln_change(q, &pl, rec + 6);
    default:
        return user ? EACCES : ln_chdir(q, &pl);
    }
}

static int file_request(struct rq *q, int fn, int drv)
{
    struct handle *h = get_file(q, drv);
    if (!h)
        return EBADF;
    if (fn == LN_READ)
        return ln_read(q, h);
    if (fn != LN_STATH)
        return ln_write(q, h, fn == LN_SETLEN);
    struct stat st;
    char dir[PATH_MAX];
    uint8_t n11[11];
    if (fstat(h->fd, &st))
        return EIO;
    snprintf(dir, sizeof(dir), "%s", h->path);
    char *name = strrchr(dir, '/');
    *name++ = 0;
    put_entry(q, h->path, name, short_in(dir, name, n11), &st);
    return 0;
}

/* Function FN of the module on drive DRV.  Returns AL. */
int ln_call(struct rq *q, int fn, int drv)
{
    if (!q->s->ln && !(q->s->ln = calloc(1, sizeof(*q->s->ln))))
        return ENOMEM;
    struct ln_state *ln = q->s->ln;
    struct ln_dir **d;
    char path[REL_MAX + 1];
    unsigned at;
    switch (fn) {
    case LN_PUT:
        return ln_put(q);
    case LN_NEXT:
        return ln_next(q, drv);
    case LN_DIRCLOSE:
        d = dir_of(q);
        if (*d) {
            struct ln_dir *old = *d;
            *d = old->next;
            dir_free(old);
        }
        return 0;
    case LN_NAME:
        at = get16(q->rec);
        memset(q->rec, 0, 128);
        if (at < strlen(ln->out))
            strncpy((char *)q->rec, ln->out + at, 128);
        return 0;
    case LN_GETCWD:
        snprintf(path, sizeof(path), "/%s", q->cwd);
        if (strlen(path) > PATH_LEN)
            return ENAMETOOLONG;
        memset(q->rec, 0, 128);
        put_name(q, path);
        return 0;
    case LN_STATH:
    case LN_READ:
    case LN_WRITE:
    case LN_SETLEN:
        return file_request(q, fn, drv);
    default:
        return path_request(q, fn, drv);
    }
}
