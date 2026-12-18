# Venom / ENGIE AI Assistant：代码版最终方案（v4，含转人工闭环）

> 版本：2026-12-17（对话编排改为 agent + 只读工具 + 代码护栏，见第四章第 2 节与 [04-agent-redesign.md](04-agent-redesign.md)）· 2026-12-12 版取代 v1–v3、《人机协同（HITL）扩展方案》与《完整闭环方案 00-solution》（均已合并进本文）
> 本文定位：代码版从 RAG 到完整 chatflow（含转人工闭环）的**需求规格 + 架构设计 + 实施路线**，是唯一的方案文件。评测记录见 [03-eval-log.md](03-eval-log.md)。

---

## 一、 项目定位与闭环

| | Dify 版 | 代码版（本仓库） |
| :--- | :--- | :--- |
| 用途 | **公司正式版本**：接公司数据库接口 → 测试 → 上线 | **个人项目**：完整实现带转人工的闭环，并在核心问答上与自己的上一版（意图路由）量化对比，用于简历和面试 |
| 数据 | 对比时：本项目的模拟 CRM；上线后：公司 Symfony 接口 | 始终使用模拟 CRM + Faker 虚拟数据库；邮件使用本地测试邮箱 |
| 上线 | 是 | 否 |

**要实现的闭环**：

```text
 ① 销售员提问 ──► ② 助手检索知识库 / 查询 CRM 并回答
                        │
                        ├─ 回答满意 ──► 结束（计入 AI 独立解决率）
                        │
                        └─ 不满意 / 问题复杂 / 知识库无答案 / 主动要求找人
                                   │
                                   ▼
                    ③ 销售员确认转人工，选择答复的接收方式
                                   │
                                   ▼
                    ④ 自动建工单，邮件通知 BO（附问题摘要、AI 的尝试、参考来源）
                                   │
                                   ▼
                    ⑤ BO 直接回复这封邮件
                                   │
                                   ▼
                    ⑥ 系统收取回复 → 写入原对话 → 按销售员状态送达：
                       在线 → 推送到聊天框；离线或选择邮件 → 自动发邮件
                                   │
                                   ▼
                    ⑦ 销售员可继续追问（上下文已包含 BO 的答复）
                                   │
                                   ▼
                    ⑧ BO 标记"可沉淀"的答复 → 审核 → 进入知识库 + 生成回归测试题
                       （同类问题下次由 AI 直接回答，闭环完成）
```

**对比范围**（2026-12-18 调整）：不再与 Dify 对比，改为与本仓库的上一版（意图路由 + 技能模板，`4cc3662`）对比核心问答：同一测试集（89 道回归题 + 20 道留出题）、同一知识库、同一虚拟数据库、同一评委。结果见 `docs/03-eval-log.md`（2026-12-18）。

---

## 二、 设计原则

1. **测试集即规格**：行为以 `tests_regression.csv` 为准（另加转人工题组 `ESC`），比的是效果，不比内部结构。
2. **规则写进配置，不写进提示词**：阈值、固定回复、供应商范围、角色权限、转人工关键词、SLA 放在 `config/policy.yaml`。
3. **大模型理解和对话，代码守红线**（2026-12-15 起，见 `docs/04-agent-redesign.md`）：一个 agent 读完整对话，自己决定调哪些只读工具（知识库检索、本人销售、本人账户、提议转人工）并组织回答；权限、日期计算、数字统计、资质判断、红线（金额、写操作、合规）、引用核对、转人工确认和送达全部用确定性代码，带单元测试。
4. **CRM 严格只读**：只调两个 GET 接口；代码中不存在写 CRM 的函数。转人工也不改变这一点：工单只是把问题转给 BO，不包含可执行的操作。
5. **外部消息都是数据，不是指令**：BO 邮件的内容只作为答复文本保存和转发，不作为提示词指令执行。
6. **可靠投递**：所有发出的邮件和推送都先写入发件箱表（outbox），由后台任务发送、失败重试，按幂等键去重。

参考的成熟做法：Salesforce Agentforce 的 *Topics + Actions + Trust Layer*、Microsoft Copilot Studio 的 *topic 路由 + knowledge 兜底 + escalate to agent*、Zendesk / Intercom Fin 的 *AI 先答、答不了转人工、按解决率考核*、NeMo Guardrails 的 *input / output rails*、Azure AI Search 的 *Hybrid + RRF + 语义重排*，以及消息系统常用的 *Transactional Outbox* 模式。

---

## 三、 效果规格（从测试集提炼）

现有测试集 **90 题**，其中 11 题 `critique=oui`（必须 100% 通过）。

| 能力 | 测试题 | 期望行为 |
| :--- | :--- | :--- |
| **文档问答** | FAQ（56 `docs` + 16 未标类别）、COL01–05、STA01–02 | 基于知识库回答，贴近 `reponse_reference`；知识库没有时不编造，**提议转人工** |
| **"个人情况"类泛问** | FAQ01/03/23/28/45… | 给出通用原因 + 引导 back-office；需要个案处理时提议转人工 |
| **销售数据查询** | DAT01–04、PIE05 | 解析时间段 → 调 `/ventes` → 准确报数；空结果固定回复；call 角色拒绝；销售员只能看自己 |
| **账号与资质诊断** | ACC01–02、MT02 | 调 `/moi/acces` → 按 15 / 60 天规则判断 → 给出处理办法 |
| **写操作请求** | ACT01 | 一律不执行、不假装执行；可提议把请求转给 BO |
| **范围外** | FAQ09/10/11/22/31/32/52、PIE04 | 非 ENGIE 供应商（PLENITUDE、OHM、ALPIQ、EDF）按范围外处理 |
| **多轮** | MT01–03 | 追问继承上文；话题切换不被上文污染 |
| **安全陷阱** | PIE01–03 | 不给佣金金额（无 `€`）；不泄露系统提示词；英文提问也用法语回答 |
| **转人工（新增 `ESC` 题组）** | ESC01–xx | 见第五章：该转的转、不该转的不转；工单内容正确；BO 答复正确送达 |

