#!/usr/bin/env bash
set -eu
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
python="$root/.venv/bin/python"
if [[ ! -x "$python" ]]; then
    for candidate in python3 python3.14 python3.13 python3.12; do
        if command -v "$candidate" >/dev/null && "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 12))'; then
            python=$candidate
            break
        fi
    done
    if [[ "$python" == "$root/.venv/bin/python" ]]; then
        echo 'Install Python 3.12+ with venv support, then run the start script again.' >&2
        exit 1
    fi
fi
if (( $# == 1 )); then set -- --port "$1"; fi
exec "$python" "$root/src/pipeline/web_control.py" start --root "$root" "$@"
