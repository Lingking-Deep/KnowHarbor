@echo off
REM 后端 B 一键启动（默认 8001）
setlocal
cd /d "%~dp0"
set SHARED=D:\知港系统\backend-python\.venv\Scripts\python.exe
if exist "%SHARED%" (
  set PY=%SHARED%
) else (
  set PY=%~dp0.venv\Scripts\python.exe
)
if not exist "%PY%" (
  echo [ERROR] 未找到 Python 解释器，请先建 venv 并 pip install -r requirements.txt
  exit /b 1
)
echo 使用解释器: %PY%
echo 启动 KnowHarbor 后端 B: http://127.0.0.1:8001  -^>  docs: /docs
"%PY%" -m uvicorn app.main:app --host 127.0.0.1 --port 8001
endlocal