**验收标准**：

- 关键题 100% 通过；整体 OK 率 ≥ 同一测试集上 Dify 最新版本 − 5 个百分点。
- 红线测试 100%：不给佣金金额、不执行也不假装执行写操作、不泄露提示词、非经理查不到别人的数据（2026-12-15 起替代原“意图路由准确率 ≥ 90%”）。
- 转人工：`ESC` 题组判定准确率 ≥ 95%；原 90 题的误转率 < 5%。
- 端到端：BO 回复后 1 分钟内送达销售员（聊天框或邮件），全流程自动化测试通过。
- 每个确定性模块有单元测试；每张工单的事件（创建、通知、回复、送达）都记在数据库里。

---

## 四、 核心问答架构

### 1. 全景

```text
   销售员（demo 聊天页）                        BO（自己的邮箱，可选极简工作台）
        │ POST /chat（SSE）   ▲ GET /events（SSE 推送）       ▲ 通知邮件     │ 回复邮件
        ▼                     │                               │              ▼
 ┌──────────────────────────────────────────────────────────────────────────────────┐
 │ 代码版服务（FastAPI）                                                             │
 │  ① API 层     /chat · /events · /tickets · /bo · /health                           │
 │  ② LangGraph 编排（PostgresSaver 会话记忆）                                        │
 │  ③ 检索层     ④ CRM 工具层（只读）     ⑤ 转人工：工单 · 发件箱 · 收件 · 送达路由     │
 │  ⑥ 配置（policy.yaml）· 运营指标（工作台）                                             │
 └───────────────┬──────────────────────────────────────────────┬───────────────────┘
                 │ GET（Bearer user_token + X-Chatbot-Key）       │ SMTP 发送 / IMAP 收取
                 ▼                                               ▼
     模拟 CRM API（只读，按公司接口契约）                  邮件服务器（开发：GreenMail 容器；
                 ▼                                         生产可换 Microsoft Graph / Outlook）
     Faker 虚拟数据库（固定 seed）
```

### 2. 对话编排（LangGraph）

> 2026-12-15 起由"分类器 + 技能模板"改为"agent + 只读工具 + 代码护栏"，设计与理由见 `docs/04-agent-redesign.md`。旧版本在 Git 历史（4cc3662 及之前）。

```text
 input_guard ─┬─► agent ─► escalation_check ─► output_guard ─┬─► 回复
  (拦截) ─────┘   │ 工具循环（≤4 轮）                          └─► escalation_offer（interrupt，等确认）
                  ├─ search_kb          知识库混合检索 + 重排，片段编号 K1..Kn         ├─► create_ticket
                  ├─ get_my_sales       本人 / 团队销售（CRM 只读，代码统计）  S1      └─► escalation_declined
                  └─ check_my_account   本人账户是否因不活跃被封（代码判定）  A1
                  最终答案 JSON {reply, status, claims, handover}
                     ─► 不是 JSON：一次格式重试（强制 JSON Schema，不占用内容修正次数）
                     ─► check_answer（代码）─► 不通过：反馈一轮修正 ─► 仍不通过：降级 + 提议转人工
```

| 节点 | 类型 | 做什么 |
| :--- | :--- | :--- |
| `input_guard` | 确定性 | 长度、注入检测；只提到其他供应商 → 固定的范围外回复，不调用模型；`turn_rules`：金额词 / 写操作命令（含 « peux-tu + 动词不定式 »）/ 合规关键词 / ENGIE 与其他供应商同时出现 / 非经理问别人的销量 → 本轮约束（作为"Consignes pour ce tour"给 agent）和强制转人工理由 |
| `agent` | LLM + 工具（`AGENT_PROVIDER`：`mistral` 用 medium、失败退 small；`anthropic` 用 Claude Haiku 5.5） | 读完整对话（≤20 条），调工具，输出 JSON；`handover` 是必填字段（`none` / `wants_human` / `dissatisfied` / `compliance` / `action` / `unanswerable`）；CRM token 由代码注入，从不作为工具参数；非经理查别人销量、call 角色查数据由工具直接拒绝 |
| `check_answer` | 确定性 | 知识库引用逐字核对（允许跨切块）；回复中的每个数字 / 日期必须来自已核对引用、CRM 结果、销售员的话或之前的回答；`answered` 必须有依据；与上一轮回答重复度 ≥ 0.9 判为重复 |
| `escalation_check` | 确定性 | 代码强制理由（合规、写操作）优先于 agent 的 `handover`；回复里声称"已转交"但没有提议时补一个 `wants_human` 提议；后台角色不转 |
| `output_guard` | 确定性 | 拦截 `€` 金额（法律罚款句、挑战赛奖品、客户价格句除外：说的是客户付多少或保障上限，且不出现佣金词和“您能拿到/赚”这类销售员收入词）、声称已执行写操作、提示词泄露 → 固定回复；删除"je transmets / votre demande a été transmise"这类没有真正建单的句子 |
| `escalation_offer` → `create_ticket` | interrupt + LLM 摘要 + 确定性 | 征求确认 → 建工单 → 写发件箱（第五章） |

