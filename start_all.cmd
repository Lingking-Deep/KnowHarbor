@echo off
chcp 65001 >nul
title KnowHarbor 知港 · 一键启动
cd /d "%~dp0"

echo ============================================
echo   KnowHarbor 知港 —— 演示环境启动
echo ============================================

echo [0/4] 检查端口占用（8010 / 8001 / 8080 / 5173）...
for %%P in (8010 8001 8080 5173) do (
  for /f "tokens=5" %%A in ('netstat -ano ^| findstr :%%P ^| findstr LISTENING') do (
    echo     端口 %%P 已被 PID %%A 占用，先结束它
    taskkill /PID %%A /F >nul 2>&1
  )
)
timeout /t 1 >nul

rem 真实凭据来自 local.env.cmd（已被 .gitignore 排除）；仓库内不含任何口令。
if not exist "%~dp0local.env.cmd" (
  echo.
  echo [错误] 缺少 local.env.cmd
  echo        请复制 local.env.cmd.example 为 local.env.cmd 并填入本机配置。
  echo.
  pause
  exit /b 1
)
call "%~dp0local.env.cmd"
if "%KH_PG_PASSWORD%"=="" (
  echo [错误] KH_PG_PASSWORD 未配置，请检查 local.env.cmd
  pause
  exit /b 1
)
if "%PYBACKEND_JWT_SECRET%"=="" (
  echo [错误] PYBACKEND_JWT_SECRET 未配置，请检查 local.env.cmd
  pause
  exit /b 1
)

echo [1/4] 启动后端 A（8010）...
set PYBACKEND_DATABASE_URL=postgresql+psycopg://%KH_PG_USER%:%KH_PG_PASSWORD%@%KH_PG_HOST%:%KH_PG_PORT%/%KH_PG_DB%
set PYBACKEND_REDIS_ENABLED=false
set PYBACKEND_AUTH_ENABLED=true
set PYBACKEND_JWT_SECRET=%PYBACKEND_JWT_SECRET%
set PYBACKEND_KB_CREATE_ENABLED=true
set PYBACKEND_KB_UPDATE_ENABLED=true
rem KB_DELETE_ENABLED means gateway mode (Python gate + Go executes); Go is gone -> keep false
rem deletion is handled by KB_DELETE_NATIVE_ENABLED (native chain with sync fallback)
set PYBACKEND_KB_DELETE_ENABLED=false
set PYBACKEND_KB_DELETE_NATIVE_ENABLED=true
set PYBACKEND_KB_MEMBER_ENABLED=true
set KH_EMBEDDING_PROVIDER=ollama
set KH_EMBEDDING_MODEL=bge-m3
start "KH-A-8010" /min /D "%~dp0backend-python" "%~dp0backend-python\.venv\Scripts\python.exe" run_a.py

echo [2/4] 启动后端 B（8001）...
set KH_JWT_SECRET=%PYBACKEND_JWT_SECRET%
set KH_A_BASE=http://127.0.0.1:8010
start "KH-B-8001" /min /D "%~dp0backend-b" "%~dp0backend-python\.venv\Scripts\python.exe" -m uvicorn app.main:app --host 127.0.0.1 --port 8001

echo [3/4] 启动 nginx（8080）...
start "KH-NGINX-8080" /min /D "%KH_NGINX_DIR%" "%KH_NGINX_DIR%\bin\nginx.exe" -p "%KH_NGINX_DIR%\bin\" -c "%KH_NGINX_DIR%\nginx-demo.conf"

echo [4/4] 启动前端（5173）...
start "KH-FE-5173" /min /D "%~dp0frontend-vue" cmd /c "set VITE_NGINX_PORT=8080&& npm run dev"

echo.
echo 等待 12 秒让服务就绪 ...
timeout /t 12 >nul

echo 打开浏览器 http://127.0.0.1:5173 ...
start http://127.0.0.1:5173

echo.
echo 账号：%KH_DEMO_EMAIL%
echo 密码：见 local.env.cmd 中的 KH_DEMO_PASSWORD
echo.
echo 提示：关闭演示时，在任务栏最小化的 4 个窗口里按 Ctrl+C，或直接关机。
pause
