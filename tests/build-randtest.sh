#!/bin/sh
# Build build/RANDTEST.CMD (8080-model .CMD) from tests/randtest.asm with NASM.
set -e
cd "$(dirname "$0")/.."
mkdir -p build
nasm -f bin -o build/randtest.bin tests/randtest.asm
python3 - <<'PY'
import struct
img = open('build/randtest.bin', 'rb').read()
img += b'\0' * ((-len(img)) % 16)
h = bytearray(128)
h[0] = 1                                   # code group, 8080 model
struct.pack_into('<HHHH', h, 1, len(img) // 16, 0, len(img) // 16 + 0x10, 0)
open('build/RANDTEST.CMD', 'wb').write(bytes(h) + img)
PY
rm -f build/randtest.bin
echo "build/RANDTEST.CMD"
