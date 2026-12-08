<#
.SYNOPSIS
    在后台启动 WeKnora Python 后端（独立进程）。

.NOTES
    实际进程由 scripts/launch.py（Python）拉起，原因见该文件头注释：
    本机宿主环境块存在 NO_PROXY/no_proxy 重复键，PowerShell Start-Process 会报
    "已添加项。字典中的关键字..."。因此这里只做入口转发，不直接使用 Start-Process。

.EXAMPLE
    pwsh -File .\scripts\start.ps1
    pwsh -File .\scripts\start.ps1 -Port 8000
#>
param(
    [int]$Port = 8000,
    [string]$BindHost = "127.0.0.1"
)

$ErrorActionPreference = "Stop"

$projectRoot = Split-Path -Parent $PSScriptRoot
$python = Join-Path $projectRoot ".venv\Scripts\python.exe"

if (-not (Test-Path -LiteralPath $python)) {
    throw "未找到虚拟环境: $python。请先执行：python -m venv .venv; .\\.venv\\Scripts\\python.exe -m pip install -r requirements-dev.txt"
}

& $python (Join-Path $PSScriptRoot "launch.py") --host $BindHost --port $Port
exit $LASTEXITCODE