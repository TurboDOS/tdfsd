; T41CALL.CMD - call the "ECHO" user module (turbodos/T41ECHO.A) on another
; machine with T-function 41, CH = -2 (route to the node in DX).
;   T41CALL 0120      -> "ECHO fn 01 AL 41 BX 0120 DX FEDF REC 0120"
; Build: tests/build-cmd.sh t41call  ->  build/T41CALL.CMD
        org 0
        times 0x100 db 0

start:
        mov ax,cs
        mov ds,ax
        mov es,ax
        cld
        mov si,0x81             ; command tail: a hex node
        xor bx,bx
.skip:  lodsb
        cmp al,' '
        je .skip
.hex:   cmp al,'0'
        jb .done
        cmp al,'9'
        jbe .dig
        and al,0xDF
        cmp al,'A'
        jb .done
        cmp al,'F'
        ja .done
        sub al,7
.dig:   sub al,'0'
        shl bx,1
        shl bx,1
        shl bx,1
        shl bx,1
        or bl,al
        lodsb
        jmp .hex
.done:  mov [node],bx

        mov di,0x80             ; the record (default DMA) holds the name
        mov si,ename
        mov cx,8
        rep movsb
        mov cl,41               ; T41, BL = 0: look the module up by name
        mov ch,0xFE
        mov dx,[node]
        xor bx,bx
        int 0xDF
        mov [fn],al
        mov dx,nonode
        cmp al,0xFF             ; the reply TurboDOS gives when nobody serves
        je print
        test al,al
        jnz .call
        mov dx,nomod
        jmp print

.call:  mov cl,41               ; T41, BL = its function number
        mov ch,0xFE
        mov dx,[node]
        mov bl,[fn]
        xor bh,bh
        int 0xDF
        mov [ral],al
        mov [vbx],bx
        mov [vdx],dx
        mov di,out_fn
        mov al,[fn]
        call hex2
        mov di,out_al
        mov al,[ral]
        call hex2
        mov di,out_bx
        mov ax,[vbx]
        call hex4
        mov di,out_dx
        mov ax,[vdx]
        call hex4
        mov di,out_rec
        mov ax,[0x80]
        call hex4
        mov dx,outmsg
print:  mov cl,9
        int 0xE0
        mov cl,0
        mov dl,0
        int 0xE0

hex4:   push ax
        mov al,ah
        call hex2
        pop ax
hex2:   push ax
        shr al,1
        shr al,1
        shr al,1
        shr al,1
        call hex1
        pop ax
hex1:   and al,15
        add al,'0'
        cmp al,'9'
        jbe .s
        add al,7
.s:     stosb
        ret

node:   dw 0
fn:     db 0
ral:    db 0
vbx:    dw 0
vdx:    dw 0
ename:  db "ECHO    "
nonode: db "T41: no service at that node",13,10,"$"
nomod:  db "T41: no ECHO module there",13,10,"$"
outmsg: db "ECHO fn "
out_fn: db "00 AL "
out_al: db "00 BX "
out_bx: db "0000 DX "
out_dx: db "0000 REC "
out_rec: db "0000",13,10,"$"
