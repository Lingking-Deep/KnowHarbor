#!/bin/sh
# KnowHarbor B2b ARQ Worker 停止脚本（发送 SIGTERM 优雅停止）。
# arq 会在 SIGTERM 时取消 in-flight 任务（ransaction 语义下重投），等待优雅退出。
set -eu
echo "[stop_worker] sending SIGTERM to arq/uvicorn worker process..."
# 匹配 arq worker 主进程（含 app.tasks.worker.WorkerSettings）
pkill -TERM -f "app.tasks.worker.WorkerSettings" 2>/dev/null || true
echo "[stop_worker] sent."