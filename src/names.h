/*
 * names.h - host names, the 11-byte names of FCBs, and the short names that
 * long ones get.  See docs/link-protocol.md, "Short names for long ones".
 */
#ifndef NAMES_H
#define NAMES_H

#include <stdint.h>
#include <sys/stat.h>

/* TurboDOS/PC keeps the MS-DOS "." and ".." entries of a sub-directory as
 * files of those names in the sub-directory's user area.  On the host they
 * are hidden dot files. */
#define HOST_DOT ".TPCDOT"
#define HOST_DOTDOT ".TPCDOTDOT"

int dots11(const uint8_t *n);
int host_to_11(const char *h, uint8_t out[11]);
int name11_to_host(const uint8_t *n, char *out);
void short_of(const char *h, uint8_t out[11]);
int fcb_name(const char *h, uint8_t out[11]);
int name_valid(const char *name);
int name_same(const char *a, const char *b);

/* A file or directory of a host directory */
struct dname {
    uint8_t n11[11];
    uint8_t fits;   /* the host name itself fits 8.3 */
    uint8_t hidden; /* not reached by n11: NAME_CLASH or NAME_DOTFILE */
    char *name;
    struct stat st;
};

#define NAME_CLASH 1   /* another one has n11, or it is a directory among files */
#define NAME_DOTFILE 2 /* starts with a dot */

int dir_names(const char *dir, int files_only, struct dname **out);
void dir_names_free(struct dname *v, int n);
int dir_find_short(const char *dir, const uint8_t n11[11], char out[256]);

#endif
