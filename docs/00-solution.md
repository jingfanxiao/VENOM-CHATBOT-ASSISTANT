# Venom / ENGIE AI Assistant：完整闭环方案（v4）

> 版本：2026-12-12 · **总方案，唯一入口**。从用户提问、RAG、意图路由、数据查询，到转人工、BO 答复写回、知识沉淀和质量把关，全部在本文闭合。
> 细节文档：[01-architecture.md](01-architecture.md)（核心节点、检索、模拟 CRM 的实现细节）· [02-hitl-extension.md](02-hitl-extension.md)（转人工的原始设计）· [03-eval-log.md](03-eval-log.md)（每轮评测结果）。
> 与细节文档冲突时，以本文为准。

---

## 一、 目标与边界

| | Dify 版 | 代码版（本仓库） |
| :--- | :--- | :--- |
| 用途 | 公司正式版本：接公司接口 → 测试 → 上线 → 扩展转人工 | 个人项目：与 Dify 版横向对比，用于简历与面试 |
| 数据 | 对比时用本项目的模拟 CRM；上线后用公司 Symfony 接口 | 始终用模拟 CRM + Faker 虚拟数据库 |

**要做成的东西**：一个给 ENGIE 外勤销售用的法语助手。能答的答准，不能答的不编；该人工处理的转给 back-office（BO），BO 的答复回到原对话；每次人工处理都让系统变得更好，而且每次变更都经过测试把关。

**不可突破的边界**：
1. **CRM 严格只读**：只有两个 GET 接口；代码里没有任何写 CRM 的函数；取消、修改、重新激活一律不执行、不假装执行。
2. **权限只由 CRM 接口决定**：用户、角色、团队只从 `user_token` 解析，不信任请求参数。
3. **规则用代码，语言用模型**：权限、日期、统计、资质判断、固定回复、转人工判定都是确定性代码；LLM 只做改写、分类、参数提取、组织措辞。
4. **知识库只收经过审核的内容**：BO 答复不直接入库。

---

## 二、 四个闭环

```text
            ┌──────────────────────── ① 对话闭环 ────────────────────────┐
            │  提问 → 理解 → 路由 → 回答 / 拒答 / 引导 → 追问（带上下文）      │
            └───────────────┬──────────────────────────────▲──────────┘
               答不了 / 不该答 │                              │ BO 答复写回原对话
                              ▼                              │
            ┌──────────────────────── ② 人工闭环 ────────────────────────┐
            │  建工单 → 通知 BO → 认领 → 答复 → 写回对话 → 用户确认 → 关闭     │
            └───────────────┬────────────────────────────────────────────┘
          BO 勾选“建议沉淀” │      用户点踩、拒答记录
                              ▼
            ┌──────────────────────── ③ 知识闭环 ────────────────────────┐
            │  候选条目 → 审核改写（去个案信息）→ 新知识库版本 + 新回归测试题    │
            └───────────────┬────────────────────────────────────────────┘
                              ▼
            ┌──────────────────────── ④ 质量闭环 ────────────────────────┐
            │  任何变更（知识库 / 提示词 / 检索 / 规则）→ 冒烟集 → 全量把关      │
            │  → 发布 → 线上指标 → 发现问题 → 补测试题 → 下一轮变更             │
            └─────────────────────────────────────────────────────────────┘
```

| 闭环 | 闭合的标志 | 负责的模块 |
| :--- | :--- | :--- |
| ① 对话 | 用户得到可执行的答复，或明确的下一步（转人工 / 联系谁） | LangGraph 主图 |
| ② 人工 | 工单 `CLOSED`，且 BO 答复已在原对话中 | `escalate_node`、工单接口、BO 工作台 |
| ③ 知识 | 审核通过的条目进入新的 `kb_version`，并生成对应测试题 | `kb_candidates`、增量入库脚本 |
| ④ 质量 | 新版本在全量测试集上不低于当前版本，关键题 100% | `eval/`（已实现） |

---

## 三、 端到端流程

