# D9 小样本的复核入口

D5、F2 与 F4 使用隔离 PostgreSQL 和合成供应商世界。模型线路选 DeepSeek Flash，默认关闭付费 rubric，使用 `human` 配置。完整日志、对话、账本和账户查询响应留在本机缓存。真实乐天快照只供离线回放。

## 复核基线与两版实验

1. D5 从冻结的反思和验证子集各取 12 题，共 24 道，11 个类别。运行入口为 `uv run python scripts/dev.py eval-v3 --live --no-judge --split all --repeat 1`，附逐题的 `--case-id` 和当时的账本剩余额度。固定题号在本机 `.cache/phase2/d5-small-case-ids.json`。原始输出目录为 `.cache/eval-v3/20261128T023011Z-2ffe72/`。
2. 第一版通过 `eval.evolve.round.first_round` 生成候选和审核页。复测使用 `eval-v3 --split reflection --candidate-skills <候选目录>` 及 D5 同一批反思题。运行引用在 `.cache/phase2/f2-small/`，原始反思记录留在各次运行的 `transcripts/`。
3. 第二版通过 `eval.evolve.guarded.evaluate_candidate` 生成候选。复测使用 `eval-v3 --split validation --candidate-skills <候选目录>`，沿用 D5 固定验证子集。结果引用在 `.cache/phase2/f4-small/`，候选审核页与配对结果保存在候选目录。两版当时的被测代码与内置 Skill 均与 `4a432d0` 一致。
4. 两次终点仅使用同一批六道留出题。按固定盐值 `D9-20261128` 和题号的 SHA-256 排序，按不同类别各取第一条。冻结分区的题目内容未传给反思器，本页保留抽样方法和汇总入口。

本机软项使用 `eval.commerce.soft_replay` 和 C5 固定模型版本。命令输入为已保存的 `trials.jsonl`，采用 C4 冻结的 `eval/commerce/parameters-rakuten-v1.json`，输出新的 `trials-with-soft.jsonl`。缺少可核对推荐证据的试验保留原硬分。

以上命令可从保存结果复核。重新发起模型批次前，先核对阶段账本和原有预算约束。[基线报告](../evidence/small-baseline-v1.md) · [两版对照](../evidence/evolution-comparison-small-v1.md)

## 独立评测

从仓库根目录执行。下面四条命令不调用付费模型，后两条依赖本机私有回执。

```sh
uv run python scripts/dev.py eval-business --audit
uv run python scripts/dev.py eval-business --sample --audit
uv run python scripts/dev.py eval-business --pilot --report p326-live
uv run python scripts/dev.py eval-business --sample --report p328-sample
```

- 审计比对冻结指纹、旧题、数量、硬约束和可静态判断的供给。供给检查数按断言计，同一题可能有多项，也可能不满足静态分析的前提。通过这一步不能推断任务可完成。
- `--pilot` 独立六题，首批 v3.2 在开发中执行，保留原判。福冈补点条件卡的三次排障独立执行。正式 `--sample` 用 v3.3，依冻结清单顺序在每组取 SHA-256(`business305-v1:` + 题号) 最小者，共十题。去掉样本开关表示全部 305 题，两版各三次要 1,830 次任务。
- 需要付费时将 `--report` 改为 `--live` 并用全新的运行名。核对 D1 的模型、剩余阶段预算、当日额度和本机测试库。代码与题库需已提交。仅使用 DeepSeek Flash、Claude Agent SDK 和本机隔离库，关闭付费判分和外部旅行服务。运行前串行加锁，每次任务后核对账本，阶段保护线前预留 3.50 元。中断后同一版用 `--resume` 继续，试次缺口、配置变化或未归属费用拒绝拼接。
- 固定 `human` 档，沿用产品采样方式，未强制被测模型 temperature=0。自动规划每个 run 最多 256 次工具调用、272 次上游尝试，未另限 SDK 回合，运行超时 900 秒。对照只替换 `docs/phase2/evolution/p2v2/{facts-only,b2}`，后者增加地点不足和场馆重复两项修复提示。该历史候选未发布，两组都不能直接代指当前线上产品。
- 回看以本机清单、逐次记录、模型 HTTP 200 完整响应和账本增量核对。请求总数可包含辅助请求。任务前台等待是各轮耗时之和，全程还包括脚本等待和后台收尾。首个展示或结束事件不能当作首 token。原始对话、密钥、完整轨迹与账本不入库。
- `delivery_gaps` 只给失败试次做互斥诊断。依次检查基础设施、需求字段、住宿交付、缺少必需草稿、草稿约束，最后为其余问题。按优先级记一项，不能将其解释为已证明的根因。`failed_hard_checks` 保留所有失败项，可能重叠。

**追加交互的复核**　始终保留全部试次。`first_pass` 要求成功且没有追加尾轮或重放，仍允许题内安排的卡片。以下命令只读本地记录，不改原分。

