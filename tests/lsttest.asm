; LSTTEST.CMD - list (printer) output test (8080 model).
; Prints three lines with C5 List Output and exits; TurboDOS ends the print
; job at program exit. In spool mode the job reaches tdfsd as a spool file
; and T30, in direct mode to a remote printer as T32 messages.
; Build: tests/build-cmd.sh lsttest  ->  build/LSTTEST.CMD
        org 0
        times 0x100 db 0

start:
        mov ax,cs
        mov ds,ax
        cld
        mov si,text
next:   lodsb
        cmp al,'$'
        je done
        mov dl,al
        mov cl,5                ; list output
        push si
        int 0xE0
        pop si
        jmp next
done:   mov cl,0
        mov dl,0
        int 0xE0

text:   db "LSTTEST line 1",13,10
        db "LSTTEST line 2",13,10
        db "LSTTEST line 3",13,10,12,"$"
