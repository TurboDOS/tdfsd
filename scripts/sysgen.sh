#!/bin/sh
# Assemble the PC driver modules and link OSSLAVEx.SYS with TurboDOS tools
# running under the emu2-cpm86 emulator.
#
#   scripts/sysgen.sh TOOLDIR [OUTDIR [SUFFIX]]
#
# SUFFIX Q (default) is the serial-link slave (CKTSER), N the NE2000 one
# (CKTNE2), V the virtio-net one (CKTVIO), 5 the one for the S-100 card with a
# W5300 (CKTW53). The modules assembled are the turbodos/*.A files that
# OSSLAVEx.GEN names. OSNAME=OSMAST5 builds turbodos/OSMAST5.GEN instead, the
# example of a system with its own disks that also has the W5300 card.
#
# TOOLDIR is the output of build/build-dist.sh in the TurboDOS86 repository:
# TASM.CMD, TLINK.CMD, PACKAGE.CMD, the TurboDOS modules (.O), assembled from
# source, and STDSLAVE.PKG. Set EMU to the
# emu2 binary if it is not on PATH. The result is OUTDIR/OSSLAVEx.SYS
# (default build/).
set -e
here=$(cd "$(dirname "$0")/.." && pwd)
tools=$(cd "$1" && pwd)
out=${2:-$here/build}
sfx=${3:-Q}
os=${OSNAME:-OSSLAVE$sfx}
emu=${EMU:-emu2}
mkdir -p "$out"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cp "$tools"/*.CMD "$tools"/*.O "$tools"/*.PKG "$work"/ 2>/dev/null || true
cp "$here"/turbodos/*.A "$here"/turbodos/$os.GEN "$here"/turbodos/$os.PAR "$work"/
cd "$work"
run() { script -qec "$emu $*" /dev/null | tr -d '\r'; }
if [ ! -f STDSLAVE.O ] && [ ! -f stdslave.o ]; then
    run PACKAGE.CMD STDSLAVE | tail -1
fi
mods=$(sed -n 's/^\([A-Z0-9]*\).*/\1/p' $os.GEN | while read m; do if [ -f "$here/turbodos/$m.A" ]; then echo $m; fi; done)
for m in $mods; do
    run TASM.CMD $m.A | grep -E "End of|error|\^" 
    run TASM.CMD $m.A | grep -q "No errors" || { echo "TASM failed on $m"; exit 1; }
done
run TLINK.CMD $os.SYS | grep -E "Writing|rror|violation|^-*\^"
f=$(ls | grep -i "^$os\.sys\$")
cp "$f" "$out/$os.SYS"
echo "$out/$os.SYS"
