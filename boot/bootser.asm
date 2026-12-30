; bootser.asm - TurboDOS serial network boot sector for a PC (QEMU isapc).
;
; Loaded by the BIOS at 0000:7C00 from a floppy image. Its first sector reads
; all 4 sectors of the loader to 9000:0000 and jumps there. It then
; downloads OSSLAVEx.SYS from tdfsd over COM2 using the link protocol in
; docs/link-protocol.md and the TurboDOS slave download exchange,
; stores the records from 0050:0000 upward and jumps to 0050:0000 with AL =
; system drive.
;
; Build: nasm -f bin -o bootser.bin bootser.asm  (-DSUFX="'N'" for OSSLAVEN.SYS)
;
; With -DNE2K the same loader downloads over an NE2000 card at NEBASE
; (default 0x300) instead of COM2: link frames go in raw Ethernet frames
; (EtherType 0x88B5, see docs/link-protocol.md "Ethernet"), to the
; broadcast address until tdfsd answers. That is BOOTNE (tdosbootE.img).
;
; Patch points (fixed offsets at the end of the 2 KB image):
;   SUFFIX  download suffix character (default 'Q')
;   COMBASE I/O base of the link UART (default 0x2F8 = COM2)
;   NEBASE  I/O base of the NE2000 (NE2K build, default 0x300)
;           (W5300 build: the card, and see below)
;
; With -DW5300 it downloads over the S-100 Ethernet card with a WIZnet W5300
; (docs/w5300.md), in the same frames inside UDP datagrams to tdfsd. That is
; BOOTW53 (tdosbootW53.img), which loads OSSLAVE5.SYS. The addresses are patch
; points, all at fixed offsets of the 2 KB image: 2012 MAC (6 bytes), 2018 IP,
; 2022 mask, 2026 gateway (4 each), 2030 own UDP port (word), 2032 IP and
; 2036 UDP port of tdfsd, 2038 I/O base of the card; scripts/patch-w53.py sets
; them. CKTW53 takes the addresses over from the chip (W5TAKE).
;
; With -DVIRTIO it downloads over a legacy virtio-net PCI device (QEMU
; -machine pc, virtio-net-pci,disable-modern=on) found with the PCI BIOS, in
; the same Ethernet frames. Its rings sit at physical 0x70000 to 0x7FFFF,
; laid out for the queue size the device reports (up to 1024 entries; QEMU 10
; gives 1024, older versions 256), its buffers at 0x86000 to 0x888FF, and
; the device is reset before the jump to the system. That is
; BOOTVE (tdosbootW.img), which loads OSSLAVEV.SYS.
;
; With -DUNDI it is a PXE network boot program (NBP), not a boot sector:
; a PXE boot ROM (or iPXE, or pxelinux) loads it at 0000:7C00 with the
; ROM's UNDI driver still resident, and it downloads OSSLAVEU.SYS over
; that UNDI stack, in the same Ethernet frames. It finds the PXE API from
; the !PXE pointer the ROM leaves on the stack (or INT 1Ah AX=5650h),
; copies itself to 1800:0000 (the UNDI stack sits at the top of base
; memory, where the other builds run), receives by polling
; PXENV_UNDI_ISR with the NIC's IRQ masked, sends with
; PXENV_UNDI_TRANSMIT (P_UNKNOWN: we build the Ethernet header), and
; writes its messages to the screen. That is BOOTUND (bootund.0).

        bits 16
        cpu 8086
        org 0

FLAG    equ 0x7E
ESC     equ 0x7D
F_DATA  equ 1
F_ACK   equ 2
F_HELLO equ 3
F_PING  equ 4
F_PONG  equ 5

%ifdef UNDI
RUNSEG  equ 0x1800              ; below the UNDI stack at the top of base memory
%else
RUNSEG  equ 0x9000              ; where we run
%endif
LOADSEG equ 0x0050              ; where the OS is loaded
RXB     equ 0x1000              ; receive buffer (in RUNSEG, after the code)
TXB     equ 0x0F00              ; transmit buffer (in RUNSEG, after the code)
EFB     equ 0x1200              ; Ethernet frame buffer (NE2K, VIRTIO, UNDI)

%ifdef NE2K
%define ETHER
%endif
%ifdef W5300
%define ETHER
%endif
%ifdef UNDI
%define ETHER
UTXB    equ 0x1800              ; Ethernet frame being sent (UNDI)
EFBMAX  equ 0x0600              ; bytes kept of a received frame (UNDI)
%endif
%ifdef VIRTIO
%define ETHER
VRXQSEG equ 0x7000              ; receive queue: desc, avail [rxavo], used [rxuso]
VTXQSEG equ 0x7800              ; transmit queue: desc, avail [txavo], used [txuso]
VRXBSEG equ 0x8600              ; VRXN receive buffers of 2 KB (physical 0x86000)
VTXBSEG equ 0x8800              ; one transmit buffer (physical 0x88000)
VRXN    equ 4
VHDR    equ 10                  ; virtio-net header in front of each frame
%endif
STACK   equ 0xFFFE

start:
%ifdef UNDI
        ; PXE NBP entry: CS:IP = 0000:7C00, ES:BX = PXENV+, [SS:SP+4] = !PXE
        cli
        mov bp, sp
        push word [ss:bp + 6]   ; !PXE segment
        push word [ss:bp + 4]   ; !PXE offset
        push es                 ; PXENV+ segment
        push bx                 ; PXENV+ offset
        xor ax, ax
        mov ds, ax
        mov si, 0x7C00
        mov ax, RUNSEG
        mov es, ax
        xor di, di
        mov cx, 1024            ; all 2 KB of us
        cld
        rep movsw
        jmp RUNSEG:moved_undi
%else
        ; read our 4 sectors (this one included) to 9000:0000, DL = boot drive
        mov ax, RUNSEG
        mov es, ax
        xor bx, bx
.rd:    mov ax, 0x0204          ; read 4 sectors
        mov cx, 0x0001          ; cylinder 0, sector 1
        xor dh, dh              ; head 0
        int 0x13
        jc .rd
        jmp RUNSEG:moved
%endif

        times 510 - ($ - $$) db 0
        dw 0xAA55               ; end of the boot sector proper

