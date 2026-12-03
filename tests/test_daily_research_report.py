"""Synthetic layout fixtures, never presented as scientific findings."""

import json
import zipfile
from copy import deepcopy
from pathlib import Path

import pytest
from PIL import Image

from devtools.daily_research_publication import (
    LARK_POST_REQUEST_BYTES,
    post_contents,
    request_bytes,
)
from devtools.daily_research_report import brief_markdown, render_markdown, write_bundle


@pytest.fixture
def saved(tmp_path):
    body = tmp_path / "body.md"
    body.write_text("SYNTHETIC evidence for layout tests only.", encoding="utf-8")
    image = tmp_path / "original.png"
    Image.new("RGB", (24, 16), "white").save(image)
    candidate = {
        "title": "Synthetic layout article",
        "url": "https://example.org/paper",
        "version": "v2",
        "reads": [{"path": str(body), "version": "v2", "images": [str(image)]}],
    }
    card = {
        "tldr": "Synthetic conclusion.",
        "problem": "Synthetic problem.",
        "prior_gap": "Synthetic gap.",
        "intuition": "Synthetic intuition.",
        "method": ["Synthetic method."],
        "takeaways": ["Synthetic takeaway."],
        "experiments": [
            {
                "question": "Synthetic question.",
                "setup": "Synthetic setup.",
                "result": "Synthetic result.",
            }
        ],
        "limitations": ["Synthetic limitation."],
        "relations": [
            {"topic": "topic-a", "reason": "Synthetic association.", "action": "浏览"}
        ],
        "key_figure": {
            "path": str(image),
            "url": "https://example.org/fig.png",
            "figure": "Figure 2",
            "page": 3,
            "caption": "合成布局测试图片，不能作为科研证据。",
            "verified": True,
        },
    }
    item = {
        "candidate_id": "one",
        "read_level": "body_and_figures",
        "focus": True,
        "topics": ["topic-a"],
        "card": card,
        "source_type": "paper",
        "evidence": [
            {"path": str(body), "url": candidate["url"], "location": "Synthetic §2"}
        ],
    }
    state = {
        "date": "2026-10-10",
        "run_id": "synthetic-layout",
        "research_status": "partial",
        "candidates": {"one": candidate},
        "analysis": {"items": [item]},
        "errors": [],
    }
    return {"project_name": "Synthetic report"}, state, tmp_path / "report.md"


def test_article_precedes_relations_and_preserves_experiment_conditions(saved):
    config, state, _ = saved
    text = render_markdown(config, state)
    assert (
        text.index("研究问题")
        < text.index("方法")
        < text.index("实验与证据")
        < text.index("局限与适用条件")
    )
    assert text.index("文末跨篇") > text.index("Synthetic result")
    assert "Synthetic setup" in text
    assert "Figure 2" in text and "第 3 页" in text and "v2" in text


def test_html_and_markdown_escape_source_text(saved):
    config, state, path = saved
    source = (
        "<script>alert(1)</script> [bad](javascript:evil) | <img src=x onerror=evil>"
    )
    state["candidates"]["one"]["title"] = source
    state["analysis"]["items"][0]["card"]["problem"] = source
    md = render_markdown(config, state)
    page = Path(write_bundle(config, state, path)["html_path"]).read_text()
    assert "<script>" not in page and "<img src=x" not in page
    assert "&lt;script&gt;" in page and "&lt;script&gt;" in md
    assert r"\[bad\]" in md and r"\|" in md
    assert 'href="javascript:' not in page


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "data:text/html,evil",
        "file:///etc/passwd",
        "//evil.test",
        "https://",
        "https://good.test\n/evil",
        "https://user:pass@good.test",
    ],
)
def test_invalid_link_schemes_are_inert(saved, url):
    config, state, path = saved
    state["candidates"]["one"]["url"] = url
    state["analysis"]["items"][0]["card"]["key_figure"]["url"] = url
    page = Path(write_bundle(config, state, path)["html_path"]).read_text()
    md = render_markdown(config, state)
    assert f'href="{url}"' not in page
    assert f"](<{url}>)" not in md
    assert "来源链接缺失或无效" in page


def test_summary_only_never_promoted_to_body_or_image(saved):
    config, state, path = saved
    state["analysis"]["items"][0]["read_level"] = "search_summary"
    text = render_markdown(config, state)
    result = write_bundle(config, state, path)
    assert "#### 研究问题" not in text
    assert "Synthetic conclusion" in text and "仅摘要初筛" in text
    assert result["assets"] == []


def test_missing_body_keeps_material_in_summary_table(saved):
    config, state, _ = saved
    Path(state["candidates"]["one"]["reads"][0]["path"]).unlink()
    text = render_markdown(config, state)
    assert "#### 研究问题" not in text
    assert "正文依据缺失，待核验" in text


@pytest.mark.parametrize("reason", ["missing", "unverified", "not_supplied", "invalid"])
def test_missing_unverified_or_unseen_pixels_are_explained(saved, reason):
    config, state, path = saved
    figure = state["analysis"]["items"][0]["card"]["key_figure"]
    if reason == "missing":
        Path(figure["path"]).unlink()
    elif reason == "unverified":
        figure["verified"] = False
    elif reason == "not_supplied":
        state["candidates"]["one"]["reads"][0]["images"] = []
    else:
        Path(figure["path"]).write_text("Not an image")
    result = write_bundle(config, state, path)
    page = Path(result["html_path"]).read_text()
    assert result["assets"] == [] and "未展示" in page
    assert "Figure 2" in page and "合成布局测试图片" in page
    assert "img_uploaded" not in brief_markdown(config, state, {"one": "img_uploaded"})


def test_original_pixels_copied_and_zip_uses_portable_relative_paths(saved, tmp_path):
    config, state, path = saved
    result = write_bundle(config, state, path)
    source = Path(state["analysis"]["items"][0]["card"]["key_figure"]["path"])
    asset = result["assets"][0]
    assert Path(asset["path"]).read_bytes() == source.read_bytes()
    assert (
        asset["candidate_id"] == "one"
        and asset["source_url"] == "https://example.org/fig.png"
    )
    with zipfile.ZipFile(result["bundle_path"]) as bundle:
        assert (
            "index.html" in bundle.namelist()
            and "assets/figure-1.png" in bundle.namelist()
        )
        assert all(
            not name.startswith("/") and ".." not in Path(name).parts
            for name in bundle.namelist()
        )
        bundle.extractall(tmp_path / "extracted")
    page = (tmp_path / "extracted/index.html").read_text()
    assert 'src="assets/figure-1.png"' in page and str(source) not in page
    assert "<script" not in page and "<link" not in page
    assert (
        json.loads((tmp_path / "extracted/assets.json").read_text())[0]["path"]
        == "assets/figure-1.png"
    )


@pytest.mark.parametrize("modified", ["html", "asset", "archive", "extra"])
def test_manual_bundle_modifications_preserved(saved, modified):
    config, state, path = saved
    first = write_bundle(config, state, path)
    if modified == "html":
        target = Path(first["html_path"])
    elif modified == "asset":
        target = Path(first["assets"][0]["path"])
    elif modified == "archive":
        target = Path(first["bundle_path"])
    else:
        target = Path(first["html_path"]).parent / "human-note.md"
    target.write_bytes(b"Human change to preserve")
    second = write_bundle(config, state, path)
    assert first["html_path"] != second["html_path"]
    assert target.read_bytes() == b"Human change to preserve"


def test_unchanged_machine_bundle_reused_and_report_revisions_independent(saved):
    config, state, path = saved
    first = write_bundle(config, state, path)
    second = write_bundle(config, state, path)
    third = write_bundle(config, state, path.with_name("report.revision-123.md"))
    assert first["html_path"] == second["html_path"]
    assert first["html_path"] != third["html_path"]
    assert "report.revision-123.bundle" in third["html_path"]


def test_multiple_topics_present_single_card_and_both_relations(saved):
    config, state, _ = saved
    duplicate = deepcopy(state["analysis"]["items"][0])
    duplicate["topics"] = ["topic-b"]
    duplicate["card"]["relations"] = [
        {"topic": "topic-b", "reason": "Second association", "action": "浏览"}
    ]
    state["analysis"]["items"].append(duplicate)
    text = render_markdown(config, state)
    assert text.count("#### 研究问题") == 1
    assert r"topic\-a、topic\-b" in text and "Second association" in text


