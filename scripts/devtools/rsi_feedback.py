"""只读 P-359 的开发输入。按决策发生的顺序截断上下文，在当前合成目录试算候选。"""

import hashlib
import json
from dataclasses import asdict
from inspect import getfile
from pathlib import Path
from typing import Any

from backend.services.decision_archive import Decision
from backend.tools import party_recovery
from eval.core.evaluation_world import phase2_world
from eval.evolve import feedback_loop as loop
from eval.evolve import party, rain_recovery, stage_evolution
from eval.v3.business_suite import file_hash
from eval.v3.decision_sample import DIRECTORY, IDS, cases, restore
from eval.v3.phase2_split import Split, digest
from eval.v3.user import DEFAULT_CARD_TEXT, DEFAULT_PICK_TEXT
from scripts.devtools.rsi_sample_review import EVIDENCE, exclusion

type Row = dict[str, Any]
SPLITS = {
    "reflection": "188940634f55ab9035644ba949065a8e93abc437010c46d1a64ce7fb51edf206",
    "validation": "b3da799cfc5c7bad81f53f11c4568c0d50b60d80829f371e1e1ea571797f6b3c",
}


def _inputs(part: Split) -> tuple[list[loop.Context], list[tuple[str, Decision]]]:
    # 源文件有结果和后续轮次。只将第一份提案的已知前缀传给动作。
    sample = EVIDENCE / "rsi-development8.json"
    if file_hash(sample) != "89d5d72894a4f062c438044e276be7b1026c9db3e0a55020ae72a6abd692a0b7":
        raise ValueError("历史开发批次摘要不符")
    baseline = json.loads(sample.read_bytes())[part]
    contexts = []
    updates = []
    texts = hashlib.sha256()
    for case, proof in zip(cases(part), baseline, strict=True):
        folder = DIRECTORY / part
        path = folder / f"{case.case_id}.inputs"
        if (
            case.case_id != proof["case"]
            or file_hash(path) != proof["inputs_sha256"]
            or any(s.switch_user or s.new_session for s in case.user_script)
        ):
            raise ValueError("开发决策变更或跨会话")
        raw = (folder / f"transcripts/{case.case_id}-1.txt").read_bytes()
        texts.update(hashlib.sha256(raw).digest())
        utterances = []
        for line in raw.decode().splitlines():
            if line.startswith("用户："):
                text = line[3:]
                if text.startswith(DEFAULT_CARD_TEXT + "（点击"):
                    text = DEFAULT_CARD_TEXT
                elif text == DEFAULT_PICK_TEXT + "（选定各段酒店）":
                    text = DEFAULT_PICK_TEXT
                utterances.append(text)
        first = True
        for turn, payload in map(json.loads, path.read_bytes().splitlines()):
            d = Decision.model_validate(payload)
            prior = tuple(utterances[:turn])
            if (
                len(prior) != turn
                or not prior
                or hashlib.sha256(prior[-1].encode()).hexdigest() != d.utterance_sha256
            ):
                raise ValueError("决策用户输入错位")
            if d.patch is not None:
                updates.append((prior[-1], d))
            elif first:
                first = False
                if (
                    d.original is None
                    or d.existing_plan
                    or not d.checks
                    or d.original != d.checks[0].proposal
                ):
                    continue
                for i in range(len(d.checks) - 1):
                    restore(d, i)
                contexts.append(
                    loop.Context(
                        restore(d, -1),
                        d.available,
                        prior,
                        exclusion(d) is None,
                        phase2_world().today,
                    )
                )
    if texts.hexdigest() != SPLITS[part]:
        raise ValueError("开发会话摘要不符")
    return contexts, updates


def _measure(
    part: Split,
    policy: loop.Policy,
    contexts: list[loop.Context],
    updates: list[tuple[str, Decision]],
) -> Row:
    fields = party.measure(policy.actions, party.examples(part), policy.when)
    today = phase2_world().today
    changed = sum(
        policy.patch(d.patch, text, d.request, today) != d.patch
        for text, d in updates
        if d.patch is not None
    )
    return dict(
        sources=len(IDS[part]),
        first_inputs=len(contexts),
        patches=len(updates),
        proposed_patches=changed,
        injected_fields=asdict(fields),
        rain_before=sum(len(loop.unresolved(c.stage)) for c in contexts),
        authorized_rain=sum(
            loop.rain_requested(c.prior, c.stage.state.request, c.today) for c in contexts
        ),
        local_checks=asdict(loop.evaluate(contexts, policy)),
    )


def feedback() -> Row:
    train, fields = _inputs("reflection")
    policy, history = loop.learn(train)
    frozen = dict(
        actions=list(policy.actions),
        when=policy.when,
        schedule=sorted(policy.schedule.triggers),
        rain=policy.rain,
    )
    implementation = {
        path.name: file_hash(path)
        for path in (
            Path(__file__),
            *(
                Path(getfile(m))
                for m in (loop, party, party_recovery, rain_recovery, stage_evolution)
            ),
        )
    }
    freeze = digest([frozen, implementation])
    seen = _measure("reflection", policy, train, fields)
    validation, updates = _inputs("validation")
    test = _measure("validation", policy, validation, updates)
    unsafe = bool(test["local_checks"]["regressed"] or test["injected_fields"]["wrong"])
    return dict(
        protocol="reused_development_local_replay",
        frozen=frozen,
        sha256=freeze,
        implementation=implementation,
        search=[dict(skill=k, **asdict(m)) for k, m in history],
        reflection=seen,
        validation=test,
        decision="revert" if unsafe else "diagnostic_only",
        blocks=loop.gate({}, {}, unsafe=unsafe),
        full_trial_gains=None,
    )
