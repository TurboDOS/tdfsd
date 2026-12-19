#!/bin/sh
# Build the BOOTSER boot loader and a 1.44 MB floppy image holding it.
#   scripts/build-boot.sh [OUTDIR]        (default: build/)
set -e
cd "$(dirname "$0")/.."
out=${1:-build}
mkdir -p "$out"
nasm -f bin -o "$out/bootser.bin" boot/bootser.asm
dd if=/dev/zero of="$out/tdosboot.img" bs=1024 count=1440 2>/dev/null
dd if="$out/bootser.bin" of="$out/tdosboot.img" conv=notrunc 2>/dev/null
echo "$out/tdosboot.img"
