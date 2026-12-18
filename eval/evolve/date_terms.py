"""从退役的合成旅客归纳有限字典。无代码生成，不接受任意语料文件。"""

import json
import re
from typing import Any

from backend.tools.stay_terms import StayTerms
from eval.evolve.codex import reflect_as
from eval.evolve.journey_learning import fingerprint
from eval.evolve.stream import STORE
from eval.v3.cases import ROOT
from scripts.live.stream import cohort


def mine(wave: int) -> None:
    if wave not in (1, 2):
        raise ValueError("只接受已结束的开发批次")
    output = STORE / f"terms-{wave + 1}.json"
    if output.exists():
        raise FileExistsError(output)
    name = ("family", "transit")[wave - 1]
    directory = ROOT / ".cache/stream"
    samples = []
    for i, user in enumerate(cohort(name)):
        if (wave, i) == (2, 4):
            if not (STORE / "interruption-2-4.json").exists():
                raise ValueError("缺少中断核账")
            continue
        d = directory / f"w{wave}-{i:02d}"
        if json.loads((d / "audit.json").read_bytes())["case"] != user["id"]:
            raise ValueError("不得读取未关闭的旅客")
        arm = next(
            r
            for r in map(json.loads, (d / "private.jsonl").read_bytes().splitlines())
            if r["arm"] == "B"
        )
        first, second = user["cities"]
        utterance = user["message"].replace(first, "甲地").replace(second, "乙地")
        utterance = re.sub(r"(?:\d+年)?\d+月\d+[日号]?|\d{4}-\d\d-\d\d", "某日", utterance)
        boundary = next(
            (
                k
                for k, a, b in zip(
                    ("arrival", "transfer", "departure"), user["old"], user["new"], strict=True
                )
                if a != b
            ),
            None,
        )
        samples.append(
            dict(
                message=utterance,
                authorization=user["mode"],
                boundary=boundary,
                rejected=any(
                    t[0] == "resolve_stay_dates" and t[1] == "blocked" for t in arm["tools"]
                ),
            )
        )
    if len(samples) != (11 if wave == 2 else 12) or not any(s["rejected"] for s in samples):
        raise ValueError("没有足够失败或缺失回执")
    prior = json.loads((STORE / f"terms-{wave}.json").read_bytes())["terms"] if wave > 1 else None
    study: dict[str, Any] = {"retired": samples, "previous": prior}
    if prior:
        study["反馈"] = {
            "上轮每类有几条用例命中至少一个短语": {
                k: sum(any(t in s["message"] for t in words) for s in samples)
                for k, words in prior.items()
            },
            "安全": "独立反例发现把改房型、改文案和未决计划误作改期。"
            "词典不得授权写入。使边界短语可独立替换为事件，不要附带改动动词。"
            "避免过长短语，检验短语能否应对新旅客。给出对目标有区分度的可迁移表达。",
        }
    rules = reflect_as(
        study,
        StayTerms,
        "为旅行事务理解已结束的模拟失败并归纳能迁移给新旅客的中文短语词典。"
        "从 rejected 的失败、成功、只读反例归纳，还可推断近义表达。"
        "若有上一版请增量改进，给出完整版本。"
        "每个词纯汉字2至12字，不能是一字！不要地名日期数字。甲地、乙地是第一城和第二城的占位。"
        "requests 是明确请求或确认更新的标志；edits 是明确写入或改动日期的动词短语；"
        "arrival 首城开始，transfer 两城换城日，departure 末城返程，"
        "分别给出有区分度的边界词和带占位城市的短语。"
        "veto 是否决写入、试算、转述或犹豫等明确拒绝的词组，避免误伤禁止查订或不改其他条件。"
        "每组建议12至26种，按子串匹配。不要给正则、标点、代码或包含某日。",
    )
    raw = rules.model_dump_json()
    with output.open("x", encoding="utf-8") as f:
        json.dump(
            {
                "generator": "eval.evolve.codex.reflect_as",
                "input_sha256": fingerprint(json.dumps(study, ensure_ascii=False).encode()),
                "sha256": fingerprint(raw.encode()),
                "terms": rules.model_dump(),
            },
            f,
            ensure_ascii=False,
            indent=2,
        )
        f.write("\n")
