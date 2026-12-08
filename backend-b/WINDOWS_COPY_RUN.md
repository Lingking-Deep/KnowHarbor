# Windows 拷包与重跑说明（后端 B）

> 包根：`D:\知港系统\backend-b\`
> 交付压缩包：`D:\知港系统\backend-b-windows.zip`

## 1. 解压落点（二选一，**不得并进 `backend-python\app\`**）

推荐独立服务目录：

```
D:\知港系统\backend-b\
```

或放到 A 目录的兄弟子目录：

```
D:\知港系统\backend-python\backend-b\
```

> 两者的区别只是路径；启动时 `Set-Location` 到含 `app\main.py` 的目录即可。
> 不要解压到 `backend-python\app\`，否则会与 A 的包冲突。

## 2. 解释器

优先复用演示机共用 venv：

```powershell
$py = "D:\知港系统\backend-python\.venv\Scripts\python.exe"
```

没有共用 venv：

```powershell
cd backend-b
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## 3. 离线自检（不需要 A / Nginx / 外网）

```powershell
cd D:\知港系统\backend-b
& $py -m pytest tests -v                       # 期望 145 passed
& $py scripts\check_contract.py                # 期望 PASS（21 方法 / 16 路径）
& $py scripts\validate_pg_ddl.py --no-live     # 期望静态 6/6 PASS
```

## 4. 启动 A / B

```powershell
# A：8010（A 目录）
# 密钥由本机 local.env.cmd / .env 提供（PYBACKEND_JWT_SECRET），不写入脚本或仓库
$env:KH_JWT_SECRET = $env:PYBACKEND_JWT_SECRET
$env:KH_MODEL_PROVIDER = "auto"                          # 真实 Key 由系统环境提供；无 Key 时本地确定性兜底
& $py -m uvicorn app.main:app --host 127.0.0.1 --port 8010

# B：8001（backend-b 目录，另开窗口）
$env:KH_B_DB_PATH = "data\knowharbor_b.db"
$env:KH_B_STORAGE_DIR = "data\storage"
$env:KH_A_BASE = "http://127.0.0.1:8010"
$env:KH_JWT_SECRET = $env:PYBACKEND_JWT_SECRET
$env:KH_JWT_SECRET_EXTRA = ""
# 合同审查可选：真实 Key 由系统环境提供（KH_DASHSCOPE_API_KEY），不写入脚本/仓库
$env:KH_MODEL_PROVIDER = "auto"
$env:KH_REVIEW_MODEL = "deepseek-v4.1-flash-1017"
& $py -m uvicorn app.main:app --host 127.0.0.1 --port 8001
```

健康检查：

```powershell
Invoke-RestMethod http://127.0.0.1:8010/health
Invoke-RestMethod http://127.0.0.1:8001/health
```

## 5. 联调（直连，不用 Nginx）

```powershell
cd D:\知港系统\backend-b
& $py scripts\e2e_with_a.py --a http://127.0.0.1:8010 --b http://127.0.0.1:8001
& $py scripts\self_check_chains.py --a http://127.0.0.1:8010 --b http://127.0.0.1:8001
```

期望：

- `e2e_with_a.py`：A 登录、B 401 stub、A 令牌访问 B、B→A 归档 201、A 文档回查 200、案件链路全 PASS。
- `self_check_chains.py`：两条链 + 空间归档旁支，`no_5xx=True`。

## 6. Nginx（可选，但推荐；前端只认一个入口）

把 `deploy\kh-nginx-kh-demo.conf` 放进 `http {}`，监听 8080：

```powershell
& $py scripts\check_integration.py --nginx http://127.0.0.1:8080   # 5 组 / 6 断言
& $py scripts\check_demo_data.py --base http://127.0.0.1:8080      # 7/7
& $py scripts\self_check_chains.py --a http://127.0.0.1:8080 --b http://127.0.0.1:8080
```

## 7. 前端

```powershell
cd D:\知港系统\frontend-vue
npm run typecheck
npm run build
$env:VITE_NGINX_PORT = "8080"
npm run dev
```

## 8. PostgreSQL DDL（可选）

- 离线：`python scripts\validate_pg_ddl.py --no-live` → 静态 6/6。
- 真库：设置 `KH_PG_DSN` 后跑 `python scripts\validate_pg_ddl.py`；脚本会建临时 schema、
  执行 `sql\pg_ddl.sql`、查询、`DROP SCHEMA ... CASCADE`，不动业务库。
- WSL/Linux 备选：`KH_PG_PASSWORD=... bash scripts/pg_live_check.sh`（需本机有 psql）。

## 9. 压缩包

```powershell
Get-FileHash D:\知港系统\backend-b-windows.zip -Algorithm SHA256
```

- 排除：`.venv`、`__pycache__`、`.pytest_cache`、`data`、`var`（仅保留 `var\evidence` 文本证据）、`snapshots`。
- 首次启动自动建表 + 播种演示数据（幂等）。
- 当前压缩包 SHA256 与大小见同目录 `backend-b-windows.zip.sha256`（打包后生成，避免把哈希写进包内造成自引用）。
