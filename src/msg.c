/*
 * msg.c - TurboDOS network message handling.
 *
 * Phase 1: decode and log every request, answer the slave download
 * exchange, and give every file-system request a "not found / failed" reply
 * so the requester never hangs.  The function handlers come in phase 2.
 */
#include "tdfsd.h"

#include <ctype.h>
#include <dirent.h>
#include <string.h>
#include <strings.h>

static const char *cfn_names[] = {
    [0] = "system reset", [1] = "console input", [2] = "console output", [9] = "print string",
    [13] = "reset disks", [14] = "select disk", [15] = "open file", [16] = "close file",
    [17] = "search first", [18] = "search next", [19] = "delete file", [20] = "read sequential",
    [21] = "write sequential", [22] = "make file", [23] = "rename file", [26] = "set DMA",
    [30] = "set attributes", [32] = "user number", [33] = "read random", [34] = "write random",
    [35] = "file size", [36] = "set random record", [40] = "write random zero fill",
    [42] = "lock record", [43] = "unlock record", [44] = "multi-sector count",
};

static const char *tfn_names[] = {
    [0] = "reset OS / log off", [9] = "set date/time", [10] = "get date/time",
    [11] = "rebuild disk map", [15] = "load file", [19] = "allocation info",
    [20] = "physical disk info", [21] = "drive status", [23] = "set buffer params",
    [24] = "get buffer params", [25] = "lock/unlock drive", [26] = "flush/free buffers",
    [29] = "de-spool mode", [30] = "queue print file", [32] = "network list out",
    [33] = "remote console", [41] = "user function", [42] = "reorganize directory",
    [44] = "open shared", [45] = "make shared", [46] = "lock region", [47] = "unlock region",
    [48] = "get file length", [49] = "set file length",
};

const char *fn_name(int tfn, int fn)
{
    const char *s = NULL;
    if (tfn) {
        if (fn >= 0 && fn < (int)(sizeof(tfn_names) / sizeof(tfn_names[0])))
            s = tfn_names[fn];
    } else if (fn >= 0 && fn < (int)(sizeof(cfn_names) / sizeof(cfn_names[0])))
        s = cfn_names[fn];
    return s ? s : "?";
}

/* "A:NAME.TYP" from the FCB in a request, for the log. */
static void fcb_text(const uint8_t *fcb, char *out, size_t n)
{
    char name[16];
    int k = 0;
    for (int i = 1; i <= 11; i++) {
        if (i == 9)
            name[k++] = '.';
        char c = fcb[i] & 0x7F;
        name[k++] = (c >= 0x20 && c < 0x7F) ? c : '?';
    }
    name[k] = 0;
    char d = fcb[0] == '?' ? '?' : (fcb[0] == 0 ? '@' : (char)('A' + ((fcb[0] - 1) & 0x0F)));
    snprintf(out, n, "%c:%s", d, name);
}

static void reply_header(uint8_t *r, const uint8_t *q)
{
    memcpy(r, q, M_HDRLEN);
    r[M_DID] = q[M_SID];
    r[M_DID + 1] = q[M_SID + 1];
    r[M_SID] = q[M_DID];
    r[M_SID + 1] = q[M_DID + 1];
    r[M_FCD] = FCD_REPLY;
}

void msg_link_reset(struct link *lk, const char *why)
{
    if (lk->dl) {
        fclose(lk->dl);
        lk->dl = NULL;
        logmsg(1, "link %d: download abandoned (%s)", lk->id, why);
    }
    logmsg(1, "link %d: sessions dropped (%s)", lk->id, why);
}

static FILE *open_sysfile(char suffix, char *path, size_t pathlen)
{
    char want[16];
    snprintf(want, sizeof(want), "OSSLAVE%c.SYS", toupper((unsigned char)suffix));
    DIR *d = opendir(cfg.sysdir);
    if (!d)
        return NULL;
    struct dirent *e;
    FILE *f = NULL;
    while ((e = readdir(d))) {
        if (strcasecmp(e->d_name, want) == 0) {
            snprintf(path, pathlen, "%s/%s", cfg.sysdir, e->d_name);
            f = fopen(path, "rb");
            break;
        }
    }
    closedir(d);
    return f;
}

