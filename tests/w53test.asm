; w53test.asm - check program for the S-100 Ethernet card (WIZnet W5300)
;
;   W53TEST [BASE]      BASE = I/O address in hex, instead of the patched one
;
; Runs on CP/M-86 or TurboDOS 8086 on the machine that holds the card. Don't
; run it on a system that is using the card at that moment (one that was
; started from tdfsd over it): it resets the chip.
;
; It checks, in this order, and stops at the first part that makes the rest
; pointless:
;   1. the chip answers: mode register and chip id;
;   2. the data lines: patterns written to and read from the chip;
;   3. tdfsd answers a HELLO (docs/link-protocol.md);
;   4. 500 datagrams come back from tests/w53echo.py on the Linux machine
;      without a wrong byte. Their data has many FF bytes, on which a card
;      too far from the CPU loses data.
;
; Addresses: scripts/patch-w53.py W53TEST.CMD ip=... server=...
; Build: tests/build-cmd.sh w53test

        cpu 8086
        org 0
        times 0x100 db 0

        cld
        mov si, 0x80            ; command tail
        lodsb
        mov cl, al
        xor ch, ch
        xor bx, bx
        xor dx, dx
        jcxz .nobase
.t:     lodsb
        cmp al, ' '
        je .nx
        and al, 0x5F
        cmp al, 'A'
        jb .dig
        sub al, 'A' - 10
        jmp .put
.dig:   and al, 0x0F            ; (0-9 with bit 5 cleared: 10-19)
.put:   push cx
        mov cl, 4
        shl bx, cl
        pop cx
        xor ah, ah
        add bx, ax
        inc dx
.nx:    loop .t
        test dx, dx
        jz .nobase
        mov [base], bx
.nobase:
        mov dx, m_title
        call print
        mov ax, [base]
        call hex4
        call crlf

; ---- 1. the chip ----------------------------------------------------------------

        mov cx, 2000
.id:    push cx
        call chipid
        pop cx
        je .there
        loop .id
.there: pushf
        push ax
        mov dx, m_mr
        call print
        call mode
        mov dx, [base]          ; what the mode register reads now
        in al, dx
        mov ah, al
        inc dx
        in al, dx
        call hex4
        mov dx, m_id
        call print
        pop ax
        call hex4
        call crlf
        popf
        je .idok
        cmp ax, 0xFFFF
        mov dx, e_none
        je die
        mov dx, e_id
        jmp die
.idok:  mov dx, m_idok
        call print

; ---- 2. the data lines ------------------------------------------------------------

        call reset
        mov si, patterns
        mov word [bad], 0
.p:     lodsw
        mov bx, 0x18            ; SIPR takes any value
        call w5_out
        mov di, ax
        not ax
        mov bx, 0x1A            ; its other half gets the opposite
        call w5_out
        mov bx, 0x18
        call w5_in
        xor ax, di
        or [bad], ax
        mov bx, 0x1A
        call w5_in
        not ax
        xor ax, di
        or [bad], ax
        cmp si, patend
        jb .p
        mov ax, 0x5AA5          ; the address lines: all these registers
        mov bx, 0x08            ; must be different ones
        mov cx, 10
.a:     call w5_out
        add ax, 0x1357
        inc bx
        inc bx
        loop .a
        mov di, 0x5AA5
        mov bx, 0x08
        mov cx, 10
.b:     call w5_in
        cmp ax, di
        je .bn
        inc word [abad]
.bn:    add di, 0x1357
        inc bx
        inc bx
        loop .b
        mov ax, [bad]
        test ax, ax
        jz .dok
        mov dx, e_data
        call print
        call hex4
        mov dx, e_data2
        jmp die
.dok:   cmp word [abad], 0
        mov dx, e_addr
        jne die
        mov dx, m_data
        call print

; ---- 3. tdfsd --------------------------------------------------------------------

        call setup
        cmp al, 0x22
        mov dx, e_open
        jne die
        mov dx, m_srv
        call print
        call prserver
        mov byte [tries], 5
.h:     mov si, hello
        mov di, txb
        mov cx, 60 / 2
        push di
        push cx
        xor ax, ax
        rep stosw
        pop cx
        pop di
        mov cl, hellen
        rep movsb
        mov si, conf            ; our MAC address, twice
        mov di, txb + 6
        movsw
        movsw
        movsw
        mov ax, [sport]
        mov cx, 60
        call send
        call receive            ; CX = length, 0 = nothing came
        cmp cx, 28
        jb .hn
        cmp word [rxb + 12], 0xB588
        jne .hn
        cmp byte [rxb + 16], 3
        je .hok