def test_legacy_body_preserves_saved_text_without_invented_card_fields(saved):
    config, state, path = saved
    item = state["analysis"]["items"][0]
    item.pop("card")
    item.update(
        explanation="Actual saved legacy explanation",
        conditions="Actual saved conditions",
        relevance="Saved legacy relation",
    )
    text = render_markdown(config, state)
    assert "legacy" in text and "Actual saved legacy explanation" in text
    assert "#### 研究问题" not in text and "未提供已核验原图" not in text
    assert text.index("Saved legacy relation") > text.index("文末跨篇")
    assert write_bundle(config, state, path)["assets"] == []


def test_brief_uses_title_tldr_status_real_url_and_uploaded_key(saved):
    config, state, _ = saved
    text = brief_markdown(config, state, {"one": "img_v3_actual-key"})
    assert "Synthetic layout article" in text and "Synthetic conclusion" in text
    assert "部分完成" in text and "https://example.org/paper" in text
    assert "![原图](img_v3_actual-key)" in text and "image_key" not in text
    assert "![原图]" not in brief_markdown(config, state, {"one": "javascript:bad"})


def test_changed_machine_image_removes_stale_asset_from_zip(saved):
    config, state, path = saved
    first = write_bundle(config, state, path)
    state["analysis"]["items"][0]["card"]["key_figure"] = None
    second = write_bundle(config, state, path)
    assert first["html_path"] == second["html_path"]
    with zipfile.ZipFile(second["bundle_path"]) as bundle:
        assert not any(name.startswith("assets/") for name in bundle.namelist())
    third = write_bundle(config, state, path)
    assert third["html_path"] == second["html_path"]


def test_body_and_image_from_different_version_not_presented_as_current(saved):
    config, state, path = saved
    state["candidates"]["one"]["reads"][0]["version"] = "v1"
    assert "正文依据缺失，待核验" in render_markdown(config, state)
    assert write_bundle(config, state, path)["assets"] == []


def test_delivery_includes_all_body_cards_without_sentence_truncation(saved):
    config, state, _ = saved
    for index in range(6):
        key = f"other-{index}"
        state["candidates"][key] = deepcopy(state["candidates"]["one"])
        state["candidates"][key]["url"] = f"https://example.org/paper-{index}"
        item = deepcopy(state["analysis"]["items"][0])
        item.update(candidate_id=key, focus=False)
        item["card"]["tldr"] = "First actual sentence. Second actual sentence."
        state["analysis"]["items"].append(item)
    text = brief_markdown(config, state)
    assert text.count("Synthetic problem") == 7
    assert "另有" not in text and r"First actual sentence\." in text
    assert r"Second actual sentence\." in text


def test_all_formats_place_method_figure_before_experiments(saved):
    config, state, path = saved
    config["notification"] = {"receive_id": "ou_test"}
    md = render_markdown(config, state)
    page = Path(write_bundle(config, state, path)["html_path"]).read_text()
    for content in [md, page, brief_markdown(config, state, {"one": "img_test"})]:
        assert content.index("Synthetic method") < content.index("Figure 2") < content.index("实验与证据")
        assert content.index("Synthetic result") < content.index("Synthetic takeaway") < content.index("Synthetic limitation")
        assert content.index("Synthetic limitation") < content.index("文末跨篇") < content.index("Synthetic association")
    posts = post_contents(config, state, {"one": "img_test"})
    assert len(posts) == 1
    native = posts[0]["zh_cn"]["content"]
    serialized = json.dumps(native, ensure_ascii=False)
    assert serialized.index("Synthetic method") < serialized.index("img_test") < serialized.index("Synthetic setup")
    assert serialized.index("Synthetic limitation") < serialized.index("Synthetic association")


def test_native_delivery_packs_bytes_and_keeps_papers_with_their_figures(saved):
    config, state, _ = saved
    config["notification"] = {"receive_id": "ou_test"}
    image_keys = {}
    for index in range(9):
        key = f"paper-{index}"
        candidate = deepcopy(state["candidates"]["one"])
        candidate.update(title=f"Unique article {index}", url=f"https://example.org/{index}")
        state["candidates"][key] = candidate
        item = deepcopy(state["analysis"]["items"][0])
        item.update(candidate_id=key, focus=False)
        item["card"]["problem"] = f"Problem marker {index} " + "实验条件与对照。" * 200
        item["card"]["method"] = [f"Method marker {index}"]
        item["card"]["experiments"][0]["result"] = f"Result marker {index}"
        state["analysis"]["items"].append(item)
        image_keys[key] = f"img_paper_{index}"
    posts = post_contents(config, state, image_keys)
    assert 1 < len(posts) < 10  # provider bytes, not one message per article
    for post in posts:
        assert request_bytes(post, "ou_test") <= LARK_POST_REQUEST_BYTES
    for index in range(9):
        matching = [post for post in posts if f"Problem marker {index}" in json.dumps(post)]
        assert len(matching) == 1
        paper_post = json.dumps(matching[0])
        assert f"Method marker {index}" in paper_post and f"img_paper_{index}" in paper_post
        assert f"Result marker {index}" in paper_post


def test_delivery_distinguishes_legacy_and_summary_after_structured_cards(saved):
    config, state, _ = saved
    original = deepcopy(state["analysis"]["items"][0])
    for key, read_level in [("legacy", "key_body"), ("abstract", "search_summary")]:
        state["candidates"][key] = deepcopy(state["candidates"]["one"])
        state["candidates"][key]["title"] = key
        state["candidates"][key]["url"] = f"https://example.org/{key}"
        item = deepcopy(original)
        item.pop("card")
        item.update(candidate_id=key, read_level=read_level, explanation=f"Saved {key} explanation", relevance=f"Saved {key} relation")
        state["analysis"]["items"].insert(0, item)
    content = brief_markdown(config, state)
    assert content.index("Synthetic limitation") < content.index("Saved legacy explanation") < content.index("Saved abstract explanation")
    assert content.count("Synthetic problem") == 1
    assert "legacy" in content and "仅摘要初筛" in content
    assert content.index("Saved legacy relation") > content.index("文末跨篇")


def test_empty_body_does_not_support_card(saved):
    config, state, path = saved
    Path(state["candidates"]["one"]["reads"][0]["path"]).write_text("")
    assert "正文依据缺失，待核验" in render_markdown(config, state)
    assert write_bundle(config, state, path)["assets"] == []


def test_duplicate_summary_before_body_keeps_best_saved_card(saved):
    config, state, _ = saved
    summary = deepcopy(state["analysis"]["items"][0])
    summary.update(read_level="search_summary", topics=["topic-b"])
    summary.pop("card")
    state["analysis"]["items"].insert(0, summary)
    text = render_markdown(config, state)
    assert text.count("#### 研究问题") == 1
    assert r"topic\-b、topic\-a" in text


def test_brief_never_asserts_attachment_sent(saved):
    config, state, _ = saved
    state["bundle_path"] = "/saved/run.revision-2.bundle.zip"
    text = brief_markdown(config, state)
    assert r"run\.revision\-2\.bundle\.zip" in text
    assert "已交付" not in text and "已送达" not in text


def test_long_raw_source_url_remains_complete_and_can_wrap_in_prose(saved):
    # Actual legacy replay exposed an 828-character GitHub image URL containing
    # jwt= in a prose field. Use a sanitized token of the same length, never the
    # recorded access token; the parent also checks the actual replay in-browser.
    config, state, path = saved
    prefix = "https://private-user-images.githubusercontent.com/32405350/393047533-9b386dc8-f4b5-4eea-b8b7-8b346434e7c8.jpg?jwt="
    long_url = prefix + "x" * (828 - len(prefix))
    item = state["analysis"]["items"][0]
    item["card"]["problem"] = "原始图片链接：" + long_url
    item["card"]["key_figure"]["caption"] = "图注中的实际来源：" + long_url
    item["evidence"][0]["location"] = "正文中的链接：" + long_url
    page = Path(write_bundle(config, state, path)["html_path"]).read_text()
    assert page.count(long_url) >= 3
    body_style = page.split("body{", 1)[1].split("}", 1)[0]
    assert "overflow-wrap:anywhere" in body_style
    assert "white-space:pre-wrap" in page


