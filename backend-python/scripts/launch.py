"""后台启动 WeKnora Python 后端（跨平台，规避 PowerShell Start-Process 的环境块问题）。

为什么不用 PowerShell Start-Process：
本机宿主 shell 的环境块中存在 `NO_PROXY` / `no_proxy` 两个大小写重复的键，
PowerShell 的 Start-Process / Get-ChildItem Env: 在构造大小写敏感字典时会抛
"已添加项。字典中的关键字..."。改用 Python subprocess（Windows 下 os.environ
是大小写不敏感的，不会复制重复键）可靠地拉起独立进程。

用法：
    .venv\\Scripts\\python.exe scripts\\launch.py [--host 127.0.0.1] [--port 8000]
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
RUN_DIR = PROJECT_ROOT / ".run"
PID_FILE = RUN_DIR / "backend-python.pid"
OUT_LOG = RUN_DIR / "backend-python.out.log"
ERR_LOG = RUN_DIR / "backend-python.err.log"


def _is_running(pid: int) -> bool:
    """Windows 上 os.kill(pid, 0) 会抛 SystemError(WinError 87)，需用 OpenProcess 判断。"""
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _read_pid() -> int | None:
    if not PID_FILE.exists():
        return None
    try:
        return int(PID_FILE.read_text(encoding="utf-8").strip())
    except (ValueError, OSError):
        return None


def _http_get(url: str, timeout: float = 1.5) -> tuple[int, str]:
    # 显式禁用代理：本机存在 HTTP(S)_PROXY 变量，否则健康探测会被代理拦截。
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=timeout) as response:  # noqa: S310 - 固定本机地址
        return response.status, response.read().decode("utf-8", "replace")


def _wait_until_ready(host: str, port: int, child: subprocess.Popen, deadline_seconds: float = 20.0) -> bool:
    health_url = f"http://{host}:{port}/api/v1/health"
    started = time.monotonic()
    while time.monotonic() - started < deadline_seconds:
        if child.poll() is not None:
            return False
        try:
            status, _ = _http_get(health_url)
            if status == 200:
                return True
        except Exception:  # noqa: BLE001 - 启动期连接被拒绝属正常
            pass
        time.sleep(0.4)
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description="Launch WeKnora Python backend in background")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    RUN_DIR.mkdir(parents=True, exist_ok=True)

    existing = _read_pid()
    if existing and _is_running(existing):
        print(f"already running: PID={existing}")
        print(f"swagger: http://{args.host}:{args.port}/docs")
        return 1
    PID_FILE.unlink(missing_ok=True)

    command = [
        sys.executable,
        "-m",
        "uvicorn",
        "app.main:app",
        "--host",
        args.host,
        "--port",
        str(args.port),
    ]

    out_handle = OUT_LOG.open("ab")
    err_handle = ERR_LOG.open("ab")
    popen_kwargs: dict = {
        "cwd": str(PROJECT_ROOT),
        "stdout": out_handle,
        "stderr": err_handle,
        "stdin": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP：脱离当前 shell，避免退出时被带走
        popen_kwargs["creationflags"] = 0x00000008 | 0x00000200
    else:
        popen_kwargs["start_new_session"] = True

    child = subprocess.Popen(command, **popen_kwargs)
    out_handle.close()
    err_handle.close()
    PID_FILE.write_text(str(child.pid), encoding="utf-8")

    if not _wait_until_ready(args.host, args.port, child):
        print(f"startup failed: see {ERR_LOG}")
        if child.poll() is None:
            child.terminate()
        PID_FILE.unlink(missing_ok=True)
        return 2

    print(f"started: PID={child.pid}")
    print(f"swagger: http://{args.host}:{args.port}/docs")
    print(f"health : http://{args.host}:{args.port}/api/v1/health")
    print(f"logs   : {OUT_LOG}")
    try:
        _, body = _http_get(f"http://{args.host}:{args.port}/api/v1/health")
        print(f"probe  : {json.dumps(json.loads(body), ensure_ascii=False)}")
    except Exception:  # noqa: BLE001 - 探测失败不影响启动结论
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())