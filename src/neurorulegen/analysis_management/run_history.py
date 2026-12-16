"""Compact message history reconstructed from a LangGraph checkpoint branch."""

from typing import Any


MESSAGE_CHANNELS = ("messages", "writer_messages", "critic_messages")


def _field(value: Any, name: str, default: Any = None) -> Any:
    return value.get(name, default) if isinstance(value, dict) else getattr(value, name, default)


def _safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(key): _safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_safe(item) for item in value]
    if hasattr(value, "model_dump"):
        return _safe(value.model_dump())
    return str(value)


def serialize_message(message: Any, channel: str | None = None) -> dict[str, Any]:
    kind = str(_field(message, "type", ""))
    role = {
        "system": "System",
        "human": "User",
        "ai": "AI",
        "tool": "Tool result",
    }.get(kind, kind.title() or "Message")
    metadata = _field(message, "response_metadata", {}) or {}
    content = _field(message, "content", "")
    content_blocks = []
    try:
        content_blocks = _field(message, "content_blocks", []) or []
    except (AttributeError, TypeError, ValueError):
        pass
    blocks = [
        _safe(block)
        for block in content_blocks
        if _field(block, "type") == "reasoning"
    ]
    if isinstance(content, str):
        text_content = content
    else:
        source_blocks = content_blocks or (content if isinstance(content, list) else [])
        text_parts = [
            str(_field(block, "text", ""))
            for block in source_blocks
            if _field(block, "type") == "text" and _field(block, "text")
        ]
        text_content = "\n".join(text_parts)
    calls = _field(message, "tool_calls", []) or []
    return {
        "role": role,
        "actor": {"writer_messages": "Writer", "critic_messages": "Critic"}.get(
            channel, ""
        ),
        "content": text_content,
        "blocks": blocks,
        "tool_calls": [
            {
                "name": _field(call, "name", "unknown"),
                "arguments": _safe(_field(call, "args", {})),
                "id": _field(call, "id"),
            }
            for call in calls
        ],
        "tool_call_id": _field(message, "tool_call_id"),
        "name": _field(message, "name"),
        "status": _field(message, "status"),
        "usage": _safe(_field(message, "usage_metadata", {}) or {}),
        "model": metadata.get("model_name") or metadata.get("model"),
    }


def _checkpoint_message_deltas(
    checkpoint: Any,
    parent_checkpoint: Any | None,
) -> list[dict[str, Any]]:
    current_values = checkpoint.checkpoint.get("channel_values", {}) or {}
    parent_values = (
        parent_checkpoint.checkpoint.get("channel_values", {}) or {}
        if parent_checkpoint is not None
        else {}
    )
    messages: list[dict[str, Any]] = []
    for channel in MESSAGE_CHANNELS:
        current = current_values.get(channel, [])
        previous = parent_values.get(channel, [])
        if not isinstance(current, list):
            continue
        previous_by_id = {
            _field(message, "id"): serialize_message(message, channel)
            for message in previous
            if _field(message, "id") is not None
        } if isinstance(previous, list) else {}
        for message in current:
            identity = _field(message, "id")
            serialized = serialize_message(message, channel)
            if identity is None or previous_by_id.get(identity) != serialized:
                messages.append(serialized)
    return messages


async def get_checkpoint_timeline(
    checkpointer: Any,
    thread_id: str,
    head_checkpoint_id: str | None,
    system_prompt: str | None = None,
) -> list[dict[str, Any]]:
    config = {"configurable": {"thread_id": thread_id}}
    tuples = [item async for item in checkpointer.alist(config)]
    by_id = {
        (
            item.config["configurable"].get("checkpoint_ns", ""),
            item.config["configurable"]["checkpoint_id"],
        ): item
        for item in tuples
    }
    if not tuples:
        return []

    latest = next(
        (
            item
            for item in tuples
            if item.config["configurable"]["checkpoint_id"] == head_checkpoint_id
        ),
        tuples[0],
    )
    namespace = latest.config["configurable"].get("checkpoint_ns", "")
    cursor_id = head_checkpoint_id or latest.config["configurable"]["checkpoint_id"]
    path: list[Any] = []
    visited: set[tuple[str, str]] = set()
    while cursor_id:
        key = (namespace, cursor_id)
        item = by_id.get(key)
        if item is None or key in visited:
            break
        visited.add(key)
        path.append(item)
        parent = (item.parent_config or {}).get("configurable", {})
        cursor_id = parent.get("checkpoint_id")
        namespace = parent.get("checkpoint_ns", namespace)

    timeline: list[dict[str, Any]] = []
    for index, checkpoint in enumerate(reversed(path)):
        checkpoint_id = checkpoint.config["configurable"]["checkpoint_id"]
        parent_config = (checkpoint.parent_config or {}).get("configurable", {})
        parent_checkpoint = by_id.get(
            (
                parent_config.get("checkpoint_ns", ""),
                parent_config.get("checkpoint_id"),
            )
        )
        messages = _checkpoint_message_deltas(checkpoint, parent_checkpoint)
        if index == 0 and system_prompt and not any(
            message["role"] == "System" for message in messages
        ):
            messages.insert(0, serialize_message({
                "type": "system",
                "content": system_prompt,
            }))
        if messages:
            actor = next(
                (message["actor"] for message in messages if message["actor"]),
                "",
            )
            timeline.append({
                "id": len(timeline) + 1,
                "checkpoint_id": checkpoint_id,
                "checkpoint_ns": checkpoint.config["configurable"].get(
                    "checkpoint_ns", ""
                ),
                "messages": messages,
                "channel": {
                    "Writer": "writer_messages",
                    "Critic": "critic_messages",
                }.get(actor, "messages"),
                "branches": [],
                "can_fork": _checkpoint_is_resumable(checkpoint),
            })
    return timeline


async def get_checkpoint_bounds(
    checkpointer: Any,
    thread_id: str,
    checkpoint_ns: str = "",
) -> str | None:
    config = {
        "configurable": {
            "thread_id": thread_id,
            "checkpoint_ns": checkpoint_ns,
        }
    }
    tuples = [item async for item in checkpointer.alist(config)]
    if not tuples:
        return None
    latest = tuples[0]
    return latest.config["configurable"]["checkpoint_id"]


def _checkpoint_is_resumable(checkpoint: Any) -> bool:
    values = checkpoint.checkpoint.get("channel_values", {}) or {}
    for channel in MESSAGE_CHANNELS:
        messages = values.get(channel, [])
        if not isinstance(messages, list):
            continue
        tool_results = {
            _field(message, "tool_call_id")
            for message in messages
            if _field(message, "type") == "tool"
        }
        for message in messages:
            if _field(message, "type") != "ai":
                continue
            if any(
                _field(call, "id") not in tool_results

                for call in (_field(message, "tool_calls", []) or [])
            ):
                return False
    return True
