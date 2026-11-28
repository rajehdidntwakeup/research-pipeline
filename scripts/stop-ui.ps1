[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$control = Join-Path $root 'src/pipeline/web_control.py'
$python = Join-Path $root '.venv/Scripts/python.exe'
if (Test-Path -LiteralPath $python -PathType Leaf) {
    & $python $control stop --root $root
} elseif (Get-Command py -ErrorAction SilentlyContinue) {
    & py -3 $control stop --root $root
} elseif (Get-Command python -ErrorAction SilentlyContinue) {
    & python $control stop --root $root
} else {
    throw 'Python is required to check the local UI service.'
}
exit $LASTEXITCODE
