<#
.SYNOPSIS
    在 Python 后端容器内运行 R0 最小权限隔离验证（仅 WeKnora_AuthTest）。

.DESCRIPTION
    - 复制脚本与 .secrets 进容器（密码不经命令行参数）；
    - 容器内从文件 source 运行时角色密码，构造 AUTH_TEST_DATABASE_URL；
    - 脚本会临时收紧测试库运行时权限、恢复基线并清理临时数据；
    - 不接触业务库写权限、不改容器连接用户、不改 nginx/compose。
#>
param(
    [string]$Container = "WeKnora-backend-python",
    [string]$ReportPath = ""
)

$ErrorActionPreference = "Continue"
$PSNativeCommandUseErrorActionPreference = $false
$root = Split-Path -Parent $PSScriptRoot
if (-not $ReportPath) { $ReportPath = Join-Path $root ".run\r0_validation_report.json" }

docker exec $Container rm -rf /app/tests *> $null
docker cp "$root\tests" "${Container}:/app" | Out-Null
docker cp "$root\scripts\r0_isolated_validation.py" "${Container}:/app/scripts/r0_isolated_validation.py" | Out-Null
docker cp "$root\.secrets\db_roles.env" "${Container}:/tmp/db_roles.env" | Out-Null
docker cp "$root\.secrets\auth_test_account.env" "${Container}:/tmp/auth_test_account.env" | Out-Null

Write-Output "[INFO] ensuring ephemeral test deps inside container (image unchanged)"
docker exec $Container pip install --disable-pip-version-check -q pytest pytest-asyncio *> $null
if ($LASTEXITCODE -ne 0) { throw "failed to install test deps inside container" }

Write-Output "=== running R0 isolated validation (WeKnora_AuthTest only) ==="
$output = docker exec -w /app $Container sh -c 'set -a; . /tmp/db_roles.env; . /tmp/auth_test_account.env; set +a; export PYTHONPATH=/app; export PYBACKEND_LOG_LEVEL=CRITICAL; export AUTH_TEST_DATABASE_URL="postgresql+psycopg://weknora_py_runtime:${PY_RUNTIME_DB_PASSWORD}@postgres:5432/WeKnora_AuthTest"; export AUTH_TEST_JWT_SECRET="$JWT_SECRET"; python scripts/r0_isolated_validation.py' 2>&1
$output -join "`n" | Write-Output

New-Item -ItemType Directory -Force -Path (Split-Path -Parent $ReportPath) | Out-Null
($output -join "`n") | Set-Content -LiteralPath $ReportPath -Encoding utf8
Write-Output "[INFO] report saved: $ReportPath"
exit $LASTEXITCODE