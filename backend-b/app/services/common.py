"""视图映射与文本工具（字段名严格对齐合并契约 v2 的 B 侧 schema）。"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from app.db import loads_list

RISK_ORDER: dict[str, int] = {"high": 3, "medium": 2, "low": 1, "none": 0}


def word_count(text: str | None) -> int:
    """字数口径：去掉空白字符后的字符数（中文演示下与 Word 字数近似）。"""
    return len("".join((text or "").split()))


def safe_filename(name: str | None, fallback: str = "未命名文件") -> str:
    base = Path((name or "").replace("\\", "/")).name.strip()
    return base[:120] or fallback


def worst_risk(levels: list[str]) -> str:
    best = "none"
    for level in levels:
        if RISK_ORDER.get(level, 0) > RISK_ORDER.get(best, 0):
            best = level
    return best


def risk_counts(levels: list[str]) -> dict[str, int]:
    return {
        "high": sum(1 for lv in levels if lv == "high"),
        "medium": sum(1 for lv in levels if lv == "medium"),
        "low": sum(1 for lv in levels if lv == "low"),
    }


# ---------------------------------------------------------------- 视图
def contract_summary(row: dict[str, Any], case_name: str | None = None) -> dict[str, Any]:
    return {
        "contract_id": str(row["id"]),
        "name": str(row["name"]),
        "status": str(row["status"]),
        "risk_level": str(row["risk_level"]),
        "risk_count": int(row.get("risk_count") or 0),
        "case_id": row.get("case_id"),
        "case_name": case_name,
        "created_at": str(row["created_at"]),
        "updated_at": str(row.get("updated_at") or row["created_at"]),
    }


def clause_item(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "clause_id": str(row["id"]),
        "location": str(row["location"]),
        "risk_level": str(row["risk_level"]),
        "issue": str(row["issue"]),
        "suggestion": str(row["suggestion"]),
    }


def draft_summary(row: dict[str, Any], case_name: str | None = None) -> dict[str, Any]:
    return {
        "draft_id": str(row["id"]),
        "title": str(row["title"]),
        "doc_type": str(row["doc_type"]),
        "case_id": row.get("case_id"),
        "case_name": case_name,
        "status": str(row["status"]),
        "word_count": int(row.get("word_count") or 0),
        "created_at": str(row["created_at"]),
        "updated_at": str(row.get("updated_at") or row["created_at"]),
    }


def draft_detail(row: dict[str, Any], case_name: str | None = None) -> dict[str, Any]:
    data = draft_summary(row, case_name)
    target_type = row.get("archived_target_type")
    target_id = row.get("archived_target_id")
    data.update(
        {
            "facts": str(row.get("facts") or ""),
            "basis": loads_list(row.get("basis")),
            "content": str(row.get("content") or ""),
            "archived_to": (
                {"target_type": str(target_type), "target_id": str(target_id)}
                if target_type and target_id
                else None
            ),
            # 关联的案件文档（从「知识空间 → 案件库」挑选而来，反馈要求）
            "case_doc_id": str(row.get("case_doc_id") or "") or None,
            "case_doc_name": str(row.get("case_doc_name") or "") or None,
        }
    )
    return data


def case_summary(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "case_id": str(row["id"]),
        "name": str(row["name"]),
        "case_no": str(row["case_no"]),
        "case_type": str(row["case_type"]),
        "owner_name": str(row.get("owner_name") or ""),
        "stage": str(row.get("stage") or ""),
        "status": str(row["status"]),
        "updated_at": str(row.get("updated_at") or row["created_at"]),
    }


def case_detail(
    row: dict[str, Any], *, materials_count: int = 0, timeline_count: int = 0
) -> dict[str, Any]:
    data = case_summary(row)
    data.update(
        {
            "description": str(row.get("description") or ""),
            "parties": loads_list(row.get("parties")),
            "materials_count": int(materials_count),
            "timeline_count": int(timeline_count),
            "created_at": str(row["created_at"]),
        }
    )
    return data


def material_item(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "material_id": str(row["id"]),
        "case_id": str(row["case_id"]),
        "source_type": str(row["source_type"]),
        "source_id": str(row.get("source_id") or ""),
        "title": str(row["title"]),
        "snippet": str(row.get("snippet") or ""),
        "created_at": str(row["created_at"]),
    }


def timeline_item(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "timeline_id": str(row["id"]),
        "case_id": str(row["case_id"]),
        "at": str(row["at"]),
        "title": str(row["title"]),
        "detail": str(row.get("detail") or ""),
        "actor": str(row.get("actor") or ""),
    }


# ---------------------------------------------------------------- 合同文本的演示分析
# 演示口径：关键词规则命中 → 生成风险条款（不做法律推理），保证表格有 3~4 行真实数据。
_CLAUSE_RULES: tuple[tuple[str, str, str, str], ...] = (
    (
        "违约金",
        "high",
        "违约金比例偏高且计算基数表述模糊，存在被认定过分高于实际损失的风险",
        "将违约金上限调整为合同总价款的 10% 以内，明确以逾期部分价款为计算基数",
    ),
    (
        "解除",
        "high",
        "单方解除权约定不对等，仅一方享有任意解除权",
        "补充对等的解除条件、书面通知程序及解除后的结算与返还安排",
    ),
    (
        "不可抗力",
        "medium",
        "不可抗力条款未约定通知期限与证明责任，免责范围过宽",
        "约定事件发生后 15 日内书面通知并提交证明材料，排除商业风险",
    ),
    (
        "付款",
        "medium",
        "付款节点未与验收标准绑定，逾期付款利息缺失",
        "付款节点与阶段验收单挂钩，补充逾期付款按 LPR 计息的条款",
    ),
    (
        "保密",
        "low",
        "保密义务未约定存续期间与例外情形",
        "明确保密义务在合同终止后 3 年内继续有效，并列明已公开信息等例外",
    ),
    (
        "争议解决",
        "low",
        "争议解决条款未明确管辖法院层级，存在管辖争议空间",
        "统一约定为由甲方所在地有管辖权的人民法院管辖",
    ),
)

_FALLBACK_CLAUSES: tuple[tuple[str, str, str, str], ...] = (
    (
        "标的",
        "medium",
        "标的物描述仅列名称，未约定规格、型号与质量标准",
        "以附件形式固化技术规格书与验收标准，并约定质量异议期",
    ),
    (
        "履行期限",
        "low",
        "履行期限使用“尽快”“及时”等不确定表述",
        "将关键节点改为具体日历日，并约定顺延的书面确认程序",
    ),
    (
        "违约责任",
        "medium",
        "违约责任仅约定赔偿实际损失，缺少可执行的违约金条款",
        "增加按日计付的逾期违约金，并明确损失举证责任",
    ),
)

_AMOUNT_RE = re.compile(r"(?:人民币|RMB|¥)\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*万元")
_PARTY_RE = re.compile(r"(甲方|乙方|丙方)\s*[：:]\s*([^\s，,。;；、]{2,30})")


def analyse_contract_text(text: str, *, max_clauses: int = 4) -> dict[str, Any]:
    """按关键词规则产出风险条款 / 金额 / 当事人（确定性，可重复）。"""
    body = text or ""
    matched = [rule for rule in _CLAUSE_RULES if rule[0] in body]
    if not matched:
        matched = list(_FALLBACK_CLAUSES)
    matched = matched[:max_clauses]

    clauses = [
        {
            "seq": idx + 1,
            "location": f"第{idx + 2}条",
            "risk_level": level,
            "issue": issue,
            "suggestion": suggestion,
        }
        for idx, (_keyword, level, issue, suggestion) in enumerate(matched)
    ]

    amount: float | None = None
    match = _AMOUNT_RE.search(body)
    if match:
        try:
            amount = round(float(match.group(1).replace(",", "")) * 10000, 2)
        except ValueError:
            amount = None

    parties: list[str] = []
    for _role, name in _PARTY_RE.findall(body):
        if name not in parties:
            parties.append(name)
    return {
        "clauses": clauses,
        "risk_level": worst_risk([c["risk_level"] for c in clauses]),
        "risk_distribution": risk_counts([c["risk_level"] for c in clauses]),
        "amount": amount,
        "parties": parties[:6],
        "summary": _summarise(body),
    }


def _summarise(text: str, limit: int = 120) -> str:
    flat = " ".join((text or "").split())
    return flat[:limit]
