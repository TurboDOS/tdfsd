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

RUNSEG  equ 0x9000              ; where we run
LOADSEG equ 0x0050              ; where the OS is loaded
RXB     equ 0x1000              ; receive buffer (in RUNSEG, after the code)
TXB     equ 0x0F00              ; transmit buffer (in RUNSEG, after the code)
EFB     equ 0x1200              ; Ethernet frame buffer (NE2K)
STACK   equ 0xFFFE

start:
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

        times 510 - ($ - $$) db 0
        dw 0xAA55               ; end of the boot sector proper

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
%else
        mov dx, [COMBASE]
        call uart_init
%endif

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
        jmp LOADSEG:0

fail:
        mov si, msg_fail
        call puts
        hlt
        jmp fail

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

putc1:                          ; AL to COM1
        push dx
        mov dx, 0x3F8
        call uart_put
        pop dx
        ret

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

%ifndef NE2K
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

%ifndef NE2K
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
%else
msg_hello: db 13, 10, "TurboDOS serial boot", 0
%endif
msg_go:    db 13, 10, 0
msg_fail:  db " no system", 13, 10, 0

%ifdef NE2K
mymac:    times 6 db 0
peermac:  times 6 db 0xFF
nxtpkt:   db NE_RXST + 1
rxhdr:    times 4 db 0
%endif
txseq:    db 0
lastrx:   db 0xFF
loadseg:  dw 0
deadline: dw 0

        times 2038 - ($ - $$) db 0
%ifdef NE2K
NEBASE:  dw 0x300
%else
         dw 0
%endif
COMBASE: dw 0x2F8
%ifndef SUFX
%define SUFX 'Q'
%endif
SUFFIX:  db SUFX
        times 2048 - ($ - $$) db 0