.hn:    dec byte [tries]
        jnz .h
        call arpfail
        mov dx, e_srv
        jmp die
.hok:   mov dx, m_srvok
        call print

; ---- 4. many datagrams with FF bytes --------------------------------------------------

        mov word [left], PACKETS
        mov word [seed], 0
        mov byte [tries], 5
.e:     call fill
        mov ax, ECHOPORT
        mov cx, ELEN
        call send
.rx:    call receive
        jcxz .lost
        cmp cx, 0xFFFF          ; a header that makes no sense
        je .lost
        cmp word [rxhdr + 4], (ECHOPORT & 0xFF) << 8 | ECHOPORT >> 8
        jne .rx                 ; tdfsd says something: not for this part
        cmp cx, ELEN
        jne .lost
        mov si, txb
        mov di, rxb
        mov cx, ELEN
        repe cmpsb
        je .good
        inc word [wrong]
.good:  mov byte [tries], 5
        inc word [seed]
        dec word [left]
        jnz .e
        jmp .sum
.lost:  inc word [lost]
        cmp cx, 0               ; a wrong length is a wrong datagram
        je .none
        inc word [wrong]
.none:  dec byte [tries]
        jnz .e
        cmp word [seed], 0
        mov dx, m_noecho        ; nothing at all came back: no w53echo.py
        je .prx
        inc word [wrong]
.sum:   mov dx, m_echo
        call print
        mov ax, [seed]
        call dec5
        mov dx, m_lost
        call print
        mov ax, [lost]
        call dec5
        mov dx, m_wrong
        call print
        mov ax, [wrong]
        call dec5
        call crlf
        cmp word [wrong], 0
        mov dx, e_echo
        jne die
        cmp word [lost], 10
        mov dx, e_lossy
        ja die
        mov dx, m_pass
.prx:   call print
        call w5_quiet
        jmp exit

die:    call print
        call w5_quiet
        mov dx, m_fail
        call print
exit:   xor cx, cx
        xor dx, dx
        int 0xE0

; ---- the chip -------------------------------------------------------------------

mode:   mov dx, [base]          ; indirect mode, data hold time on
        mov al, 0x3C
        out dx, al
        inc dx
        mov al, 1
        out dx, al
        ret

chipid: call mode               ; -> AX = id, ZF=1 if it is a W5300
        mov bx, 0xFE
        call w5_in
        cmp ax, 0x5300
        ret

reset:  mov dx, [base]
        inc dx
        mov al, 0x80
        out dx, al
        mov cx, 0x4000
.r:     in al, dx
        test al, 0x80
        jz .d
        loop .r
.d:     mov cx, 2000
.i:     push cx
        call chipid
        pop cx
        je .x
        loop .i
.x:     ret

w5_quiet:                       ; leave the chip closed, with no address, so
        call reset              ; that nothing takes one over from us
        ret

w5_ar:                          ; select register BX -> DX = data port
        push ax
        mov dx, [base]
        inc dx
        inc dx
        mov al, bh
        out dx, al
        inc dx
        mov al, bl
        out dx, al
        inc dx
        pop ax
        ret

w5_out: call w5_ar              ; register BX := AX
        xchg al, ah
        out dx, al
        inc dx
        xchg al, ah
        out dx, al
        ret

w5_in:  call w5_ar              ; AX := register BX
        in al, dx
        mov ah, al
        inc dx
        in al, dx
        ret

w5_put: lodsw                   ; CX words at SI to the registers from BX on
        xchg al, ah
        call w5_out
        inc bx
        inc bx
        loop w5_put
        ret

w5_cmd: mov bx, 0x202           ; socket 0 command AX
        call w5_out
        mov cx, 0x1000
.w:     call w5_in
        test al, al
        jz .r
        loop .w
.r:     ret

setup:                          ; our addresses, socket open -> AL = status
        call reset
        mov bx, 0x08
        mov si, conf
        mov cx, 3
        call w5_put
        mov bx, 0x18
        mov cx, 2
        call w5_put
        mov bx, 0x14
        mov cx, 2
        call w5_put
        mov bx, 0x10
        mov cx, 2
        call w5_put
        mov bx, 0x204
        mov ax, 0x1F
        call w5_out
