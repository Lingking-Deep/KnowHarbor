# 合并冻结总契约 · 40 操作速查表

> 自动从 openapi.yaml 生成，唯一基准。任何前端/mock/后端实现必须与此表一致。

| 编号 | 方法 | 路径 | 摘要 | 参数 | 请求体 | 成功响应 |
|---|---|---|---|---|---|---|
| **A-01** | POST | `/api/v1/auth/login` | 登录 | — | application/json -> #/components/schemas/LoginRequest | #/components/schemas/Envelope_LoginData_ |
| **A-02** | GET | `/api/v1/spaces` | 空间列表 | — | — | #/components/schemas/Envelope_SpaceListData_ |
| **A-03** | GET | `/api/v1/spaces/{space_id}` | 空间详情 | path:space_id* | — | #/components/schemas/Envelope_SpaceDetailData_ |
| **A-04** | GET | `/api/v1/spaces/{space_id}/members` | 空间成员 | path:space_id* | — | #/components/schemas/Envelope_SpaceMembersData_ |
| **A-05** | POST | `/api/v1/spaces/{space_id}/documents` | 上传资料 | path:space_id*, query:name*, query:doc_type | — | #/components/schemas/Envelope_UploadData_ |
| **A-06** | GET | `/api/v1/documents/{document_id}` | 文档详情 | path:document_id* | — | #/components/schemas/Envelope_DocumentDetailData_ |
| **A-07** | GET | `/api/v1/documents/{document_id}/parse-status` | 解析状态 | path:document_id* | — | #/components/schemas/Envelope_ParseStatusData_ |
| **A-08** | POST | `/api/v1/documents/{document_id}/reparse` | 解析重试 | path:document_id*, query:doc_type | — | — |
| **A-09** | POST | `/api/v1/retrieval/search` | 知识检索 | — | application/json -> #/components/schemas/SearchRequest | #/components/schemas/Envelope_SearchData_ |
| **A-10** | POST | `/api/v1/qa/ask` | 问答（SSE 流式） | — | application/json -> #/components/schemas/AskRequest | — |
| **A-11** | GET | `/api/v1/qa/{conversation_id}/citations` | 问答引用 | path:conversation_id*, query:message_id | — | #/components/schemas/Envelope_CitationData_ |
| **A-12** | GET | `/api/v1/overview` | 工作台总览 | — | — | #/components/schemas/Envelope_OverviewData_ |
| **A-13** | GET | `/api/v1/settings/general` | 常规设置 | — | — | #/components/schemas/Envelope_SettingsPanelData_ |
| **A-14** | PUT | `/api/v1/settings/general` | 保存常规设置 | — | application/json -> #/components/schemas/GeneralUpdateRequest | #/components/schemas/Envelope_SettingsPanelData_ |
| **A-15** | GET | `/api/v1/settings/profile` | 用户信息 | — | — | #/components/schemas/Envelope_SettingsPanelData_ |
| **A-16** | GET | `/api/v1/settings/members` | 成员管理 | — | — | #/components/schemas/Envelope_SettingsPanelData_ |
| **A-17** | GET | `/api/v1/settings/defaults` | 默认配置 | — | — | #/components/schemas/Envelope_SettingsPanelData_ |
| **A-18** | GET | `/api/v1/settings/infra` | 模型与向量库（模型管理 + 向量数据库引擎，只读） | — | — | #/components/schemas/Envelope_SettingsPanelData_ |
| **A-19** | GET | `/api/v1/settings/parsers` | 解析引擎（含存储引擎只读块） | — | — | #/components/schemas/Envelope_SettingsPanelData_ |
| **A-20** | PUT | `/api/v1/settings/parsers` | 切换解析引擎 | — | application/json -> #/components/schemas/ParserUpdateRequest | #/components/schemas/Envelope_SettingsPanelData_ |
| **B-01** | GET | `/api/v1/contracts` | 合同审查任务列表 | query:status, query:keyword, query:page, query:size | — | — |
| **B-02** | POST | `/api/v1/contracts/upload` | 上传待审查合同 | query:name*, query:case_id | application/json -> inline | — |
| **B-03** | GET | `/api/v1/contracts/{contract_id}` | 合同审查详情 | path:contract_id* | — | — |
| **B-04** | GET | `/api/v1/contracts/{contract_id}/clauses` | 风险条款清单 | path:contract_id* | — | — |
| **B-05** | GET | `/api/v1/contracts/{contract_id}/report` | 审查报告 | path:contract_id* | — | — |
| **B-06** | POST | `/api/v1/contracts/{contract_id}/archive` | 归档审查报告到案件 | path:contract_id* | application/json -> inline | — |
| **B-07** | GET | `/api/v1/drafts` | 文书列表 | query:case_id, query:doc_type | — | — |
| **B-08** | POST | `/api/v1/drafts` | 新建文书 | — | application/json -> inline | — |
| **B-09** | GET | `/api/v1/drafts/{draft_id}` | 文书详情 | path:draft_id* | — | — |
| **B-10** | PUT | `/api/v1/drafts/{draft_id}` | 保存草稿 | path:draft_id* | application/json -> inline | — |
| **B-11** | POST | `/api/v1/drafts/{draft_id}/generate` | 生成起草框架 | path:draft_id* | application/json -> inline | — |
| **B-12** | GET | `/api/v1/drafts/{draft_id}/export` | 导出 TXT | path:draft_id* | — | — |
| **B-13** | POST | `/api/v1/drafts/{draft_id}/archive` | 归档文书 | path:draft_id* | application/json -> inline | — |
| **B-14** | GET | `/api/v1/cases` | 案件列表 | query:status, query:case_type, query:keyword | — | — |
| **B-15** | POST | `/api/v1/cases` | 新建案件 | — | application/json -> inline | — |
| **B-16** | GET | `/api/v1/cases/{case_id}` | 案件详情 | path:case_id* | — | — |
| **B-17** | PUT | `/api/v1/cases/{case_id}` | 更新案件阶段 | path:case_id* | application/json -> inline | — |
| **B-18** | GET | `/api/v1/cases/{case_id}/materials` | 案件关联材料 | path:case_id* | — | — |
| **B-19** | POST | `/api/v1/cases/{case_id}/materials` | 关联材料到案件 | path:case_id* | application/json -> inline | — |
| **B-20** | GET | `/api/v1/cases/{case_id}/timeline` | 案件时间线 | path:case_id* | — | — |