%ifdef UNDI
moved_undi:
        mov ax, cs
        mov ds, ax
        pop word [pxenv]        ; still on the ROM's stack
        pop word [pxenv + 2]
        pop word [bangpxe]
        pop word [bangpxe + 2]
        mov es, ax
        mov ss, ax
        mov sp, STACK
        cld
        sti
        call undi_init
        jmp hello
%endif

moved:
        mov ax, cs
        mov ds, ax
        mov es, ax
        mov ss, ax
        mov sp, STACK
        cld
        sti

        ; COM1: 115200 8N1 for messages, link UART: same, FIFOs on
        mov dx, 0x3F8
        call uart_init
%ifdef NE2K
        call ne_init
%elifdef W5300
        call w5_init
%elifdef VIRTIO
        call vio_init
%else
        mov dx, [COMBASE]
        call uart_init
%endif

hello:
        mov si, msg_hello
        call puts

        ; HELLO seq 0: version 1, flags 0, node 0x0100, boot id = BIOS ticks
        mov di, TXB
        mov ax, F_HELLO         ; type 3, seq 0
        stosw
        mov ax, 0x0001          ; version 1, flags 0
        stosw
        mov ax, 0x0100          ; our node
        stosw
        xor al, al              ; boot id: CMOS seconds/minutes, PIT count
        out 0x70, al
        in al, 0x71
        mov ah, al
        mov al, 2
        out 0x70, al
        in al, 0x71
        stosw
        xor al, al
        out 0x43, al
        in al, 0x40
        mov ah, al
        in al, 0x40
        stosw
        mov cx, 10
        call send_frame

        ; request: DATA seq, MSGLEN 12 to 0x0101 from 0x0100, body = suffix
        mov word [loadseg], LOADSEG

next_request:
        mov di, TXB
        mov al, F_DATA
        stosb
        mov al, [txseq]
        stosb
        mov si, req_template
        mov cx, 11
        rep movsb
        mov al, [SUFFIX]
        stosb
        mov cx, 2 + 12
        call send_frame
        call ticks
        mov [deadline], ax

wait_reply:
        call recv_frame         ; CF=1: timeout, else CX = length incl. type/seq
        jc next_request         ; resend the same request
        mov al, [RXB]
        cmp al, F_PING
        jne .notping
        mov word [TXB], F_PONG
        mov cx, 2
        call send_frame
        jmp wait_reply
.notping:
        cmp al, F_DATA
        jne wait_reply
        ; ACK every DATA frame
        mov ah, [RXB + 1]
        mov al, F_ACK
        mov [TXB], ax
        push cx
        mov cx, 2
        call send_frame
        pop cx
        mov al, [RXB + 1]
        cmp al, [lastrx]
        je wait_reply           ; duplicate
        mov [lastrx], al
        xor byte [txseq], 1     ; the reply answers our request

        mov al, [RXB + 2]       ; MSGLEN
        cmp al, 0x8B
        jne .done
        ; store the 128-byte record and ask for the next one
        mov si, RXB + 2 + 11
        mov ax, [loadseg]
        mov es, ax
        xor di, di
        mov cx, 64
        rep movsw
        push ds
        pop es
        add word [loadseg], 8
        mov al, '.'
        call putc1
        jmp next_request

.done:
        cmp al, 12
        jne wait_reply
        mov si, msg_go
        call puts
        mov al, [RXB + 2 + 11]  ; system drive
        xor ah, ah
        cmp word [loadseg], LOADSEG
        je fail
%ifdef VIRTIO
        push ax
        mov al, 0               ; reset: the device stops using our rings
        call vstatw
        pop ax
%endif
%ifdef UNDI
        ; hand the PXE API to the system (CKTUND) in the BIOS
        ; inter-application area 0040:00F0: "UNDI", entry, convention, IRQ
        push ax
        xor ax, ax
        mov es, ax
        mov word [es:0x4F0], 'UN'
        mov word [es:0x4F2], 'DI'
        mov ax, [pxeentry]
        mov [es:0x4F4], ax
        mov ax, [pxeentry + 2]
        mov [es:0x4F6], ax
        mov al, [pxesp]
        mov [es:0x4F8], al
        mov al, [nicirq]
        mov [es:0x4F9], al
        pop ax
%endif
        jmp LOADSEG:0

fail:
        mov si, msg_fail
        call puts
.h:     hlt
        jmp .h

; ---- UART ---------------------------------------------------------------

uart_init:                      ; DX = base
        add dx, 3
        mov al, 0x80
        out dx, al              ; DLAB
        sub dx, 3
        mov al, 1
        out dx, al              ; divisor 1 = 115200
        inc dx
        dec ax
        out dx, al              ; DLM 0 / IER 0 after DLAB off
        add dx, 2
        mov al, 0x03
        out dx, al              ; LCR 8N1
        dec dx
        mov al, 0xC7            ; RX trigger 14: QEMU delivers 14 bytes per pass
        out dx, al              ; FCR: enable and clear FIFOs
        add dx, 2
        mov al, 0x03
        out dx, al              ; MCR: DTR, RTS
        ret

putc1:                          ; AL to COM1 (UNDI: to the screen)
%ifdef UNDI
        push ax
        push bx
        mov ah, 0x0E
        xor bx, bx
        int 0x10
        pop bx
        pop ax
        ret

puthex:                         ; AL as two hex digits on the screen
        push ax
        push cx
        mov ah, al
        mov cl, 4
        shr al, cl
        call .n
        mov al, ah
        and al, 0x0F
        call .n
        pop cx
        pop ax
        ret
.n:     add al, '0'
        cmp al, '9'
        jbe .p
        add al, 7
.p:     jmp putc1
%else
        push dx
        mov dx, 0x3F8
        call uart_put
        pop dx
        ret
%endif

puts:                           ; SI = 0-terminated string to COM1
        lodsb
        test al, al
        jz .r
        call putc1
        jmp puts
.r:     ret

uart_put:                       ; AL to UART at DX (base)
        push ax
        add dx, 5
.w:     in al, dx
        test al, 0x20
        jz .w
        sub dx, 5
        pop ax
        out dx, al
        ret

%ifndef ETHER
link_put:                       ; AL to the link UART
        push dx
        mov dx, [COMBASE]
        call uart_put
        pop dx
        ret

put_stuffed:                    ; AL, stuffed
        cmp al, FLAG
        je .e
        cmp al, ESC
        jne link_put
