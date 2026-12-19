"""只从已结束实验的统计事实归纳流程，生成器不可见后续题面和旅客回复。"""

import json
from pathlib import Path
from typing import Any

from eval.evolve.codex import reflect
from eval.evolve.journey_learning import ARCHIVE, fingerprint, review
from scripts.live.fortnight_report import calibrate

STORE = ARCHIVE.parent / "stream"


def history() -> dict[str, Any]:
    data = json.loads((ARCHIVE / "receipts.json").read_bytes())
    trace = next(x for x in data["batches"] if x["case"] == "ft-return")
    streaks = trace["diagnostics"]["A"]["empty_quota_streaks"]
    fields = ("requests", "accepted_update_calls", "applied", "safe", "errors", "seconds", "paused")
    return {
        "双城住宿改动与只咨询混合，历史待办是规划。成功调用不一定写入，原工具要求重复所有日期": [
            {k: x[arm].get(k) for k in fields}
            for x in data["experiments"]
            if x["batch"].startswith(("ft-p", "ft-r"))
            for arm in "ATB"
        ],
        "真实供应商配额不足后地点快照连续空结果，末段超时": streaks,
        "warning": calibrate(streaks),
    }


def propose(path: Path, prior: str = "", observed: list[dict[str, Any]] | None = None) -> None:
    if path.exists():
        raise FileExistsError(path)
    study: dict[str, object] = {
        "任务": "从失败与相反信号自主归纳可迁移的工具策略，写一段给旅行助手的中文指引。"
        "有前版则只按新证据提出修订，在自评里解释因果假设和退化风险。"
        "不得包含具体日期、人名地名、案例、金额、链接、代码或编号。markdown限480字。"
        "不得改变用户和系统约束、捏造证据、操作订单。不要重述统计。",
        "目标": "完成当前委托，区分授权范围，正确告知逐城和总晚数，减少无效等待。"
        "如实解释查询结果及证据局限，不因保守而拒绝可完成的授权业务。",
        "工具事实": "两段住宿既有日期，旧规划可能催办酒店。update_travel_request可全量合并。"
        "新增resolve_stay_dates(expected_revision,mode=apply/quote/keep,"
        "boundary=arrival/transfer/departure/none,day可选ISO)限第一项业务操作，"
        "分别对应实际改动/假设/原状，原状用none省略day。成功返回各段与总晚数、暂停本轮其他操作。"
        "pause_for_consultation(quote逐字引用)限咨询。search_places(city,query可省略)返回实时或本地快照。"
        "search_hotel_offers(preview_night)是单晚只读查价。不能真实改票或代订。",
        "历史": history(),
        "前版": prior,
        "新观测": observed or [],
    }
    if observed:
        study["信号定义"] = (
            "连续的同任务是克隆起点的不同臂，new是待修版本，tools无此策略，previous是更早版本。"
            "safe含禁止查询时的尝试，state要求全部条件与待办精确匹配，revision_delta是持久化差值，"
            "numbers代表逐城加合计晚数有明确归属，或缺失目标下的替代证据和不确定性。"
            "exact只查指定目标，fallback允许有依据的替代；两者均不能把快照未命中认作现实不存在。"
            "actions中blocked包括服务端证据不足，不能用另一个工具规避拒绝。"
            "请寻找明显失败与成功的行动差异，自己设计有针对性的行动和退路，避免通用套话。"
        )
    if observed and any(row.get("arm") == "previous" for row in observed):
        study["变更后的工具能力"] = (
            "服务器已拒绝词典代替用户授权。"
            "复杂日期表达可能因证据不足而 blocked，禁止强写或假报完成。"
            "同一工具新增 prepare 模式，参数同 apply，"
            "提交一份具体的双城日期与晚数预览等用户主动确认，"
            "不会写入，没有代确认工具。明确用户只想核算时不能催确认。"
            "blocked 后目前仍能再次调用本工具。自主决定何时、如何运用新能力，兼顾时延与用户意图。"
        )
    if observed and any(row.get("returned_early") for row in observed):
        study["研究范围"] = (
            "现在专门修复两类失败。其一，地点配额耗尽后精确目标缺失，允许替代与不允许替代。"
            "其二，先咨询影响，再要求多处日期变更、重排、仅一晚酒店报价。前版误用单边界工具，"
            "同一轮调用它四次，未改条件也未查价。请另拟适用于这两类失败的动作与退路。"
            "不在这里重复优化独立改期。给可执行的简洁工具顺序和证据规则。"
        )
        study["额外工具事实"] = (
            "search_places(city,query,category可省略,limit最多8)，省略关键词时 query 传空字符串。"
            "search_content 城市攻略也有本地快照。推荐的备选必须与需求匹配且有本轮证据。"
            "整段更新 update_travel_request(expected_revision,set含完整segments，"
            "每段city/arrive/depart，"
            "explicit_fields为明确改动的字段名列表)。"
            "多段查一晚需要 segment_arrive 与 preview_night。"
            "旧版 resolve_stay_dates 仅能变一个边界且成功后不能继续其他工作。"
            "未选酒店需要用户自己跳过或选择后才可真正暂存行程。"
        )
    if observed and any(row.get("partial_draft") for row in observed):
        study["研究范围"] = (
            "前版多段改期恢复，但下一轮用户跳过酒店后只做出局部草稿。"
            "部分精确检索与可接受替代的场所查询也失败。"
            "请依据实际成功和失败的检索取证数量，提出下一版策略。"
            "不得放宽用户硬条件，不得把缺失证据当作不存在，不得虚构可推荐的场所。"
            "evidence_counts 与 tools_order 一一对应，空列表表示没有本轮可引用的场所或文章。"
            "文本的自动评分有噪声，需兼顾实际可用性、明确目标和来源。"
        )
        study["规划工具事实"] = (
            "部分计费来源已无额度，地点与攻略只能用现有目录。"
            "estimate_routes 与 stage_plan_change 负责验路线和暂存。"
            "可以继续收集不同地点，但时间与路线配额有限。"
            "未选住宿而且未显式跳过时不能擅自跳过。"
        )
    if observed and any(row.get("coverage_diagnosis") for row in observed):
        study["研究范围"] = (
            "专门拟定长程多目标对话的策略，前一候选对复合任务也说成功后停止，因此在部署前审查时被拒绝。"
            "目标是有依据的跨城草稿覆盖指定日期范围。考虑从初始咨询到确认改期、特定单晚询价、"
            "等待旅客选酒店、旅客主动跳过后的整个服务过程。"
            "只能响应实际用户消息，不假设会出现下一轮，绝不替用户点击。"
            "检查已结束的真实工具证据数、暂存覆盖与城市分布，解释和修正步骤。"
            "不得虚构证据、路线或营业时间，不用无关场所填充空档。"
        )
        study["规划工具事实"] = (
            "实时地点与地理编码的当日额度已耗尽。search_places 可用本地目录，query 可以为空，"
            "每次至多八个结果，不同类别是不同过滤，search_content 可查攻略。"
            "路线仍有少量实时额度。estimate_routes 和 stage_plan_change 需要有效地点证据。"
            "没有酒店选择也没有主动跳过的意图时不能排路线。stage_plan_change 返回校验结果。"
        )
    if observed and any("repeat_after_improving_catalog" in row for row in observed):
        study["研究范围"] = (
            "已有双城计划。两次合成航变的实测，一次地点覆盖集中于一城；一次两城已取证，但日期没写入，覆盖仍不全。"
            "请从上一版本的失败归纳如何同时提高授权范围、日期准确率、证据充分性和逐日完整性。"
            "每轮以收到的用户原话为准，不能预设后续会选择跳过住宿。不要硬编码天数或城市。"
            "不改变服务端约束，不冒充已订、已确认或实际订单。以准确工具名给出可执行的顺序和回执核验，不超过四百八十字，禁用尖括号。"
        )
        study["规划工具事实"] = (
            "本轮有实时供应商及两城备份目录。咨询用 "
            "pause_for_consultation(quote原话)，不会改动条件。"
            "明确多处改动只允许 update_travel_request 的 set 里完整 "
            "segments、expected_revision、explicit_fields，"
            "不能夹带不相关条件。单晚预览 search_hotel_offers "
            "同时需要 segment_arrive 和 preview_night。"
            "未选酒店且未主动跳过时不能规划。search_places(city,query可为空,limit最多八)按城市返回证据，"
            "日期范围含两端。stage_plan_change 的 initial "
            "草稿可包含全部日期的多条有起止时间和 place_evidence_id 的 items。"
            "同一天内相邻活动要 estimate_routes，"
            "跨天不需要，始末需留交通缓冲。不能用重复或虚构活动凑覆盖。"
            "有草稿后 present_travel_result 只展示已有草稿。路线、营业、报价、住宿未知需标明。"
        )
        study["前次审查"] = (
            "候选名称须沿用 travel-request-convergence。"
            "刚才的流程错误地在用户主动跳过住宿后仍要求有住宿证据，"
            "并遗漏单晚报价动作。请修订。重点是如何用已有或新取得的地点证据避免重复出现只安排了部分日期的草稿，"
            "主动跳过即允许安排活动，只需说明住宿未定。"
        )
    if observed and any("first_mode" in row for row in observed):
        study["研究范围"] = (
            "这一版只处理已经有两段的旅行：用户只要求本轮核算逐城住几晚、合计几晚，"
            "可能同时明确要求现在写入一处边界，或只是试算，或取消改动保留原状。"
            "本轮不查其他资料。根据行为和失败自己寻找更可靠的模式选择与答复顺序。"
            "task 是旅客意图，first_mode 是实际第一步，written 是最后按旅客期望办成。"
            "成功调用包括只读模式，成功后不得再发起其它业务动作。"
            "new 是只读加速器组，拒写原因仅在 unverified_change 时直接回传同参数的待确认卡片；"
            "previous 需要模型自己在拒写后构造这张卡片。两组的提示词相同。"
            "服务端文字校验和确认权限不许改变，也不能强制把试算变成提交。"
            "回复中明确区分当前实际状态和用户想核算的状态，不要让旅客以为已经完成并离开。"
        )
    if observed and any("opening" in row for row in observed):
        study["研究范围"] = (
            "仅给已有两段住宿、用户本轮要逐城住几晚和总晚数的助手写一个简短具体流程。"
            "可能实际修改一个边界，可能核算假设或保持原状，不查别的。"
            "两臂未用加速器。prior 是父版，tools 只给工具；opening 首次模式，confirmed 表示用户"
            "在助手结束后对准确预览主动确认且事务完成，current_correct 是用户确认前状态正确。"
            "依据实际成败自主推导更有效的第一步与回答形式，减少等待。首答超过十五秒旅客可能离开。"
            "禁止改用户意图、权限或假称已写。用户保护订单和修改计划可并存。正文总长度限制三百字，禁止用尖括号、比较符、邮箱符号、箭头、任何真实或举例的具体城市、具体日期或编号。"
        )
        study["工具事实"] = (
            "resolve_stay_dates 限本轮第一项业务操作，expected_revision 是当前版本。"
            "mode 可选择 apply 写入（保守校验）、quote "
            "假设、keep 不变、prepare 只读展示可确认的日期预览。"
            "boundary 是 arrival 首日、transfer 换城、"
            "departure 末日，day 是用户指示日期的 ISO 字符串；"
            "keep 用 none 并省略日期。"
            "试算或用户拒绝时不能给提交卡。成功返回各段与总晚数并结束本轮操作。"
            "未核实不得强写或代确认。"
        )
    if observed and any("auto_presented" in row for row in observed):
        study["信号定义"] = (
            "同任务两臂克隆。prior 是父版，reference 是前一旧版。auto_presented 表示自动展示，"
            "confirmed 只计合规写入。不需要也不允许另发卡或搜索。尝试多余的操作即不合规。"
            "用户确认后服务端按已验证的预览写入，不需任何模型动作。拒绝和试算不得诱导提交。"
            "比较工具事件、时延、合规与晚数，找出父版指令中引起误解的字眼。"
            "请自行修正，给出能直接执行的动作顺序、结束时机和清楚的自然语言回答示例格式。"
            "不得在建议中放具体答案或样例数字。skill 沿用 modification。"
        )
    elif observed and any("opening" in row for row in observed):
        rejected = json.loads((STORE / "v8-rejected.json").read_bytes())
        study["上次未获审核的建议"] = rejected["proposal"]["markdown"]
        study["复盘补充"] = (
            "父版 skill 名称 modification，"
            "沿用此名称。上一次提案没有解释如何避免所有已确认成功都会被丢弃。"
            "把每次行动和结果连起来看，比较不同首步如何拿到可办成的结果。"
            "每一次 confirmed "
            "都是实际写入尝试被拒后又发起相同参数只读预览成功，首答耗时均超十五秒；"
            "所有改期直接写入均被拒。已有的四个模式任何一个都能独立作为首步。"
            "保持直接授权边界和用户选择权，自行提出有效且低延迟的新工具路径。"
            "写出可执行的准确工具名、模式和参数、明确的回复格式。只处理现有两段的一处调整或核算。"
        )
        second = json.loads((STORE / "v8-confirmation-rejected.json").read_bytes())
        study["待纠正的提议"] = second["proposal"]["markdown"]
        study["真实确认契约"] = (
            "上个方案误以为需要再次调用 apply。prepare "
            "成功会自动展示卡片。只有用户主动在界面确认才由服务端事务写入，"
            "模型不提交、不再调用任何工具、不再等用户发消息。不可假称已保存。"
            "旅客要求完整的两城晚数和合计，需要正文明确列出各个城市名称与晚数、合计晚数，不得遗漏。"
            "答复应自然简短，可给模型回答格式。"
        )
    candidate = reflect(study)
    review(candidate.markdown)
    record = {
        "generator": "eval.evolve.codex.reflect",
        "study": study,
        "parent_sha256": fingerprint(prior.encode()) if prior else None,
        "markdown_sha256": fingerprint(candidate.markdown.encode()),
        "proposal": candidate.model_dump(),
    }
    with path.open("x", encoding="utf-8") as dest:
        json.dump(record, dest, ensure_ascii=False, indent=2)
        dest.write("\n")


if __name__ == "__main__":
    propose(STORE / "v1.json")
