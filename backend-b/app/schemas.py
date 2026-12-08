"""接口请求/响应模型（字段名与 `openapi.yaml` 中 B 侧 schema 逐一对应）。

响应模型的作用是**由代码保证字段名与枚举**，避免手写 dict 漂移；
`data` 一律经 `Envelope[T]` 输出，错误体经 `ErrorEnvelope` 输出。
"""

from __future__ import annotations

from typing import Any, Generic, Literal, TypeVar

from pydantic import BaseModel, Field

T = TypeVar("T")

# ---------------------------------------------------------------- 枚举常量
DOC_TYPES: tuple[str, ...] = ("民事起诉状", "民事答辩状", "律师函")
CASE_TYPES: tuple[str, ...] = (
    "民商事",
    "劳动争议",
    "刑事案件",
    "行政案件",
    "知识产权",
    "合同纠纷",
    "婚姻家庭",
    "建设工程",
    "金融保险",
    "侵权责任",
    "公司股权",
    "其他",
)
CASE_STATUSES: tuple[str, ...] = ("办理中", "待开庭", "已结案")
SOURCE_TYPES: tuple[str, ...] = ("search", "draft", "contract", "document")
CONTRACT_STATUSES: tuple[str, ...] = ("pending", "reviewing", "completed", "failed")
RISK_LEVELS: tuple[str, ...] = ("high", "medium", "low")
RISK_LEVELS_ANY: tuple[str, ...] = ("high", "medium", "low", "none")
DRAFT_STATUSES: tuple[str, ...] = ("draft", "generated", "archived")
ARCHIVE_TARGETS: tuple[str, ...] = ("space", "case")

ContractStatus = Literal["pending", "reviewing", "completed", "failed"]
RiskLevel = Literal["high", "medium", "low"]
RiskLevelAny = Literal["high", "medium", "low", "none"]
DocType = Literal["民事起诉状", "民事答辩状", "律师函"]
CaseStatus = Literal["办理中", "待开庭", "已结案"]
CaseType = Literal[
    "民商事",
    "劳动争议",
    "刑事案件",
    "行政案件",
    "知识产权",
    "合同纠纷",
    "婚姻家庭",
    "建设工程",
    "金融保险",
    "侵权责任",
    "公司股权",
    "其他",
]
DraftStatus = Literal["draft", "generated", "archived"]
SourceType = Literal["search", "draft", "contract", "document"]
ArchiveTarget = Literal["space", "case"]


# ---------------------------------------------------------------- 信封
class Envelope(BaseModel, Generic[T]):
    """合并契约 v2 成功信封：`{code:0, message:"ok", data, request_id}`。"""

    code: int = 0
    message: str = "ok"
    data: T | None = None
    request_id: str = "-"


class ErrorEnvelope(BaseModel):
    """合并契约 v2 错误体：`{code, message, detail, request_id}`。"""

    code: int
    message: str
    detail: Any | None = None
    request_id: str = "-"


# ---------------------------------------------------------------- 合同（B-01 ~ B-06）
class ContractSummary(BaseModel):
    contract_id: str
    name: str
    status: ContractStatus
    risk_level: RiskLevelAny
    risk_count: int = 0
    case_id: str | None = None
    case_name: str | None = None
    created_at: str
    updated_at: str | None = None


class RiskDistribution(BaseModel):
    high: int = 0
    medium: int = 0
    low: int = 0


class ReviewTask(BaseModel):
    task_id: str
    status: str
    attempt: int = 0


class ContractDetail(ContractSummary):
    parties: list[str] = Field(default_factory=list)
    amount: float | None = None
    clauses_count: int = 0
    risk_distribution: RiskDistribution = Field(default_factory=RiskDistribution)
    review_task: ReviewTask | None = None
    summary: str = ""


class ClauseItem(BaseModel):
    clause_id: str
    location: str
    risk_level: RiskLevel
    issue: str
    suggestion: str


class ContractListData(BaseModel):
    items: list[ContractSummary] = Field(default_factory=list)
    total: int = 0


class ClauseItemListData(BaseModel):
    contract_id: str
    items: list[ClauseItem] = Field(default_factory=list)
    total: int = 0


class ContractArchiveRequest(BaseModel):
    case_id: str
    note: str | None = None


# ---------------------------------------------------------------- 文书（B-07 ~ B-13）
class DraftSummary(BaseModel):
    draft_id: str
    title: str
    doc_type: DocType
    case_id: str | None = None
    case_name: str | None = None
    status: DraftStatus
    word_count: int = 0
    created_at: str
    updated_at: str | None = None


class ArchivedTo(BaseModel):
    target_type: ArchiveTarget
    target_id: str