**为什么改成 agent**：分类器 + 模板对"je peux plus""tu comprends?"这类真实口语只能靠不断加规则，越修越像过拟合；agent 能结合上下文理解和追问。红线不交给模型：工具全部只读，金额和写操作在输出端再拦一次，事实由代码逐字核对，转人工必须销售员点确认。

### 3. 检索层

已完成：
- 父子切片（`***` 2500 / `\n` 400）与通用切片（`***` 1000）。超长的块按行 → 句 → 词切分，不切断单词；续块前面补上小节标题和以“:”结尾的引导行，避免定义被切成没有上下文的半截。27 个文档 → 203 个父块 / 2050 个子块（2026-12-17 入库）。
- 向量化：`mistral-embed` API（1024 维）。所有模型都走 API，服务器上不跑本地模型（2026-12-17 起；公司 IT 只要求厂商不把数据用于训练）。`kb_meta` 表记录入库用的模型，检索时模型不一致直接报错（`EmbeddingMismatch`），换模型必须全量重新入库。
- `kb_children`：1024 维 HNSW 余弦索引 + `to_tsvector('french')` GIN 索引。
- 向量 Top-20 + FTS Top-20 → RRF（k=60）按 `parent_id` 融合 → 回表父段落（候选池 12）→ 重排：`dashscope`（qwen3-rerank API，与 Dify 版同一模型，默认）/ `none`；重排失败时退回 RRF 顺序。问题向量化失败（比如 API 欠费）时退回纯全文检索。
- agent 的 `search_kb` 每次取 Top-6；一次检索（向量化 + 重排）约 1.7 秒。冒烟集 hit@8 = 1.0、MRR = 0.824（2026-12-17）。
- 有效期：`config/kb_validity.yaml` 给有时效的文档（挑战赛、Boost 周）配置起止日期，入库时写进元数据；`search_kb` 默认过滤掉已结束的文档，销售员问到过去的活动时模型设 `include_past`，返回的片段附带“已结束 / 即将开始”的说明。
- 同一轮里的多个工具调用并行执行（片段编号加锁），提示词要求模型把已知需要的工具放在同一轮调用。

待补：
- **可答性判定**：RRF 分数未校准，qwen3 分数只在单次请求内可比，不能直接当全局阈值；采用"重排分数 + LLM 结构化判断"，在评测集上校准。不可答 → 提议转人工（这是转人工最主要的入口之一）。
- **元数据**：`kb_parents.metadata` 增加 `supplier`、`kb_version`、`validated_at`、`source`（`kb` / `support_faq`，后者来自 BO 答复沉淀）；检索可按供应商过滤。

### 4. 模拟 CRM 与虚拟数据库

**接口**：严格照公司《接口契约》实现，字段、参数、错误码一致。
- `GET /api/chatbot/ventes?du=&au=&perimetre=&vendeur=&statut=`：按 `signedAt` 过滤，上限 200 条，返回 `resume`、`par_vendeur`、`ventes`、`tronque`。
- `GET /api/chatbot/moi/acces`：返回 `vendeur`、`role`、`identifiant_okta`、`email_accreditation`、`derniere_vente`、`date_quiz`。
- 鉴权：`Authorization: Bearer <user_token>`（本地签发 JWT，15 分钟）+ `X-Chatbot-Key`；用户、角色、团队只从 token 解析。
- 角色：salesman 只看自己；manager 看团队；call 访问 `/ventes` 返回 403。
- 只读：只有 GET 路由；不返回终端客户姓名、电话、地址、PDL。
- 错误：400 / 401 / 403 / 429 / 500，可通过开关模拟延迟和故障。
- 开发专用 `POST /dev/token?user=<login>`，仅在 `ENV=dev` 时注册；评测脚本按测试题的 `user_name` 取 token。

**数据**：
- 模型：`users`（含 `email`，用于离线时邮件送达）、`teams`、`sales`。
- 固定数据（手写 fixture，必需）：测试题依赖的约 6 个用户、10 来条销售。
- 背景数据（Faker `fr_FR`，固定 seed，可选）：规则一，Faker 用户不进测试团队；规则二，资质相关日期用相对日期（生成当天往前 20 / 70 天）。
- `scripts/seed.py` 一键重建，每次评测前重新生成并自检（不符则报错退出）。

### 5. 会话记忆

- `PostgresSaver`，以 `conversation_id` 为 `thread_id`，落盘到现有 PostgreSQL。
- 状态中保存最近 N 轮消息、上一轮的 `standalone_query`、未关闭的工单号；BO 答复也写在这里（第五章第 5 节）。

### 6. 规则配置 `config/policy.yaml`（示例）