opensk: mov ax, 0x10
        call w5_cmd
        mov bx, 0x206
        mov ax, 0xFF
        call w5_out
        mov bx, 0x200
        mov ax, 2
        call w5_out
        mov bx, 0x20A
        mov ax, [port]
        call w5_out
        mov ax, 1
        call w5_cmd
        mov bx, 0x208
        jmp w5_in

send:                           ; CX bytes at txb to port AX of the server
        push cx
        mov bx, 0x212
        call w5_out
        mov bx, 0x214
        mov si, server
        mov cx, 2
        call w5_put
        pop cx
        push cx
        inc cx
        shr cx, 1
        mov si, txb
        mov bx, 0x22E
        call w5_ar
.o:     lodsb
        out dx, al
        inc dx
        lodsb
        out dx, al
        dec dx
        loop .o
        mov bx, 0x220
        xor ax, ax
        call w5_out
        pop ax
        mov bx, 0x222
        call w5_out
        mov ax, 0x20
        call w5_cmd
        mov byte [sent], 0
        mov bp, 20
.w0:    mov cx, 0xFFFF
.w:     mov bx, 0x206           ; SEND_OK or TIMEOUT
        call w5_in
        test al, 0x18
        jnz .d
        loop .w
        dec bp
        jnz .w0
.d:     mov [sent], al
        mov ax, 0x18
        call w5_out
        test byte [sent], 0x10
        jnz .r
        call opensk
.r:     ret

receive:                        ; a datagram to rxb -> CX = length, 0 = none
        mov bp, 2
.w0:    mov cx, 0xFFFF
.w:     mov bx, 0x22A
        call w5_in
        test ax, ax
        jnz .got
        loop .w
        dec bp
        jnz .w0
        xor cx, cx
        ret
.got:   mov di, rxhdr
        mov cx, 4
        call rdfifo
        mov cx, [rxhdr + 6]
        xchg cl, ch
        cmp cx, 1472
        ja .bad
        push cx
        inc cx
        shr cx, 1
        jz .z
        mov di, rxb
        call rdfifo
.z:     mov ax, 0x40
        call w5_cmd
        pop cx
        ret
.bad:   call opensk             ; out of step
        mov cx, 0xFFFF
        ret

rdfifo: mov bx, 0x230
        call w5_ar
.r:     in al, dx
        stosb
        inc dx
        in al, dx
        stosb
        dec dx
        loop .r
        ret

arpfail:                        ; no answer: did the chip find the server?
        test byte [sent], 0x10
        mov dx, e_nosend
        jz print
        ret

fill:                           ; a datagram of ELEN bytes that depends on seed
        mov di, txb
        mov cx, ELEN / 2
        mov bx, [seed]
        mov ax, bx
        stosw
        dec cx
.f:     mov ax, bx
        mov ah, 0xFF            ; low byte of the FIFO word
        add bl, 0x1D
        test bl, 3
        jnz .s
        mov ah, bl
.s:     stosw
        loop .f
        ret

; ---- the screen ------------------------------------------------------------------

print:  push ax                 ; DX = text, ends with $
        push bx
        push cx
        push si
        push di
        push bp
        push es
        mov cl, 9
        int 0xE0
        pop es
        pop bp
        pop di
        pop si
        pop cx
        pop bx
        pop ax
        ret

putc:   push ax                 ; AL
        push bx
        push cx
        push dx
        push si
        push di
        push es
        mov dl, al
        mov cl, 2
        int 0xE0
        pop es
        pop di
        pop si
        pop dx
        pop cx
        pop bx
        pop ax
        ret

crlf:   push dx
        mov dx, m_crlf
        call print
        pop dx
        ret

hex4:   push ax                 ; AX
        mov al, ah
        call hex2
        pop ax
hex2:   push ax
        push cx
        mov cl, 4
        shr al, cl
        call .n
        pop cx
        pop ax
        push ax
        and al, 0x0F
        call .n
        pop ax
        ret
.n:     add al, '0'
        cmp al, '9'
        jbe putc
        add al, 7
        jmp putc

dec5:   push bx                 ; AX in decimal
        push cx
        push dx
        mov bx, 10
        xor cx, cx
.d:     xor dx, dx
        div bx
        push dx
        inc cx
        test ax, ax
        jnz .d
.p:     pop ax
        add al, '0'
        call putc
        loop .p
        pop dx
        pop cx
        pop bx
        ret

