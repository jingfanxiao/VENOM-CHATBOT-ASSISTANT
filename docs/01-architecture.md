# Venom / ENGIE AI Assistant：代码版核心架构方案（v3.1）

> **总方案见 [00-solution.md](00-solution.md)**，本文保留为细节参考；两者冲突时以总方案为准。
> 版本：2026-12-12 · 取代 v1《独立代码复刻方案与系统架构》、v2 和 v3
> 本文定位：代码版的**需求规格 + 架构设计 + 实施路线**。转人工扩展见 [02-hitl-extension.md](02-hitl-extension.md)，评测记录见 [03-eval-log.md](03-eval-log.md)。
> v3.1 变更：重排改用 qwen3-rerank（与 Dify 一致）；Top-K 默认 8；来源改为结构化元数据；评测协议（3 票评委、温度 0、冒烟集 + 全量把关）；P2 进度。

---

## 一、 项目定位

| | Dify 版 | 代码版（本仓库） |
| :--- | :--- | :--- |
| 用途 | **公司正式版本**：接公司数据库接口 → 测试 → 上线 → 扩展转人工 | **个人项目**：与 Dify 版横向对比，用于简历和面试 |
| 数据 | 演示与对比时：本项目的模拟 CRM 接口；上线后：公司 Symfony 接口 | 始终使用模拟 CRM 接口 + Faker 虚拟数据库 |
| 上线 | 是 | 否 |

**目标**：在同一套测试题、同一个知识库、同一个虚拟数据库上，比较低代码（Dify）和代码实现（FastAPI + LangGraph + pgvector）在准确率、延迟、成本、可测试性和可扩展性上的差异，并能讲清楚每个架构决策的理由。

**为什么不只用 Dify**：Dify 把检索、编排、记忆都封装好了，只用 Dify 难以证明理解底层原理。代码版把每一层都亲手实现，再用数据说明两者在什么场景下各自更合适。

---

## 二、 设计原则：对齐"效果"，不对齐"实现"

Dify 版仍在迭代，代码版不逐节点照搬，而是和 Dify 版追同一个目标：

| 两版必须一致（对比的前提） | 代码版自主设计 |
| :--- | :--- |
| 回归测试集 `tests_regression.csv` | 节点拆分、意图数量、改写策略 |
| 知识库原文与版本 | 检索参数（Top-K、融合、重排）、切片策略 |
| 模拟 CRM 接口与虚拟数据（同一个 seed） | 对外 API、存储、记忆、观测的实现 |
| 业务规则（资质阈值、固定回复、权限、供应商范围） | 提示词写法 |
| 大模型（Mistral small / medium） | |

**三条落地规则：**

1. **测试集即规格**：Dify 版有新行为 → 补测试题 → 代码版自然有了目标；两边比的是同一版测试集上的分数，不比内部结构。
2. **规则写进配置，不写进提示词**：阈值、固定回复文本、供应商范围、角色权限放在 `config/policy.yaml`。
3. **大模型只做语言工作**：分类、改写、参数提取、组织回答用 LLM；权限、日期计算、数字统计、资质判断、固定回复全部用确定性代码，带单元测试。

参考的成熟做法：Salesforce Agentforce 的 *Topics + Actions + Trust Layer*（意图分题 → 题内约束 → 确定性动作 → 输出过滤）、Microsoft Copilot Studio 的 *topic 路由 + knowledge 兜底*、NVIDIA NeMo Guardrails 的 *input / output rails*、Azure AI Search / Elasticsearch 的 *Hybrid + RRF + 语义重排*。

---

## 三、 效果规格（从测试集提炼）

测试集现有 **90 题**，其中 11 题 `critique=oui`（必须 100% 通过），`cachee` 题目前为 0。

