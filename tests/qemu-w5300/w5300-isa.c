/*
 * w5300-isa.c - a model of the S-100 Ethernet card (WIZnet W5300, module
 * WIZ830MJ) for QEMU's ISA bus, to test CKTW53, BOOTW53 and W53TEST without
 * the card. build.sh beside this file adds it to a QEMU source tree.
 *
 *   -device w5300_isa,iobase=0x300,bind=127.0.0.1
 *
 * Eight ports, 8-bit indirect access as on the card: +0/+1 MR, +2/+3 IDM_AR,
 * +4/+5 IDM_DR (even port = high byte), +7 reads F0. Socket 0 works in UDP
 * mode only and is carried by a host UDP socket bound to BIND and Sn_PORTR
 * (any free port if that one is taken, so several machines can share a
 * host). There is no TCP, MACRAW, /INT, ARP or IP: the chip's IP registers
 * are kept but not used.
 *
 * The model is strict where a driver could be sloppy: FIFO words count
 * against the packet, WRSR must match what was written, RECV frees only what
 * was read, Sn_IR latches only what Sn_IMR enables. A breach is printed on
 * stderr ("w5300: ...").
 *
 * Faults, for tests:
 *   loss=N   drop one datagram in N, both ways (0 = none)
 *   slip=N   in N packets in a row, drop two bytes after a low FIFO byte
 *            FF beyond word 10, as the real card does far from the CPU
 *   arp=MS   the first SEND after a chip reset takes MS milliseconds
 *
 * This is written from WIZnet's ioLibrary_Driver, the Linux driver w5300.c
 * and the notes on John's card, not from measurements of the chip.
 */
#include "qemu/osdep.h"
#include "hw/isa/isa.h"
#include "hw/qdev-properties.h"
#include "qapi/error.h"
#include "qemu/module.h"
#include "qemu/sockets.h"
#include "qemu/timer.h"
#include "qom/object.h"

#define TYPE_W5300 "w5300_isa"
OBJECT_DECLARE_SIMPLE_TYPE(W5300State, W5300)

#define FIFO 8192
#define COM_SIZE 0x400

struct W5300State {
    ISADevice parent_obj;
    MemoryRegion io;
    uint32_t iobase, loss, slip, arp;
    char *bind;

    uint16_t mr, ar;
    uint16_t reg[COM_SIZE / 2];
    uint8_t wrhi, rdlo;
    int fd;
    /* receive: whole packets with their 8-byte header, as bytes */
    uint8_t rx[FIFO];
    int rxlen, rxpos;           /* bytes held; bytes read since the last RECV */
    int rxword, slipping;
    uint8_t tx[FIFO];
    int txlen;
    int64_t busy_until;         /* a SEND is under way until then */
    bool sending, arped;
};

#define R(a) s->reg[(a) / 2]
enum { IMR = 4, S0MR = 0x200, S0CR = 0x202, S0IMR = 0x204, S0IR = 0x206, S0SR = 0x208,
       S0PORT = 0x20A, S0DPORT = 0x212, S0DIP = 0x214, S0WRSR = 0x220, S0FSR = 0x224,
       S0RSR = 0x228, S0TXF = 0x22E, S0RXF = 0x230, IDR = 0xFE };

static void sock_close(W5300State *s)
{
    if (s->fd >= 0) {
        close(s->fd);
    }
    s->fd = -1;
    s->rxlen = s->rxpos = s->rxword = s->txlen = 0;
    s->sending = false;
    R(S0SR) = 0;
}

static void chip_reset(W5300State *s)
{
    sock_close(s);
    memset(s->reg, 0, sizeof(s->reg));
    s->mr = 0x3800;
    s->ar = 0;
    s->arped = false;
    R(0x1C) = 0x07D0;
    R(0x1E) = 8;
    R(0x20) = R(0x22) = R(0x24) = R(0x26) = 0x0808;
    R(0x28) = R(0x2A) = R(0x2C) = R(0x2E) = 0x0808;
    R(0x30) = 0x00FF;
    R(IDR) = 0x5300;
}

static bool lose(W5300State *s)
{
    return s->loss && g_random_int_range(0, s->loss) == 0;
}

