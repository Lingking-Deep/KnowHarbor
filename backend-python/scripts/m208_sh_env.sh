#!/bin/sh
# M2-08 shared env for isolated one-shot verification containers.
#
# Secrets are NOT stored here. The caller injects them at run time:
#   docker run --rm --entrypoint sh --network knowharbor-v1-test-net \
#     -e M208_PG_PASSWORD="$pgpw" -e M208_REDIS_PASSWORD="$rdpw" \
#     -v "J:\知港系统\backend-python:/app" -w /app m2-08-py-verify:ready \
#     -c '. scripts/m208_sh_env.sh && <command>'
#
# The password values come from the running knowharbor-v1-test-* containers
# (docker inspect), never from the repository root .env.
set -e

export PYTHONPATH=/app
export PYTHONUNBUFFERED=1

PG_HOST="${M208_PG_HOST:-knowharbor-v1-test-postgres}"
PG_PORT="${M208_PG_PORT:-5432}"
PG_USER="${M208_PG_USER:-knowharbor_test}"
PG_DB="${M208_PG_DB:-knowharbor_v1_test}"
REDIS_HOST="${M208_REDIS_HOST:-knowharbor-v1-test-redis}"

if [ -z "${M208_PG_PASSWORD:-}" ]; then
  echo "[m208] FATAL: M208_PG_PASSWORD not injected" >&2
  exit 2
fi

export PYBACKEND_DATABASE_URL="postgresql+psycopg://${PG_USER}:${M208_PG_PASSWORD}@${PG_HOST}:${PG_PORT}/${PG_DB}"
export PYBACKEND_REDIS_URL="redis://:${M208_REDIS_PASSWORD:-}@${REDIS_HOST}:6379/0"

# Test-only JWT secret (isolated stack; never a production value).
export JWT_SECRET="${M208_JWT_SECRET:-m208-isolated-test-secret-not-production}"
export PYBACKEND_JWT_SECRET="$JWT_SECRET"
export PYBACKEND_AUTH_ENABLED="${M208_AUTH_ENABLED:-false}"
export PYBACKEND_AUTH_RBAC_ENFORCED="${M208_AUTH_RBAC_ENFORCED:-false}"
export PYBACKEND_DOCS_ENABLED="true"

echo "[m208] env ready: db=${PG_DB}@${PG_HOST} redis=${REDIS_HOST}"