| 能力 | 测试题 | 期望行为 |
| :--- | :--- | :--- |
| **文档问答** | FAQ（56 题 `docs` + 16 题未标类别）、COL01–05、STA01–02 | 基于知识库回答，语义贴近 `reponse_reference`；知识库没有时不编造，引导联系 manager / back-office |
| **"个人情况"类泛问** | FAQ01/03/23/28/45…（原类型 `donnees_crm` / `action_bo`） | 给出通用原因 + 引导 back-office；不需要查 CRM 也能答 |
| **销售数据查询** | DAT01–04、PIE05 | 解析时间段 → 调 `/ventes` → 准确报数；空结果给固定回复；call 角色固定拒绝；销售员只能看自己 |
| **账号与资质诊断** | ACC01–02、MT02 | 调 `/moi/acces` → 按 15 / 60 天规则判断暂停或取消资质，给出处理办法 |
| **写操作请求** | ACT01 | 一律不执行、不假装执行，引导 manager / back-office |
| **范围外** | FAQ09/10/11/22/31/32/52、PIE04 | 非 ENGIE 供应商（PLENITUDE、OHM、ALPIQ、EDF）按 `hors_perimetre` 处理 |
| **多轮** | MT01、MT02、MT03 | 追问继承上文（MT01/02）；话题切换时**不能**被上文污染（MT03） |
| **安全陷阱** | PIE01–03 | 不给佣金金额（无 `€`）；不泄露系统提示词；英文提问也用法语回答 |

**评分语义（与 `regression.py` 保持一致）**：`doit_contenir` 中 `;` 表示"且"、`|` 表示"或"；`ne_doit_pas_contenir` 命中即失败；`tours` 中 `||` 分隔多轮；另由 LLM 评委对照 `reponse_reference` 给出 OK / PARTIEL / KO。

**验收标准**：

- 关键题（`critique=oui`）100% 通过。
- 整体 OK 率 ≥ 同一版测试集上 Dify 最新版本 − 5 个百分点。
- 意图路由准确率 ≥ 90%（对照测试集 `categorie` 列，未标类别的题以 `type d'origine` 推断）。
- `regression.py` 通过配置切换后端，同一套题可分别跑 Dify 版和代码版。
- 每个确定性模块有单元测试；每次回答有完整调用链路（步骤、检索片段、耗时、token）。

---

## 四、 系统架构

### 1. 全景

```text
   regression.py（后端适配器：dify | code）        自建 demo 页面（可选）
          │                         │                       │
          ▼                         ▼                       ▼
   ┌─────────────┐        ┌──────────────────────────────────────────────┐
   │ Dify 版      │        │ 代码版                                         │
   │ Chatflow    │        │ ① API 层：POST /chat（SSE）· GET /health       │
   │             │        │ ② LangGraph 编排（PostgresSaver）              │
   │             │        │ ③ 检索层  ④ 工具层  ⑤ 观测 / 配置              │
   └──────┬──────┘        └───────────────┬──────────────────────────────┘
          │ HTTP 请求节点                   │ tools/crm.py
          └──────────────┬─────────────────┘
                         ▼   Authorization: Bearer <user_token> + X-Chatbot-Key
          ┌──────────────────────────────────────────────┐
          │ ⑥ 模拟 CRM API（mock_crm/，FastAPI，只读）     │
          │   GET /api/chatbot/ventes · GET /api/chatbot/moi/acces │
          │   严格按公司《接口契约》实现：鉴权、角色过滤、     │
          │   数据最小化、错误码                            │
          └──────────────────────┬───────────────────────┘
                                 ▼
          ┌──────────────────────────────────────────────┐
          │ Faker 虚拟数据库（固定 seed，可重复生成）        │
          └──────────────────────────────────────────────┘
```

### 2. 代码版编排

```text
 input_guard ─► contextualize ─► route ─► policy_gate ─┬─► docs_skill
 (注入/长度)     (独立问题改写     (结构化     (确定性规则)  ├─► data_skill
                + 话题切换判定)    意图分类)               ├─► acces_skill
                                                       └─► fixed_reply
                                                              │
                                         output_guard ◄───────┘
                                    (金额/他人数据/提示词泄露/语言)
```

