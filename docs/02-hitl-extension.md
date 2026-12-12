# Venom / ENGIE AI Assistant：人机协同（HITL）扩展方案（v3）

> **总方案见 [00-solution.md](00-solution.md)**，本文保留为细节参考；两者冲突时以总方案为准。
> 版本：2026-12-11 · 取代 v1《最终完整版：人机协同（HITL）全闭环架构方案》和 v2
> 前置条件：[01-architecture.md](01-architecture.md) 的 P0–P7 完成。阶段编号用 **E1–E3**。

---

## 一、 定位

- **公司版**：转人工是 Dify 版上线后的扩展项（公司对比方案中"答不了时一键转 BO（建工单）"，优先级：中），由公司按 Dify 方式实现。
- **代码版**：在虚拟环境中实现同样的闭环，与 Dify 的实现方式对比。转人工是**两种架构差异最明显的地方**，也是对比报告中最有说服力的一章。

**闭环**：AI 识别出自己不该答或答不了 → 建工单交给 back-office → BO 答复后回到原对话 → 经审核的答复沉淀为知识库和测试题。

参考的成熟做法：Microsoft Copilot Studio 的 *escalate / handoff to agent*、Zendesk 和 Intercom Fin 的 *AI 先答、答不了转人工、按 resolution rate 考核*。

**边界**：
- **CRM 严格只读，本扩展不改变这一点**：助手和工单系统都没有任何写 CRM 的接口；取消、修改、重新激活等请求一律不执行。
- 工单存放在助手自己的 PostgreSQL 中，与 CRM 数据完全分开；内容只是"把问题转给 BO 看"的文字记录，**不包含可执行的操作**。BO 如需改 CRM 数据，在 CRM 中按现有流程人工处理。

---

## 二、 Dify 与代码版的实现对比

| 环节 | Dify 版 | 代码版 |
| :--- | :--- | :--- |
| 判断需要转人工 | ✅ 分类节点 + 条件分支 | ✅ `route` / `policy_gate` / 可答性判定 |
| 建工单 | ✅ HTTP 请求节点调外部工单接口 | ✅ `escalate_node` 写 `support_tickets` |
| 用户再次提问时查工单状态 | ✅ 会话变量存工单号 + HTTP 节点查询 | ✅ 状态中带工单号 |
| BO 答复送达用户 | ⚠️ Dify 是一问一答模式，推送需由前端或 Symfony 自己实现 | ⚠️ 同样由前端拉取；服务端提供消息查询接口 |
| BO 答复写回对话历史（后续追问能接上） | ❌ 会话 API 一般不支持事后插入消息；需绕路（例如下次提问时把答复作为输入变量带入）。新版本若有"人工输入"类节点，需核实其是否适用于异步场景 | ✅ `graph.update_state()` 直接写入 checkpointer |
| BO 审核后沉淀进知识库 | ✅ 知识库 API 支持用文本新建文档 | ✅ 只对新增片段做增量向量化 |
| 每张工单生成回归测试题 | ⚠️ 需外部脚本 | ✅ 与评测脚本同一仓库，直接追加 |

对比报告中用实测数据说明：实现工时、改一条转人工规则要多久、写回后追问题的通过率。

---

## 三、 架构（代码版）

```text
 demo 页面 / regression.py                              BO 工作台（极简管理页）
        │ POST /chat                                         ▲        │
        ▼                                                    │        │ 提交答复
┌──────────────────────────── LangGraph ─────────────────┐   │        │ + 是否沉淀
│ route ─► policy_gate ─► skills ─► escalation_check ────┼───┘        ▼
│                                     │ 需要转人工            POST /tickets/{id}/resolve
│                                     ▼                                │
│                              escalate_node                           │
│                     1. 生成法语摘要（去除个人信息）                     │
│                     2. 写 support_tickets（OPEN）                      │
│                     3. 回复用户："已转交 BO（工单 #VN-1042）"           │
└────────────────────────────────────────────────────────┘             │
        ▲                                                              ▼
        │ 前端轮询 GET /conversations/{id}/messages   ┌───────────────────────────────┐
        └──── checkpointer 中的 BO 答复 ◄──────────── │ ① 写回原会话（update_state）    │
                                                     │ ② 沉淀候选 → 审核 → 增量入库     │
                                                     │    + 自动生成一条回归测试题      │
                                                     └───────────────────────────────┘
```

---

## 四、 转人工触发规则

在核心方案已有的节点上判断，不新增一个"生成之后"的置信度门。

| 触发 | 在哪个节点判断 | 依据 |
| :--- | :--- | :--- |
| 用户明确要求找人（"parler à un humain"、"contacter le support"） | `route`（增加 `wants_human` 标志） | 结构化输出 |
| 写操作请求（取消、修改、重新激活） | `policy_gate`（action 分支） | 照旧固定回复、不执行；可附带一句"是否把您的请求转给 BO？"，用户同意才建工单，工单只记录请求文字 |
| 知识库无答案 | `docs_skill` 的可答性判定 | 重排分数下限 + LLM 结构化判断（**不用 RRF 分数**）；拒答并提议转 BO，用户确认才建单（见总方案第五节） |
| 合规高风险（abus de faiblesse 投诉、désaccréditation 申诉、法律纠纷） | `route` + `policy.yaml` 关键词清单 | 强制转人工，不生成业务回答 |
| 用户点踩 | 反馈接口 | 进入待复核列表，由 BO 决定是否回复用户 |

