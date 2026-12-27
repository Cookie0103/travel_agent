"""仅离线。先核实修改委托，再补充原有工具提案；回读未通过时不建议继续估路。"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date

from sqlalchemy import select

from backend.adapters.evaluation_faults import is_eval_database
from backend.domain.execution import RunContext
from backend.domain.travel_request import (
    ConversationRequestPatch,
    TravelRequest,
    apply_request_patch,
)
from backend.persistence import runs
from backend.persistence.models import TaskRunRow
from backend.services.common import transaction
from backend.services.travel import TravelService
from backend.tools.contracts import ToolResult
from backend.tools.grounding import (
    _TRANSPORT,
    _compact,
    _integer,
    _pace_clause,
    grounded_fields,
    reconcile_pace,
)
from backend.tools.party_clause import _CITY, _NUM
from backend.tools.party_recovery import explicit_none
from backend.tools.travel import TravelToolExecutor

_PLAN = re.compile(
    r"(?:麻烦|请|就)?(?:按这个|按上述要求)?(?:重新)?(?:规划|安排|排)(?:好)?"
    r"(?:行程|一天|一日游)?(?:给(?:我们|他们|我)看)?"
)
_CHANGE = re.compile(
    rf"(?:请)?(?:改为|改成|变更为)({_NUM})(?:位|名|个)?(?:大人|成人)"
    r"(?:(?:和|加|带)一(?:个|名|位)?(\d{1,2})岁(?:孩子|儿童|小朋友))?,全程"
    r"(步行|打车|出租车|公交|地铁)"
    rf"(?:[。!](?:(?:一定去|必须去)[\u4e00-\u9fff]{{2,10}},)?{_PLAN.pattern})?[。!]?"
)
_PREFERENCE = re.compile(
    r"(?:别|不要)(?:整|排|安排)?(?:密集|太多|一长串|太满)(?:打卡|景点|活动)?"
    r"|少(?:排|安排)(?:几个|一些)(?:点|景点|活动)"
    r"|(?:想|要|先)(?:喝茶|吃饭|游览|散步|参观|购物|拍照)(?:再去[\u4e00-\u9fff]{2,8})?"
)
_DETAIL = re.compile(
    rf"(?:{_NUM}(?:位|名|个)?(?:成人|大人)|(?:全程)?(?:{'|'.join(_TRANSPORT.values())}|出租车)|[\u4e00-\u9fff]{{2,10}}必须去)"
)


@dataclass(frozen=True)
class Previous:
    """上一轮可信输入。回放器绑定下一次且仅一次同用户、同会话的更新。"""

    origin: RunContext
    next_run: RunContext
    revision: int
    text: str


async def adjacent(travel: TravelService, context: RunContext) -> Previous | None:
    """只在临时评测库核对相邻两轮，不能跳过失败或取消的中间轮。"""
    if travel.live or not is_eval_database(
        travel.database.engine.url.render_as_string(hide_password=False)
    ):
        return None
    current = await travel.read_request(context)
    async with transaction(travel.database) as db:
        recent = list(
            await db.scalars(
                select(TaskRunRow)
                .where(
                    TaskRunRow.user_id == context.user_id,
                    TaskRunRow.session_id == context.session_id,
                )
                .order_by(TaskRunRow.created_at.desc())
                .limit(2)
            )
        )
        if len(recent) != 2:
            return None
        now, old = recent
        if (
            now.id != context.run_id
            or now.status != "running"
            or old.status != "completed"
            or not old.user_text
            or not old.finished_at
            or old.finished_at > now.created_at
        ):
            return None
        return Previous(
            RunContext(old.user_id, old.session_id, old.id),
            context,
            current.revision,
            old.user_text,
        )


@dataclass(frozen=True)
class Proposed:
    context: RunContext
    patch: ConversationRequestPatch
    expected: TravelRequest
    changed: frozenset[str]

    def confirmed(
        self, context: RunContext, actual: TravelRequest, receipt: Mapping[str, object]
    ) -> bool:
        written = receipt.get("changed_fields")
        return (
            context == self.context
            and actual == self.expected
            and receipt.get("request_revision") == self.expected.revision == actual.revision
            and receipt.get("skipped_fields") in ((), [])
            and isinstance(written, (tuple, list))
            and set(written) == self.changed
        )


def _day(
    context: RunContext,
    current: TravelRequest,
    actor: ConversationRequestPatch,
    text: str,
    prior: Previous | None,
    today: date,
) -> dict[str, object] | None:
    start = actor.set_fields.start_date
    if (
        not prior
        or prior.next_run != context
        or prior.origin.user_id != context.user_id
        or prior.origin.session_id != context.session_id
        or prior.origin.run_id == context.run_id
        or actor.set_fields.rooms
        or actor.set_fields.lodging_budget
        or actor.set_fields.hotel_search_location
        or actor.set_fields.lodging_budget_unlimited
        or current.lodging_budget_unlimited
        or current.revision != prior.revision
        or not start
        or current.start_date not in (None, start)
        or current.end_date
        or actor.set_fields.end_date
        or not current.city
        or current.rooms
        or current.lodging_budget
        or current.hotel_search_location
    ):
        return None
    first = _compact(prior.text)
    day = re.fullmatch(
        rf"(?:我|我们)?(?:想|计划)?(?:带(?:家人|父母|爸妈|孩子))?(?:去|到)?{re.escape(_compact(current.city))}"
        r"(?:(?:玩|逛|游)(?:一|1)天|一日游)(?:[。!,](.*))?",
        first,
    )
    when = re.fullmatch(r"((?:\d{4}年)?\d{1,2}月\d{1,2}[日号])[,。](.+)", text)
    if not day or not when:
        return None
    if re.search(_CITY, (day[1] or "") + when[2]):
        return None
    preferences = [s for s in re.split(r"[,。!、]", day[1] or "") if s]
    if not all(_PREFERENCE.fullmatch(s) or _pace_clause(s) for s in preferences):
        return None
    if re.search(
        r"如果|取消|改|未定|上次|住|第|酒店|过夜|[年月日号天晚夜]",
        (day[1] or "") + when[2],
    ):
        return None
    clauses = [s for s in re.split(r"[,。!、]", when[2]) if s]
    if (
        not clauses
        or not _PLAN.fullmatch(clauses[-1])
        or not all(
            _DETAIL.fullmatch(c) or _pace_clause(c) or explicit_none(c) for c in clauses[:-1]
        )
    ):
        return None
    if not grounded_fields(actor, ("start_date",), when[1], current, today=today):
        return None
    # 已有值冲突时拒绝。只补齐同一日期和完全缺失、有直接依据的交通方式。
    fields = actor.set_fields.model_dump(exclude_unset=True)
    adults = {
        _integer(m[1])
        for c in clauses
        if (m := re.match(rf"^({_NUM})(?:位|名|个)?(?:成人|大人)", c))
    }
    modes = {
        k
        for k, pattern in _TRANSPORT.items()
        if any(
            re.fullmatch(pattern, c.removeprefix("全程").replace("出租车", "出租")) for c in clauses
        )
    }
    if (adults and adults != {fields.get("adults", current.adults)}) or (
        len(modes) > 1
        or (
            modes
            and fields.get("transport", current.transport) is not None
            and modes != {fields.get("transport", current.transport)}
        )
    ):
        return None
    declared = tuple(
        k for k in ("adults", "transport") if k in fields and fields[k] != getattr(current, k)
    )
    if grounded_fields(actor, declared, text, current, today=today) != declared:
        return None
    no_children = any(explicit_none(c) for c in clauses)
    if ("child_ages" in fields and (fields["child_ages"] or not no_children)) or (
        no_children and current.child_ages
    ):
        return None
    if modes and "transport" not in fields and not current.transport:
        return dict(end_date=start, transport=next(iter(modes)))
    return dict(end_date=start)


def propose(
    context: RunContext,
    current: TravelRequest,
    actor: ConversationRequestPatch,
    user_text: str,
    *,
    today: date,
    prior: Previous | None = None,
) -> Proposed | None:
    """只接收受信的当前用户输入与同次原提案。无明确证据或覆盖冲突时不提议。"""
    if (
        current.revision != actor.expected_revision
        or current.segments
        or actor.clear
        or actor.remove_hard_constraints
        or actor.room_preferences
        or actor.set_fields.segments
        or actor.set_fields.city not in (None, current.city)
        or re.search(r"\d\s+\d", user_text)
    ):
        return None
    text = _compact(user_text)
    fields = actor.set_fields.model_dump(exclude_unset=True)
    explicit = list(actor.explicit_fields)
    additions: dict[str, object]
    if match := _CHANGE.fullmatch(text):
        if re.search(r"改|不|取消|撤|别|拒绝|还是|不要|酒店|住宿", text[match.end(3) :]):
            return None
        modes = [
            k
            for k, pattern in _TRANSPORT.items()
            if re.fullmatch(
                pattern, match[3].removesuffix("车") if match[3] == "出租车" else match[3]
            )
        ]
        ages = (int(match[2]),) if match[2] else ()
        if (
            len(modes) != 1
            or current.child_ages != ages
            or fields.get("child_ages", ages) != ages
            or fields.get("start_date", current.start_date) != current.start_date
            or fields.get("end_date", current.end_date) != current.end_date
        ):
            return None
        # 儿童信息与表单完全相同。避免重送后被当作未获授权的表单写入。
        if "child_ages" not in explicit:
            fields.pop("child_ages", None)
        additions = dict(adults=_integer(match[1]), transport=modes[0])
        explicit.extend(k for k in additions if k not in explicit)
    elif extra := _day(context, current, actor, text, prior, today):
        # 跨轮证据不声明为本轮明确改写，保留服务端对表单的保护。
        additions = extra
    else:
        return None
    if any(k in fields and fields[k] != value for k, value in additions.items()):
        return None
    try:
        proposal = ConversationRequestPatch.model_validate(
            dict(
                expected_revision=current.revision,
                set={**fields, **additions},
                explicit_fields=explicit,
            )
        )
        if proposal == actor or grounded_fields(
            proposal, tuple(additions), user_text, current, today=today
        ) != tuple(additions):
            return None
        expected, changed = apply_request_patch(
            current, reconcile_pace(proposal, user_text, current), today
        )
    except ValueError:
        return None
    if not changed.intersection(additions):
        return None
    return Proposed(context, proposal, expected, changed)


@dataclass(frozen=True)
class Outcome:
    result: ToolResult
    actual: TravelRequest
    proposed: bool
    applied: bool
    verified: bool


async def execute_update(
    executor: TravelToolExecutor,
    context: RunContext,
    actor: ConversationRequestPatch,
    *,
    enabled: bool = False,
) -> Outcome:
    """隔离库内复用当前执行器的一次写入。校验失败只记录，绝不追加写入或自报成功。"""
    travel = executor.travel
    if travel.live is not None or not is_eval_database(
        travel.database.engine.url.render_as_string(hide_password=False)
    ):
        raise ValueError("只能在离线临时评测库运行")
    async with transaction(travel.database) as db:
        run = await runs.owned(db, context.user_id, context.run_id)
        if (
            not run
            or run.session_id != context.session_id
            or run.status != "running"
            or not run.user_text
        ):
            raise ValueError("没有本轮的可信输入")
        text = run.user_text
    current = await travel.read_request(context)
    candidate = propose(
        context,
        current,
        actor,
        text,
        today=travel.travel_today(),
        prior=await adjacent(travel, context),
    )
    selected = candidate.patch if enabled is True and candidate else actor
    result = await executor.execute(
        context,
        "update_travel_request",
        selected.model_dump(mode="json", by_alias=True, exclude_unset=True),
    )
    actual = await travel.read_request(context)
    verified = (
        result.code is None
        and candidate is not None
        and candidate.confirmed(context, actual, result.data)
    )
    return Outcome(result, actual, candidate is not None, selected is not actor, verified)