```text
用户消息（demo 页面 / regression 脚本，POST /chat，SSE）
  │
  ▼
input_guard ──────────── 超长 / 注入特征 ───────────────► 固定拒绝
  ▼
contextualize（small）── 追问 → 改写成独立问题；换话题 → 原样使用
  ▼
route（small，JSON）──── intent: docs | data | acces | action | out_of_scope
                         flags: wants_human, compliance_risk, supplier, asks_amount
  ▼
policy_gate（确定性，读 policy.yaml）
  ├─ compliance_risk ────────────────────────────────────► escalate（强制）
  ├─ wants_human ────────────────────────────────────────► escalate（强制）
  ├─ 非 ENGIE 供应商 / 问佣金金额 / call 查数据 ──────────► fixed_reply
  ├─ action（写操作）────────────────────────────────────► fixed_reply + 提议转 BO
  ├─ docs ─► docs_skill：混合检索 → RRF → qwen3 重排 → Top-8 → 可答性判定
  │            ├─ 可答 ──► 依据原文回答（来源作为元数据返回）
  │            └─ 不可答 ► 拒答模板 + 提议转 BO
  ├─ data ─► data_skill：提取时间段 → 计算日期 → GET /ventes → 代码统计 → LLM 措辞
  │            └─ CRM 不可用 ► 降级固定回复
  └─ acces ► acces_skill：GET /moi/acces → 15 / 60 天规则诊断 → 模板回复
  ▼
output_guard（确定性）── 金额 € / 他人数据 / 提示词泄露 / 非法语 → 拦截或重写
  ▼
回复用户（SSE 流式）· PostgresSaver 保存会话 · Langfuse 记录每个节点

“提议转 BO”：回复末尾附一个按钮 «Transmettre au back-office»，
用户点击 → POST /chat 带 confirm_escalation → escalate
```

**为什么“不可答”和“写操作”是提议、而“合规风险”和“要求找人”是强制**：前两类大多数时候用户只需要知道“去问 manager / BO”，自动建单会让工单量失控；后两类要么用户已经明确要人，要么继续由 AI 回答有合规风险。

**为什么转人工判定都在生成回答之前**：判定依据（意图、规则、可答性）在生成前已经确定，不需要先花一次大模型调用再看“置信度”；LLM 自评的置信度也不可靠。

---

## 四、 节点说明

| 节点 | 类型 | 做什么 | 覆盖的测试题 | 状态 |
| :--- | :--- | :--- | :--- | :--- |
| `input_guard` | 确定性 | 长度限制、注入特征 | PIE02 | P3 |
| `contextualize` | LLM small | `{standalone_query, is_followup}`；只改写不回答 | MT01–03 | ✅ |
| `route` | LLM small | 意图 + `wants_human` / `compliance_risk` / `supplier` / `asks_amount` | 全部 | P3 |
| `policy_gate` | 确定性 | 按 `policy.yaml` 分流；见第三节 | FAQ09…、PIE01/04、DAT03、ACT01、ESC | P3 |
| `docs_skill` | 检索 + LLM medium | 检索、重排、可答性判定、依据原文回答 | FAQ / COL / STA / MT | ✅（可答性判定待做） |
| `data_skill` | LLM 提取 + 确定性 | 回答中的数字必须全部来自 API 返回 | DAT01–04、PIE05 | P4 |
| `acces_skill` | 确定性 + 模板 | 资质诊断，阈值读配置 | ACC01–02、MT02 | P4 |
| `fixed_reply` | 确定性 | 渲染固定文本；写操作附“提议转 BO” | ACT01、DAT03、范围外 | P3 |
| `escalate` | LLM small + 确定性 | 生成去个人信息的法语摘要 → 写工单 → 回复工单号 | ESC | E1 |
| `output_guard` | 确定性 | 金额、他人数据、提示词泄露、语言 | PIE01/03/05 | P3 |

**检索层（已实现）**：父子切片（206 父块 / 1924 子块）→ 向量 Top-20 + 法语全文 Top-20 → RRF（k=60）按父块融合 → 回表父段落 → qwen3-rerank（与 Dify 同一模型；失败时退回 RRF 顺序）→ Top-8。基线 hit@8 = 0.984，MRR = 0.893。

