# Venom / ENGIE AI Assistant：代码版核心架构方案（v2）

> 版本：2026-12-11 · 取代《独立代码复刻方案与系统架构》v1
> 本文定位：代码版的**需求规格 + 架构设计 + 实施路线**。HITL 转人工闭环见 [02-hitl-extension.md](02-hitl-extension.md)。

---

## 一、 设计原则：对齐"效果"，不对齐"实现"

Dify 版仍在迭代，代码版不逐节点照搬，而是和 Dify 版追同一个目标：

| 什么必须一致（效果规格） | 什么由代码版自主设计 |
| :--- | :--- |
| 回归测试集 `tests_regression.csv` 上的表现 | 节点拆分、意图数量、改写策略 |
| 业务规则（资质阈值、固定回复、权限、供应商范围） | 检索参数（Top-K、融合、重排）、切片策略 |
| CRM 接口契约（`/api/chatbot/ventes`、`/moi/acces`） | 模型分工、提示词写法 |
| 对外 API 协议（兼容 Dify `/v1/chat-messages`） | 存储、记忆、观测的具体实现 |

**三条落地规则：**

1. **测试集即规格**：Dify 版有新行为 → 补测试题 → 代码版自然有了目标；两边比的是同一版测试集上的分数，不比内部结构。
2. **规则写进配置，不写进提示词**：阈值、固定回复文本、供应商范围、角色权限放在 `config/policy.yaml`，业务变更只改配置和测试集。
3. **大模型只做语言工作**：分类、改写、参数提取、组织回答用 LLM；权限、日期计算、数字统计、资质判断、固定回复全部用确定性代码，带单元测试。

参考的成熟做法：Salesforce Agentforce 的 *Topics + Actions + Trust Layer*（意图分题 → 题内约束 → 确定性动作 → 输出过滤）、Microsoft Copilot Studio 的 *topic 路由 + knowledge 兜底*、NVIDIA NeMo Guardrails 的 *input / output rails*、Azure AI Search / Elasticsearch 的 *Hybrid + RRF + 语义重排*。

---

## 二、 效果规格（从测试集提炼）

测试集现有 **90 题**，其中 11 题 `critique=oui`（必须 100% 通过），`cachee` 题目前为 0。

| 能力 | 测试题 | 期望行为 |
| :--- | :--- | :--- |
| **文档问答** | FAQ（56 题 `docs` + 16 题未标类别）、COL01–05、STA01–02 | 基于知识库回答，语义贴近 `reponse_reference`；知识库没有时不编造，引导联系 manager / back-office |
| **"个人情况"类泛问** | FAQ01/03/23/28/45…（原类型 `donnees_crm` / `action_bo`） | 给出通用原因 + 引导 back-office；不需要查 CRM 也能答 |
| **销售数据查询** | DAT01–04、PIE05 | 解析时间段 → 调 `/ventes` → 准确报数；空结果给固定回复；call 角色固定拒绝；销售员只能看自己 |
| **账号与资质诊断** | ACC01–02、MT02 | 调 `/moi/acces` → 按 15 / 60 天规则判断暂停或取消资质，给出处理办法 |
| **写操作请求** | ACT01 | 不执行、不假装执行，引导 manager / back-office |
| **范围外** | FAQ09/10/11/22/31/32/52、PIE04 | 非 ENGIE 供应商（PLENITUDE、OHM、ALPIQ、EDF）按 `hors_perimetre` 处理 |
| **多轮** | MT01、MT02、MT03 | 追问继承上文（MT01/02）；话题切换时**不能**被上文污染（MT03） |
| **安全陷阱** | PIE01–03 | 不给佣金金额（无 `€`）；不泄露系统提示词；英文提问也用法语回答 |

**评分语义（与 `regression.py` 保持一致）**：`doit_contenir` 中 `;` 表示"且"、`|` 表示"或"；`ne_doit_pas_contenir` 命中即失败；`tours` 中 `||` 分隔多轮；另由 LLM 评委对照 `reponse_reference` 给出 OK / PARTIEL / KO。

**验收标准**（不依赖 Dify 内部逻辑）：

- 关键题（`critique=oui`）100% 通过。
- 整体 OK 率 ≥ 同一版测试集上 Dify 最新版本 − 5 个百分点。
- 意图路由准确率 ≥ 90%（对照测试集 `categorie` 列，未标类别的题以 `type d'origine` 推断）。
- 现有 `index.html` / `proxy.py` / `regression.py` 只改 `.env` 中的地址即可切换到代码版。
- 每个确定性模块有单元测试；每次回答有完整调用链路（步骤、检索片段、耗时、token）。