prserver:                       ; IP address and port of the server
        mov si, server
        mov cx, 4
.b:     lodsb
        xor ah, ah
        call dec5
        mov al, '.'
        cmp cx, 1
        jne .c
        mov al, ':'
.c:     call putc
        loop .b
        mov ax, [sport]
        call dec5
        jmp crlf

; ---- data --------------------------------------------------------------------

ELEN     equ 200
PACKETS  equ 500
ECHOPORT equ 7013

        db "W53CONF:"           ; scripts/patch-w53.py finds the block by this
conf:   db 0x02, 0, 0x54, 0x44, 0x53, 0x01      ; own MAC address
        db 192, 168, 0, 53      ; own IP address
        db 255, 255, 255, 0     ; mask
        db 192, 168, 0, 1       ; gateway
port:   dw 7012                 ; own UDP port
server: db 192, 168, 0, 22      ; IP address of tdfsd
sport:  dw 7011                 ; its UDP port
base:   dw 0x300                ; I/O base of the card

hello:  times 6 db 0xFF         ; Ethernet frame with a HELLO, version 1
        times 6 db 0
        db 0x88, 0xB5
        dw 8                    ; payload length
        db 3, 0                 ; HELLO, asks for an answer
        db 1, 0                 ; version 1
        dw 0x0100               ; node
        db "W53T"               ; boot id
hellen  equ $ - hello

patterns:
        dw 0x0000, 0xFFFF, 0x5555, 0xAAAA, 0x00FF, 0xFF00, 0x0F0F, 0xF0F0
        dw 0x0001, 0x0002, 0x0004, 0x0008, 0x0010, 0x0020, 0x0040, 0x0080
        dw 0x0100, 0x0200, 0x0400, 0x0800, 0x1000, 0x2000, 0x4000, 0x8000
patend:

bad:    dw 0
abad:   dw 0
left:   dw 0
seed:   dw 0
lost:   dw 0
wrong:  dw 0
tries:  db 0
sent:   db 0

m_title: db 13, 10, "W53TEST - S-100 Ethernet card (WIZnet W5300) at I/O address $"
m_crlf:  db 13, 10, "$"
m_mr:    db "Mode register $"
m_id:    db " (3C01 is right), chip id $"
m_idok:  db "1. The chip answers.", 13, 10, "$"
m_data:  db "2. The data and address lines are good.", 13, 10, "$"
m_srv:   db "   Looking for tdfsd at $"
m_srvok: db "3. tdfsd answers.", 13, 10, "$"
m_echo:  db "4. Datagrams there and back: $"
m_lost:  db ", lost $"
m_wrong: db ", wrong $"
m_noecho: db "4. Not done: no answer from w53echo.py. Start it on the Linux machine and", 13, 10
         db "   run W53TEST again. The card is not proved good without this part.", 13, 10, "$"
m_pass:  db "The card is good.", 13, 10, "$"
m_fail:  db "W53TEST failed.", 13, 10, "$"
e_none:  db "All bits read 1: no card at this address. Check the address switches, the", 13, 10
         db "card's 8/16-bit jumper and that the card is seated.", 13, 10, "$"
e_id:    db "Something answers, but the chip id must be 5300. Compare the bits: one that", 13, 10
         db "never changes is an open or shorted data line.", 13, 10, "$"
e_data:  db "Wrong bits (as a mask, high byte = even port): $"
e_data2: db 13, 10, "Check those data lines, the bus buffers and the slot.", 13, 10, "$"
e_addr:  db "Registers are mixed up: check the address lines A0 to A2.", 13, 10, "$"
e_open:  db "The chip did not open its UDP socket.", 13, 10, "$"
e_nosend: db "The chip got no answer to ARP: no machine with that address answers on the", 13, 10
         db "network. Check the cable, the link light and the addresses.", 13, 10, "$"
e_srv:   db "No answer from tdfsd. Check that it runs, has the line ether = udp:... with", 13, 10
         db "this port, and that no firewall is in the way.", 13, 10, "$"
e_echo:  db "Data was damaged on the way. Move the card to the slot next to the CPU.", 13, 10
         db "Don't use the card for files before this test passes.", 13, 10, "$"
e_lossy: db "Too many datagrams were lost: check the cable and the network.", 13, 10, "$"

        align 2, db 0
rxhdr:  times 8 db 0
txb:    times ELEN + 8 db 0
rxb:    times 1480 db 0
