[CmdletBinding()]
param([ValidateRange(1, 65535)][int]$Port)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$control = Join-Path $root 'src/pipeline/web_control.py'
$python = Join-Path $root '.venv/Scripts/python.exe'
$options = @()
if ($PSBoundParameters.ContainsKey('Port')) { $options += @('--port', $Port) }
if (Test-Path -LiteralPath $python -PathType Leaf) {
    & $python $control start --root $root @options
} elseif (Get-Command py -ErrorAction SilentlyContinue) {
    & py -3 $control start --root $root @options
} elseif (Get-Command python -ErrorAction SilentlyContinue) {
    & python $control start --root $root @options
} else {
    throw 'Install Python 3.12 or newer, then run the start script again.'
}
exit $LASTEXITCODE
