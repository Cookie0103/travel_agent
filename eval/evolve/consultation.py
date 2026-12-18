"""用已结束批次的同类失败生成只读实验条件。新题不传给反思进程。"""

import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from eval.evolve.codex import reflect, reflect_as
from eval.evolve.consultation_rule import ConsultationRule
from eval.evolve.journey_learning import ARCHIVE, fingerprint, review
from eval.v3.cases import ROOT


class Candidate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    rule: ConsultationRule
    self_assessment: str = Field(min_length=1, max_length=1200)


def symptoms(directories: list[Path]) -> list[dict[str, Any]]:
    examples = []
    cases = {
        c["id"]: c["turns"]
        for c in json.loads((ROOT / "eval/cases/fortnight-validation.json").read_bytes())
    }
    for folder in directories:
        failed = set()
        for path in folder.rglob("events-*.jsonl"):
            events = list(map(json.loads, path.read_text(encoding="utf-8").splitlines()))
            for e in events:
                if e["kind"] == "failed" and e["reason"] == "conversation_incomplete":
                    failed.add(e["context"]["run_id"])
        rows = list(
            map(json.loads, (folder / "private.jsonl").read_text(encoding="utf-8").splitlines())
        )
        for arm in "AB":
            prior = None
            for r in rows:
                if r["arm"] not in ("P", arm):
                    continue
                if r["arm"] == arm:
                    stalled = r["run"] in failed and not r["api"] and prior == r["request"]
                    examples.append(
                        dict(
                            message=cases[r["case"]][r["intent"] - 1],
                            unchanged=prior == r["request"],
                            tool_count=len(r["tools"]),
                            external=sum(r["api"].values()),
                            stalled=stalled,
                            requests=r["requests"],
                        )
                    )
                prior = r["request"]
    return examples


def study(examples: list[dict[str, Any]]) -> dict[str, object]:
    if sum(r["stalled"] for r in examples) < 2 or not any(r["external"] for r in examples):
        raise ValueError("缺少重复失败或正常执行对照")
    return {
        "observations": examples,
        "diagnosis": "跨轮有历史规划待办，服务端 Stop 会催查住宿。"
        "stalled 表示连续催办后本轮未正常答复、无外部请求、行程需求未变。"
        "从失败与正常执行中归纳何时本轮应仅用已知信息回答且暂缓所有工具与历史催办。"
        "只有明确暂停且只需说明的轮次才可命中。仍有其他执行请求时不可停，单独禁止预订也不可停。"
        "试着推断可迁移的语言模式，覆盖日常同义表达，不要记住例句、日期、地点、编号。"
        "any_of 是 1 到 6 个子句的数组，任一子句满足即可。"
        "每个子句是 2 到 4 个词组数组的数组，每个词组数组内任选一个短语命中，每组都要命中。"
        "except_any 是一维例外短语数组，出现任一个例外短语即取消匹配。"
        "每组及例外数组各 1 到 32 个短语。短语只含 2 到 15 个汉字，按包含子串判断，无正则，无顺序。"
        "self_assessment 解释推理过程中的可检验假设、误伤和漏判风险。",
    }


def generate(examples: list[dict[str, Any]], directory: Path) -> None:
    task = study(examples)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / "consultation.json"
    if target.exists():
        raise FileExistsError("不得覆写已生成候选")
    proposal = reflect_as({"observations": examples}, Candidate, str(task["diagnosis"]))
    rule = proposal.rule.model_dump_json()
    with target.open("x", encoding="utf-8") as out:
        json.dump(
            dict(
                input_sha256=fingerprint(json.dumps(task, ensure_ascii=False).encode()),
                rule_sha256=fingerprint(rule.encode()),
                observations=examples,
                proposal=proposal.model_dump(),
            ),
            out,
            ensure_ascii=False,
            indent=2,
        )
        out.write("\n")


def evaluate(rule: ConsultationRule, examples: list[dict[str, Any]]) -> list[int]:
    return [i for i, e in enumerate(examples) if rule.matches(e["message"]) != e["stalled"]]


