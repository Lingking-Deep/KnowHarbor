"""文书框架模板（演示口径：模板化 + 依据拼接，不做法律推理）。"""

from __future__ import annotations

from datetime import date
from typing import Any

from app.db import loads_list

BLANK = "＿＿＿＿"
# 占位标记：演示/交付口径统一用 [待补充] 明示"未核实内容"，便于前端与验收脚本识别
TODO = "[待补充]"


def build_draft_content(
    *,
    doc_type: str,
    title: str,
    facts: str,
    basis: list[str],
    case: dict[str, Any] | None = None,
) -> str:
    parties = loads_list((case or {}).get("parties"))
    case_name = str((case or {}).get("name") or "")
    case_no = str((case or {}).get("case_no") or "")
    case_type = str((case or {}).get("case_type") or "")
    plaintiff = parties[0] if parties else BLANK
    defendant = parties[1] if len(parties) > 1 else BLANK
    court = "＿＿＿＿人民法院"
    stamp = date.today().isoformat()

    # 依据只收"可核实的引用"：空串/纯空白/未带出处的条目视为未核实，不写入正文
    verified = [item.strip() for item in basis if str(item).strip()]
    basis_lines = "\n".join(f"[{idx}] {item}" for idx, item in enumerate(verified, start=1)) or (
        f"{TODO}：法律依据（未检索到可核实的条文/案例，待补充）"
    )
    facts_block = facts.strip() or f"{TODO}：经核实的案件事实（待补充）"

    if doc_type == "民事起诉状":
        return (
            f"{title}\n\n"
            f"原告：{plaintiff}\n"
            f"被告：{defendant}\n"
            f"案由：{case_type or BLANK}\n"
            f"{f'关联案号：{case_no}' if case_no else ''}\n\n"
            "诉讼请求\n"
            "一、请求判令被告继续履行合同义务，并按约定支付违约金；\n"
            "二、请求判令被告承担本案诉讼费、保全费等实现债权的费用。\n\n"
            f"事实与理由\n{facts_block}\n\n"
            f"法律依据\n{basis_lines}\n\n"
            "此致\n"
            f"{court}\n\n"
            f"具状人：{plaintiff}\n"
            f"日期：{stamp}\n"
            f"（关联案件：{case_name or BLANK}）\n"
        )
    if doc_type == "民事答辩状":
        return (
            f"{title}\n\n"
            f"答辩人（被告）：{defendant}\n"
            f"被答辩人（原告）：{plaintiff}\n"
            f"案由：{case_type or BLANK}\n"
            f"{f'关联案号：{case_no}' if case_no else ''}\n\n"
            "答辩请求\n"
            "一、请求依法驳回原告的全部诉讼请求；\n"
            "二、请求判令原告承担本案诉讼费用。\n\n"
            f"事实与理由\n{facts_block}\n\n"
            f"法律依据\n{basis_lines}\n\n"
            "此致\n"
            f"{court}\n\n"
            f"答辩人：{defendant}\n"
            f"日期：{stamp}\n"
            f"（关联案件：{case_name or BLANK}）\n"
        )
    # 律师函
    return (
        "律 师 函\n\n"
        f"致：{defendant}\n"
        f"关于：{case_name or title}\n\n"
        f"本所受 {plaintiff} 委托，就上述事宜，郑重函告如下：\n\n"
        f"一、基本事实\n{facts_block}\n\n"
        f"二、法律意见\n{basis_lines}\n\n"
        "三、函告事项\n"
        "请贵方于收到本函之日起十五日内与委托人协商解决；逾期未答复，"
        "本所将依据委托人的授权采取包括提起诉讼在内的一切法律措施。\n\n"
        f"律师事务所：{TODO}\n"
        f"承办律师：{TODO}\n"
        f"日期：{stamp}\n"
    )


__all__ = ["BLANK", "build_draft_content"]
