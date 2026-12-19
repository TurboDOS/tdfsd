/*
 * prt.c - printers and print queues served to TurboDOS.
 *
 * A slave prints in one of two ways (LSTMGR/SPOOLR):
 *   direct mode to a remote printer: the characters come in T32 (Network
 *     List Out) messages, DL = count (1-128) in the record area, DL = 0
 *     flush, DL = 0xFF end of print job;
 *   spool mode (the default, LCLTBL PRTMOD = 1): the slave writes a file
 *     -PRINTq.nnn on its spool drive (a tdfsd drive here) and queues it with
 *     T30, often with "delete after printing" set.  PRINT.CMD uses T30 too.
 *
 * Every finished job becomes a file in the spool directory,
 *   <spooldir>/<printer letter>-YYYYMMDD-HHMMSS-<n>.prn
 * written as .part and renamed when complete.  If the config names a
 * command for that printer ("printer A = lpr -P office") the job is piped
 * into it and removed when the command exits 0.
 *
 * Queues follow DSPOOL: each printer serves one queue (T29, here printer X
 * serves queue X at start; TurboDOS's own default is queue A for all).  A
 * job queued with T30 goes to the first printer serving its queue; if no
 * printer serves it (all off line) the job is held in <spooldir>/held and
 * released when T29 assigns a printer to that queue.  The de-spool mode
 * (0 print, 1 suspend, 2 begin over, 3 terminate) is kept for T29 but has
 * nothing to act on: a job is handed to Linux as soon as it is queued.
 */
#include "tdfsd.h"

#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

struct job {
    struct job *next;
    int link;
    uint8_t key[5];
    int printer;
    FILE *f;
    long bytes;
    char part[PATH_MAX];
};

static struct job *jobs;
static int job_seq;
static uint8_t despool_queue[16]; /* T29: queue+1 each printer serves, 0 = off line */
static uint8_t despool_mode[16];  /* T29: 0 print, 1 suspend, 2 begin over, 3 terminate */
static int prt_ready;

static void prt_init(void)
{
    if (prt_ready)
        return;
    prt_ready = 1;
    for (int i = 0; i < 16; i++)
        despool_queue[i] = (uint8_t)(i + 1);
    if (!cfg.spooldir[0])
        snprintf(cfg.spooldir, sizeof(cfg.spooldir), "%.1000s/spool", cfg.sysdir);
    mkdir(cfg.spooldir, 0777);
    char held[PATH_MAX];
    snprintf(held, sizeof(held), "%.1000s/held", cfg.spooldir);
    mkdir(held, 0777);
    signal(SIGCHLD, SIG_IGN); /* print commands are not waited for */
}

static FILE *job_open(int printer, char *part, size_t n, int held)
{
    prt_init();
    for (int tries = 0; tries < 100; tries++) {
        time_t t = time(NULL);
        struct tm tm;
        localtime_r(&t, &tm);
        snprintf(part, n, "%s%s/%c-%04d%02d%02d-%02d%02d%02d-%d.prn.part", cfg.spooldir, held ? "/held" : "", 'A' + printer,
                 tm.tm_year + 1900, tm.tm_mon + 1, tm.tm_mday, tm.tm_hour, tm.tm_min, tm.tm_sec, ++job_seq);
        int fd = open(part, O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0644);
        if (fd >= 0)
            return fdopen(fd, "wb");
        if (errno != EEXIST)
            break;
    }
    logmsg(0, "%s: cannot create print job: %s", cfg.spooldir, strerror(errno));
    return NULL;
}

/* Finish a job file: rename .part -> .prn and run the printer command. */
static void job_done(int printer, char *part, long bytes, int held)
{
    char done[PATH_MAX];
    size_t l = strlen(part);
    snprintf(done, sizeof(done), "%.*s", (int)(l - 5), part); /* drop ".part" */
    if (rename(part, done)) {
        logmsg(0, "%s: %s", part, strerror(errno));
        return;
    }
    if (held) {
        logmsg(1, "queue %c: no printer on line, job held as %s (%ld bytes)", 'A' + printer, done, bytes);
        return;
    }
    logmsg(1, "printer %c: job %s (%ld bytes)", 'A' + printer, done, bytes);
    const char *cmd = cfg.printer_cmd[printer];
    if (!cmd[0])
        return;
    pid_t pid = fork();
    if (pid < 0) {
        logmsg(0, "printer %c: fork: %s", 'A' + printer, strerror(errno));
        return;
    }
    if (pid == 0) {
        signal(SIGCHLD, SIG_DFL);
        int fd = open(done, O_RDONLY);
        if (fd < 0)
            _exit(127);
        dup2(fd, 0);
        close(fd);
        setenv("TDFS_JOB", done, 1);
        char sh[2200];
        snprintf(sh, sizeof(sh), "(%s) && rm -f \"$TDFS_JOB\"", cmd);
        execl("/bin/sh", "sh", "-c", sh, (char *)NULL);
        _exit(127);
    }
}

static struct job **job_find(int link, const uint8_t *key, int printer)
{
    struct job **pp = &jobs;
    for (; *pp; pp = &(*pp)->next)
        if ((*pp)->link == link && !memcmp((*pp)->key, key, 5) && (printer < 0 || (*pp)->printer == printer))
            break;
    return pp;
}

