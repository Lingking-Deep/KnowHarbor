"""演示数据种子（幂等）：1 份合同（4 条风险条款）、1 份文书草稿、1 个案件（2 条时间线 + 1 条材料）。

口径：
- 用户表与后端 A 的演示账号一一对应（id / email / role 相同），
  这样 A 登录签发的 JWT 在 B 侧验签后能查到同一个用户；
- 所有统计都来自这些真实行，接口里不存在写死数字；
- 重复启动不会重复插入（先查 `users` 是否已有数据）。
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from typing import Any

from app.db import Database, dumps_list, new_id, now_iso
from app.services.common import (
    analyse_contract_text,
    word_count,
    worst_risk,
)
from app.services.templates import build_draft_content
from app.settings import Settings

DEMO_TENANT_ID = 1

DEMO_USERS: tuple[dict[str, Any], ...] = (
    {"id": 1, "email": "admin@knowharbor.local", "name": "演示管理员", "role": "owner"},
    {"id": 2, "email": "lawyer@knowharbor.local", "name": "王律师", "role": "editor"},
    {"id": 3, "email": "viewer@knowharbor.local", "name": "演示访客", "role": "viewer"},
)

DEMO_CASE: dict[str, Any] = {
    "name": "张某诉某贸易公司买卖合同纠纷",
    "case_no": "（2026）粤0106民初128号",
    "case_type": "合同纠纷",
    "owner_name": "王律师",
    "stage": "一审举证",
    "status": "办理中",
    "description": "买方以货物质量不符合约定为由主张解除合同并赔偿检测费、仓储费，卖方以瑕疵不影响使用抗辩。",
    "parties": ["张某", "某贸易公司"],
}

DEMO_CONTRACT_NAME = "设备采购合同（演示）.txt"
DEMO_CONTRACT_TEXT = (
    "设备采购合同\n\n"
    "甲方：甲电子科技有限公司\n"
    "乙方：乙贸易有限公司\n\n"
    "第一条 标的\n"
    "乙方向甲方采购电子元件一批，规格型号见附件一《技术规格书》。\n\n"
    "第二条 价款与付款\n"
    "合同总价款人民币 125 万元。甲方应于合同生效后 10 个工作日内支付 30% 预付款，"
    "验收合格后 10 个工作日内支付 60%，质保期满后支付剩余 10%。\n\n"
    "第三条 质量与验收\n"
    "质量标准为行业标准，验收期为到货后 7 日；质量异议应在验收期内书面提出。\n\n"
    "第四条 违约责任\n"
    "任何一方逾期履行的，应按合同总价款的日万分之五支付违约金；"
    "违约金不足以弥补损失的，还应赔偿实际损失。\n\n"
    "第五条 合同解除\n"
    "甲方有权在乙方逾期交货超过 30 日时单方解除合同，乙方不享有对等解除权。\n\n"
    "第六条 保密\n"
    "双方对因履行本合同知悉的商业秘密负有保密义务。\n"
)

DEMO_DRAFT: dict[str, Any] = {
    "title": "民事起诉状（张某诉某贸易公司）",
    "doc_type": "民事起诉状",
    "facts": (
        "2025 年 9 月，原告向被告采购电子元件一批，合同约定质量标准为行业标准。"
        "到货后原告发现约三成元件存在引脚氧化，经第三方检测无法直接上机使用。"
        "原告于到货后第 7 日书面通知被告要求换货，被告以“外观瑕疵不影响使用”为由拒绝。"
    ),
    "basis": [
        "《中华人民共和国民法典》第五百七十七条：当事人一方不履行合同义务或者履行合同义务不符合约定的，应当承担继续履行、采取补救措施或者赔偿损失等违约责任。",
        "《中华人民共和国民法典》第五百六十三条：因不可抗力或者一方违约致使不能实现合同目的的，当事人可以解除合同。",
        "《中华人民共和国民法典》第六百一十五条：出卖人应当按照约定的质量要求交付标的物。",
    ],
}

DEMO_TIMELINE: tuple[dict[str, Any], ...] = (
    {
        "offset_days": -3,
        "title": "证据交换",
        "detail": "双方在法院主持下完成第一次证据交换，被告提交质量检测报告一份。",
        "actor": "王律师",
    },
    {
        "offset_days": -9,
        "title": "立案受理",
        "detail": "案件通过立案审查，进入一审普通程序，承办法官已确定。",
        "actor": "演示管理员",
    },
)

DEMO_MATERIAL: dict[str, Any] = {
    "source_type": "document",
    "source_id": "doc_demo_material_001",
    "title": "买卖合同（原件扫描件）.pdf",
    "snippet": "第二条 质量标准为行业标准……到货后 7 日内完成验收。",
}


async def seed_if_empty(db: Database, settings: Settings) -> dict[str, object]:
    """首次启动灌入演示数据；已有用户则跳过（幂等）。"""
    existing = await db.scalar("SELECT COUNT(*) FROM users")
    if existing:
        return {"seeded": False, "reason": "users already exist"}
    if not settings.seed_demo_data:
        return {"seeded": False, "reason": "KH_SEED_DEMO_DATA=false"}

    ts = now_iso()
    # PG 不支持 `INSERT OR IGNORE`，统一走标准 `ON CONFLICT DO NOTHING`（SQLite 3.24+ 同样支持）
    for user in DEMO_USERS:
        await db.execute(
            """
            INSERT INTO users (id, email, name, tenant_id, role, status, created_at)
            VALUES (:id, :email, :name, :tenant_id, :role, 'active', :ts)
            ON CONFLICT DO NOTHING
            """,
            {
                "id": user["id"],
                "email": user["email"],
                "name": user["name"],
                "tenant_id": DEMO_TENANT_ID,
                "role": user["role"],
                "ts": ts,
            },
        )

    # ---- 案件 ----
    case_id = new_id("case_")
    await db.execute(
        """
        INSERT INTO cases (id, tenant_id, name, case_no, case_type, owner_name, stage, status,
                           description, parties, created_at, updated_at)
        VALUES (:id, :tenant_id, :name, :case_no, :case_type, :owner_name, :stage, :status,
                :description, :parties, :ts, :ts)
        """,
        {
            "id": case_id,
            "tenant_id": DEMO_TENANT_ID,
            "name": DEMO_CASE["name"],
            "case_no": DEMO_CASE["case_no"],
            "case_type": DEMO_CASE["case_type"],
            "owner_name": DEMO_CASE["owner_name"],
            "stage": DEMO_CASE["stage"],
            "status": DEMO_CASE["status"],
            "description": DEMO_CASE["description"],
            "parties": dumps_list(DEMO_CASE["parties"]),
            "ts": ts,
        },
    )
    for item in DEMO_TIMELINE:
        at = _offset_iso(item["offset_days"])
        await db.execute(
            """
            INSERT INTO case_timeline (id, case_id, tenant_id, at, title, detail, actor, created_at)
            VALUES (:id, :case_id, :tenant_id, :at, :title, :detail, :actor, :ts)
            """,
            {
                "id": new_id("tl_"),
                "case_id": case_id,
                "tenant_id": DEMO_TENANT_ID,
                "at": at,
                "title": item["title"],
                "detail": item["detail"],
                "actor": item["actor"],
                "ts": ts,
            },
        )
    await db.execute(
        """
        INSERT INTO case_materials (id, case_id, tenant_id, source_type, source_id, title,
                                    snippet, created_by, created_at)
        VALUES (:id, :case_id, :tenant_id, :source_type, :source_id, :title, :snippet, 2, :ts)
        """,
        {
            "id": new_id("mat_"),
            "case_id": case_id,
            "tenant_id": DEMO_TENANT_ID,
            "source_type": DEMO_MATERIAL["source_type"],
            "source_id": DEMO_MATERIAL["source_id"],
            "title": DEMO_MATERIAL["title"],
            "snippet": DEMO_MATERIAL["snippet"],
            "ts": ts,
        },
    )

    # ---- 合同（含风险条款）----
    contract_id = new_id("ct_")
    analysis = analyse_contract_text(DEMO_CONTRACT_TEXT)
    clauses = analysis["clauses"]
    await db.execute(
        """
        INSERT INTO contracts (id, tenant_id, name, status, risk_level, risk_count, parties,
                               amount, clauses_count, case_id, file_name, storage_path, sha256,
                               size, doc_type, summary, created_by, created_at, updated_at)
        VALUES (:id, :tenant_id, :name, 'completed', :risk_level, :risk_count, :parties,
                :amount, :clauses_count, :case_id, :file_name, '', :sha256,
                :size, '合同', :summary, 2, :ts, :ts)
        """,
        {
            "id": contract_id,
            "tenant_id": DEMO_TENANT_ID,
            "name": DEMO_CONTRACT_NAME,
            "risk_level": worst_risk([c["risk_level"] for c in clauses]),
            "risk_count": len(clauses),
            "parties": dumps_list(analysis["parties"]),
            "amount": analysis["amount"],
            "clauses_count": len(clauses),
            "case_id": case_id,
            "file_name": DEMO_CONTRACT_NAME,
            "sha256": hashlib.sha256(DEMO_CONTRACT_TEXT.encode("utf-8")).hexdigest(),
            "size": len(DEMO_CONTRACT_TEXT.encode("utf-8")),
            "summary": analysis["summary"],
            "ts": ts,
        },
    )
    for item in clauses:
        await db.execute(
            """
            INSERT INTO contract_clauses (id, contract_id, seq, location, risk_level,
                                          issue, suggestion, created_at, updated_at)
            VALUES (:id, :contract_id, :seq, :location, :risk_level, :issue, :suggestion, :ts, :ts)
            """,
            {
                "id": new_id("cl_"),
                "contract_id": contract_id,
                "seq": item["seq"],
                "location": item["location"],
                "risk_level": item["risk_level"],
                "issue": item["issue"],
                "suggestion": item["suggestion"],
                "ts": ts,
            },
        )
    await db.execute(
        """
        INSERT INTO b_task_runs (task_id, tenant_id, task_type, status, attempt, max_attempts,
                                 resource_id, idempotency_key, lease_holder, last_error,
                                 scheduled_at, started_at, finished_at, created_at, updated_at)
        VALUES (:task_id, :tenant_id, 'contract:review', 'succeeded', 1, 3, :resource_id,
                :idem, NULL, NULL, :ts, :ts, :ts, :ts, :ts)
        """,
        {
            "task_id": new_id("btask_"),
            "tenant_id": DEMO_TENANT_ID,
            "resource_id": contract_id,
            "idem": f"review:{contract_id}",
            "ts": ts,
        },
    )

    # ---- 文书草稿 ----
    draft_id = new_id("dr_")
    content = build_draft_content(
        doc_type=str(DEMO_DRAFT["doc_type"]),
        title=str(DEMO_DRAFT["title"]),
        facts=str(DEMO_DRAFT["facts"]),
        basis=list(DEMO_DRAFT["basis"]),
        case={
            "name": DEMO_CASE["name"],
            "case_no": DEMO_CASE["case_no"],
            "case_type": DEMO_CASE["case_type"],
            "parties": DEMO_CASE["parties"],
        },
    )
    await db.execute(
        """
        INSERT INTO drafts (id, tenant_id, title, doc_type, case_id, status, word_count,
                            facts, basis, content, archived_target_type, archived_target_id,
                            created_by, created_at, updated_at)
        VALUES (:id, :tenant_id, :title, :doc_type, :case_id, 'generated', :wc,
                :facts, :basis, :content, NULL, NULL, 2, :ts, :ts)
        """,
        {
            "id": draft_id,
            "tenant_id": DEMO_TENANT_ID,
            "title": DEMO_DRAFT["title"],
            "doc_type": DEMO_DRAFT["doc_type"],
            "case_id": case_id,
            "wc": word_count(content),
            "facts": DEMO_DRAFT["facts"],
            "basis": dumps_list(DEMO_DRAFT["basis"]),
            "content": content,
            "ts": ts,
        },
    )

    return {
        "seeded": True,
        "users": len(DEMO_USERS),
        "case_id": case_id,
        "contract_id": contract_id,
        "draft_id": draft_id,
        "clauses": len(clauses),
    }


def _offset_iso(days: int) -> str:
    moment = datetime.now(timezone.utc) + timedelta(days=days)
    return moment.isoformat(timespec="seconds")


__all__ = [
    "DEMO_CASE",
    "DEMO_CONTRACT_NAME",
    "DEMO_CONTRACT_TEXT",
    "DEMO_DRAFT",
    "DEMO_TENANT_ID",
    "DEMO_USERS",
    "seed_if_empty",
]
