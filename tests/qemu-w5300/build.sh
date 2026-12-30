#!/bin/sh
# Build a small qemu-system-i386 with the W5300 card model (w5300-isa.c).
#
#   tests/qemu-w5300/build.sh QEMUSRC
#
# QEMUSRC is an unpacked QEMU source tree (tested with 8.2.2; a tarball from
# GitHub also needs subprojects/keycodemapdb from gitlab.com/qemu-project).
# Needs the usual QEMU build packages: gcc, ninja, pkg-config, glib, pixman.
# The gates use the result when QEMU names it:
#
#   export QEMU=QEMUSRC/build/qemu-system-i386
set -e
here=$(cd "$(dirname "$0")" && pwd)
cd "$1"
cp "$here/w5300-isa.c" hw/net/w5300-isa.c
grep -q w5300-isa.c hw/net/meson.build ||
    echo "system_ss.add(when: 'CONFIG_ISA_BUS', if_true: files('w5300-isa.c'))" >> hw/net/meson.build
[ -f build/build.ninja ] ||
    ./configure --target-list=i386-softmmu --without-default-features --enable-tcg \
        --enable-system --disable-docs --disable-werror
ninja -C build qemu-system-i386
echo "$(pwd)/build/qemu-system-i386"
