#!/bin/sh
# Build the BOOTSER boot loader and a 1.44 MB floppy image holding it.
#   scripts/build-boot.sh [OUTDIR [SUFFIX]]   (default: build/, Q)
# SUFFIX Q gives tdosboot.img (OSSLAVEQ.SYS, serial link); another suffix
# gives tdosbootX.img, which loads OSSLAVEX.SYS (N: the NE2000 system).
set -e
cd "$(dirname "$0")/.."
out=${1:-build}
mkdir -p "$out"
sfx=${2:-Q}
if [ "$sfx" = Q ]; then name=tdosboot; else name=tdosboot$sfx; fi
nasm -f bin -DSUFX="'$sfx'" -o "$out/bootser$([ "$sfx" = Q ] || echo $sfx).bin" boot/bootser.asm
bin="$out/bootser$([ "$sfx" = Q ] || echo $sfx).bin"
dd if=/dev/zero of="$out/$name.img" bs=1024 count=1440 2>/dev/null
dd if="$bin" of="$out/$name.img" conv=notrunc 2>/dev/null
echo "$out/$name.img"