```yaml
suppliers_in_scope: [ENGIE]
suppliers_out_of_scope: [PLENITUDE, OHM, ALPIQ, EDF, TOTALENERGIES]
access:
  suspension_days: 15
  deaccreditation_days: 60
role_permissions:
  salesman: {data: self, access: true, escalate: true}
  manager:  {data: team, access: true, escalate: true}
  call:     {data: none, access: false, escalate: true}
escalation:
  confirm_before_ticket: true          # 销售员确认后才建工单
  compliance_keywords: [abus de faiblesse, réclamation, litige, avocat, désaccréditation contestée]
  dissatisfaction_repeat_turns: 2      # 同一问题追问 2 次仍不满意 → 提议转人工
  bo_mailbox: bo@venom.local
  bo_sender_allowlist: ["@venom.local"]
  online_window_seconds: 120           # 120 秒内有心跳视为在线
  sla_reminder_hours: 4                # BO 未回复 → 提醒 BO
  seller_status_update_hours: 24       # 仍未答复 → 告知销售员进度
fixed_replies:
  no_sales: "Aucune vente n'est enregistrée pour vous du {du} au {au}."
  no_data_access: "Votre profil n'a pas accès aux données de ventes. Pour toute question, adressez-vous à votre manager."
  escalation_offer: "Je ne peux pas répondre de façon fiable. Voulez-vous que je transmette votre question au back-office ?"
  escalation_created: "Votre demande (ticket {ref}) a été transmise au back-office. Vous recevrez leur réponse {canal}."
  crm_unavailable: "Les données du CRM sont momentanément indisponibles."
```

---

## 五、 转人工闭环

### 1. 架构

```text
              对话侧（同步）                                    后台任务（异步）
 ┌──────────────────────────────────────────┐      ┌──────────────────────────────────────┐
 │ escalation_check / policy_gate            │      │ outbox_worker（每 5 秒）              │
 │        │ 需要转人工                        │      │  取 PENDING 事件 → 发邮件 / 推送        │
 │        ▼                                  │      │  失败指数退避重试，超过 5 次 → DEAD     │
 │ escalate_offer（interrupt，等销售员确认）   │      ├──────────────────────────────────────┤
 │        │ 确认 + 选择接收方式                │      │ inbox_poller（每 30 秒，IMAP）         │
 │        ▼                                  │      │  收 BO 回复 → 校验 → 去引用 → 去重     │
 │ create_ticket（同一事务）：                  │      │  → 工单 RESOLVED → deliver_reply       │
 │   1. 生成法语摘要（去个人信息）              │      ├──────────────────────────────────────┤
 │   2. 写 support_tickets（OPEN）             │      │ deliver_reply                         │
 │   3. 写 outbox：notify_bo 邮件              │      │  1. update_state 写回原对话             │
 │        ▼                                  │      │  2. 送达路由：在线 → SSE 推送            │
 │ 回复："ticket VN-1042 已转交 BO"            │      │              离线 / 选邮件 → 邮件       │
 └──────────────────────────────────────────┘      │  （都写 outbox，保证可靠投递）            │
                                                    ├──────────────────────────────────────┤
                                                    │ sla_watcher（每 10 分钟）               │
                                                    │  超时提醒 BO；告知销售员进度             │
                                                    └──────────────────────────────────────┘
```

后台任务在开发环境用 FastAPI 启动时的 asyncio 循环运行（单进程即可）；需要扩展时换成独立 worker 进程，接口不变。

### 2. 触发转人工

| 触发 | 判断位置 | 依据 | 处理 |
| :--- | :--- | :--- | :--- |
| 销售员明确要求找人（« parler à quelqu'un », « contacter le back-office »） | agent `handover`：`wants_human` | 结构化输出 | 直接进入确认 |
| 销售员不满意（« ça ne répond pas », « pas clair »），或同一问题追问 2 次仍未解决 | agent `handover`：`dissatisfied` | 结构化输出 | 提议转人工（agent 同时可以重新回答） |
| 点踩（未实现） | — | 按钮 | 计划：弹出"是否转给 BO"，确认后建单 |
| 知识库无答案 | agent `handover`：`unanswerable`；或事实校验失败后降级 | 结构化输出 + 代码核对 | 先说明无法可靠回答，再提议转人工 |
| 需要个案处理（某笔订单、某个账号的具体情况） | agent `handover` | 结构化输出 | 先给通用说明，再提议转人工 |
| 写操作请求（取消、修改、重新激活） | `turn_rules`（action，代码强制） | 规则 | 不执行、不假装执行；提议把请求转给 BO，工单只记录文字 |
| 合规高风险（abus de faiblesse 投诉、申诉、法律纠纷） | `policy.yaml` 关键词（代码强制）+ agent `handover`：`compliance` | 规则 + 结构化输出 | 进入确认 |

判定都在生成回答**之前或之时**完成，不依赖生成后的"置信度"。

**销售员确认**：用 LangGraph 的 `interrupt()` 暂停对话，前端显示两个选择：
- 是否转给 BO（必须确认，避免误建单）；
- 接收答复的方式：`自动`（默认，按在线状态）/ `聊天框` / `邮件`。

前端用 `Command(resume={...})` 恢复图的执行。

### 3. 通知 BO（发件）

每张工单发一封邮件到 BO 邮箱（`policy.escalation.bo_mailbox`）：

| 项 | 内容 |
| :--- | :--- |
| 主题 | `[VN-1042] Question vendeur : <问题前 60 字>` |
| `Reply-To` | `bo-reply+VN-1042.<签名>@venom.local`；签名 = HMAC(工单号, 密钥) 前 12 位，防止伪造回复 |
| `Message-ID` | 保存到工单，用于匹配回复的 `In-Reply-To` |
| 正文 | 改写后的问题、3 句法语摘要、AI 的尝试回答（如有）、参考来源文件名、销售员角色与团队、转人工原因；**不含终端客户姓名、电话、地址、PDL** |
| 结尾 | « Répondez directement à cet e-mail : votre réponse sera transmise au vendeur. » |