def test_today_list_has_saved_tldr_and_topic_actions_in_both_formats(saved):
    config, state, path = saved
    state["analysis"]["items"][0]["card"]["relations"].append(
        {"topic": "topic-b", "reason": "Saved separate relation", "action": "推荐深读"}
    )
    md_list = (
        render_markdown(config, state)
        .split("## 今日清单", 1)[1]
        .split("## 逐篇介绍", 1)[0]
    )
    assert "一句话摘要" in md_list and "推荐行动" in md_list
    assert "Synthetic conclusion" in md_list
    assert r"topic\-a：浏览；topic\-b：推荐深读" in md_list
    assert "已读正文与图表" in md_list and "v2" in md_list
    html_list = (
        Path(write_bundle(config, state, path)["html_path"])
        .read_text()
        .split('<h2 id="list">', 1)[1]
        .split('<h2 id="articles">', 1)[0]
    )
    assert "Synthetic conclusion." in html_list
    assert "topic-a：浏览；topic-b：推荐深读" in html_list


def test_today_list_quotes_first_legacy_sentence_without_inventing_action(saved):
    config, state, _ = saved
    item = state["analysis"]["items"][0]
    item.pop("card")
    item.update(
        explanation="第一句已保存说明。第二句留在完整介绍。", focus=True, curated=True
    )
    today = (
        render_markdown(config, state)
        .split("## 今日清单", 1)[1]
        .split("## 逐篇介绍", 1)[0]
    )
    assert "第一句已保存说明。" in today and "第二句留在完整介绍。" not in today
    assert "行动未记录" in today and "推荐深读" not in today and "浏览" not in today
    assert "第二句留在完整介绍。" in render_markdown(config, state)


def test_today_list_uses_actual_summary_judgment(saved):
    config, state, _ = saved
    item = state["analysis"]["items"][0]
    item.pop("card")
    item.update(
        read_level="search_summary", explanation="已保存的摘要判断。摘要仍未取得正文。"
    )
    today = (
        render_markdown(config, state)
        .split("## 今日清单", 1)[1]
        .split("## 逐篇介绍", 1)[0]
    )
    assert "已保存的摘要判断。" in today
    assert "仅摘要初筛" in today and "行动未记录" in today
    assert "推荐深读" not in today and "浏览" not in today


def test_v2_source_gaps_week_queries_and_reading_backlog_remain_distinct(saved):
    config, state, path = saved
    state["v2_progress"] = {
        "sources": {
            "rss": {"status": "snapshot", "gaps": ["无法证明更新窗口覆盖"]},
            "blog": {"status": "deferred", "reason": "来源配置缺失"},
        },
        "weeks": {
            "2026-W41": {
                "queries": {"q1": {"status": "completed"}},
                "completed": ["q1"],
            }
        },
        "backlog": {"one": {"status": "blocked", "reason": "阅读获取失败"}},
        "ledger_path": "/isolated/ledger.json",
    }
    text = render_markdown(config, state)
    appendix = text.split("## 证据、回执与待补范围", 1)[1]
    assert "采集来源与覆盖缺口" in appendix and "无法证明更新窗口覆盖" in appendix
    assert "deferred" in appendix and "来源配置缺失" in appendix
    assert "周探索进度" in appendix and "q1" in appendix
    assert "阅读待办进度" in appendix and "阅读获取失败" in appendix
    assert "增量账本" in appendix
    page = Path(write_bundle(config, state, path)["html_path"]).read_text()
    details = page.split("<details>", 1)[1].split("</details>", 1)[0]
    assert "采集来源与覆盖缺口" in details and "阅读待办进度" in details


def test_read_feedback_visible_without_dropping_article(saved):
    config, state, path = saved
    state["candidates"]["one"]["user_feedback"] = {"read": True, "evaluation": "useful"}
    text = render_markdown(config, state)
    today = text.split("## 今日清单", 1)[1].split("## 逐篇介绍", 1)[0]
    assert "Synthetic layout article" in today and "反馈：已读" in today
    assert text.count("#### 研究问题") == 1
    assert "用户反馈" in text and "useful" in text
    page = Path(write_bundle(config, state, path)["html_path"]).read_text()
    assert "反馈：已读" in page and "Synthetic problem." in page
    state["candidates"]["one"]["user_feedback"]["read"] = False
    assert "反馈：已读" not in render_markdown(config, state)


def test_pdf_page_asset_is_labelled_as_entire_page(saved):
    config, state, path = saved
    figure = state["analysis"]["items"][0]["card"]["key_figure"]
    source = Path(figure["path"])
    page = source.with_name("page-3.png")
    page.write_bytes(source.read_bytes())
    figure["path"] = str(page)
    state["candidates"]["one"]["reads"][0]["images"] = [str(page)]
    assert "第 3 页（原文整页，未裁剪）" in render_markdown(config, state)
    bundle = write_bundle(config, state, path)
    assert "原文整页，未裁剪" in bundle["assets"][0]["caption"]
    assert "原文整页，未裁剪" in Path(bundle["html_path"]).read_text()


def test_rejected_v2_abstract_is_only_in_evidence_appendix(saved):
    config, state, _ = saved
    candidate = deepcopy(state['candidates']['one'])
    candidate.update(title='Rejected irrelevant study', url='https://example.org/rejected', abstract_judgment={'decision': 'skip', 'topics': [], 'reason': 'Unrelated scientific field'})
    state['candidates']['rejected'] = candidate
    state['analysis']['items'].append({'candidate_id': 'rejected', 'read_level': 'search_summary', 'topics': [], 'explanation': 'Unrelated scientific field', 'relevance': 'Unrelated scientific field', 'quality_reason': 'skip', 'evidence': []})
    text = render_markdown(config, state)
    reader, appendix = text.split('## 证据、回执与待补范围')
    assert 'Rejected irrelevant study' not in reader
    assert 'Rejected irrelevant study' in appendix and 'Unrelated scientific field' in appendix


def test_saved_wrapper_card_cannot_upgrade_report_scope_or_images(saved):
    config, state, path = saved
    candidate = state['candidates']['one']
    candidate['reads'][0]['url'] = 'https://www.semanticscholar.org/paper/study/123'
    text = render_markdown(config, state)
    reader = text.split('## 证据、回执与待补范围')[0]
    assert '已读正文与图表' not in reader
    assert '仅摘要初筛' in reader
    assert not write_bundle(config, state, path)['assets']
    assert state['analysis']['items'][0]['read_level'] == 'body_and_figures'  # pure rendering


def test_verified_saved_aliases_merge_without_title_only_blog_merge(tmp_path):
    from devtools.daily_research_sources import saved_aliases
    abstract = 'A detailed synthetic abstract describes a novel method and its controlled experiment. ' * 5
    wrapper = tmp_path / 'wrapper.md'
    wrapper.write_text('# Abstract\n' + abstract + '\n\nShowing the abstract — retrieve the full paper via the Exa API.')
    paper = tmp_path / 'paper.md'
    paper.write_text('## Page 1\nABSTRACT\n' + abstract + '\n1 INTRODUCTION\nBody')
    github = tmp_path / 'issue.md'
    github.write_text('[Skip to content](https://github.com/owner/new-repo/issues/93#start-of-content)\nActual issue discussion')
    candidates = {
        'paper': {'title': 'Synthetic study', 'url': 'https://arxiv.org/abs/2610.00001', 'reads': []},
        'arxiv:2610.00001@v1': {'title': 'Synthetic study', 'url': 'https://arxiv.org/abs/2610.00001v1', 'version': 'v1', 'reads': [{'path': str(paper)}]},
        'wrapper': {'title': 'Synthetic study', 'url': 'https://exa.ai/library/publication/example', 'reads': [{'path': str(wrapper)}]},
        'commentary': {'title': 'Synthetic study', 'url': 'https://blog.example/commentary', 'source_type': 'blog', 'reads': [{'path': str(wrapper)}]},
        'github': {'url': 'https://github.com/owner/new-repo/issues/93'},
        'renamed': {'url': 'https://github.com/OWNER/old-repo/issues/93', 'reads': [{'path': str(github)}]},
    }
    aliases = saved_aliases(candidates)
    assert aliases['wrapper'] == 'arxiv:2610.00001@v1'
    assert aliases['renamed'] == 'github'
    assert 'commentary' not in aliases


def test_crossref_index_update_is_distinguished_from_publication(saved):
    config, state, _ = saved
    config['source_adapters'] = [{'id': 'journal', 'kind': 'crossref'}]
    state['candidates']['one'].update(channels=['journal'], updated_at='2026-10-10T00:00:00Z', published_at='2005-01-01')
    text = render_markdown(config, state)
    assert 'Crossref 索引更新时间' in text and '2005' in text and '2026' in text


