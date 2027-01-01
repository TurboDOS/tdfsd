; DRVTST.CMD - change the drives, user areas and search drive of the session
; (module DRVTBL of TurboDOS86), for tests/qemu_gate9.py. TSTDRV.MAC in
; TurboDOS_Z80 is the same for the Z80. Runs steps from the command line, which
; are separated by commas, in one program, as LOGON would, and prints the answer
; of each. All numbers are hexadecimal:
;   f h {offset byte...}  call function f (0 drives, 1 user areas, 2 search
;                         drive) with BH = h (1 = set). With an offset, the
;                         record is read first and the bytes are changed in it.
;                         After h = 0 and 3 it prints the record: the drives as
;                         byte and word, or the bytes that are not FF
;   N  logs on in user area 5, not privileged
;   P  logs on in user area 0, privileged
;   O  logs off
;   W  writes 5 records to the new file A:KEPT.DAT
;   L d  prints JOB to a print file on drive d (0 = A:), in no queue, and
;        leaves it open
; Build: tests/build-cmd.sh drvtst  ->  build/DRVTST.CMD
        org 0
        times 0x100 db 0

start:
        mov ax,cs
        mov ds,ax
        mov es,ax
        mov ss,ax
        mov sp,stack
        cld
        mov si,0x80             ; the command tail, with a 0 after it
        lodsb
        mov cl,al
        xor ch,ch
        mov di,line
        rep movsb
        mov byte [di],0
        mov dx,rec
        mov cl,26
        int 0xE0
        mov si,name
        mov di,rec
        mov cx,8
        rep movsb
        xor bx,bx
        call user
        mov [base],al
        mov dx,none
        test al,al
        jz bye                  ; no DRVTBL: say so and end
        mov si,line
step:   call skip
        inc si
        mov dx,0xFF05           ; user area 5, the drive stays
        cmp al,'N'
        je logon
        mov dl,0x80             ; user area 0, privileged
        cmp al,'P'
        je logon
        mov dl,0xFF
        cmp al,'O'
        je logon
        cmp al,'W'
        je write
        cmp al,'L'
        je list
        dec si
        call number
        jc quit
        mov [fcn],al
        call number
        jc quit
        mov [how],al
        call number
        jc callit               ; nothing to change
        xor ah,ah
        mov di,ax
        add di,rec
        mov bh,[how]
        cmp bh,4                ; 3 reads the table that 4 sets
        mov bh,3
        je .read
        mov bh,0
.read:  call funct
.poke:  call number
        jc callit
        stosb
        jmp .poke

quit:   mov dx,nl
bye:    mov cl,9
        int 0xE0
        mov cl,0
        mov dl,0
        int 0xE0

callit: mov bh,[how]
        call funct
        call answer
        mov al,[how]
        test al,al
        jz .show
        cmp al,3
        jne next
.show:  call show
next:   lodsb                   ; to the next comma
        test al,al
        jz quit
        cmp al,','
        jne next
        jmp step

logon:  mov cl,14
        call tfcn
        call answer
        jmp next

write:  mov di,rec
        mov cx,64
        mov ax,'WW'
        rep stosw
        mov cl,22
        call fcbfcn
        mov cx,5
.rec:   push cx
        mov cl,21
        call fcbfcn
        pop cx
        loop .rec
        mov cl,16
        call fcbfcn
        call answer
        jmp next
list:   call number
        jc quit
        mov ch,al
        mov dx,1                ; to a file, no queue
        mov cl,27
        call tfcn
        mov dl,'J'
        call put
        mov dl,'O'
        call put
        mov dl,'B'
        call put
        jmp next
put:    mov cl,5
        push si
        push es
        int 0xE0
        pop es
        pop si
        ret
fcbfcn: mov dx,fcb
        push si
        push es
        int 0xE0
        pop es
        pop si
        ret

; function [fcn] of DRVTBL with BH
funct:  mov bl,[fcn]
        add bl,[base]
user:   mov cx,41               ; T-function 41, CH = 0 for this machine
tfcn:   push si
        push di
        push es
        int 0xDF
        pop es
        pop di
        pop si
        ret

; the next number of the step in AL, or carry
number: call skip
        call digit
        jc .ret
        inc si
        mov ah,al
        mov al,[si]
        call digit
        jc .one
        inc si
        mov cl,4
        shl ah,cl
        or al,ah
        ret                     ; the OR has cleared carry
.one:   mov al,ah
        clc
.ret:   ret
skip:   mov al,[si]
        cmp al,' '
        jne .ret
        inc si
        jmp skip
.ret:   ret
digit:  sub al,'0'              ; carry if it is none
        jc .ret
        cmp al,10
        cmc
        jnc .ret
        sub al,7
        cmp al,10
        jc .ret
        cmp al,16
        cmc
.ret:   ret

answer: push ax
        mov al,'='
        call putc
        pop ax
        call hex
blank:  mov al,' '
putc:   push ax
        push bx
        push cx
        push dx
        push si
        push di
        push es
        mov dl,al
        mov cl,2
        int 0xE0
        pop es
        pop di
        pop si
        pop dx
        pop cx
        pop bx
        pop ax
        ret
hex:    push ax
        mov cl,4
        shr al,cl
        call .one
        pop ax
.one:   push ax
        and al,15
        add al,'0'
        cmp al,'9'
        jbe .put
        add al,7
.put:   call putc
        pop ax
        ret

show:   mov di,rec
        mov ch,16
        cmp byte [fcn],0
        jne .bytes
.drive: mov al,[di]
        call hex
        mov al,[di+2]
        call hex
        mov al,[di+1]
        call hex
        call blank
        add di,3
        dec ch
        jnz .drive
        ret
.bytes: mov ch,32
        cmp byte [fcn],1
        je .byte
        mov ch,1
.byte:  mov al,[di]
        inc di
        cmp al,0xFF
        je .next
        call hex
        call blank
.next:  dec ch
        jnz .byte
        ret

name:   db 'DRVTBL  '
none:   db 'NO DRVTBL',13,10,'$'
nl:     db 13,10,'$'
fcb:    db 1,'KEPT    DAT'
        times 24 db 0
base:   db 0
fcn:    db 0
how:    db 0
line:   times 130 db 0
rec:    times 128 db 0
        times 128 db 0
stack:
