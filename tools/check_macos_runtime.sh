#!/bin/bash
set -euo pipefail
cd "$1"
find . -type f \( -name '*.so' -o -name '*.dylib' -o -name '*.node' -o -path './.venv/bin/python' -o -path './.node-runtime/node' \) -print0 |
while IFS= read -r -d '' binary; do
  lipo "$binary" -verify_arch arm64
  otool -arch arm64 -L "$binary" | awk -v file="$binary" '
    NR == 1 || (NR == 2 && file ~ /\.dylib$/) { next }
    $1 !~ /^(\/usr\/lib\/|\/System\/Library\/|@(loader_path|executable_path|rpath)\/)/ { print file, $1; exit 1 }
  '
done

.venv/bin/python -I -m trading_max.cli --help
.venv/bin/python -I - "$2" "$3" <<'PY'
import sys
from pathlib import Path
from trading_max import __version__
from trading_max.infrastructure import get_runtime_build_info, get_sqlite_runtime_info
from trading_max_api import app, worker_main
from trading_max_api.settings import MIGRATIONS

info = get_runtime_build_info()
assert Path(sys.prefix).resolve() == Path.cwd() / ".venv"
sqlite = get_sqlite_runtime_info()
assert sqlite.allowed, sqlite.format_gate_error()
assert any(MIGRATIONS.glob("*.sql"))
assert info.version == __version__ == sys.argv[1][1:]
assert info.git_commit == sys.argv[2]
assert callable(app.create_app) and callable(worker_main.main)
PY
node="$PWD/.node-runtime/node"
cd apps/web/.next/standalone
test -s .next/BUILD_ID
test -d .next/static
"$node" --check server.js
"$node" -e 'require("next/dist/server/lib/start-server"); require("./standalone-http-guard.cjs"); require("./web-runtime.mjs")'
