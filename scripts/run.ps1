param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$PyArgs
)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$py = (uv python find 3.14).Trim()
$env:PYTHONPATH = "$root\src;$root\.venv\Lib\site-packages"
& $py @PyArgs
exit $LASTEXITCODE