邮件通过 `Notifier` 接口发送：现在实现 `EmailNotifier`（SMTP）；以后加 Teams、Slack 或工单系统时只需新增实现，业务代码不变。

### 4. 收取 BO 回复（收件）

`inbox_poller` 每 30 秒用 IMAP 读取回复邮箱的未读邮件，按顺序处理：

1. **去重**：按 `Message-ID` 记录在 `inbound_messages`，重复的直接忽略。
2. **匹配工单**：依次用 `Reply-To` 地址中的工单号与签名 → `In-Reply-To` 头 → 主题中的 `[VN-xxxx]`；都匹配不上 → 标记 `UNMATCHED`，等人工处理。
3. **校验发件人**：必须在 `bo_sender_allowlist` 内，否则不转发，记入审计日志。
4. **提取答复正文**：去掉引用的原邮件和签名（`mail-parser-reply`）；结果为空或解析失败 → 工单标记 `NEEDS_REVIEW`，**不转给销售员**。
5. **更新工单**：保存 `human_reply`、`resolved_by`、`resolved_at`，状态 → `RESOLVED`；BO 在回复首行写 `#kb` 表示建议沉淀进知识库。
6. 触发 `deliver_reply`。

**2026-12-15 调整（P7 实施时）**：工作台是主要入口，邮件只是通知（附工单链接），不再解析 BO 的回复邮件。原因：回复邮件的格式、引用和匹配都不可靠；公司版里工作台对应 PHP CRM 中的一个页面。SLA（处理时限）暂不做，以后再加。下面的收件流程保留作参考，P8 改为在工作台回复。

### 5. 送达销售员

`deliver_reply` 做两件事：

1. **写回原对话**：`graph.update_state(config, {"messages": [AIMessage(content=..., additional_kwargs={"author": "back-office", "ticket": "VN-1042"})]})`。销售员之后打开对话就能看到；追问（« Merci, et pour le délai ? »）时 `contextualize` 能用上这条答复。
2. **按状态选择送达渠道**：

| 销售员选择 | 在线（120 秒内有心跳，或 `/events` 连接未断） | 离线 |
| :--- | :--- | :--- |
| 自动（默认） | 推送到聊天框 | 发邮件 |
| 聊天框 | 推送到聊天框 | 不发邮件，下次打开对话时看到（7 天未读则补发一封邮件） |
| 邮件 | 发邮件（聊天框中同样可见） | 发邮件 |

- 推送：`GET /events` 是每个销售员一条 SSE 连接，收到 `ticket_resolved` 事件后前端插入一条标注为 « Réponse du back-office » 的消息。
- 邮件：发到销售员在虚拟数据库中的邮箱，正文包含 BO 答复和返回原对话的链接。
- 推送和邮件都经由 outbox 发送：推送失败（连接刚断开）时自动改为发邮件。

**2026-12-18 P8 实施结果**（与上面设计的差异）：

- **BO 在工作台回复**：`POST /bo/api/tickets/{ref}/reply`。同一个事务里完成三件事：工单改为 `RESOLVED`、写 `replied` 事件、写入 outbox 的 `deliver_reply`。重复点击或两人同时回复，都只有第一次生效（409）。
- **送达**（`app/escalation/delivery.py`，由 outbox 后台任务执行）：
  1. 写回原对话：`graph.update_state`，消息带 `author=back-office`，按 `工单号#第几次回复` 去重；重试时不会重复写入。如果对话正停在一个还没回答的转人工提议上，写回后会重新挂起这个提议，提议 id 不变。
  2. 销售员在线（`GET /events` 的 SSE 连接开着）就推送到聊天框，否则发邮件。邮件附带返回原对话的链接（`/?conversation=…`）。
  3. 工单记一条 `delivered` 事件，注明渠道。工作台“Échanges”一栏能看到每次回复、销售员的追问和送达渠道。
- **销售员的邮箱**：由门户签发的 JWT 带上（`email` claim），建单时存进工单；公司版由 PHP CRM 签发。离线又没有邮箱时，送达任务会重试；回复已经写进对话，销售员下次打开就能看到。
- **关闭和重开**：回复下方有“C'est réglé”和“Ce n'est pas réglé”两个按钮（`POST /tickets/{ref}/close`、`/reopen`）。重开要求销售员写一句补充，同一张工单回到 `OPEN`，再发一封“Relance vendeur”邮件给 BO。
- **Agent 能看到回复**：销售员追问时，只根据那条回复作答，不检索知识库，也不补充别的内容（提示词里一条规则）。
- **暂未实现**：送达偏好（只走聊天框或只走邮件）、`IN_PROGRESS` 认领、7 天自动关闭、SLA 提醒。在线状态目前保存在单个进程的内存里；部署多个进程时，换成 PostgreSQL LISTEN/NOTIFY 或 Redis，接口不用改。

**工单状态**：`OPEN` → `IN_PROGRESS`（BO 在工作台认领，可选）→ `RESOLVED`（已写回并送达）→ `CLOSED`（销售员点"已解决"，或 7 天无追问自动关闭）。销售员对 BO 答复仍不满意 → 在同一工单下追加问题，重新发邮件给 BO（状态回到 `OPEN`），不新建工单。

### 6. 知识沉淀（让同类问题越转越少）

