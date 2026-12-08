"""我的邀请读端点（阶段 B2）。

## 迁移范围

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | /api/v1/me/invitations | 当前用户的邀请列表（默认仅 pending） |
| GET | /api/v1/me/invitations/pending-count | 当前用户 pending 邀请数（头像角标轮询） |

接受/拒绝/撤销邀请会写 `tenant_members` / `tenant_invitations`，属业务写操作，
在只读约束下**不由** Python 接管（仍走 Go），故本模块不注册这些写路由。

## 契约对齐依据

对照 契约定义（ListMyInvitations /
CountMyPendingInvitations / projectInvitation）、
数据类型契约（TenantInvitationResponse）、
契约定义（listQuery / SweepExpired）
逐字段复刻。

- 响应信封 `{"success": true, "data": ...}`；列表为 `{"invitations": [...], "total": n}`；
- 默认仅 `status='pending'`；`include_terminal=true` 时返回全部终态；
- 排序 `id DESC`（与契约`listQuery` 一致）；
- 软删过滤 `deleted_at IS NULL`（GORM 默认行为，此处显式写出）；
- 只补 invitee/inviter 的 email/name 与 tenant_name 三个关联字段，
  与 `projectInvitation` 的 hydrate 行为一致；
- `is_share_link` / `accepted_count` 在 契约侧带 `omitempty`，
  值为零时不出现在 JSON —— 本模块按同样规则省略；
- `include_terminal` 按 Go `strings.EqualFold(q, "true")` 判定，只认 `true`
  （大小写不敏感）。不能用 FastAPI 的 bool 解析，它接受 `1`/`yes`/`on`，
  同一请求会与契约得出不同结果。

## 隔离

`invitee_user_id` 只能取自可信 `AuthPrincipal`（JWT subject），
绝不接受 query/body 传入的用户 id，防止越权读取他人邀请。

## 口径声明（重要，勿删）

当前测试栈的 Go 服务以 `coreOnly` 模式装配
（`KNOWHARBOR_SINGLE_WORKSPACE_MODE=true` → 路由契约
中 `if !coreOnly { ... RegisterMyInvitationRoutes(...) }`），
因此该部署下 契约侧 `/api/v1/me/invitations` **返回 404**。

实测证据（直连 `knowharbor-v1-test-app:8080`，带有效 admin token）：

    == 404 /api/v1/me/invitations
    404 page not found
    == 404 /api/v1/me/invitations/pending-count
    404 page not found
    == 200 /api/v1/auth/me      （对照组，证明 token 与直连链路正常）

也就是说：本模块提供的不是"把 Go 已有行为逐字搬到 Python"，而是按
AGENTS.md §2 的 V1.0 范围（成员与四级角色、邀请流程）**补齐能力**。

- 计入「Python 独立处理路由数」（B 验收口径）；
- **不计入** E1 的 A 口径（真实迁移端点数 / 312），因为 契约侧在该部署下
  没有对应的既有实现可迁移；E3 要求在报告中单列这类"能力补齐"端点。

## 懒清扫的只读等价物（重要）

契约层的 `ListByInvitee` / `CountPendingByInvitee` 在查询前都会先跑 `sweep(ctx)`：

    func (s *tenantInvitationService) sweep(ctx context.Context) {
        if _, err := s.repo.SweepExpired(ctx, s.now()); err != nil { ... }
    }
    // SweepExpired: UPDATE tenant_invitations
    //               SET status='expired', responded_at=now(), updated_at=now()
    //               WHERE status='pending' AND expires_at < now()

Python 在阶段 A 已把业务表锁成服务端只读（`default_transaction_read_only=on`），
不可能执行这条 UPDATE，也不会为了两个只读端点放宽该约束。

若什么都不做，语义就会偏离：一条 `expires_at` 已过期的 pending 行，
Go 在 sweep 后不再把它计入 pending，而 Python 会继续当成有效邀请 ——
前端头像角标会长期挂着一个"幻影 1"，收件箱里也会出现点不动的过期邀请。
契约定义注释明确说明这个角标正是靠轮询该端点维持的，所以这个偏差用户可见，
不能留。

因此这里用**只读投影**复现 sweep 的读取侧效果，不写任何行：

1. 判定条件与 `SweepExpired` 的 WHERE 一模一样：
   `status='pending' AND expires_at < now()` 的行，读取侧视作 `expired`；
2. 列表：`include_terminal=false` 时排除这些行（等价于 sweep 后它们不再是 pending）；
   `include_terminal=true` 时保留，但投影出的 `status` 为 `expired`；
3. 计数：只统计未过期的 pending 行（等价于 sweep 后的 count）。

### 已知的、刻意保留的偏差

数据库里那一行并没有被真正改写，所以两处输出会与契约有细微差别，
均为"少一个字段"而非"多或错一个字段"，且都不会误导前端：

- 过期行的 `responded_at`：契约层的 sweep 会写成触发时刻，Python 侧无值可写，
  故按 `omitempty` 规则**省略**它，而不是伪造一个时间戳。
  （`status` 已正确翻为 `expired`，前端据此禁用操作按钮，不依赖 `responded_at`。）
- 过期行的 `updated_at`：本就不在 `TenantInvitationResponse` 里，对外不可见。

Go 自身处理任何写路径时仍会把该行真正落库为 expired，两侧最终一致。
此处刻意不在 Python 侧写库，避免为两个读端点破坏阶段 A 的只读硬约束。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError, ErrorCode, bad_request
from app.core.gotime import go_time
from app.core.responses import success_body
from app.db.session import get_session, get_write_session
from app.middleware.auth import AuthPrincipal, get_principal
from app.services.kb_audit import record_kb_activity


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)

router = APIRouter(prefix="/me", tags=["我的邀请"])

STATUS_EXPIRED = "expired"

# 与 SweepExpired 的 WHERE 完全一致：这批行在读取侧视作 expired。
_OVERDUE_SQL = "(i.status = 'pending' AND i.expires_at < now())"

_INVITATION_COLUMNS = """
    i.id, i.tenant_id, i.invitee_user_id, i.invited_by, i.role, i.status,
    i.message, i.expires_at, i.responded_at, i.created_at, i.accepted_count