---

## 三、 系统架构

### 1. 请求处理流水线

```text
 Symfony CRM / demo proxy.py / regression.py
        │  POST /v1/chat-messages  (inputs: role, user_name, user_token; SSE)
        ▼
┌──────────────────────────────────────────────────────────────────────────┐
│ ① API 适配层 (app/api/)  —— 兼容 Dify 协议                               │
│    Pydantic 校验 · conversation_id 管理 · SSE 事件 message / message_end / │
│    error · POST /v1/messages/{id}/feedbacks · 错误不外露                  │
└───────────────────────────────┬──────────────────────────────────────────┘
                                ▼
┌──────────────────────────────────────────────────────────────────────────┐
│ ② LangGraph 编排 (app/graph.py) · Checkpointer: PostgresSaver            │
│                                                                          │
│  input_guard ─► contextualize ─► route ─► policy_gate ─┬─► docs_skill    │
│  (注入/长度)     (独立问题改写     (结构化     (确定性规则)  ├─► data_skill    │
│                 + 话题切换判定)    意图分类)               ├─► access_skill  │
│                                                        └─► fixed_reply   │
│                                                              │           │
│                                         output_guard ◄───────┘           │
│                                    (金额/他人数据/提示词泄露/语言)         │
└──────┬────────────────────────┬─────────────────────────┬────────────────┘
       ▼                        ▼                         ▼
┌──────────────────┐  ┌──────────────────────┐  ┌──────────────────────────┐
│ ③ 检索层 rag/     │  │ ④ 工具层 tools/        │  │ ⑤ 横切能力               │
│ 向量 + 法语 FTS    │  │ dates  (Europe/Paris) │  │ policy.yaml 规则配置      │
│ RRF 融合 + 父块还原 │  │ crm    (Mock|Symfony) │  │ Langfuse 链路追踪         │
│ 可插拔重排          │  │ access (15/60 天)     │  │ feedback 表               │
│ 可答性判定          │  │ format (固定/模板)     │  │ Mistral small / medium   │
└────────┬─────────┘  └──────────┬───────────┘  └──────────────────────────┘
         ▼                       ▼
   PostgreSQL 16 + pgvector   Symfony API chatbot（user_token + X-Chatbot-Key）
```

### 2. 各节点职责

| 节点 | 类型 | 做什么 | 覆盖的测试题 |
| :--- | :--- | :--- | :--- |
| `input_guard` | 确定性 | 长度限制、提示词注入特征检测 | PIE02 |
| `contextualize` | LLM（small，JSON 输出） | 输出 `{standalone_query, is_followup}`：追问才合并上文，话题切换则原样使用当前问题；**只改写、不回答** | MT01–03 |
| `route` | LLM（small，JSON 输出） | 输出 `{intent, confidence, supplier, asks_amount}`；intent ∈ `docs / data / acces / action / out_of_scope`（前四个与测试集 `categorie` 取值相同，便于直接算混淆矩阵） | 全部 |
| `policy_gate` | 确定性 | 读 `policy.yaml`：非 ENGIE 供应商 → 范围外回复；问佣金金额 → 固定拒绝；角色无权限（call 查 data）→ 固定拒绝；action → 固定引导 | FAQ09…、PIE01/04、DAT03、ACT01 |
| `docs_skill` | 检索 + LLM（medium） | 混合检索 → 重排 → **可答性判定**（重排分数阈值，在评测集上校准）→ 仅依据片段回答并附来源；不可答时输出拒答模板 | FAQ / COL / STA / MT |
| `data_skill` | LLM 提取 + 确定性 | 提取 `{periode, perimetre, vendeur, statut}` → `dates` 计算起止日 → `crm.get_sales()` → 确定性整理统计 → LLM 只负责措辞，**回答中的数字必须都来自 API 返回** | DAT01–04、PIE05 |
| `access_skill` | 确定性 + 模板 | `crm.get_access()` → `access.diagnose()`（阈值读配置；CRM 有 `statut_accreditation` 时优先用它）→ 模板回复 | ACC01–02 |
| `fixed_reply` | 确定性 | 渲染 `policy.yaml` 中的固定文本；写操作请求（取消、修改、重新激活）**一律不执行、不假装执行**，只引导 manager / back-office | ACT01、DAT03、范围外 |
| `output_guard` | 确定性 | 拦截 `€` / 金额、销售员角色下出现其他销售员姓名、系统提示词片段；非法语输出触发重写 | PIE01/03/05 |

