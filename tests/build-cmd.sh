#!/bin/sh
# Build build/NAME.CMD (8080-model .CMD) from tests/name.asm with NASM.
#   tests/build-cmd.sh randtest | locktest
set -e
cd "$(dirname "$0")/.."
n=$1
N=$(echo "$n" | tr a-z A-Z)
mkdir -p build
nasm -f bin -o build/$n.bin tests/$n.asm
python3 - build/$n.bin build/$N.CMD <<'PY'
import struct, sys
img = open(sys.argv[1], 'rb').read()
img += b'\0' * ((-len(img)) % 16)
h = bytearray(128)
h[0] = 1                                   # code group, 8080 model
struct.pack_into('<HHHH', h, 1, len(img) // 16, 0, len(img) // 16 + 0x10, 0)
open(sys.argv[2], 'wb').write(bytes(h) + img)
PY
rm -f build/$n.bin
echo "build/$N.CMD"