static void download(struct link *lk, uint8_t *q, uint64_t now)
{
    uint8_t r[M_HDRLEN + 128];
    uint8_t suffix = q[M_HDRLEN];

    reply_header(r, q);
    if (suffix < 0x20) {
        r[M_LEN] = 12;
        r[M_HDRLEN] = (uint8_t)cfg.suffix;
        logmsg(1, "link %d: download suffix query (%u) -> '%c'", lk->id, suffix, cfg.suffix);
        link_send_msg(lk, r, 12, now);
        return;
    }
    if (lk->dl && lk->dl_suffix != (char)suffix) {
        fclose(lk->dl);
        lk->dl = NULL;
    }
    if (!lk->dl) {
        char path[1300];
        lk->dl = open_sysfile((char)suffix, path, sizeof(path));
        if (!lk->dl) {
            logmsg(0, "link %d: download of OSSLAVE%c.SYS failed: not found in %s", lk->id, suffix,
                   cfg.sysdir);
            r[M_LEN] = 12;
            r[M_HDRLEN] = cfg.sysdrive;
            link_send_msg(lk, r, 12, now);
            return;
        }
        lk->dl_suffix = (char)suffix;
        lk->dl_records = 0;
        logmsg(1, "link %d: download of %s started", lk->id, path);
    }
    memset(r + M_HDRLEN, 0, 128);
    size_t got = fread(r + M_HDRLEN, 1, 128, lk->dl);
    if (got == 0) {
        logmsg(1, "link %d: download of OSSLAVE%c.SYS complete, %u records, system drive %c:",
               lk->id, lk->dl_suffix, lk->dl_records, 'A' + cfg.sysdrive);
        fclose(lk->dl);
        lk->dl = NULL;
        r[M_LEN] = 12;
        r[M_HDRLEN] = cfg.sysdrive;
        link_send_msg(lk, r, 12, now);
        return;
    }
    lk->dl_records++;
    r[M_LEN] = M_HDRLEN + 128;
    link_send_msg(lk, r, M_HDRLEN + 128, now);
}

void msg_receive(struct link *lk, uint8_t *q, int len, uint64_t now)
{
    if (q[M_FCD] & FCD_REPLY) {
        logmsg(1, "link %d: unexpected reply message ignored", lk->id);
        return;
    }
    if (len == 12) {
        download(lk, q, now);
        return;
    }
    if (len < M_USR + 1) {
        logmsg(0, "link %d: short request (%d bytes) ignored", lk->id, len);
        return;
    }

    int tfn = (q[M_USR] & 0x20) != 0;
    int fn = q[M_CL];
    int user = q[M_USR] & 0x1F;
    char what[32] = "";
    if (q[M_FCD] & FCD_RQFCB && len >= M_FCB + 36)
        fcb_text(q + M_FCB, what, sizeof(what));

    uint8_t r[LK_MAXMSG];
    reply_header(r, q);
    memcpy(r + M_AL, q + M_AL, M_USR + 1 - M_AL);
    int al = 0xFF;
    if (tfn && fn == 0)
        al = 0; /* log off: nothing to clean up yet */
    r[M_AL] = (uint8_t)al;
    if (!tfn) {
        r[M_BL] = (uint8_t)al;
        r[M_BH] = 0;
    }
    r[M_LEN] = M_USR + 1;

    logmsg(1, "link %d: %c%d %s %s user %d (pid %u, from %04X) -> %02X%s", lk->id, tfn ? 'T' : 'C', fn,
           fn_name(tfn, fn), what, user, q[M_PID], q[M_OID] | (q[M_OID + 1] << 8), al,
           al == 0xFF ? " (not yet served)" : "");
    link_send_msg(lk, r, r[M_LEN], now);
}
