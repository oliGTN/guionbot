#!/usr/bin/env bash
set -euo pipefail

# Run from the GuionBot repository root.
# Rpc.proto is intentionally kept at the repository root, and protoc writes
# the generated Rpc_pb2.py alongside it.

PROTO_FILE="Rpc.proto"

if [[ ! -f "$PROTO_FILE" ]]; then
    echo "Error: $PROTO_FILE not found." >&2
    echo "Run this script from the root of guionbot-dev." >&2
    exit 1
fi

if ! command -v protoc >/dev/null 2>&1; then
    echo "Error: protoc compiler not found in PATH." >&2
    echo "Install the Protocol Buffers compiler (for Debian/Raspberry Pi: sudo apt install protobuf-compiler)." >&2
    exit 1
fi

echo "Using $(protoc --version)"
protoc --proto_path=. --python_out=. "$PROTO_FILE"

echo "Generated Rpc_pb2.py from $PROTO_FILE"
