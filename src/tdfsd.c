/*
 * tdfsd - TurboDOS file server for Linux.
 *
 * Listens on a TCP port; each connection is one TurboDOS machine (normally
 * a QEMU serial port connected with -chardev socket).
 *
 * usage: tdfsd [-c config] [-l host:port] [-s sysdir] [-v...] [-t tracefile]
 */
#include "tdfsd.h"

#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netdb.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <signal.h>
#include <stdarg.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

struct config cfg;
int verbose;
FILE *tracef;

#define MAXLINKS 16

static struct link *links[MAXLINKS];
static int next_link_id = 1;

uint64_t now_ms(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
}

void logmsg(int level, const char *fmt, ...)
{
    if (level > verbose)
        return;
    char tbuf[32];
    time_t t = time(NULL);
    strftime(tbuf, sizeof(tbuf), "%H:%M:%S", localtime(&t));
    fprintf(stderr, "%s ", tbuf);
    va_list ap;
    va_start(ap, fmt);
    vfprintf(stderr, fmt, ap);
    va_end(ap);
    fputc('\n', stderr);
}

void trace_frame(struct link *lk, int dir, const uint8_t *f, int n)
{
    static const char *tn[] = {"?", "DATA", "ACK", "HELLO", "PING", "PONG"};
    if (!tracef && verbose < 3)
        return;
    FILE *o = tracef ? tracef : stderr;
    fprintf(o, "%llu link%d %c %-5s seq=%d len=%d", (unsigned long long)now_ms(), lk->id, dir,
            f[0] <= 5 ? tn[f[0]] : "?", f[1], n - 2);
    for (int i = 2; i < n; i++)
        fprintf(o, "%s%02X", (i - 2) % 16 == 0 ? "\n    " : " ", f[i]);
    fputc('\n', o);
    fflush(o);
}

static void usage(void)
{
    fprintf(stderr,
            "usage: tdfsd [-c config] [-l host:port] [-s sysdir] [-v...] [-t tracefile]\n"
            "  -c FILE   configuration file (default /etc/tdfsd.conf if it exists)\n"
            "  -l ADDR   listen address, default 127.0.0.1:7010\n"
            "  -s DIR    directory holding OSSLAVEx.SYS for slave downloads\n"
            "  -v        more logging (-v requests, -vv link events, -vvv frames)\n"
            "  -t FILE   write every frame to FILE\n");
    exit(2);
}

static void set_listen(const char *s)
{
    const char *colon = strrchr(s, ':');
    if (!colon) {
        cfg.listen_port = atoi(s);
        return;
    }
    snprintf(cfg.listen_host, sizeof(cfg.listen_host), "%.*s", (int)(colon - s), s);
    cfg.listen_port = atoi(colon + 1);
}

static char *trim(char *s)
{
    while (*s == ' ' || *s == '\t')
        s++;
    char *e = s + strlen(s);
    while (e > s && (e[-1] == ' ' || e[-1] == '\t' || e[-1] == '\n' || e[-1] == '\r'))
        *--e = 0;
    return s;
}

/*
 * Config file: "key = value" lines, '#' comments.
 *   listen = 127.0.0.1:7010
 *   node = 0x0101
 *   sysdir = /srv/tdos/sys
 *   suffix = Q
 *   sysdrive = A
 *   drive A = /srv/tdos/A
 *   drive C = /srv/tdos/C ro      (read-only)
 */
