"""停止由 scripts/launch.py 启动的 WeKnora Python 后端。

Windows 注意：venv 的 python.exe 是启动器，会再派生一个基础解释器的子进程，
真正监听端口的是子进程。因此必须**按进程树**终止（taskkill /T），
只杀 launcher 会留下孤儿进程占用 8000 端口。

只影响该 PID 进程树，不触碰 Docker/Go 服务。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PID_FILE = PROJECT_ROOT / ".run" / "backend-python.pid"


def process_exists(pid: int) -> bool:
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


def main() -> int:
    if not PID_FILE.exists():
        print("not running: pid file not found")
        return 0

    try:
        pid = int(PID_FILE.read_text(encoding="utf-8").strip())
    except (ValueError, OSError):
        print("invalid pid file, removing it")
        PID_FILE.unlink(missing_ok=True)
        return 0

    if not process_exists(pid):
        print(f"process not found: PID={pid}")
        PID_FILE.unlink(missing_ok=True)
        return 0

    if os.name == "nt":
        # /T 终止整棵进程树（launcher + 实际 uvicorn 解释器），/F 强制
        result = subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            print(f"failed to stop PID={pid}: {result.stderr.strip() or result.stdout.strip()}")
            return 1
    else:
        try:
            os.kill(pid, 15)
        except OSError as exc:
            print(f"failed to stop PID={pid}: {exc}")
            return 1

    PID_FILE.unlink(missing_ok=True)
    print(f"stopped: PID={pid}")
    return 0


if __name__ == "__main__":
    sys.exit(main())