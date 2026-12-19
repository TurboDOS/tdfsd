#!/bin/sh
# Assemble the PC driver modules and link OSSLAVEQ.SYS with TurboDOS tools
# running under the emu2-cpm86 emulator.
#
#   scripts/sysgen.sh TOOLDIR [OUTDIR]
#
# TOOLDIR must hold TASM.CMD, TLINK.CMD, PACKAGE.CMD, the distribution .O
# modules with the same serial origin as TLINK (see the emu2 notes on RS16),
# and STDSLAVE.PKG (from the TurboDOS86 repository, pkg/). Set EMU to the
# emu2 binary if it is not on PATH. The result is OUTDIR/OSSLAVEQ.SYS
# (default build/).
set -e
here=$(cd "$(dirname "$0")/.." && pwd)
tools=$(cd "$1" && pwd)
out=${2:-$here/build}
emu=${EMU:-emu2}
mkdir -p "$out"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cp "$tools"/*.CMD "$tools"/*.O "$tools"/*.PKG "$work"/ 2>/dev/null || true
cp "$here"/turbodos/*.A "$here"/turbodos/OSSLAVEQ.GEN "$here"/turbodos/OSSLAVEQ.PAR "$work"/
cd "$work"
run() { script -qec "$emu $*" /dev/null | tr -d '\r'; }
if [ ! -f STDSLAVE.O ] && [ ! -f stdslave.o ]; then
    run PACKAGE.CMD STDSLAVE | tail -1
fi
for m in CKTSER CONPC NITPC MSTPC; do
    run TASM.CMD $m.A | grep -E "End of|error|\^" 
    run TASM.CMD $m.A | grep -q "No errors" || { echo "TASM failed on $m"; exit 1; }
done
run TLINK.CMD OSSLAVEQ.SYS | grep -E "Writing|rror|violation|^-*\^"
f=$(ls | grep -i '^osslaveq\.sys$')
cp "$f" "$out/OSSLAVEQ.SYS"
echo "$out/OSSLAVEQ.SYS"