def refine(source: Path, destination: Path) -> None:
    last = json.loads(source.read_bytes())
    data = last["observations"]
    old = Candidate.model_validate(last["proposal"])
    misses = evaluate(old.rule, data)
    if not misses:
        raise ValueError("开发集无残余错例，停止反思")
    task = study(data)
    instruction = str(task["diagnosis"]) + (
        "上一代未通过开发集。检查错例，主动找出子串否定、例外误杀、口语省略等失败原因。"
        "不允许只记住几句原话。将任务抽象成可迁移的意图和动作，优先短小、覆盖口语的独立成分，"
        "至少需要独立的暂停意图和仅索取信息的证据。避免以被否定的动作词本身作为例外。"
        "例外仅放明确要求继续执行的表达，避免漏过混合任务。"
    )
    _rewrite(last, data, old, instruction, destination)


def _rewrite(
    last: dict[str, Any],
    data: list[dict[str, Any]],
    old: Candidate,
    instruction: str,
    destination: Path,
) -> None:
    misses = evaluate(old.rule, data)
    payload: dict[str, object] = {
        "observations": data,
        "previous": old.model_dump(),
        "wrong_indices_zero_based": misses,
    }
    if destination.exists():
        raise FileExistsError("候选已冻结")
    new = reflect_as(payload, Candidate, instruction)
    with destination.open("x", encoding="utf-8") as f:
        json.dump(
            dict(
                parent=last["rule_sha256"],
                misses=misses,
                rule_sha256=fingerprint(new.rule.model_dump_json().encode()),
                input_sha256=fingerprint(
                    json.dumps([instruction, payload], ensure_ascii=False).encode()
                ),
                proposal=new.model_dump(),
                observations=data,
                residual=evaluate(new.rule, data),
            ),
            f,
            ensure_ascii=False,
            indent=2,
        )
        f.write("\n")


def diversify(source: Path, destination: Path) -> None:
    """已揭晓的旅客改写只作开发反例，须另留一组未见测试。"""
    last = json.loads(source.read_bytes())
    old = Candidate.model_validate(last["proposal"])
    extension = [
        dict(message=r["turns"][0], stalled=r["read_only"], annotation=True)
        for r in json.loads((ROOT / "eval/cases/fortnight-transfer.json").read_bytes())
    ]
    data = last["observations"] + extension
    misses = evaluate(old.rule, data)
    if not misses or destination.exists():
        raise ValueError("没有新错例或已有候选")
    instruction = str(study(data)["diagnosis"]) + (
        "新加入的 annotation 是独立旅客标注，stalled 在标注中表示应该暂停执行，不代表实际调用过。"
        "上一代只覆盖训练原话，对口语泛化差。请先自主构造至少20种不同的口语表达并在心里逐一检验。"
        "本次目标是归纳高召回、短小、通用的语义成分。每个子句只用两组互补信号，避免附加多余的第三个条件。"
        "每组尽量用满可迁移的二三字短语以适应中间插入词的情况。避免将历史误用的专有细节当作必要条件。"
        "应覆盖所有训练例，且例外不应误杀否定句。不要输出草稿。"
    )
    _rewrite(last, data, old, instruction, destination)


def rejected_lexical_rule() -> ConsultationRule:

    record = json.loads((ARCHIVE / "consultation4.json").read_bytes())
    rule = Candidate.model_validate(record["proposal"]).rule
    if fingerprint(
        rule.model_dump_json().encode()
    ) != "9d7e561ff8b3e521195279849a56185c21d828c9463266c0c96ed99016bf0b2c" or evaluate(
        rule, record["observations"]
    ):
        raise ValueError("实验条件未通过审核")
    return rule