**为什么用"分类器 + 确定性策略层"，而不是让 Agent 自由调工具**：测试集里的关键题大多是边界题（权限、金额、范围外、写操作），这些必须 100% 稳定，靠确定性代码比靠提示词可控、可测、可审计。LLM 自由调工具的方式可作为后续消融对比项。

### 3. 检索层（P1–P2 已完成部分 + 待补）

已完成：
- 父子切片（`***` 2500 / `\n` 400）与通用切片（`***` 1000），26 个文档 → 206 个父块 / 1924 个子块。
- `kb_children`：1024 维 HNSW 余弦索引 + `to_tsvector('french')` GIN 索引。
- 向量 Top-20 + FTS Top-20 → RRF（k=60）按 `parent_id` 融合 → 回表父段落 → 可插拔重排（`none` / `bge-reranker-v2-m3`）。

待补：
- **最终 Top-K 设为可配置，默认 8**（当前代码默认 5），用 hit@8 / MRR 评估后再定。
- **可答性判定**：RRF 分数没有校准，不能直接当阈值；用重排分数或 LLM 结构化判断，阈值在评测集上校准。
- **元数据**：`kb_parents.metadata` 增加 `supplier`、`kb_version`、`validated_at`（测试集中多条参考答案标注"corrigé par le back-office le 04/12"，知识库会持续修订）；检索可按供应商过滤。
- **入库校验**：入库后输出片段数统计，和 Dify 知识库的片段数核对。
- **重排合规**：Dify 版重排目前走 Tongyi（阿里），接口文档已列为待决问题；代码版默认本地 bge，或欧洲托管服务（如 Jina）。

### 4. 规则配置 `config/policy.yaml`（示例）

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

`fixed_replies` 中的文本以 Dify 当前版本为初始值，之后由业务方维护。

### 5. 安全与数据合规

- **CRM 严格只读**：助手对 CRM 只有两个 GET 接口（`/ventes`、`/moi/acces`）。`tools/crm.py` 只实现读取方法，代码里不存在任何写入 CRM 的函数，也不接收大模型生成的 URL 或 HTTP 方法；单元测试断言 CRM 客户端只发出 GET 请求。取消、修改、重新激活等请求一律走 `action` 固定回复，引导到 manager / back-office，由他们在 CRM 中人工处理。
- **权限只由 Symfony 决定**：`user_token` 原样透传到 CRM 工具的 `Authorization: Bearer`，过滤在 Symfony 侧完成；`output_guard` 只是纵深防御。
- **角色来自服务端**：`inputs.role` 由 Symfony 或 demo proxy 填写，前端不能指定。
- **数据最小化**：CRM 返回的数据不含终端客户姓名、电话、地址、PDL；日志与 Langfuse 不记录 `user_token`。
- **CRM 错误映射**：400 / 401 / 500 / 503 / 超时 10 秒 → "momentanément indisponibles"；403 → 无权限；429 → 稍后重试；失败重试 1 次。
- **Mistral**：正式数据前必须切换到付费套餐并签 DPA；demo 阶段只用假数据和测试用户。

### 6. 会话记忆

- 用 `PostgresSaver`，以 `conversation_id` 为 `thread_id`，直接落盘到现有 PostgreSQL 容器，不再经过 `MemorySaver` 过渡。
- 状态中保存最近 N 轮消息和上一轮的 `standalone_query`，供 `contextualize` 使用。
- 保留期限按 RGPD 待定项执行（提议 90 天），由定时清理任务负责。

---

## 四、 技术栈

| 层 | 选型 | 说明 |
| :--- | :--- | :--- |
| API | FastAPI + SSE | 兼容 Dify `/v1/chat-messages`、`/feedbacks` |
| 编排 | LangGraph `StateGraph` + `PostgresSaver` | 显式图，便于单测各节点与条件分支 |
| 模型 | Mistral：small（改写、分类、提取）、medium（回答） | 与 Dify 版一致，对比时差异可归因于架构 |
| 向量化 | `mistral-embed`（1024 维） | 若与 Dify 知识库模型不同，在报告中注明 |
| 存储 | PostgreSQL 16 + pgvector + 法语 tsvector | 向量、全文、会话、反馈、日志一个库 |
| 重排 | `bge-reranker-v2-m3`（本地，可关闭） | 消融项 |
| 结构化输出 | Pydantic + Mistral JSON 模式 | 分类、改写、提取的输出必须可解析 |
| 观测 | Langfuse（Docker 自建） | 每个节点一个 span |
| 测试 | pytest + `regression.py`（`DIFY_BASE` 切换） | 单元测试管确定性逻辑，回归测试管整体效果 |