static void sock_open(W5300State *s)
{
    struct sockaddr_in a = { .sin_family = AF_INET, .sin_port = htons(R(S0PORT)) };

    sock_close(s);
    if ((R(S0MR) & 0x0F) != 2) {
        fprintf(stderr, "w5300: OPEN with Sn_MR %04X: only UDP is modelled\n", R(S0MR));
        return;
    }
    if (!R(0x18) && !R(0x1A)) {
        fprintf(stderr, "w5300: OPEN with no IP address in SIPR\n");
    }
    inet_aton(s->bind ? s->bind : "127.0.0.1", &a.sin_addr);
    s->fd = socket(AF_INET, SOCK_DGRAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0);
    if (bind(s->fd, (struct sockaddr *)&a, sizeof(a)) < 0) {
        a.sin_port = 0;
        if (bind(s->fd, (struct sockaddr *)&a, sizeof(a)) < 0) {
            perror("w5300: bind");
        }
    }
    R(S0SR) = 0x22;
}

/* Take what has come for the socket into the receive memory */
static void rx_pull(W5300State *s)
{
    uint8_t b[2048];
    struct sockaddr_in f;
    socklen_t fl = sizeof(f);
    ssize_t n;

    while (s->fd >= 0 && s->rxlen + 8 + 1500 <= FIFO &&
           (n = recvfrom(s->fd, b, sizeof(b), 0, (struct sockaddr *)&f, &fl)) >= 0) {
        if (lose(s) || n > 1472) {
            continue;
        }
        uint8_t *p = s->rx + s->rxlen;
        memcpy(p, &f.sin_addr, 4);
        memcpy(p + 4, &f.sin_port, 2);
        p[6] = n >> 8;
        p[7] = n;
        memcpy(p + 8, b, n);
        s->rxlen += 8 + ((n + 1) & ~1);
        R(S0IR) |= 4 & R(S0IMR);
    }
}

static void tx_poll(W5300State *s)
{
    struct sockaddr_in a = { .sin_family = AF_INET };
    uint32_t ip;

    if (s->sending && qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) >= s->busy_until) {
        ip = htonl((uint32_t)R(S0DIP) << 16 | R(S0DIP + 2));
        memcpy(&a.sin_addr, &ip, 4);
        a.sin_port = htons(R(S0DPORT));
        if (s->fd >= 0 && !lose(s)) {
            while (sendto(s->fd, s->tx, R(S0WRSR + 2), 0, (struct sockaddr *)&a, sizeof(a)) < 0 &&
                   errno == ECONNREFUSED) {
                ;
            }
        }
        s->txlen = 0;
        s->sending = false;
        R(S0IR) |= 0x10 & R(S0IMR);
    }
}

static void command(W5300State *s, uint8_t c)
{
    int n;

    switch (c) {
    case 0x01:
        sock_open(s);
        break;
    case 0x10:
        sock_close(s);
        break;
    case 0x20:
        n = R(S0WRSR + 2);
        if (R(S0SR) != 0x22 || s->sending || s->txlen != ((n + 1) & ~1)) {
            fprintf(stderr, "w5300: bad SEND: status %02X, busy %d, WRSR %d, FIFO holds %d\n",
                    R(S0SR), s->sending, n, s->txlen);
        }
        s->sending = true;
        s->busy_until = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) +
                        (s->arped ? 25000 : (int64_t)s->arp * 1000000 + 25000);
        s->arped = true;
        break;
    case 0x40:
        if (s->rxpos > s->rxlen) {
            fprintf(stderr, "w5300: RECV after reading %d of %d bytes\n", s->rxpos, s->rxlen);
            s->rxpos = s->rxlen;
        }
        s->rxlen -= s->rxpos;
        memmove(s->rx, s->rx + s->rxpos, s->rxlen);
        s->rxpos = s->rxword = 0;
        if (s->slipping) {
            s->slipping = 0;
            s->slip--;
        }
        break;
    default:
        fprintf(stderr, "w5300: command %02X is not modelled\n", c);
    }
}

static uint16_t reg_read(W5300State *s, uint16_t a)
{
    uint16_t v;

    if (a == 0) {
        return s->mr;
    }
    if (a >= COM_SIZE) {
        return 0;
    }
    switch (a) {
    case S0IR:
        rx_pull(s);
        tx_poll(s);
        return R(a);
    case S0RSR:
    case S0FSR:
    case S0CR:
        return 0;
    case S0RSR + 2:
        tx_poll(s);
        rx_pull(s);
        return s->rxlen;
    case S0FSR + 2:
        tx_poll(s);
        return FIFO - s->txlen;
    case S0RXF:
        if (s->rxpos + 2 > s->rxlen) {
            fprintf(stderr, "w5300: RX FIFO read past the end\n");
            s->rxpos += 2;
            return 0;
        }
        v = s->rx[s->rxpos] << 8 | s->rx[s->rxpos + 1];
        s->rxpos += 2;
        if (s->slip && s->rxword++ > 10 && (v & 0xFF) == 0xFF && s->rxpos + 2 <= s->rxlen) {
            v = (v & 0xFF00) | s->rx[s->rxpos + 1];
            s->rxpos += 2;
            s->slipping = 1;
        }
        return v;
    }
    return R(a);
}