class DraftDetail(DraftSummary):
    facts: str = ""
    basis: list[str] = Field(default_factory=list)
    content: str = ""
    archived_to: ArchivedTo | None = None
    # 关联的案件文档（从「知识空间 → 案件库」挑选）；不加进模型会被
    # response_model 过滤掉，前端拿不到——之前就是这个坑。
    case_doc_id: str | None = None
    case_doc_name: str | None = None


class DraftListData(BaseModel):
    items: list[DraftSummary] = Field(default_factory=list)
    total: int = 0


class DraftCreateRequest(BaseModel):
    title: str = Field(min_length=1)
    doc_type: DocType
    case_id: str | None = None
    facts: str | None = None
    # 从「知识空间 → 案件库」里选中的案件文档（不是 B 侧的 case 行本身）
    case_doc_id: str | None = None
    case_doc_name: str | None = None


class DraftUpdateRequest(BaseModel):
    content: str | None = None
    facts: str | None = None
    basis: list[str] | None = None


class DraftGenerateRequest(BaseModel):
    facts: str | None = None
    basis: list[str] | None = None


class DraftArchiveRequest(BaseModel):
    target: ArchiveTarget
    target_id: str


# ---------------------------------------------------------------- 案件（B-14 ~ B-20）
class CaseSummary(BaseModel):
    case_id: str
    name: str
    case_no: str
    case_type: CaseType
    owner_name: str = ""
    stage: str
    status: CaseStatus
    updated_at: str | None = None


class CaseDetail(CaseSummary):
    description: str = ""
    parties: list[str] = Field(default_factory=list)
    materials_count: int = 0
    timeline_count: int = 0
    created_at: str


class CaseListData(BaseModel):
    items: list[CaseSummary] = Field(default_factory=list)
    total: int = 0


class CaseCreateRequest(BaseModel):
    name: str = Field(min_length=1)
    case_no: str = Field(min_length=1)
    case_type: CaseType
    owner_name: str | None = None
    description: str | None = None


class CaseUpdateRequest(BaseModel):
    stage: str | None = None
    status: CaseStatus | None = None
    owner_name: str | None = None


class MaterialItem(BaseModel):
    material_id: str
    case_id: str
    source_type: SourceType
    source_id: str = ""
    title: str
    snippet: str = ""
    created_at: str


class MaterialListData(BaseModel):
    case_id: str
    items: list[MaterialItem] = Field(default_factory=list)
    total: int = 0


class MaterialCreateRequest(BaseModel):
    source_type: SourceType
    source_id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    snippet: str | None = None


class TimelineItem(BaseModel):
    timeline_id: str
    case_id: str
    at: str
    title: str
    detail: str = ""
    actor: str = ""


class TimelineData(BaseModel):
    case_id: str
    items: list[TimelineItem] = Field(default_factory=list)


# ---------------------------------------------------------------- 归档 / 导出
class ArchiveResult(BaseModel):
    target_type: ArchiveTarget
    target_id: str
    archived_id: str | None = None
    archived_at: str


class ExportResult(BaseModel):
    draft_id: str
    filename: str
    content_type: Literal["text/plain"] = "text/plain"
    content: str


class BOverviewData(BaseModel):
    """B-21 跨模块总览（首页合同/文书/案件那 4 个数字的真实来源）。"""

    pending_contracts: int = Field(ge=0, description="待审/审查中的合同数")
    draft_drafts: int = Field(ge=0, description="未归档的文书草稿数")
    active_cases: int = Field(ge=0, description="在办案件数（status != 已结案）")
    high_risk_clauses: int = Field(ge=0, description="高风险条款数")
    total_contracts: int = Field(ge=0, description="合同总数")
    total_cases: int = Field(ge=0, description="案件总数")
    generated_at: str = Field(description="生成时间（UTC ISO）")


__all__ = [    "ARCHIVE_TARGETS",
    "ArchiveResult",
    "ArchivedTo",
    "CASE_STATUSES",
    "CASE_TYPES",
    "CONTRACT_STATUSES",
    "CaseCreateRequest",
    "CaseDetail",
    "CaseListData",
    "CaseSummary",
    "CaseUpdateRequest",
    "ClauseItem",
    "ClauseItemListData",
    "ContractArchiveRequest",
    "ContractDetail",
    "ContractListData",
    "ContractSummary",
    "DOC_TYPES",
    "DRAFT_STATUSES",
    "DraftArchiveRequest",
    "DraftCreateRequest",
    "DraftDetail",
    "DraftGenerateRequest",
    "DraftListData",
    "DraftSummary",
    "DraftUpdateRequest",
    "BOverviewData",
    "Envelope",
    "ErrorEnvelope",
    "ExportResult",
    "MaterialCreateRequest",
    "MaterialItem",
    "MaterialListData",
    "RISK_LEVELS",
    "RISK_LEVELS_ANY",
    "ReviewTask",
    "RiskDistribution",
    "SOURCE_TYPES",
    "TimelineData",
    "TimelineItem",
]