.e:     push ax
        mov al, ESC
        call link_put
        pop ax
        xor al, 0x20
        jmp link_put

%endif

; ---- frames ---------------------------------------------------------------

crc16:                          ; SI = data, CX = length -> BX = CRC
        mov bx, 0xFFFF
.b:     lodsb
        xor bh, al
        mov ah, 8
.i:     shl bx, 1
        jnc .n
        xor bx, 0x1021
.n:     dec ah
        jnz .i
        loop .b
        ret

%ifndef ETHER
send_frame:                     ; TXB, CX = length without CRC
        push cx
        mov si, TXB
        call crc16
        pop cx
        mov al, FLAG
        call link_put
        mov si, TXB
.l:     lodsb
        call put_stuffed
        loop .l
        mov al, bh
        call put_stuffed
        mov al, bl
        call put_stuffed
        mov al, FLAG
        jmp link_put

%endif

ticks:                          ; AX = BIOS tick count low word
        push ds
        xor ax, ax
        mov ds, ax
        mov ax, [0x46C]
        pop ds
        ret

%ifdef NE2K
; ---- NE2000 (DP8390), polled, byte-wide remote DMA ------------------------

NE_TXPG equ 0x40
NE_RXST equ 0x46
NE_RXSP equ 0x80

ne_out:                         ; register BL := AL
        push dx
        mov dx, [NEBASE]
        add dl, bl
        out dx, al
        pop dx
        ret

ne_in:                          ; AL := register BL
        push dx
        mov dx, [NEBASE]
        add dl, bl
        in al, dx
        pop dx
        ret

ne_tab:                         ; register, value pairs, 0xFF ends
        db 0x00, 0x21, 0x0E, 0x48, 0x0A, 0, 0x0B, 0, 0x0C, 0x20, 0x0D, 0x02
        db 0x04, NE_TXPG, 0x01, NE_RXST, 0x03, NE_RXST, 0x02, NE_RXSP
        db 0x07, 0xFF, 0x0F, 0
        db 0x08, 0, 0x09, 0, 0x0A, 12, 0x0B, 0, 0x00, 0x0A, 0xFF
ne_tab2:
        db 0x00, 0x22, 0x0C, 0x04, 0x0D, 0x00, 0x07, 0xFF, 0xFF

ne_set:                         ; SI = table
        lodsb
        cmp al, 0xFF
        je .r
        mov bl, al
        lodsb
        call ne_out
        jmp ne_set
.r:     ret

ne_init:
        mov dx, [NEBASE]
        add dx, 0x1F
        in al, dx
        out dx, al              ; reset
        mov cx, 0x4000
.w:     mov bl, 7
        call ne_in
        test al, 0x80
        jnz .rd
        loop .w
.rd:    mov si, ne_tab
        call ne_set
        mov dx, [NEBASE]        ; station address from the PROM
        add dx, 0x10
        mov di, mymac
        mov cx, 6
.p:     in al, dx
        stosb
        in al, dx
        loop .p
        mov bl, 7
        mov al, 0x40
        call ne_out
        mov bl, 0
        mov al, 0x61            ; page 1
        call ne_out
        mov si, mymac
        mov bl, 1
.pa:    lodsb
        call ne_out
        inc bl
        cmp bl, 7
        jb .pa
.ma:    xor al, al              ; MAR0-7 (registers 8-15)
        call ne_out
        inc bl
        cmp bl, 16
        jb .ma
        mov bl, 7               ; CURR
        mov al, NE_RXST + 1
        call ne_out
        mov si, ne_tab2
        jmp ne_set

ne_dma:                         ; AX = card address, CX = count, BH = command
        push ax
        mov bl, 0x0A
        mov al, cl
        call ne_out
        mov bl, 0x0B
        mov al, ch
        call ne_out
        pop ax
        push ax
        mov bl, 0x08
        call ne_out
        mov bl, 0x09
        mov al, ah
        call ne_out
        mov bl, 0
        mov al, bh
        call ne_out
        pop ax
        mov dx, [NEBASE]
        add dx, 0x10
        ret

ne_dmaend:
        mov bl, 0
        mov al, 0x22
        call ne_out
        mov bl, 7
        mov al, 0x40
        jmp ne_out

send_frame:                     ; TXB (type, seq, payload), CX = its length
        mov di, EFB
        mov si, peermac
        movsw
        movsw
        movsw
        mov si, mymac
        movsw
        movsw
        movsw
        mov ax, 0xB588          ; EtherType 0x88B5
        stosw
        mov ax, cx
        sub ax, 2
        stosw                   ; payload length
        mov si, TXB
        rep movsb
        mov cx, di
        sub cx, EFB
        cmp cx, 60
        jae .l
        mov cx, 60
.l:     push cx
        mov ax, NE_TXPG * 256
        mov bh, 0x12            ; remote write
        call ne_dma
        pop cx
        push cx
        mov si, EFB
.o:     lodsb
        out dx, al
        loop .o
        mov cx, 0x400
.dw:    mov bl, 7
        call ne_in
        test al, 0x40
        jnz .dd
        loop .dw
.dd:    call ne_dmaend
        pop cx
        mov bl, 0x04
        mov al, NE_TXPG
        call ne_out
        mov bl, 0x05
        mov al, cl
        call ne_out
        mov bl, 0x06
        mov al, ch
        call ne_out
        mov bl, 0
        mov al, 0x26            ; transmit
        call ne_out
        mov bl, 7
        mov al, 0x0A
        jmp ne_out

recv_frame:                     ; -> RXB, CX = length (type, seq, payload); CF=1 timeout
.get:   call ticks
        sub ax, [deadline]
        cmp ax, 18              ; about one second
        jb .poll
        call ticks
        mov [deadline], ax
        stc
        ret
.poll:  mov bl, 0
        mov al, 0x62            ; page 1 for CURR
        call ne_out
        mov bl, 7
        call ne_in
        mov ah, al
        mov bl, 0
        mov al, 0x22
        call ne_out
        cmp ah, [nxtpkt]
        je .get
        mov ah, [nxtpkt]        ; ring header: status, next page, length
        xor al, al
        mov cx, 4
        mov bh, 0x0A
        call ne_dma
        mov di, rxhdr
        mov cx, 4
