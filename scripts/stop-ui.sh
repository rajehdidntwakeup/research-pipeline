#!/usr/bin/env bash
set -eu
root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
python="$root/.venv/bin/python"
if [[ ! -x "$python" ]]; then python=python3; fi
exec "$python" "$root/src/pipeline/web_control.py" stop --root "$root"
