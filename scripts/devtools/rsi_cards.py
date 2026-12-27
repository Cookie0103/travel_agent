"""仅核对已退役原系统的展示片段。与现有合成目录交叉核对，仍缺原路线实体，不作原稿重放或重判。"""

import json
import re
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from backend.domain.catalog import Place
from backend.domain.commitments import names
from backend.domain.place_names import place_name_key
from backend.domain.schedule_rules import must_visit_checks
from backend.domain.travel_request import TravelRequest, city_key
from backend.tools.party_clause import _CITY
from eval.evolve.draft_examples import catalog
from eval.evolve.request_recovery import DIRECT, preview, requires_confirmation
from eval.v3.business_suite import file_hash
from eval.v3.cases import ROOT
from scripts.devtools.rsi_actions import TrialKey
from scripts.devtools.rsi_benchmark import PUBLIC, Sessions, potential
from scripts.devtools.rsi_history import blockers, retired_cases, script_inputs
from scripts.devtools.rsi_pairs import BATCHES, EVIDENCE, Row

type Presentations = list[tuple[int, Row]]
_DRAFT = {"visit", "draft_min_places", "activity"}
_WIDE = _DRAFT | {
    "ages",
    "arrival_boundary",
    "departure_boundary",
    "start_date",
    "end_date",
    "trip_dates",
    "draft_no_conflict",
    "opening_hours",
}


def _inspect(
    messages: list[str], events: Presentations, places: dict[str, Place] | None = None
) -> Row:
    """只比发送至展示时的明确原话和同一张卡上的可见名称。不能拼接不同草稿。"""
    required: set[str] = set()
    for text in messages:
        if requires_confirmation(text):
            required.clear()
        else:
            required.update(names(preview(DIRECT, text)[1]))
    unique: dict[str, Row] = {}
    visible = complete = catalog_match = False
    for index, (turn, data) in enumerate(events):
        if not 1 <= turn <= len(messages) or data["status"] != "staged":
            raise ValueError("展示缺少对应话轮或草稿")
        items = data["cards"]
        count = data["cards_count"]
        if (
            not items
            or type(count) is not int
            or len(items) > count
            or data["cards_truncated"] is not (len(items) < count)
            or len({i["item_id"] for i in items}) != len(items)
            or any(
                not all(i.get(k) for k in ("place_evidence_id", "name", "start", "end"))
                for i in items
            )
        ):
            raise ValueError("展示卡片与总数不一致")
        old = unique.setdefault(data["draft_id"], data)
        if any(old[k] != data[k] for k in ("cards", "cards_count", "request_revision")):
            raise ValueError("同一份草稿的多次展示不一致")
        # 只信最后话轮的最后一次可见展示。保留旧卡用于总量审计，不复活撤回的条件。
        active = (
            turn == len(messages)
            and index == len(events) - 1
            and not any(
                data.get(k)
                for k in ("expired", "conditions_changed", "version_changed", "needs_refresh")
            )
        )
        wanted = required if active else set()
        if places is not None:
            resolved = [places[i["source_ref"]] for i in items]
            if any(
                i["data_mode"] != "synthetic" or p.name != i["name"]
                for i, p in zip(items, resolved, strict=True)
            ):
                raise ValueError("卡片与合成目录不符")
            cities = {city_key(x) for text in messages[:turn] for x in re.findall(_CITY, text)}
            if wanted and len(cities) == 1 and cities == {city_key(p.city) for p in resolved}:
                request = TravelRequest(
                    city=next(iter(cities)),
                    hard_constraints=tuple(f"必去：{n}" for n in sorted(wanted)),
                )
                checks = must_visit_checks(request, list(resolved))
                catalog_match = len(checks) == len(wanted) and all(
                    c.status == "verified" for c in checks
                )
        if wanted and wanted <= {place_name_key(item["name"]) for item in items}:
            visible = True
            complete = not data["cards_truncated"]
    drafts = list(unique.values())
    return dict(
        presentations=len(events),
        drafts=len(drafts),
        untruncated=sum(not d["cards_truncated"] for d in drafts),
        full_validation=sum(d["validation"]["truncated"] is False for d in drafts),
        items=sum(len(d["cards"]) for d in drafts),
        route_refs=sum(bool(i.get("route_evidence_id")) for d in drafts for i in d["cards"]),
        target_count=len(required),
        visible_match=visible,
        visible_complete_match=complete,
        catalog_match=catalog_match,
        last_turn_display=any(t == len(messages) for t, _ in events),
        # 展示不是决策前输入。即使卡片没截断也没有当时可选的有向路线回执。
        replayable=False,
    )