def test_continuation_titles_cannot_exceed_provider_byte_limit(saved):
    from devtools.daily_research_report import delivery_sections

    config, state, _ = saved
    config["notification"] = {"receive_id": "ou_test"}
    card = state["analysis"]["items"][0]["card"]
    for field in ["tldr", "problem", "prior_gap", "intuition"]:
        card[field] = "x" * 29_000
    for field in ["method", "takeaways", "limitations"]:
        card[field] = ["x" * 29_000]
    card["experiments"] = [
        {"question": "x" * 29_000, "setup": "Dataset and control", "result": "Result"}
        for _ in range(3)
    ]
    sections = delivery_sections(config, state)
    paper = next(section for section in sections if section["candidate_id"] == "one")
    problem_rows = [paper["title_row"], *paper["groups"][1]]
    # Ten semantic groups need a two-digit message count. A group that just fits
    # a one-digit title cannot be emitted with a longer actual continuation title.
    one_digit_title = f"Synthetic report {state['date']} 研究日报（1/1）"
    payload = {"zh_cn": {"title": one_digit_title, "content": problem_rows}}
    card["problem"] += "x" * (LARK_POST_REQUEST_BYTES - request_bytes(payload, "ou_test"))
    with pytest.raises(ValueError, match="30 KB request limit"):
        post_contents(config, state)
    card["problem"] = card["problem"][:-2]
    posts = post_contents(config, state)
    assert len(posts) >= 10
    assert all(request_bytes(post, "ou_test") <= LARK_POST_REQUEST_BYTES for post in posts)


def test_delivery_sections_max_cards_caps_feishu_but_keeps_full_local(saved):
    from devtools.daily_research_report import DEEP_READ_SECTIONS, delivery_sections, featured_rows

    config, state, _ = saved
    for key, score in [("two", 0.5), ("three", 0.99)]:
        cand = deepcopy(state["candidates"]["one"])
        cand["title"] = f"Paper {key}"
        cand["url"] = f"https://example.org/paper-{key}"
        cand["ranking"] = {"topic-a": {"rerank": score}}
        item = deepcopy(state["analysis"]["items"][0])
        item["candidate_id"] = key
        item["evidence"] = [{"path": item["evidence"][0]["path"], "url": cand["url"], "location": "Synthetic §2"}]
        item["curated"] = False
        item["focus"] = False
        state["candidates"][key] = cand
        state["analysis"]["items"].append(item)
    state["candidates"]["one"]["ranking"] = {"topic-a": {"rerank": 0.7}}
    config["notification"] = {"receive_id": "ou_test", "max_cards": 2}
    state["analysis"]["items"][0]["curated"] = True
    state["deep_read_selection"] = [key for key, _, _ in featured_rows(config, state)]
    assert state["deep_read_selection"] == ["one", "three"]
    for key in state["deep_read_selection"]:
        candidate = state["candidates"][key]
        candidate["deep_read"] = {
            "status": "completed", "run_id": state["run_id"],
            "version": candidate["version"], "body_path": candidate["reads"][0]["path"],
            "sections": {field: f"Synthetic deep reading {field}." for field, _ in DEEP_READ_SECTIONS},
        }
    sections = delivery_sections(config, state)
    featured = [s["candidate_id"] for s in sections if s.get("candidate_id")]
    assert featured == ["one", "three"]
    delivered = json.dumps(sections, ensure_ascii=False)
    assert "Paper two" not in delivered and "paper-two" not in delivered
    assert all(label in delivered for _, label in DEEP_READ_SECTIONS)
    full_md = render_markdown(config, state)
    assert "Paper two" in full_md and "Paper three" in full_md
    assert "完整深读" in full_md and "Synthetic deep reading math" in full_md
    state["candidates"]["three"]["deep_read"]["status"] = "pending"
    sections = delivery_sections(config, state)
    assert [s["candidate_id"] for s in sections if s.get("candidate_id")] == ["one"]
    assert "Paper three" not in json.dumps(sections, ensure_ascii=False)


def test_split_single_paper_deep_read_and_daily_aggregate(saved, tmp_path):
    from devtools.daily_research_report import (
        DEEP_READ_SECTIONS,
        render_markdown,
        write_bundle,
        write_paper_reports,
        write_single_paper_report,
    )

    config, state, _ = saved
    config["split_paper_reports"] = True
    key = next(iter(state["candidates"]))
    candidate = state["candidates"][key]
    body_path = Path(candidate["reads"][0]["path"])
    candidate["deep_read"] = {
        "status": "completed",
        "run_id": state["run_id"],
        "version": candidate.get("version", ""),
        "body_path": str(body_path),
        "sections": {field: f"Deep section content for {field}." for field, _ in DEEP_READ_SECTIONS},
    }
    state["deep_read_selection"] = [key]

    report_dir = tmp_path / "daily-reports"
    report_dir.mkdir()
    agg_path = report_dir / "2026-11-30.md"
    state["report_path"] = str(agg_path)

    # 1. Pre-ingest fallback writes standalone report under daily-reports/papers/<day>/
    written_fb = write_paper_reports(config, state, agg_path)
    assert key in written_fb
    fb_file = Path(written_fb[key]["path"])
    assert fb_file.is_file()
    assert written_fb[key]["location"] == "daily_papers_fallback"
    assert "Deep section content for math" in fb_file.read_text(encoding="utf-8")

    # 2. Post-ingest writes canonical <paper_dir>/deep-read.md + archive copy, cleans fallback, preserves notes.md
    paper_dir = tmp_path / "Materials/Papers/Author-2026-SamplePaper"
    paper_dir.mkdir(parents=True)
    (paper_dir / "paper.md").write_text("Canonical paper body", encoding="utf-8")
    (paper_dir / "notes.md").write_text("Human curated notes", encoding="utf-8")
    state.setdefault("ingest", {})[key] = {
        "status": "added",
        "id": "uuid-sample",
        "version": candidate.get("version", ""),
        "readable_path": str(paper_dir / "paper.md"),
    }
    rec = write_single_paper_report(config, state, key, paper_dir=paper_dir, aggregate_path=agg_path)
    assert rec is not None
    assert rec["location"] == "paper_dir"
    canonical = paper_dir / "deep-read.md"
    assert Path(rec["path"]) == canonical.resolve()
    assert canonical.is_file()
    assert Path(rec["archive_path"]).is_file()
    assert not fb_file.exists()  # pre-ingest fallback cleaned up
    assert (paper_dir / "notes.md").read_text(encoding="utf-8") == "Human curated notes"
    deep_md = canonical.read_text(encoding="utf-8")
    assert "based_on_version:" in deep_md
    assert "report_kind: \"deep_read\"" in deep_md
    assert "Deep section content for math" in deep_md

    # 3. Aggregate Markdown links to <paper_dir>/deep-read.md and does NOT inline the 12-section wall
    agg_md = render_markdown(config, state)
    assert "单篇完整深读报告（论文库目录）" in agg_md
    assert "deep-read.md" in agg_md
    assert "Deep section content for math" not in agg_md

    # 4. HTML bundle produces both aggregate index.html and standalone papers/<slug>.html sub-page
    agg_path.write_text(agg_md, encoding="utf-8")
    bundle = write_bundle(config, state, agg_path)
    assert bundle.get("paper_pages")
    bundle_root = Path(bundle["html_path"]).parent
    sub_page = bundle_root / bundle["paper_pages"][0]
    assert sub_page.is_file()
    sub_html = sub_page.read_text(encoding="utf-8")
    assert "Deep section content for math" in sub_html
    assert "../index.html" in sub_html
    idx_html = Path(bundle["html_path"]).read_text(encoding="utf-8")
    assert bundle["paper_pages"][0] in idx_html
    assert "Deep section content for math" not in idx_html

    # 5. Manual edit protection on <paper_dir>/deep-read.md
    canonical.write_text("My manual deep-read notes", encoding="utf-8")
    rec2 = write_single_paper_report(config, state, key, paper_dir=paper_dir, aggregate_path=agg_path)
    assert rec2["manual_edit_preserved"] is True
    assert canonical.read_text(encoding="utf-8") == "My manual deep-read notes"
    assert Path(rec2["path"]) == Path(rec2["archive_path"])


