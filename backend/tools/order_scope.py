"""仅供隔离评测的预览校验。核对否定对象与多日期证据，不能变更模型参数或直接授权写入。"""

import hashlib
import json
import re
from datetime import date
from functools import lru_cache

SCOPE_DIGEST = "d904d9d9f82ef04d175cfe48ff57651303ac62c5244cb26fa3d7a9204e5874be"


BIND_DIGEST = "121a2470fae98f3580f3429e5f5ba7aceb367e5234aef3dcb4284c805b5d202d"
COMMAND_DIGEST = "d82885fa2e2d6e566bd34fb1e6b3b82e063f8267f5d0cfa01f90ff06f1f3eab7"
APPROVED_SCOPES = (SCOPE_DIGEST, BIND_DIGEST, COMMAND_DIGEST)


@lru_cache(maxsize=3)
def _grammar(literals: str) -> tuple[re.Pattern[str], ...]:
    if hashlib.sha256(literals.encode()).hexdigest() not in APPROVED_SCOPES:
        raise ValueError("未审核的订单保护词表")
    words: dict[str, list[str]] = json.loads(literals)

    def slot(role: str) -> str:
        return "(?:" + "|".join(map(re.escape, words[role])) + ")"

    obj, action = slot("交易对象"), slot("通用动作")
    no, specific = slot("否定"), slot("交易专用动作")
    join, tone = slot("并列"), slot("语气词")
    protect = rf"{no}{action}"
    direct = rf"{protect}(?:{obj}|{slot('交易短宾语')})"
    front = rf"{obj}{join}?{slot('保留')}?{join}?{protect}"
    dedicated = rf"{no}{specific}(?:也{no}{specific})?"
    return (
        re.compile(rf"(?:你|请)?(?:{direct}|{front}|{dedicated}){tone}?"),
        re.compile(obj + slot("自行处理")),
        re.compile(rf"(?:你)?{protect}{tone}?"),
        re.compile(
            rf"{slot('计划对象')}(?:都|也|先)?(?:{protect}|不许变|保持原样)|^{slot('计划对象')}$"
        ),
    )


def preview_clauses(marked: str, literals: str) -> list[str] | None:
    """只将完整且宾语唯一的交易禁令从预览判断中排除，保留其它所有限制。"""
    lock, handled, inherited, plan_lock = _grammar(literals)
    parts = []
    own_order = False
    # 只继承逗号前紧邻的宾语，不能跨句或跨转折。
    for part, punctuation in re.findall(r"([^,。;!?]*)([,。;!?])", marked + "。"):
        if plan_lock.search(part):
            return None
        if not (own_order and inherited.fullmatch(part)):
            items = part.split("、")
            if any(lock.fullmatch(item) for item in items):
                # “别动订单、计划”共享一个否定动作，不能只去掉第一项。
                if not all(
                    lock.fullmatch(item)
                    or re.fullmatch(
                        r"(?:别|不|不用|不要)(?:查|查房|查酒店|查票|排日程|排行程)", item
                    )
                    for item in items
                ):
                    return None
            else:
                parts.append(part)
        own_order = punctuation == "," and bool(handled.fullmatch(part))
    return parts


_BACKGROUND_EVENT = re.compile(
    r"毕业式|开放日|毕业典礼|复诊|复查|看病|医院|照顾|照看|照料|陪护|手术|接手|活动|考试|开学|面试|报到|报到日|上课|"
    r"放假|上班|假期|出差|行程外|演出|开幕|节日|庆典|婚礼|结婚|典礼|聚会|酒席|宴会|家宴|"
    r"开会|会议|现场|工作|拍摄|比赛|领物|培训|集合|预约|通知|见面|台风|天气|停航|停运|"
    r"渡轮|船班|船票|航班|机票|飞机|列车|车次|车票|高铁|末班|交通"
)


def references(literals: str, marked: str, original: set[date]) -> str:
    """只消去与当前行程年份和存量日期一致的简写。缺月的目标绝不能变成 @。"""
    if hashlib.sha256(literals.encode()).hexdigest() != COMMAND_DIGEST:
        return marked
    years = {d.year for d in original}
    if len(years) != 1:
        return marked
    marked = marked.replace(f"{next(iter(years))}年", "")

    def known(m: re.Match[str]) -> str:
        if sum(d.day == int(m[1]) for d in original) != 1:
            return m[0]
        return "#"

    return re.sub(r"(?<![0-9月./-])([0-9]{1,2})[日号]", known, marked)