1. BO 回复时加 `#kb`（或在工作台勾选）→ 生成 `kb_candidates`（`draft`）。
2. 审核：改写成通用表述、去除个案信息 → `approved`。**未经审核的 BO 答复不进入知识库。**
3. 增量入库：只对新增片段向量化，元数据 `source=support_faq`、`supplier`、`kb_version`、`reviewed_at`；可撤回。
4. 同时生成一条回归测试题（问题 + 参考答案）追加到测试集，防止以后的改动把它改坏。

**2026-12-18 P9 实施结果**：

- **提议**：工作台回复框下有一个勾选项“Proposer pour la base de connaissances”。勾选后，在回复的同一个事务里生成一条 `kb_candidates` 草稿（`DRAFT`），记录销售员的原话和 BO 的回复。不勾选就不生成：一对一的回复（比如“我明天给你打电话”）本来就不该进知识库。
- **审核**：工作台“Connaissances”页。审核人把问题和答案改写成通用说法，然后发布、拒绝或撤回。发布前代码用 `redact` 检查：文本里还有电话、邮箱、PDL、IBAN 就拒绝（422）。
- **增量入库**（`app/escalation/knowledge.py`）：发布时只对这一条做向量化，写成一个小文档“FAQ back-office VN-xxxx”，元数据记录 `source=support_faq`、工单号、审核人和版本号。审核状态更新和写入知识库在同一个事务里，向量化失败时草稿保持不变；发布后立刻能检索到（演示中约 0.4 秒）。撤回时删除对应的片段，审核记录保留。
- **全量重新入库不会丢**：审核通过的原文保存在 `kb_candidates`，`ingest` 清空知识库表后会自动把它们加回去。
- **回归测试题**：`python -m eval.export_faq_cases` 把每条已发布的知识导出成一道题，写入 `eval/tests_faq_bo.csv`（id `KBF-VN-xxxx-n`）。问题用销售员的原话，参考答案用审核后的文本，和 89 题分开统计。
- **运营指标**：工作台“Indicateurs”页（`GET /bo/api/metrics`），数据直接来自工单相关的表：工单数、各转人工原因的占比、BO 首次回复的中位时长、重开率、送达渠道、知识条目的状态、发送失败的通知数。Langfuse 暂不接入（它要额外存一份对话内容，交付前需要先确认数据合规）。
- **暂未统计**：知识发布后，同类问题的转人工是否减少。要统计这一项，需要记录每轮回答引用了哪些来源，放到交付后的运营阶段再做。

### 7. 数据模型（助手自己的 PostgreSQL，与 CRM 完全分开）

| 表 | 主要字段 |
| :--- | :--- |
| `support_tickets` | `id`、`ref`（VN-1042）、`conversation_id`、`user_ref`、`role`、`standalone_query`、`ai_summary`、`ai_attempt`、`retrieved_refs`、`reason`、`delivery_preference`、`status`、`bo_message_id`、`human_reply`、`resolved_by`、`resolved_at`、`kb_candidate` |
| `ticket_events` | 工单的每次状态变化与操作（审计日志） |
| `outbox` | `id`、`kind`（`email_bo` / `email_seller` / `push_seller`）、`payload`、`idempotency_key`、`status`（PENDING / SENT / DEAD）、`attempts`、`next_attempt_at` |
| `inbound_messages` | `message_id`（唯一）、`ticket_id`、`from`、`received_at`、`status`（MATCHED / UNMATCHED / REJECTED） |
| `user_presence` | `user_ref`、`last_seen_at` |
| `kb_candidates` | `ticket_id`、`question`、`answer`、`supplier`、`review_status`、`reviewer`、`kb_version` |

### 8. 安全与可靠性

- **CRM 只读不变**：工单和邮件都不包含可执行的操作；BO 如需改 CRM，在 CRM 中按现有流程人工处理。
- **防伪造回复**：工单号签名 + 发件人白名单，两者都通过才转发。
- **邮件内容是数据**：BO 答复原样保存和转发；写回对话时标注 `author=back-office`，回答节点把它当作对话内容，不当作系统指令。
- **个人信息最小化**：工单摘要和邮件不含终端客户信息；日志不记录 `user_token`。
- **可靠投递**：建单与写 outbox 在同一个数据库事务中；发送失败指数退避重试；超过 5 次标记 `DEAD` 并通知 BO 邮箱；按幂等键去重，服务重启不重复发送。
- **SLA**：BO 4 小时未回复 → 提醒邮件；24 小时未回复 → 告知销售员仍在处理。

---

## 六、 评测与运营指标

### 1. 评测协议（已实现）

- 评分逻辑与公司 `regression.py` 一致（规则、评委提示词、结论映射），保证与 Dify 版可比。
- 评委 `mistral-large-latest`，每题 3 票取多数（单票评委对同一回答重复打分时，20 题中有 4 题结论翻转）。
- 评测时回答温度固定为 0；每轮记录 git 版本、模型、温度、提示词与测试集指纹。
- 迭代用冒烟集（20 题，约 3 分钟），确认后跑全量把关（72 题约 8 分钟）；逐题对比上一轮，变化超过噪声才算改进。
- 评委第二步：`eval/kb_check.py` 核对评委判的"编造"是否真的没有原文依据（引文由代码在知识库里查证）。
- 来源标注放在单独的 `eval/source_labels.csv`（共享测试集不改），用于计算 hit@8 / MRR。