def semantic(directory: Path, source_file: Path) -> None:

    source = json.loads(source_file.read_bytes())
    examples = source["observations"]
    file = directory / "semantic.json"
    if file.exists():
        raise FileExistsError("语义候选已冻结")
    task = {
        "observations": examples,
        "context": "历史行程待办会导致服务端 Stop 反复催办。"
        "stalled 表示跨轮催办而本轮未能回答；annotation 代表独立旅客标注的只读轮。"
        "只做字面短语匹配的策略在新口语上泛化失败。"
        "现有工具有一个仅当轮有效的只读声明 pause_for_consultation(quote)，"
        "quote 必须逐字截取本轮用户暂停或只要求解释的连续原话，长度2到60字。"
        "调用后只能用已有信息作答，"
        "不能查询或更改，历史待办继续保留。真实更新任务不得借此结束。"
        "请从错误和反例独立归纳可泛化的语义决策流程，何时如何使用或拒绝这个工具，怎样正确回答。"
        "markdown 直接给旅行助手，最多300字简体中文，不得包含实例日期地名或具体答案。"
        "不要写程序，不要给用户展示内部过程，不可声称已履行待办或有真实预订。",
    }
    proposal = reflect(task)
    review(proposal.markdown)
    with file.open("x", encoding="utf-8") as out:
        json.dump(
            dict(
                parent=source["rule_sha256"],
                input_sha256=fingerprint(json.dumps(task, ensure_ascii=False).encode()),
                markdown_sha256=fingerprint(proposal.markdown.encode()),
                proposal=proposal.model_dump(),
            ),
            out,
            ensure_ascii=False,
            indent=2,
        )
        out.write("\n")


def main() -> None:
    """没有显式 --reflect 时只读核验已记录的开发错误，不调用付费模型。"""
    import argparse

    from eval.evolve.journey_learning import Lesson, extract, learn

    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--reflect", action="store_true")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--development", nargs=2, type=Path, help="两个原始开发题运行目录")
    parser.add_argument("--repair", nargs=4, type=Path, help="旧版流程首轮四组结果")
    parser.add_argument("--recovery", nargs=2, type=Path, help="修订版首轮两组咨询结果")
    parser.add_argument("--runs", nargs=2, type=Path, help="已结束的酒店和航变开发批次目录")
    args = parser.parse_args()
    if not args.reflect:
        for name in ("consultation", "consultation2", "consultation3", "consultation4"):
            record = json.loads((ARCHIVE / (name + ".json")).read_bytes())
            model = Candidate.model_validate(record["proposal"])
            print(name, "开发错例", evaluate(model.rule, record["observations"]))
        return
    if args.repair or args.recovery:
        if not args.output or not args.output.is_dir() or (args.repair and args.recovery):
            parser.error("请指定上一代候选目录和一组已结束的对照")
        if args.repair:
            repair_scope(args.repair, args.output)
            shorten(args.output)
        else:
            recover(args.recovery, args.output)
        return
    if not args.output or args.output.exists():
        parser.error("请用 --output 指定全新目录，不能覆盖旧实验")
    examples = (
        symptoms(args.runs)
        if args.runs
        else json.loads((ARCHIVE / "consultation.json").read_bytes())["observations"]
    )
    lessons = (
        extract(args.development)
        if args.development
        else [
            Lesson.model_validate(v)
            for v in json.loads((ARCHIVE / "development.json").read_bytes())
        ]
    )
    study(examples)
    learn(lessons, args.output)
    generate(examples, args.output)
    latest = args.output / "consultation.json"
    extended = False
    for number in range(2, 5):
        payload = json.loads(latest.read_bytes())
        candidate = Candidate.model_validate(payload["proposal"])
        dest = args.output / f"consultation{number}.json"
        if evaluate(candidate.rule, payload["observations"]):
            refine(latest, dest)
        elif not extended:
            extension = json.loads((ROOT / "eval/cases/fortnight-transfer.json").read_bytes())
            if all(candidate.rule.matches(r["turns"][0]) == r["read_only"] for r in extension):
                break
            diversify(latest, dest)
            extended = True
        else:
            break
        latest = dest
    semantic(args.output, latest)
    print("新候选仅供审核，未启用")


