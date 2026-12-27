#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -lt 2 ]; then
    echo "Usage: $0 <planet.osm.pbf> <output.json>" >&2
    exit 1
fi

PBF_FILE="$1"
OUT_JSON="$2"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_FILE="${SCRIPT_DIR}/planet_density.cpp"
BIN_FILE="${SCRIPT_DIR}/planet_density"

if [ ! -f "$SRC_FILE" ]; then
    echo "Fehler: C++-Quelldatei nicht gefunden unter: $SRC_FILE" >&2
    exit 1
fi

# Nur neu kompilieren, wenn Binary fehlt oder der C++-Code neuer als das Binary ist
if [ ! -x "$BIN_FILE" ] || [ "$SRC_FILE" -nt "$BIN_FILE" ]; then
    echo "[Wrapper] Kompiliere $SRC_FILE -> $BIN_FILE ..."
    g++ -O3 -march=native -std=c++17 -DOSMIUM_WITH_LZ4 "$SRC_FILE" -o "$BIN_FILE" -lz -llz4 -lpthread
fi

exec "$BIN_FILE" "$PBF_FILE" "$OUT_JSON"
