; LOCKTEST.CMD - record-lock test for two TurboDOS slaves on one tdfsd drive
; (8080 model). Uses LK.DAT on the current drive, opened in shared mode (f5).
;
;   LOCKTEST H   make LK.DAT if needed, lock record 1, print HELD, wait for a
;                key, write 'H' to record 1, unlock, close, print RELEASED
;   LOCKTEST T   lock record 1, write record 1, write record 2, close; prints
;                the three return codes (08 08 00 while H holds the lock)
;   LOCKTEST W   set the suspend flag (T13), lock record 1 (waits for H),
;                write 'W' to record 1, unlock, close; prints the lock code
;
; Build: tests/build-cmd.sh locktest  ->  build/LOCKTEST.CMD
        org 0
        times 0x100 db 0

%macro BDOS 1
        mov cl,%1
        int 0xE0
%endmacro

start:
        mov ax,cs
        mov ds,ax
        mov es,ax
        cld
        mov dx,buf
        BDOS 26                 ; DMA = buf
        mov si,0x81             ; command tail: first non-blank
tl:     lodsb
        cmp al,' '
        je tl
        mov [mode],al
        cmp al,'W'
        jne nosus
        mov dl,0x40             ; compatibility flags: suspend on lock
        mov cl,13
        int 0xDF
nosus:
        call open
        mov al,[mode]
        cmp al,'H'
        je hold
        cmp al,'T'
        je try
        cmp al,'W'
        je waitm
        mov dx,usage
        BDOS 9
        jmp done

hold:   mov ax,1
        call lockr
        or al,al
        jnz bad
        mov dx,heldmsg
        BDOS 9
        BDOS 1                  ; wait for a key
        mov al,'H'
        call write1
        or al,al
        jnz bad
        mov ax,1
        call unlockr
        call close
        mov dx,relmsg
        BDOS 9
        jmp done

try:    mov ax,1
        call lockr
        call hex
        mov al,'T'
        call write1
        call hex
        mov ax,2
        call setrr
        mov al,'T'
        call fillw
        call hex
        call close
        mov dx,crlf
        BDOS 9
        jmp done

waitm:   mov ax,1
        call lockr
        push ax
        mov dx,gotmsg
        BDOS 9
        pop ax
        call hex
        mov al,'W'
        call write1
        call hex
        mov ax,1
        call unlockr
        call close
        mov dx,crlf
        BDOS 9
        jmp done

bad:    call hex
        mov dx,crlf
        BDOS 9
done:   mov cl,0
        mov dl,0
        BDOS 0

; open LK.DAT shared; make it (4 records) if missing
open:   call fcbinit
        mov dx,fcb
        BDOS 15
        cmp al,0xFF
        jne opened
        call fcbinit
        mov dx,fcb
        BDOS 22
        mov cx,4
        xor ax,ax
mk:     push cx
        push ax
        call setrr
        mov al,'0'
        call fillw
        pop ax
        inc ax
        pop cx
        loop mk
opened: ret

fcbinit:
        mov di,fcb
        mov cx,40
        xor al,al
        rep stosb
        mov si,name
        mov di,fcb+1
        mov cx,11
        rep movsb
        or byte [fcb+5],0x80    ; f5: shared mode
        ret

close:  and byte [fcb+5],0x7F   ; f5 on close would be a partial close
        mov dx,fcb
        BDOS 16
        ret

setrr:  mov [fcb+33],ax
        mov byte [fcb+35],0
        ret

lockr:   call setrr
        mov dx,fcb
        BDOS 42
        ret

unlockr: call setrr
        mov dx,fcb
        BDOS 43
        ret

write1: push ax
        mov ax,1
        call setrr
        pop ax
fillw:  mov di,buf              ; fill buf with AL, write random
        mov cx,128
        rep stosb
        mov dx,fcb
        BDOS 34
        ret

hex:    push ax                 ; print AL as two hex digits and a blank
        mov ah,al
        shr al,4
        call nib
        mov al,ah
        and al,15
        call nib
        mov dl,' '
        BDOS 2
        pop ax
        ret
nib:    push ax
        add al,'0'
        cmp al,'9'
        jbe nb1
        add al,7
nb1:    mov dl,al
        BDOS 2
        pop ax
        ret

name:   db "LK      DAT"
usage:  db "LOCKTEST H|T|W",13,10,"$"
heldmsg: db "HELD",13,10,"$"
relmsg: db "RELEASED",13,10,"$"
gotmsg: db "LOCK $"
crlf:   db 13,10,"$"
mode:   db 0
fcb:    times 40 db 0
buf:    times 128 db 0
