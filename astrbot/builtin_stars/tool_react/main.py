"""Legacy completion reactions, separate from normal model replies.

The framework's AI configuration owns replacement of tool-status text. When
reaction mode owns the current call this plugin skips it, including text
fallback, so an enabled legacy plugin cannot produce a second reaction.
Outside that mode the plugin retains its independent enabled/ID/tool filters.
A completion signal does not guarantee business success; results stay intact.
"""

from __future__ import annotations

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.event.extras import tool_notice_managed
from astrbot.api.platform import MessageType
from astrbot.api.runtime import try_react
from astrbot.api.star import Context, Star

#: Tools that are never worth a signal (internal bookkeeping).
EXCLUDED_TOOLS: frozenset[str] = frozenset()


def _parse_ids(raw: str) -> list[str]:
    """Turn ``"182, 187"`` into ``["182", "187"]``, dropping anything odd."""
    return [
        part.strip() for part in str(raw or "").split(",") if part.strip().isdigit()
    ]


def _parse_names(raw: str) -> set[str]:
    """Turn ``"web_search, play_song_by_name"`` into a set of tool names."""
    return {part.strip() for part in str(raw or "").split(",") if part.strip()}


class ToolReact(Star):
    """React when configured tools complete; not a business-success receipt."""

    def __init__(self, context: Context, config: dict | None = None) -> None:
        super().__init__(context)
        self.config = config or {}

    @filter.on_llm_tool_respond()
    async def on_tool_respond(
        self, event: AstrMessageEvent, tool, tool_args, tool_result
    ):
        """工具执行完就贴表情：按配置顺序尝试，第一个成功即停。"""
        if not self.config.get("enabled", False) or tool_notice_managed(event):
            return
        if event.get_platform_name() != "aiocqhttp":
            return
        # QQ rejects reactions on private messages ("emoji reactions are not
        # supported on private messages"), so only group traffic is eligible.
        if event.get_message_type() != MessageType.GROUP_MESSAGE:
            return

        name = getattr(tool, "name", "") or ""
        if name in EXCLUDED_TOOLS:
            return

        only = _parse_names(self.config.get("only_tools") or "")
        if only and name not in only:
            return

        ids = _parse_ids(self.config.get("emoji_ids") or "")
        if not ids:
            return

        for emoji_id in ids:
            if callable(getattr(event, "try_react", None)):
                if not await try_react(event, emoji_id):
                    continue
            else:
                # Legacy adapters expose only react(); preserve their contract.
                try:
                    await event.react(emoji_id)
                except Exception as exc:
                    logger.debug(f"[tool-react] 表情 {emoji_id} 失败: {exc}")
                    continue
            logger.debug(f"[tool-react] {name} 完成，已贴表情 {emoji_id}")
            return
