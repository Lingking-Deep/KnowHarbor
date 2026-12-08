<#
.SYNOPSIS
    在 Python 后端容器内运行认证集成测试（隔离测试库 WeKnora_AuthTest）。

.DESCRIPTION
    - 将 tests/ 与 .secrets/ 复制进容器（密码不作为命令行参数传递）；
    - 容器内从文件 source 密码，构造 AUTH_TEST_DATABASE_URL 后运行 pytest；
    - 仅使用最小权限运行时角色 weknora_py_runtime；
    - 需先执行：python backend-python/scripts/auth_testdata_setup.py --reset
#>
param(
    [string]$Container = "WeKnora-backend-python"
)

$ErrorActionPreference = "Continue"
# 本机 env 可能开启 PSNativeCommandUseErrorActionPreference；docker 探测失败不应中断脚本
$PSNativeCommandUseErrorActionPreference = $false
$root = Split-Path -Parent $PSScriptRoot

if (-not (Test-Path "$root\.secrets\db_roles.env") -or -not (Test-Path "$root\.secrets\auth_test_account.env")) {
    throw "缺少 .secrets 文件，请先运行 db_roles_setup.py --apply 与 auth_testdata_setup.py --reset"
}

# 先删除再复制，避免 docker cp 目录嵌套（否则容器内仍是旧 tests）
docker exec $Container rm -rf /app/tests *> $null
docker cp "$root\tests" "${Container}:/app" | Out-Null
docker cp "$root\.secrets\db_roles.env" "${Container}:/tmp/db_roles.env" | Out-Null
docker cp "$root\.secrets\auth_test_account.env" "${Container}:/tmp/auth_test_account.env" | Out-Null

Write-Output "[INFO] ensuring ephemeral test deps inside container (image unchanged)"
docker exec $Container pip install --disable-pip-version-check -q pytest pytest-asyncio *> $null
if ($LASTEXITCODE -ne 0) { throw "failed to install test deps inside container" }

Write-Output "=== running auth integration tests (isolated test DB) ==="
docker exec -w /app $Container sh -c 'set -a; . /tmp/db_roles.env; . /tmp/auth_test_account.env; set +a; export AUTH_TEST_DATABASE_URL="postgresql+psycopg://weknora_py_runtime:${PY_RUNTIME_DB_PASSWORD}@postgres:5432/WeKnora_AuthTest"; export AUTH_TEST_JWT_SECRET="$JWT_SECRET"; python -m pytest tests/integration -m integration'
exit $LASTEXITCODE