static void reg_write(W5300State *s, uint16_t a, uint16_t v)
{
    if (a == 0) {
        s->mr = (v & 0x3D3F);
        return;
    }
    if (a >= COM_SIZE) {
        return;
    }
    switch (a) {
    case S0CR:
        command(s, v);
        return;
    case S0IR:
        tx_poll(s);
        R(a) &= ~v;
        return;
    case S0TXF:
        if (s->sending) {
            fprintf(stderr, "w5300: TX FIFO written during a SEND\n");
        }
        if (s->txlen + 2 <= FIFO) {
            s->tx[s->txlen++] = v >> 8;
            s->tx[s->txlen++] = v;
        }
        return;
    case S0SR:
    case S0RSR:
    case S0RSR + 2:
    case S0FSR:
    case S0FSR + 2:
    case IDR:
        return;
    }
    R(a) = v;
}

static uint64_t w5300_in(void *opaque, hwaddr port, unsigned size)
{
    W5300State *s = opaque;
    uint16_t v;

    switch (port) {
    case 0:
        return s->mr >> 8;
    case 1:
        return s->mr;
    case 2:
        return s->ar >> 8;
    case 3:
        return s->ar;
    case 4:
        if (!(s->mr & 1)) {
            return 0xFF;
        }
        v = reg_read(s, s->ar);
        s->rdlo = v;
        return v >> 8;
    case 5:
        return s->rdlo;
    case 7:
        return 0xF0;
    }
    return 0xFF;
}

static void w5300_out(void *opaque, hwaddr port, uint64_t val, unsigned size)
{
    W5300State *s = opaque;

    switch (port) {
    case 0:
        s->mr = (s->mr & 0xFF) | (val & 0x3D) << 8;
        break;
    case 1:
        if (val & 0x80) {
            chip_reset(s);
        } else {
            s->mr = (s->mr & 0xFF00) | (val & 0x3F);
        }
        break;
    case 2:
    case 4:
        s->wrhi = val;
        break;
    case 3:
        s->ar = s->wrhi << 8 | (val & 0xFE);
        break;
    case 5:
        if (s->mr & 1) {
            reg_write(s, s->ar, s->wrhi << 8 | val);
        }
        break;
    }
}

static const MemoryRegionOps w5300_ops = {
    .read = w5300_in,
    .write = w5300_out,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .impl = { .min_access_size = 1, .max_access_size = 1 },
};

static void w5300_realize(DeviceState *dev, Error **errp)
{
    W5300State *s = W5300(dev);

    s->fd = -1;
    chip_reset(s);
    memory_region_init_io(&s->io, OBJECT(s), &w5300_ops, s, "w5300", 8);
    isa_register_ioport(ISA_DEVICE(dev), &s->io, s->iobase);
}

static Property w5300_props[] = {
    DEFINE_PROP_UINT32("iobase", W5300State, iobase, 0x300),
    DEFINE_PROP_UINT32("loss", W5300State, loss, 0),
    DEFINE_PROP_UINT32("slip", W5300State, slip, 0),
    DEFINE_PROP_UINT32("arp", W5300State, arp, 3),
    DEFINE_PROP_STRING("bind", W5300State, bind),
    DEFINE_PROP_END_OF_LIST(),
};

static void w5300_class_init(ObjectClass *klass, void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);

    dc->realize = w5300_realize;
    dc->desc = "WIZnet W5300 S-100 card (model for TurboDOS tests)";
    device_class_set_props(dc, w5300_props);
    set_bit(DEVICE_CATEGORY_NETWORK, dc->categories);
}

static const TypeInfo w5300_info = {
    .name = TYPE_W5300,
    .parent = TYPE_ISA_DEVICE,
    .instance_size = sizeof(W5300State),
    .class_init = w5300_class_init,
};

static void w5300_register(void)
{
    type_register_static(&w5300_info);
}
type_init(w5300_register)
