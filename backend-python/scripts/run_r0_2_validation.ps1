<#
.SYNOPSIS
    R0.2 隔离库最终列级权限验证（仅 WeKnora_AuthTest）。

.DESCRIPTION
    - 复制更新后的 app/tests/scripts 与 .secrets 进容器；
    - 容器内应用最终列级 GRANT → 运行 pytest（含边界/权限测试）→ 恢复基线权限；
    - 不连接业务库执行写操作，不改容器 DB 用户/Nginx/Compose。
#>
param(
    [string]$Container = "WeKnora-backend-python",
    [string]$ReportPath = ""
)

$ErrorActionPreference = "Continue"
$PSNativeCommandUseErrorActionPreference = $false
$root = Split-Path -Parent $PSScriptRoot
if (-not $ReportPath) { $ReportPath = Join-Path $root ".run\r0_2_validation_report.json" }

docker exec $Container rm -rf /app/tests /app/app *> $null
docker cp "$root\app" "${Container}:/app" | Out-Null
docker cp "$root\tests" "${Container}:/app" | Out-Null
docker cp "$root\scripts\r0_2_column_validation.py" "${Container}:/app/scripts/r0_2_column_validation.py" | Out-Null
docker cp "$root\.secrets\db_roles.env" "${Container}:/tmp/db_roles.env" | Out-Null
docker cp "$root\.secrets\auth_test_account.env" "${Container}:/tmp/auth_test_account.env" | Out-Null

Write-Output "[INFO] ensuring ephemeral test deps inside container (image unchanged)"
docker exec $Container pip install --disable-pip-version-check -q pytest pytest-asyncio *> $null
if ($LASTEXITCODE -ne 0) { throw "failed to install test deps inside container" }

Write-Output "=== running R0.2 column-level validation (WeKnora_AuthTest only) ==="
$output = docker exec -w /app $Container sh -c 'set -a; . /tmp/db_roles.env; . /tmp/auth_test_account.env; set +a; export PYTHONPATH=/app; export PYBACKEND_LOG_LEVEL=CRITICAL; export AUTH_TEST_DATABASE_URL="postgresql+psycopg://weknora_py_runtime:${PY_RUNTIME_DB_PASSWORD}@postgres:5432/WeKnora_AuthTest"; export AUTH_TEST_JWT_SECRET="$JWT_SECRET"; python scripts/r0_2_column_validation.py' 2>&1
$output -join "`n" | Write-Output

New-Item -ItemType Directory -Force -Path (Split-Path -Parent $ReportPath) | Out-Null
($output -join "`n") | Set-Content -LiteralPath $ReportPath -Encoding utf8
Write-Output "[INFO] report saved: $ReportPath"
exit $LASTEXITCODE