def _turns(directory: Path, rows: dict[str, Row]) -> dict[str, tuple[str, int]]:
    """按模型成功响应的完整 run_id 绑定试次。一个前台进程可有多个模型请求。"""
    times: dict[str, dict[str, datetime]] = defaultdict(dict)
    for f in (directory / "legacy/traces").rglob("*.jsonl"):
        for span in map(json.loads, f.read_bytes().splitlines()):
            a = span["attributes"]
            if (
                span["name"] != "gen_ai.chat"
                or a.get("http.response.status_code") != 200
                or a.get("travel.response_complete") is not True
            ):
                continue
            trace = span["context"]["trace_id"].removeprefix("0x")
            run = a["travel.run_id"]
            start = datetime.fromisoformat(span["start_time"])
            times[trace][run] = min(start, times[trace].get(run, start))
    if times.keys() != rows.keys():
        raise ValueError("原系统模型响应与已退役试次不符")
    owners = {}
    for trace, runs in times.items():
        if len(runs) != len(rows[trace]["turns"]) or len(set(runs.values())) != len(runs):
            raise ValueError("无法确定用户话轮次序")
        for i, run in enumerate(sorted(runs, key=runs.__getitem__), 1):
            if run in owners:
                raise ValueError("模型进程重复")
            owners[run] = (trace, i)
    return owners


def _displays(batch: int, owners: dict[str, tuple[str, int]]) -> dict[str, Presentations]:
    seen: dict[str, Presentations] = defaultdict(list)
    root = ROOT / f".cache/p{batch}-legacy/.cache/sessions"
    for path in root.glob("*/*/report.json"):
        record = json.loads(path.read_bytes())
        for event in record.get("events", []):
            p = event.get("presentation") or {}
            data = p.get("data") or {}
            if not data.get("draft_id") or "cards" not in data:
                continue
            ctx = event["context"]
            if (
                ctx["session_id"] != path.parent.name
                or ctx["user_id"] != path.parent.parent.name
                or ctx["run_id"] not in owners
                or event["kind"] != "presentation"
                or event["tool_name"] != "present_travel_result"
                or p["status"] != "ok"
            ):
                raise ValueError("展示与原系统事件不符")
            trace, turn = owners[ctx["run_id"]]
            seen[trace].append((turn, data))
    for events in seen.values():
        events.sort(key=lambda e: e[0])
    return seen


def _coverage(failures: Sessions, eligible: set[TrialKey], fields: set[str]) -> Row:
    # 没有证据的失败场次保留在原旅程分母中，不能被算作已解决。
    limited = {k: v | {"unobserved"} if v and k not in eligible else v for k, v in failures.items()}
    result = potential(limited, fields)
    return {k: result[k] for k in ("sessions", "new_stable", "new_hits")}


def cards() -> dict[str, object]:
    trials: dict[TrialKey, Row] = {}
    failures: Sessions = {}
    places = catalog()
    for batch, digest in PUBLIC.items():
        published = EVIDENCE / f"{BATCHES[batch][0]}.json"
        directory = ROOT / f".cache/p{batch}-paired"
        path = directory / "trials.jsonl"
        if (
            file_hash(published) != digest
            or file_hash(path) != json.loads(published.read_bytes())["trials_sha256"]
        ):
            raise ValueError("已退役批次或本机记录变化")
        rows = {
            r["trace_id"]: r
            for r in map(json.loads, path.read_bytes().splitlines())
            if r["arm"] == "legacy"
        }
        displays = _displays(batch, _turns(directory, rows))
        cases = retired_cases({r["case_id"] for r in rows.values()})
        for trace, row in rows.items():
            k = row["case_id"], row["repeat"]
            script = cases[k[0]]
            if k in trials or script.seed_id != row["seed_id"]:
                raise ValueError("来源错配或重复")
            transcript = (directory / "legacy" / row["transcript_path"]).read_text(encoding="utf-8")
            messages = re.findall(r"^用户：(.*?)\n助手：", transcript, re.M | re.S)
            if len(messages) != len(row["turns"]) or not set(messages) <= set(
                script_inputs(script).values()
            ):
                raise ValueError("话轮无法绑定已退役脚本")
            failures[k] = blockers(row)
            if row["success"] is not (not failures[k]):
                raise ValueError("原判与阻塞项不一致")
            trials[k] = dict(
                case_id=k[0],
                repeat=k[1],
                stage_called="stage_plan_change" in row["tools"]["started"],
                **_inspect(messages, displays.get(trace, []), places),
            )
    if len(trials) != 3 * sum(BATCHES[b][1] for b in PUBLIC):
        raise ValueError("原系统三次试验不全")
    scopes = {
        "staged": "stage_called",
        "presented": "presentations",
        "untruncated": "untruncated",
        "replayable": "replayable",
    }
    eligible = {s: {k for k, r in trials.items() if r[field]} for s, field in scopes.items()}
    summary = {s: len(keys) for s, keys in eligible.items()}
    for field in (
        "presentations",
        "drafts",
        "items",
        "route_refs",
        "full_validation",
        "last_turn_display",
        "visible_match",
        "visible_complete_match",
        "catalog_match",
    ):
        summary[field] = sum(r[field] for r in trials.values())
    summary["untruncated_drafts"] = sum(r["untruncated"] for r in trials.values())
    coverage = {
        name: {s: _coverage(failures, keys, fields) for s, keys in eligible.items()}
        for name, fields in (("wide", _WIDE), ("draft", _DRAFT))
    }
    coverage["catalog_visits"] = _coverage(
        failures,
        {k for k, t in trials.items() if t["catalog_match"] and t["stage_called"]},
        {"visit"},
    )
    return dict(summary=summary, trials=[trials[k] for k in sorted(trials)], coverage=coverage)
