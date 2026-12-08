<#
.SYNOPSIS
    停止由 scripts/start.ps1 启动的 WeKnora Python 后端。

.NOTES
    只终止 .run/backend-python.pid 记录的进程；不影响 Docker/Go 服务。
#>
$ErrorActionPreference = "Stop"

$projectRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $projectRoot ".venv\Scripts\python.exe"

if (-not (Test-Path -LiteralPath $python)) {
    throw "未找到虚拟环境: $python"
}

& $python (Join-Path $PSScriptRoot "stop.py")
exit $LASTEXITCODE