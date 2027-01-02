/*
 * names.c - host names, the 11-byte names of FCBs, and the short names that
 * long ones get.
 *
 * A name that fits 8.3 in any mix of capitals and small letters is its own
 * short name.  The others get one that is calculated from the name alone, so
 * nothing has to be stored: every tdfsd gives the same result at any time.
 */
#define _GNU_SOURCE
#include "names.h"

#include "tdfsd.h"

#include <ctype.h>
#include <dirent.h>
#include <limits.h>
#include <locale.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <wctype.h>

static int valid_char(int c)
{
    return c > ' ' && c < 0x7F && !strchr(".?*:;,=<>[]|/\\\"", c);
}

int dots11(const uint8_t *n)
{
    int k = 0;
    while (k < 2 && (n[k] & 0x7F) == '.')
        k++;
    if (k == 0)
        return 0;
    for (int i = k; i < 11; i++)
        if ((n[i] & 0x7F) != ' ')
            return 0;
    return k;
}

/* Host name -> 11-byte FCB name.  Returns 0 if it doesn't fit 8.3. */
int host_to_11(const char *h, uint8_t out[11])
{
    memset(out, ' ', 11);
    if (!strcasecmp(h, HOST_DOT) || !strcasecmp(h, HOST_DOTDOT)) {
        out[0] = '.';
        if (strlen(h) > strlen(HOST_DOT))
            out[1] = '.';
        return 1;
    }
    const char *dot = strrchr(h, '.');
    size_t nl = dot ? (size_t)(dot - h) : strlen(h);
    size_t tl = dot ? strlen(dot + 1) : 0;
    if (nl == 0 || nl > 8 || tl > 3 || (dot && tl == 0))
        return 0;
    for (size_t i = 0; i < nl; i++) {
        if (!valid_char((unsigned char)h[i]))
            return 0;
        out[i] = (uint8_t)toupper((unsigned char)h[i]);
    }
    for (size_t i = 0; i < tl; i++) {
        if (!valid_char((unsigned char)dot[1 + i]))
            return 0;
        out[8 + i] = (uint8_t)toupper((unsigned char)dot[1 + i]);
    }
    return 1;
}

/* 11-byte FCB name (attribute bits stripped) -> host name, upper case.
 * Returns 0 for an invalid name. */
int name11_to_host(const uint8_t *n, char *out)
{
    int k = 0, i;
    int dots = dots11(n);
    if (dots) {
        strcpy(out, dots == 1 ? HOST_DOT : HOST_DOTDOT);
        return 1;
    }
    for (i = 0; i < 8 && (n[i] & 0x7F) != ' '; i++) {
        int c = toupper(n[i] & 0x7F);
        if (!valid_char(c))
            return 0;
        out[k++] = (char)c;
    }
    if (i == 0)
        return 0;
    for (; i < 8; i++)
        if ((n[i] & 0x7F) != ' ')
            return 0;
    int t = k;
    out[k++] = '.';
    for (i = 8; i < 11 && (n[i] & 0x7F) != ' '; i++) {
        int c = toupper(n[i] & 0x7F);
        if (!valid_char(c))
            return 0;
        out[k++] = (char)c;
    }
    for (; i < 11; i++)
        if ((n[i] & 0x7F) != ' ')
            return 0;
    if (k == t + 1)
        k = t; /* no type: no dot */
    out[k] = 0;
    return 1;
}

/* ---- calculated short names ---------------------------------------------- */

#define SUM_DIGITS 5
static const char digits36[] = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ";

/* The first N characters of H (LEN bytes) that a short name can have */
static int keep(const char *h, size_t len, uint8_t *out, int n)
{
    int k = 0;
    for (size_t i = 0; i < len && k < n; i++) {
        unsigned char c = (unsigned char)h[i];
        if (c < 0x80 && (isalnum(c) || (c && strchr("!#$%&'()-@^_`{}~", c))))
            out[k++] = (uint8_t)toupper(c);
    }
    return k;
}

