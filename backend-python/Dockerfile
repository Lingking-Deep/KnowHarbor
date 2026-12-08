# WeKnora Python Backend (FastAPI) - 阶段 1 镜像
# 独立构建，不影响原有 weknora-app 镜像与容器。
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# 仅复制依赖清单，利用镜像层缓存
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# 应用代码、迁移脚手架与只读诊断脚本（阶段 2 不执行迁移）
COPY app ./app
COPY alembic.ini ./
COPY migrations ./migrations
COPY pyproject.toml ./
COPY scripts/diag_dependencies.py ./scripts/diag_dependencies.py

# 非 root 运行
RUN useradd --create-home --uid 10001 appuser \
    && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health', timeout=2)"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]