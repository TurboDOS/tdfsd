/*
 * tdfsd - TurboDOS file server for Linux.
 *
 * Listens on a TCP port; each connection is one TurboDOS machine (normally
 * a QEMU serial port connected with -chardev socket).  It can also drive
 * real serial lines (tty = /dev/ttyS0 115200, or -y /dev/ttyS0:115200),
 * one TurboDOS machine per line.
 *
 * usage: tdfsd [-c config] [-l host:port] [-s sysdir] [-y tty[:baud]] [-v...] [-t tracefile]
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
#include <termios.h>
#include <time.h>
#include <unistd.h>

struct config cfg;
int verbose;
FILE *tracef;

#define MAXLINKS 16

static struct link *links[MAXLINKS];
static int link_tty[MAXLINKS];          /* index+1 into cfg.tty, 0 = TCP */
static int tty_link[8];                 /* link slot+1 for each tty, 0 = closed */
static uint64_t tty_retry[8];
static int tty_failed[8];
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
            "usage: tdfsd [-c config] [-l host:port] [-s sysdir] [-y tty[:baud]] [-v...] [-t tracefile]\n"
            "  -c FILE   configuration file (default /etc/tdfsd.conf if it exists)\n"
            "  -l ADDR   listen address, default 127.0.0.1:7010 ('none': serial lines only)\n"
            "  -y TTY    also serve the serial line TTY (default 115200 baud); repeatable\n"
            "  -s DIR    directory holding OSSLAVEx.SYS for slave downloads\n"
            "  -v        more logging (-v requests, -vv link events, -vvv frames)\n"
            "  -t FILE   write every frame to FILE\n");
    exit(2);
}

