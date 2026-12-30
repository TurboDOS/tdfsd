#!/bin/sh
# Build the BOOTSER boot loader and a 1.44 MB floppy image holding it.
#   scripts/build-boot.sh [OUTDIR [SUFFIX]]   (default: build/, Q)
# SUFFIX Q gives tdosboot.img (OSSLAVEQ.SYS, serial link); another suffix
# gives tdosbootX.img, which loads OSSLAVEX.SYS (N: the NE2000 system).
# SUFFIX E builds BOOTNE instead: tdosbootE.img downloads OSSLAVEN.SYS
# over the NE2000, so the machine needs no serial link at all.
# SUFFIX W builds BOOTVE: tdosbootW.img downloads OSSLAVEV.SYS over
# virtio-net (QEMU -machine pc).
# SUFFIX W53 builds BOOTW53: tdosbootW53.img downloads OSSLAVE5.SYS over the
# S-100 Ethernet card (W5300). Set its addresses with scripts/patch-w53.py.
# SUFFIX U builds BOOTUND: bootund.0, a PXE network boot program (not a
# floppy) that downloads OSSLAVEU.SYS over the boot ROM's UNDI stack.
# SUFFIX P builds BOOTSMP: bootsmp.0, a PXE network boot program that
# downloads OSSLAVEP.SYS (PC SMP master + AP slaves) over UNDI.
set -e
cd "$(dirname "$0")/.."
out=${1:-build}
mkdir -p "$out"
sfx=${2:-Q}
if [ "$sfx" = U ]; then
    nasm -f bin -DUNDI -DSUFX="'U'" -o "$out/bootund.0" boot/bootser.asm
    echo "$out/bootund.0"
    exit 0
fi
if [ "$sfx" = P ]; then
    nasm -f bin -DUNDI -DSUFX="'P'" -o "$out/bootsmp.0" boot/bootser.asm
    echo "$out/bootsmp.0"
    exit 0
fi
if [ "$sfx" = Q ]; then name=tdosboot; else name=tdosboot$sfx; fi
if [ "$sfx" = E ]; then
    nasm -f bin -DNE2K -DSUFX="'N'" -o "$out/bootserE.bin" boot/bootser.asm
elif [ "$sfx" = W ]; then
    nasm -f bin -DVIRTIO -DSUFX="'V'" -o "$out/bootserW.bin" boot/bootser.asm
elif [ "$sfx" = W53 ]; then
    nasm -f bin -DW5300 -DSUFX="'5'" -o "$out/bootserW53.bin" boot/bootser.asm
else
    nasm -f bin -DSUFX="'$sfx'" -o "$out/bootser$([ "$sfx" = Q ] || echo $sfx).bin" boot/bootser.asm
fi
bin="$out/bootser$([ "$sfx" = Q ] || echo $sfx).bin"
dd if=/dev/zero of="$out/$name.img" bs=1024 count=1440 2>/dev/null
dd if="$bin" of="$out/$name.img" conv=notrunc 2>/dev/null
echo "$out/$name.img"
