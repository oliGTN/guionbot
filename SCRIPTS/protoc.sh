#!/usr/bin/env bash
set -euo pipefail

# Run from the GuionBot repository root.
# Rpc.proto is intentionally kept at the repository root, and protoc writes
# the generated Rpc_pb2.py alongside it.
#
# protoc 3.20+ is required. Older versions (such as 3.12) generate legacy
# Python descriptors that are incompatible with the protobuf 4.x runtime.

PROTO_FILE="Rpc.proto"
MIN_PROTOC_MAJOR=3
MIN_PROTOC_MINOR=20

if [[ ! -f "$PROTO_FILE" ]]; then
    echo "Error: $PROTO_FILE not found." >&2
    echo "Run this script from the root of guionbot-dev." >&2
    exit 1
fi

if ! command -v protoc >/dev/null 2>&1; then
    echo "Error: protoc compiler not found in PATH." >&2
    echo "Install Protocol Buffers compiler version 3.20 or newer." >&2
    exit 1
fi

PROTOC_VERSION="$(protoc --version)"
VERSION_NUMBER="${PROTOC_VERSION#libprotoc }"

if [[ "$VERSION_NUMBER" == "$PROTOC_VERSION" ]]; then
    echo "Error: unable to determine protoc version from: $PROTOC_VERSION" >&2
    exit 1
fi

IFS=. read -r PROTOC_MAJOR PROTOC_MINOR _ <<< "$VERSION_NUMBER"

if [[ ! "$PROTOC_MAJOR" =~ ^[0-9]+$ || ! "$PROTOC_MINOR" =~ ^[0-9]+$ ]]; then
    echo "Error: unable to parse protoc version: $PROTOC_VERSION" >&2
    exit 1
fi

if (( PROTOC_MAJOR < MIN_PROTOC_MAJOR ||
      (PROTOC_MAJOR == MIN_PROTOC_MAJOR && PROTOC_MINOR < MIN_PROTOC_MINOR) )); then
    echo "Error: $PROTOC_VERSION is too old." >&2
    echo "protoc 3.20 or newer is required to generate code compatible with protobuf 4.x." >&2
    exit 1
fi

echo "Using $PROTOC_VERSION"
protoc --proto_path=. --python_out=. "$PROTO_FILE"

echo "Generated Rpc_pb2.py from $PROTO_FILE"
