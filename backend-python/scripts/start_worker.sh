#!/bin/sh
# KnowHarbor B2b ARQ Worker 隔离启动脚本（在测试网络内运行）。
# 用法（宿主）：docker run --rm --network <test-net> -v "<repo>/backend-python:/app" -w /app \
#   -e PYBACKEND_DATABASE_HOST=<pg> -e PYBACKEND_DATABASE_USER=<u> -e PYBACKEND_DATABASE_PASSWORD=<p> \
#   -e PYBACKEND_DATABASE_NAME=<db> -e PYBACKEND_REDIS_HOST=<redis> -e PYBACKEND_REDIS_ENABLED=true \
#   --entrypoint sh <py-img> /app/scripts/start_worker.sh
set -eu

echo "[start_worker] installing arq (if missing)..."
pip install -q "arq>=0.26,<0.29" 2>/dev/null || true

echo "[start_worker] starting arq worker (WorkerSettings) ..."
exec arq app.tasks.worker.WorkerSettings