# 后端 B 一键启动（默认 8001）。优先用演示机共用 venv，其次用包内 .venv。
$ErrorActionPreference = "Stop"
$shared = "D:\知港系统\backend-python\.venv\Scripts\python.exe"
$local = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"

if (Test-Path $shared) {
    $py = $shared
} elseif (Test-Path $local) {
    $py = $local
} else {
    Write-Host "未找到 Python 解释器：请先建 venv 并 pip install -r requirements.txt" -ForegroundColor Red
    exit 1
}

Write-Host "使用解释器：$py"
Write-Host "启动 KnowHarbor 后端 B：http://127.0.0.1:8001  （docs: /docs）"
Set-Location $PSScriptRoot
& $py -m uvicorn app.main:app --host 127.0.0.1 --port 8001
