param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$PollerArgs
)

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$env:PATH = "$Root\bin;$env:PATH"
& "$Root\.venv\Scripts\python.exe" "$Root\worker_poller.py" @PollerArgs
exit $LASTEXITCODE
