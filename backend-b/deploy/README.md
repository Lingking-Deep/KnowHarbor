# 部署落点说明（Windows 演示机）

## 1. 目录

```
D:\知港系统\
├─ backend-b\                 # 本包（独立服务，8001；不得并进 backend-python\app\）
├─ backend-python\            # A + 共用 venv
├─ frontend-vue\              # 前端
└─ nginx-isolated\            # 可选：Nginx 1.27.4 二进制与本配置
```

## 2. 后端 B

```powershell
cd <仓库根>\backend-b
$py = "<仓库根>\backend-python\.venv\Scripts\python.exe"

$env:KH_B_DB_PATH = "data\knowharbor_b.db"
$env:KH_B_STORAGE_DIR = "data\storage"
$env:KH_A_BASE = "http://127.0.0.1:8010"
# 密钥必须与后端 A 一致；请从本机 local.env.cmd / .env 注入，不要写进脚本或仓库
$env:KH_JWT_SECRET = $env:PYBACKEND_JWT_SECRET
$env:KH_JWT_SECRET_EXTRA = ""
# 合同审查可选：真实 Key 由系统环境提供（KH_DASHSCOPE_API_KEY），不写入脚本/仓库
$env:KH_MODEL_PROVIDER = "auto"
$env:KH_REVIEW_MODEL = "deepseek-v4.1-flash-1017"
& $py -m uvicorn app.main:app --host 127.0.0.1 --port 8001
```

首次启动自动建 9 表 + 播种演示数据；`GET /health` 应 200。

## 3. 后端 A

在 A 目录用同一 `KH_JWT_SECRET` 启动 8010（A 侧已有真实 JWT，不需要 auth_stub patch）。
A 的鉴权与空间接收接口是本包联调前提；`POST /api/v1/spaces/{id}/documents` 必须可用。

## 4. Nginx

把 `deploy\kh-nginx-kh-demo.conf` 的 upstream/server 放进 `http {}`，监听 8080。
实测等价配置见 `D:\知港系统\nginx-isolated\nginx-rt\nginx-1.27.4\nginx.exe`。

```powershell
# 语法检查（示例前缀）
& "D:\知港系统\nginx-isolated\nginx-rt\nginx-1.27.4\nginx.exe" `
  -t -p "D:/kh-nginx/" -c conf/nginx.conf
```

路由规则：

| 路径 | 上游 |
|---|---|
| `/health` | A 8010 |
| `/health-b` | B 8001 |
| `^/api/v1/(contracts|drafts|cases)` | B 8001 |
| `/api/v1/qa/ask` | A 8010（SSE 关缓冲） |
| 其余 `/api/` | A 8010 |

## 5. 前端

```powershell
cd D:\知港系统\frontend-vue
$env:VITE_NGINX_PORT = "8080"
npm run dev
```

`.env.development` 已配置 `VITE_API_A_BASE=/api`、`VITE_API_B_BASE=/api/v1`；
Vite 代理 `/api` → Nginx 8080，前端不硬编码 8001。

## 6. 联调验收

```powershell
$py = "D:\知港系统\backend-python\.venv\Scripts\python.exe"
cd D:\知港系统\backend-b
& $py scripts\check_integration.py --nginx http://127.0.0.1:8080     # 5 组 / 6 断言
& $py scripts\check_demo_data.py --base http://127.0.0.1:8080        # 7/7
& $py scripts\self_check_chains.py --a http://127.0.0.1:8080 --b http://127.0.0.1:8080
& $py scripts\e2e_with_a.py --a http://127.0.0.1:8010 --b http://127.0.0.1:8001
```

## 7. 补丁说明

- B 是独立服务，**不需要**往 `backend-python\app\` 打补丁。
- 前端只需 `.env` 的 `VITE_API_B_BASE`/`VITE_NGINX_PORT` 与 Nginx location；
- A 侧已是真实 JWT（Bearer HS256），旧 `X-User-Id/X-Role` stub 已被 401 拒绝，无需额外 auth_stub patch。