```sh
uv run python - <<'PY'
from pathlib import Path
from eval.core.report import reliability
from eval.v3.business_report import ARMS, load_rows, report

path = Path(".cache/p328-sample")
report(path, False, sample=True)
rows = load_rows(path)
for arm in ARMS:
    subset = [
        dict(case_id=r["case_id"], repeat=r["repeat"],
             status="passed" if r["first_pass"] else "failed")
        for r in rows if r["arm"] == arm
    ]
    rates = reliability(subset, 3)
    print(arm, rates["pass_at_k"], rates["pass_power_k"])
    for r in rows:
        if r["arm"] == arm and r["success"] and not r["first_pass"]:
            print(r["case_id"], r["trial"], r["conditional_reply_predicates"])
PY
```

进一步核对时按题号和试次连接检查项。亲子游对照 `wish_0` 与 `must_visit`。京都人数按每次 `hotel_presentations` 的首项读取 `stay.adults`。记忆题对照本机 `transcript_path` 末尾的服务端摘要 `request.pace` 与 `active_memory`。节奏可能取自会话默认，不能单凭这个字段断定是哪个写入动作引发了问题。

## 局部改程执行策略

默认离线。用原有开发环境与独立测试库，先核对冻结搜索产物、合成反例及真实事务，再看模型抽查。以下操作不调用模型。

```sh
uv run python scripts/dev.py test --path tests/unit/eval/test_edit_program.py --path tests/unit/domain/test_edit_recovery.py --path tests/integration/plans/test_edit_seed.py --path tests/integration/plans/test_edit_recovery.py
uv run python -m scripts.live.edit_program
```

[候选记录](../evolution/edit-program/v3.json)中 generations 是静态路网搜索，correction 是加入变化反例后的搜索，rejected 保留变体、损失样本和代价。支持编号为相应开发批次的零基位置。实验用每组相同的旅客脚本、初稿语义和工具，不复用旧草稿标识。[第一版](../evolution/edit-program/v1.json)为历史归档，早于两端共享授权预检。开发种子 0 与 6000，最新的独立复核种子 7000 与 8000。冻结单测直接重新生成 v3 并逐项比对。

付费运行需要有效的 D1 授权、预算和未见任务。当前抽查已登记，勿重复付费刷样本。运行器只有明确传入 `--live` 才连接 DeepSeek，输出目录在本机 `.cache`，保留该次控制台 TRACE 到本机私有日志。复核已有批次用 `uv run python -m scripts.live.edit_program_report 运行目录 控制台日志`。它只读 SDK 元数据、模型完成回执、工具恢复事件与本机共享账本。不能以模型自述、人工修正或不完整分组替代真实交付。原始日志和用户话语不提交。

P-332 的第 33 次触发请求版本异常。常规审计必须拒绝该批次。复核停机需在上面的报告命令后加 `--incident`。仅接受预注册顺序、首组完整、第二组中断，且最后一次有成功更新条件后暂存返回 `revision_stale`、版本改变、原稿保留、订单不变和失败记录的情况。只汇总完整首组，费用、逐次回执和中断原因覆盖全部已执行试次。公开的[脱敏记录](../evidence/edit-program.json)支持离线核算，原始对话与账本仅在本机核验。已跑协议为 edit-prefix-v2，后续 v3 收紧换点否认表达，旧分数不重算。

## P-335 历史系统对照

历史基点由 [D5 小样本](../evidence/small-baseline-v1.md) 锚定，使用最早一轮候选产生前的业务逻辑。新端以 e0bee5e 加一份冻结的局改恢复程序运行，不把曾被拒绝的实验策略重新打开。未用此前 10 题数据拼接本轮分数。

### 如何重建

在本次评测代码所在的干净工作区、空的对应缓存目录中执行。以下命令只创建两个分离的工作树和适配文件，不请求模型。需要本仓库完整历史及现有 Python 环境。

```sh
git worktree add --detach .cache/p335-early 4a432d091c9749b69bf3595a4f71c99342f896a2
git worktree add --detach .cache/p335-current e0bee5e50de448dafcfd48a8689e7c8307f37508
python -m scripts.live.historical_snapshot
```

[重建脚本](../../../scripts/live/historical_snapshot.py)列出覆盖文件。旧系统原样保留提示与内置技能，使用 e9c271c 的模拟数据接口、地点与计划类型、工具故障记录、时间和运行适配。用 e0bee5e 的计费传输、数据、取证及评测器，接通冻结天气日历，跳过旧版缺失的酒店展示软分与反馈回放。新版评分等级仅供评测侧读取。两边都保留产品自身的校验器，使用相同硬条件评分。报告中的树摘要覆盖 backend、eval、scripts、data 下的非字节码文件。快照依赖本轮三个文件的确切内容，将来复现应从本轮提交检出。

