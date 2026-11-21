"""Behaviour of the additive runtime-helper module under degradation."""

import os
import pathlib

import pytest

import astrbot.api.runtime as runtime


def test_available_is_boolean():
    assert isinstance(runtime.available(), bool)


def test_data_path_is_absolute_string():
    value = runtime.get_astrbot_data_path()
    assert isinstance(value, str)
    assert value.strip()
    assert os.path.isabs(value)


def test_data_path_falls_back_to_cwd_data():
    if runtime.available():
        return
    assert pathlib.Path(runtime.get_astrbot_data_path()) == pathlib.Path.cwd() / "data"


@pytest.mark.asyncio
async def test_extract_quoted_images_returns_empty_list_when_absent():
    if runtime.available():
        return
    result = await runtime.extract_quoted_message_images(object(), object())
    assert result == []


@pytest.mark.asyncio
async def test_download_fails_loudly_when_absent():
    if runtime.available():
        return
    with pytest.raises(RuntimeError):
        await runtime.download_image_by_url("https://example.com/a.png")


def test_hook_timing_constants_match_the_contract():
    assert runtime.HOOK_TIMING_ENHANCED == "enhanced"
    assert runtime.HOOK_TIMING_LEGACY == "legacy"
    assert runtime.hook_timing_mode() in (
        runtime.HOOK_TIMING_ENHANCED,
        runtime.HOOK_TIMING_LEGACY,
    )


def test_hook_timing_mode_falls_back_when_core_is_absent(monkeypatch):
    monkeypatch.setattr(runtime, "resolve", lambda *args, **kwargs: None)
    assert runtime.hook_timing_mode() == runtime.HOOK_TIMING_LEGACY


def test_hook_timing_mode_round_trips_and_rejects_unknown_values():
    core_config = pytest.importorskip("astrbot.core.config.agent_runner")
    original = runtime.hook_timing_mode()
    try:
        core_config.set_hook_timing_mode(runtime.HOOK_TIMING_ENHANCED)
        assert runtime.hook_timing_mode() == runtime.HOOK_TIMING_ENHANCED
        core_config.set_hook_timing_mode(runtime.HOOK_TIMING_LEGACY)
        assert runtime.hook_timing_mode() == runtime.HOOK_TIMING_LEGACY
        # An invalid mode must keep the default instead of switching semantics.
        core_config.set_hook_timing_mode("not-a-mode")
        assert runtime.hook_timing_mode() == runtime.HOOK_TIMING_LEGACY
    finally:
        core_config.set_hook_timing_mode(original)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "value,expected",
    [(True, True), (False, False), (None, False), (1, False), ({}, False)],
)
async def test_native_reaction_requires_explicit_true(value, expected):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from astrbot.api.platform import MessageType

    event = SimpleNamespace(
        get_platform_name=lambda: "aiocqhttp",
        get_message_type=lambda: MessageType.GROUP_MESSAGE,
        try_react=AsyncMock(return_value=value),
        react=AsyncMock(),
    )
    assert await runtime.try_react(event, "182") is expected
    event.try_react.assert_awaited_once_with("182")
    event.react.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("emoji", [None, 182, "", "１２３", "abc", "1,2", " 182"])
async def test_native_reaction_rejects_invalid_ids_without_calling_adapter(emoji):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    event = SimpleNamespace(try_react=AsyncMock(), react=AsyncMock())
    assert await runtime.try_react(event, emoji) is False
    event.try_react.assert_not_awaited()
    event.react.assert_not_awaited()


@pytest.mark.asyncio
async def test_native_reaction_missing_capability_does_not_use_legacy_react():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from astrbot.api.platform import MessageType

    event = SimpleNamespace(
        get_platform_name=lambda: "aiocqhttp",
        get_message_type=lambda: MessageType.GROUP_MESSAGE,
        react=AsyncMock(),
    )
    assert await runtime.try_react(event, "182") is False
    assert await runtime.try_react(None, "182") is False
    event.react.assert_not_awaited()