static void set_listen(const char *s)
{
    if (!strcasecmp(s, "none")) {
        cfg.no_listen = 1;
        return;
    }
    cfg.no_listen = 0;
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

static int add_tty(const char *dev, int baud, int rtscts)
{
    if (cfg.ntty >= 8 || !dev[0])
        return -1;
    snprintf(cfg.tty[cfg.ntty].path, sizeof(cfg.tty[0].path), "%s", dev);
    cfg.tty[cfg.ntty].baud = baud;
    cfg.tty[cfg.ntty].rtscts = rtscts;
    cfg.ntty++;
    return 0;
}

static speed_t baud_code(int b)
{
    static const struct {
        int b;
        speed_t c;
    } t[] = {{1200, B1200},     {2400, B2400},     {4800, B4800},     {9600, B9600},
             {19200, B19200},   {38400, B38400},   {57600, B57600},   {115200, B115200},
             {230400, B230400}, {460800, B460800}, {921600, B921600}};
    for (size_t i = 0; i < sizeof(t) / sizeof(t[0]); i++)
        if (t[i].b == b)
            return t[i].c;
    return 0;
}

/* Open serial line N raw, 8N1, no echo, at its baud rate. */
static int open_tty(int n)
{
    const char *dev = cfg.tty[n].path;
    speed_t sp = baud_code(cfg.tty[n].baud);
    if (!sp) {
        logmsg(0, "%s: unsupported baud rate %d", dev, cfg.tty[n].baud);
        return -1;
    }
    int fd = open(dev, O_RDWR | O_NOCTTY | O_NONBLOCK | O_CLOEXEC);
    if (fd < 0)
        return -1;
    struct termios t;
    if (tcgetattr(fd, &t) == 0) {
        cfmakeraw(&t);
        t.c_cflag |= CLOCAL | CREAD;
        t.c_cflag &= ~(CSTOPB | PARENB);
        if (cfg.tty[n].rtscts)
            t.c_cflag |= CRTSCTS;
        else
            t.c_cflag &= ~CRTSCTS;
        t.c_cc[VMIN] = 1;
        t.c_cc[VTIME] = 0;
        cfsetispeed(&t, sp);
        cfsetospeed(&t, sp);
        tcsetattr(fd, TCSANOW, &t);
        tcflush(fd, TCIOFLUSH);
    }
    return fd;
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
 *   tty = /dev/ttyS0 115200 [rtscts] (a real serial line; repeatable)
 *   spooldir = /srv/tdos/spool    (finished print jobs)
 *   printer A = lpr -P office     (optional: pipe each job of printer A)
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
        else if (!strcasecmp(k, "tty")) {
            char dev[256];
            int baud = 115200;
            char opt[32] = "";
            if (sscanf(v, "%255s %d %31s", dev, &baud, opt) < 1 || add_tty(dev, baud, !strcasecmp(opt, "rtscts"))) {
                fprintf(stderr, "%s:%d: bad tty line\n", path, ln);
                exit(2);
            }
        } else if (!strcasecmp(k, "spooldir"))
            snprintf(cfg.spooldir, sizeof(cfg.spooldir), "%s", v);
        else if (!strncasecmp(k, "printer", 7)) {
            char *d = trim(k + 7);
            int n = (d[0] | 0x20) - 'a';
            if (n < 0 || n > 15 || d[1]) {
                fprintf(stderr, "%s:%d: bad printer letter\n", path, ln);
                exit(2);
            }
            snprintf(cfg.printer_cmd[n], sizeof(cfg.printer_cmd[n]), "%s", v);
        } else if (!strncasecmp(k, "drive", 5)) {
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
    if (link_tty[i]) {
        int n = link_tty[i] - 1;
        tty_link[n] = 0;
        tty_retry[n] = now_ms() + 1000;
        link_tty[i] = 0;
    }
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

    const char *ttys[8];
    int nttys = 0;
    while ((opt = getopt(argc, argv, "c:l:s:t:y:vh")) != -1) {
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
        case 'y':
            if (nttys < 8)
                ttys[nttys++] = optarg;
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

    for (int i = 0; i < nttys; i++) {
        char dev[256];
        snprintf(dev, sizeof(dev), "%s", ttys[i]);
        char *c = strrchr(dev, ':');
        int baud = 115200;
        if (c) {
            *c = 0;
            baud = atoi(c + 1);
        }
        if (add_tty(dev, baud, 0)) {
            fprintf(stderr, "tdfsd: too many serial lines\n");
            return 2;
        }
    }

    signal(SIGPIPE, SIG_IGN);
    int lfd = -1;
    if (!cfg.no_listen) {
        lfd = open_listener();
        logmsg(0, "tdfsd listening on %s:%d, node 0x%04X, slave images in %s", cfg.listen_host,
               cfg.listen_port, cfg.node, cfg.sysdir);
    } else if (!cfg.ntty) {
        fprintf(stderr, "tdfsd: listen = none and no serial lines: nothing to serve\n");
        return 2;
    } else
        logmsg(0, "tdfsd on serial lines only, node 0x%04X, slave images in %s", cfg.node, cfg.sysdir);

    for (;;) {
        struct pollfd pfd[MAXLINKS + 1];
        int idx[MAXLINKS + 1];
        int n = 0;
        uint64_t now = now_ms(), deadline = UINT64_MAX;

        for (int t = 0; t < cfg.ntty; t++) {
            if (tty_link[t])
                continue;
            if (now < tty_retry[t]) {
                if (tty_retry[t] < deadline)
                    deadline = tty_retry[t];
                continue;
            }
            int slot = -1;
            for (int i = 0; i < MAXLINKS; i++)
                if (!links[i]) {
                    slot = i;
                    break;
                }
            int fd = slot < 0 ? -1 : open_tty(t);
            if (fd < 0) {
                if (!tty_failed[t])
                    logmsg(0, "%s: %s (retrying)", cfg.tty[t].path, slot < 0 ? "too many links" : strerror(errno));
                tty_failed[t] = 1;
                tty_retry[t] = now + 2000;
                if (tty_retry[t] < deadline)
                    deadline = tty_retry[t];
                continue;
            }
            tty_failed[t] = 0;
            struct link *lk = calloc(1, sizeof(*lk));
            link_init(lk, fd, next_link_id++, cfg.tty[t].path);
            links[slot] = lk;
            link_tty[slot] = t + 1;
            tty_link[t] = slot + 1;
            logmsg(0, "link %d: serial line %s at %d baud", lk->id, cfg.tty[t].path, cfg.tty[t].baud);
            link_start(lk, now);
        }
        if (lfd >= 0) {
            pfd[n].fd = lfd;
            pfd[n].events = POLLIN;
            idx[n++] = -1;
        }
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