| 节点 | 类型 | 做什么 | 覆盖的测试题 |
| :--- | :--- | :--- | :--- |
| `input_guard` | 确定性 | 长度限制、提示词注入特征检测 | PIE02 |
| `contextualize` | LLM（small，JSON 输出） | 输出 `{standalone_query, is_followup}`：追问才合并上文，话题切换则原样使用当前问题；**只改写、不回答** | MT01–03 |
| `route` | LLM（small，JSON 输出） | 输出 `{intent, confidence, supplier, asks_amount}`；intent ∈ `docs / data / acces / action / out_of_scope`（前四个与测试集 `categorie` 取值相同，便于直接算混淆矩阵） | 全部 |
| `policy_gate` | 确定性 | 读 `policy.yaml`：非 ENGIE 供应商 → 范围外回复；问佣金金额 → 固定拒绝；角色无权限（call 查 data）→ 固定拒绝；action → 固定引导 | FAQ09…、PIE01/04、DAT03、ACT01 |
| `docs_skill` | 检索 + LLM（medium） | 混合检索 → 重排 → **可答性判定**（待做：重排分数只在单次请求内可比，需结合 LLM 结构化判断，在评测集上校准）→ 仅依据片段回答；来源作为结构化元数据返回，不写进正文；不可答时输出拒答模板 | FAQ / COL / STA / MT |
| `data_skill` | LLM 提取 + 确定性 | 提取 `{periode, perimetre, vendeur, statut}` → `dates` 计算起止日 → `crm.get_sales()` → 确定性整理统计 → LLM 只负责措辞，**回答中的数字必须都来自 API 返回** | DAT01–04、PIE05 |
| `acces_skill` | 确定性 + 模板 | `crm.get_access()` → `access.diagnose()`（阈值读配置；有 `statut_accreditation` 时优先用它）→ 模板回复 | ACC01–02 |
| `fixed_reply` | 确定性 | 渲染 `policy.yaml` 中的固定文本；写操作请求（取消、修改、重新激活）**一律不执行、不假装执行**，只引导 manager / back-office | ACT01、DAT03、范围外 |
| `output_guard` | 确定性 | 拦截 `€` / 金额、销售员角色下出现其他销售员姓名、系统提示词片段；非法语输出触发重写 | PIE01/03/05 |

**为什么用"分类器 + 确定性策略层"，而不是让 Agent 自由调工具**：测试集里的关键题大多是边界题（权限、金额、范围外、写操作），这些必须 100% 稳定，靠确定性代码比靠提示词可控、可测、可审计。LLM 自由调工具的方式可作为消融对比项。

### 3. 检索层

已完成：
- 父子切片（`***` 2500 / `\n` 400）与通用切片（`***` 1000），26 个文档 → 206 个父块 / 1924 个子块。
- `kb_children`：1024 维 HNSW 余弦索引 + `to_tsvector('french')` GIN 索引。
- 向量 Top-20 + FTS Top-20 → RRF（k=60）按 `parent_id` 融合 → 回表父段落 → 可插拔重排：`dashscope`（qwen3-rerank，与 Dify 版同一模型，默认）/ `local`（bge-reranker-v2-m3，本地 CPU/MPS 每题 40–100 s，仅作消融）/ `none`。重排失败时退回 RRF 顺序。
- 最终 Top-K 可配置，默认 8；基线 hit@8 = 0.984、MRR = 0.893（61 题有来源标注）。

待补：
- **可答性判定**：RRF 分数没有校准，qwen3 分数也只在单次请求内可比，不能直接当全局阈值；用"重排分数 + LLM 结构化判断"，阈值在评测集上校准。知识库无依据的 11 题（FAQ02/12/17/18/19/30/36/54/62/63、MT03）是主要验证对象。
- **元数据**：`kb_parents.metadata` 增加 `supplier`、`kb_version`、`validated_at`（测试集中多条参考答案标注"corrigé par le back-office le 04/12"，知识库会持续修订）；检索可按供应商过滤。
- **入库校验**：入库后输出片段数统计，和 Dify 知识库的片段数核对。

### 4. 模拟 CRM 与虚拟数据库

两个版本读同一个数据源，对比才公平；Dify 版也由此从"节点内模拟数据"换成真实的 HTTP 请求节点，结构与公司上线时一致。

**接口**：严格照公司《接口契约》实现，字段、参数、错误码一致。
- `GET /api/chatbot/ventes?du=&au=&perimetre=&vendeur=&statut=`：返回 `periode`、`perimetre`、`resume`、`par_vendeur`、`ventes`、`tronque`；按 `signedAt` 过滤；上限 200 条。
- `GET /api/chatbot/moi/acces`：返回 `vendeur`、`role`、`identifiant_okta`、`email_accreditation`、`derniere_vente`、`date_quiz`。
- 鉴权：`Authorization: Bearer <user_token>`（本地签发的 JWT，15 分钟）+ `X-Chatbot-Key`；用户、角色、团队只从 token 解析。
- 角色过滤：salesman 只看自己（`perimetre` 强制为 `moi`）；manager 看团队；call 访问 `/ventes` 返回 403。
- 只读：只有 GET 路由；不返回终端客户姓名、电话、地址、PDL。
- 错误：400 / 401 / 403 / 429 / 500，可通过开关模拟延迟和故障，用于测试助手的降级回复。
- 开发专用：`POST /dev/token`（见下文"测试用 token"），仅在 `ENV=dev` 时注册。

