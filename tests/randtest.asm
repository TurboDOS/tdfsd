; RANDTEST.CMD - random-access file test for a tdfsd drive (8080 model).
;
; Writes records at scattered positions (extent and S2 boundaries included),
; reads them back with C33, checks C35 file size, C36 set random record,
; sequential re-read after a random read, a 4-record multi-sector transfer
; (C44) and the error for a record past the end of file.
;
; Build: tests/build-randtest.sh  ->  build/RANDTEST.CMD
; Run under TurboDOS:  RANDTEST          (uses RT.DAT on the current drive)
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

        call fcbinit
        mov dx,fcb
        BDOS 19                 ; delete old RT.DAT (may fail)
        call fcbinit
        mov byte [step],1
        mov dx,fcb
        BDOS 22                 ; make
        or al,al
        jnz fail

        ; write each record of the list
        mov byte [step],2
        mov si,recs
wloop:  lodsw
        cmp ax,0xFFFF
        je wdone
        push si
        mov [cur],ax
        call setrr
        mov ax,[cur]
        mov di,buf
        call fill
        mov dx,fcb
        BDOS 34                 ; write random
        pop si
        or al,al
        jnz fail
        jmp wloop
wdone:
        mov byte [step],3
        mov dx,fcb
        BDOS 16                 ; close
        inc al
        jz fail

        ; reopen, check the file size
        call fcbinit
        mov byte [step],4
        mov dx,fcb
        BDOS 15
        inc al
        jz fail
        mov byte [step],5
        mov dx,fcb
        BDOS 35                 ; compute file size
        cmp word [fcb+33],5001
        jne fail
        cmp byte [fcb+35],0
        jne fail

        ; read each record back
        mov byte [step],6
        mov si,recs
rloop:  lodsw
        cmp ax,0xFFFF
        je rdone
        push si
        mov [cur],ax
        call setrr
        mov dx,fcb
        BDOS 33                 ; read random
        or al,al
        jnz rfail
        mov ax,[cur]
        mov si,buf
        call check
        jnz rfail
        pop si
        jmp rloop
rfail:  pop si
        jmp fail
rdone:
        ; random read of 200, then a sequential read returns 200 again
        mov byte [step],7
        mov ax,200
        mov [cur],ax
        call setrr
        mov dx,fcb
        BDOS 33
        or al,al
        jnz fail
        mov dx,fcb
        BDOS 20                 ; read sequential
        or al,al
        jnz fail
        mov ax,200
        mov si,buf
        call check
        jnz fail
        mov byte [step],8
        mov dx,fcb
        BDOS 36                 ; set random record: 201 after the read
        cmp word [fcb+33],201
        jne fail

        ; multi-sector: 4 records at 300 in one write, one read
        mov byte [step],9
        mov dx,buf4
        BDOS 26
        mov dl,4
        BDOS 44
        mov di,buf4
        mov ax,300
mfill:  push ax
        call fill
        pop ax
        inc ax
        cmp ax,304
        jne mfill
        mov ax,300
        call setrr
        mov dx,fcb
        BDOS 34
        or al,al
        jnz fail
        mov byte [step],10
        mov di,buf4
        mov cx,512
        xor al,al
        rep stosb
        mov ax,300
        call setrr
        mov dx,fcb
        BDOS 33
        or al,al
        jnz fail
        mov si,buf4
        mov ax,300
mchk:   push ax
        call check
        pop ax
        jnz fail
        inc ax
        cmp ax,304
        jne mchk
        mov dl,1
        BDOS 44
        mov dx,buf
        BDOS 26

        ; past the end of file: an error, not data
        mov byte [step],11
        mov ax,9000
        call setrr
        mov dx,fcb
        BDOS 33
        or al,al
        jz fail

        mov byte [step],12
        mov dx,fcb
        BDOS 16
        inc al
        jz fail

        mov dx,okmsg
        BDOS 9
        jmp done
fail:
        mov al,[step]
        aam                     ; AH = tens, AL = units
        add ax,0x3030
        mov [failno],ah
        mov [failno+1],al
        mov dx,failmsg
        BDOS 9
done:
        mov dl,0
        BDOS 0

; FCB for RT.DAT on the current drive, all position fields zero
fcbinit:
        mov di,fcb
        xor al,al
        mov cx,37
        rep stosb
        mov si,rtname
        mov di,fcb+1
        mov cx,11
        rep movsb
        ret

; random record number := AX
setrr:  mov [fcb+33],ax
        mov byte [fcb+35],0
        ret

; fill 128 bytes at DI for record AX: word AX, then (AX*7 + i) & 0xFF
fill:   stosw
        mov bl,7
        mul bl
        mov bx,2
fl1:    mov dl,al
        add dl,bl
        mov [di],dl
        inc di
        inc bx
        cmp bx,128
        jne fl1
        ret

; check 128 bytes at SI for record AX; SI advances; ZF=1 if good
check:  cmp [si],ax
        jne ckret
        mov dx,ax
        mov bl,7
        mov al,dl
        mul bl
        mov bx,2
ck1:    mov dl,al
        add dl,bl
        cmp [si+bx],dl
        jne ckret
        inc bx
        cmp bx,128
        jne ck1
        add si,128
        xor bx,bx               ; ZF=1
ckret:  ret

recs:   dw 0, 5, 127, 128, 200, 4095, 4096, 5000, 0xFFFF
rtname: db "RT      DAT"
okmsg:  db 13,10,"RANDTEST PASSED",13,10,"$"
failmsg: db 13,10,"RANDTEST FAILED at step "
failno: db "00",13,10,"$"
step:   db 0
cur:    dw 0
fcb:    times 40 db 0
buf:    times 128 db 0
buf4:   times 512 db 0