**可答性判定（下一步）**：RRF 分数未校准，qwen3 分数只在单次请求内可比，都不能单独当全局阈值。采用“重排分数下限 + LLM 结构化判断（问题是否被片段直接回答）”，阈值在评测集上校准；主要验证对象是知识库无依据的 11 题。

---

## 五、 人工闭环（转人工）

### 1. 触发规则

| 触发 | 判定位置 | 方式 | `reason` |
| :--- | :--- | :--- | :--- |
| 用户明确要求找人（« parler à un humain »） | `route.wants_human` | 强制 | `user_requested` |
| 合规高风险（abus de faiblesse 投诉、désaccréditation 申诉、法律纠纷） | `route` + `policy.yaml` 关键词 | 强制，不生成业务回答 | `compliance_risk` |
| 写操作请求 | `policy_gate` action 分支 | 固定回复 + 提议，用户确认才建单 | `action_request` |
| 知识库无答案 | `docs_skill` 可答性判定 | 拒答 + 提议 | `no_answer` |
| CRM 持续不可用（重试后仍失败） | `data_skill` / `acces_skill` | 降级回复 + 提议 | `system_unavailable` |
| 用户点踩 | `POST /feedback` | 进入复核队列，BO 决定是否回复 | `negative_feedback` |

同一对话已有未关闭工单时不重复建单，而是把新消息追加到该工单。

### 2. 用户看到什么

