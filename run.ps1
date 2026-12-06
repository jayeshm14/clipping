param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$PipelineArgs
)

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$env:PATH = "$Root\bin;$env:PATH"
& "$Root\.venv\Scripts\python.exe" "$Root\run_pipeline.py" @PipelineArgs
exit $LASTEXITCODE