static void job_end(struct job **pp)
{
    struct job *j = *pp;
    *pp = j->next;
    fclose(j->f);
    job_done(j->printer, j->part, j->bytes, 0);
    free(j);
}

/* T32 Network List Out: DH printer, DL count / 0 flush / 0xFF end of job */
int prt_list_out(int link, const uint8_t *key, int printer, int dl, const uint8_t *data)
{
    printer &= 15;
    struct job **pp = job_find(link, key, printer);
    if (dl == 0xFF) {
        if (*pp)
            job_end(pp);
        return 0;
    }
    if (!*pp) {
        if (dl == 0)
            return 0;
        struct job *j = calloc(1, sizeof(*j));
        if (!j)
            return 0xFF;
        j->f = job_open(printer, j->part, sizeof(j->part), 0);
        if (!j->f) {
            free(j);
            return 0xFF;
        }
        j->link = link;
        memcpy(j->key, key, 5);
        j->printer = printer;
        *pp = j;
    }
    struct job *j = *pp;
    if (dl > 128)
        dl = 128;
    if (dl && fwrite(data, 1, (size_t)dl, j->f) != (size_t)dl)
        return 0xFF;
    j->bytes += dl;
    if (dl == 0)
        fflush(j->f);
    return 0;
}

/* End every open job of a process (T0) or of a link (key NULL). */
void prt_session_end(int link, const uint8_t *key)
{
    for (struct job **pp = &jobs; *pp;) {
        if ((*pp)->link == link && (!key || !memcmp((*pp)->key, key, 5)))
            job_end(pp);
        else
            pp = &(*pp)->next;
    }
}

/* The first printer serving QUEUE (0-15), -1 if none is on line */
static int queue_printer(int queue)
{
    for (int p = 0; p < 16; p++)
        if (despool_queue[p] == queue + 1)
            return p;
    return -1;
}

/* Send the jobs held for QUEUE to PRINTER (rename into the spool dir). */
static void release_held(int queue, int printer)
{
    char dir[PATH_MAX];
    snprintf(dir, sizeof(dir), "%.1000s/held", cfg.spooldir);
    DIR *d = opendir(dir);
    if (!d)
        return;
    struct dirent *e;
    while ((e = readdir(d))) {
        size_t l = strlen(e->d_name);
        if (e->d_name[0] != 'A' + queue || e->d_name[1] != '-' || l < 5 || strcmp(e->d_name + l - 4, ".prn"))
            continue;
        char from[PATH_MAX], part[PATH_MAX];
        snprintf(from, sizeof(from), "%.1000s/%.255s", dir, e->d_name);
        snprintf(part, sizeof(part), "%.1000s/%c%s.part", cfg.spooldir, 'A' + printer, e->d_name + 1);
        struct stat st;
        if (stat(from, &st) == 0 && rename(from, part) == 0)
            job_done(printer, part, (long)st.st_size, 0);
    }
    closedir(d);
}

/* T30: print the host file PATH on queue QUEUE.  The last record ends at
 * its first ^Z (CP/M text) and loses trailing NULs (SPOOLR pads with 0). */
int prt_queue_file(int queue, const char *path)
{
    prt_init();
    queue &= 15;
    FILE *in = fopen(path, "rb");
    if (!in)
        return 0xFF;
    size_t cap = 65536, len = 0, n;
    uint8_t *buf = malloc(cap);
    while (buf && (n = fread(buf + len, 1, cap - len, in)) > 0) {
        len += n;
        if (len == cap) {
            uint8_t *nb = realloc(buf, cap *= 2);
            if (!nb) {
                free(buf);
                buf = NULL;
            } else
                buf = nb;
        }
    }
    fclose(in);
    if (!buf)
        return 0xFF;
    size_t tail = len ? (len - 1) / 128 * 128 : 0;
    for (size_t i = tail; i < len; i++)
        if (buf[i] == 0x1A) {
            len = i;
            break;
        }
    while (len > tail && buf[len - 1] == 0)
        len--;
    int printer = queue_printer(queue), held = printer < 0;
    if (held)
        printer = queue; /* held jobs are named by their queue */
    char part[PATH_MAX];
    FILE *out = job_open(printer, part, sizeof(part), held);
    int bad = !out || fwrite(buf, 1, len, out) != len;
    free(buf);
    if (out && fclose(out))
        bad = 1;
    if (bad) {
        if (out)
            unlink(part);
        return 0xFF;
    }
    job_done(printer, part, (long)len, held);
    return 0;
}

/* T29 Get/Set De-Spool Mode (DSPOOL SRDFCN): CH printer, DL mode 0-3 or
 * 0xFF unchanged, DH queue 1-16, 0 off line or 0xFF unchanged.  DX = 0xFFFF
 * only reads: BL = mode, BH = queue.  Returns -1 for a get (fill *bl, *bh). */
int prt_despool(int printer, int dl, int dh, uint8_t *bl, uint8_t *bh)
{
    prt_init();
    printer &= 15;
    if (dl == 0xFF && dh == 0xFF) {
        *bl = despool_mode[printer];
        *bh = despool_queue[printer];
        return 0;
    }
    if (dl != 0xFF)
        despool_mode[printer] = (uint8_t)(dl & 3);
    if (dh != 0xFF) {
        if (dh)
            dh = ((dh - 1) & 15) + 1;
        despool_queue[printer] = (uint8_t)dh;
        if (dh)
            release_held(dh - 1, printer);
    }
    return 0;
}
