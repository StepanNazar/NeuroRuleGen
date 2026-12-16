import asyncio
from typing import Annotated, TypedDict

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages

from neurorulegen.analysis_management.run_history import (
    get_checkpoint_bounds,
    get_checkpoint_timeline,
)


class MessageState(TypedDict):
    messages: Annotated[list[AnyMessage], add_messages]


class MultiMessageState(TypedDict):
    writer_messages: Annotated[list[AnyMessage], add_messages]
    critic_messages: Annotated[list[AnyMessage], add_messages]


def _reply(state: MessageState) -> dict[str, list[AnyMessage]]:
    return {
        "messages": [
            AIMessage(content=f"Reply to: {state['messages'][-1].content}")
        ]
    }


def _app(checkpointer: InMemorySaver):
    graph = StateGraph(MessageState)
    graph.add_node("reply", _reply)
    graph.add_edge(START, "reply")
    graph.add_edge("reply", END)
    return graph.compile(checkpointer=checkpointer)


def test_timeline_follows_only_selected_checkpoint_branch():
    async def run():
        checkpointer = InMemorySaver()
        app = _app(checkpointer)
        config = {"configurable": {"thread_id": "history-test"}}
        await app.ainvoke(
            {"messages": [HumanMessage(content="original")]},
            config,
        )
        head_id = await get_checkpoint_bounds(checkpointer, "history-test")
        original_timeline = await get_checkpoint_timeline(
            checkpointer, "history-test", head_id, "system prompt"
        )
        user_event = next(
            event
            for event in original_timeline
            if any(message["content"] == "original" for message in event["messages"])
        )
        source_config = {
            "configurable": {
                "thread_id": "history-test",
                "checkpoint_ns": user_event["checkpoint_ns"],
                "checkpoint_id": user_event["checkpoint_id"],
            }
        }
        fork_config = await app.aupdate_state(
            source_config,
            {"messages": [HumanMessage(content="new direction")]},
        )
        await app.ainvoke(None, fork_config)

        head_id = await get_checkpoint_bounds(checkpointer, "history-test")
        fork_timeline = await get_checkpoint_timeline(
            checkpointer, "history-test", head_id, "system prompt"
        )
        contents = [
            message["content"]
            for event in fork_timeline
            for message in event["messages"]
        ]
        assert contents == [
            "system prompt",
            "original",
            "new direction",
            "Reply to: new direction",
        ]

    asyncio.run(run())


def test_unresolved_tool_call_checkpoint_cannot_be_forked():
    async def run():
        checkpointer = InMemorySaver()

        def request_tool(_state: MessageState):
            return {
                "messages": [
                    AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "inspect",
                                "args": {},
                                "id": "call-1",
                                "type": "tool_call",
                            }
                        ],
                    )
                ]
            }

        graph = StateGraph(MessageState)
        graph.add_node("request_tool", request_tool)
        graph.add_edge(START, "request_tool")
        graph.add_edge("request_tool", END)
        app = graph.compile(checkpointer=checkpointer)
        await app.ainvoke(
            {"messages": [HumanMessage(content="inspect")]},
            {"configurable": {"thread_id": "pending-tool"}},
        )
        head_id = await get_checkpoint_bounds(checkpointer, "pending-tool")
        timeline = await get_checkpoint_timeline(
            checkpointer, "pending-tool", head_id
        )
        assert timeline[-1]["can_fork"] is False

    asyncio.run(run())


def test_timeline_identifies_writer_and_critic_message_channels():
    async def run():
        checkpointer = InMemorySaver()
        graph = StateGraph(MultiMessageState)
        graph.add_node(
            "writer",
            lambda _state: {"writer_messages": [AIMessage(content="draft")]},
        )
        graph.add_node(
            "critic",
            lambda _state: {"critic_messages": [AIMessage(content="review")]},
        )
        graph.add_edge(START, "writer")
        graph.add_edge("writer", "critic")
        graph.add_edge("critic", END)
        app = graph.compile(checkpointer=checkpointer)
        await app.ainvoke(
            {
                "writer_messages": [HumanMessage(content="write")],
                "critic_messages": [HumanMessage(content="review")],
            },
            {"configurable": {"thread_id": "multi-history"}},
        )
        head_id = await get_checkpoint_bounds(checkpointer, "multi-history")
        events = await get_checkpoint_timeline(
            checkpointer, "multi-history", head_id
        )
        channels = [event["channel"] for event in events]
        assert "writer_messages" in channels
        assert "critic_messages" in channels

    asyncio.run(run())
