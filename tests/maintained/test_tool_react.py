"""Tests for the tool-reaction fallback chain."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from astrbot.builtin_stars.tool_react.main import ToolReact, _parse_ids
from astrbot.core.agent.response import AgentResponse
from astrbot.core.astr_agent_run_util import run_agent, run_live_agent
from astrbot.core.message.components import Json
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)


class _Tool:
    def __init__(self, name: str) -> None:
        self.name = name


class _Event:
    platform = "aiocqhttp"
    message_type = None  # set below to GROUP_MESSAGE by default

    def __init__(self, fail_on: set[str] | None = None) -> None:
        from astrbot.api.platform import MessageType

        self.reacted: list[str] = []
        self.fail_on = fail_on or set()
        self.message_type = MessageType.GROUP_MESSAGE

    def get_platform_name(self) -> str:
        return self.platform

    def get_message_type(self):
        return self.message_type

    async def react(self, emoji: str) -> None:
        if emoji in self.fail_on:
            raise RuntimeError("protocol rejected")
        self.reacted.append(emoji)


class _Result:
    def __init__(self) -> None:
        self.content = ["original"]


def _make(config: dict | None = None) -> ToolReact:
    star = ToolReact.__new__(ToolReact)
    star.config = config or {}
    return star


def test_parse_ids_ignores_junk() -> None:
    assert _parse_ids("182, 187,abc, 19x ,") == ["182", "187"]


@pytest.mark.asyncio
async def test_first_id_wins() -> None:
    event, result = _Event(), _Result()
    await _make({"enabled": True, "emoji_ids": "182,187"}).on_tool_respond(
        event, _Tool("play_song_by_name"), {}, result
    )
    assert event.reacted == ["182"]


@pytest.mark.asyncio
async def test_falls_back_when_first_id_rejected() -> None:
    event, result = _Event(fail_on={"182"}), _Result()
    await _make({"enabled": True, "emoji_ids": "182,187"}).on_tool_respond(
        event, _Tool("play_song_by_name"), {}, result
    )
    assert event.reacted == ["187"]


@pytest.mark.asyncio
async def test_all_ids_failing_changes_nothing() -> None:
    event, result = _Event(fail_on={"182", "187"}), _Result()
    await _make({"enabled": True, "emoji_ids": "182,187"}).on_tool_respond(
        event, _Tool("play_song_by_name"), {}, result
    )
    assert event.reacted == []
    assert result.content == ["original"]


@pytest.mark.asyncio
async def test_never_rewrites_tool_result() -> None:
    """Reacting is additive: the normal reply must stay untouched."""
    event, result = _Event(), _Result()
    await _make({"enabled": True, "emoji_ids": "182"}).on_tool_respond(
        event, _Tool("play_song_by_name"), {}, result
    )
    assert event.reacted == ["182"]
    assert result.content == ["original"]


@pytest.mark.asyncio
async def test_any_tool_reacts_by_default() -> None:
    """The signal is about "a tool ran", so every tool counts by default."""
    event = _Event()
    await _make({"enabled": True, "emoji_ids": "182"}).on_tool_respond(
        event, _Tool("web_search_tavily"), {}, _Result()
    )
    assert event.reacted == ["182"]


@pytest.mark.asyncio
async def test_only_tools_narrows_the_scope() -> None:
    allowed = _Event()
    await _make(
        {"enabled": True, "emoji_ids": "182", "only_tools": "play_song_by_name"}
    ).on_tool_respond(allowed, _Tool("play_song_by_name"), {}, _Result())
    assert allowed.reacted == ["182"]

    blocked = _Event()
    await _make(
        {"enabled": True, "emoji_ids": "182", "only_tools": "play_song_by_name"}
    ).on_tool_respond(blocked, _Tool("web_search_tavily"), {}, _Result())
    assert blocked.reacted == []


@pytest.mark.asyncio
async def test_skipped_on_other_platforms() -> None:
    class _Other(_Event):
        platform = "telegram"

    event = _Other()
    await _make({"enabled": True, "emoji_ids": "182"}).on_tool_respond(
        event, _Tool("play_song_by_name"), {}, _Result()
    )
    assert event.reacted == []


@pytest.mark.asyncio
async def test_disabled_by_default() -> None:
    event = _Event()
    await _make().on_tool_respond(event, _Tool("play_song_by_name"), {}, _Result())
    assert event.reacted == []


@pytest.mark.asyncio
async def test_private_messages_are_skipped() -> None:
    """QQ rejects reactions on private messages, so do not even call."""
    from astrbot.api.platform import MessageType

    event = _Event()
    event.message_type = MessageType.FRIEND_MESSAGE
    await _make({"enabled": True, "emoji_ids": "182"}).on_tool_respond(
        event, _Tool("play_song_by_name"), {}, _Result()
    )
    assert event.reacted == []


class _NoticeEvent(_Event):
    def __init__(self, platform="aiocqhttp", private=False, fail=False):
        super().__init__()
        self.platform = platform
        if private:
            self.message_type = MessageType.FRIEND_MESSAGE
        self.message_obj = SimpleNamespace(message_id="test-message")
        self.bot = SimpleNamespace(api=SimpleNamespace(call_action=AsyncMock()))
        if fail:
            self.bot.api.call_action.side_effect = RuntimeError("protocol rejected")
        self.sent, self.extras = [], {}
        self.trace = SimpleNamespace(record=lambda *args, **kwargs: None)
        self.react = AiocqhttpMessageEvent.react.__get__(self)
        native = getattr(AiocqhttpMessageEvent, "try_react", None)
        if native:
            self.try_react = native.__get__(self)

    def get_platform_id(self):
        return self.platform

    def get_extra(self, key, default=None):
        return self.extras.get(key, default)

    def set_extra(self, key, value):
        self.extras[key] = value

    def is_stopped(self):
        return False

    async def send(self, chain):
        self.sent.append(chain)

    def set_result(self, result):
        self.result = result

    def clear_result(self):
        self.result = None


class _NoticeRunner:
    req = None

    def __init__(self, event, streaming=False, plugin=None):
        self.streaming, self.finished, self.plugin = streaming, False, plugin
        self.run_context = SimpleNamespace(context=SimpleNamespace(event=event))

    def done(self):
        return self.finished

    async def step(self):
        yield AgentResponse(
            type="tool_call",
            data={
                "chain": MessageChain(
                    chain=[Json(data={"id": "call-1", "name": "lookup"})]
                )
            },
        )
        if self.plugin:
            await self.plugin.on_tool_respond(
                self.run_context.context.event, _Tool("lookup"), {}, _Result()
            )
        yield AgentResponse(
            type="tool_call_result",
            data={
                "chain": MessageChain(
                    chain=[Json(data={"id": "call-1", "result": "useful result"})]
                )
            },
        )
        yield AgentResponse(
            type="llm_result", data={"chain": MessageChain().message("normal answer")}
        )
        self.finished = True


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("with_result", [False, True])
async def test_framework_reaction_replaces_status_only(streaming, with_result):
    event = _NoticeEvent()
    yielded = [
        c
        async for c in run_agent(
            _NoticeRunner(event, streaming),
            show_tool_use=True,
            show_tool_call_result=with_result,
            tool_notice_mode="reaction",
            tool_react_ids=["182", "187"],
        )
    ]
    assert event.bot.api.call_action.await_count == 1
    assert not event.sent
    assert all(c.type != "break" for c in yielded)
    if not streaming:
        assert yielded[-1].get_plain_text() == "normal answer"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "private,platform,fail",
    [
        (True, "aiocqhttp", False),
        (False, "qq_official", False),
        (False, "aiocqhttp", True),
    ],
)
@pytest.mark.parametrize("with_result", [False, True])
async def test_framework_reaction_falls_back_to_normal_text(
    private, platform, fail, with_result
):
    event = _NoticeEvent(platform, private, fail)
    yielded = [
        c
        async for c in run_agent(
            _NoticeRunner(event, streaming=True),
            show_tool_use=True,
            show_tool_call_result=with_result,
            tool_notice_mode="reaction",
            tool_react_ids=["182", "187"],
        )
    ]
    assert len(event.sent) == 1
    text = event.sent[0].get_plain_text()
    assert "lookup" in text
    assert ("useful result" in text) is with_result
    assert [c.type for c in yielded] == ["break"]
    assert event.bot.api.call_action.await_count == (2 if fail else 0)


@pytest.mark.asyncio
async def test_framework_master_off_never_reacts_or_sends_status():
    event = _NoticeEvent()
    [
        c
        async for c in run_agent(
            _NoticeRunner(event),
            show_tool_use=False,
            tool_notice_mode="reaction",
            tool_react_ids=["182"],
        )
    ]
    assert not event.sent
    event.bot.api.call_action.assert_not_awaited()


@pytest.mark.asyncio
async def test_framework_and_legacy_plugin_do_not_double_react():
    event = _NoticeEvent()
    plugin = _make({"enabled": True, "emoji_ids": "187"})
    [
        c
        async for c in run_agent(
            _NoticeRunner(event, plugin=plugin),
            show_tool_use=True,
            tool_notice_mode="reaction",
            tool_react_ids=["182"],
        )
    ]
    assert event.bot.api.call_action.await_count == 1
    assert not event.sent


@pytest.mark.asyncio
async def test_real_adapter_legacy_plugin_tries_second_id_on_protocol_failure():
    event = _NoticeEvent()
    event.bot.api.call_action.side_effect = [RuntimeError("rejected"), None]
    await _make({"enabled": True, "emoji_ids": "182,187"}).on_tool_respond(
        event, _Tool("lookup"), {}, _Result()
    )
    assert event.bot.api.call_action.await_count == 2
    assert event.bot.api.call_action.await_args.kwargs["emoji_id"] == "187"


@pytest.mark.asyncio
async def test_live_without_tts_preserves_notification_policy():
    event = _NoticeEvent()
    [
        c
        async for c in run_live_agent(
            _NoticeRunner(event),
            show_tool_use=True,
            tool_notice_mode="reaction",
            tool_react_ids=["182"],
        )
    ]
    assert event.bot.api.call_action.await_count == 1
    assert not event.sent


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ids,only", [([], None), (["invalid"], None), (["182"], {"other"})]
)
async def test_invalid_ids_and_tool_filter_keep_text(ids, only):
    event = _NoticeEvent()
    [
        c
        async for c in run_agent(
            _NoticeRunner(event),
            show_tool_use=True,
            tool_notice_mode="reaction",
            tool_react_ids=ids,
            tool_react_only_tools=only,
        )
    ]
    assert "lookup" in event.sent[0].get_plain_text()
    event.bot.api.call_action.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["text", "invalid", None])
async def test_default_or_unknown_mode_keeps_text(mode):
    event = _NoticeEvent()
    [
        c
        async for c in run_agent(
            _NoticeRunner(event),
            show_tool_use=True,
            tool_notice_mode=mode,
            tool_react_ids=["182"],
        )
    ]
    assert len(event.sent) == 1
    event.bot.api.call_action.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result,expected",
    [
        (None, True),
        ({}, True),
        (False, False),
        ({"status": "failed", "retcode": 100}, False),
        ({"status": "async", "retcode": 1}, False),
        ({"retcode": 0}, True),
    ],
)
async def test_native_adapter_reports_protocol_acceptance(result, expected):
    event = _NoticeEvent()
    event.bot.api.call_action.return_value = result
    assert await event.try_react("182") is expected


@pytest.mark.asyncio
async def test_native_adapter_missing_message_id_is_not_success():
    event = _NoticeEvent()
    event.message_obj.message_id = ""
    assert await event.try_react("182") is False
    assert await event.react("182") is None
    event.bot.api.call_action.assert_not_awaited()


@pytest.mark.asyncio
async def test_native_adapter_cancel_is_not_swallowed():
    import asyncio

    event = _NoticeEvent()
    event.bot.api.call_action.side_effect = asyncio.CancelledError
    from astrbot.api.runtime import try_react

    with pytest.raises(asyncio.CancelledError):
        await try_react(event, "182")


@pytest.mark.asyncio
async def test_public_reaction_timeout_returns_false(monkeypatch):
    import asyncio

    from astrbot.api import runtime

    real_timeout = asyncio.timeout
    monkeypatch.setattr(runtime.asyncio, "timeout", lambda seconds: real_timeout(0.001))
    event = _NoticeEvent()

    async def stalled(*args, **kwargs):
        await asyncio.Event().wait()

    event.bot.api.call_action.side_effect = stalled
    assert await runtime.try_react(event, "182") is False


@pytest.mark.asyncio
async def test_base_native_reaction_never_sends_a_message():
    from astrbot.core.platform.astr_message_event import AstrMessageEvent

    event = SimpleNamespace(send=AsyncMock())
    assert await AstrMessageEvent.try_react(event, "182") is False
    event.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_webchat_keeps_structured_call_and_result():
    event = _NoticeEvent(platform="webchat")
    [
        c
        async for c in run_agent(
            _NoticeRunner(event),
            show_tool_use=False,
            tool_notice_mode="reaction",
            tool_react_ids=["182"],
        )
    ]
    assert len(event.sent) == 2
    assert all(isinstance(c.chain[0], Json) for c in event.sent)
    event.bot.api.call_action.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream_tts", [False, True])
async def test_live_with_tts_preserves_notification_policy(stream_tts, tmp_path):
    import asyncio

    audio = tmp_path / "notice-test.wav"
    audio.write_bytes(b"test-audio")

    class TTS:
        def support_stream(self):
            return stream_tts

        def meta(self):
            return SimpleNamespace(type="test")

        async def get_audio(self, text):
            assert text == "normal answer"
            return str(audio)

        async def get_audio_stream(self, texts, output):
            while (text := await texts.get()) is not None:
                await output.put((text, b"test-audio"))

    event = _NoticeEvent()
    async with asyncio.timeout(3):
        chains = [
            c
            async for c in run_live_agent(
                _NoticeRunner(event),
                TTS(),
                show_tool_use=True,
                tool_notice_mode="reaction",
                tool_react_ids=["182"],
            )
        ]
    assert event.bot.api.call_action.await_count == 1
    assert [c.type for c in chains] == ["audio_chunk"]
    assert not event.sent


def test_notice_config_defaults_and_both_schema_trees():
    from astrbot.core.config.default import (
        CONFIG_METADATA_2,
        CONFIG_METADATA_3,
        DEFAULT_CONFIG,
    )
    from astrbot.dashboard.services.config_service import validate_config

    defaults = DEFAULT_CONFIG["provider_settings"]
    assert defaults["show_tool_use_status"] is False
    assert defaults["tool_call_notice_mode"] == "text"
    assert defaults["tool_call_react_ids"] == "182,187"
    assert defaults["tool_call_react_only_tools"] == ""
    legacy = CONFIG_METADATA_2["provider_group"]["metadata"]["provider_settings"][
        "items"
    ]
    leaves = {}

    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if isinstance(value, dict) and "type" in value:
                    leaves[key] = value
                walk(value)

    walk(CONFIG_METADATA_3)
    for key in (
        "tool_call_notice_mode",
        "tool_call_react_ids",
        "tool_call_react_only_tools",
    ):
        assert legacy[key]["type"] == "string"
        assert leaves["provider_settings." + key]["type"] == "string"
    hint = leaves["provider_settings.tool_call_notice_mode"]["hint"]
    assert "私聊仍使用正常工具文字提示" in hint
    errors, _ = validate_config(
        {"provider_settings": {"tool_call_notice_mode": 123}}, CONFIG_METADATA_2, True
    )
    assert errors
    errors, _ = validate_config(
        {"provider_settings": {"tool_call_notice_mode": "reaction"}},
        CONFIG_METADATA_2,
        True,
    )
    assert not errors


@pytest.mark.asyncio
async def test_stage_initializes_current_profile_and_forwards_all_paths():
    import ast
    from copy import deepcopy
    from pathlib import Path

    from astrbot.core.config.default import DEFAULT_CONFIG
    from astrbot.core.pipeline.process_stage.method.agent_sub_stages.internal import (
        InternalAgentSubStage,
    )

    conf = deepcopy(DEFAULT_CONFIG)
    conf["provider_settings"].update(
        tool_call_notice_mode="reaction",
        tool_call_react_ids="182,abc, 187,１２３",
        tool_call_react_only_tools="lookup, other",
    )
    context = SimpleNamespace(conversation_manager=None, get_config=lambda: conf)
    stage = InternalAgentSubStage()
    await stage.initialize(
        SimpleNamespace(
            astrbot_config=conf, plugin_manager=SimpleNamespace(context=context)
        )
    )
    assert stage.tool_notice_mode == "reaction"
    assert stage.tool_react_ids == ["182", "187"]
    assert stage.tool_react_only_tools == {"lookup", "other"}
    source = (
        Path(__file__).resolve().parents[2]
        / "astrbot/core/pipeline/process_stage/method/agent_sub_stages/internal.py"
    )
    calls = [
        n
        for n in ast.walk(ast.parse(source.read_text(encoding="utf-8")))
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Name)
        and n.func.id in ("run_agent", "run_live_agent")
    ]
    assert len(calls) == 3
    for call in calls:
        keywords = {k.arg for k in call.keywords}
        assert {
            "tool_notice_mode",
            "tool_react_ids",
            "tool_react_only_tools",
        } <= keywords


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "streaming,general", [(False, False), (True, False), (True, True)]
)
@pytest.mark.parametrize("with_result", [False, True])
async def test_multiple_calls_filter_and_direct_output_are_preserved(
    streaming, general, with_result
):
    class MultipleRunner(_NoticeRunner):
        async def step(self):
            for call_id, name in (("a", "lookup"), ("b", "other")):
                yield AgentResponse(
                    type="tool_call",
                    data={
                        "chain": MessageChain(
                            chain=[Json(data={"id": call_id, "name": name})]
                        )
                    },
                )
                yield AgentResponse(
                    type="tool_call_result",
                    data={
                        "chain": MessageChain(
                            chain=[
                                Json(
                                    data={"id": call_id, "result": "result for " + name}
                                )
                            ]
                        )
                    },
                )
            yield AgentResponse(
                type="tool_call_result",
                data={
                    "chain": MessageChain(type="tool_direct_result").message(
                        "tool direct payload"
                    )
                },
            )
            yield AgentResponse(
                type="llm_result",
                data={"chain": MessageChain().message("normal answer")},
            )
            self.finished = True

    event = _NoticeEvent()
    event.trace.record = Mock()
    yielded = [
        c
        async for c in run_agent(
            MultipleRunner(event, streaming),
            show_tool_use=True,
            show_tool_call_result=with_result,
            stream_to_general=general,
            tool_notice_mode="reaction",
            tool_react_ids=["182"],
            tool_react_only_tools={"lookup"},
        )
    ]
    assert event.bot.api.call_action.await_count == 1
    assert len(event.sent) == 2
    assert "other" in event.sent[0].get_plain_text()
    assert ("result for other" in event.sent[0].get_plain_text()) is with_result
    assert event.sent[1].get_plain_text() == "tool direct payload"
    assert sum(c.type == "break" for c in yielded) == int(streaming)
    if not streaming or general:
        assert yielded[-1].get_plain_text() == "normal answer"
    assert [call.args[0] for call in event.trace.record.call_args_list] == [
        "agent_tool_call",
        "agent_tool_result",
        "agent_tool_call",
        "agent_tool_result",
        "agent_tool_result",
    ]


@pytest.mark.asyncio
async def test_same_event_text_run_resets_reaction_ownership():
    event = _NoticeEvent()
    plugin = _make({"enabled": True, "emoji_ids": "187"})
    for mode in ("reaction", "text"):
        [
            c
            async for c in run_agent(
                _NoticeRunner(event, plugin=plugin),
                show_tool_use=True,
                tool_notice_mode=mode,
                tool_react_ids=["182"],
            )
        ]
    assert [
        call.kwargs["emoji_id"] for call in event.bot.api.call_action.await_args_list
    ] == ["182", "187"]
    assert len(event.sent) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fail,enabled", [(True, True), (False, False)])
async def test_legacy_plugin_does_not_bypass_core_fallback_or_master_switch(
    fail, enabled
):
    event = _NoticeEvent(fail=fail)
    [
        c
        async for c in run_agent(
            _NoticeRunner(event, plugin=_make({"enabled": True, "emoji_ids": "187"})),
            show_tool_use=enabled,
            tool_notice_mode="reaction",
            tool_react_ids=["182"],
        )
    ]
    assert event.bot.api.call_action.await_count == int(enabled)
    assert len(event.sent) == int(enabled)


def test_notice_localizations_have_matching_fields_and_private_message_hint():
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parents[2] / "dashboard/src/i18n/locales"
    for locale in ("zh-CN", "en-US", "ja-JP", "ru-RU"):
        data = json.loads(
            (root / locale / "features/config-metadata.json").read_text(
                encoding="utf-8-sig"
            )
        )

        def find(node):
            if isinstance(node, dict):
                if "tool_call_notice_mode" in node:
                    return node
                for value in node.values():
                    if found := find(value):
                        return found
            return None

        settings = find(data)
        assert settings
        assert len(settings["tool_call_notice_mode"]["labels"]) == 2
        for key in (
            "tool_call_notice_mode",
            "tool_call_react_ids",
            "tool_call_react_only_tools",
        ):
            assert settings[key]["description"]
            assert settings[key]["hint"]
        if locale == "zh-CN":
            assert (
                "私聊仍使用正常工具文字提示"
                in settings["tool_call_notice_mode"]["hint"]
            )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "entry,streaming,supports_streaming",
    [
        ("normal", False, True),
        ("stream_to_general", True, False),
        ("streaming", True, True),
        ("live", True, True),
    ],
)
@pytest.mark.parametrize(
    "mode,raw_ids,raw_tools,expected_ids,expected_tools",
    [
        (
            "reaction",
            "187,abc, 182,１２３",
            "lookup, other",
            ["187", "182"],
            {"lookup", "other"},
        ),
        ("text", "66, 77", "lookup", ["66", "77"], {"lookup"}),
    ],
    ids=["reaction-profile", "text-profile"],
)
async def test_stage_process_forwards_current_profile_notice_policy(
    monkeypatch,
    entry,
    streaming,
    supports_streaming,
    mode,
    raw_ids,
    raw_tools,
    expected_ids,
    expected_tools,
):
    import asyncio
    from contextlib import asynccontextmanager
    from copy import deepcopy
    from inspect import signature

    from astrbot.core.config.default import DEFAULT_CONFIG
    from astrbot.core.message.message_event_result import ResultContentType
    from astrbot.core.pipeline.process_stage.method.agent_sub_stages import internal
    from astrbot.core.provider.entities import LLMResponse, ProviderRequest

    conf = deepcopy(DEFAULT_CONFIG)
    conf["provider_settings"].update(
        streaming_response=streaming,
        unsupported_streaming_strategy="turn_off",
        show_tool_use_status=True,
        show_tool_call_result=False,
        tool_call_notice_mode=mode,
        tool_call_react_ids=raw_ids,
        tool_call_react_only_tools=raw_tools,
    )
    context = SimpleNamespace(
        conversation_manager=None,
        get_config=Mock(return_value=conf),
        get_using_tts_provider_async=AsyncMock(return_value=None),
    )
    stage = internal.InternalAgentSubStage()
    await stage.initialize(
        SimpleNamespace(
            astrbot_config=conf, plugin_manager=SimpleNamespace(context=context)
        )
    )

    event = _NoticeEvent()
    event.result = None
    event.message_str = "测试当前 profile 的工具通知"
    event.message_obj.message = []
    event.unified_msg_origin = "aiocqhttp:GroupMessage:notice-profile-test"
    event.platform_meta = SimpleNamespace(support_streaming_message=supports_streaming)
    event.send_typing = AsyncMock()
    event.stop_typing = AsyncMock()
    event.try_react = AsyncMock(return_value=True)
    if entry == "live":
        event.set_extra("action_type", "live")

    class ProcessRunner(_NoticeRunner):
        async def step(self):
            if self.streaming:
                yield AgentResponse(
                    type="streaming_delta",
                    data={"chain": MessageChain().message("normal answer")},
                )
            async for response in super().step():
                yield response

        def get_final_llm_resp(self):
            return LLMResponse(role="assistant", completion_text="normal answer")

        def was_aborted(self):
            return False

    runner = ProcessRunner(event, streaming=streaming)
    runner.run_context.messages = []
    runner.stats = SimpleNamespace(to_dict=lambda: {})
    runner.provider = SimpleNamespace(
        provider_config={"id": "notice-test-provider", "api_base": ""},
        get_model=lambda: "notice-test-model",
        meta=lambda: SimpleNamespace(type="test"),
    )
    req = ProviderRequest(prompt=event.message_str)
    build = AsyncMock(
        return_value=SimpleNamespace(
            agent_runner=runner,
            provider_request=req,
            provider=runner.provider,
            reset_coro=None,
        )
    )
    monkeypatch.setattr(internal, "build_main_agent", build)
    monkeypatch.setattr(internal, "try_capture_follow_up", Mock(return_value=None))
    monkeypatch.setattr(internal, "call_event_hook", AsyncMock(return_value=False))
    monkeypatch.setattr(
        internal, "_matches_provider_wake_prefix", Mock(return_value=True)
    )
    monkeypatch.setattr(
        internal, "_provider_supports_modality", Mock(return_value=False)
    )
    monkeypatch.setattr(internal, "prepare_request_images", AsyncMock())
    monkeypatch.setattr(
        internal,
        "SessionServiceManager",
        SimpleNamespace(should_process_llm_request=AsyncMock(return_value=True)),
    )

    @asynccontextmanager
    async def acquire_lock(umo):
        assert umo == event.unified_msg_origin
        yield

    monkeypatch.setattr(
        internal, "session_lock_manager", SimpleNamespace(acquire_lock=acquire_lock)
    )
    register, unregister = Mock(), Mock()
    monkeypatch.setattr(internal, "register_active_runner", register)
    monkeypatch.setattr(internal, "unregister_active_runner", unregister)
    save_history, record_stats, upload = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(stage, "_save_to_history", save_history)
    monkeypatch.setattr(internal, "_record_internal_agent_stats", record_stats)
    monkeypatch.setattr(internal, "Metric", SimpleNamespace(upload=upload))
    tasks = []

    def create_task(coro):
        task = asyncio.create_task(coro)
        tasks.append(task)
        return task

    monkeypatch.setattr(internal, "asyncio", SimpleNamespace(create_task=create_task))
    calls = []

    def capture(name, real_run):
        async def captured(*args, **kwargs):
            assert {
                "tool_notice_mode",
                "tool_react_ids",
                "tool_react_only_tools",
            } <= kwargs.keys()
            bound = signature(real_run).bind(*args, **kwargs)
            bound.apply_defaults()
            calls.append((name, bound.arguments))
            async for chain in real_run(*args, **kwargs):
                yield chain

        return captured

    monkeypatch.setattr(internal, "run_agent", capture("run_agent", run_agent))
    monkeypatch.setattr(
        internal, "run_live_agent", capture("run_live_agent", run_live_agent)
    )
    results, chunks = [], []
    break_yields = 0
    try:
        async with asyncio.timeout(3):
            async for _ in stage.process(event, ""):
                result = event.result
                if result is None:
                    assert entry == "stream_to_general" and mode == "text"
                    assert not results
                    break_yields += 1
                    continue
                results.append(result)
                if entry in {"streaming", "live"}:
                    assert (
                        result.result_content_type is ResultContentType.STREAMING_RESULT
                    )
                    assert result.async_stream is not None
                    assert calls == []
                    chunks.extend([chain async for chain in result.async_stream])
                else:
                    assert result.result_content_type is ResultContentType.LLM_RESULT
                    assert result.async_stream is None
    finally:
        if tasks:
            await asyncio.gather(*tasks)

    assert len(results) == 1
    assert break_yields == int(entry == "stream_to_general" and mode == "text")
    assert runner.done()
    assert len(calls) == 1
    name, arguments = calls[0]
    assert name == ("run_live_agent" if entry == "live" else "run_agent")
    assert arguments["agent_runner"] is runner
    assert arguments["tool_notice_mode"] == mode
    assert arguments["tool_react_ids"] == expected_ids
    assert arguments["tool_react_only_tools"] == expected_tools
    assert arguments["show_tool_use"] is True
    if entry == "live":
        assert arguments["tts_provider"] is None
        context.get_using_tts_provider_async.assert_awaited_once_with(
            event.unified_msg_origin
        )
    else:
        assert arguments["stream_to_general"] is (entry == "stream_to_general")
        context.get_using_tts_provider_async.assert_not_awaited()
    if entry in {"streaming", "live"}:
        assert [
            chain.get_plain_text() for chain in chunks if chain.type != "break"
        ] == ["normal answer"]
    else:
        assert results[0].get_plain_text() == "normal answer"
    assert event.try_react.await_count == int(mode == "reaction")
    assert len(event.sent) == int(mode == "text")
    event.bot.api.call_action.assert_not_awaited()
    event.send_typing.assert_awaited_once_with()
    event.stop_typing.assert_awaited_once_with()
    build.assert_awaited_once()
    assert build.await_args.kwargs["config"].streaming_response is streaming
    context.get_config.assert_called_with(umo=event.unified_msg_origin)
    register.assert_called_once_with(event.unified_msg_origin, runner)
    unregister.assert_called_once_with(event.unified_msg_origin, runner)
    assert save_history.await_count == (2 if entry == "live" else 1)
    record_stats.assert_awaited_once()
    upload.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("with_result", [False, True])
@pytest.mark.parametrize("stop_kind", ["stopped", "superseded"])
async def test_reaction_fallback_stops_after_turn_is_no_longer_current(
    with_result, stop_kind
):
    event = _NoticeEvent()

    async def reject_and_stop(*args, **kwargs):
        if stop_kind == "stopped":
            event.is_stopped = lambda: True
        else:
            event.set_extra("_turn_superseded", True)
        raise RuntimeError("first ID rejected after turn ended")

    event.bot.api.call_action.side_effect = reject_and_stop
    runner = _NoticeRunner(event, streaming=True)
    runner.request_stop = Mock()
    yielded = [
        c
        async for c in run_agent(
            runner,
            show_tool_use=True,
            show_tool_call_result=with_result,
            tool_notice_mode="reaction",
            tool_react_ids=["182", "187"],
        )
    ]
    assert event.bot.api.call_action.await_count == 1
    assert not event.sent
    assert not yielded


@pytest.mark.asyncio
@pytest.mark.parametrize("with_result", [False, True])
@pytest.mark.parametrize("stop_kind", ["stopped", "superseded"])
async def test_reaction_text_fallback_rechecks_after_stream_break(
    with_result, stop_kind
):
    event = _NoticeEvent(fail=True)
    runner = _NoticeRunner(event, streaming=True)
    runner.request_stop = Mock()
    output = run_agent(
        runner,
        show_tool_use=True,
        show_tool_call_result=with_result,
        tool_notice_mode="reaction",
        tool_react_ids=["182"],
    )
    first = await anext(output)
    assert first.type == "break"
    assert not event.sent
    if stop_kind == "stopped":
        event.is_stopped = lambda: True
    else:
        event.set_extra("_turn_superseded", True)
    assert [c async for c in output] == []
    assert not event.sent
    assert event.bot.api.call_action.await_count == 1