static void read_config(const char *path, int must_exist)
{
    FILE *f = fopen(path, "r");
    if (!f) {
        if (must_exist) {
            perror(path);
            exit(2);
        }
        return;
    }
    char line[1200];
    int ln = 0;
    while (fgets(line, sizeof(line), f)) {
        ln++;
        char *h = strchr(line, '#');
        if (h)
            *h = 0;
        char *eq = strchr(line, '=');
        char *k = trim(line);
        if (!*k)
            continue;
        if (!eq) {
            fprintf(stderr, "%s:%d: expected key = value\n", path, ln);
            exit(2);
        }
        *eq = 0;
        k = trim(line);
        char *v = trim(eq + 1);
        if (!strcasecmp(k, "listen"))
            set_listen(v);
        else if (!strcasecmp(k, "node"))
            cfg.node = (uint16_t)strtol(v, NULL, 0);
        else if (!strcasecmp(k, "sysdir"))
            snprintf(cfg.sysdir, sizeof(cfg.sysdir), "%s", v);
        else if (!strcasecmp(k, "suffix"))
            cfg.suffix = v[0];
        else if (!strcasecmp(k, "sysdrive"))
            cfg.sysdrive = (uint8_t)((v[0] | 0x20) - 'a') & 0x0F;
        else if (!strncasecmp(k, "drive", 5)) {
            char *d = trim(k + 5);
            int n = (d[0] | 0x20) - 'a';
            if (n < 0 || n > 15 || d[1]) {
                fprintf(stderr, "%s:%d: bad drive letter\n", path, ln);
                exit(2);
            }
            size_t vl = strlen(v);
            if (vl > 3 && !strcasecmp(v + vl - 3, " ro")) {
                cfg.drive_ro[n] = 1;
                v[vl - 3] = 0;
                v = trim(v);
            }
            snprintf(cfg.drive[n], sizeof(cfg.drive[n]), "%s", v);
        } else {
            fprintf(stderr, "%s:%d: unknown key '%s'\n", path, ln, k);
            exit(2);
        }
    }
    fclose(f);
}

static int open_listener(void)
{
    struct addrinfo hints = {0}, *res;
    char port[16];
    snprintf(port, sizeof(port), "%d", cfg.listen_port);
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_STREAM;
    hints.ai_flags = AI_PASSIVE;
    int e = getaddrinfo(cfg.listen_host[0] ? cfg.listen_host : NULL, port, &hints, &res);
    if (e) {
        fprintf(stderr, "tdfsd: %s: %s\n", cfg.listen_host, gai_strerror(e));
        exit(1);
    }
    int fd = socket(res->ai_family, SOCK_STREAM, 0);
    int one = 1;
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
    if (fd < 0 || bind(fd, res->ai_addr, res->ai_addrlen) < 0 || listen(fd, 4) < 0) {
        fprintf(stderr, "tdfsd: cannot listen on %s:%d: %s\n", cfg.listen_host, cfg.listen_port,
                strerror(errno));
        exit(1);
    }
    freeaddrinfo(res);
    return fd;
}

static void close_link(int i, const char *why)
{
    struct link *lk = links[i];
    logmsg(0, "link %d: %s closed (%s); %lu frames in, %lu out, %lu bad", lk->id, lk->peername, why,
           lk->rx_frames, lk->tx_frames, lk->bad_frames);
    msg_link_reset(lk, why);
    close(lk->fd);
    link_free(lk);
    free(lk);
    links[i] = NULL;
}

static void flush_out(int i)
{
    struct link *lk = links[i];
    while (lk->olen > 0) {
        ssize_t w = write(lk->fd, lk->obuf, lk->olen);
        if (w < 0) {
            if (errno == EAGAIN || errno == EINTR)
                return;
            close_link(i, strerror(errno));
            return;
        }
        memmove(lk->obuf, lk->obuf + w, lk->olen - w);
        lk->olen -= w;
    }
}