/* "This is a really long filename.txt" -> TH~71T37.TXT: two letters, ~, five
 * digits of a checksum (FNV-1a) over the whole name, and the type.  Capitals
 * count.  This must never change: programs and lists have such names. */
void short_of(const char *h, uint8_t out[11])
{
    uint64_t sum = 0xcbf29ce484222325u;
    for (const char *p = h; *p; p++)
        sum = (sum ^ (uint8_t)*p) * 0x100000001b3u;
    sum ^= sum >> 32;
    const char *dot = strrchr(h, '.');
    if (dot == h)
        dot = NULL;
    memset(out, ' ', 11);
    memset(out, '_', 2);
    keep(h, dot ? (size_t)(dot - h) : strlen(h), out, 2);
    out[2] = '~';
    for (int i = SUM_DIGITS; i > 0; i--, sum /= 36)
        out[2 + i] = (uint8_t)digits36[sum % 36];
    if (dot)
        keep(dot + 1, strlen(dot + 1), out + 8, 3);
}

/* The name in FCBs, whether it fits or not */
int fcb_name(const char *h, uint8_t out[11])
{
    if (host_to_11(h, out))
        return 1;
    short_of(h, out);
    return 0;
}

/* Can N11 be one of short_of?  Saves reading a directory for other names. */
static int looks_calculated(const uint8_t *n11)
{
    if ((n11[2] & 0x7F) != '~')
        return 0;
    for (int i = 3; i < 8; i++)
        if (!isalnum(n11[i] & 0x7F))
            return 0;
    return 1;
}

static int same11(const uint8_t *n11, const uint8_t *own)
{
    for (int i = 0; i < 11; i++)
        if (toupper(n11[i] & 0x7F) != own[i])
            return 0;
    return 1;
}

/* The long host name that has the short name N11 in DIR.  -1 if there is none,
 * and also if there are several or a name that fits 8.3 is the same: then
 * nobody can say which one is meant. */
int dir_find_short(const char *dir, const uint8_t n11[11], char out[256])
{
    DIR *d = looks_calculated(n11) ? opendir(dir) : NULL;
    if (!d)
        return -1;
    int count = 0;
    struct dirent *e;
    while (count < 2 && (e = readdir(d))) {
        uint8_t own[11];
        int fits = fcb_name(e->d_name, own);
        if (!same11(n11, own))
            continue;
        count += fits ? 2 : 1;
        snprintf(out, 256, "%s", e->d_name);
    }
    closedir(d);
    return count == 1 ? 0 : -1;
}

/* ---- long names ------------------------------------------------------------ */

/* One character of a UTF-8 string.  Returns its length, 0 if it is wrong. */
static int utf8_get(const char *s, wint_t *out)
{
    const uint8_t *p = (const uint8_t *)s;
    int n = p[0] < 0x80 ? 1 : p[0] >= 0xC2 && p[0] < 0xE0 ? 2 : (p[0] & 0xF0) == 0xE0 ? 3 : p[0] >= 0xF0 && p[0] < 0xF5 ? 4 : 0;
    wint_t c = n < 2 ? p[0] : p[0] & (0xFF >> (n + 1));
    for (int i = 1; i < n; i++) {
        if ((p[i] & 0xC0) != 0x80)
            return 0;
        c = c << 6 | (p[i] & 0x3F);
    }
    if ((n == 3 && (c < 0x800 || (c >= 0xD800 && c < 0xE000))) || (n == 4 && (c < 0x10000 || c > 0x10FFFF)))
        return 0;
    *out = c;
    return n;
}

/* Can TurboDOS use this name in a path?  As for FAT drives. */
int name_valid(const char *name)
{
    size_t len = strlen(name);
    if (len == 0 || name[len - 1] == '.' || name[len - 1] == ' ')
        return 0;
    while (*name) {
        wint_t c;
        int n = utf8_get(name, &c);
        if (n == 0 || c < ' ' || c == 0x7F || (c < 0x80 && strchr("\\:*?\"<>|/", (int)c)))
            return 0;
        name += n;
    }
    return 1;
}

