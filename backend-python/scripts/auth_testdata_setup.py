"""初始化/清理**独立测试库** `WeKnora_AuthTest` 的认证测试数据。

安全边界：
- 只操作测试库 `WeKnora_AuthTest`，绝不触碰业务库 `WeKnora`；
- 只删除本脚本创建的数据（固定 UUID / 固定 tenant 名前缀 / 固定 email）；
- 测试密码随机生成，保存到 backend-python/.secrets/auth_test_account.env（gitignored），
  密码/哈希永不打印；
- 不创建 system_admin 用户。

用法：
    python backend-python/scripts/auth_testdata_setup.py --reset   # 清理并重建测试数据
    python backend-python/scripts/auth_testdata_setup.py --cleanup # 仅清理
"""

from __future__ import annotations

import argparse
import secrets
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

from app.core.security import hash_password  # noqa: E402

TEST_DB = "WeKnora_AuthTest"
CONTAINER = "WeKnora-postgres"
ADMIN_USER = "postgres"
SECRETS_DIR = PROJECT_ROOT / ".secrets"
SECRETS_FILE = SECRETS_DIR / "auth_test_account.env"

TENANT_A_NAME = "AuthTest-TenantA"
TENANT_B_NAME = "AuthTest-TenantB"
ACTIVE_USER_ID = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa"
ACTIVE_USER_EMAIL = "auth-test@example.local"
ACTIVE_USERNAME = "auth_test_user"
DISABLED_USER_ID = "bbbbbbbb-2222-4222-8222-bbbbbbbbbbbb"
DISABLED_USER_EMAIL = "auth-disabled@example.local"
DISABLED_USERNAME = "auth_disabled_user"


def _psql(sql: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", "exec", "-i", CONTAINER, "psql", "-U", ADMIN_USER, "-d", TEST_DB, "-v", "ON_ERROR_STOP=1", "-q"],
        input=sql,
        text=True,
        capture_output=True,
        check=False,
    )


def _load_or_create_password() -> str:
    SECRETS_DIR.mkdir(parents=True, exist_ok=True)
    values: dict[str, str] = {}
    if SECRETS_FILE.exists():
        for line in SECRETS_FILE.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                key, _, value = line.partition("=")
                values[key.strip()] = value.strip()
    if values.get("AUTH_TEST_PASSWORD"):
        return values["AUTH_TEST_PASSWORD"]
    password = secrets.token_urlsafe(18)
    SECRETS_FILE.write_text(
        "# 自动生成：独立测试库 WeKnora_AuthTest 的测试账号（禁止提交/外传/打印）\n"
        f"AUTH_TEST_USER_EMAIL={ACTIVE_USER_EMAIL}\n"
        f"AUTH_TEST_PASSWORD={password}\n"
        f"AUTH_TEST_DISABLED_EMAIL={DISABLED_USER_EMAIL}\n"
        f"AUTH_TEST_DISABLED_PASSWORD={password}\n",
        encoding="utf-8",
        newline="\n",
    )
    try:
        SECRETS_FILE.chmod(0o600)
    except OSError:
        pass
    return password


CLEANUP_SQL = f"""
DELETE FROM tenant_members WHERE user_id IN ('{ACTIVE_USER_ID}', '{DISABLED_USER_ID}');
DELETE FROM auth_tokens WHERE user_id IN ('{ACTIVE_USER_ID}', '{DISABLED_USER_ID}');
DELETE FROM users WHERE id IN ('{ACTIVE_USER_ID}', '{DISABLED_USER_ID}');
DELETE FROM tenants WHERE name IN ('{TENANT_A_NAME}', '{TENANT_B_NAME}');
"""


