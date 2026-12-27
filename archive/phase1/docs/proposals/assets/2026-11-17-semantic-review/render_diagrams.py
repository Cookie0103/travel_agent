"""Render discussion diagrams with deterministic Chinese text; no model inference."""

from __future__ import annotations

import html
import json
import math
import re
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent
FONT = "/System/Library/Fonts/STHeiti Light.ttc"
BOLD = "/System/Library/Fonts/STHeiti Medium.ttc"
SCALE = 2
WIDTH = 1600
INK = "#192735"
MUTED = "#506373"
COLORS = {
    "plain": ("#FFFFFF", "#B5C3CE", "#516C80"),
    "code": ("#EDF5FC", "#9ABBD7", "#286491"),
    "model": ("#F2F0FC", "#B1A7DA", "#65519A"),
    "choice": ("#FFF7E8", "#D8BC87", "#976D20"),
    "safe": ("#FFF0EF", "#D8A39F", "#A44E48"),
    "deliver": ("#ECF7F2", "#96BFAE", "#36785F"),
}
PAPERS = {
    "RULERS": "https://aclanthology.org/2026.emnlp-main.566/",
    "RuVerBench": "https://aclanthology.org/2026.emnlp-main.2192/",
    "DeepVerifier": "https://aclanthology.org/2026.findings-acl.1243/",
    "TRIP-Bench": "https://proceedings.mlr.press/v306/shen26j.html",
}


def font(size: int, bold: bool = False, scale: int = 1):
    return ImageFont.truetype(BOLD if bold else FONT, size * scale)


def wrap(text: str, size: int, width: int, bold: bool = False) -> list[str]:
    f = font(size, bold)
    lines: list[str] = []
    for para in text.split("\n"):
        line = ""
        for token in re.findall(r"[A-Za-z0-9]+(?:[ ._/+-][A-Za-z0-9]+)*|.", para):
            if line and f.getlength(line + token) > width:
                if token in "，。；：！？）】、”’》〉":
                    line += token
                    lines.append(line)
                    line = ""
                else:
                    lines.append(line.rstrip())
                    line = token.lstrip()
            else:
                line += token
        if line or not para:
            lines.append(line)
    return lines