def test_q5_deep_read_schema_single_paper_and_compact_feishu(saved, tmp_path):
    import json
    import jsonschema
    from devtools.daily_research_digest import load_config
    from devtools.daily_research_publication import post_contents
    from devtools.daily_research_report import (
        DEEP_READ_Q_SECTIONS,
        completed_deep_read,
        delivery_sections,
        is_q5_deep_read,
        render_paper_report,
        write_bundle,
        write_single_paper_report,
    )

    # 1. Legacy Q1-Q5 saved state payload remains backwards-compatible for rendering
    payload = {
        "candidate_id": "one",
        "relevance_level": "高（建议精读）",
        "one_liner": "提出显式场景程序 + 视频渲染解耦框架，CA-1M F1@25 达到 51.3（+25%）。",
        "sections": {
            "problem_and_prior": "**1. 视频模型不可控**\n隐式状态无法改物理参数。\n- **相关工作**：视频世界模型缺少显式几何。",
            "method": "核心直觉：仿真管动力学，扩散管外观。\n1. 重建代理世界 $S_0 = R(I)$。\n2. MuJoCo 仿真。\n3. 代理视频条件渲染。",
            "experiments": "**主实验（CA-1M）**：F1@25 从 41.0 → **51.3**。\n- 消融：加场景组合提升最大（43.6 → **50.0**）。",
            "limitations_and_future": "- 仅支持刚体仿真。\n- 推断：依赖静态背景假设。<script>alert(1)</script>",
            "research_fit": "可用于多模态视觉推理与物理一致性评测基准构建。",
        },
        "feishu_brief": {
            "problem_solution": "现有视频世界模型状态隐式、无法编辑物理属性；本文用可执行的代理场景程序驱动物理引擎，再引导视频扩散模型渲染外观。",
            "method_bullets": [
                "VLM 智能体多视角重建三维代理世界 $S_0$",
                "MuJoCo 执行可执行场景程序计算刚体运动",
                "语义代理视频作为条件驱动视频扩散渲染",
            ],
            "experiment_bullets": [
                "CA-1M 重建 **F1@25 达 51.3**（基线 Boxer 41.0，+25%）",
                "物理交互轨迹 IoU **0.83**（Code Video Model 0.57）",
                "消融：场景组合贡献最大增益（43.6 → 50.0）",
            ],
            "assumption_and_fit": "推断：目前只支持刚体且重建耗时数十分钟；其物理轨迹 IoU + VLM 一致性评测思路可直接借鉴到 IQA/视频生成评测。",
        },
    }

    # 2. Render standalone <paper_dir>/deep-read.md & HTML sub-page (zero card duplication, clean Markdown, XSS-safe HTML)
    config, state, _ = saved
    config.update(
        split_paper_reports=True,
        pipeline_mode="papers",
        notification={"enabled": True, "identity": "bot", "receive_id": "ou_test", "max_cards": 8},
    )
    key = next(iter(state["candidates"]))
    candidate = state["candidates"][key]
    body_path = Path(candidate["reads"][0]["path"])
    candidate["deep_read"] = {
        "status": "completed",
        "run_id": state["run_id"],
        "version": candidate.get("version", ""),
        "body_path": str(body_path),
        "format_version": "q5_v1",
        "relevance_level": payload["relevance_level"],
        "one_liner": payload["one_liner"],
        "sections": payload["sections"],
        "feishu_brief": payload["feishu_brief"],
    }
    state["deep_read_selection"] = [key]
    assert completed_deep_read(state, candidate) is not None
    assert is_q5_deep_read(candidate["deep_read"]) is True

    paper_dir = tmp_path / "Materials/Papers/Author-2026-Q5Paper"
    paper_dir.mkdir(parents=True)
    (paper_dir / "paper.md").write_text("body", encoding="utf-8")
    agg_path = tmp_path / "daily-reports/2026-12-01.md"
    agg_path.parent.mkdir(parents=True)
    state["report_path"] = str(agg_path)

    rec = write_single_paper_report(config, state, key, paper_dir=paper_dir, aggregate_path=agg_path)
    assert rec is not None
    deep_md = (paper_dir / "deep-read.md").read_text(encoding="utf-8")
    assert "relevance_level: \"高（建议精读）\"" in deep_md
    assert "## 📌 一句话结论" in deep_md
    for _, label in DEEP_READ_Q_SECTIONS:
        assert f"## {label}" in deep_md
    assert "**51.3**" in deep_md  # clean Markdown preserved (not backslash-escaped)
    assert "$S_0 = R(I)$" in deep_md
    assert "## 核心摘要与结构化卡片" not in deep_md  # no duplicate card section!

    # HTML bundle sub-page escapes XSS while rendering bold/lists
    agg_path.write_text("# agg\n", encoding="utf-8")
    bundle = write_bundle(config, state, agg_path)
    sub_html = (Path(bundle["html_path"]).parent / bundle["paper_pages"][0]).read_text(encoding="utf-8")
    assert "<strong>51.3</strong>" in sub_html
    assert "<script>alert(1)</script>" not in sub_html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in sub_html

    # 3. Compact Feishu view: clean plain text (no ** or $...$), includes key numbers and deep-read.md path
    posts = post_contents(config, state)
    assert len(posts) == 1
    rendered_feishu = json.dumps(posts[0], ensure_ascii=False)
    assert "今日精选论文推荐" in rendered_feishu
    assert "高（建议精读）" in rendered_feishu
    assert "F1@25 达 51.3" in rendered_feishu
    assert "deep-read.md" in rendered_feishu
    assert "$S_0$" not in rendered_feishu
    assert "**F1@25" not in rendered_feishu

    # 4. Live paper config check: two-tier brief<=10 + deep=3 + papers.cool venue source + web portal URL
    live_cfg = load_config(Path("configs/materials/daily_research_digest.example.json"))
    assert live_cfg["notification"]["max_cards"] == 3
    assert live_cfg["notification"]["brief_max_papers"] == 10
    assert live_cfg["notification"]["deep_read_reserve_minutes"] == 10
    assert live_cfg["notification"].get("web_base_url", "").startswith("https://")
    assert live_cfg["research_budget_minutes"]["daily"] == 40
    assert any(s.get("kind") == "papers_cool_venue" and s.get("enabled") for s in live_cfg["source_adapters"])
    assert Path("configs/prompts/daily_research_digest/deep_read.md").is_file()
    assert Path("configs/prompts/deep_read/deep_read.md").is_file()