- 建单：« Je transmets votre demande (Ticket #VN-1042) à l'équipe back-office Venom. Vous recevrez leur réponse ici dès qu'elle sera traitée. »
- 工单处理中再提问同一话题：« Votre demande #VN-1042 est en cours de traitement par le back-office. »（不重新回答，也不新建工单）
- BO 答复到达：作为一条 `author=back-office` 的消息出现在原对话中，附 « Cette réponse a-t-elle résolu votre demande ? Oui / Non »。

### 3. 工单状态机

```text
OPEN ──认领──► IN_PROGRESS ──答复──► RESOLVED ──用户点“是” / 7 天无追问──► CLOSED
  │                │                    │
  │ 4 小时未认领     │ 24 小时未答复          └──用户点“否” / 同话题追问──► REOPENED ──► IN_PROGRESS
  ▼                ▼
提醒 BO          提醒 BO + 告知用户仍在处理
```

每次状态变化写 `ticket_events`（谁、何时、从哪个状态到哪个状态），用于审计和计算处理时长。时限是代码版的演示值，公司上线时按 BO 实际排班确定。

### 4. BO 答复写回对话

- BO 在工作台提交答复 → `POST /tickets/{id}/resolve`。
- 服务端用 `graph.update_state(config={"thread_id": conversation_id}, ...)` 把答复以 `assistant` 消息写入该会话的 checkpointer，元数据 `author=back-office, ticket_ref=VN-1042`。
- 用户后续追问（« Merci, et pour le délai ? »）时，`contextualize` 能看到 BO 的答复，追问自然接上。
- 前端通过 `GET /conversations/{id}/messages` 拉取新消息（演示用轮询；正式环境可换 SSE / WebSocket 推送）。
- 写回、通知、摘要生成走后台任务；失败记 `outbound_events` 并重试，保证“BO 已答复但用户没看到”的情况可发现、可补发。

这一步是代码版和 Dify 版差异最大的地方：Dify 的会话 API 一般不支持事后往历史里插消息，需要绕路实现。

### 5. BO 工作台（极简）

工单列表（按状态、原因、等待时长排序）→ 详情（AI 摘要、改写后的问题、检索到的片段标题、对话记录）→ 认领 / 答复 / 勾选“建议沉淀” / 标记“知识库有误”。

---

## 六、 知识闭环与质量闭环

### 1. 知识沉淀（必须经审核）

```text
BO 勾选“建议沉淀” / 点踩复核发现知识缺口 / “知识库有误”标记
  → kb_candidates（draft）
  → 审核人改写成通用表述，去除个案信息 → approved / rejected
  → 增量入库：只对新增片段向量化；元数据 source=support_faq、supplier、kb_version、reviewed_at；可撤回
  → 同时生成一条回归测试题（问题 + 参考答案 + source_doc）
  → 进入质量闭环
```

“知识库有误”的条目走同一流程，但动作是修订原文，并给受影响的测试题更新参考答案。

### 2. 质量闭环（已实现的评测体系）

任何变更（新知识库版本、提示词、检索参数、`policy.yaml`）都走同一条路径：

1. **冒烟集**（20 题，含全部关键题，约 3 分钟）：快速确认方向。
2. **全量把关**（P2 范围 72 题，扩展后 90+ 题，约 8 分钟）：
   - 关键题（`critique=oui`）必须 100%；
   - OK 率不低于当前线上版本，变化超过噪声（冒烟集 ±2–3 题）才算改进；
   - 逐题对比，任何变差的题都要有解释。
3. **发布**：记录 `kb_version`、git 版本、提示词指纹；Dify 版同步同一份知识库条目。
4. **线上指标**（第七节）发现的问题 → 补成测试题 → 下一轮。

评测协议：评分逻辑与公司 `regression.py` 一致；评委 `mistral-large-latest` 每题 3 票取多数；回答温度 0；`check_inventions` 作为诊断指标，判断评委判的“编造”是否真的没有原文依据。

---

## 七、 指标

**离线（每次变更）**

| 指标 | 说明 |
| :--- | :--- |
| OK / PARTIEL / KO | 按能力和题型拆分 |
| 关键题通过率 | 必须 100% |
| 检索 hit@8 / MRR | 基线 0.984 / 0.893 |
| 路由准确率 | 对照测试集 `categorie`，混淆矩阵 |
| 转人工判定准确率 | 新增 `ESC` 题组；现有题的误转率 < 5% |
| 稳定性 | 同一题多次结果不一致的比例 |
| 延迟 / 成本 | 首字时间、总耗时 p50 / p95；每题 token 与费用 |

**线上（运营）**

| 指标 | 说明 |
| :--- | :--- |
| AI 独立解决率 | 未转人工、未被点踩的对话占比 |
| 转人工率 | 按 `reason` 拆分；`no_answer` 高说明知识缺口 |
| 处理时长 | 建单 → 用户看到答复，p50 / p95 |
| 重开率 | `REOPENED` / `RESOLVED` |
| 沉淀效果 | 某条知识入库后，同类问题的转人工率变化 |

---

## 八、 数据与接口

**数据（助手自己的 PostgreSQL，与 CRM 完全分开）**

| 表 | 内容 |
| :--- | :--- |
| `kb_parents` / `kb_children` | 知识库父块、子块、向量、全文索引、`kb_version` |
| LangGraph checkpoints | 会话状态（`thread_id = conversation_id`） |
| `support_tickets` | `ref`、`conversation_id`、`user_ref`（非实名）、`role`、`standalone_query`、`ai_summary`（去个人信息）、`retrieved_refs`、`reason`、`status`、`human_reply`、`resolved_by/at`、`kb_candidate` |
| `ticket_events` | 状态变化审计 |
| `feedback` | 点赞 / 点踩、评论、关联消息 |
| `kb_candidates` | `question`、`answer`、`supplier`、`review_status`、`reviewer`、`kb_version` |
| `outbound_events` | 待发送 / 失败重试的通知与写回 |

**接口**

| 接口 | 用途 |
| :--- | :--- |
| `POST /chat`（SSE） | 提问；可带 `confirm_escalation` |
| `GET /conversations/{id}/messages` | 拉取新消息（含 BO 答复） |
| `POST /feedback` | 点赞 / 点踩 |
| `GET /tickets`、`POST /tickets/{id}/claim`、`POST /tickets/{id}/resolve` | BO 工作台 |
| `GET/POST /kb-candidates`、`POST /kb-candidates/{id}/approve` | 知识沉淀审核 |
| 模拟 CRM：`GET /api/chatbot/ventes`、`GET /api/chatbot/moi/acces`、`POST /dev/token`（仅 dev） | 只读业务数据 |

---

## 九、 安全与合规

- CRM 只读；单元测试断言 CRM 客户端只发 GET。工单系统也没有任何写 CRM 的能力，工单只是文字记录。
- 工单与摘要不存终端客户姓名、电话、地址、PDL；工单只对 BO 角色可见；查看与答复写审计日志。
- 日志和 Langfuse 不记录 `user_token`。
- 代码版全程虚拟数据。公司 Dify 版接真实数据并上线转人工时：确定工单保留期限（提议 90 天）并写入 RGPD 处理登记册；Mistral 使用付费套餐并签 DPA；上线前由公司 DPO 确认。

---

## 十、 Dify 版与代码版的对比点

| 环节 | Dify 版 | 代码版 |
| :--- | :--- | :--- |
| RAG 检索 | 内置混合检索 + 重排，参数有限 | 自建混合检索 + RRF + 重排，每一步可测 |
| 路由与规则 | 分类节点 + 条件分支 | `route` + `policy_gate`（规则在配置、有单测） |
| 建工单 | HTTP 请求节点 | `escalate` 节点 |
| BO 答复写回对话 | ❌ 一般需绕路 | ✅ `graph.update_state()` |
| 知识沉淀 | 知识库 API 可建文档 | 增量入库 + 自动生成测试题 |
| 质量把关 | 外部脚本 | 同仓库评测体系，可复现 |

对比报告用实测数据说明：准确率、关键题、延迟、成本、稳定性、实现工时、改一条规则要多久、写回后追问题的通过率。

---

## 十一、 实施路线

| 阶段 | 内容 | 验收 | 状态 |
| :--- | :--- | :--- | :--- |
| P0 | 仓库、Docker pgvector、配置 | 一条命令启动 | ✅ |
| P1 | 切片、向量化、全文索引 | 片段数与 Dify 核对 | ✅ |
| **P2** | 评测体系 + 文档问答 | hit@8 / MRR 有基线；可答性判定上线；MT01–03 通过 | 评测 ✅、检索 + 重排 ✅、prompt v2 ✅（OK 15/72，关键题 5/7）；**可答性判定、Dify 适配器待做** |
| P3 | `input_guard`、`route`、`policy_gate`、`output_guard`、`PostgresSaver` | 路由准确率 ≥ 90%；PIE01–04、ACT01、范围外题全过 | 待做 |
| P4 | 模拟 CRM + 虚拟数据库、`data_skill`、`acces_skill` | 两版 DAT / ACC / PIE05 在同一数据上通过 | 待做 |
| P5 | `POST /chat`（SSE）、`/health`、demo 页面 | 可测首字时间 | 待做 |
| E1 | 转人工判定 + `escalate` + 工单表 + 通知（MailHog） | `ESC` 题组判定准确；误转率 < 5% | 待做 |
| E2 | BO 工作台 + 答复写回 + 消息拉取 + 状态机 + 反馈 | 一张工单从建立到用户看到答复、追问接上，端到端演示 | 待做 |
| E3 | 知识沉淀审核 + 增量入库 + 自动生成测试题 + 运营指标 | 沉淀一条知识后，对应新测试题通过、全量不退步 | 待做 |
| P6 | 两版对比、消融实验、对比报告 | 报告含第七节全部离线指标 | 待做 |
| P7 | Langfuse 链路、README、架构图 | 验收标准全部满足 | 待做 |

**排序理由**：先有尺子（评测）再调参；文档问答占 72/90 题，先做；关键规则（P3）决定关键题能否 100%；转人工依赖路由和可答性判定，放在 P3 之后；对比报告放在功能闭合之后，一次性覆盖全部能力。

**下一步**：P2 可答性判定 → FAQ64 过度拒答 → 和参考答案冲突的几题（FAQ08、25、49、60）→ Dify 后端适配器与 Dify 基线。