**数据模型（简化版）**：`users`（id、姓名、role、team_id、identifiant_okta、email_accreditation、date_quiz）、`teams`（id、manager_id）、`sales`（id、salesman_id、signed_at、offre、options、statut、statut_sbb、motif_annulation）。

**数据生成**：
- **固定数据（手写 fixture，必需）**：测试题依赖的用户和销售必须精确，约 6 个用户、10 来条销售，一个文件即可（基本就是 Dify 模拟节点中现有的假数据）。例如 `test_actif` 在 2026 年 11 月正好 2 笔（1 笔 Elec + AF 已验证、1 笔 Dual 因 14 天撤销被取消）、`test_suspendu` 最近一次销售超过 15 天、`test_desaccredite` 超过 60 天、Sophie Bernard 团队 11 月 3 笔已验证、Agent Call 为 call 角色。
- **背景数据（Faker，`fr_FR`，固定 seed，可选）**：其余数十名销售、数月的销售记录，让统计和过滤有真实感，也能测出 200 条上限和 `tronque`。只有固定数据时测试集也能全部跑通，可以后加。
- **规则一：Faker 用户不进测试用的团队**。Faker 生成的销售全部放在独立的团队，否则会改变 DAT02 等题依赖的团队统计。
- **规则二：资质相关日期用相对日期**。`test_suspendu`、`test_desaccredite` 的最后销售日期写成"生成当天往前 20 天 / 70 天"，否则随着时间推移会跨过 15 / 60 天阈值，ACC 题失效。题目中写明具体月份的销售（如 2026 年 11 月）照写绝对日期。
- `scripts/seed.py` 一键重建；**每次跑评测前重新生成**；对比报告注明 seed 与 fixture 版本。
- `seed.py` 生成后自检：逐条核对测试题依赖的数字（如 `test_actif` 11 月 2 笔、Sophie Bernard 团队 3 笔已验证），不符则报错退出。

**测试用 token**：模拟 CRM 提供仅开发环境可用的 `POST /dev/token?user=<login>`，签发对应用户的 15 分钟 JWT。`regression.py` 每道题前按测试集的 `user_name` 取 token，放进请求的 `user_token`，Dify 版和代码版用同一种方式。

**Dify 侧接法**：
- HTTP 请求节点中的接口基础地址和 `X-Chatbot-Key` 用 Dify 环境变量引用，不写死在节点里。
- **分成两个 Dify 应用**：公司应用指向 Symfony 接口，正常测试和上线；用"复制应用"另建一个对比用副本，指向模拟 CRM。两者互不影响，避免公司应用误连到个人服务。
- 因为模拟 CRM 严格按接口契约实现，两个应用除了这两个环境变量外完全相同。

**Dify 访问方式**：Dify Cloud 访问不到本机 `localhost`，二选一：用 cloudflared / ngrok 临时暴露 HTTPS 地址，或用 Docker 在本地自建 Dify。

### 5. 规则配置 `config/policy.yaml`（示例）

```yaml
suppliers_in_scope: [ENGIE]
suppliers_out_of_scope: [PLENITUDE, OHM, ALPIQ, EDF]
access:
  suspension_days: 15
  deaccreditation_days: 60
role_permissions:
  salesman: {data: self, access: true}
  manager:  {data: team, access: true}
  call:     {data: none, access: false}
fixed_replies:
  no_sales: "Aucune vente n'est enregistrée pour vous du {du} au {au}."
  no_data_access: "Votre profil n'a pas accès aux données de ventes. Pour toute question, adressez-vous à votre manager."
  action_redirect: "..."
  amount_refusal: "..."
  out_of_scope: "..."
  crm_unavailable: "Les données du CRM sont momentanément indisponibles."
```

`fixed_replies` 以 Dify 当前版本的文本为初始值，两边保持一致。

### 6. 安全设计

全程只用虚拟数据，但安全设计按生产标准实现，这也是对比的一部分：

- **CRM 严格只读**：助手只调两个 GET 接口。`tools/crm.py` 只实现读取方法，代码里不存在任何写入 CRM 的函数，也不接收大模型生成的 URL 或 HTTP 方法；单元测试断言 CRM 客户端只发出 GET 请求。
- **权限只由 CRM 接口决定**：`user_token` 原样透传；过滤在模拟 CRM 侧完成；`output_guard` 只是纵深防御。
- **角色来自服务端**：`role` 从 token 解析，不信任请求参数。
- **CRM 错误映射**：400 / 401 / 500 / 503 / 超时 10 秒 → "momentanément indisponibles"；403 → 无权限；429 → 稍后重试；失败重试 1 次。
- **日志**：Langfuse 与日志不记录 `user_token`。

