#!/bin/bash

# Edit a compressed or legacy player cache with vi, then recompress it.
# Usage:
#   ./zvi.sh <player_id>
#   ./zvi.sh <player_id>.json
#   ./zvi.sh <player_id>.json.gz
#   ./zvi.sh PLAYERS/<player_id>.json.gz

set -u
umask 077

if [ "$#" -ne 1 ]; then
    echo "Usage: $0 <player_id|file.json|file.json.gz>"
    exit 1
fi

# jq is required to format the JSON for editing and compact it on save.
if ! command -v jq >/dev/null 2>&1; then
    echo "ERROR: jq is required but is not installed."
    echo "Install it with: sudo apt update && sudo apt install jq"
    exit 1
fi

arg="$1"

# Resolve the input path.
case "$arg" in
    */*) base="$arg" ;;
    *)   base="PLAYERS/$arg" ;;
esac

case "$base" in
    *.json.gz)
        source="$base"
        compressed="$base"
        legacy="${base%.gz}"
        ;;
    *.json)
        source="$base"
        legacy="$base"
        compressed="$base.gz"
        ;;
    *)
        if [ -f "$base.json.gz" ]; then
            source="$base.json.gz"
            compressed="$source"
            legacy="$base.json"
        elif [ -f "$base.json" ]; then
            source="$base.json"
            legacy="$source"
            compressed="$base.json.gz"
        else
            echo "ERROR: Cache file not found: $base"
            exit 1
        fi
        ;;
esac

if [ ! -f "$source" ]; then
    echo "ERROR: File not found: $source"
    exit 1
fi

dir=$(dirname "$source")
work=$(mktemp "$dir/.zvi.XXXXXX") || exit 1
formatted=$(mktemp "$dir/.zvi.pretty.XXXXXX") || {
    rm -f "$work"
    exit 1
}
packed=$(mktemp "$dir/.zvi.XXXXXX.gz") || {
    rm -f "$work" "$formatted"
    exit 1
}

# Preserve the temporary edited file on errors or interruption.
keep_work=1

cleanup() {
    rm -f "$packed" "$formatted"
    if [ "$keep_work" -eq 0 ]; then
        rm -f "$work"
    else
        echo "Edited file preserved at: $work"
    fi
}
trap cleanup EXIT

echo "Opening: $source"

# Decompress or copy the legacy JSON into the working file.
case "$source" in
    *.json.gz)
        if ! gzip -cd -- "$source" > "$work"; then
            echo "ERROR: Cannot decompress $source"
            exit 1
        fi
        ;;
    *)
        if ! cp -- "$source" "$work"; then
            echo "ERROR: Cannot copy $source"
            exit 1
        fi
        ;;
esac

# Pretty-print the JSON before opening the editor.
if ! jq '.' "$work" > "$formatted"; then
    echo "ERROR: Source file does not contain valid JSON."
    exit 1
fi
if ! mv -f -- "$formatted" "$work"; then
    echo "ERROR: Cannot prepare formatted JSON for editing."
    exit 1
fi

# Open the file in the selected editor.
editor="${VISUAL:-${EDITOR:-vi}}"
$editor "$work"
editor_status=$?

if [ "$editor_status" -ne 0 ]; then
    echo "ERROR: Editor exited with status $editor_status."
    exit 1
fi

# Validate JSON before replacing anything.
if ! jq empty "$work"; then
    echo "ERROR: Invalid JSON. Original cache was not changed."
    exit 1
fi

# Compact and compress into a temporary file.
if ! jq -c '.' "$work" | gzip -c > "$packed"; then
    echo "ERROR: JSON compaction or compression failed. Original cache was not changed."
    exit 1
fi

if ! gzip -t "$packed"; then
    echo "ERROR: Compressed file verification failed."
    exit 1
fi

# Preserve original permissions.
chmod --reference="$source" "$packed" || exit 1

# Atomic replacement of the compressed cache.
if ! mv -f -- "$packed" "$compressed"; then
    echo "ERROR: Cannot install compressed cache."
    exit 1
fi

# Remove legacy JSON only after successful compression.
if [ "$source" != "$compressed" ]; then
    rm -f -- "$source"
fi

keep_work=0

echo "Successfully saved: $compressed"
