"""实际导航链接、中文 FTS5 和原文锚点应落在同一段，主题另指广场。"""

from backend.adapters.rurubu import ROOT, load_passages, lookup

PATH = "原文/京都向日市改订版/竹篱.md"


def test_navigation_and_full_text_resolve_to_identical_passage_addresses() -> None:
    walk, plaza = PATH + "#take-no-michi", PATH + "#take-no-hiroba"
    assert lookup("竹の径有什么看点") == ("导航/京都府/向日市/竹の径.md", (walk,))
    assert lookup("在向日市去哪看竹篱") == ("导航/京都府/向日市/去哪看竹篱.md", (walk, plaza))
    assert lookup("向日市的竹林散步看什么") == ("导航/京都府/向日市/去哪看竹篱.md", (walk, plaza))
    assert lookup("古墳垣在哪个景点能看到") == ("fts5", (walk,))
    assert lookup("想比较外形，广场展示了什么") == ("fts5", (plaza,))
    assert lookup("火山缆车") == ("fts5", ())
    original = (ROOT / PATH).read_text(encoding="utf-8")
    for passage in load_passages():
        assert passage.passage_address is not None
        _, anchor = passage.passage_address.split("#")
        paragraph = original.split(f'<a id="{anchor}"></a>')[1].split("<a id=")[0]
        assert passage.text in paragraph
        assert passage.print_page == 2 and passage.source.source_ref in original