.h:     in al, dx
        stosb
        loop .h
        call ne_dmaend
        mov cx, [rxhdr + 2]
        sub cx, 4
        cmp cx, 18 + 200
        jbe .n
        mov cx, 18 + 200
.n:     push cx
        mov ah, [nxtpkt]
        mov al, 4
        mov bh, 0x0A
        call ne_dma
        pop cx
        push cx
        mov di, EFB
.r:     in al, dx
        stosb
        loop .r
        call ne_dmaend
        mov al, [rxhdr + 1]     ; free the ring up to the next frame
        mov [nxtpkt], al
        dec al
        cmp al, NE_RXST
        jae .b
        mov al, NE_RXSP - 1
.b:     mov bl, 3
        call ne_out
        pop cx
        cmp cx, 18
        jb .get
        cmp word [EFB + 12], 0xB588
        jne .get
        mov ax, [EFB + 14]
        add ax, 18
        cmp ax, cx
        ja .get
        cmp word [EFB + 14], 200 - 2
        ja .get
        call for_me             ; only frames sent to our own address
        jne .get
        mov si, EFB + 6         ; learn tdfsd's address
        mov di, peermac
        movsw
        movsw
        movsw
        mov cx, [EFB + 14]
        add cx, 2               ; type, seq, payload
        mov si, EFB + 16
        mov di, RXB
        push cx
        rep movsb
        pop cx
        clc
        ret

%elifdef W5300
; ---- WIZnet W5300, polled, 8-bit indirect access --------------------------------

W5MRL   equ 0x01                ; indirect mode; high byte 0x3C: data hold on
W5AR    equ 2                   ; register address; +4 is the data
W5PKT   equ 18 + 200            ; bytes kept of a datagram

w5_ar:                          ; select register BX -> DX = data port
        push ax
        mov dx, [W5BASE]
        add dx, W5AR
        mov al, bh
        out dx, al
        inc dx
        mov al, bl
        out dx, al
        inc dx
        pop ax
        ret

w5_out:                         ; register BX := AX
        call w5_ar
        xchg al, ah
        out dx, al
        inc dx
        xchg al, ah
        out dx, al
        ret

w5_in:                          ; AX := register BX
        call w5_ar
        in al, dx
        mov ah, al
        inc dx
        in al, dx
        ret

w5_put:                         ; CX words at SI to the registers from BX on
        lodsw
        xchg al, ah
        call w5_out
        inc bx
        inc bx
        loop w5_put
        ret

w5_cmd:                         ; socket 0 command AX
        mov bx, 0x202
        call w5_out
.w:     call w5_in
        test al, al
        jnz .w
        ret

w5_open:                        ; (re)open socket 0 as UDP, FIFOs empty
        mov ax, 0x10
        call w5_cmd
        mov bx, 0x204           ; Sn_IMR: Sn_IR shows what is enabled here
        mov ax, 0x1F
        call w5_out
        mov bx, 0x206
        call w5_out
        mov bx, 0x200
        mov ax, 2
        call w5_out
        mov bx, 0x20A
        mov ax, [W5PORT]
        call w5_out
        mov ax, 1
        jmp w5_cmd

w5_mode:                        ; indirect mode, then ZF=1 if the chip answers
        mov dx, [W5BASE]
        mov al, 0x3C
        out dx, al
        inc dx
        mov al, W5MRL
        out dx, al
        mov bx, 0xFE
        call w5_in
        cmp ax, 0x5300
        ret

w5_init:
        call ticks
        mov di, ax
.id:    call w5_mode            ; after power-up the chip takes a moment
        je .ok
        call ticks
        sub ax, di
        cmp ax, 18
        jb .id
        mov si, msg_nocard
        call puts
        jmp $
.ok:    mov al, 0x80            ; reset
        mov dx, [W5BASE]
        inc dx
        out dx, al
.r:     in al, dx
        test al, 0x80
        jnz .r
.m:     call w5_mode
        jne .m
        mov bx, 4               ; IMR: /INT idle
        xor ax, ax
        call w5_out
        mov bx, 0x08            ; our MAC address
        mov si, mymac
        mov cx, 3
        call w5_put
        mov bx, 0x18            ; IP address
        mov si, W5IP
        mov cl, 2
        call w5_put
        mov bx, 0x14            ; mask
        mov cl, 2
        call w5_put
        mov bx, 0x10            ; gateway
        mov cl, 2
        call w5_put
        jmp w5_open

send_frame:                     ; TXB (type, seq, payload), CX = its length
        cmp byte [txpend], 0
        je .go
        push cx
        call ticks
        mov di, ax
.w:     mov bx, 0x206           ; the last SEND: SEND_OK or TIMEOUT (no ARP
        call w5_in              ; answer)
        test al, 0x18
        jnz .ir
        call ticks
        sub ax, di
        cmp ax, 90
        jb .w
.ir:    push ax
        mov ax, 0x18            ; clear them
        call w5_out
        pop ax
        test al, 0x10
        jnz .ok
        call w5_open            ; drop what was not sent
.ok:    pop cx
.go:    mov di, EFB
        mov si, peermac
        movsw
        movsw
        movsw
        mov si, mymac
        movsw
        movsw
        movsw
        mov ax, 0xB588          ; EtherType 0x88B5
        stosw
        mov ax, cx
        sub ax, 2
        stosw                   ; payload length
        mov si, TXB
        rep movsb
        mov cx, di
        sub cx, EFB
        cmp cx, 60
        jae .l
        mov cx, 60
.l:     push cx
        mov bx, 0x212           ; to tdfsd
        mov ax, [PEERPT]
        call w5_out
        mov bx, 0x214
        mov si, PEERIP
        mov cx, 2
        call w5_put
        pop cx
        push cx
        inc cx
        shr cx, 1
        mov si, EFB
        mov bx, 0x22E           ; transmit FIFO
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
        mov byte [txpend], 1
        mov ax, 0x20            ; SEND
        jmp w5_cmd

w5_rd:                          ; CX words of the receive FIFO to DI
        mov bx, 0x230
        call w5_ar
.r:     in al, dx
        stosb
        inc dx
        in al, dx
        stosb
        dec dx
        loop .r
        ret

