# KnowHarbor watchdog (pure ASCII on purpose: the Chinese root path comes in via -Root)
# Restarts any dead component. Never opens a browser. Safe to run every minute.
# Each restart writes timestamped logs so crash evidence is never overwritten.
param([Parameter(Mandatory=$true)][string]$Root)

$ErrorActionPreference = 'SilentlyContinue'
$root = $Root.TrimEnd('\')
$logDir = Join-Path $root '.run'
$logSub = Join-Path $logDir 'logs'
if (-not (Test-Path $logSub)) { New-Item -ItemType Directory -Path $logSub -Force | Out-Null }
$log = Join-Path $logDir 'watchdog.log'

function W($m) {
  try { "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $m" | Add-Content -Path $log -Encoding UTF8 } catch {}
}
function PortOpen($p) {
  try {
    $c = New-Object Net.Sockets.TcpClient
    $c.Connect('127.0.0.1', $p)
    $c.Close()
    return $true
  } catch { return $false }
}
function PidOn($p) {
  try {
    $c = Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($c) { return $c.OwningProcess } else { return 0 }
  } catch { return 0 }
}
function OllamaHasModel($name) {
  try {
    $r = Invoke-WebRequest -Uri 'http://127.0.0.1:11434/api/tags' -UseBasicParsing -TimeoutSec 8
    return ($r.Content -match [regex]::Escape($name))
  } catch { return $false }
}

# Duplicate proxy env keys (HTTPS_PROXY vs https_proxy) break Start-Process redirection
Remove-Item Env:https_proxy -ErrorAction SilentlyContinue
Remove-Item Env:http_proxy -ErrorAction SilentlyContinue

$py     = Join-Path $root 'backend-python\.venv\Scripts\python.exe'
$beA    = Join-Path $root 'backend-python'
$beB    = Join-Path $root 'backend-b'
$fe     = Join-Path $root 'frontend-vue'

# ---- load local credentials / tool paths from .env (git-ignored) ----
# The repo ships NO credentials. Real values live in <root>\.env (see .env.example).
$envFile = Join-Path $root '.env'
function Get-KhEnv([string]$key, [string]$default = '') {
  if (Test-Path $envFile) {
    foreach ($line in (Get-Content -Path $envFile -Encoding UTF8)) {
      $t = $line.Trim()
      if (-not $t -or $t.StartsWith('#') -or $t -notmatch '=') { continue }
      $k, $v = $t -split '=', 2
      if ($k.Trim() -eq $key) { return $v.Trim().Trim('"').Trim("'") }
    }
  }
  $cur = [Environment]::GetEnvironmentVariable($key)
  if ($cur) { return $cur }
  return $default
}

$nginxDir = Get-KhEnv 'KH_NGINX_DIR' 'D:\kh-nginx-demo'
$nginx  = Join-Path $nginxDir 'bin\nginx.exe'
$npmCmd = Get-KhEnv 'KH_NPM_CMD' 'D:\node\npm.cmd'
$ollamaModels = Get-KhEnv 'KH_OLLAMA_MODELS' ''
if ($ollamaModels) { $env:OLLAMA_MODELS = $ollamaModels }

$pgUser = Get-KhEnv 'KH_PG_USER' 'postgres'
$pgPass = Get-KhEnv 'KH_PG_PASSWORD' ''
$pgHost = Get-KhEnv 'KH_PG_HOST' '127.0.0.1'
$pgPort = Get-KhEnv 'KH_PG_PORT' '5432'
$pgDb   = Get-KhEnv 'KH_PG_DB'   'knowharbor_e2e'
$jwt    = Get-KhEnv 'PYBACKEND_JWT_SECRET' ''
if (-not $pgPass -or -not $jwt) {
  W "ERROR missing KH_PG_PASSWORD / PYBACKEND_JWT_SECRET; fill $envFile (see .env.example)"
  exit 1
}
$env:PYBACKEND_DATABASE_URL             = "postgresql+psycopg://${pgUser}:${pgPass}@${pgHost}:${pgPort}/${pgDb}"
$env:PYBACKEND_REDIS_ENABLED            = 'false'
$env:PYBACKEND_AUTH_ENABLED             = 'true'
$env:PYBACKEND_JWT_SECRET               = $jwt
$env:PYBACKEND_KB_CREATE_ENABLED        = 'true'
$env:PYBACKEND_KB_UPDATE_ENABLED        = 'true'
# KB_DELETE_ENABLED 语义是「Python 门禁 + Go 执行」，Go 已退出运行时 -> 保持 false。
# 删除由 KB_DELETE_NATIVE_ENABLED（原生全链，自带同步兜底）负责。
# 与 start_all.cmd / backend-python\.env / .env 保持同一口径，避免看门狗重启后行为漂移。
$env:PYBACKEND_KB_DELETE_ENABLED        = 'false'
$env:PYBACKEND_KB_DELETE_NATIVE_ENABLED = 'true'
$env:PYBACKEND_KB_MEMBER_ENABLED        = 'true'
$env:KH_JWT_SECRET                      = $jwt
$env:KH_A_BASE                          = 'http://127.0.0.1:8010'
$env:KH_EMBEDDING_PROVIDER            = 'ollama'
$env:KH_EMBEDDING_MODEL               = 'bge-m3'

$stamp = Get-Date -Format 'yyyyMMdd_HHmmss'
$restarted = @()

# All launches below use -WindowStyle Hidden + redirection so restarting a dead
# component never pops a console window on the desktop. "Minimized" is not enough:
# it still leaves a taskbar button.

# backend A (8010)
if (PortOpen 8010) { } elseif (Test-Path $py) {
  $outA = Join-Path $logSub ("a_out_$stamp.log")
  $errA = Join-Path $logSub ("a_err_$stamp.log")
  Start-Process -FilePath $py -ArgumentList 'run_a.py' -WorkingDirectory $beA -WindowStyle Hidden -RedirectStandardOutput $outA -RedirectStandardError $errA
  $restarted += 'A8010'
} else { W 'ERROR python venv not found for A' }

# backend B (8001) - timestamped logs so a crash never erases the previous evidence
if (PortOpen 8001) { } elseif (Test-Path $py) {
  $out = Join-Path $logSub ("b_out_$stamp.log")
  $err = Join-Path $logSub ("b_err_$stamp.log")
  $p = Start-Process -FilePath $py -ArgumentList '-m','uvicorn','app.main:app','--host','127.0.0.1','--port','8001' -WorkingDirectory $beB -WindowStyle Hidden -RedirectStandardOutput $out -RedirectStandardError $err -PassThru
  $restarted += ("B8001(pid=" + $p.Id + ",log=" + $stamp + ")")
} else { W 'ERROR python venv not found for B' }

# nginx gateway (8080)
if (PortOpen 8080) { } elseif (Test-Path $nginx) {
  Start-Process -FilePath $nginx -ArgumentList '-p',"$nginxDir\bin\",'-c',"$nginxDir\nginx-demo.conf" -WorkingDirectory $nginxDir -WindowStyle Hidden
  $restarted += 'nginx8080'
} else { W 'ERROR nginx not found' }

# frontend vite (5173)
# MUST export VITE_NGINX_PORT=8080: vite.config.ts reads process.env (not .env files),
# so without it /api is proxied straight to backend A and B-only routes 404.
$env:VITE_NGINX_PORT = '8080'
if (PortOpen 5173) { } elseif (Test-Path $npmCmd) {
  $outF = Join-Path $logSub ("front_out_$stamp.log")
  $errF = Join-Path $logSub ("front_err_$stamp.log")
  Start-Process -FilePath 'cmd.exe' -ArgumentList '/c',"`"$npmCmd`"",'run','dev','--','--host','127.0.0.1','--port','5173' -WorkingDirectory $fe -WindowStyle Hidden -RedirectStandardOutput $outF -RedirectStandardError $errF
  $restarted += 'front5173'
} else { W 'ERROR npm.cmd not found' }

# ollama embedding (11434) — checked by CAPABILITY, not just by port
# A machine can have more than one Ollama model store, and the tray app (ollama app.exe)
# respawns `ollama serve` with the env captured at logon, which may point at a store that
# lacks bge-m3. Port 11434 then looks healthy while every embedding call returns 404
# "model bge-m3 not found" and retrieval/preflight fail. So: verify the model is actually
# listed, and take over (tray included) when it is not.
# Set KH_OLLAMA_MODELS in .env to pin the store that contains bge-m3.
if ($ollamaModels) { $env:OLLAMA_MODELS = $ollamaModels }
$ollama = Join-Path $env:LOCALAPPDATA 'Programs\Ollama\ollama.exe'
$needOllama = $false
if (PortOpen 11434) {
  if (-not (OllamaHasModel 'bge-m3')) {
    W 'ollama listening but bge-m3 missing -> taking over with pinned OLLAMA_MODELS'
    Get-CimInstance Win32_Process -Filter "Name='ollama.exe' or Name='ollama app.exe'" -ErrorAction SilentlyContinue |
      ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    Start-Sleep -Seconds 3
    $needOllama = $true
  }
} else {
  $needOllama = $true
}
if ($needOllama) {
  if (Test-Path $ollama) {
    Start-Process -FilePath $ollama -ArgumentList 'serve' -WindowStyle Hidden
    $restarted += 'ollama11434'
    $end = (Get-Date).AddSeconds(90)
    while ((Get-Date) -lt $end) {
      if ((PortOpen 11434) -and (OllamaHasModel 'bge-m3')) { break }
      Start-Sleep -Seconds 3
    }
    if (OllamaHasModel 'bge-m3') { W 'ollama ready with bge-m3' } else { W 'ERROR ollama up but bge-m3 STILL missing' }
  } else { W 'ERROR ollama.exe not found' }
}

# postgres service
$pg = Get-Service 'postgresql-x64-17'
if ($null -ne $pg -and $pg.Status -ne 'Running') {
  Start-Service 'postgresql-x64-17'
  $restarted += 'postgres'
}

if ($restarted.Count -gt 0) {
  W ("RESTARTED: " + ($restarted -join ', '))
} else {
  $m = if (OllamaHasModel 'bge-m3') { 'bge-m3' } else { 'MISSING' }
  W ("healthy A=" + (PidOn 8010) + " B=" + (PidOn 8001) + " nginx=" + (PidOn 8080) + " front=" + (PidOn 5173) + " embed=" + $m)
}