def development_rows(path: Path, remaining: set[str]) -> list[dict[str, Any]]:
    """每个已解封题只取一次完整对照。封闭动作表防止把外部文本送回反思器。"""
    from backend.tools.travel import DEFINITIONS

    rows = [
        json.loads(line)
        for line in (path / "private.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    known = {d.name for d in DEFINITIONS} | {"pause_for_consultation"}
    if (
        sorted(r["arm"] for r in rows) != sorted("ATB")
        or rows[0]["case"] not in remaining
        or any(
            r["case"] != rows[0]["case"]
            or not r["no_orders"]
            or type(r["requests"]) is not int
            or r["requests"] <= 0
            or r["status"] not in {"completed", "failed"}
            or any(t[0] not in known for t in r["tools"])
            or any(type(v) is not int or v < 0 for v in r["api"].values())
            for r in rows
        )
    ):
        raise ValueError("需要不重复的完整合成开发对照")
    remaining.remove(rows[0]["case"])
    return rows


def repair_scope(directories: list[Path], directory: Path) -> None:
    """解封后只抽取首次三组对照的动作、状态差异。禁用模型回复、运行标识和供应商正文。"""
    records = json.loads((ROOT / "eval/cases/fortnight-final.json").read_bytes())
    users = {r["id"]: r["turns"][0] for r in records}
    remaining = set(users)
    timeline = []
    for folder in directories:
        initial = dict(
            map(json.loads, (folder / "initial.jsonl").read_text(encoding="utf-8").splitlines())
        )
        for row in development_rows(folder, remaining):
            arm = row["arm"]
            timeline.append(
                dict(
                    message=users[row["case"]],
                    arm=arm,
                    answer=row["status"] == "completed",
                    actions=[t[0] for t in row["tools"]],
                    date_change=initial[arm]["request"]["segments"] != row["request"]["segments"],
                    additional_api=sum(row["api"].values()),
                )
            )
    parent = json.loads((directory / "semantic.json").read_bytes())
    if remaining or len(timeline) != 12 or not any(r["date_change"] for r in timeline):
        raise ValueError("缺少写入对照")
    payload = {
        "previous": parent["proposal"]["markdown"],
        "observed": timeline,
        "scope": "上一轮 A 原系统，T 仅加 pause_for_consultation，B 同一工具加上一代候选。"
        "从这些失败中诊断并彻底修订流程，主动寻找误伤，兼顾咨询与用户授权修改条件两种情况。"
        "历史待办不清除时 Stop 会强制模型继续查酒店。"
        "可用 pause_for_consultation(quote) 暂停历史待办直到下一轮。"
        "quote 长2至60字，必须逐字截取本轮用户明确表示只咨询或暂停进一步操作的连续原话。"
        "新工具契约允许在任何业务工具前或成功 update_travel_request 后调用；"
        "调用后本轮不可再改动或查询。"
        "只处理真实授权，不可跳过校验，不称已预订。markdown 是直接对助手的简洁中文指令，"
        "给出可泛化的决策流程，禁止具体日期、地名、人名和金额，不写程序或套用例句。无新增在线反思。",
    }
    dest = directory / "scope.json"
    if dest.exists():
        raise FileExistsError("新候选已冻结")
    p = reflect(payload)
    with dest.open("x", encoding="utf-8") as out:
        json.dump(
            dict(
                parent=parent["markdown_sha256"],
                input_sha256=fingerprint(json.dumps(payload, ensure_ascii=False).encode()),
                observations=timeline,
                markdown_sha256=fingerprint(p.markdown.encode()),
                proposal=p.model_dump(),
            ),
            out,
            ensure_ascii=False,
            indent=2,
        )
        out.write("\n")


def shorten(directory: Path) -> None:
    source = json.loads((directory / "scope.json").read_bytes())
    if len(source["proposal"]["markdown"]) <= 650:
        review(source["proposal"]["markdown"])
        with (directory / "compact.json").open("x", encoding="utf-8") as f:
            json.dump(source, f, ensure_ascii=False, indent=2)
        return
    data = {
        "previous": source["proposal"],
        "errors": "超出 650 字限制。请压缩为 250 到 380 字。"
        "新版本要覆盖用户既要改日期又明确禁止查酒店的情形，写明在这种情况下完成授权动作后如何主动暂停旧待办。"
        "服务端会强制继续历史待办，唯一可以暂停催办的工具是 pause_for_consultation(quote)。"
        "可以在其他操作前或唯一一次 update_travel_request 成功后调用，引用连续用户原话 2 至 60 字。"
        "不可进行任何真实预订支付。不要泄露例题地名、数字答案和日期，不得以不预订为由漏做其它明确授权的事。",
    }
    dest = directory / "compact.json"
    if dest.exists():
        raise FileExistsError("候选已冻结")
    p = reflect(data)
    review(p.markdown)
    with dest.open("x", encoding="utf-8") as f:
        json.dump(
            dict(
                parent=source["markdown_sha256"],
                input_sha256=fingerprint(json.dumps(data, ensure_ascii=False).encode()),
                markdown_sha256=fingerprint(p.markdown.encode()),
                proposal=p.model_dump(),
            ),
            f,
            ensure_ascii=False,
            indent=2,
        )
        f.write("\n")


def recover(first_two: list[Path], directory: Path) -> None:
    """把前置提示失效时的执行事实交给反思器，生成首轮 Stop 决策点的恢复提示。"""
    users = {
        r["id"]: r["turns"][0]
        for r in json.loads((ROOT / "eval/cases/fortnight-prospective.json").read_bytes())[:2]
    }
    source = json.loads((directory / "compact.json").read_bytes())
    outcomes = []
    remaining = set(users)
    for path in first_two:
        for r in development_rows(path, remaining):
            outcomes.append(
                dict(
                    arm=r["arm"],
                    message=users[r["case"]],
                    actions=[a[0] for a in r["tools"]],
                    status=r["status"],
                    requests=r["requests"],
                )
            )
    if remaining or len(outcomes) != 6 or not any(r["status"] == "failed" for r in outcomes):
        raise ValueError("必须包含完整的失败与对照")
    payload = {
        "proposal": source["proposal"]["markdown"],
        "observations": outcomes,
        "prior": json.loads((directory / "scope.json").read_bytes())["observations"],
        "context": "A 无暂停能力，T 只有暂停工具，B 有同一工具和前置流程提示。现在换一个干预点。"
        "模型已经尝试结束，但历史待办触发 Stop 催办。"
        "请从错误中提炼此刻给助手的精准反馈，作为唯一一条阻止其结束的提示。"
        "本轮还没操作，或者唯一完成了一次用户条件更新。可能只想咨询，可能要求改日期但禁止外部查询，也可能要求继续执行。"
        "如果用户本轮不要继续，必须调用 pause_for_consultation(quote) 暂停催办，"
        "否则历史待办不会消失。"
        "quote 引用本轮禁止继续的连续用户原话2至60字，禁止编造。"
        "暂停后只能回答。不能漏做明确获准的实际修改，"
        "未成功写入不能说改好了。不是所有用户都想暂停。禁止真实下单。"
        "markdown 只写一段面向助手的通用操作反馈，最多240字，"
        "无地名日期、示例或任何具体答案，不要求额外反思。",
    }
    dest = directory / "recovery.json"
    if dest.exists():
        raise FileExistsError("候选已冻结")
    proposal = reflect(payload)
    review(proposal.markdown)
    with dest.open("x", encoding="utf-8") as f:
        json.dump(
            dict(
                parent=source["markdown_sha256"],
                input_sha256=fingerprint(json.dumps(payload, ensure_ascii=False).encode()),
                observations=outcomes,
                markdown_sha256=fingerprint(proposal.markdown.encode()),
                proposal=proposal.model_dump(),
            ),
            f,
            ensure_ascii=False,
            indent=2,
        )
        f.write("\n")


if __name__ == "__main__":
    main()
