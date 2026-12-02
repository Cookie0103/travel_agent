"""只读向日市跨页样例。导航页引用稳定 Markdown 地址，未收录的词走段落 FTS5。"""

import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from functools import cache
from pathlib import Path

from backend.domain.catalog import Article, Source

ROOT = Path(__file__).resolve().parents[2] / "data" / "supplements" / "rurubu"
CITY = "向日市"
EDITION = "2019-07"
NAV = Path("导航") / "京都府" / CITY


def _connect() -> sqlite3.Connection:
    return sqlite3.connect((ROOT / "rurubu.sqlite").as_uri() + "?mode=ro&immutable=1", uri=True)


def load_passages() -> list[Article]:
    with closing(_connect()) as db:
        rows = db.execute(
            "SELECT title, body, address, print_page, source FROM paragraphs"
        ).fetchall()
    return [
        Article(
            article_id=f"rurubu:{EDITION}:{address.split('#')[1]}",
            city=CITY,
            title=f"{CITY} · {title}",
            text=body,
            category="guide",
            passage_address=address,
            print_page=page,
            source=Source(
                provider="rurubu",
                source_ref=url,
                content_version=EDITION,
                retrieved_at=datetime(2026, 12, 2, tzinfo=UTC),
                license="项目获准使用所附中文摘要",
                license_url="https://www.city.muko.kyoto.jp/soshiki/15/2643.html",
                attribution="《るるぶ特別編集 京都向日市》改订版，资料截至 2019 年 7 月底",
            ),
        )
        for title, body, address, page, url in rows
    ]


@cache
def _navigation() -> tuple[tuple[str, str, tuple[str, ...]], ...]:
    pages = []
    for filename in sorted((ROOT / NAV).glob("*.md")):
        markdown = filename.read_text(encoding="utf-8")
        paths = re.findall(r"\]\(([^)]+\.md)\#([\w-]+)\)", markdown)
        addresses = tuple(
            (filename.parent / path).resolve().relative_to(ROOT).as_posix() + "#" + anchor
            for path, anchor in paths
        )
        pages.append((filename.stem, filename.relative_to(ROOT).as_posix(), addresses))
    return tuple(pages)


def lookup(query: str) -> tuple[str, tuple[str, ...]]:
    """先按地点或主题读导航地址。FTS 的中文 trigram 允许从完整问句匹配三个字的术语。"""
    for name, path, addresses in _navigation():
        theme_question = name == "去哪看竹篱" and "竹林散步" in query
        if name in query or theme_question or (len(query) >= 2 and query in name):
            return path, addresses
    terms = dict.fromkeys(
        token[i : i + 3] for token in re.findall(r"\w+", query[:100]) for i in range(len(token) - 2)
    )
    if not terms:
        return "fts5", ()
    expression = " OR ".join(f'"{term}"' for term in terms)
    with closing(_connect()) as db:
        rows = db.execute(
            "SELECT address FROM paragraphs WHERE paragraphs MATCH ? ORDER BY rank, rowid",
            (expression,),
        ).fetchall()
    return "fts5", tuple(row[0] for row in rows)