前四类在生成回答**之前**就能判定，避免浪费一次大模型调用。

---

## 五、 数据模型

**`support_tickets`**

| 字段 | 说明 |
| :--- | :--- |
| `id` (UUID) / `ref` (`VN-1042`) | 内部编号 / 对用户展示的编号 |
| `conversation_id` | 关联 LangGraph thread |
| `user_ref` | 非实名内部 ID |
| `role` | salesman / manager |
| `standalone_query` | 改写后的问题 |
| `ai_summary` | 3 句法语摘要；去除终端客户姓名、电话、地址、PDL |
| `retrieved_refs` | 检索到的父块 ID 列表（不存全文） |
| `reason` | `user_requested` / `action_request` / `no_answer` / `compliance_risk` / `negative_feedback` |
| `status` | 见下 |
| `human_reply`、`resolved_by`、`resolved_at` | BO 答复 |
| `kb_candidate` (bool) | BO 是否建议沉淀 |

**状态定义**：`OPEN`（已建单）→ `IN_PROGRESS`（BO 已认领）→ `RESOLVED`（已答复并写回会话）→ `CLOSED`（用户确认或 7 天无追问自动关闭）。

**`kb_candidates`**：`ticket_id`、`question`、`answer`、`supplier`、`review_status`（`draft` / `approved` / `rejected`）、`reviewer`、`kb_version`。

---

## 六、 阶段计划

### E1：转人工与建工单

- 在 `route` 中增加 `wants_human`、合规风险标志；`docs_skill` 把"不可答"输出为结构化状态。
- 新增 `escalate_node`：生成摘要 → 写 `support_tickets` → 返回带工单号的安抚消息：
  *« Je transmets votre demande (Ticket #VN-1042) à l'équipe back-office Venom. Vous recevrez leur réponse ici dès qu'elle sera traitée. »*
- 通知 BO：本地用邮件模拟（如 MailHog 容器）。
- **验收**：新增一组 `ESC` 回归题（用户要求找人、写操作、知识库无答案、合规关键词），转人工判定准确率达标；现有 90 题的误转率 < 5%。

### E2：BO 答复与写回会话

- 接口：`GET /tickets?status=OPEN`、`POST /tickets/{id}/claim`、`POST /tickets/{id}/resolve`、`GET /conversations/{id}/messages`。
- BO 工作台：极简管理页（Streamlit 或单页 HTML）。
- 写回会话：用 `graph.update_state()` 把 BO 答复以 `assistant` 消息写入该 `conversation_id`，元数据标记 `author=back-office`；用户后续追问（« Merci, et pour le délai ? »）能接上上下文。
- 异步任务：通知、写回、摘要生成用 FastAPI `BackgroundTasks`，失败写 `outbound_events` 表并重试。
- **验收**：端到端演示一张工单从建立到用户看到答复；写回后的追问题通过；同样场景在 Dify 版上的实现方式与限制写进对比报告。

### E3：知识沉淀与运营指标

- **知识沉淀必须经审核**：
  1. BO 在答复时勾选"建议沉淀"→ 生成 `kb_candidates`（`draft`）。
  2. 审核、改写为通用表述（去除个案信息）→ `approved`。
  3. 增量入库：只对新增片段做向量化，元数据标记 `source=support_faq`、`supplier`、`kb_version`、`review_at`；可撤回。
  4. **同时生成一条回归测试题**（问题 + 参考答案），加入测试集。
- 对比时固定 `kb_version`；新增条目同步到 Dify 知识库，或在报告中注明差异。
- **运营指标**（Langfuse + SQL）：
  - AI 独立解决率（containment rate）：未转人工且未被点踩的对话占比。
  - 转人工率，按 `reason` 拆分。
  - 平均处理时长（建单 → 用户看到答复）。
  - 沉淀后同类问题的解决率变化。
  - 重开率：工单关闭后同一话题再次转人工的比例。

---

## 七、 给公司 Dify 版的提示（上线时）

代码版全程用虚拟数据，以下要求只适用于公司 Dify 版接真实数据时：

- 工单内容属于个人数据：确定保留期限（提议 90 天），写入 RGPD 处理登记册。
- 摘要生成使用 Mistral → 必须是付费套餐并签 DPA。
- 工单中不存终端客户个人信息；工单只对 BO 角色可见；查看与答复写审计日志。
- 正式上线前请公司 DPO 确认；建工单功能需公司同意。

---

## 八、 简历表述（完成 E1–E3 后）

把项目表述为"带人工兜底与知识闭环的 RAG 助手，并与低代码实现做了量化对比"，重点讲决策与验证：

- 为什么转人工判定放在生成之前，而不是看生成后的"置信度"。
- 为什么 BO 答复不能直接进知识库，而要经过审核并同步生成测试题。
- Dify 与代码版在"答复写回对话历史"上的实现差异，以及对追问题通过率的影响。
- 用实测数据说明：转人工率、AI 独立解决率、沉淀前后同类问题的解决率变化（数字必须来自实测）。