def test_q6_papers_cool_schema_single_paper_and_per_paper_feishu(saved, tmp_path):
    import json
    import jsonschema
    from copy import deepcopy
    from devtools.daily_research_publication import LARK_POST_REQUEST_BYTES, post_contents, request_bytes
    from devtools.daily_research_report import (
        DEEP_READ_Q6_SECTIONS,
        completed_deep_read,
        is_q6_deep_read,
        write_bundle,
        write_single_paper_report,
    )

    # 1. Validate live Q1-Q6 schema against realistic papers.cool-aligned payload
    schema = json.loads(Path("configs/prompts/daily_research_digest/deep_read.schema.json").read_text(encoding="utf-8"))
    payload_1 = {
        "candidate_id": "one",
        "relevance_level": "高（建议精读）",
        "one_liner": "提出逐步视觉声明核验的在策略蒸馏框架，推理准确率提升至 68.4%（+6.2%）。",
        "sections": {
            "problem": "现有视觉推理模型蒸馏忽略中间视觉幻觉。\n1. **误差累积**：错误视觉声明会误导后续推理链。\n2. **教师偏差**：离线蒸馏难以纠正学生自身轨迹中的错误。",
            "related_work": "1. **视觉推理与过程监督**：文献：现有 PRM 方法依赖昂贵人工标注，本文改为自动逐句核验。\n2. **在策略蒸馏（OPD）**：文献：传统 OPD 仅对齐输出分布，缺乏细粒度视觉一致性约束。",
            "method": "核心直觉：将推理链拆分为原子视觉声明，并在策略轨迹上逐条核验。\n### 1. 声明拆解\n将输出拆为声明集合，目标函数为 $\\mathcal{L}_{\\text{KL}} = \\mathbb{E}[D_{\\text{KL}}(p \\| q)] \\leq \\alpha$。\n### 2. 在策略加权更新\n- **正样本强化**：通过核验的声明获得高权重。",
            "experiments": "### 1. 主实验：多模态数学与推理基准\n- **目标**：验证在策略视觉声明核验的泛化能力\n- **数据集**：MathVista / MMMU\n- **主要结果**：MathVista 达到 **68.4%**（基线 62.2%，**+6.2%**）\n### 关键消融与分析\n- 去掉逐步核验后增益下降 **3.8%**。",
            "future_and_limitations": "1. 核验器本身存在误检。<script>alert(1)</script>\n- **推断 · 最脆弱假设**：假设原子视觉声明可独立于上下文判定真伪。\n- **推断 · Follow-up 切入点**：将核验信号扩展到多图细粒度质量评测。",
            "summary_and_fit": "本文提出基于逐步视觉声明核验的在策略蒸馏框架，显著减少多模态推理幻觉。\n- **研究关联（Daily Research / MLLM）**：其声明拆解与局部视觉对齐机制可直接迁移到图像质量细粒度归因评测。",
        },
    }
    jsonschema.validate(payload_1, schema)

    # 2. Build a 2-paper Q1-Q6 state (with deep_read_updates to test overview inclusion)
    config, state, _ = saved
    config.update(
        split_paper_reports=True,
        pipeline_mode="papers",
        notification={"enabled": True, "identity": "bot", "receive_id": "ou_test", "max_cards": 8},
    )
    key1 = next(iter(state["candidates"]))
    cand1 = state["candidates"][key1]
    body_path = Path(cand1["reads"][0]["path"])
    cand1["deep_read"] = {
        "status": "completed",
        "run_id": state["run_id"],
        "version": cand1.get("version", ""),
        "body_path": str(body_path),
        "format_version": "q6_v1",
        "relevance_level": payload_1["relevance_level"],
        "one_liner": payload_1["one_liner"],
        "sections": payload_1["sections"],
    }

    key2 = "two"
    cand2 = deepcopy(cand1)
    cand2["title"] = "Second Q6 Benchmark Paper"
    cand2["url"] = "https://arxiv.org/abs/2611.99999"
    cand2["ranking"] = {"topic-a": {"rerank": 0.6}}
    cand2["deep_read"]["relevance_level"] = "中（借用模块）"
    cand2["deep_read"]["one_liner"] = "构建多模态智能体工具调用评测环境，揭示长程规划瓶颈。"
    cand2["deep_read"]["sections"] = {
        k: f"第二篇论文的 {label} 详细内容，指标 **74.5%**。"
        for k, label in DEEP_READ_Q6_SECTIONS
    }
    state["candidates"][key2] = cand2
    item2 = deepcopy(state["analysis"]["items"][0])
    item2["candidate_id"] = key2
    item2["focus"] = False
    state["analysis"]["items"].append(item2)
    state["deep_read_selection"] = [key1, key2]
    state["deep_read_updates"] = [
        {
            "arxiv_id": "2610.00001",
            "title": "Previously Deep-Read Paper",
            "url": "https://arxiv.org/abs/2610.00001",
            "deep_read_version": "2610.00001v1",
            "deep_read_date": "2026-11-28",
            "update_date": "2026-12-01",
            "comment": "Added appendix",
        }
    ]

    assert completed_deep_read(state, cand1) is not None
    assert is_q6_deep_read(cand1["deep_read"]) is True

    # 3. Standalone <paper_dir>/deep-read.md & HTML sub-page
    paper_dir = tmp_path / "Materials/Papers/Author-2026-Q6Paper"
    paper_dir.mkdir(parents=True)
    (paper_dir / "paper.md").write_text("body", encoding="utf-8")
    agg_path = tmp_path / "daily-reports/2026-12-01.md"
    agg_path.parent.mkdir(parents=True)
    state["report_path"] = str(agg_path)

    rec = write_single_paper_report(config, state, key1, paper_dir=paper_dir, aggregate_path=agg_path)
    assert rec is not None
    deep_md = (paper_dir / "deep-read.md").read_text(encoding="utf-8")
    assert "## 📌 一句话速览" in deep_md
    for _, label in DEEP_READ_Q6_SECTIONS:
        assert f"## {label}" in deep_md
    assert "Q2. 有哪些相关研究？" in deep_md
    assert "## 核心摘要与结构化卡片" not in deep_md
    assert "**68.4%**" in deep_md

    agg_path.write_text("# agg\n", encoding="utf-8")
    bundle = write_bundle(config, state, agg_path)
    sub_html = (Path(bundle["html_path"]).parent / bundle["paper_pages"][0]).read_text(encoding="utf-8")
    assert "<strong>68.4%</strong>" in sub_html
    assert "<script>alert(1)</script>" not in sub_html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in sub_html

    # 4. Feishu delivery: 1 overview message + 1 message per paper (2 papers -> 3 messages total!)
    posts = post_contents(config, state, {key1: "img_q6_1"}, edition_label="（排版优化版）")
    assert len(posts) == 3, f"Expected 1 overview + 2 per-paper messages, got {len(posts)}"
    for post in posts:
        assert request_bytes(post, "ou_test") <= LARK_POST_REQUEST_BYTES

    overview_json = json.dumps(posts[0], ensure_ascii=False)
    paper1_json = json.dumps(posts[1], ensure_ascii=False)
    paper2_json = json.dumps(posts[2], ensure_ascii=False)

    assert posts[0]["zh_cn"]["title"].endswith("（排版优化版） · 总览")
    assert "📌 今日精选一览" in overview_json
    assert "Previously Deep-Read Paper" in overview_json
    assert "Q1. 这篇论文试图解决什么问题？" not in overview_json

    assert posts[1]["zh_cn"]["title"].endswith("（排版优化版） (1/2)")
    assert "━━ 1/2 · 【高（建议精读）】" in paper1_json
    assert "[原文]" in paper1_json
    assert "Second Q6 Benchmark Paper" not in paper1_json  # strictly 1 paper per message!
    for _, label in DEEP_READ_Q6_SECTIONS:
        assert label in paper1_json
    assert "Q2. 有哪些相关研究？" in paper1_json
    assert "img_q6_1" in paper1_json
    assert "L_KL = E[D_KL(p || q)] ≤ α" in paper1_json
    assert "$\\mathcal" not in paper1_json
    assert "文末跨篇与主题关联" not in paper1_json
    assert "deep-read.md" in paper1_json

    assert posts[2]["zh_cn"]["title"].endswith("（排版优化版） (2/2)")
    assert "━━ 2/2 · 【中（借用模块）】Second Q6 Benchmark Paper" in paper2_json
    assert "MathVista" not in paper2_json  # strictly 1 paper per message!
    assert "Q2. 有哪些相关研究？" in paper2_json


def test_pdf_cropper_on_synthetic_figure_and_table_pdf(tmp_path):
    import fitz
    from devtools.daily_research_pdf_crop import extract_pdf_visuals

    pdf_path = tmp_path / "synthetic_paper.pdf"
    doc = fitz.open()
    # Page 1: Architecture figure (colored boxes) + caption below + body prose below
    p1 = doc.new_page(width=595, height=842)
    p1.draw_rect(fitz.Rect(80, 90, 260, 220), color=(0.1, 0.4, 0.7), fill=(0.88, 0.94, 0.99), width=1.5)
    p1.draw_rect(fitz.Rect(300, 90, 510, 220), color=(0.1, 0.6, 0.3), fill=(0.88, 0.97, 0.91), width=1.5)
    p1.insert_text((110, 160), "Visual Encoder", fontsize=11)
    p1.insert_text((340, 160), "Policy Head", fontsize=11)
    p1.insert_text((72, 245), "Figure 1: Overview of our synthetic architecture with two core modules.", fontsize=9.5)
    for idx in range(12):
        p1.insert_text(
            (72, 295 + idx * 16),
            "This is normal body paragraph prose explaining the motivation and mathematical details of the paper.",
            fontsize=10,
        )

    # Page 2: Booktabs experimental table (caption above + top/mid/bottom rules + rows + prose below)
    p2 = doc.new_page(width=595, height=842)
    p2.insert_text((72, 92), "Table 1: Main benchmark comparison across synthetic evaluation suites.", fontsize=9.5)
    p2.draw_line(fitz.Point(72, 108), fitz.Point(520, 108), color=(0, 0, 0), width=1.2)
    p2.insert_text((80, 124), "Method                  Bench-A    Bench-B    Average", fontsize=9.5)
    p2.draw_line(fitz.Point(72, 132), fitz.Point(520, 132), color=(0, 0, 0), width=0.8)
    p2.insert_text((80, 148), "Baseline-VLM            61.2       58.4       59.8", fontsize=9.5)
    p2.insert_text((80, 166), "Ours (Full)             78.9       75.1       77.0", fontsize=9.5)
    p2.draw_line(fitz.Point(72, 176), fitz.Point(520, 176), color=(0, 0, 0), width=1.2)
    for idx in range(14):
        p2.insert_text(
            (72, 215 + idx * 16),
            "As shown in the results above, our method consistently outperforms baseline models across every benchmark.",
            fontsize=10,
        )
    doc.save(str(pdf_path))
    doc.close()

    visuals = extract_pdf_visuals(pdf_path, tmp_path / "crops", max_figures=4, max_tables=4)
    kinds = {v["kind"]: v for v in visuals}
    assert "figure" in kinds and "table" in kinds
    assert kinds["figure"]["page"] == 1 and kinds["figure"]["height"] < 700
    assert kinds["table"]["page"] == 2 and kinds["table"]["height"] < 500
    assert Path(kinds["figure"]["path"]).is_file()
    assert Path(kinds["table"]["path"]).is_file()