def build_seed_sql(password_hash: str) -> str:
    return f"""
INSERT INTO tenants (name, description, status, business, created_at, updated_at)
VALUES ('{TENANT_A_NAME}', 'auth integration test tenant A', 'active', '', now(), now())
RETURNING id \\gset
INSERT INTO tenants (name, description, status, business, created_at, updated_at)
VALUES ('{TENANT_B_NAME}', 'auth integration test tenant B', 'active', '', now(), now())
RETURNING id \\gset
-- 用名称回查，避免依赖序列值
INSERT INTO users (id, username, email, password_hash, avatar, tenant_id, is_active,
                   can_access_all_tenants, is_system_admin, preferences, created_at, updated_at)
SELECT '{ACTIVE_USER_ID}', '{ACTIVE_USERNAME}', '{ACTIVE_USER_EMAIL}', '{password_hash}', '',
       (SELECT id FROM tenants WHERE name = '{TENANT_A_NAME}'), true, false, false, '{{}}'::jsonb, now(), now()
WHERE NOT EXISTS (SELECT 1 FROM users WHERE id = '{ACTIVE_USER_ID}');
INSERT INTO users (id, username, email, password_hash, avatar, tenant_id, is_active,
                   can_access_all_tenants, is_system_admin, preferences, created_at, updated_at)
SELECT '{DISABLED_USER_ID}', '{DISABLED_USERNAME}', '{DISABLED_USER_EMAIL}', '{password_hash}', '',
       (SELECT id FROM tenants WHERE name = '{TENANT_A_NAME}'), false, false, false, '{{}}'::jsonb, now(), now()
WHERE NOT EXISTS (SELECT 1 FROM users WHERE id = '{DISABLED_USER_ID}');
INSERT INTO tenant_members (user_id, tenant_id, role, status, joined_at, created_at, updated_at)
SELECT '{ACTIVE_USER_ID}', (SELECT id FROM tenants WHERE name = '{TENANT_A_NAME}'), 'owner', 'active', now(), now(), now()
WHERE NOT EXISTS (
  SELECT 1 FROM tenant_members WHERE user_id = '{ACTIVE_USER_ID}'
    AND tenant_id = (SELECT id FROM tenants WHERE name = '{TENANT_A_NAME}')
);
INSERT INTO tenant_members (user_id, tenant_id, role, status, joined_at, created_at, updated_at)
SELECT '{ACTIVE_USER_ID}', (SELECT id FROM tenants WHERE name = '{TENANT_B_NAME}'), 'viewer', 'active', now(), now(), now()
WHERE NOT EXISTS (
  SELECT 1 FROM tenant_members WHERE user_id = '{ACTIVE_USER_ID}'
    AND tenant_id = (SELECT id FROM tenants WHERE name = '{TENANT_B_NAME}')
);
INSERT INTO tenant_members (user_id, tenant_id, role, status, joined_at, created_at, updated_at)
SELECT '{DISABLED_USER_ID}', (SELECT id FROM tenants WHERE name = '{TENANT_A_NAME}'), 'owner', 'active', now(), now(), now()
WHERE NOT EXISTS (
  SELECT 1 FROM tenant_members WHERE user_id = '{DISABLED_USER_ID}'
    AND tenant_id = (SELECT id FROM tenants WHERE name = '{TENANT_A_NAME}')
);
"""


def main() -> int:
    parser = argparse.ArgumentParser(description="Seed/cleanup auth test data in isolated test DB")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--reset", action="store_true", help="cleanup then seed")
    group.add_argument("--cleanup", action="store_true", help="cleanup only")
    args = parser.parse_args()

    if args.cleanup:
        result = _psql(CLEANUP_SQL)
        if result.returncode != 0:
            print(f"[FAIL] cleanup: {result.stderr.strip()[:200]}")
            return 1
        print("[OK] cleanup test data (AuthTest tenants/users/tokens/memberships)")
        return 0

    password = _load_or_create_password()
    password_hash = hash_password(password, rounds=10)
    if "'" in password_hash:  # bcrypt 字符集不含单引号；防御式
        print("[FAIL] unexpected hash characters")
        return 1

    cleanup = _psql(CLEANUP_SQL)
    if cleanup.returncode != 0:
        print(f"[FAIL] pre-clean: {cleanup.stderr.strip()[:200]}")
        return 1
    seeded = _psql(build_seed_sql(password_hash))
    if seeded.returncode != 0:
        print(f"[FAIL] seed: {seeded.stderr.strip()[:200]}")
        return 1

    verify = _psql(
        "SELECT (SELECT count(*) FROM users WHERE id IN "
        f"('{ACTIVE_USER_ID}','{DISABLED_USER_ID}')), "
        f"(SELECT count(*) FROM tenants WHERE name LIKE 'AuthTest-%'), "
        "(SELECT count(*) FROM tenant_members WHERE user_id = 'aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa');"
    )
    print("[OK] test data seeded (isolated DB WeKnora_AuthTest only)")
    print(f"[INFO] secrets file: {SECRETS_FILE} (password never printed)")
    print(f"[INFO] verify counts (users,tenants,memberships): {verify.stdout.strip()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
