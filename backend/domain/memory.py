"""经用户确认的闭合偏好事实；来源核对不替模型做语义判断。"""

import re
import unicodedata
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

type MemoryKey = Literal[
    "pace",
    "transport",
    "lodging_type",
    "room_type",
    "smoking",
    "dietary",
    "interest",
    "avoid",
    "companion_pattern",
    "budget_style",
    "wake_time",
    "evening_end",
]
type MemoryScope = Literal["long_term", "trip"]
type MemoryStatus = Literal["proposed", "active", "rejected", "superseded", "deleted"]
type MemorySource = Literal["user_utterance", "manual", "migrated"]
ENUM_VALUES = {
    "pace": {"标准", "特种兵", "慢节奏"},
    "transport": {"walk", "transit", "taxi"},
    "lodging_type": {"hotel", "hostel", "ryokan", "apartment"},
    "room_type": {"private", "dorm", "capsule", "any"},
    "smoking": {"nonsmoking", "any"},
    "companion_pattern": {"solo", "couple", "family", "friends"},
    "budget_style": {"economy", "balanced", "premium"},
}
VALUE_GUIDE = (
    "; ".join(f"{key}: {', '.join(sorted(values))}" for key, values in ENUM_VALUES.items())
    + "; dietary/interest/avoid/wake_time/evening_end: 用户原意的简短文本，最多80字"
)
KEY_LABELS = {
    "pace": "旅行节奏",
    "transport": "交通偏好",
    "lodging_type": "住宿类型",
    "room_type": "房型",
    "smoking": "禁烟偏好",
    "dietary": "饮食",
    "interest": "兴趣",
    "avoid": "希望避免",
    "companion_pattern": "同行方式",
    "budget_style": "预算风格",
    "wake_time": "平时起床",
    "evening_end": "晚上结束",
}
SCALAR_KEYS = set(KEY_LABELS) - {"interest", "avoid"}
# 合并旅行条件卡覆盖四项单值默认；开放式兴趣另行逐条确认。
# 住宿类型/禁烟/床型/同行/首日到达/末日离开只对本次行程有效，服务端合并确认卡永不把它们提为长期。
LONG_TERM_ELIGIBLE: tuple[MemoryKey, ...] = ("pace", "wake_time", "evening_end", "transport")
TRIP_ONLY_PREFERENCES = ("lodging", "smoking", "bed", "companion", "arrival", "departure")
VALUE_LABELS = {
    "walk": "步行",
    "transit": "公共交通",
    "taxi": "出租车",
    "hotel": "酒店",
    "hostel": "青旅",
    "ryokan": "日式旅馆",
    "apartment": "公寓",
    "private": "独立房间",
    "dorm": "多人宿舍",
    "capsule": "胶囊",
    "any": "不限",
    "nonsmoking": "禁烟",
    "solo": "独自出行",
    "couple": "两人出行",
    "family": "家庭出行",
    "friends": "朋友同行",
    "economy": "节省",
    "balanced": "均衡",
    "premium": "舒适",
    "慢节奏": "比较轻松",
}


def normalize_quote(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).split())


def quote_matches(prompt: str, quote: str) -> bool:
    return bool(normalize_quote(quote)) and normalize_quote(quote) in normalize_quote(prompt)


def compact_quote(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).split())


def quote_source_valid(prompt: str, quote: str) -> bool:
    """可信当前用户文本：四字以上原文片段，或归一化后整条短回复。"""
    quoted, original = compact_quote(quote), compact_quote(prompt)
    return bool(quoted) and (
        quoted == original or (len(quoted) >= 4 and quote_matches(prompt, quote))
    )


class MemoryOperation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)
    op: Literal["ADD", "UPDATE", "INVALIDATE"]
    key: MemoryKey
    value: str | None = Field(default=None, min_length=1, max_length=80, description=VALUE_GUIDE)
    scope: MemoryScope = "long_term"
    quote: str = Field(
        min_length=1,
        max_length=200,
        description="仅引用本轮用户原话：NFKC去空白后至少4字，或等于本轮整条短回复；"
        "过短片段请改用更完整原话重新提议，不向用户报错或追问",
    )
    target_fact_id: UUID | None = None

    @model_validator(mode="after")
    def valid_operation(self) -> "MemoryOperation":
        if (self.op == "ADD") != (self.target_fact_id is None):
            raise ValueError("更新/失效须提供目标，ADD不能指定目标")
        if self.op != "INVALIDATE" and self.value is None:
            raise ValueError("ADD/UPDATE须有值")
        if (
            self.value is not None
            and self.key in ENUM_VALUES
            and self.value not in ENUM_VALUES[self.key]
        ):
            raise ValueError("此key不接受该值")
        return self


# 校验完整来源句。截掉主语或存储限制的引用本身并不构成个人偏好的证据。
_REFUSE_MEMORY = re.compile(
    r"(?:(?<![特区分识告类])别|不要|不许|不准|不用|无需|不希望|禁止)[^,。!;?]{0,12}"
    r"(?:记住|记下|记入|记到|记成|记录|写入|保存|存入|存成|存进|当作|当成|算作|作为.{0,4}偏好|[记存](?=[。!,;?]|$))"
    r"|(?:不是|不代表|别算).{0,4}我(?:本人)?的?(?:偏好|喜好|爱好|兴趣)"
    r"|(?:说的是|指的是)(?:我|我的)?(?:同事|朋友|同伴|家人|[他她])|我(?:自己)?没(?:有)?这(?:个)?(?:偏好|喜好|爱好|兴趣)"
)
_OTHER_PERSON = re.compile(
    r"(?:同事|同行者?|朋友|同伴|旅伴|家人|父母|爸妈|爸爸|妈妈|老婆|丈夫|妻子|孩子|同学|客户|导游|[他她]们?)"
    r"(?:的?(?:兴趣|偏好|喜好))?(?:一直|平时|一般|通常|也|更|很|不|都|最|特别)*"
    r"(?:说|爱|想|喜欢|偏好|习惯|钟爱|讨厌|不想|倾向)"
)
_PERSONAL_GROUP = re.compile(r"我(?:和|跟|与)(?:同事|朋友|家人|父母|爸妈|孩子|同伴|同学)(?:一起)?")
_REPORTED = re.compile(
    r'["“”「」『』]|(?:假如|如果|假设|转述|的原话|原话(?:是|如下|为|:)|比如|例如)'
)