def test_two_tier_brief_top10_deep_top3_cropped_visuals_and_web_portal(saved, tmp_path):
    import json
    from copy import deepcopy
    from PIL import Image
    from devtools.daily_research_publication import post_contents
    from devtools.daily_research_report import (
        DEEP_READ_Q6_SECTIONS,
        _render_rich_html,
        brief_rows,
        featured_rows,
        write_bundle,
    )
    from devtools.daily_research_web import render_digest_page

    # 1. Rich HTML supports Markdown tables, ordered lists, code blocks, math protection, and XSS escaping
    md_sample = (
        r"核心公式 $\mathcal{L}_{a_b} = x * y$。" + "\n\n"
        "| Method | Score |\n"
        "| --- | --- |\n"
        "| Base | 70.1 |\n"
        "| Ours | **82.4** |\n\n"
        "1. 第一步\n2. 第二步\n\n"
        "<script>alert(1)</script>"
    )
    rendered = _render_rich_html(md_sample)
    assert "<table><thead><tr><th>Method</th><th>Score</th></tr></thead>" in rendered
    assert "<strong>82.4</strong>" in rendered
    assert "<ol>" in rendered and "<li>第一步</li>" in rendered and "<li>第二步</li>" in rendered and "</ol>" in rendered
    assert r"$\mathcal{L}_{a_b} = x * y$" in rendered  # underscores & asterisk inside math untouched!
    assert "<script>alert(1)</script>" not in rendered and "&lt;script&gt;" in rendered

    # 2. Build a 12-paper state: 4 body-read papers + 8 topic-matched abstract papers -> brief caps at 10, deep caps at 3 sorted by relevance
    config, state, _ = saved
    config.update(
        split_paper_reports=True,
        pipeline_mode="papers",
        notification={
            "enabled": True,
            "identity": "bot",
            "receive_id": "ou_test",
            "brief_max_papers": 10,
            "max_cards": 3,
            "web_base_url": "https://example.github.io/daily-research-digest",
        },
    )
    base_key = next(iter(state["candidates"]))
    base_cand = deepcopy(state["candidates"][base_key])
    base_item = deepcopy(state["analysis"]["items"][0])
    body_path = Path(base_cand["reads"][0]["path"])

    fig_crop = tmp_path / "crop-p5-fig-3.png"
    tab_crop = tmp_path / "crop-p11-tab-1.png"
    Image.new("RGB", (320, 180), (240, 248, 255)).save(fig_crop)
    Image.new("RGB", (340, 200), (255, 250, 240)).save(tab_crop)

    state["candidates"] = {}
    state["analysis"]["items"] = []
    # Create 4 body papers with intentionally unsorted rerank scores
    for idx, (rk, rel) in enumerate([(0.30, "低（了解即可）"), (0.95, "高（建议精读）"), (0.72, "中（借用模块）"), (0.55, "中（借用模块）")], 1):
        k = f"body-{idx}"
        c = deepcopy(base_cand)
        c["title"] = f"Body Paper {idx} (rerank={rk})"
        c["url"] = f"https://arxiv.org/abs/2612.0000{idx}"
        c["ranking"] = {"topic-a": {"rerank": rk, "similarity": rk}}
        c["deep_read"] = {
            "status": "completed",
            "run_id": state["run_id"],
            "version": c.get("version", ""),
            "body_path": str(body_path),
            "format_version": "q6_v1",
            "relevance_level": rel,
            "one_liner": f"Body paper {idx} 精简一句话结论。",
            "sections": {f: f"Body {idx} {lbl} 含表格与公式 $x_i$。" for f, lbl in DEEP_READ_Q6_SECTIONS},
            "visuals": [
                {"visual_id": "fig-3-p5", "placement": "method", "kind": "figure", "label": "Fig. 3", "page": 5, "path": str(fig_crop), "caption_zh": "方法框架图精裁", "cropped": True},
                {"visual_id": "tab-1-p11", "placement": "experiments", "kind": "table", "label": "Table 1", "page": 11, "path": str(tab_crop), "caption_zh": "主实验对比表精裁", "cropped": True},
            ],
        }
        it = deepcopy(base_item)
        it["candidate_id"] = k
        it["curated"] = idx in (2, 3, 4)
        it["focus"] = idx == 2
        state["candidates"][k] = c
        state["analysis"]["items"].append(it)

    # Create 8 topic-matched abstract-only papers
    for idx in range(1, 9):
        k = f"abs-{idx}"
        c = deepcopy(base_cand)
        c["title"] = f"Abstract Paper {idx}"
        c["url"] = f"https://arxiv.org/abs/2612.0010{idx}"
        c["reads"] = []
        c["ranking"] = {"topic-a": {"rerank": 0.1 * idx, "similarity": 0.1 * idx}}
        c["abstract_judgment"] = {"decision": "abstract", "topics": ["topic-a"], "reason": f"Abstract {idx} reason."}
        it = {
            "candidate_id": k,
            "topics": ["topic-a"],
            "source_type": "paper",
            "read_level": "search_summary",
            "curated": False,
            "focus": False,
            "explanation": f"Abstract {idx} 极简核心结论。",
            "relevance": "Related",
            "evidence": [],
        }
        state["candidates"][k] = c
        state["analysis"]["items"].append(it)

    top_deep = featured_rows(config, state)
    assert [k for k, _, _ in top_deep] == ["body-2", "body-3", "body-4"]  # strictly relevance descending, capped at 3!
    state["deep_read_selection"] = [k for k, _, _ in top_deep]

    top_brief = brief_rows(config, state)
    assert len(top_brief) == 10  # strictly capped at 10!
    assert [k for k, _, _ in top_brief[:4]] == ["body-2", "body-3", "body-4", "body-1"]
    assert top_brief[4][0] == "abs-8"  # remaining abstract papers strictly sorted by relevance descending!

    # 3. Bundle copies BOTH method figure and experimental table; Feishu embeds BOTH inline + web portal link
    report_dir = tmp_path / "daily-reports"
    day = state["date"]
    run_dir = report_dir / ".runs" / day
    run_dir.mkdir(parents=True)
    agg_path = report_dir / f"{day}.md"
    agg_path.write_text("# agg\n", encoding="utf-8")
    state["report_path"] = str(agg_path)
    bundle = write_bundle(config, state, agg_path)
    state["report_bundle"] = bundle
    (run_dir / "state.json").write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")

    # Verify both figure and table assets exist in bundle
    b2_assets = [a for a in bundle["assets"] if a["candidate_id"] == "body-2"]
    assert {a["placement"] for a in b2_assets} == {"method", "experiments"}

    posts = post_contents(
        config,
        state,
        {"body-2": "img_method_key", "body-2::fig-3-p5": "img_method_key", "body-2::tab-1-p11": "img_table_key"},
    )
    assert len(posts) == 4  # 1 overview (10 brief papers) + 3 deep-read papers!
    ov = json.dumps(posts[0], ensure_ascii=False)
    p1 = json.dumps(posts[1], ensure_ascii=False)
    assert "精简速览 10 篇" in ov and "长版精选深读 3 篇" in ov
    assert "https://example.github.io/daily-research-digest/digest/" in ov
    assert "Abstract Paper 8" in ov
    assert "img_method_key" in p1 and "img_table_key" in p1

    # 4. Cool Papers Web Portal renders cleanly with KaTeX, brief Top-10, deep Top-3, and cropped visuals
    web_html = render_digest_page(config, report_dir, day)
    assert web_html is not None
    assert "/static/katex/katex.min.js" in web_html
    assert "精简速览（Top 10 相关论文）" in web_html
    assert "精选长版深读（Top 3 篇" in web_html
    assert "核心实验表" in web_html and "原图精裁" in web_html


