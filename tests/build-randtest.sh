#!/bin/sh
# Build build/RANDTEST.CMD; see build-cmd.sh.
exec "$(dirname "$0")/build-cmd.sh" randtest
