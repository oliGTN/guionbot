#!/usr/bin/env bash
set -euo pipefail

# Run from the GuionBot repository root.
# Rpc.proto is intentionally kept at the repository root, and protoc writes
# the generated Rpc_pb2.py alongside it.
#
# Prefer the isolated grpcio-tools environment at ~/.local/venvs/protoc.
# The system protoc fallback must be version 3.20+ for generated code used
# with the Protobuf 4.x UPB runtime (UPB itself requires protoc >= 3.19).

PROTO_FILE="Rpc.proto"
MIN_PROTOC_MAJOR=3
MIN_PROTOC_MINOR=20
PROTOC_VENV_PYTHON="$HOME/.local/venvs/protoc/bin/python"

if [[ ! -f "$PROTO_FILE" ]]; then
    echo "Error: $PROTO_FILE not found." >&2
    echo "Run this script from the root of the GuionBot repository." >&2
    exit 1
fi

# Prefer grpcio-tools in its isolated virtual environment. This avoids
# depending on the host's architecture-specific protoc package.
if [[ -x "$PROTOC_VENV_PYTHON" ]] &&
   "$PROTOC_VENV_PYTHON" -c "import grpc_tools.protoc" >/dev/null 2>&1; then
    PROTOC_VERSION="$("$PROTOC_VENV_PYTHON" -m grpc_tools.protoc --version)"
    PROTOC_COMMAND=("$PROTOC_VENV_PYTHON" -m grpc_tools.protoc)
else
    if ! command -v protoc >/dev/null 2>&1; then
        echo "Error: no usable protoc compiler found." >&2
        echo "Install grpcio-tools in $HOME/.local/venvs/protoc, or install protoc 3.20+." >&2
        exit 1
    fi

    PROTOC_VERSION="$(protoc --version)"
    PROTOC_COMMAND=("$(command -v protoc)")
fi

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
    echo "protoc 3.20 or newer is required for generated code used with protobuf 4.x / UPB." >&2
    exit 1
fi

echo "Using $PROTOC_VERSION"
"${PROTOC_COMMAND[@]}" --proto_path=. --python_out=. "$PROTO_FILE"
echo "Generated Rpc_pb2.py from $PROTO_FILE"