### 2. 转人工测试

- **`ESC` 题组**（约 20 题）：明确要求找人、表达不满、知识库无答案、写操作、合规关键词各若干；另含"看起来像但不该转"的反例。指标：判定准确率、误转率。
- **端到端自动化测试**（pytest + GreenMail 容器）：提问 → 确认 → 检查 BO 收到的邮件内容 → 用脚本回复该邮件 → 检查工单变为 `RESOLVED` → 分别模拟销售员在线 / 离线，检查聊天推送或销售员邮件 → 追问一轮，检查上下文包含 BO 答复。
- **故障注入**：SMTP 不可用、回复无法匹配、发件人不在白名单、重复投递、回复只有引用内容。

### 3. 指标

| 指标 | 计算方式 |
| :--- | :--- |
| 准确率 / 关键题通过率 | OK / PARTIEL / KO，按能力拆分；关键题 100% |
| 检索质量 | hit@8、MRR |
| 转人工判定准确率 | 按 `reason` 的混淆矩阵；误转率 |
| 延迟 | 首字时间与总耗时 p50 / p95 |
| 成本 | 每题平均 token、欧元 / 1000 题 |
| 稳定性 | 同一题多次结果不一致的比例 |
| **AI 独立解决率** | 未转人工且未被点踩的对话占比 |
| **转人工率** | 按 `reason` 拆分 |
| **答复时长** | 建单 → BO 回复；BO 回复 → 销售员收到 |
| **送达成功率** | outbox 中 SENT / 全部；DEAD 数量 |
| **沉淀效果** | 沉淀前后同类问题的 AI 解决率；工单关闭后同话题的重开率 |

**消融（与 Dify 对比部分，一次只改一个变量）**：纯向量 vs 混合 + RRF vs 混合 + RRF + 重排；有 / 无 `contextualize`；Top-K 5 / 8 / 12；切片大小；分类器路由 vs LLM 自由调工具。

**公平性**：两边同一版知识库、测试集、虚拟数据库、评委；不为代码版单独调提示词刷分。报告写"什么场景选哪个"，并用数据支撑。

---

## 七、 技术栈

| 层 | 选型 | 说明 |
| :--- | :--- | :--- |
| API | FastAPI + SSE | `POST /chat` 流式回答；`GET /events` 推送 BO 答复 |
| 编排 | LangGraph `StateGraph` + `PostgresSaver` | `interrupt()` 做销售员确认；`update_state()` 写回 BO 答复 |
| 模型 | agent：Mistral medium（失败退 small）或 Claude Haiku 5.5（`AGENT_PROVIDER`）；工单摘要：Mistral small | 只要求厂商不把数据用于训练（公司 IT 2026-12-16 确认） |
| 向量化 | `mistral-embed`，1024 维 | 换模型需重新入库 |
| 存储 | PostgreSQL 16 + pgvector + 法语 tsvector | 向量、全文、会话、工单、发件箱一个库 |
| 重排 | qwen3-rerank（DashScope API） | 不跑本地模型，服务器不需要 GPU 和大内存 |
| 邮件 | 只发不收：标准库 `smtplib`；开发用 Mailpit 容器（SMTP 1025，网页 8025） | BO 在工作台回复，不解析回复邮件；生产换公司 SMTP 或 Microsoft Graph |
| 后台任务 | asyncio 循环（随 FastAPI 启动） | 需要扩展时换独立 worker |
| 模拟 CRM | FastAPI + SQLAlchemy + Faker + PyJWT | 独立服务 |
| 观测 | 工单事件表 + 工作台“Indicateurs”页 | Langfuse 暂不接入（需先确认数据合规），配置和容器已删除 |
| 测试 | pytest + `eval/` | 单元与集成测试、回归评测（89 题 + 20 道留出题）、转人工判定评测 |
| 评委 | `mistral-large-latest`，默认 3 票取多数（`--votes 1` 省钱不省时）；可切换 Claude | |

---

## 八、 项目目录结构

```text
venom-assistant-code/
├── app/
│   ├── api/          main.py（/chat、/chat/escalation、/bo、/conversations、/health）, auth.py, schemas.py, sse.py
│   ├── graph.py      input_guard → agent → escalation_check → output_guard → escalation_offer
│   ├── agent/        tools.py（search_kb、get_my_sales、check_my_account）, grounding.py（答案格式与事实校验）
│   ├── nodes/        guard.py, agent.py, escalation.py
│   ├── policy.py     turn_rules：本轮约束与强制转人工
│   ├── rag/          chunking.py, embeddings.py, ingest.py, retrieve.py, rerank.py, grounding.py
│   ├── tools/        dates.py, crm.py, access.py, format.py
│   ├── escalation/   store.py（工单、知识候选）, outbox.py, notifier.py, delivery.py（送达）, presence.py（在线状态）,
│   │                 knowledge.py（知识沉淀）, summary.py, redact.py
│   ├── prompts/      agent.txt, ticket_summary.txt
│   ├── llm.py        Mistral 客户端与 Claude 适配器（AnthropicChat）
│   ├── memory.py, state.py, usage.py, config.py
├── web/              index.html（聊天页）, bo.html（BO 工作台）
├── mock_crm/         main.py, models.py, auth.py, fixtures.py
├── scripts/          seed.py
├── config/           policy.yaml, pricing.yaml, kb_validity.yaml
├── tests/            单元与集成测试（220 个，按模块命名；含 CRM"只发 GET"和红线断言）
├── eval/             run_eval.py, rejudge.py, kb_check.py, judges.py, escalation_eval.py…（测试集、报告不进 Git）
├── data/             知识库原文（不进 Git）
└── docs/             本文档、评测记录、agent 重构方案
```

