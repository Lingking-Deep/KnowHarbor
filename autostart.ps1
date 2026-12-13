# KnowHarbor autostart (pure ASCII on purpose: the Chinese root path comes in via -Root)
param([Parameter(Mandatory=$true)][string]$Root)

$ErrorActionPreference = 'SilentlyContinue'
$root = $Root.TrimEnd('\')
$logDir = Join-Path $root '.run'
if (-not (Test-Path $logDir)) { New-Item -ItemType Directory -Path $logDir -Force | Out-Null }
$log = Join-Path $logDir 'autostart.log'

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
function WaitPort($p, $sec) {
  $end = (Get-Date).AddSeconds($sec)
  while ((Get-Date) -lt $end) {
    if (PortOpen $p) { return $true }
    Start-Sleep -Milliseconds 800
  }
  return $false
}

W "================ autostart begin (root=$root) ================"

# ---- 0.5) load local credentials from .env (git-ignored) ----
# The repo ships NO credentials. Real values live in <root>\.env (see .env.example).
# Precedence: .env > machine/user environment > built-in non-secret defaults.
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

# 0) let the user session settle after logon
Start-Sleep -Seconds 10

# 1) PostgreSQL: Windows service, should already be Automatic
$pg = Get-Service 'postgresql-x64-17'
if ($null -eq $pg) {
  W "WARN postgresql-x64-17 service not found"
} elseif ($pg.Status -ne 'Running') {
  Start-Service 'postgresql-x64-17'
  W "postgres service started"
} else {
  W "postgres service already running"
}

# 2) Ollama (embedding backend on 11434)
# Pin OLLAMA_MODELS when the machine has more than one model store; without it ollama may
# fall back to another store and every embedding request fails with 404 "model not found".
$ollamaModels = Get-KhEnv 'KH_OLLAMA_MODELS' ''
if ($ollamaModels) { $env:OLLAMA_MODELS = $ollamaModels }
if (PortOpen 11434) {
  W "ollama already listening"
} else {
  $ollama = Join-Path $env:LOCALAPPDATA 'Programs\Ollama\ollama.exe'
  if (Test-Path $ollama) {
    Start-Process -FilePath $ollama -ArgumentList 'serve' -WindowStyle Hidden
    W "ollama serve launched"
    if (WaitPort 11434 90) { W "ollama ready" } else { W "WARN ollama not ready within 90s" }
  } else {
    W "WARN ollama.exe not found at $ollama"
  }
}

# 3) application services - EACH component independently idempotent
#    (do not gate the whole stack on 5173: A/B/nginx may be dead while vite is alive)
#    Every launcher below uses -WindowStyle Hidden + output redirection so NO console
#    window appears on the desktop. "Minimized" is NOT enough: it still leaves a
#    taskbar button. Start-Process alone cannot avoid the initial conhost creation,
#    so the console is hidden from the very first frame instead.
$py     = Join-Path $root 'backend-python\.venv\Scripts\python.exe'
$beA    = Join-Path $root 'backend-python'
$beB    = Join-Path $root 'backend-b'
$fe     = Join-Path $root 'frontend-vue'
# External tool paths are machine-specific; override via .env when they differ.
$nginxDir = Get-KhEnv 'KH_NGINX_DIR' 'D:\kh-nginx-demo'
$nginx  = Join-Path $nginxDir 'bin\nginx.exe'
$npmCmd = Get-KhEnv 'KH_NPM_CMD' 'D:\node\npm.cmd'

# env for backend A / B (same keys as start_all.cmd)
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
# 与 start_all.cmd / backend-python\.env / .env 保持同一口径，避免两套启动方式行为不一致。
$env:PYBACKEND_KB_DELETE_ENABLED        = 'false'
$env:PYBACKEND_KB_DELETE_NATIVE_ENABLED = 'true'
$env:PYBACKEND_KB_MEMBER_ENABLED        = 'true'
$env:KH_JWT_SECRET                      = $jwt
$env:KH_A_BASE                          = 'http://127.0.0.1:8010'
$env:KH_EMBEDDING_PROVIDER            = 'ollama'
$env:KH_EMBEDDING_MODEL               = 'bge-m3'

if (PortOpen 8010) {
  W "skip backend A (8010 already listening)"
} elseif (Test-Path $py) {
  $stamp = Get-Date -Format 'yyyyMMdd_HHmmss'
  $out = Join-Path $logDir ("a_out_$stamp.log")
  $err = Join-Path $logDir ("a_err_$stamp.log")
  Start-Process -FilePath $py -ArgumentList 'run_a.py' -WorkingDirectory $beA -WindowStyle Hidden -RedirectStandardOutput $out -RedirectStandardError $err
  W "backend A launched (8010, hidden)"
} else { W "ERROR python venv not found: $py" }

if (PortOpen 8001) {
  W "skip backend B (8001 already listening)"
} elseif (Test-Path $py) {
  $stamp = Get-Date -Format 'yyyyMMdd_HHmmss'
  $out = Join-Path $logDir ("b_out_$stamp.log")
  $err = Join-Path $logDir ("b_err_$stamp.log")
  Start-Process -FilePath $py -ArgumentList '-m','uvicorn','app.main:app','--host','127.0.0.1','--port','8001' -WorkingDirectory $beB -WindowStyle Hidden -RedirectStandardOutput $out -RedirectStandardError $err
  W "backend B launched (8001, hidden)"
} else { W "ERROR python venv not found: $py" }

if (PortOpen 8080) {
  W "skip nginx (8080 already listening)"
} elseif (Test-Path $nginx) {
  Start-Process -FilePath $nginx -ArgumentList '-p',"$nginxDir\bin\",'-c',"$nginxDir\nginx-demo.conf" -WorkingDirectory $nginxDir -WindowStyle Hidden
  W "nginx launched (8080)"
} else { W "ERROR nginx not found: $nginx" }

if (PortOpen 5173) {
  W "skip frontend vite (5173 already listening)"
} elseif (Test-Path $npmCmd) {
  # VITE_NGINX_PORT must be exported here: vite.config.ts reads process.env, so without
  # it /api is proxied straight to backend A (8010) and the B-only routes (contracts,
  # drafts, cases, overview/b) return 404 instead of being routed by nginx.
  $env:VITE_NGINX_PORT = '8080'
  $stamp = Get-Date -Format 'yyyyMMdd_HHmmss'
  $out = Join-Path $logDir ("front_out_$stamp.log")
  $err = Join-Path $logDir ("front_err_$stamp.log")
  Start-Process -FilePath 'cmd.exe' -ArgumentList '/c',"`"$npmCmd`"",'run','dev','--','--host','127.0.0.1','--port','5173' -WorkingDirectory $fe -WindowStyle Hidden -RedirectStandardOutput $out -RedirectStandardError $err
  W "frontend vite launched (5173, proxy -> nginx 8080, hidden)"
} else { W "ERROR npm.cmd not found: $npmCmd" }

# 4) wait until the app is actually serving
$a = WaitPort 8010 120
$b = WaitPort 8001 120
$n = WaitPort 8080 120
$f = WaitPort 5173 180
W "readiness: A8010=$a B8001=$b nginx8080=$n front5173=$f"

# 5) open the browser on the home page (retry a few times if the dev server needs one more second)
if ($f) {
  $ok = $false
  for ($i = 0; $i -lt 10; $i++) {
    try {
      $r = Invoke-WebRequest -Uri 'http://127.0.0.1:5173/home' -UseBasicParsing -TimeoutSec 5
      if ($r.StatusCode -eq 200) { $ok = $true; break }
    } catch {}
    Start-Sleep -Seconds 2
  }
  if ($ok) {
    Start-Process 'http://127.0.0.1:5173/home'
    W "browser opened: http://127.0.0.1:5173/home"
  } else {
    W "WARN /home did not answer 200; browser not opened"
  }
} else {
  W "ERROR frontend did not come up in 180s"
}

W "================ autostart end ================"
