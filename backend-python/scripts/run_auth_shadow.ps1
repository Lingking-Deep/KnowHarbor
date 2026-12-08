<#
.SYNOPSIS
    运行 Go/Python 认证影子比对 + 双向 Token 互操作（不切流）。

.DESCRIPTION
    在 Python 后端容器内执行 scripts/auth_shadow.py：
      - Python 侧用业务库只读影子角色校验 token；
      - Go 侧用 /api/v1/auth/validate 作为 oracle；
      - 临时插入业务库的测试 token 行仅用于互操作，结束即删除（短 TTL）；
      - 报告保存到 backend-python/.run/auth_shadow_report.json（不含 token/密码）。
#>
param(
    [string]$Container = "WeKnora-backend-python",
    [string]$ReportPath = ""
)

$ErrorActionPreference = "Continue"
$PSNativeCommandUseErrorActionPreference = $false
$root = Split-Path -Parent $PSScriptRoot
if (-not $ReportPath) { $ReportPath = Join-Path $root ".run\auth_shadow_report.json" }

if (-not (Test-Path "$root\.secrets\db_roles.env")) {
    throw "缺少 .secrets/db_roles.env，请先运行 db_roles_setup.py --apply"
}

docker cp "$root\scripts\auth_shadow.py" "${Container}:/app/scripts/auth_shadow.py" | Out-Null
docker cp "$root\.secrets\db_roles.env" "${Container}:/tmp/db_roles.env" | Out-Null

Write-Output "=== running auth shadow comparison ==="
$output = docker exec -w /app $Container sh -c 'set -a; . /tmp/db_roles.env; set +a; export PYTHONPATH=/app; export AUTH_SHADOW_DATABASE_URL="postgresql+psycopg://weknora_py_shadow:${PY_SHADOW_DB_PASSWORD}@postgres:5432/WeKnora"; export PY_AUTH_PYTHON_BASE_URL="http://127.0.0.1:8000"; python scripts/auth_shadow.py' 2>&1
$output -join "`n" | Write-Output

New-Item -ItemType Directory -Force -Path (Split-Path -Parent $ReportPath) | Out-Null
($output -join "`n") | Set-Content -LiteralPath $ReportPath -Encoding utf8
Write-Output "[INFO] report saved: $ReportPath"