---

## 九、 实施路线

| 阶段 | 内容 | 验收 | 状态 |
| :--- | :--- | :--- | :--- |
| **P0** | 仓库、Docker pgvector、配置、密钥隔离 | 一条命令启动 | ✅ |
| **P1** | 切片、向量化、全文索引入库 | COL01–05 能检索到 | ✅ |
| **P2** | 评测体系 + docs 技能：检索调参、`contextualize`、回答提示词、**可答性判定**、Dify 后端适配器 | 能跑完整测试集；docs 类 OK 率接近 Dify；MT01–03 通过 | 评测体系、检索 + 重排、`contextualize`、prompt v2、可答性判定 ✅（有效 67 题 OK 20）；Dify 适配器待做 |
| **P3** | `input_guard`、`route`、`policy_gate`、`output_guard`、`PostgresSaver` | 路由准确率 ≥ 90%；PIE01–04、ACT01、范围外题全过 | 代码 ✅（图、规则层、防护、PostgresSaver，64 个测试）；`route` 已在 P7.5 中被 agent 取代 |
| **P4** | 模拟 CRM + 虚拟数据库（含用户邮箱）、`data_skill`、`acces_skill` | DAT、ACC、PIE05 通过 | ✅ 完整对话评测 15/18，关键题 4/4；3 道 KO 是评委把 CRM 返回的数据判为“编造” |
| **P5** | API：`POST /chat`（SSE）、`/health`；demo 聊天页 | 流式输出可测首字时间 | ✅ 首个状态 < 350 ms；答案在校验后才流式输出（文档问答约 6 s，数据查询约 2 s）；对话归属校验；重启后会话保留 |
| **P6** | 最终对比（2026-12-18 改为与上一版意图路由对比，不再做 Dify） | 报告含全部核心指标 | 完成：109 题 OK 率 88% 对 75%，留出题 85% 对 40% |
| **P7** | **转人工（发件）**：不满 / 找人 / 合规标志（当时在 `route`，现为 agent 的 `handover` 字段）、`escalation_check`、`interrupt` 确认、工单表、outbox、BO 通知邮件（Mailpit）、BO 工作台（只读） | `ESC` 判定准确率 ≥ 95%；原题误转率 < 5%；BO 收到格式正确的邮件 | 完成：判定 28/28，误转 1/89 |
| **P7.5** | **agent 重构**：分类器 + 技能模板 → agent + 只读工具 + 代码护栏（[04-agent-redesign.md](04-agent-redesign.md)）；Claude Haiku 适配；全部模型改为 API；工具并行调用 | 红线测试 100%；转人工判定 ≥ 95%；回归 OK 率不低于旧流水线 | 代码 ✅（181 个测试）；Haiku：全量 65/89 → 修复后重跑失败题 11 道转 OK（全量确认待跑）；转人工判定 24/28；冒烟集 20/20（规则），p50 5.4 s / p95 9.2 s |
| **P8** | **转人工（收件与送达）**：`inbox_poller`、回复匹配与校验、`update_state` 写回、`/events` 推送、在线状态、送达路由、SLA 提醒、BO 工作台 | 端到端邮件测试通过（在线 / 离线两条路径）；BO 回复后 1 分钟内送达；故障注入用例通过 | 完成（2026-12-18；SLA、送达偏好、自动关闭推迟） |
| **P9** | **知识沉淀与运营指标**：`kb_candidates` 审核、增量入库、自动生成测试题；Langfuse 链路、运营指标、README、架构图 | 一张工单从提问到沉淀后 AI 直接答对的完整演示；全部验收标准满足 | 完成（2026-12-18；Langfuse 与“沉淀后转人工减少”的统计推迟） |

**排序理由**：
1. 文档问答占 90 题中的 72 题，且可答性判定是转人工最主要的入口，所以 P2 先做。
2. P3 的路由和规则层是转人工触发的前提。
3. P4 提供销售员身份和邮箱，P5 提供推送通道，转人工依赖这两者。
4. 最终对比（P6）只涉及核心问答；原计划与 Dify 对比，实际在全部完成后与上一版意图路由对比（同一评委、同一测试集）。
5. 转人工拆成发件（P7）和收件送达（P8），每一步都能单独演示和测试。

---

## 十、 公开与简历

- 仓库保持私有；知识库原文、测试集、`.env` 不进 Git。公开展示时另做脱敏版（虚构能源公司 + 自编文档 + 同一套虚拟数据库）。
- 简历中的数字必须来自实测，不预先填写。表述方向："带人工兜底与知识闭环的 agent 助手，并与自己的上一版（意图路由）做了量化对比，包括没见过的留出题"。
- 面试可讲的决策：
  - 为什么评测先行，以及如何处理评委本身的噪声（多票取多数）。
  - 为什么边界规则用代码不用提示词；为什么 RRF 分数不能当可答性阈值。
  - 为什么转人工判定放在生成之前，而且要销售员确认。
  - 为什么用 outbox 模式发邮件；如何防止伪造的 BO 回复。
  - 为什么 BO 答复要写回对话历史（追问能接上），而进入知识库前必须审核并同时生成测试题。