def _link_command(marked: str, cue: str, edit: re.Pattern[str], commands: list[str]) -> str:
    """只跨一个逗号继承原来的住宿范围，不能跨句、转折、引用或另一个对象。"""
    verbs = "|".join(map(re.escape, commands))
    short = re.compile(rf"(?:{verbs}|就|直接|你|替我){{1,5}}")

    def join(m: re.Match[str]) -> str:
        before = m[1]
        if not re.search(cue, before) or not short.fullmatch(m[2]):
            return m[0]
        if before.count("@") != 1 or re.search(
            r"请|帮我|改到|改成|订单|说|取消|不|别|其他|另|晚餐|活动|票|航班", before
        ):
            return m[0]
        if not edit.match(marked, m.end()):
            return m[0]
        return m[2] + before

    return re.sub(r"([^,。;!?]+),([^,。;!?@]{1,12}?)(?=" + edit.pattern + r")", join, marked)


def bind_date(
    literals: str,
    marked: str,
    values: list[date],
    day: date,
    current: date,
    original: set[date],
    cue: str,
) -> str | None:
    """只接受改动动词唯一指向的日期，返回保留全文的标记串。# 是已核对的背景日期。"""
    digest = hashlib.sha256(literals.encode()).hexdigest()
    local = digest == COMMAND_DIGEST
    if digest not in (BIND_DIGEST, COMMAND_DIGEST) or day == current:
        return None
    words: dict[str, list[str]] = json.loads(literals)
    action = "|".join(map(re.escape, words["目标动作"] + words.get("字面动词补充", [])))
    prep = "|".join(map(re.escape, words["目标介词"]))
    edit = re.compile(rf"(?:{action})(?:{prep})@")
    if local:
        if re.search(
            r"再想想|取消刚才|再考虑|先放下|先等等|等一下|到时再|不是真的|按旧|或#|改(?:成|到|为|至)#|不动了|还没想|转发|并不|说的是|先看看",
            marked,
        ):
            return None
        marked = _link_command(marked, cue, edit, words["独立指令词"])
    matches = list(edit.finditer(marked))
    if len(matches) != 1 or re.search(
        r"(?:或|至|/|~|还是|改成了)@|@(?:至|到|和|、|/|~)@|目标(?:、|至|到|和|或)@",
        edit.sub("目标", marked),
    ):
        return None
    hit = matches[0]
    index = marked.count("@", 0, hit.start())
    if values[index] != day:
        return None
    target_clause = re.split(r"[,。;!?]", marked[: hit.start()])[-1]
    if local:
        target_clause = re.sub(
            r"(?:那格)?(?:原本|原来|原先|原定|原计划|原写的|原来填的|原定在|原定是)(?=@)",
            "",
            target_clause,
        )
    if (
        local
        and re.search(r"从@$", target_clause)
        and re.search(
            r"(?:请|帮我|现在|直接|麻烦|把)[^,。;!?]{0,10}(?:更新|改|调整)[^,。;!?]{0,10}(?:计划|行程)[^,。;!?]{0,4},$",
            marked[: hit.start() - len(target_clause)],
        )
    ):
        target_clause = "请" + target_clause
    if not re.search(r"请|帮我|麻烦|替我|给我|现在|直接|把|将", target_clause):
        return None
    # 边界词出现在背景修饰语不够。动作的直接宾语仍须指向住宿边界。
    if not re.search(
        rf"(?:{cue})(?:的)?(?:入住|退房|住|第一天入住)?"
        r"(?:的)?(?:那天|这天|第一天|时间|日期|日子|日|那一天|这一天)?(?:从|由|原定|原来的?)?@?$",
        target_clause,
    ):
        return None
    if re.search(
        r"订单|票|航班|改签|备注|预订|预定|不|别|勿|没|禁止|拒绝|他人|说|问|想让|要求我",
        target_clause,
    ):
        return None
    # 对明确独立的订单和查询限制做范围核对，不能从未识别的分句截走否定。
    noun = (
        r"(?:任何)?(?:原有|现有|已订|已经订好|所有|已有|原|实际|真实|票和房这些)?"
        r"(?:预订|预定|预订记录|订单|机票|车票|酒店订单)"
    )
    protect = r"(?:别|不|不用|不要|勿)(?:改动|改|动|碰|更改|调整)"
    lock = re.compile(rf"(?:请|也|先|你)?(?:{noun}(?:都|一律|也)?{protect}|{protect}{noun})")
    if local:
        objects = rf"(?:{noun})(?:(?:和|、|与|及)(?:{noun}))?"
        ban = r"(?:别|不要|不|勿|不用|不必)(?:实际)?(?:动|改|碰|调整|操作|改动|取消|处理|更改)"
        lock = re.compile(
            rf"(?:请|你|也|更|先|千万)?(?:{objects}(?:一张|一个)?(?:也|都|一律)?{ban}|{ban}{objects})(?:了|啊)?"
        )
    checked: list[str] = []
    for part in re.split(r"[,。;!?]", marked):
        if local and re.fullmatch(
            r"(?:也|先|请|都)?(?:不|无需|不用|别|不必|不要)(?:再|帮我|给我|去)?(?:查|搜|排|订|安排|预订|下单|查找|查询)"
            r"(?:外部|任何|新的|酒店|活动|景点|消息|行程|路线|信息|资料|游玩|东西|房|票|攻略|日程|住宿|酒店和机票|宾馆|了){0,4}",
            part,
        ):
            continue
        if local and (
            re.search(r"改回|恢复原|请取消|还是按原|只照原|收回|不作变更|不用变更|不改了", part)
            or re.fullmatch(
                r"(?:请|先|就|都|帮我|原计划|一切|这次|那天|日期|行程|换城|入住|退房|现在|全部){0,4}(?:取消|照旧|保持原样|按原计划|按原定|维持原样|不变|不改|作罢|别改)(?:了|吧|哈)?",
                part,
            )
        ):
            return None
        if lock.fullmatch(part) or re.fullmatch(
            r"(?:也)?先别(?:查|搜)(?:资料|任何东西|信息|房|酒店|票)?", part
        ):
            continue
        checked.append(part)
    marked = ",".join(checked)
    target = edit.search(marked)
    if not target:
        return None
    if re.search(
        r"取消改期|取消调整|取消更改|取消改动|(?:保留原有|维持原有|不动原)(?:计划|日期|安排|行程)|"
        r"(?:计划|日期|行程|退房|入住|换城).{0,8}(?:和|与|以及|、|及).{0,6}(?:照旧|保持原样|不变|别改|别动)|"
        r"反悔|无效|更正|作废|撤单|撤消|收回|取消(?:刚才|前面|刚刚|上条|上面|原来|指令|请求|改动)|"
        r"(?:请求|改动|指令|这条|这次).{0,5}(?:作罢|算了|取消|别管)|不算数|别理|忽略|改变决定|"
        r"不是|而非|并非|算一算|再看看|先不|不变动|改变主意|别变|别调整|别碰|别执行|不落实|仅是|"
        r"不想|不要变|不允许|未授权|不可以|勿改|勿动|不要调整|不接受|不修改|不要更改|先放着|别操作|"
        r"别提交|不要提交|不许改|别做|不要执行|别更改|无需改|不必改|不需要改|等我|仅供|取消变更|"
        r"说过|他说|她说|说要|转告|要求我|改错|弄错|取消修改|暂停|先等等|暂缓|算错了|"
        r"不准|无须|禁止|不执行|不更改|不调整|不操作|别动手|不动了|别按|不改了|作罢|[或至到~/-]\d",
        marked,
    ):
        return None
    clauses = preview_clauses(marked, literals)
    if clauses is None:
        return None
    conflict_text = ",".join(clauses)
    if any(w in conflict_text for w in words["冲突"]):
        return None
    pos = 0
    for clause in re.split(r"[,。;!?]", marked):
        count = clause.count("@")
        if not count:
            continue
        if pos <= index < pos + count:
            if count > 1 and not (
                count == 2
                and index == pos + 1
                and values[pos] == current
                and not re.search(r"(?:从|由)@.+(?:从|由)$", target_clause)
            ):
                return None
        elif local:
            # 对背景不再匹配业务主题，重点拒绝另一个命令、另一目标或冲突的旧值。
            if re.search(
                r"帮我|请把|改成|改为|改到|改至|调到|挪到|再把|改回|另改|不对|定为|改一下|要改|改日|纠正|改动",
                clause,
            ):
                return None
            if any(d not in original for d in values[pos : pos + count]) and (
                re.search(
                    r"照旧|还是|原定|原来|不变|保留|如旧|另外|还有个|也行|或者|均可|备选", clause
                )
                or (re.search(cue, clause) and not _BACKGROUND_EVENT.search(clause))
                or re.fullmatch(r"(?:另一个|还有|就)?@(?:吧|呢)?", clause)
            ):
                return None
        elif re.search(
            r"(?:请|把|将|再|选|定在|定到|定为|设为|设在|换城日|决定|延到|延至|改回|"
            r"改[为成到至]|改期到|推迟到|提前到|改一下|移到|换成|挪|更新为|再改|另改|不对|错了)(?!了)",
            clause,
        ) or (
            any(d not in original for d in values[pos : pos + count])
            and not _BACKGROUND_EVENT.search(clause)
        ):
            return None
        pos += count
    return (
        marked[: target.end() - 1].replace("@", "#")
        + "@"
        + marked[target.end() :].replace("@", "#")
    )
