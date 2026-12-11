# Venom / ENGIE AI Assistant：人机协同（HITL）扩展方案（v2）

> 版本：2026-12-11 · 取代《最终完整版：人机协同（HITL）全闭环架构方案》v1
> 前置条件：[01-architecture.md](01-architecture.md) 的 P0–P7 完成，并得到公司对"建工单"功能的同意。
> 阶段编号用 **E1–E3**，避免和核心方案的 P5–P7 冲突。

---

## 一、 定位

公司对比方案把"答不了时一键转 BO（建工单）"列为走向企业级的扩展项（优先级：中）。本方案把它展开为一个闭环：

**AI 识别出自己不该答或答不了 → 建工单交给 back-office → BO 答复后回到原对话 → 经审核的答复沉淀为知识库和测试题。**

参考的成熟做法：Microsoft Copilot Studio 的 *escalate / handoff to agent*、Zendesk 和 Intercom Fin 的 *AI 先答、答不了转人工、按 resolution rate 考核*。

**边界**（来自 Symfony↔Dify 接口文档）：
- **CRM 严格只读，本扩展不改变这一点**：助手和工单系统都没有任何写 CRM 的接口。取消、修改、重新激活等请求一律不执行。
- 工单存放在助手自己的 PostgreSQL 中（与 CRM 的 MySQL 完全分开），内容只是"把问题转给 BO 看"的文字记录，**不包含可执行的操作**；BO 如需改 CRM 数据，自己在 CRM 中按现有流程人工处理。
- 是否允许助手建工单，需要公司另行同意；未同意前，action 分支保持纯固定回复。
- 用户只通过 Symfony CRM 里的聊天组件和助手交互，没有 WhatsApp / Teams 等其他渠道；助手服务不直接联系用户。

---

## 二、 架构

```text
 Symfony CRM 聊天组件                                  Back-office 工作台
        │ POST /v1/chat-messages                     （CRM 内页面或极简管理页）
        ▼                                                   ▲        │
┌──────────────────────────── LangGraph ─────────────────┐  │        │ 提交答复
│ route ─► policy_gate ─► skills ─► escalation_check ────┼──┘        │ + 是否沉淀
│                                     │ 需要转人工                    ▼
│                                     ▼                     POST /tickets/{id}/resolve
│                              escalate_node                         │
│                     1. 生成法语摘要（去除个人信息）                   │
│                     2. 写 support_tickets（OPEN）                    │
│                     3. 回复用户："已转交 BO（工单 #VN-1042）"         │
└────────────────────────────────────────────────────────┘           │
        ▲                                                            ▼
        │ ③ Symfony 拉取 / 回调后展示               ┌───────────────────────────────┐
        └──── conversation 状态写入 BO 答复 ◄────── │ ① 写回原会话（checkpointer）   │
                                                   │ ② 沉淀候选 → BO 审核 → 增量入库 │
                                                   │    + 自动生成一条回归测试题      │
                                                   └───────────────────────────────┘
```

---

## 三、 转人工触发规则

在核心方案已有的节点上判断，不新增一个"生成之后"的置信度门。

| 触发 | 在哪个节点判断 | 依据 |
| :--- | :--- | :--- |
| 用户明确要求找人（"parler à un humain"、"contacter le support"） | `route`（增加 `wants_human` 标志） | 结构化输出 |
| 写操作请求（取消、修改、重新激活） | `policy_gate`（action 分支） | 照旧固定回复、不执行；可附带一句"是否把您的请求转给 BO？"，用户同意才建工单，工单只记录请求文字 |
| 知识库无答案 | `docs_skill` 的可答性判定 | 重排分数低于校准阈值；**不用 RRF 分数**（未校准） |
| 合规高风险（abus de faiblesse 投诉、désaccréditation 申诉、法律纠纷） | `route` + `policy.yaml` 关键词清单 | 强制转人工，不生成业务回答 |
| 用户点踩 | `/feedbacks` 接口 | 进入待复核列表，由 BO 决定是否回复用户 |

前三类在生成回答**之前**就能判定，避免浪费一次大模型调用。

---

## 四、 数据模型

**`support_tickets`**

| 字段 | 说明 |
| :--- | :--- |
| `id` (UUID) / `ref` (`VN-1042`) | 内部编号 / 对用户展示的编号 |
| `conversation_id` | 关联 LangGraph thread |
| `user_ref` | 非实名内部 ID（与 Dify `user` 字段规则一致，不存邮箱） |
| `role` | salesman / manager |
| `standalone_query` | 改写后的问题 |
| `ai_summary` | 3 句法语摘要；入库前去除终端客户姓名、电话、地址、PDL |
| `retrieved_refs` | 检索到的父块 ID 列表（不存全文） |
| `reason` | `user_requested` / `action_request` / `no_answer` / `compliance_risk` / `negative_feedback` |
| `status` | 见下 |
| `human_reply`、`resolved_by`、`resolved_at` | BO 答复 |
| `kb_candidate` (bool) | BO 是否建议沉淀 |

