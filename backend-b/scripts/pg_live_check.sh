#!/usr/bin/env bash
# 在隔离 PostgreSQL 库执行 sql/pg_ddl.sql（临时 schema，结束 DROP SCHEMA CASCADE）。
# 用法（WSL/Linux）：
#   KH_PG_PASSWORD=... bash scripts/pg_live_check.sh
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOST="${KH_PG_HOST:-127.0.0.1}"
PORT="${KH_PG_PORT:-5432}"
USER="${KH_PG_USER:-kh_ddl_test}"
DB="${KH_PG_DATABASE:-kh_ddl_test_20261205}"
export PGPASSWORD="${KH_PG_PASSWORD:-kh_ddl_test_pw}"
if ! command -v psql >/dev/null 2>&1; then
  echo "[live] SKIP 未找到 psql"
  exit 2
fi
SCHEMA="kh_ddl_verify_$(date +%s)_$$"
TMP="$(mktemp)"
PSQL=(psql -h "$HOST" -p "$PORT" -U "$USER" -d "$DB" -v ON_ERROR_STOP=1 -tA)
cleanup() {
  "${PSQL[@]}" -c "DROP SCHEMA IF EXISTS \"$SCHEMA\" CASCADE" >/dev/null 2>&1 || true
  rm -f "$TMP"
}
trap cleanup EXIT
echo "== 真库校验：$USER@$HOST:$PORT/$DB schema=$SCHEMA =="
"${PSQL[@]}" -c "CREATE SCHEMA \"$SCHEMA\"" >/dev/null
{ echo "SET search_path TO \"$SCHEMA\";"; cat "$ROOT/sql/pg_ddl.sql"; } > "$TMP"
"${PSQL[@]}" -f "$TMP" >/dev/null
tables=$("${PSQL[@]}" -c "SELECT count(*) FROM information_schema.tables WHERE table_schema='$SCHEMA'")
actual=$("${PSQL[@]}" -c "SELECT string_agg(table_name, ' ' ORDER BY table_name) FROM information_schema.tables WHERE table_schema='$SCHEMA'")
expected="archive_links b_task_runs case_materials case_timeline cases contract_clauses contracts drafts users"
indexes=$("${PSQL[@]}" -c "SELECT count(*) FROM pg_indexes WHERE schemaname='$SCHEMA'")
pks=$("${PSQL[@]}" -c "SELECT count(*) FROM information_schema.table_constraints WHERE table_schema='$SCHEMA' AND constraint_type='PRIMARY KEY'")
fks=$("${PSQL[@]}" -c "SELECT count(*) FROM information_schema.table_constraints WHERE table_schema='$SCHEMA' AND constraint_type='FOREIGN KEY'")
echo "[live] 表数量=$tables（期望 9）：$actual"
echo "[live] 索引=$indexes 主键=$pks 外键=$fks"
if [ "$tables" -lt 8 ] || [ "$actual" != "$expected" ]; then
  echo "[live] FAIL 表集合不符合契约"
  exit 1
fi
echo "[live] PASS DDL 在真实 PostgreSQL 隔离 schema 执行成功（9 表）"