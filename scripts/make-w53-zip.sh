#!/bin/sh
# Pack everything a user of the S-100 Ethernet card (W5300) needs into one zip
# that can be sent by mail: the guides, the driver, the check program and the
# source of tdfsd.
#
#   EMU=/path/to/emu2 scripts/make-w53-zip.sh TOOLDIR [OUTDIR]
#
# TOOLDIR is as for scripts/sysgen.sh (TASM.CMD is used). The result is
# OUTDIR/turbodos-w5300-DATE.zip (default build/), DATE being that of the last
# commit. Files come from the last commit, so commit first. Needs nasm, zip,
# pandoc and weasyprint.
set -e
cd "$(dirname "$0")/.."
tools=$(cd "$1" && pwd)
mkdir -p "${2:-build}"
out=$(cd "${2:-build}" && pwd)
emu=${EMU:-emu2}
date=$(git log -1 --format=%cs)
name=turbodos-w5300-$date
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
top=$work/$name
mkdir -p "$top/tdfsd" "$top/driver" "$top/check"

# the source, without the notes for this project's own agents and machines
git archive HEAD | tar -x -C "$top/tdfsd"
rm -rf "$top/tdfsd/AGENTS.md" "$top/tdfsd/CLAUDE.md" "$top/tdfsd/.claude"
sed -i '/^| `AGENTS.md` |/d' "$top/tdfsd/README.md"

# the driver, as source and assembled
for f in CKTW53.A OSMAST5.GEN OSMAST5.PAR OSSLAVE5.GEN OSSLAVE5.PAR; do
    sed 's/\r*$/\r/' "$top/tdfsd/turbodos/$f" > "$top/driver/$f"      # CP/M wants CR LF
done
mkdir "$work/asm"
cp "$tools/TASM.CMD" "$top/tdfsd/turbodos/CKTW53.A" "$work/asm/"
(cd "$work/asm" && script -qec "$emu TASM.CMD CKTW53.A" /dev/null | grep -q "No errors") ||
    { echo "TASM failed on CKTW53" >&2; exit 1; }
cp "$(find "$work/asm" -iname cktw53.o)" "$top/driver/CKTW53.O"

# the check program
(cd "$top/tdfsd" && sh tests/build-cmd.sh w53test > /dev/null)
# mail services refuse a zip that holds a .CMD file, so it travels as .CM_
mv "$top/tdfsd/build/W53TEST.CMD" "$top/check/W53TEST.CM_"
rm -rf "$top/tdfsd/build"
cp "$top/tdfsd/scripts/patch-w53.py" "$top/tdfsd/tests/w53echo.py" "$top/check/"

# the guides
cp "$top/tdfsd/docs/w5300-agents.md" "$top/AGENTS-START-HERE.md"
sed -i 's#](\(w5300\|link-protocol\).md)#](tdfsd/docs/\1.md)#g; s#(tdfsd/docs/tdfsd/docs/#(tdfsd/docs/#g' "$top/AGENTS-START-HERE.md"
cat > "$work/style.css" <<'CSS'
@page { size: Letter; margin: 20mm 18mm; @bottom-center { content: counter(page) " / " counter(pages); font: 8pt sans-serif } }
body { font: 10pt/1.4 "DejaVu Sans", sans-serif }
h1 { font-size: 18pt } h2 { font-size: 13pt; margin-top: 1.6em; border-bottom: 1px solid #999 }
h1, h2, h3 { break-after: avoid }
code, pre { font-family: "DejaVu Sans Mono", monospace; font-size: 8.5pt }
pre { background: #f3f3f3; padding: 6pt; white-space: pre-wrap; break-inside: avoid }
table { border-collapse: collapse; width: 100% } tr { break-inside: avoid }
th, td { border: 1px solid #aaa; padding: 3pt 5pt; text-align: left; vertical-align: top }
a { color: inherit }
CSS
pandoc -f gfm -t html5 -s --metadata title=" " -c "$work/style.css" "$top/tdfsd/docs/w5300.md" |
    sed '/<header id="title-block-header">/,/<\/header>/d; s#href="\(w5300-agents\|link-protocol\).md"#href="tdfsd/docs/\1.md"#g; s#<title>[^<]*#<title>S-100 Ethernet card (W5300) with TurboDOS-86 and tdfsd#' > "$work/g.html"
weasyprint -q "$work/g.html" "$top/W5300-Guide.pdf"

cat > "$top/README.txt" <<EOF
S-100 Ethernet card (WIZnet W5300) for TurboDOS-86, with tdfsd
Package of $date, from https://github.com/TurboDOS/tdfsd
commit $(git rev-parse --short=12 HEAD)

START WITH  W5300-Guide.pdf  and follow it from part 1 to part 5. Don't skip
part 3, the check of the card.

This has been tested with a software model of the card, not yet on a real
card. Keep your present TurboDOS system file, and use the card for files that
matter only after W53TEST says "The card is good."

W5300-Guide.pdf        the guide: switches, tdfsd, check, driver, use
AGENTS-START-HERE.md   for a coding agent that helps you (also for programmers)
check/                 W53TEST.CM_ (rename it to W53TEST.CMD; many mail
                       services refuse a zip with a .CMD file in it): runs on
                       the S-100 machine. patch-w53.py puts your addresses into
                       it, w53echo.py is its partner on Linux
driver/                CKTW53.A and CKTW53.O (the TurboDOS driver);
                       OSMAST5.GEN/.PAR: example, a system with its own disks;
                       OSSLAVE5.GEN/.PAR: example, a machine without disks
tdfsd/                 the file server for Linux, as source, with its documents,
                       all drivers, the boot loader and the tests

Not in the package: TurboDOS itself with TLINK and your board's own modules.
You need them to link the driver into your system.
EOF
(cd "$work" && rm -f "$out/$name.zip" && zip -qr "$out/$name.zip" "$name")
echo "$out/$name.zip"