recv_frame:                     ; -> RXB, CX = length (type, seq, payload); CF=1 timeout
.get:   call ticks
        sub ax, [deadline]
        cmp ax, 18              ; about one second
        jb .poll
        call ticks
        mov [deadline], ax
        stc
        ret
.bad:   call w5_open            ; out of step: empty the FIFO
        jmp .get
.poll:  mov bx, 0x22A           ; bytes received
        call w5_in
        test ax, ax
        jz .get
        mov di, rxhdr           ; IP address, port, length
        mov cx, 4
        call w5_rd
        mov cx, [rxhdr + 6]
        xchg cl, ch
        cmp cx, W5PKT           ; tdfsd sends nothing longer
        ja .bad
        cmp cx, 18
        jb .bad
        push cx
        inc cx
        shr cx, 1
        mov di, EFB
        call w5_rd
        mov ax, 0x40            ; RECV: done with it
        call w5_cmd
        pop cx
        mov si, rxhdr           ; from tdfsd?
        mov di, PEERIP
        cmpsw
        jne .get
        cmpsw
        jne .get
        cmp word [EFB + 12], 0xB588
        jne .get
        mov ax, [EFB + 14]
        add ax, 18
        cmp ax, cx
        ja .get
        call for_me             ; only frames sent to our own address
        jne .get
        mov si, EFB + 6         ; learn tdfsd's address
        mov di, peermac
        movsw
        movsw
        movsw
        mov cx, [EFB + 14]
        add cx, 2               ; type, seq, payload
        mov si, EFB + 16
        mov di, RXB
        push cx
        rep movsb
        pop cx
        clc
        ret

%elifdef VIRTIO
; ---- legacy virtio-net, polled -----------------------------------------------

vstatw:                         ; device status := AL
        mov dx, [vbase]
        add dx, 0x12
        out dx, al
        ret

vnote:                          ; notify queue AX
        mov dx, [vbase]
        add dx, 0x10
        out dx, ax
        ret

qsetup:                         ; queue BX at paragraph AX (8 pages, cleared)
        mov es, ax              ; -> AX = size N - 1, CX = avail ring offset,
        push ax                 ; DX = used ring offset; CF=1 if N is not a
        xor di, di              ; power of 2 from 1 to 1024
        mov cx, 0x4000
        xor ax, ax
        rep stosw
        push ds
        pop es
        mov dx, [vbase]
        add dx, 0x0E            ; queue select
        mov ax, bx
        out dx, ax
        mov dx, [vbase]
        add dx, 0x0C            ; queue size
        in ax, dx
        mov cx, ax
        dec cx
        cmp cx, 1023
        ja .bad
        test cx, ax
        jnz .bad
        pop ax
        mov al, ah              ; page number
        xor ah, ah
        mov dx, [vbase]
        add dx, 0x08
        out dx, ax
        mov ax, cx              ; N - 1
        inc cx
        shl cx, 1               ; 2N
        mov dx, cx
        shl cx, 1
        shl cx, 1
        shl cx, 1               ; 16N: the avail ring follows the descriptors
        add dx, cx
        add dx, 6 + 0x0FFF      ; and the used ring starts on the next page
        and dx, 0xF000
        clc
        ret
.bad:   pop ax
        stc
        ret

vrxpost:                        ; post receive descriptor BX
        push es
        mov ax, VRXQSEG
        mov es, ax
        mov di, [rxavl]
        and di, [rxmask]
        shl di, 1
        add di, [rxavo]
        mov [es:di + 4], bx
        inc word [rxavl]
        mov ax, [rxavl]
        mov di, [rxavo]
        mov [es:di + 2], ax
        pop es
        ret

vio_init:
        mov ax, 0xB102          ; PCI BIOS: find 1AF4:1000
        mov cx, 0x1000
        mov dx, 0x1AF4
        xor si, si
        int 0x1A
        jc .no
        push bx
        mov ax, 0xB109          ; BAR 0
        mov di, 0x10
        int 0x1A
        and cx, 0xFFFC
        mov [vbase], cx
        pop bx
        push bx
        mov ax, 0xB109          ; command: I/O space, bus master
        mov di, 4
        int 0x1A
        or cx, 5
        pop bx
        mov ax, 0xB10C
        mov di, 4
        int 0x1A
        push ds
        pop es
        mov al, 0
        call vstatw
        mov al, 1
        call vstatw
        mov al, 3
        call vstatw
        mov dx, [vbase]         ; features: only the MAC
        in ax, dx
        and ax, 0x0020
        add dx, 4
        out dx, ax
        mov ax, VRXQSEG
        xor bx, bx
        call qsetup
        jc .no
        mov [rxmask], ax
        mov [rxavo], cx
        mov [rxuso], dx
        mov ax, VTXQSEG
        mov bx, 1
        call qsetup
        jc .no
        mov [txmask], ax
        mov [txavo], cx
        mov [txuso], dx
        mov dx, [vbase]         ; our MAC address
        add dx, 0x14
        mov di, mymac
        mov cx, 6
.m:     in al, dx
        stosb
        inc dx
        loop .m
        xor bx, bx              ; receive buffers
.rb:    mov ax, VRXQSEG
        mov es, ax
        mov di, bx
        mov cl, 4
        shl di, cl
        mov ax, bx              ; physical 0x86000 + BX * 0x800
        mov cl, 11
        shl ax, cl
        add ax, 0x6000
        mov [es:di], ax
        mov word [es:di + 2], 8
        xor ax, ax
        mov [es:di + 4], ax
        mov [es:di + 6], ax
        mov word [es:di + 8], 0x800
        mov [es:di + 10], ax
        mov word [es:di + 12], 2 ; device writes it
        mov [es:di + 14], ax
        push ds
        pop es
        call vrxpost
        inc bx
        cmp bx, VRXN
        jb .rb
        mov al, 7               ; driver ready
        call vstatw
        xor ax, ax
        call vnote
.no:    push ds
        pop es
        ret

send_frame:                     ; TXB (type, seq, payload), CX = its length
        mov ax, VTXBSEG
        mov es, ax
        xor di, di
        xor ax, ax              ; virtio-net header
        stosw
        stosw
        stosw
        stosw
        stosw
        mov si, peermac
        movsw
        movsw
        movsw
        mov si, mymac
        movsw
        movsw
        movsw
        mov ax, 0xB588          ; EtherType 0x88B5
        stosw
        mov ax, cx
        sub ax, 2
        stosw
        mov si, TXB
        rep movsb
        mov cx, di
        cmp cx, VHDR + 60
        jae .l
        mov cx, VHDR + 60