两边共用 human 档和现有 SDK。旧端配置每轮最多 24 次模型 HTTP 尝试、4 次校验、单次输出 8192 token。现版规划允许 272 次 HTTP 尝试、自动评测 256 次工具调用，沿用原生输出长度，取消固定校验次数。输出上限和输入上下文不同。运行限制、基础工程和校验差异均计入版本差异。

### 执行与核验

[调度器](../../../scripts/live/historical_pair.py)只在本机隔离 PostgreSQL 的 57438 端口、DeepSeek Flash、既有共享账本、有效日限和零旅游供应商额度下运行。进入项目环境并按现有授权配置模型与数据库，勿把凭据写到命令、版本库或报告。首次启动、故障核验后的续跑和离线复算分别如下。只在仍有本批授权时使用前两行，按实际状态二选一。日志文件按用户私有权限保存。

```sh
python -u -m scripts.live.historical_pair --live >> .cache/p335-live.log 2>&1
python -u -m scripts.live.historical_pair --resume >> .cache/p335-live.log 2>&1
python -m scripts.live.historical_report > .cache/p335-proof.json
```

每次任务进独立进程和临时数据库。清单先于首个付费请求登记。续跑只追加排定的下一次，若账本存在未归属费用、工作树变化、连续设施异常或顺序不符即停。模型请求数包含辅助调用及重试，主对话的完整响应单独统计。计费按共享账本预占与结算口径。等待取每轮请求到结束的前台时间，分位数使用最近秩。原始日志、清单、对话、追踪与账本仅留本地。

### 第 93 次判分中断

旧端没有地点兴趣引用列表。最初的评测代码在局改命中“其他项目是否保持”时读取该字段抛出异常。出错任务的临时库已释放，原回执能证明请求和异常，无法证明是否达成目标。[中断核验](../../../scripts/live/historical_incident.py)只接受登记哈希、前 92 次内容哈希、原始异常回执、原有费用边界全部吻合的这一个缺口。不得给其他试次套用。

[旧端评分适配](../../../scripts/live/historical_snapshot.py)仅在旧结构缺失字段时读取空元组，与新版字段默认值一致。已执行批次从第 94 次起应用，首个快照摘要与补丁后摘要都保留。新重建脚本从开始就应用兼容读取。作独立复现实验需另用干净环境，不追加到本批数据。

判分缺失的重复记为 null。全部 36 题的每项计数下界、上界分别把未知作为未通过、通过计算，数值相同表示无需推断就能确定此项结果。完整配对统计、分类、耗时按两端均有三次判分的旅程报告。费用、主模型回执与触发统计按全部已执行试次报告。

## P-340 会话复核

在保留三组专用工作树、模型调用元数据、私有执行日志和共享账本的实验机器上执行。以下均为只读操作，不调用供应商。

```sh
python -m scripts.live.triangle_report --reliability > .cache/p339-verify.json
python -m scripts.live.session_report > .cache/p340-verify.json
```

第一条沿用 P-339 的登记与严格标准。第二条先逐批对齐 P-337、P-338、P-339 的版本、试次、模型回执、已结算费用和公开报告，再核对动作日志与同一工作进程的模型请求，生成会话统计。旧报告必须一致。未保留原始日志的设备可查看[汇总](../final-results.md)，不能从公开统计恢复个人对话。回归测试使用合成输入，无需外部 API 或原始日志。

后续批次在首次执行前冻结 session-v1、两组相同的版本、候选摘要、旅程与顺序、预算和截止时间。按[会话口径](../design.md#p-340-会话级筛选口径-session-v1)检查。先保留独立复验，再考虑搜索。禁止把事后旁列结果拿来重新选择老批次。

## P-340 与 P-341 同行消融复核

在原始实验机、对应冻结代码和私有原始目录同时可用时，执行 `python -m scripts.live.session_pilot --report`。P-340 需 `ff5030e` 与 `.cache/p340-paired`，P-341 需 `fa433fa` 与 `.cache/p341-paired`，各自使用对应的同名前缀 live 日志。该命令只读，要求代码摘要及提交一致。不要在更新的开发提交上重建旧清单。两份结果各复算两次，比较文件内容一致后才封存。脱敏结果见[首轮](../evidence/monthly/party-pilot.json)与[修复后](../evidence/monthly/party-recheck.json)。

诊断尾延迟时，用试次的 trace_id 匹配同臂的 travel.run，按起始时间排序核对话轮数量。按 travel.run_id 汇总前台 gen_ai.chat 和工具跨度，再对齐进程日志的 tool_end 及错误标签。P-341 开启组第一旅程第 1 次第 5 轮有 12 次模型请求，三次暂存和一次校验均为 evidence_missing。第 2 次第 5 轮有 8 次模型请求，三次暂存依次为成功、校验拒绝、成功。原始参数、身份、对话和账本不进仓库。