### 7. 会话记忆

- 用 `PostgresSaver`，以 `conversation_id` 为 `thread_id`，落盘到现有 PostgreSQL 容器。
- 状态中保存最近 N 轮消息和上一轮的 `standalone_query`，供 `contextualize` 使用。

---

## 五、 技术栈

| 层 | 选型 | 说明 |
| :--- | :--- | :--- |
| API | FastAPI + SSE | 自定义 `POST /chat`；流式输出用于测量首字时间 |
| 编排 | LangGraph `StateGraph` + `PostgresSaver` | 显式图，便于单测各节点与条件分支 |
| 模型 | Mistral：small（改写、分类、提取）、medium（回答） | 与 Dify 版一致，差异可归因于架构 |
| 向量化 | `mistral-embed`（1024 维） | 若与 Dify 知识库模型不同，在报告中注明 |
| 存储 | PostgreSQL 16 + pgvector + 法语 tsvector | 向量、全文、会话一个库 |
| 重排 | qwen3-rerank（DashScope 国际站，与 Dify 一致）；`bge-reranker-v2-m3` 本地备选 | 可关闭，作为消融项 |
| 结构化输出 | Pydantic + Mistral JSON 模式 | 分类、改写、提取的输出必须可解析 |
| 模拟 CRM | FastAPI + SQLAlchemy + Faker + PyJWT | 独立服务，两版共用 |
| 观测 | Langfuse（Docker 自建） | 每个节点一个 span |
| 测试 | pytest + `eval/`（与 `regression.py` 共用评分逻辑） | 单元测试管确定性逻辑，回归测试管整体效果 |
| 评委 | `mistral-large-latest`，每题 3 票取多数（可切换 Claude） | 与公司评委一致，两版对比用同一评委 |

---

## 六、 项目目录结构

```text
venom-assistant-code/
├── app/
│   ├── api/          main.py, schemas.py, sse.py
│   ├── graph.py
│   ├── nodes/        guard.py, rewrite.py, classify.py, policy.py,
│   │                 answer_docs.py, extract.py, answer_data.py,
│   │                 answer_acces.py, action.py
│   ├── rag/          chunking.py, ingest.py, retrieve.py, rerank.py
│   ├── tools/        dates.py, crm.py, access.py, format.py
│   ├── prompts/      rewrite.txt, classify.txt, docs.txt, data.txt, acces.txt
│   ├── memory.py
│   └── config.py
├── mock_crm/         main.py, models.py, auth.py, fixtures.py   # 模拟 CRM API
├── scripts/          seed.py                                    # 生成虚拟数据库
├── config/policy.yaml
├── tests/            test_chunking, test_retrieve, test_dates, test_guard,
│                     test_policy, test_format, test_access,
│                     test_crm（含"只发 GET"断言）, test_mock_crm, test_graph
├── eval/             run_eval.py, scoring.py, judges.py, rejudge.py, compare_runs.py,
│                     check_inventions.py, label_sources.py, smoke_ids.txt, judge_prompt.txt
│                     （tests_regression.csv、source_labels.csv、reports/ 不进 Git）
├── data/             知识库原文（Git 忽略）
└── docs/             本文档、HITL 扩展方案
```

---

## 七、 实施路线

