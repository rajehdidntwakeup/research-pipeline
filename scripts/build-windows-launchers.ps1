[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$source = Join-Path $PSScriptRoot 'windows/UiLauncher.cs'
$compiler = @('Framework64', 'Framework') |
    ForEach-Object { Join-Path $env:WINDIR "Microsoft.NET/$_/v4.0.30319/csc.exe" } |
    Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } |
    Select-Object -First 1
if (-not $compiler) { throw 'The .NET Framework C# compiler is required to rebuild the launchers.' }

foreach ($action in @('Start', 'Stop')) {
    $output = Join-Path $root "$action-UI.exe"
    $options = @('/nologo', '/target:winexe', '/platform:anycpu', '/optimize+',
                 '/reference:System.Windows.Forms.dll', "/out:$output")
    if ($action -eq 'Start') { $options += '/define:START_UI' }
    & $compiler @options $source
    if ($LASTEXITCODE -ne 0) { throw "Compilation failed for $output." }
    Write-Output $output
}
