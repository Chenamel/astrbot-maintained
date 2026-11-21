import json

from astrbot import logger
from astrbot.core.conversation_mgr import ConversationManager
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.provider.entities import ProviderRequest


async def persist_agent_history(
    conversation_manager: ConversationManager,
    *,
    event: AstrMessageEvent,
    req: ProviderRequest,
    summary_note: str,
) -> None:
    """Persist agent interaction into conversation history."""
    if not req or not req.conversation:
        return

    latest_conv = None
    try:
        latest_conv = await conversation_manager.get_conversation(
            event.unified_msg_origin,
            req.conversation.cid,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to reload latest conversation history: %s", exc)

    raw_history = (
        latest_conv.history if latest_conv is not None else req.conversation.history
    )
    history = []
    try:
        history = json.loads(raw_history or "[]")
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to parse conversation history: %s", exc)
    history.append({"role": "user", "content": "Output your last task result below."})
    history.append({"role": "assistant", "content": summary_note})
    await conversation_manager.update_conversation(
        event.unified_msg_origin,
        req.conversation.cid,
        history=history,
    )
