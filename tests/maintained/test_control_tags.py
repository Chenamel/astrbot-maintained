"""Tests for the outgoing control-tag sanitizer."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import astrbot.api  # noqa: F401
from astrbot.core.message.components import Plain
from astrbot.core.utils.control_tags import strip_control_tags


def _texts(chain: list) -> list[str]:
    return [c.text for c in chain if isinstance(c, Plain)]


def test_strips_quote_tag_and_keeps_sentence() -> None:
    chain = [Plain(text='<quote id="100000003"/>来了来了')]
    assert strip_control_tags(chain) == 1
    assert _texts(chain) == ["来了来了"]


def test_strips_mention_and_refuse() -> None:
    chain = [Plain(text='<mention id="1"/>你好'), Plain(text="<refuse/>")]
    assert strip_control_tags(chain) == 1
    assert _texts(chain) == ["你好", "<refuse/>"]


def test_clean_text_untouched() -> None:
    chain = [Plain(text="正常一句话，里面提到 quote 这个词也不算标签")]
    assert strip_control_tags(chain) == 0
    assert _texts(chain)[0].startswith("正常一句话")


def test_does_not_touch_unknown_or_code_like_tags() -> None:
    # Only known control tags are removed; arbitrary XML/HTML must survive.
    chain = [Plain(text='<div class="x">内容</div>')]
    assert strip_control_tags(chain) == 0
    assert _texts(chain)[0] == '<div class="x">内容</div>'


def test_non_plain_components_ignored() -> None:
    class Fake:
        pass

    chain = [Fake(), Plain(text="<quote id='9'/>说明")]
    assert strip_control_tags(chain) == 0
    assert chain[1].text == "<quote id='9'/>说明"


@pytest.mark.parametrize(
    "text",
    [
        '```xml\n<quote id="7"/>\n```',
        '~~~xml\n<mention id="7"/>\n~~~',
        "`<refuse/>` 是标记",
        '使用 <quote id="7"/> 引用',
        "print('<mention id=\"7\"/>')",
        "<quote>合法引用</quote>",
        "<at>合法节点</at>",
        '<quote-other id="7"/>正文',
        '<mention:custom id="7"/>正文',
        '<quote id="7" extra="x"/>正文',
        "<quote id=7/>正文",
        '<refuse reason="example"/>正文',
        '<mention id="7">正文</mention>',
        "</quote>正文",
        "    <quote>缩进代码</quote>",
        '    <quote id="7"/>',
        '\t<mention id="7"/>',
    ],
)
def test_literal_control_tag_text_is_preserved(text):
    chain = [Plain(text)]
    assert strip_control_tags(chain) == 0
    assert _texts(chain) == [text]


@pytest.mark.parametrize(
    "tag", ['<quote id="7"/>', "<mention id='7' />", '<AT ID="7" />', "<refuse />"]
)
def test_leading_controls_preserve_body_whitespace(tag):
    body = "\n    <quote>正文缩进</quote>\n"
    chain = [Plain(tag + body)]
    assert strip_control_tags(chain) == 1
    assert _texts(chain) == [body]
    assert strip_control_tags(chain) == 0


def test_only_leading_controls_are_removed_across_plain_components():
    chain = [
        Plain('<quote id="7"/>'),
        Plain(' <mention id="8"/>正文'),
        Plain("<refuse/>字面文本"),
    ]
    assert strip_control_tags(chain) == 2
    assert _texts(chain) == ["", "正文", "<refuse/>字面文本"]


def test_body_in_an_earlier_component_protects_later_code():
    chain = [Plain("```xml\n"), Plain('<quote id="7"/>'), Plain("\n```")]
    original = _texts(chain)
    assert strip_control_tags(chain) == 0
    assert _texts(chain) == original


def test_non_plain_text_attributes_are_not_modified():
    component = SimpleNamespace(text='<quote id="7"/>保留')
    chain = [component, Plain("<refuse/>正文")]
    assert strip_control_tags(chain) == 0
    assert component.text == '<quote id="7"/>保留'
    assert chain[1].text == "<refuse/>正文"


@pytest.mark.parametrize(
    "parts, expected, count",
    [
        (["    ", '<quote id="7"/>'], ["    ", '<quote id="7"/>'], 0),
        (["<refuse/>\n    ", '<quote id="7"/>'], ["\n    ", '<quote id="7"/>'], 1),
        (["<refuse/>\n  ", '  <quote id="7"/>'], ["\n  ", '  <quote id="7"/>'], 1),
        (["\t", '<mention id="7"/>'], ["\t", '<mention id="7"/>'], 0),
        (["<refuse/>", '    <quote id="7"/>正文'], ["", "正文"], 2),
    ],
)
def test_indentation_context_survives_plain_boundaries(parts, expected, count):
    chain = [Plain(text) for text in parts]
    assert strip_control_tags(chain) == count
    assert _texts(chain) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_decorate_stage_keeps_literal_code_after_leading_control(
    monkeypatch, stream
):
    from astrbot.core.message.message_event_result import (
        MessageEventResult,
        ResultContentType,
    )
    from astrbot.core.pipeline.result_decorate.stage import (
        ResultDecorateStage,
        star_handlers_registry,
    )

    stage = ResultDecorateStage()
    stage.content_safe_check_reply = False
    stage.reply_prefix = ""
    stage.enable_segmented_reply = False
    stage.show_reasoning = False
    stage.reply_with_mention = False
    stage.reply_with_quote = False
    stage.forward_threshold = 1000
    stage.ctx = SimpleNamespace(
        plugin_manager=SimpleNamespace(
            context=SimpleNamespace(
                get_using_tts_provider_async=AsyncMock(return_value=None)
            )
        ),
        astrbot_config={"provider_tts_settings": {"enable": False}, "t2i": False},
    )
    body = '\n```xml\n<quote id="9"/>\n```'
    result = MessageEventResult(
        chain=[Plain('<mention id="7"/>' + body)],
        result_content_type=ResultContentType.STREAMING_FINISH
        if stream
        else ResultContentType.LLM_RESULT,
    )
    event = SimpleNamespace(
        unified_msg_origin="test:GroupMessage:example",
        get_result=lambda: result,
        plugins_name=None,
        is_stopped=lambda: False,
        get_platform_name=lambda: "test",
        get_extra=lambda *args: None,
    )
    monkeypatch.setattr(
        star_handlers_registry, "get_handlers_by_event_type", lambda *args, **kwargs: []
    )
    async for _ in stage.process(event):
        pass
    assert _texts(result.chain) == [body]