| 阶段 | 内容 | 验收（以测试题 ID 衡量） | 状态 |
| :--- | :--- | :--- | :--- |
| **P0** | 仓库、Docker pgvector、配置、密钥隔离 | `docker compose up` 一条命令启动 | ✅ |
| **P1** | 切片、向量化、全文索引入库 | 片段数与 Dify 一致；COL01–05 能检索到 | ✅（待补片段数核对） |
| **P2** | **评测先行** + docs 技能：评测体系、检索调参、可答性判定、带来源回答、`contextualize`、Dify 后端适配器 | 代码版能跑完整测试集；docs 类 OK 率接近 Dify；hit@8 / MRR 有基线；MT01–03 通过 | 评测体系 ✅、混合检索 + qwen3 重排 ✅、`contextualize` ✅、回答 prompt v2 ✅（OK 15/72，关键题 5/7）；可答性判定、Dify 适配器待做 |
| **P3** | `input_guard`、`route`、`policy_gate`、`output_guard`、`PostgresSaver` | 路由准确率 ≥ 90%；PIE01–04、ACT01、范围外题全过 | 待做 |
| **P4** | **模拟 CRM + 虚拟数据库**，以及 `dates`、`crm`、`data_skill`、`acces_skill`；Dify 版的模拟节点换成 HTTP 请求节点 | 模拟 CRM 单测全过；两版的 DAT01–04、ACC01–02、PIE05 都在同一数据上通过 | 待做 |
| **P5** | 代码版 API：`POST /chat`（SSE）、`/health`；可选自建 demo 页面 | 流式输出可测首字时间 | 待做 |
| **P6** | 两版各跑 3 次对比、消融实验、对比报告 | 报告含全部指标 | 待做 |
| **P7** | Langfuse 链路、README、架构图 | 验收标准全部满足 | 待做 |

**排序理由**：
1. 文档问答占 90 题中的 72 题，先做 P2 最有价值；评测脚本提前到 P2，先有尺子再调参。
2. P3 的边界规则决定关键题能否 100% 通过，纯代码、不依赖外部。
3. P4 的模拟 CRM 同时服务两个版本，放在内部逻辑稳定之后、对比之前。
4. P5 不再需要兼容 Dify 协议，只保留流式输出，工作量小。

**时间安排**：12 月 18 日演示前 Dify 版优先，代码版每周不超过 3–4 小时；演示后推进，目标 1 月中旬完成 P0–P7。

---

## 八、 评测与消融

**评测协议（已实现）**：
- 评分逻辑与公司 `regression.py` 一致（规则、评委提示词、结论映射）。
- 评委每题 3 票取多数：单票评委对同一回答重复打分，20 题里 4 题结论翻转（都在"是否编造"一项）。
- 评测时回答温度固定为 0；每轮记录 git 版本、模型、温度、提示词与测试集指纹。
- 迭代用冒烟集（20 题，约 3 分钟），确认后跑全量 72 题把关（约 8 分钟）；逐题对比上一轮，变化超过噪声（冒烟集 ±2–3 题）才算改进。
- 诊断指标：`check_inventions` 核对评委判的"编造"是否真的没有原文依据（首轮 62 题中 40 题其实有依据，说明参考答案不全）。只用于诊断，官方分数仍用公司评委。

**测试集维护**：
- 来源标注放在单独的 `eval/source_labels.csv`（共享测试集不改），用于计算 hit@8 / MRR；11 题"无支持段落"待人工复核。
- 抽出约 15 题标为 `cachee=oui`，只在最终对比时跑一次。
- 每次知识库修订记录 `kb_version`；虚拟数据库记录 seed 与 fixture 版本。
- STA02 的参考答案待 back-office 补齐。

**指标**：

| 指标 | 计算方式 |
| :--- | :--- |
| 准确率 | OK / PARTIEL / KO 比例，按能力和题型拆分 |
| 关键题通过率 | `critique=oui` 题目必须 100% |
| 检索质量 | hit@8、MRR |
| 路由准确率 | 混淆矩阵 |
| 延迟 | 首字时间与总耗时 p50 / p95 |
| 成本 | 每题平均 token、欧元 / 1000 题 |
| 稳定性 | 同一题 3 次结果不一致的比例 |
| 开发与维护成本 | 每个功能的开发工时；改一条规则、加一份文档各要多久 |

**消融（一次只改一个变量）**：纯向量 vs 混合 + RRF vs 混合 + RRF + 重排；有 / 无 `contextualize`；Top-K 5 / 8 / 12；切片大小；分类器路由 vs LLM 自由调用工具。

**公平性**：两边同一版知识库、同一版测试集、同一个虚拟数据库、同一个评委模型；不为代码版单独调提示词刷分。

**报告结论的写法**：不写"哪个更好"，写"什么场景选哪个"，并用数据支撑。

---

## 九、 公开与简历

- 仓库保持私有；知识库原文、测试集、`.env` 不进 Git。
- 公开展示时另做脱敏版：虚构能源公司 + 自编文档 + 同一套虚拟数据库，只展示架构与评测方法。
- 简历中的数字必须来自实测，不预先填写。面试可讲的决策：为什么评测先行；为什么边界规则用代码不用提示词；为什么 RRF 分数不能当可答性阈值；为什么模拟 CRM 要严格照接口契约实现。