/* The same name without regard to capitals, also of other alphabets */
int name_same(const char *a, const char *b)
{
    static locale_t utf8;
    static int tried;
    if (!tried) {
        tried = 1;
        utf8 = newlocale(LC_CTYPE_MASK, "C.UTF-8", (locale_t)0);
    }
    while (*a && *b) {
        wint_t x, y;
        int n = utf8_get(a, &x), m = utf8_get(b, &y);
        if (!n || !m)
            return !strcmp(a, b);
        if (x != y) {
            x = utf8 ? towupper_l(x, utf8) : x < 0x80 ? (wint_t)toupper((int)x) : x;
            y = utf8 ? towupper_l(y, utf8) : y < 0x80 ? (wint_t)toupper((int)y) : y;
            if (x != y)
                return 0;
        }
        a += n;
        b += m;
    }
    return *a == *b;
}

/* ---- directories ------------------------------------------------------------ */

static int is_capitals(const struct dname *x)
{
    for (const char *p = x->name; *p; p++)
        if (islower((unsigned char)*p))
            return 0;
    return 1;
}

/* By short name.  Of those with the same one, the first is the file that an
 * open with an FCB finds. */
static int dname_cmp(const void *a, const void *b)
{
    const struct dname *x = a, *y = b;
    int c = memcmp(x->n11, y->n11, 11);
    if (!c)
        c = y->fits - x->fits;
    if (!c)
        c = is_capitals(y) - is_capitals(x);
    return c ? c : strcmp(x->name, y->name);
}

/* All files and directories of DIR, sorted by their names in FCBs.  With
 * FILES_ONLY the directories are hidden.  Returns their number, or -1. */
int dir_names(const char *dir, int files_only, struct dname **out)
{
    DIR *d = opendir(dir);
    if (!d)
        return -1;
    struct dname *v = NULL;
    int n = 0, cap = 0;
    struct dirent *e;
    while ((e = readdir(d))) {
        struct stat st;
        if (!strcmp(e->d_name, ".") || !strcmp(e->d_name, ".."))
            continue;
        if (fstatat(dirfd(d), e->d_name, &st, 0) || (!S_ISREG(st.st_mode) && !S_ISDIR(st.st_mode)))
            continue;
        if (n == cap) {
            cap = cap ? cap * 2 : 64;
            struct dname *nv = realloc(v, (size_t)cap * sizeof(*v));
            if (!nv)
                break;
            v = nv;
        }
        struct dname *x = &v[n];
        memset(x, 0, sizeof(*x));
        if (!(x->name = strdup(e->d_name)))
            break;
        x->fits = (uint8_t)fcb_name(x->name, x->n11);
        x->st = st;
        n++;
    }
    closedir(d);
    if (n)
        qsort(v, (size_t)n, sizeof(*v), dname_cmp);
    for (int i = 0, j; i < n; i = j) {
        int seen = 0;
        for (j = i; j < n && !memcmp(v[j].n11, v[i].n11, 11); j++) {
            struct dname *x = &v[j];
            if (files_only && S_ISDIR(x->st.st_mode))
                x->hidden = NAME_CLASH;
            else if (x->fits && seen++) {
                x->hidden = NAME_CLASH;
                logmsg(1, "%s/%s: name clash with another case variant, hidden", dir, x->name);
            }
        }
        for (int k = i; k < j; k++) {
            struct dname *x = &v[k];
            if (x->fits)
                continue;
            if (j - i > 1) {
                char name[16];
                name11_to_host(x->n11, name);
                logmsg(1, "%s/%s: no short name, because there is another %s", dir, x->name, name);
            }
            if (j - i > 1)
                x->hidden = NAME_CLASH;
            else if (!x->hidden && x->name[0] == '.')
                x->hidden = NAME_DOTFILE;
        }
    }
    *out = v;
    return n;
}

void dir_names_free(struct dname *v, int n)
{
    for (int i = 0; i < n; i++)
        free(v[i].name);
    free(v);
}
