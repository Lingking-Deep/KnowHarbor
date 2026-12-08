# M2-08 isolated one-shot container runner.
#
# Injects the isolated test stack's DB/Redis credentials (read from the running
# knowharbor-v1-test-* containers via docker inspect) into a throwaway
# container built from the existing verification image. No secret is ever
# written to disk, echoed, or put in the repository.
#
# Usage (from D:\知港系统):
#   pwsh -File backend-python\scripts\m208_run.ps1 -Bash '. scripts/m208_sh_env.sh && python scripts/foo.py'
#
# Optional: -Pip 'arq==0.26.3 pytest pytest-asyncio' to install extra packages.
param(
    [Parameter(Mandatory = $true)][string]$Bash,
    [string]$Pip = '',
    [int]$TimeoutSec = 1800
)

$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$backend = Join-Path $repo 'backend-python'

function Get-ContainerEnvValue([string]$container, [string]$name) {
    $raw = docker inspect $container --format '{{json .Config.Env}}' 2>$null
    if (-not $raw) { throw "cannot inspect $container" }
    $items = $raw | ConvertFrom-Json
    foreach ($i in $items) {
        if ($i -like "$name=*") { return ($i -replace "^$name=", '') }
    }
    return ''
}

$pgPw = Get-ContainerEnvValue 'knowharbor-v1-test-postgres' 'POSTGRES_PASSWORD'
# The test Redis has no REDIS_PASSWORD env; the password lives in its command line.
$redisCmd = docker inspect knowharbor-v1-test-redis --format '{{json .Config.Cmd}}' | ConvertFrom-Json
$rdPw = ''
for ($i = 0; $i -lt $redisCmd.Count; $i++) {
    if ($redisCmd[$i] -eq '--requirepass' -and ($i + 1) -lt $redisCmd.Count) { $rdPw = $redisCmd[$i + 1] }
}

if (-not $pgPw) { throw 'test postgres password not resolvable' }

$inner = $Bash
if ($Pip) { $inner = "pip install -q $Pip 2>&1 | tail -2 ; $inner" }

$dockerArgs = @(
    'run', '--rm', '--entrypoint', 'sh',
    '--network', 'knowharbor-v1-test-net',
    '-e', "M208_PG_PASSWORD=$pgPw",
    '-e', "M208_REDIS_PASSWORD=$rdPw",
    '-v', "${backend}:/app",
    '-w', '/app',
    'm2-08-py-verify:ready',
    '-c', $inner
)

& docker @dockerArgs 2>&1
exit $LASTEXITCODE