**状态定义**：`OPEN`（已建单）→ `IN_PROGRESS`（BO 已认领）→ `RESOLVED`（已答复并写回会话）→ `CLOSED`（用户确认或 7 天无追问自动关闭）。

**`kb_candidates`**：`ticket_id`、`question`、`answer`、`supplier`、`review_status`（`draft` / `approved` / `rejected`）、`reviewer`、`kb_version`。

---

## 五、 阶段计划

### E1：转人工与建工单

- 在 `route` 中增加 `wants_human`、合规风险标志；在 `docs_skill` 中把"不可答"输出为结构化状态。
- 新增 `escalate_node`：生成摘要 → 写 `support_tickets` → 返回带工单号的安抚消息：
  *« Je transmets votre demande (Ticket #VN-1042) à l'équipe back-office Venom. Vous recevrez leur réponse ici dès qu'elle sera traitée. »*
- 通知 BO：先用邮件；如果公司使用 Teams，再加 Incoming Webhook。
- **验收**：新增一组 `ESC` 回归题（用户要求找人、写操作、知识库无答案、合规关键词），转人工判定准确率达标；不该转的题（现有 90 题）误转率 < 5%。

### E2：BO 答复与写回会话

- `GET /tickets?status=OPEN`、`POST /tickets/{id}/claim`、`POST /tickets/{id}/resolve`。
- BO 工作台：优先嵌在 Symfony CRM 里（由 Nathan 评估）；否则做一个极简管理页。
- 写回会话：用 `graph.update_state()` 把 BO 答复以 `assistant` 消息写入该 `conversation_id`，并在消息元数据中标记 `author=back-office`；用户后续追问（« Merci, et pour le délai ? »）能接上上下文。
- 推送给用户：由 Symfony 负责——用户在线时通过聊天组件的轮询或 SSE 显示，离线时在 CRM 内通知；助手服务只提供 `GET /v1/conversations/{id}/messages` 让 Symfony 拉取。
- 异步任务：通知、写回、摘要生成用 FastAPI `BackgroundTasks` 起步，失败写 `outbound_events` 表并重试；量大后再换 ARQ + Redis。
- **验收**：端到端演示一张工单从建立到用户看到答复；写回后的追问题通过。

### E3：知识沉淀与运营指标

- **知识沉淀必须经审核**（与知识库治理要求一致：BO 校对后才能发布）：
  1. BO 在答复时勾选"建议沉淀"→ 生成 `kb_candidates`（`draft`）。
  2. 知识库负责人审核、改写为通用表述（去除个案信息）→ `approved`。
  3. 增量入库：只对新增的父块和子块做向量化，元数据标记 `source=support_faq`、`supplier`、`kb_version`、`review_at`（复核日期）；可撤回。
  4. **同时生成一条回归测试题**（问题 + 参考答案），加入测试集——每张工单都让测试集变得更全。
- 评测时固定 `kb_version`，保证与 Dify 版对比时两边知识库一致（新增条目同步给 Dify 知识库，或在报告中注明差异）。
- **运营指标**（Langfuse + SQL 看板）：
  - AI 独立解决率（containment rate）：未转人工且未被点踩的对话占比。
  - 转人工率，按 `reason` 拆分。
  - 平均处理时长（建单 → 用户看到答复）。
  - 知识沉淀数与沉淀后同类问题的解决率变化。
  - 重开率：工单关闭后同一话题再次转人工的比例。

---

## 六、 数据合规（上线前必须）

- 工单内容属于个人数据：保留期限与会话一致（提议 90 天），写入 RGPD 处理登记册。
- 摘要生成使用 Mistral → 必须是付费套餐并签 DPA；demo 阶段只用假数据。
- 摘要和工单中不存终端客户个人信息；`retrieved_refs` 只存 ID。
- 工单只对 BO 角色可见；所有查看与答复操作写审计日志。
- 正式上线前请公司 DPO 确认。

---

## 七、 简历表述（完成 E1–E3 后）

可以把项目表述为"带人工兜底与知识闭环的 RAG 助手"，重点讲决策与验证：

- 为什么转人工判定放在生成之前，而不是看生成后的"置信度"。
- 为什么 BO 答复不能直接进知识库，而要经过审核并同步生成测试题。
- 用实测数据说明：转人工率、AI 独立解决率、沉淀前后同类问题的解决率变化（数字必须来自实测）。