int main(int argc, char **argv)
{
    const char *cfgfile = NULL;
    const char *listen_arg = NULL, *sysdir_arg = NULL;
    int opt;

    snprintf(cfg.listen_host, sizeof(cfg.listen_host), "127.0.0.1");
    cfg.listen_port = 7010;
    cfg.node = 0x0101;
    cfg.suffix = 'Q';
    snprintf(cfg.sysdir, sizeof(cfg.sysdir), ".");

    while ((opt = getopt(argc, argv, "c:l:s:t:vh")) != -1) {
        switch (opt) {
        case 'c':
            cfgfile = optarg;
            break;
        case 'l':
            listen_arg = optarg;
            break;
        case 's':
            sysdir_arg = optarg;
            break;
        case 't':
            tracef = fopen(optarg, "a");
            if (!tracef) {
                perror(optarg);
                return 2;
            }
            break;
        case 'v':
            verbose++;
            break;
        default:
            usage();
        }
    }
    if (optind != argc)
        usage();
    read_config(cfgfile ? cfgfile : "/etc/tdfsd.conf", cfgfile != NULL);
    if (listen_arg)
        set_listen(listen_arg);
    if (sysdir_arg)
        snprintf(cfg.sysdir, sizeof(cfg.sysdir), "%s", sysdir_arg);

    signal(SIGPIPE, SIG_IGN);
    int lfd = open_listener();
    logmsg(0, "tdfsd listening on %s:%d, node 0x%04X, slave images in %s", cfg.listen_host,
           cfg.listen_port, cfg.node, cfg.sysdir);

    for (;;) {
        struct pollfd pfd[MAXLINKS + 1];
        int idx[MAXLINKS + 1];
        int n = 0;
        uint64_t now = now_ms(), deadline = UINT64_MAX;

        pfd[n].fd = lfd;
        pfd[n].events = POLLIN;
        idx[n++] = -1;
        for (int i = 0; i < MAXLINKS; i++) {
            if (!links[i])
                continue;
            pfd[n].fd = links[i]->fd;
            pfd[n].events = POLLIN | (links[i]->olen ? POLLOUT : 0);
            idx[n++] = i;
            uint64_t d = link_next_deadline(links[i]);
            if (d < deadline)
                deadline = d;
        }
        int timeout = -1;
        if (deadline != UINT64_MAX)
            timeout = deadline > now ? (int)(deadline - now) : 0;

        if (poll(pfd, n, timeout) < 0) {
            if (errno == EINTR)
                continue;
            perror("poll");
            return 1;
        }
        now = now_ms();

        for (int k = 0; k < n; k++) {
            if (!pfd[k].revents)
                continue;
            if (idx[k] < 0) {
                struct sockaddr_storage sa;
                socklen_t sl = sizeof(sa);
                int fd = accept(lfd, (struct sockaddr *)&sa, &sl);
                if (fd < 0)
                    continue;
                int slot = -1;
                for (int i = 0; i < MAXLINKS; i++)
                    if (!links[i]) {
                        slot = i;
                        break;
                    }
                char host[64] = "?", serv[16] = "?";
                getnameinfo((struct sockaddr *)&sa, sl, host, sizeof(host), serv, sizeof(serv),
                            NI_NUMERICHOST | NI_NUMERICSERV);
                if (slot < 0) {
                    logmsg(0, "too many links, refusing %s:%s", host, serv);
                    close(fd);
                    continue;
                }
                int one = 1;
                setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
                fcntl(fd, F_SETFL, fcntl(fd, F_GETFL) | O_NONBLOCK);
                struct link *lk = calloc(1, sizeof(*lk));
                char peer[96];
                snprintf(peer, sizeof(peer), "%s:%s", host, serv);
                link_init(lk, fd, next_link_id++, peer);
                links[slot] = lk;
                logmsg(0, "link %d: connection from %s", lk->id, peer);
                link_start(lk, now);
                continue;
            }
            int i = idx[k];
            if (!links[i])
                continue;
            if (pfd[k].revents & (POLLIN | POLLHUP | POLLERR)) {
                uint8_t buf[4096];
                ssize_t r = read(links[i]->fd, buf, sizeof(buf));
                if (r == 0) {
                    close_link(i, "peer disconnected");
                    continue;
                }
                if (r < 0) {
                    if (errno != EAGAIN && errno != EINTR)
                        close_link(i, strerror(errno));
                    continue;
                }
                link_input(links[i], buf, r, now);
            }
        }
        for (int i = 0; i < MAXLINKS; i++) {
            if (!links[i])
                continue;
            link_timer(links[i], now);
            flush_out(i);
        }
    }
}