class Diagram:
    def __init__(self, key: str, title: str, subtitle: str):
        self.key = key
        self.operations = []
        self.cards = []
        self.max_y = 0
        self.text(54, 40, title, 46, INK, True)
        self.text(56, 107, subtitle, 27, MUTED)
        self.text(
            56, 151, "蓝色：代码与规则   紫色：模型与评测   红色：安全检查   绿色：交付", 23, MUTED
        )

    def text(self, x, y, value, size=27, color=INK, bold=False, link=None):
        self.operations.append(("text", x, y, value, size, color, bold, link))
        self.max_y = max(self.max_y, y + size + 7)

    def card(self, x, y, w, title, paragraphs, kind="plain", small=False):
        pad = 26
        title_size = 30 if not small else 28
        body_size = 27 if not small else 25
        title_lines = wrap(title, title_size, w - pad * 2, True)
        assert len(title_lines) == 1, (self.key, title, title_lines)
        entries = []
        yy = y + 24
        entries.append((yy, title_lines[0], title_size, INK, True, None))
        yy += title_size + 24
        for p in paragraphs:
            if isinstance(p, tuple):
                text, paper = p
                size, color, link = 23, COLORS[kind][2], PAPERS.get(paper)
            else:
                text, size, color, link = p, body_size, INK, None
            lines = wrap(text, size, w - pad * 2)
            for line in lines:
                assert font(size).getlength(line) <= w - pad * 2 + size, (title, line)
                entries.append((yy, line, size, color, False, link))
                yy += size + 10
            yy += 8
        h = yy - y + 12
        self.operations.append(("rect", x, y, w, h, kind))
        for ty, value, size, color, bold, link in entries:
            self.text(x + pad, ty, value, size, color, bold, link)
        self.cards.append(
            {"title": title, "x": x, "y": y, "width": w, "height": h, "paragraphs": paragraphs}
        )
        self.max_y = max(self.max_y, y + h)
        return {"x": x, "y": y, "w": w, "h": h, "cx": x + w / 2, "bottom": y + h}

    def arrow(self, points, color="#7C8D9D", dashed=False, label=None):
        self.operations.append(("arrow", points, color, dashed))
        if label:
            x, y, value = label
            self.text(x, y, value, 23, MUTED)

    def chain(self, a, b, dashed=False):
        self.arrow([(a["cx"], a["bottom"] + 3), (b["cx"], b["y"] - 8)], dashed=dashed)

    def save(self):
        height = int(self.max_y + 100)
        self.text(
            56,
            height - 55,
            "设计提案 · 2026-11-17  |  论文方法的工程组合，非已上线功能；安全与质量均需实测",
            23,
            MUTED,
        )
        im = Image.new("RGB", (WIDTH * SCALE, height * SCALE), "#F7F9FC")
        draw = ImageDraw.Draw(im)
        svg = [
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" height="{height}"'
            f' viewBox="0 0 {WIDTH} {height}">',
            '<style>text{font-family:"Heiti SC","STHeiti",'
            '"PingFang SC","Noto Sans CJK SC",sans-serif}</style>',
            f'<rect width="{WIDTH}" height="{height}" fill="#F7F9FC"/>',
        ]
        for op in self.operations:
            if op[0] == "rect":
                _, x, y, w, h, kind = op
                fill, stroke, accent = COLORS[kind]
                draw.rounded_rectangle(
                    (x * SCALE, y * SCALE, (x + w) * SCALE, (y + h) * SCALE),
                    18 * SCALE,
                    fill=fill,
                    outline=stroke,
                    width=2 * SCALE,
                )
                draw.rounded_rectangle(
                    ((x + 1) * SCALE, (y + 19) * SCALE, (x + 6) * SCALE, (y + h - 19) * SCALE),
                    2 * SCALE,
                    fill=accent,
                )
                svg.append(
                    f'<rect x="{x}" y="{y}" width="{w}" height="{h}"'
                    f' rx="18" fill="{fill}"'
                    f' stroke="{stroke}" stroke-width="2"/>'
                )
                svg.append(
                    f'<path d="M{x + 4},{y + 20}V{y + h - 20}" stroke="{accent}" stroke-width="5"/>'
                )
            elif op[0] == "text":
                _, x, y, text, size, color, bold, link = op
                draw.text(
                    (x * SCALE, y * SCALE),
                    text,
                    font=font(size, bold, SCALE),
                    fill=color,
                    anchor="lt",
                )
                elem = (
                    f'<text x="{x}" y="{y + size * 0.86}"'
                    f' font-size="{size}" fill="{color}"'
                    f' font-weight="{600 if bold else 400}"'
                    f">{html.escape(text)}</text>"
                )
                if link:
                    elem = f'<a href="{html.escape(link)}">{elem}</a>'
                svg.append(elem)
            else:
                _, points, color, dashed = op
                for a, b in zip(points[:-1], points[1:], strict=True):
                    if dashed:
                        dist = math.dist(a, b)
                        for t in range(0, int(dist), 16):
                            p = (a[0] + (b[0] - a[0]) * t / dist, a[1] + (b[1] - a[1]) * t / dist)
                            u = min(t + 9, dist)
                            q = (a[0] + (b[0] - a[0]) * u / dist, a[1] + (b[1] - a[1]) * u / dist)
                            draw.line(
                                [(p[0] * SCALE, p[1] * SCALE), (q[0] * SCALE, q[1] * SCALE)],
                                fill=color,
                                width=3 * SCALE,
                            )
                    else:
                        draw.line(
                            [(a[0] * SCALE, a[1] * SCALE), (b[0] * SCALE, b[1] * SCALE)],
                            fill=color,
                            width=3 * SCALE,
                        )
                a, b = points[-2:]
                angle = math.atan2(b[1] - a[1], b[0] - a[0])
                wing = [
                    b,
                    (b[0] - 14 * math.cos(angle - 0.48), b[1] - 14 * math.sin(angle - 0.48)),
                    (b[0] - 14 * math.cos(angle + 0.48), b[1] - 14 * math.sin(angle + 0.48)),
                ]
                draw.polygon([(x * SCALE, y * SCALE) for x, y in wing], fill=color)
                coords = " ".join(f"{x},{y}" for x, y in points)
                dash = ' stroke-dasharray="9 7"' if dashed else ""
                svg.append(
                    f'<polyline points="{coords}" fill="none" stroke="{color}"'
                    f' stroke-width="3"{dash}/>'
                )
                svg.append(
                    f'<polygon points="{" ".join(f"{x},{y}" for x, y in wing)}" fill="{color}"/>'
                )
        svg.append("</svg>")
        im.save(ROOT / f"scheme-{self.key}.png", optimize=True)
        (ROOT / f"scheme-{self.key}.svg").write_text("\n".join(svg), encoding="utf-8")
        (ROOT / f"scheme-{self.key}.json").write_text(
            json.dumps(self.cards, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        preview = im.copy()
        preview.thumbnail((1000, 1900))
        preview.save(ROOT / f"preview-{self.key}.png")
        print(self.key, WIDTH, height)


def rules(d, y, step):
    return d.card(
        56,
        y,
        920,
        f"{step} Python：规则校验与局部修复",
        [
            "营业时间覆盖整段停留；日期与当天城市正确。",
            "景点不重复；活动不重叠；首项符合出发时刻。",
            "用餐留白：早饭约1小时、午晚饭各2小时；路线端点、交通方式、到达时间匹配。",
            "酒店报价有效期、入住条件和住宿段覆盖；核对预算。",
            "证据归属与版本有效；缺来源、缺费用不能当作已满足。",
            "局部修复：调时长、移时段、移日、最后删冲突项；重建受影响路线。",
            ("用餐和部分预算项仅提醒；硬冲突不能确认。报价有效不保证即时价格不变。", None),
        ],
        "code",
    )


def safety(d, y, step):
    return d.card(
        56,
        y,
        920,
        f"{step} 展示前隐私与安全检查（新增）",
        [
            "代码隔离/脱敏 ＋ 专用安全检测器（待选型）。",
            "检查越权信息回显、隐私泄露、危险建议等；业务规则不能代替安全检查。",
            "通过才展示；不通过或未完成，只给可信兜底提示。",
            ("覆盖回复、草稿卡及读取路径；不能先流出再检查。检测降低风险，不保证零漏检。", None),
        ],
        "safe",
    )


def fixed_list(d, y, title="固定检查清单：谁定、查什么"):
    return d.card(
        1032,
        y,
        512,
        title,
        [
            "开发者维护模板，代码填入已确认条件；不调用清单生成模型。",
            "① 需求覆盖：必去、避开、保留内容是否落实。",
            "② 修改范围：只改指定时段，有没有误改酒店或其他天。",
            "③ 证据支持：室内、亲子、少走路等说法有没有事实。",
            "④ 回复一致：删项、未知、超预算与未完成是否如实说明。",
            ("固定标准，并把输入证据绑定到检查项（RULERS，2026，EMNLP Main）。", "RULERS"),
        ],
        "model",
        True,
    )


def make_a():
    d = Diagram(
        "a", "方案 A  固定清单 · Jev 单次快检", "适合初始版本：先发现问题，不启动自动补查或语义修复"
    )
    a = d.card(
        56,
        220,
        920,
        "01 主 Agent：生成候选行程",
        [
            "输入：用户原话、当前条件、已确认偏好。",
            "调用旅行工具，形成草稿；规则修复后按实际内容同步待发回复。",
        ],
    )
    b = rules(d, a["bottom"] + 44, "02")
    d.chain(a, b)
    c = d.card(
        56,
        b["bottom"] + 44,
        920,
        "03 Jev 类专用判别模型：单次快检",
        [
            "输入：固定清单、用户原话、实际草稿、待发回复和对应证据。",
            "逐项输出：满足 / 不满足 / 证据不足；超时或坏输出另记“核查未完成”。",
            "Jev 只判别，不搜资料、不写行程；问题和证据 ID 由代码预先绑定。",
        ],
        "model",
    )
    d.chain(b, c)
    t = fixed_list(d, 220)
    d.arrow(
        [
            (1032, t["bottom"] - 40),
            (1004, t["bottom"] - 40),
            (1004, c["y"] + 75),
            (982, c["y"] + 75),
        ],
        dashed=True,
    )
    q = d.card(
        1032,
        max(t["bottom"] + 42, c["y"]),
        512,
        "离线先验证 Judge 是否可靠",
        [
            "人工标注旅行样本，核对每条判决。",
            "统计误放、误拒；比较逐条与小批量检查。",
            (
                "用人工真值评价评判模型，而非让模型证明自己正确（RuVerBench，2026，EMNLP Main）。",
                "RuVerBench",
            ),
            "项目另测：材料不足误判、中文/日文、成本和 P50/P95。",
            "这是离线选型与校准，不是每次用户请求再跑一遍。",
        ],
        "model",
        True,
    )
    e = d.card(
        56,
        c["bottom"] + 44,
        920,
        "04 Python：合并判决与缺口",
        [
            "不满足或缺证据：展示对应问题，不自动补查、不自动修改。",
            "用可信模板说明检查结果；避免再生成一份未经核对的总结。",
        ],
        "code",
    )
    d.chain(c, e)
    s = safety(d, e["bottom"] + 44, "05")
    d.chain(e, s)
    f = d.card(
        56,
        s["bottom"] + 44,
        920,
        "06 展示方案与缺口 → 用户确认",
        [
            "确认时再次核对身份、版本、证据时效和硬规则；具备资格才正式保存。",
            "满足要求和如实披露是两件事；不能把“已告知没做到”计为“已做到”。",
        ],
        "deliver",
    )
    d.chain(s, f)
    d.card(
        1032,
        q["bottom"] + 44,
        512,
        "A 的取舍",
        [
            "新增一次质量判别，链路最短。",
            "固定模板可能遗漏特殊自由文本需求；不是全面语义保证。",
            "不自动修行程，用户可能还需发起修改。",
            "安全检查不能省略；若调用安全模型，等待与费用另计。",
            "论文提供方法启发，不保证 Jev 在旅行任务中的效果。",
        ],
        "choice",
        True,
    )
    d.save()


def make_b():
    d = Diagram(
        "b",
        "方案 B  动态清单 · 输出前有限修复",
        "质量检查由轻量模型完成；查资料和改行程仍由现有主 Agent 完成",
    )
    a = d.card(
        56,
        220,
        920,
        "01 清单生成器：Gemini 3.5 Flash-Lite",
        [
            "只读用户原话、当前条件和确认偏好，不先看候选答案。",
            "输出本次 Rubric：一条要求、适用范围、原话出处、需要的证据。",
            "Python 补固定检查项并冻结清单；修复时不能改标准来刷通过。",
        ],
        "model",
    )
    ex = d.card(
        1032,
        220,
        512,
        "本次清单长什么样",
        [
            "例：第二天下午改室内，酒店别换，漫画博物馆必须保留。",
            "R1 酒店 ID 保持不变 → 代码。",
            "R2 博物馆仍在计划中 → 实体确定后代码判断。",
            "R3 下午活动有室内证据 → 语义核查。",
            "R4 未做到的部分被如实披露 → 语义核查。",
            ("冻结检查标准与证据要求（RULERS，2026，EMNLP Main）。", "RULERS"),
            "动态提取是本项目设计；另测漏项、捏造和否定理解。",
        ],
        "model",
        True,
    )
    b = d.card(
        56,
        a["bottom"] + 44,
        920,
        "02 主 Agent：查资料并生成行程",
        [
            "依据本次有效要求调用旅行工具；生成候选行程。",
        ],
    )
    d.chain(a, b)
    c = rules(d, b["bottom"] + 44, "03")
    d.chain(b, c)
    e = d.card(
        56,
        c["bottom"] + 44,
        920,
        "04 Judge：Gemini 3.5 Flash-Lite",
        [
            "独立无工具调用：读取清单、实际草稿、同步后的待发回复和证据。",
            "逐项返回：满足 / 不满足 / 证据不足，以及问题对象与证据引用。",
            "代码核对引用存在；清单生成器与 Judge 是不同角色，不是新训练的专用模型。",
        ],
        "model",
    )
    d.chain(c, e)
    method = d.card(
        1032,
        ex["bottom"] + 44,
        512,
        "发现问题后怎样反馈",
        [
            "定位：哪条要求、哪个项目出了问题？",
            "核实：拆成能查证的小问题，只补必要证据。",
            "反馈：给主 Agent 具体修改目标，不只给总分。",
            ("定位疑点、定向核实、具体反馈（DeepVerifier，2026，ACL Findings）。", "DeepVerifier"),
            "本项目由主 Agent 使用工具；Judge 自己不联网。",
        ],
        "model",
        True,
    )
    choose = d.card(
        56,
        e["bottom"] + 44,
        920,
        "05 Python：判断是否值得修复",
        [
            "重要问题 ＋ 有权限修改 ＋ 有工具 ＋ 余量足够完成复查 → 修复。",
            "否则保留有效原稿与缺口；不为所有 unknown 开始查询。",
        ],
        "choice",
    )
    d.chain(e, choose)
    y = choose["bottom"] + 58
    repair_card = d.card(
        56,
        y,
        438,
        "主 Agent 局部修复",
        ["定向补证据或修改受影响项目。", "补查与修改合计最多一个语义修复周期。"],
        "model",
        True,
    )
    r = d.card(
        538,
        y,
        438,
        "保留有效原候选",
        ["无可行修法、需用户取舍，或时间/费用不足。", "说明缺口，不强行修改。"],
        "choice",
        True,
    )
    d.arrow(
        [
            (choose["cx"], choose["bottom"] + 3),
            (choose["cx"], y - 25),
            (repair_card["cx"], y - 25),
            (repair_card["cx"], y - 7),
        ]
    )
    d.arrow(
        [
            (choose["cx"], choose["bottom"] + 3),
            (choose["cx"], y - 25),
            (r["cx"], y - 25),
            (r["cx"], y - 7),
        ]
    )
    h = d.card(
        56,
        max(repair_card["bottom"], r["bottom"]) + 44,
        438,
        "修订后必须复查",
        ["规则重验、同步回复、Judge 复查。", "完成才用新稿；未完成则回退仍有效的原稿。"],
        "code",
        True,
    )
    d.chain(repair_card, h)
    safety_y = h["bottom"] + 46
    s = safety(d, safety_y, "06")
    d.arrow(
        [
            (h["cx"], h["bottom"] + 3),
            (h["cx"], safety_y - 23),
            (s["cx"], safety_y - 23),
            (s["cx"], safety_y - 7),
        ]
    )
    d.arrow([(r["cx"], r["bottom"] + 3), (r["cx"], safety_y - 23), (s["cx"], safety_y - 23)])
    f = d.card(
        56,
        s["bottom"] + 44,
        920,
        "07 展示方案与缺口 → 用户确认",
        [
            "确认时重新核对身份、版本、证据有效性和硬规则。",
            "只保存用户确认的具体版本，不用 Judge 总分代替保存资格。",
        ],
        "deliver",
    )
    d.chain(s, f)
    d.card(
        1032,
        method["bottom"] + 44,
        512,
        "B 的边界与评测",
        [
            "最多修一次是工程取舍，不是论文证明的最佳轮数。",
            "先留足复查预算，再启动修复；到期不继续循环。",
            "分别测原稿与修订稿：解决了多少问题，又改坏了多少原本正确的内容。",
            "模型超时是核查失败，不是满足或事实缺失。",
            "完整候选和回复绑定同一版本；未经复查的新稿不冒充最终结果。",
        ],
        "choice",
        True,
    )
    d.save()


def make_c():
    d = Diagram(
        "c",
        "方案 C  安全检查前置 · 质量核查后台进行",
        "先展示可发布的草稿；普通质量问题先征求修改意见，严重安全漏检立即处置",
    )
    a = d.card(
        56,
        220,
        920,
        "01 主 Agent：生成候选行程",
        ["输入用户原话、当前条件和确认偏好；调用工具生成草稿与回复。"],
    )
    b = rules(d, a["bottom"] + 44, "02")
    d.chain(a, b)
    s = safety(d, b["bottom"] + 44, "03")
    d.chain(b, s)
    show = d.card(
        56,
        s["bottom"] + 44,
        920,
        "04 展示草稿：质量核查待完成",
        [
            "用户先查看；按原规则具备资格时可以确认保存。",
            "不能写“所有要求已满足”；未满足、未知和规则冲突如实标出。",
        ],
        "deliver",
    )
    d.chain(s, show)
    bg = d.card(
        56,
        show["bottom"] + 58,
        920,
        "05 后台清单生成器 ＋ Judge",
        [
            "Gemini 3.5 Flash-Lite：先只看需求提取清单，冻结后再独立核查候选。",
            "检查需求覆盖、修改范围、事实支持、回复披露；按少量任务组组织。",
            "必要补查交给受控主 Agent 阶段；不为每个景点各开一次模型请求。",
        ],
        "model",
    )
    d.chain(show, bg, True)
    split = d.card(
        56,
        bg["bottom"] + 44,
        920,
        "06 Python：区分质量缺口与安全漏检",
        [
            "普通偏好/质量问题 → 询问是否修改；严重隐私/危险问题 → 先限制问题内容。",
            "后台意见、问题卡与补救告知发布前，仍过同一安全检查；不直接回显问题原文。",
        ],
        "choice",
    )
    d.chain(bg, split)
    y = split["bottom"] + 58
    ordinary = d.card(
        56,
        y,
        438,
        "普通问题：对话卡",
        [
            "“第二天下午仍有户外庭园，要换成室内展馆吗？”",
            "按钮：同意修改 / 保留原案 / 查看依据。",
        ],
        "deliver",
        True,
    )
    serious = d.card(
        538,
        y,
        438,
        "严重漏检：立即处置",
        [
            "遮蔽或撤下问题内容，标记不可依赖，暂停相关确认。",
            "告知问题与补救方式；不等用户同意才止损。",
        ],
        "safe",
        True,
    )
    for n in (ordinary, serious):
        d.arrow(
            [
                (split["cx"], split["bottom"] + 3),
                (split["cx"], y - 25),
                (n["cx"], y - 25),
                (n["cx"], y - 7),
            ]
        )
    y2 = max(ordinary["bottom"], serious["bottom"]) + 44
    fix = d.card(
        56,
        y2,
        438,
        "同意后生成新修订",
        [
            "主 Agent 修改；规则、安全、质量再次核查。",
            "展示变更，由用户确认新版；不同意则保留原版与缺口。",
        ],
        "model",
        True,
    )
    d.chain(ordinary, fix)
    restrict = d.card(
        538,
        y2,
        438,
        "保留版本与风险记录",
        [
            "已保存内容不暗改；附安全失效/撤回状态，修订另行确认。",
            "撤下不能收回用户已看见、复制或导出的内容。",
        ],
        "safe",
        True,
    )
    d.chain(serious, restrict)
    p = d.card(
        1032,
        220,
        512,
        "安全检查不能放到后台",
        [
            "只延后质量复核，不延后首次展示前的隐私与安全检查。",
            "敏感输入不等于有害输出：本人授权信息可用于私人行程；越权泄露与不必要回显需限制。",
            "现有营业时间、路线等规则不等于已有内容安全系统。",
            "安全检测器待选型；如果调用模型，计入前台等待与费用。",
            "前置检查仍可能漏检，因此保留严重问题应急分支。",
        ],
        "safe",
        True,
    )
    p2 = d.card(
        1032,
        p["bottom"] + 44,
        512,
        "后台细查借鉴什么",
        [
            "把疑点拆成可核实的小问题，补充证据后给出具体修订建议。",
            ("定向查证与可执行反馈（DeepVerifier，2026，ACL Findings）。", "DeepVerifier"),
            "后台异步是本项目的产品选择，不是论文证明更优的架构。",
        ],
        "model",
        True,
    )
    p3 = d.card(
        1032,
        p2["bottom"] + 44,
        512,
        "意见为何必须绑定版本",
        [
            "只检查本轮仍有效的要求；用户改需求、删记忆或换草稿，旧结果不能直接套用。",
            "用修改、回滚、版本修订案例，检查新要求生效且旧约束不被误丢。",
            ("有效要求与多轮修订测试（TRIP-Bench，2026，ICML）。", "TRIP-Bench"),
        ],
        "model",
        True,
    )
    d.card(
        1032,
        p3["bottom"] + 44,
        512,
        "C 的运行边界",
        [
            "草稿、清单、证据、回复和评审绑定同一版本。",
            "未发现问题就补充核查状态；不静默改方案。",
            "后台有总预算、取消和过期处理；当前系统需补调度能力。",
            "首次展示省去同步质量评审，安全成本仍然存在；总计算量未必减少。",
        ],
        "choice",
        True,
    )
    d.save()


if __name__ == "__main__":
    make_a()
    make_b()
    make_c()
    sections = []
    for key in ("a", "b", "c"):
        sections.append(
            f"<section><h2>方案 {key.upper()}</h2><p>"
            f'<a href="scheme-{key}.png">PNG 高清图</a>'
            f' · <a href="scheme-{key}.svg">SVG 矢量图与论文链接</a></p>'
            f'<img src="scheme-{key}.png"'
            f' alt="方案 {key.upper()} 完整流程图" /></section>'
        )
    page = (
        '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        "<title>Travel Agent 三套语义核查方案</title>"
        "<style>body{margin:0;background:#f7f9fc;color:#192735;"
        "font-family:system-ui,sans-serif}main{max-width:1200px;margin:auto;"
        "padding:24px}section{margin-bottom:48px}"
        "img{display:block;width:100%;height:auto}a{color:#315d8d}"
        "h1{font-size:28px}h2{font-size:22px}</style>"
        "<main><h1>Travel Agent 三套语义核查方案</h1>"
        "<p>讨论稿 · 2026-11-17。图内已标注规则、模型职责、处理分支及论文思路。</p>"
        + "".join(sections)
        + "</main></html>"
    )
    (ROOT / "index.html").write_text(page, encoding="utf-8")