_NEW_SUBJECT = re.compile(
    r"(?:^|[。!;,?])(?:但|不过|而)?(?=我(?:本人|自己|们|平时|一般|通常|一直|更|不|喜|爱|习惯|想|和|与))"
)
_QUOTATION = re.compile(r'“[^”]*”|「[^」]*」|『[^』]*』|"[^"]*"')


# 通用拒存指令作用于同一条消息，包括后续的新主语。限定某个具体事实或
# 否定他人偏好归属的指令仍在各自的上下文判断，避免误伤独立的本人陈述。
_STORAGE_COMMAND = re.compile(
    r"(?:请|麻烦)?(?:我(?:自己|本人)?)?(?:你)?(?:先)?(?:别|不要|不许|不准|不用|无需|不希望|禁止)"
    r"(?:你)?(?:给我|帮我)?(?:再|自动|长期)?(?:记住|记录|记下来|写入|保存|存入|记|存)"
    r"(?:(?:我的?|本人的?)?(?:任何|全部|所有)?(?:个人|旅行|旅游|出行|长期)?"
    r"(?:偏好|喜好|爱好|兴趣|信息|资料|数据|习惯))?(?:了)?"
)


def _forward_refusal(prefix: str) -> bool:
    clauses = re.split(r"[,。!;?:]", prefix.rstrip(",。!;?但而不过"))
    return any(_STORAGE_COMMAND.fullmatch(c) for c in clauses) or bool(
        re.search(r"这句话|这条|下面|以下|接下来", clauses[-1])
        and _REFUSE_MEMORY.search(clauses[-1])
    )


def _personal_context(text: str, quote: str) -> bool:
    """不能借截短引用去掉第三方主语，也不能让引号里的“我”切换归属。"""
    # “但我不希望你保存”指向上一事实，不能被“我”切到下一段。
    boundaries = [
        m.end()
        for m in _NEW_SUBJECT.finditer(text)
        if not _REFUSE_MEMORY.match(re.sub(r"^我(?:自己|本人|们)?", "", text[m.end() :]))
    ]
    hits = list(re.finditer(re.escape(quote), text))
    if not hits:
        return False
    for hit in hits:
        if any(m.start() < hit.end() and m.end() > hit.start() for m in _QUOTATION.finditer(text)):
            return False
        start = max((i for i in boundaries if i <= hit.start()), default=0)
        end = next((i for i in boundaries if i >= hit.end()), len(text))
        part = text[start:end]
        # 后续句的第三方主语不能否定此前独立的本人偏好，但后续拒存仍需生效。
        tail = re.search(r"[,。!;?]", text[hit.end() : end])
        finish = hit.end() + tail.start() if tail else end
        context = _PERSONAL_GROUP.sub("我们", text[start:finish])
        if (
            _REFUSE_MEMORY.search(part)
            or (start and _forward_refusal(text[:start]))
            or _OTHER_PERSON.search(context)
            or _REPORTED.search(context)
        ):
            return False
    return True


def refuses_memory(text: str) -> bool:
    return bool(_REFUSE_MEMORY.search(compact_quote(text)))


def allows_personal_proposal(sources: list[str], operation: MemoryOperation) -> bool:
    """长期新增和更新要求原话属于本人。负面偏好与拒绝存储分别处理。"""
    if operation.op == "INVALIDATE" or operation.scope != "long_term":
        return True
    quote = compact_quote(operation.quote)
    # 跨轮新增必须有本轮明确指代，不能借无关问句重提旧偏好。
    if not sources or not (
        quote_source_valid(sources[-1], operation.quote)
        or re.fullmatch(
            r"(?:以后|请|就|按|把|帮我|麻烦你)*(?:刚才|上面|之前|前面|上次|那条|上条|刚说)"
            r"(?:说的|提的|的|那个|那条|那句|偏好|就|帮我|请|要|给我)*(?:记下来|记下|记住|保存|作为偏好)(?:吧|了)?[。!]*",
            compact_quote(sources[-1]),
        )
    ):
        return False
    for text in reversed(sources):
        full = compact_quote(text)
        if quote_source_valid(text, operation.quote):
            return _personal_context(full, quote)
        if _REFUSE_MEMORY.search(full):
            return False
    return False


class MemoryProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    ops: tuple[MemoryOperation, ...] = Field(min_length=1, max_length=5)


class MemoryFactView(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    fact_id: UUID
    key: MemoryKey
    value: str | None
    scope: MemoryScope
    session_id: UUID | None
    status: MemoryStatus
    source: MemorySource
    source_run_id: UUID | None
    evidence_quote: str
    valid_from: AwareDatetime | None
    invalidated_at: AwareDatetime | None
    superseded_by: UUID | None
    last_confirmed_at: AwareDatetime | None
    created_at: AwareDatetime