"""


def _go_time(value: Any) -> str | None:
    """Go RFC3339Nano 对齐（时区偏移 + 裁尾零），见 app/core/gotime.py。"""
    return go_time(value)


def _project(row: Any) -> dict[str, Any]:
    """对齐 projectInvitation：只输出有值的可选字段（Go 用 omitempty）。"""
    # 只读投影：过期仍未处理的 pending 在读取侧视作 expired（见模块 docstring）。
    status = STATUS_EXPIRED if row["is_overdue"] else row["status"]

    payload: dict[str, Any] = {
        "id": int(row["id"]),
        "tenant_id": int(row["tenant_id"]),
        "invitee_user_id": row["invitee_user_id"] or "",
        "role": row["role"],
        "status": status,
        "expires_at": _go_time(row["expires_at"]),
        "created_at": _go_time(row["created_at"]),
    }
    if row["tenant_name"]:
        payload["tenant_name"] = row["tenant_name"]
    if row["invitee_email"]:
        payload["invitee_email"] = row["invitee_email"]
    if row["invitee_name"]:
        payload["invitee_name"] = row["invitee_name"]
    if row["invited_by"]:
        payload["invited_by"] = row["invited_by"]
    if row["inviter_email"]:
        payload["inviter_email"] = row["inviter_email"]
    if row["inviter_name"]:
        payload["inviter_name"] = row["inviter_name"]
    if row["message"]:
        payload["message"] = row["message"]
    if row["responded_at"] is not None:
        payload["responded_at"] = _go_time(row["responded_at"])
    # 注意：不因 is_overdue 而补 responded_at —— 不伪造时间戳，见 docstring。
    if row["invitee_user_id"] == "":
        payload["is_share_link"] = True
    if int(row["accepted_count"] or 0):
        payload["accepted_count"] = int(row["accepted_count"])
    return payload


def _include_terminal(raw: str | None) -> bool:
    """复刻契约 strings.EqualFold(c.Query("include_terminal"), "true")。

    不用 FastAPI 的 bool 解析：它接受 "1"/"yes"/"on"，而 Go 只认 "true"
    （大小写不敏感）。Go 对 "1" 返回 false，这里必须同样返回 false，
    否则同一请求在两个后端会得到不同结果。
    """
    return (raw or "").strip().lower() == "true"


@router.get("/invitations", summary="我的邀请列表")
async def list_my_invitations(
    include_terminal: str | None = Query(
        default=None,
        description='是否包含已处理/已过期等终止态（仅识别 "true"，大小写不敏感，与契约一致）',
    ),
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict:
    want_terminal = _include_terminal(include_terminal)
    # include_terminal=false：排除已过期行（等价于 Go sweep 后它们不再是 pending）。
    status_filter = "" if want_terminal else f"AND NOT {_OVERDUE_SQL}"
    rows = (
        (
            await session.execute(
                text(
                    f"""
                    SELECT {_INVITATION_COLUMNS},
                           {_OVERDUE_SQL} AS is_overdue,
                           t.name AS tenant_name,
                           iu.email AS invitee_email,
                           iu.username AS invitee_name,
                           bu.email AS inviter_email,
                           bu.username AS inviter_name
                    FROM tenant_invitations i
                    LEFT JOIN tenants t ON t.id = i.tenant_id AND t.deleted_at IS NULL
                    LEFT JOIN users iu ON iu.id = i.invitee_user_id AND iu.deleted_at IS NULL
                    LEFT JOIN users bu ON bu.id = i.invited_by AND bu.deleted_at IS NULL
                    WHERE i.invitee_user_id = :user_id AND i.deleted_at IS NULL {status_filter}
                    ORDER BY i.id DESC
                    """
                ),
                {"user_id": principal.user["id"]},
            )
        )
        .mappings()
        .all()
    )

    invitations = [_project(r) for r in rows]
    return success_body({"invitations": invitations, "total": len(invitations)})


@router.get("/invitations/pending-count", summary="我的待处理邀请数")
async def count_my_pending_invitations(
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(get_session),
) -> dict:
    # 等价于 契约层的 sweep + CountPendingByInvitee：过期 pending 不算 pending。
    count = (
        await session.execute(
            text(
                "SELECT count(*) FROM tenant_invitations "
                "WHERE invitee_user_id = :user_id AND status = 'pending' "
                "AND deleted_at IS NULL AND expires_at >= now()"
            ),
            {"user_id": principal.user["id"]},
        )
    ).scalar_one()
    return success_body({"pending_count": int(count)})


__all__ = ["router"]


# ---------------------------------------------------------------------------
# 邀请响应（阶段 C2：纯 DB 写，不依赖任何 契约侧执行器）
# ---------------------------------------------------------------------------

async def _write_session(request: Request):
    """可写会话依赖（邀请响应必须写 tenant_invitations + tenant_members）。

    ## `get_app_settings` 的位置不能想当然

    它是 `Depends()` 用的请求级读取器（`request.app.state.settings`），
    定义在 `app/api/deps.py`；`app/core/config.py` 里只有无参的
    `get_settings()`（进程级 lru_cache 单例）。

    早期本模块写成 `from app.core.config import get_app_settings` 并在真实容器里
    直接 `ImportError` —— 所有邀请响应端点（accept / decline / accept-by-token）
    一律 500。单测不暴露它，因为单测自己注入 session 依赖、不走这条路径。
    """
    from app.api.deps import get_app_settings

    settings = get_app_settings(request)
    async for session in get_write_session(settings):
        yield session


async def _sweep_expired(session: AsyncSession) -> None:
    """把已过期的 pending 邀请翻成 expired（对齐契约 s.sweep(ctx)）。

    ## 为什么每次响应前都要 sweep

    过期的 pending 行如果不翻状态，会一直占据 `pending-count` 角标 ——
    用户看到一个点不掉的数字。Go 在 Accept / Decline / Count 三处都先 sweep，
    这里保持一致。

    只翻 `expires_at < now()` 的 pending 行；`expires_at IS NULL` 视为永不过期
    （与契约`IsExpired` 的 nil 分支一致）。
    """
    await session.execute(
        text(
            "UPDATE tenant_invitations SET status = 'expired', updated_at = now() "
            "WHERE status = 'pending' AND deleted_at IS NULL "
            "AND expires_at IS NOT NULL AND expires_at < now()"
        )
    )


@router.post("/invitations/{inv_id}/accept", summary="接受邀请")
async def accept_my_invitation(
    inv_id: int,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_write_session),
) -> dict:
    """对齐契约 AcceptMyInvitation。

    ## 状态机顺序不能改

    契约层的判定顺序是：存在 -> 归属 -> pending -> 未过期 -> 原子翻状态。
    如果把「归属」放最后，非受邀者能通过 409/410 反推"这条邀请存在且已过期"，
    属信息泄露。

    ## 翻状态用条件更新而不是先读后写

    `MarkStatusIfPending` 等价于 `UPDATE ... WHERE status='pending'`，
    影响 0 行说明并发点击已经有人赢了 —— 必须按 409 处理，不能当成成功。
    先 Read 再 Write 会让两个并发请求都通过检查，写出两条 tenant_members。

    ## 已有成员是幂等成功

    `AddMember` 撞唯一约束时 Go 回读既有成员并当成功返回。用户重复点链接
    不应该看到错误 —— 结果状态是对的。
    """
    caller = str((principal.user or {}).get("id") or "")
    if not caller:
        from app.core.exceptions import AppError, ErrorCode

        raise AppError(ErrorCode.UNAUTHORIZED, "caller user id missing", http_status=401)

    from app.core.exceptions import conflict, forbidden as forbidden_exc, not_found

    await _sweep_expired(session)

    inv = (
        await session.execute(
            text(
                "SELECT id, tenant_id, invitee_user_id, invited_by, role, status, "
                "expires_at FROM tenant_invitations "
                "WHERE id = :id AND deleted_at IS NULL LIMIT 1"
            ),
            {"id": inv_id},
        )
    ).mappings().first()
    if inv is None:
        await session.rollback()
        raise not_found("invitation not found")
    if str(inv["invitee_user_id"]) != caller:
        await session.rollback()
        raise forbidden_exc("invitation is not addressed to this user")
    if str(inv["status"]) != "pending":
        await session.rollback()
        raise conflict(f"invitation is not pending (current status: {inv['status']})")
    if inv["expires_at"] is not None and inv["expires_at"] < _now_utc():
        await session.rollback()
        raise conflict("invitation has expired")

    try:
        flipped = await session.execute(
            text(
                "UPDATE tenant_invitations SET status = 'accepted', responded_at = now(), "
                "updated_at = now() WHERE id = :id AND status = 'pending' RETURNING id"
            ),
            {"id": inv_id},
        )
        if flipped.first() is None:
            await session.rollback()
            raise conflict("invitation is not pending")

        tenant_id = int(inv["tenant_id"])
        role = str(inv["role"] or "contributor")
        existing = (
            await session.execute(
                text(
                    "SELECT id, tenant_id, user_id, role FROM tenant_members "
                    "WHERE tenant_id = :tid AND user_id = :uid AND deleted_at IS NULL LIMIT 1"
                ),
                {"tid": tenant_id, "uid": caller},
            )
        ).mappings().first()

        if existing is None:
            member = (
                await session.execute(
                    text(
                        "INSERT INTO tenant_members (tenant_id, user_id, role, invited_by) "
                        "VALUES (:tid, :uid, :role, :invited_by) "
                        "RETURNING id, tenant_id, user_id, role"
                    ),
                    {
                        "tid": tenant_id,
                        "uid": caller,
                        "role": role,
                        "invited_by": inv["invited_by"],
                    },
                )
            ).mappings().first()
        else:
            member = existing

        # 无租户账号把首个接受的空间设为默认空间（Go 同逻辑）。
        # 仅影响登录后的默认导航，授权仍以 tenant_members 为准。
        await session.execute(
            text(
                "UPDATE users SET tenant_id = :tid, updated_at = now() "
                "WHERE id = :uid AND (tenant_id = 0 OR tenant_id IS NULL)"
            ),
            {"tid": tenant_id, "uid": caller},
        )

        await record_kb_activity(
            session,
            tenant_id=tenant_id,
            kb_id="",
            action="rbac.member_added",
            target_type="tenant_member",
            target_id=str(member["id"]),
            details={"user_id": caller, "role": role, "via": "invitation"},
            actor_user_id=caller,
            actor_role=role,
        )
        await session.commit()
    except AppError:
        await session.rollback()
        raise
    except Exception:
        await session.rollback()
        raise

    return success_body(
        {
            "id": member["id"],
            "tenant_id": int(member["tenant_id"]),
            "user_id": member["user_id"],
            "role": member["role"],
        }
    )


@router.post("/invitations/{inv_id}/decline", summary="拒绝邀请")
async def decline_my_invitation(
    inv_id: int,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_write_session),
) -> dict:
    """对齐契约 DeclineMyInvitation。

    只翻状态、不建成员。判定顺序与 accept 完全一致（存在 -> 归属 -> pending），
    否则会产生"拒绝比接受更宽松"的鉴权裂缝。
    """
    caller = str((principal.user or {}).get("id") or "")
    if not caller:
        from app.core.exceptions import AppError, ErrorCode

        raise AppError(ErrorCode.UNAUTHORIZED, "caller user id missing", http_status=401)

    from app.core.exceptions import conflict, forbidden as forbidden_exc, not_found

    await _sweep_expired(session)

    inv = (
        await session.execute(
            text(
                "SELECT id, invitee_user_id, status FROM tenant_invitations "
                "WHERE id = :id AND deleted_at IS NULL LIMIT 1"
            ),
            {"id": inv_id},
        )
    ).mappings().first()
    if inv is None:
        await session.rollback()
        raise not_found("invitation not found")
    if str(inv["invitee_user_id"]) != caller:
        await session.rollback()
        raise forbidden_exc("invitation is not addressed to this user")
    if str(inv["status"]) != "pending":
        await session.rollback()
        raise conflict(f"invitation is not pending (current status: {inv['status']})")

    try:
        flipped = await session.execute(
            text(
                "UPDATE tenant_invitations SET status = 'declined', responded_at = now(), "
                "updated_at = now() WHERE id = :id AND status = 'pending' RETURNING id"
            ),
            {"id": inv_id},
        )
        if flipped.first() is None:
            await session.rollback()
            raise conflict("invitation is not pending")
        await session.commit()
    except AppError:
        await session.rollback()
        raise
    except Exception:
        await session.rollback()
        raise

    return success_body({"id": inv_id, "status": "declined"})


@router.post("/invitations/accept-by-token", summary="按分享链接 token 接受邀请")
async def accept_invitation_by_token(
    request: Request,
    principal: AuthPrincipal = Depends(get_principal),
    session: AsyncSession = Depends(_write_session),
) -> dict:
    """对齐契约 AcceptMyInvitationByToken。

    ## 为什么无效 token 返回 410 而不是 404

    Go 原文：无效/过期/撤销统一返回 `HTTP 410 Gone`，与
    `LookupInvitationByToken` 一致。410 的语义是"曾经存在但已失效" ——
    比 404 更能告诉用户"找管理员要一条新链接"，而不是"链接写错了"。

    ## 分享链接可被多人使用

    与定向邀请（`invitee_user_id` 唯一）不同，分享链接的 `invitee_user_id`
    为空、`token` 非空，且每接受一次 `accepted_count` 加一。
    因此这里**不做**归属校验，只校验 token 与名额。
    """
    body_bytes = await request.body()
    if not body_bytes:
        raise bad_request("token is required")
    try:
        payload = json.loads(body_bytes.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise bad_request("Invalid request parameters") from None
    if not isinstance(payload, dict):
        raise bad_request("Invalid request parameters")

    token = str(payload.get("token") or "").strip()
    if not token:
        raise bad_request("token is required")

    caller = str((principal.user or {}).get("id") or "")
    if not caller:
        from app.core.exceptions import AppError, ErrorCode

        raise AppError(ErrorCode.UNAUTHORIZED, "caller user id missing", http_status=401)

    from app.core.exceptions import AppError as _AE  # noqa: F401

    await _sweep_expired(session)

    inv = (
        await session.execute(
            text(
                "SELECT id, tenant_id, invited_by, role, status, expires_at, "
                "accepted_count FROM tenant_invitations "
                "WHERE token = :token AND deleted_at IS NULL LIMIT 1"
            ),
            {"token": token},
        )
    ).mappings().first()

    # 无效 / 过期 / 撤销 / 已用尽名额 -> 统一 410
    if inv is None or str(inv["status"]) != "pending":
        await session.rollback()
        raise AppError(
            ErrorCode.NOT_FOUND,
            "invitation link is invalid or has been revoked",
            http_status=410,
        )
    if inv["expires_at"] is not None and inv["expires_at"] < _now_utc():
        await session.rollback()
        raise AppError(
            ErrorCode.NOT_FOUND,
            "invitation link is invalid or has been revoked",
            http_status=410,
        )

    try:
        tenant_id = int(inv["tenant_id"])
        role = str(inv["role"] or "contributor")

        existing = (
            await session.execute(
                text(
                    "SELECT id, tenant_id, user_id, role FROM tenant_members "
                    "WHERE tenant_id = :tid AND user_id = :uid AND deleted_at IS NULL LIMIT 1"
                ),
                {"tid": tenant_id, "uid": caller},
            )
        ).mappings().first()

        if existing is None:
            member = (
                await session.execute(
                    text(
                        "INSERT INTO tenant_members (tenant_id, user_id, role, invited_by) "
                        "VALUES (:tid, :uid, :role, :invited_by) "
                        "RETURNING id, tenant_id, user_id, role"
                    ),
                    {"tid": tenant_id, "uid": caller, "role": role,
                     "invited_by": inv["invited_by"]},
                )
            ).mappings().first()
            # 只有真的新增成员才递增计数；重复接受同一条链接不应消耗名额
            await session.execute(
                text(
                    "UPDATE tenant_invitations SET accepted_count = COALESCE(accepted_count, 0) + 1, "
                    "updated_at = now() WHERE id = :id"
                ),
                {"id": inv["id"]},
            )
        else:
            member = existing

        await session.execute(
            text(
                "UPDATE users SET tenant_id = :tid, updated_at = now() "
                "WHERE id = :uid AND (tenant_id = 0 OR tenant_id IS NULL)"
            ),
            {"tid": tenant_id, "uid": caller},
        )

        await record_kb_activity(
            session,
            tenant_id=tenant_id,
            kb_id="",
            action="rbac.member_added",
            target_type="tenant_member",
            target_id=str(member["id"]),
            details={"user_id": caller, "role": role, "via": "share_link"},
            actor_user_id=caller,
            actor_role=role,
        )
        await session.commit()
    except AppError:
        await session.rollback()
        raise
    except Exception:
        await session.rollback()
        raise

    return success_body(
        {
            "id": member["id"],
            "tenant_id": int(member["tenant_id"]),
            "user_id": member["user_id"],
            "role": member["role"],
        }
    )