def test_two_stage_full_pdf_index_and_static_site_export(saved, tmp_path):
    import json
    import fitz
    from copy import deepcopy
    from devtools.daily_research_pdf_crop import crop_selected_visuals, index_pdf_visuals
    from devtools.daily_research_report import DEEP_READ_Q6_SECTIONS, write_bundle
    from devtools.daily_research_site import export_static_site

    # 1. Build a 3-page PDF with Main Fig 1, Main Table 1, References, and Appendix Table 2
    pdf_path = tmp_path / "full_paper.pdf"
    doc = fitz.open()
    p1 = doc.new_page(width=595, height=842)
    p1.draw_rect(fitz.Rect(80, 90, 500, 210), color=(0.2, 0.5, 0.8), fill=(0.9, 0.95, 1.0), width=1.5)
    p1.insert_text((180, 155), "Main Architecture Diagram", fontsize=11)
    p1.insert_text((72, 232), "Figure 1: Overall method architecture.", fontsize=9.5)

    p2 = doc.new_page(width=595, height=842)
    p2.insert_text((72, 90), "Table 1: Main benchmark comparison.", fontsize=9.5)
    p2.draw_line(fitz.Point(72, 106), fitz.Point(520, 106), width=1.2)
    p2.insert_text((80, 122), "Model       Acc", fontsize=9.5)
    p2.draw_line(fitz.Point(72, 130), fitz.Point(520, 130), width=0.8)
    p2.insert_text((80, 146), "Ours        88.5", fontsize=9.5)
    p2.draw_line(fitz.Point(72, 156), fitz.Point(520, 156), width=1.2)

    p3 = doc.new_page(width=595, height=842)
    p3.insert_text((72, 80), "Appendix", fontsize=12)
    p3.insert_text((72, 110), "Table 2: Detailed ablation in appendix.", fontsize=9.5)
    p3.draw_line(fitz.Point(72, 126), fitz.Point(520, 126), width=1.2)
    p3.insert_text((80, 142), "Variant     Acc", fontsize=9.5)
    p3.draw_line(fitz.Point(72, 150), fitz.Point(520, 150), width=0.8)
    p3.insert_text((80, 166), "Full        88.5", fontsize=9.5)
    p3.draw_line(fitz.Point(72, 176), fitz.Point(520, 176), width=1.2)
    doc.save(str(pdf_path))
    doc.close()

    # Stage 1: index_pdf_visuals finds ALL 3 visuals without rendering PNGs
    indexed = index_pdf_visuals(pdf_path, include_appendix=True)
    ids = [v["visual_id"] for v in indexed]
    assert "fig-1-p1" in ids and "tab-1-p2" in ids and "tab-2-p3" in ids

    # Stage 2: crop ONLY model-chosen fig-1-p1 and appendix tab-2-p3 (NOT tab-1-p2!)
    out_crops = tmp_path / "selected_crops"
    cropped = crop_selected_visuals(pdf_path, out_crops, indexed, ["fig-1-p1", "tab-2-p3"])
    assert [v["visual_id"] for v in cropped] == ["fig-1-p1", "tab-2-p3"]
    assert all(Path(v["path"]).is_file() for v in cropped)
    assert len(list(out_crops.glob("*.png"))) == 2

    # 2. Export static site for GitHub Pages and verify relative links + public sanitization
    config, state, _ = saved
    report_dir = tmp_path / "reports"
    day = state["date"]
    run_dir = report_dir / ".runs" / day
    run_dir.mkdir(parents=True)
    key = next(iter(state["candidates"]))
    cand = state["candidates"][key]
    cand["deep_read"] = {
        "status": "completed",
        "run_id": state["run_id"],
        "version": cand.get("version", ""),
        "body_path": cand["reads"][0]["path"],
        "format_version": "q6_v1",
        "relevance_level": "高（建议精读）",
        "one_liner": "精简一句话总结。",
        "sections": {f: f"示例 {lbl} 正文。" for f, lbl in DEEP_READ_Q6_SECTIONS},
        "visuals": [
            {**cropped[0], "placement": "method", "caption_zh": "架构图"},
            {**cropped[1], "placement": "experiments", "caption_zh": "附录消融表"},
        ],
    }
    state["deep_read_selection"] = [key]
    agg = report_dir / f"{day}.md"
    agg.write_text("# agg\n", encoding="utf-8")
    state["report_path"] = str(agg)
    config.update(
        report_dir=str(report_dir),
        evidence_dir=str(tmp_path / "evidence"),
        log_dir=str(tmp_path / "logs"),
        lock_dir=str(tmp_path / "locks"),
        scholaraio_config=str(tmp_path / "lib.yaml"),
        scholaraio_source=str(tmp_path / "lib"),
        pipeline_mode="papers",
        split_paper_reports=True,
        notification={"enabled": True, "identity": "bot", "receive_id": "ou_test", "max_cards": 3, "brief_max_papers": 10},
    )
    state["report_bundle"] = write_bundle(config, state, agg)
    (run_dir / "state.json").write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    cfg_file = tmp_path / "cfg.json"
    cfg_file.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")

    site_dir = tmp_path / "site"
    res = export_static_site(cfg_file, site_dir, public_sanitize=True, site_title="Open Digest")
    assert res["dates"] == [day] and res["asset_count"] == 2
    assert (site_dir / ".nojekyll").is_file()
    assert (site_dir / "index.html").is_file()
    assert (site_dir / "archive/index.html").is_file()
    day_html = (site_dir / f"digest/{day}/index.html").read_text(encoding="utf-8")
    assert "../../static/katex/katex.min.js" in day_html
    assert f"../../assets/{day}/" in day_html


def test_brief_rows_includes_arxiv_abstract_papers_missing_source_type(tmp_path):
    from devtools.daily_research_report import brief_rows
    from devtools.daily_research_web import _list_available_dates

    state = {
        "date": "2026-12-03",
        "run_id": "run-1",
        "candidates": {
            "arxiv:2612.00042@2612.00042v1": {
                "title": "Abstract-Only ArXiv Paper",
                "url": "https://arxiv.org/abs/2612.00042v1",
                "abstract_judgment": {"decision": "abstract"},
                "ranking": {"T1": {"rerank_score": 0.85, "similarity": 0.6}},
            },
            "url:https://example.com/blog": {
                "title": "Random Blog",
                "url": "https://example.com/blog",
                "source_type": "blog",
                "abstract_judgment": {"decision": "abstract"},
            },
        },
        "analysis": {
            "items": [
                {
                    "candidate_id": "arxiv:2612.00042@2612.00042v1",
                    "topics": ["T1"],
                    "source_type": "blog",  # legacy bug from missing source_type on arxiv_new
                    "explanation": "Strong cross-domain signal.",
                },
                {
                    "candidate_id": "url:https://example.com/blog",
                    "topics": ["T1"],
                    "source_type": "blog",
                    "explanation": "Blog post should not enter paper brief.",
                },
            ]
        },
    }
    rows = brief_rows({"notification": {"brief_max_papers": 10, "max_cards": 3}}, state)
    assert [r[0] for r in rows] == ["arxiv:2612.00042@2612.00042v1"]

    # _list_available_dates filters out dates without completed deep reads
    runs = tmp_path / ".runs"
    (runs / "2026-12-03").mkdir(parents=True)
    (runs / "2026-10-08").mkdir(parents=True)
    (runs / "2026-10-08" / "state.json").write_text(json.dumps({"date": "2026-10-08", "run_id": "r0", "candidates": {}}), encoding="utf-8")
    (runs / "2026-12-03" / "state.json").write_text(json.dumps({
        "date": "2026-12-03",
        "run_id": "r1",
        "candidates": {
            "k1": {
                "version": "v1",
                "reads": [{"path": str(tmp_path / "b.md"), "version": "v1"}],
                "deep_read": {
                    "status": "completed",
                    "run_id": "r1",
                    "version": "v1",
                    "body_path": str(tmp_path / "b.md"),
                    "format_version": "q6_v1",
                    "sections": {k: "ok" for k in ("problem", "related_work", "method", "experiments", "future_and_limitations", "summary_and_fit")},
                },
            }
        },
    }), encoding="utf-8")
    (tmp_path / "b.md").write_text("body", encoding="utf-8")
    assert _list_available_dates(tmp_path) == ["2026-12-03"]
