"""SQLAlchemy ORM 模型（M1: overlay 权限核心，禁止映射上游表做写入）。"""

from app.models.permission import AuditEvent, Document, KBMember, KnowledgeBase, Workspace, WorkspaceMember