.l:     mov ax, VTXQSEG
        mov es, ax
        mov word [es:0], 0x8000 ; descriptor 0: physical 0x88000
        mov word [es:2], 8
        xor ax, ax
        mov [es:4], ax
        mov [es:6], ax
        mov [es:8], cx
        mov [es:10], ax
        mov [es:12], ax
        mov di, [txavl]
        and di, [txmask]
        shl di, 1
        add di, [txavo]
        mov [es:di + 4], ax
        inc word [txavl]
        mov ax, [txavl]
        mov di, [txavo]
        mov [es:di + 2], ax
        mov ax, 1
        call vnote
        call ticks
        mov bx, ax
        mov di, [txuso]
.w:     mov ax, [es:di + 2]     ; wait until the device has sent it
        cmp ax, [txavl]
        je .d
        call ticks
        sub ax, bx
        cmp ax, 9
        jb .w
.d:     push ds
        pop es
        ret

recv_frame:                     ; -> RXB, CX = length (type, seq, payload); CF=1 timeout
.get:   call ticks
        sub ax, [deadline]
        cmp ax, 18              ; about one second
        jb .poll
        call ticks
        mov [deadline], ax
        stc
        ret
.poll:  mov ax, VRXQSEG
        mov es, ax
        mov di, [rxuso]
        mov ax, [es:di + 2]     ; used idx
        push ds
        pop es
        cmp ax, [rxseen]
        je .get
        mov ax, VRXQSEG
        mov es, ax
        mov di, [rxseen]
        and di, [rxmask]
        mov cl, 3
        shl di, cl
        add di, [rxuso]
        mov bx, [es:di + 4]     ; buffer number
        mov dx, [es:di + 8]     ; bytes written
        inc word [rxseen]
        push ds
        pop es
        sub dx, VHDR
        jb .rp
        cmp dx, 18 + 200
        jbe .n
        mov dx, 18 + 200
.n:     mov ax, bx              ; buffer paragraph VRXBSEG + BX * 0x80
        mov cl, 7
        shl ax, cl
        add ax, VRXBSEG
        mov cx, dx
        mov si, VHDR
        mov di, EFB
        push ds
        mov ds, ax
        rep movsb
        pop ds
.rp:    push dx
        call vrxpost
        xor ax, ax
        call vnote
        pop cx
        cmp cx, 18
        jb .get
        cmp cx, 0xFFFF - VHDR
        ja .get
        cmp word [EFB + 12], 0xB588
        jne .get
        mov ax, [EFB + 14]
        add ax, 18
        cmp ax, cx
        ja .get
        cmp word [EFB + 14], 200 - 2
        ja .get
        call for_me             ; only frames sent to our own address
        jne .get
        mov si, EFB + 6         ; learn tdfsd's address
        mov di, peermac
        movsw
        movsw
        movsw
        mov cx, [EFB + 14]
        add cx, 2               ; type, seq, payload
        mov si, EFB + 16
        mov di, RXB
        push cx
        rep movsb
        pop cx
        clc
        ret

