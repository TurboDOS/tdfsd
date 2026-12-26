; DELAY.CMD - does nothing for 3 seconds: no console input or output, so
; what is typed meanwhile stays in the console driver (tests/qemu_gate7.py).
; Build: tests/build-cmd.sh delay  ->  build/DELAY.CMD
        org 0
        times 0x100 db 0

start:
        mov cl,2                ; T2, delay process: DX = ticks (50 Hz)
        mov dx,150
        int 0xDF
        retf
