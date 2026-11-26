#!/usr/bin/env bash
#
# build.sh  —  compile the COBOL UMM agents (DecimalService, CurrencyService).
#
# Requires GnuCOBOL (cobc) and a C compiler.  On Debian/Ubuntu:
#     sudo apt-get install gnucobol
# On macOS (Homebrew):
#     brew install gnu-cobol
#
# For each service, cobc compiles the COBOL program, the shared C shim
# (umm_cbl.c), and the four umm-c sources it needs, and links them into one
# executable.  The -I flags add the copybook and umm-c header search paths.
#
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
UMM_C="$HERE/../umm-c"
BUILD="$HERE/build"
mkdir -p "$BUILD"

# One entry per service:  <output-name>  <cobol-source>
SERVICES=(
    "decimal-service   src/decimal-service.cob"
    "currency-service  src/currency-service.cob"
)

for entry in "${SERVICES[@]}"; do
    read -r name src <<< "$entry"
    cobc -x \
        -I "$HERE/copybooks" \
        -I "$UMM_C/include" \
        -o "$BUILD/$name" \
        "$HERE/$src" \
        "$HERE/src/umm_cbl.c" \
        "$UMM_C/src/umm_tlv.c" \
        "$UMM_C/src/umm_msg.c" \
        "$UMM_C/src/umm_agent.c" \
        "$UMM_C/src/umm_ed25519.c"
    echo "built: $BUILD/$name"
done