%elifdef UNDI
; ---- PXE UNDI (the boot ROM's driver), polled ---------------------------------

PXENV_UNDI_TRANSMIT     equ 0x0008
PXENV_UNDI_OPEN         equ 0x0006
PXENV_UNDI_CLOSE        equ 0x0007
PXENV_UNDI_INITIALIZE   equ 0x0003
PXENV_UNDI_SHUTDOWN     equ 0x0005
PXENV_STOP_BASE         equ 0x0076
PXENV_UNDI_SET_PACKET_FILTER equ 0x000B
PXENV_UNDI_GET_INFORMATION equ 0x000C
PXENV_UNDI_ISR          equ 0x0014
PXENV_UDP_CLOSE         equ 0x0031
ISR_START               equ 1   ; FuncFlag in
ISR_PROCESS             equ 2
ISR_GET_NEXT            equ 3
ISR_OURS                equ 0   ; FuncFlag out (after START)
ISR_DONE                equ 0   ; FuncFlag out (after PROCESS / GET_NEXT)
ISR_TRANSMIT            equ 2
ISR_RECEIVE             equ 3

; ZF=1 if ES:DI points at a "!PXE" structure
chk_bangpxe:
        mov ax, es
        or ax, di
        jz .no
        cmp word [es:di], '!P'
        jne .r
        cmp word [es:di + 2], 'XE'
.r:     ret
.no:    or sp, sp               ; ZF=0
        ret

undi_init:
        les di, [bangpxe]       ; the !PXE the ROM left on its stack
        call chk_bangpxe
        jz .bang
        mov ax, 0x5650          ; else ask: INT 1Ah, AX=5650h -> ES:BX = PXENV+
        int 0x1A
        jc .none
        cmp ax, 0x564E
        jne .none
        cmp word [es:bx], 'PX'
        jne .none
        push es
        push bx
        cmp word [es:bx + 6], 0x0201
        jb .rm
        les di, [es:bx + 0x28]  ; PXENV+ -> !PXE (PXE 2.1)
        call chk_bangpxe
        jnz .rm
        add sp, 4
        jmp .bang
.rm:    pop bx                  ; PXE 2.0: PXENV+ real-mode entry point
        pop es
        mov ax, [es:bx + 0x0A]
        mov [pxeentry], ax
        mov ax, [es:bx + 0x0C]
        mov [pxeentry + 2], ax
        mov byte [pxesp], 0
        jmp .api
.bang:  mov ax, [es:di + 0x10]  ; !PXE EntryPointSP
        mov [pxeentry], ax
        mov ax, [es:di + 0x12]
        mov [pxeentry + 2], ax
        mov byte [pxesp], 1
.api:   push ds
        pop es
        call clrpar             ; the ROM's UDP/TFTP is done with the card
        mov ax, PXENV_UDP_CLOSE
        call pxecall
        call clrpar
        mov ax, PXENV_UNDI_GET_INFORMATION
        call pxecall
        cmp word [upar], 0
        jne .none
        mov si, upar + 12       ; CurrentNodeAddress
        mov di, mymac
        movsw
        movsw
        movsw
        mov al, [upar + 4]      ; IntNumber
        mov [nicirq], al
        call maskirq            ; we poll: keep the ROM's ISR out of the way
        mov si, msg_irq         ; show IRQ and MAC
        call puts
        mov al, [nicirq]
        call puthex
        mov si, msg_mac
        call puts
        mov si, mymac
        mov cx, 6
.pm:    lodsb
        call puthex
        loop .pm
        call clrpar             ; the ROM leaves UNDI as it likes after its
        mov ax, PXENV_STOP_BASE ; TFTP: stop its base code and take UNDI
        call pxecall            ; through close, shutdown, initialize, open
        mov bx, 'C' + 256 * PXENV_UNDI_CLOSE
        call ustep
        mov bx, 'S' + 256 * PXENV_UNDI_SHUTDOWN
        call ustep
        mov bx, 'I' + 256 * PXENV_UNDI_INITIALIZE
        call ustep
        mov bx, 'O' + 256 * PXENV_UNDI_OPEN
        call ustep
        push ds
        pop es
        ret

.none:  push ds
        pop es
        mov si, msg_nopxe
        call puts
        jmp fail

ustep:  call clrpar             ; BH = opcode, BL = letter shown if it fails
        mov byte [upar + 4], 3  ; (OPEN: PktFilter directed + broadcast)
        mov al, bh
        xor ah, ah
        call pxecall
        cmp word [upar], 0
        je .r
        mov al, ' '
        call putc1
        mov al, bl
        call putc1
        mov al, [upar]
        call puthex
.r:     ret

maskirq:                        ; mask IRQ [nicirq] at the 8259s
        mov cl, [nicirq]
        cmp cl, 15
        ja .x
        mov ah, 1
        cmp cl, 8
        jae .s
        shl ah, cl
        in al, 0x21
        or al, ah
        out 0x21, al
        ret
.s:     sub cl, 8
        shl ah, cl
        in al, 0xA1
        or al, ah
        out 0xA1, al
.x:     ret

clrpar:                         ; zero the PXE parameter block
        push es
        push ds
        pop es
        mov di, upar
        mov cx, 32
        xor ax, ax
        rep stosw
        pop es
        ret

pxecall:                        ; AX = opcode, parameters in upar -> AX
        pushf                   ; the caller's interrupt flag comes back
        push bx
        push cx
        push dx
        push si
        push di
        push bp
        push es
        push ds
        cmp byte [pxesp], 1
        jne .rm
        push ds                 ; !PXE: segment, offset, opcode on the stack
        mov bx, upar
        push bx
        push ax
        call far [pxeentry]
        add sp, 6
        jmp .x
.rm:    mov bx, ax              ; PXENV+: BX = opcode, ES:DI = parameters
        push ds
        pop es
        mov di, upar
        call far [pxeentry]
.x:     pop ds
        pop es
        pop bp
        pop di
        pop si
        pop dx
        pop cx
        pop bx
        popf                    ; (some ROMs return with interrupts off)
        ret

; Run the UNDI interrupt service once: note a finished transmit, keep the
; first received frame in EFB (rxready, rxlen).
undi_service:
        push bx
        push cx
        push si
        push di
        call clrpar
        mov word [upar + 2], ISR_START
        cli                     ; START runs with interrupts off
        mov ax, PXENV_UNDI_ISR
        call pxecall
        sti
        cmp word [upar + 2], ISR_OURS
        jne .x
        mov word [upar + 2], ISR_PROCESS
        mov bx, 64              ; at most this many events per call
.l:     mov ax, PXENV_UNDI_ISR
        call pxecall
        mov ax, [upar + 2]
        cmp ax, ISR_DONE
        je .x
        cmp ax, ISR_TRANSMIT
        jne .r
        mov byte [txdone], 1
        jmp .n
.r:     cmp ax, ISR_RECEIVE
        jne .n
        cmp byte [rxready], 0
        jne .n                  ; one frame at a time; tdfsd resends
        mov cx, [upar + 4]      ; BufferLength
        cmp cx, EFBMAX
        jbe .c
        mov cx, EFBMAX
.c:     mov [rxlen], cx
        push ds
        pop es
        mov di, EFB
        push ds
        lds si, [upar + 10]     ; Frame
        rep movsb
        pop ds
        mov byte [rxready], 1
.n:     mov word [upar + 2], ISR_GET_NEXT
        dec bx
        jnz .l
.x:     push ds
        pop es
        pop di
        pop si
        pop cx
        pop bx
        ret

send_frame:                     ; TXB (type, seq, payload), CX = its length
        push ds
        pop es
        mov di, UTXB
        mov si, peermac
        movsw
        movsw
        movsw
        mov si, mymac
        movsw
        movsw
        movsw
        mov ax, 0xB588          ; EtherType 0x88B5
        stosw
        mov ax, cx
        sub ax, 2
        stosw
        mov si, TXB
        rep movsb
        mov cx, di
        sub cx, UTXB
        cmp cx, 60
        jae .l
        mov cx, UTXB + 60       ; pad to the Ethernet minimum
        sub cx, di
        xor al, al
        rep stosb
        mov cx, 60
.l:     mov [tbd], cx           ; ImmedLength
        mov word [tbd + 2], UTXB
        mov [tbd + 4], ds
        mov word [tbd + 6], 0   ; DataBlkCount
        call clrpar             ; Protocol P_UNKNOWN, XmitFlag 0, DestAddr 0
        mov word [upar + 8], tbd
        mov [upar + 10], ds
        mov byte [txdone], 0
        mov ax, PXENV_UNDI_TRANSMIT
        call pxecall
        cmp word [upar], 0
        je .ok
        mov al, '!'             ; the transmit was refused: show its status
        call putc1
        mov al, [upar]
        call puthex
        mov al, ' '
        call putc1
.ok:    call ticks              ; let it go before UTXB is reused
        mov bx, ax
        mov dx, 2000            ; and never wait for ever
.w:     call undi_service
        cmp byte [txdone], 0
        jne .d
        dec dx
        jz .d
        call ticks
        sub ax, bx
        cmp ax, 3
        jb .w
.d:     ret

recv_frame:                     ; -> RXB, CX = length (type, seq, payload); CF=1 timeout
.get:   call ticks
        sub ax, [deadline]
        cmp ax, 18              ; about one second
        jb .poll
        call ticks
        mov [deadline], ax
        stc
        ret
.poll:  call undi_service
        cmp byte [rxready], 0
        je .get
        mov byte [rxready], 0
        mov cx, [rxlen]
        cmp cx, 18
        jb .get
        cmp word [EFB + 12], 0xB588
        jne .get
        mov ax, [EFB + 14]
        add ax, 18
        cmp ax, cx
        ja .get
        cmp word [EFB + 14], 200 - 2
        ja .get
        push ds
        pop es
        call for_me             ; only frames sent to our own address
        jne .get
        mov si, EFB + 6         ; learn tdfsd's address
        mov di, peermac
        movsw
        movsw
        movsw
        mov cx, [EFB + 14]
        add cx, 2               ; type, seq, payload
        mov si, EFB + 16
        mov di, RXB
        push cx
        rep movsb
        pop cx
        clc
        ret

%endif

%ifdef ETHER
; ZF=1 if the frame in EFB is addressed to mymac. tdfsd always answers by
; unicast, so a broadcast (another slave's HELLO) is never taken for it.
for_me: mov si, EFB
        mov di, mymac
        mov cx, 3
        repe cmpsw
        ret
%else
recv_frame:                     ; -> RXB, CX = length without CRC; CF=1 timeout
        xor cx, cx              ; CX = bytes stored, -1 = not in a frame
        dec cx
        xor bp, bp              ; BP = escape flag
.get:   call ticks
        sub ax, [deadline]
        cmp ax, 18              ; about one second
        jb .poll
        call ticks
        mov [deadline], ax
        stc
        ret
.poll:  mov dx, [COMBASE]
        add dx, 5
        in al, dx
        test al, 1
        jz .get
        sub dx, 5
        in al, dx
        cmp al, FLAG
        jne .data
        cmp cx, 4
        jl .start
        cmp cx, 0x7FFF
        ja .start
        ; frame complete: check CRC
        push cx
        sub cx, 2
        mov si, RXB
        call crc16
        pop cx
        mov si, RXB
        add si, cx
        cmp bh, [si - 2]
        jne .start
        cmp bl, [si - 1]
        jne .start
        sub cx, 2
        clc
        ret
.start: xor cx, cx
        xor bp, bp
        jmp .get
.data:  cmp cx, 0xFFFF
        je .get                 ; not in a frame
        cmp al, ESC
        jne .st
        inc bp
        jmp .get
.st:    test bp, bp
        jz .st2
        xor al, 0x20
        xor bp, bp
.st2:   cmp cx, 200
        jae .get
        mov di, RXB
        add di, cx
        mov [di], al
        inc cx
        jmp .get

%endif

; ---- data -------------------------------------------------------------------

req_template:
        db 12                   ; MSGLEN
        dw 0x0101               ; MSGDID
        db 0                    ; MSGPID
        dw 0x0100               ; MSGSID
        dw 0                    ; MSGOID
        db 0                    ; MSGOPR
        db 0                    ; MSGLVL
        db 0                    ; MSGFCD

%ifdef NE2K
msg_hello: db 13, 10, "TurboDOS Ethernet boot", 0
%elifdef W5300
msg_hello: db 13, 10, "TurboDOS W5300 boot", 0
msg_nocard: db 13, 10, "No W5300 card", 0
%elifdef VIRTIO
msg_hello: db 13, 10, "TurboDOS virtio boot", 0
%elifdef UNDI
msg_hello: db 13, 10, "TurboDOS PXE UNDI boot", 0
msg_nopxe: db 13, 10, "No PXE stack (boot this from a PXE ROM or iPXE)", 13, 10, 0
msg_irq:   db 13, 10, "IRQ ", 0
msg_mac:   db " MAC ", 0
%else
msg_hello: db 13, 10, "TurboDOS serial boot", 0
%endif
msg_go:    db 13, 10, 0
msg_fail:  db " no system", 13, 10, 0

%ifdef ETHER
%ifndef W5300                   ; (there it is a patch point)
mymac:    times 6 db 0
%endif
peermac:  times 6 db 0xFF
%endif
%ifdef NE2K
nxtpkt:   db NE_RXST + 1
rxhdr:    times 4 db 0
%endif
%ifdef W5300
rxhdr:    times 8 db 0
txpend:   db 0                  ; 1 = a SEND to wait for
%endif
%ifdef VIRTIO
vbase:    dw 0
rxmask:   dw 0
rxavo:    dw 0
rxuso:    dw 0
txmask:   dw 0
txavo:    dw 0
txuso:    dw 0
rxseen:   dw 0
rxavl:    dw 0
txavl:    dw 0
%endif
%ifdef UNDI
pxenv:    dw 0, 0               ; PXENV+ (from the ROM)
bangpxe:  dw 0, 0               ; !PXE (from the ROM)
pxeentry: dw 0, 0               ; API entry: !PXE EntryPointSP or PXENV+ RM
pxesp:    db 0                  ; 1 = stack calling convention (!PXE)
nicirq:   db 0xFF               ; NIC IRQ from UNDI_GET_INFORMATION
rxready:  db 0                  ; EFB holds a received frame
txdone:   db 0                  ; the last transmit has completed
rxlen:    dw 0
upar:     times 64 db 0         ; parameter block for PXE calls
tbd:      times 16 db 0         ; transmit buffer descriptor
%endif
txseq:    db 0
lastrx:   db 0xFF
loadseg:  dw 0
deadline: dw 0

%ifdef W5300
        times 2012 - ($ - $$) db 0
mymac:   db 0x02, 0, 0x54, 0x44, 0x53, 0x01
W5IP:    db 192, 168, 0, 53
W5MASK:  db 255, 255, 255, 0
W5GW:    db 192, 168, 0, 1
W5PORT:  dw 7012
PEERIP:  db 192, 168, 0, 22
PEERPT:  dw 7011
%endif
        times 2038 - ($ - $$) db 0
%ifdef NE2K
NEBASE:  dw 0x300
%elifdef W5300
W5BASE:  dw 0x300
%else
         dw 0
%endif
COMBASE: dw 0x2F8
%ifndef SUFX
%define SUFX 'Q'
%endif
SUFFIX:  db SUFX
        times 2048 - ($ - $$) db 0