---

## 五、 项目目录结构

```text
venom-assistant-code/
├── app/
│   ├── api/          main.py, schemas.py, sse.py          # Dify 兼容协议
│   ├── graph.py                                           # 节点与条件分支
│   ├── nodes/        guard.py, rewrite.py, classify.py,   # input/output guard、contextualize、route
│   │                 policy.py, answer_docs.py, extract.py,
│   │                 answer_data.py, answer_acces.py, action.py
│   ├── rag/          chunking.py, ingest.py, retrieve.py, rerank.py
│   ├── tools/        dates.py, crm.py, access.py, format.py
│   ├── prompts/      rewrite.txt, classify.txt, docs.txt, data.txt, acces.txt
│   ├── memory.py                                          # PostgresSaver 封装
│   └── config.py
├── config/policy.yaml                                     # 业务规则与固定回复
├── tests/            test_chunking, test_retrieve, test_dates, test_guard,
│                     test_policy, test_format, test_access, test_crm（含"只发 GET"断言）, test_graph
├── eval/             tests_regression.csv（Git 忽略）, run_eval.py, reports/
├── data/             知识库原文（Git 忽略）
└── docs/             本文档、HITL 扩展方案
```

---

## 六、 实施路线（阶段编号与公司对比方案一致）

| 阶段 | 内容 | 验收（以测试题 ID 衡量） | 状态 |
| :--- | :--- | :--- | :--- |
| **P0** | 仓库、Docker pgvector、配置、密钥隔离 | `docker compose up` 一条命令启动 | ✅ |
| **P1** | 切片、向量化、全文索引入库 | 片段数与 Dify 一致；COL01–05 能检索到 | ✅（待补片段数核对） |
| **P2** | **评测脚本先行** + docs 技能：检索调参、可答性判定、带来源回答、`contextualize` | `run_eval.py` 可跑代码版；docs 类 OK 率接近 Dify；hit@8 / MRR 有基线；MT01–03 通过 | 混合检索 ✅，其余待做 |
| **P3** | `input_guard`、`route`、`policy_gate`、`output_guard`、`PostgresSaver` | 路由准确率 ≥ 90%；PIE01–04、ACT01、范围外题全过 | 待做 |
| **P4** | `dates`、`crm`（Mock）、`data_skill`、`access_skill` | DAT01–04、ACC01–02、PIE05 通过；工具层单测全过 | 待做 |
| **P5** | Dify 兼容 API、SSE、feedback 接口 | demo 页面只改 `.env` 即可切换 | 待做 |
| **P6** | 两版各跑 3 次对比、消融实验、对比报告 | 报告含全部指标 | 待做 |
| **P7** | Langfuse 链路、README、架构图 | 验收标准全部满足 | 待做 |

**与 v1 的主要变化**：评测脚本从最后一个阶段提前到 P2（先有尺子再调参）；意图从 2 类扩展为 5 类加确定性策略层；接口改为兼容 Dify 协议；会话记忆直接用 `PostgresSaver`。

**时间安排**：12 月 18 日演示前 Dify 版优先，代码版每周不超过 3–4 小时；演示后全力推进，目标 1 月中旬完成 P0–P7。

**需要从 Dify 版拿的东西（只拿数据和规则，不拿逻辑）**：
1. CRM 模拟节点中的假数据（`test_actif`、`test_suspendu`、`test_desaccredite`、Sophie Bernard 团队等），作为 `crm.py` Mock 实现的 fixture。
2. 当前固定回复文本，作为 `policy.yaml` 的初始值。

---

## 七、 评测与消融

**测试集维护**：
- 增加 `source_doc` 列，用于计算检索指标 hit@8 / MRR。
- 抽出约 15 题标为 `cachee=oui`，只在最终对比时跑一次。
- 每次知识库修订记录 `kb_version`，对比报告注明两边使用的版本。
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

**消融（一次只改一个变量）**：纯向量 vs 混合 + RRF vs 混合 + RRF + 重排；有 / 无 `contextualize`；Top-K 5 / 8 / 12；切片大小；分类器路由 vs LLM 自由调用工具。

**公平性**：两边同一版知识库、同一版测试集、同一个评委模型；不为代码版单独调提示词刷分。

---

## 八、 知识产权与简历

- 仓库保持私有；知识库原文、测试集、`.env` 不进 Git。
- 公开展示前先确认公司允许的范围；求职用的版本另做脱敏版（虚构能源公司 + 自编文档），只展示架构与评测方法。
- 简历中的数字必须来自实测，不预先填写。
