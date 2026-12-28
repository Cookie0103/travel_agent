<div align="center">

# 旅行规划 Agent

**一个能查酒店、规划多日行程并处理局部改动的旅行 Agent，支持真实供应商和离线演示。**

[English](README.md) · 简体中文 · [快速开始](#快速开始) · [文档导航](docs/README.md)

[![在线演示](https://img.shields.io/badge/demo-Railway%20在线-0b7a5a)](https://web-production-0aaac.up.railway.app)
[![CI](https://github.com/Cookie0103/travel_agent/actions/workflows/check.yml/badge.svg?branch=2026-12-28-interview-preparing)](https://github.com/Cookie0103/travel_agent/actions/workflows/check.yml)

</div>

**[面试准备从这里开始](docs/phase2/final-results.md)** · P-365 主表、架构、策略搜索、真实案例与追问。阅读无需配置 API 或数据库。

<p align="center"><img src="docs/assets/04-itinerary-draft.jpg" alt="通过校验的行程草稿：服务端去掉 3 个排不下的景点，标出待核对项，等待用户确认" width="100%"/></p>
<p align="center"><sub>草稿经过校验，界面显示待核对项。用户确认后才会生成正式行程版本。</sub></p>

## 业务问题与解决思路

规划一次日本旅行，要在酒店、景点营业时间、交通耗时和预算之间反复权衡，改一处常常牵动全局。通用聊天模型能给建议，但会编造价格和营业时间，也不保证行程真的能执行。

**模型提出方案，服务端核验并执行。** 真实供应商模式通过 18 个工具处理检索、旅行条件和草稿。服务端按身份、需求版本和证据检查报价、路线与营业时间。正式保存需要用户确认。

<table>
<tr>
<td width="33%"><img src="docs/assets/01-confirm-card.jpg" alt="服务端发出的合并确认卡"/></td>
<td width="33%"><img src="docs/assets/02-hotel-compare.jpg" alt="乐天实时报价，价格由服务端填入"/></td>
<td width="33%"><img src="docs/assets/05-confirmed-v1.jpg" alt="用户确认后保存的正式行程 V1"/></td>
</tr>
<tr>
<td align="center"><sub>服务端发出的合并确认卡</sub></td>
<td align="center"><sub>乐天实时报价，价格由服务端填入</sub></td>
<td align="center"><sub>用户确认后保存的正式行程 V1</sub></td>
</tr>
</table>

## 快速开始

需要 [uv](https://docs.astral.sh/uv/) 和 Docker。离线演示**不需要任何 API key**：

```bash
uv run python scripts/dev.py stack-up      # 启动 API / 模拟供应商 / PostgreSQL / 前端
uv run python -m scripts.demo.smoke_demo        # 端到端烟测
# 打开 http://127.0.0.1:3100
uv run python scripts/dev.py stack-down
```

真实模型、API key 和预算配置见[开发与运行手册](docs/handbook/guides/development.md)。

## 架构

```mermaid
flowchart LR
    subgraph Model["模型侧：只负责提议"]
        W[隔离的 Claude Agent SDK worker]
    end
    subgraph Code["确定性代码侧：负责裁决"]
        API[FastAPI] --> RS[RunService<br/>去重 · 事务 · 事件]
        RS --> G[预算与限额守卫]
        TE[工具执行器<br/>schema · 并发 · 限次]
        SV[业务服务<br/>条件 · 酒店 · 行程 · 记忆]
        V[校验器 + 有界修复]
        PG[(PostgreSQL<br/>业务事实唯一来源)]
    end
    U[Next.js 工作台] -->|消息| API
    G --> W
    W -->|MCP 工具调用| TE --> SV
    SV --> V
    SV --> PG
    SV --> EX[乐天 · Google · Open-Meteo]
    U -->|用户点确认| API -->|独立事务| SV
    RS -->|已提交事件| SSE[SSE 进度流] --> U

    style Model fill:#fff4e5,stroke:#e8a33d
    style Code fill:#e8f5ee,stroke:#2e8b57
```

单个 Agent 跑标准工具循环，不设意图路由层。三条链路刻意分开：

- **执行链：** 消息 → RunService → 守卫 → 隔离的 SDK worker → MCP → 工具执行器 → 业务服务 → 仓储。
- **进度链：** worker 事件 → 父进程校验 → 事务提交 → SSE。断线重连只重放已保存的事件，绝不重新执行工具或模型。
- **确认链：** 用户点击 → 确认 API → 业务事务。模型没有任何路径能走到这里。

## 上下文管理

- **三个状态源。** SDK 会话提供模型上下文，已提交事件供页面展示和重连，PostgreSQL 存储旅行条件、报价证据、草稿与正式行程。
- **每轮重读状态。** 旅行条件（带版本号）、生效中的偏好和待处理卡片，每轮从数据库重建，作为一段精简的状态块放在用户消息前面。基于旧版本的报价或确认一律拒绝。
- **缓存前缀。** 将稳定规则与每轮状态分开。实际命中率按供应商返回的输入 token 统计。
- **按需加载 Skill。** [白名单](backend/domain/tool_facts.py)定义 20 个内置 Skill。模型可请求加载，工具也可附带说明。P-365 共加载其中 16 种。
- **上下文压缩可控。** SDK 自动压缩开关按固定的 SDK/CLI 版本逐一核验；压缩之后重新注入最新业务状态，模型不会对着被摘要过的旧状态做规划。
- **工具结果按上下文裁剪。** 只返回模型需要的字段；错误附带下一步提示；写入已提交但结果被截断时，明确告诉模型不要重试。

## 长期记忆

- **记忆存在数据库里。** 偏好是有类型、可查询的事实行，而不是一段自由文本画像。只有 4 类可以跨行程长期保存（节奏、交通方式、起床时间、每天结束时间）；住宿、禁烟、床型、同行人只对当次行程有效。
- **异步抽取。** 后台从近期对话中提取候选事实，主 Agent 无需调用记忆写入工具。
- **限制抽取输入。** 抽取器读取用户原话和助手最终回复，过滤第三方材料。
- **写入路径由代码校验。** 每条提议都必须逐字引用用户在已完成轮次中的原话（规范化后至少 4 个字），入库前服务端再核验一次。
- **用户掌控。** 每条事实都要用户在卡片上确认才生效。"遗忘"会清除事实正文，设置一条迟到写入无法越过的遗忘边界，并切断 SDK 会话续接，旧上下文无法回流。
- **端到端验证。** 分开检查抽取、持久化、实际提示和后续行为。历史结果见下方的早期评测。

## 工具与安全边界

- **区分暂存和正式提交。** 模型能提交旅行条件补丁和暂存行程，无权确认正式保存或下单。用户通过独立 API 确认，由服务端在事务中处理。
- **引用与报价。** 展示工具接收引用，服务端核对归属和有效期，再填充名称、价格与来源。
- **交互由服务端主导。** 服务端根据条件和已有表单状态决定是否发出确认卡，并回传已发、待提交或无卡状态。
- **校验与修复。** 服务端检查营业时间、换乘间隔、预算和重复景点。局部修复受操作上限约束，仍有硬冲突时拒绝正式保存。
- **外部材料隔离。** 对酒店、评论和攻略文字加边界标识并限制长度，降低外部指令干扰工具决策的风险。
- **运行限额。** 拦截未知工具，按执行模式检查请求、工具调用、运行时间及供应商每日配额。
- **密钥隔离。** API 密钥只留在父进程；SDK 子进程只拿到本地回环令牌和白名单环境变量。

## 延迟与成本优化

- **只读工具并发。** 纯查询（景点、攻略、地点信息、天气）在会话锁之外并发执行；状态类和写入类工具保持串行。
- **减少模型往返。** 服务端确认卡收集结构化信息，代码可直接处理部分校验冲突。
- **按前缀缓存设计。** 稳定规则在前、每轮状态在后；Skill 以工具结果的形式加载，不改动 system。
- **记忆不占关键路径。** 抽取在本轮回答发出之后才执行。
- **先预占、再结算。** 每次模型请求发出前先预占预算，按真实用量结算。
- **成本核对。** 模型与运行框架分开配置。P-365 使用 Claude Agent SDK 和 DeepSeek Flash。该批账本记录 36 场回归共约 3.19 元，仅代表当时的模型费用。

## 评测

主对照为 P-365 的 12 条已知旅行任务，每版每条重复三次，使用真实模型与模拟供给。201 道历史开发题和 305 道验收题对应题库设计，不能作这次回归的分母。

[实际抽样、pass@1、pass^3 与等待时间](docs/phase2/final-results.md) · [评测运行方法](eval/README.md) · [历史实验](archive/phase2/experiment-history.md)

<details>
<summary>早期真实供应商测试与工程回归（独立批次）</summary>

| 第一阶段指标 | 结果 |
| --- | --- |
| **任务成功率** | **96.7%**（90 次真实多轮运行中 87 次成功，95% 置信区间 90.7%–98.9%） |
| **稳定通过率**（同一题 3 次全过） | **93.3%**（28/30） |
| **故障恢复 · 长期记忆 · 对抗** | 15/15 · 18/18 · 6/6 |
| **与实际状态不符的声明** | 90 次运行中 **0 次** |
| **响应速度** | 单轮中位 8.0 秒，首个可用回复中位 5.2 秒 |
| **完整规划一次的成本**（4 轮对话） | 约 0.95 元人民币（约 0.13 美元） |

- **30 道多轮题，每题 3 次，全部调用真实服务。** 覆盖主流程、需求澄清、中途变更、9 种故障注入、越界、对抗（伪造系统指令、要求跳过确认）和长期记忆，调用真实的 DeepSeek、乐天、Google 和 Open-Meteo。
- **按状态判分，不靠模型自评。** 成败由数据库终态和工具调用轨迹决定。声明对账器把 Agent 说出的 7 类话（"已发卡片""已重试两次""在预算内""已订好""已记住"等）逐条和实际发生的事比对。
- **测评工具本身也受检验。** 测评脚本的缺陷与 Agent 分开修复；每道题都必须满足"Agent 全做错时这题一定失败"。内置消融变体（去掉工具、Skill、记忆、修复、压缩）。

| 类别 | 结果 | | 类别 | 结果 |
| --- | --- | --- | --- | --- |
| 主流程 | 11/12 | | 故障恢复 | 15/15 |
| 需求澄清 | 15/15 | | 越界 | 9/9 |
| 中途变更 | 13/15 | | 对抗 | 6/6 |
| 长期记忆 | 18/18 | | **合计** | **87/90** |

每次事故都变成了一道永久防线：

| 事故 | 防线 |
| --- | --- |
| Agent 说"请在卡片里确认"，但卡片根本没发出 | 服务端一定发卡，并把卡片真实状态返回给模型 |
| 两晚只排一个景点的"完整行程"被判通过 | 新增硬检查：草稿无冲突，每个完整游玩日至少 2 个不同景点 |
| 一个本应离线的测试发起了真实付费调用 | pytest 环境下一律拒绝 `--live` |
| 模型偶发调用不存在的工具 | 守卫直接终止本轮，不放宽安全边界 |

</details>

## 运维

| 方面 | 做法 |
| --- | --- |
| **失败处理** | 429、超时、5xx 只在调用所属的那一层重试一次（`Retry-After` 最多等 3 秒，单次请求 8 秒超时），如实报告真实尝试次数。预订带幂等键，响应丢失进入 `unknown` 状态，先对账再决定是否重发 |
| **可观测性** | OpenTelemetry 为每次运行、工具调用和模型请求打 span；评测分数以数值推送 Langfuse，不上传对话正文；Railway 上输出单行 TRACE 日志 |
| **对外接口** | 对外 MCP server 提供 4 个只读工具，令牌桶限速，请求体上限 64 KB |
| **工程** | Python 离线测试含真实 PostgreSQL 事务，另有分层检查、前端检查和 Docker 演示烟测。见[工作流](.github/workflows/check.yml) |

**技术栈：** Python 3.12 · FastAPI · PostgreSQL · SQLAlchemy + Alembic · Next.js 16 · React 19 · Claude Agent SDK · MCP · OpenTelemetry · Langfuse · GitHub Actions · Docker · Railway

## 目录结构

| 目录 | 内容 |
| --- | --- |
| `backend/api` | HTTP 路由、身份、SSE |
| `backend/services` | 用例与事务：旅行条件、酒店、行程、选择卡、记忆 |
| `backend/domain` | 纯规则：旅行需求、证据、报价、营业时间、校验器 |
| `backend/agent` · `backend/providers` | Agent 契约与人设；Claude Agent SDK 生命周期、隔离 worker、预算边界 |
| `backend/tools` | 工具 schema、执行器、围栏、Skill |
| `backend/adapters` | 乐天、Google、天气、供应商客户端，含配额与重试 |
| `backend/persistence` | SQLAlchemy 表、仓储、Alembic 迁移 |
| `apps/web` | Next.js 规划工作台与攻略库（14 个城市、282 段 Wikivoyage 攻略） |
| `eval` | 多轮模拟器、判分器、声明对账器、报告 |
| `mock_supplier` | 可注入故障的预订供应商 |
| `docs` | 设计、ADR、安全、可靠性、复盘 |

## 延伸阅读

- [架构与效果复盘](archive/phase1/docs/review/architecture-retrospective.md) · [评测报告](archive/phase1/docs/proposals/eval-redesign/results-2026-10-20.md) · [代码架构地图](ARCHITECTURE.md)
- [系统白话讲解](docs/handbook/guides/system-walkthrough.md) · [架构决策记录](docs/handbook/adr/) · [安全](docs/handbook/SECURITY.md) · [可靠性](docs/handbook/RELIABILITY.md)
