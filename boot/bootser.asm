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
; Patch points (fixed offsets at the end of the 2 KB image):
;   SUFFIX  download suffix character (default 'Q')
;   COMBASE I/O base of the link UART (default 0x2F8 = COM2)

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
        mov dx, [COMBASE]
        call uart_init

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

ticks:                          ; AX = BIOS tick count low word
        push ds
        xor ax, ax
        mov ds, ax
        mov ax, [0x46C]
        pop ds
        ret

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

msg_hello: db 13, 10, "TurboDOS serial boot", 0
msg_go:    db 13, 10, 0
msg_fail:  db " no system", 13, 10, 0

txseq:    db 0
lastrx:   db 0xFF
loadseg:  dw 0
deadline: dw 0

        times 2040 - ($ - $$) db 0
COMBASE: dw 0x2F8
%ifndef SUFX
%define SUFX 'Q'
%endif
SUFFIX:  db SUFX
        times 2048 - ($ - $$) db 0
