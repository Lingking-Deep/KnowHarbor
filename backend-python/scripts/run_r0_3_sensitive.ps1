<#
.SYNOPSIS
    R0.3 敏感数据保护动态验证（仅 WeKnora_AuthTest）。

.DESCRIPTION
    - 复制新代码/脚本/.secrets 进容器；
    - 捕获应用日志，验证 token/bcrypt/SQL 参数/凭据/设置值不泄漏；
    - 临时撤销并恢复测试库 auth_tokens INSERT 以触发 SQL 异常；
    - 不触碰业务库、不改容器 DB 用户。
#>
param(
    [string]$Container = "WeKnora-backend-python",
    [string]$ReportPath = ""
)

$ErrorActionPreference = "Continue"
$PSNativeCommandUseErrorActionPreference = $false
$root = Split-Path -Parent $PSScriptRoot
if (-not $ReportPath) { $ReportPath = Join-Path $root ".run\r0_3_sensitive_report.json" }

docker exec $Container rm -rf /app/app /app/tests *> $null
docker cp "$root\app" "${Container}:/app" | Out-Null
docker cp "$root\tests" "${Container}:/app" | Out-Null
docker cp "$root\scripts\r0_3_sensitive_check.py" "${Container}:/app/scripts/r0_3_sensitive_check.py" | Out-Null
docker cp "$root\.secrets\db_roles.env" "${Container}:/tmp/db_roles.env" | Out-Null
docker cp "$root\.secrets\auth_test_account.env" "${Container}:/tmp/auth_test_account.env" | Out-Null

Write-Output "=== running R0.3 sensitive-data check (WeKnora_AuthTest only) ==="
$output = docker exec -w /app $Container sh -c 'set -a; . /tmp/db_roles.env; . /tmp/auth_test_account.env; set +a; export PYTHONPATH=/app; export AUTH_TEST_DATABASE_URL="postgresql+psycopg://weknora_py_runtime:${PY_RUNTIME_DB_PASSWORD}@postgres:5432/WeKnora_AuthTest"; export AUTH_TEST_JWT_SECRET="$JWT_SECRET"; python scripts/r0_3_sensitive_check.py' 2>&1
$output -join "`n" | Write-Output

New-Item -ItemType Directory -Force -Path (Split-Path -Parent $ReportPath) | Out-Null
($output -join "`n") | Set-Content -LiteralPath $ReportPath -Encoding utf8
Write-Output "[INFO] report saved: $ReportPath"
exit $LASTEXITCODE