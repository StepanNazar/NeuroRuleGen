from pathlib import Path

import libcst as cst
import networkx as nx

from neurorulegen.ai_agent_runtime.rule_analysis_engine.models import Repo


def _function(source: str):
    repo = Repo({"control.py": source}, Path("."))
    return next(iter(repo.functions.values()))


def _nodes_for(cfg, statement_type):
    return [
        node_id
        for node_id, data in cfg.nodes(data=True)
        if any(
            isinstance(statement, statement_type)
            or (
                isinstance(statement, cst.SimpleStatementLine)
                and any(isinstance(small, statement_type) for small in statement.body)
            )
            for statement in data["block"].stmts
        )
    ]


def test_cfg_expands_nested_branches_and_never_flows_from_return_or_raise():
    function = _function(
        "def inspect(first, second):\n"
        "    if first:\n"
        "        if second:\n"
        "            raise ValueError()\n"
        "        else:\n"
        "            return None\n"
        "    else:\n"
        "        work()\n"
        "    after()\n"
    )
    cfg = function.cfg
    raises = _nodes_for(cfg, cst.Raise)
    returns = _nodes_for(cfg, cst.Return)
    assert len(_nodes_for(cfg, cst.If)) == 2
    assert raises and returns

    for terminal in (*raises, *returns):
        assert all(
            kind == "exit"
            for _, _, kind in (
                (terminal, target, data["kind"])
                for _, target, data in cfg.out_edges(terminal, data=True)
            )
        )

    after_node = next(
        node_id
        for node_id, data in cfg.nodes(data=True)
        if any(
            isinstance(statement, cst.SimpleStatementLine)
            and any(
                isinstance(small, cst.Expr)
                and isinstance(small.value, cst.Call)
                and isinstance(small.value.func, cst.Name)
                and small.value.func.value == "after"
                for small in statement.body
            )
            for statement in data["block"].stmts
        )
    )
    assert all(not cfg.has_edge(terminal, after_node) for terminal in (*raises, *returns))


def test_cfg_expands_with_elif_else_and_loop_bodies():
    function = _function(
        "def run(first, second, items):\n"
        "    if first:\n"
        "        first_action()\n"
        "    elif second:\n"
        "        second_action()\n"
        "    else:\n"
        "        fallback_action()\n"
        "    with open('file') as stream:\n"
        "        consume(stream)\n"
        "    async with manager():\n"
        "        await manager.run()\n"
        "    for item in items:\n"
        "        if item:\n"
        "            nested_action()\n"
    )
    cfg = function.cfg
    assert len(_nodes_for(cfg, cst.If)) == 3
    assert _nodes_for(cfg, cst.With)
    assert any(
        statement.asynchronous is not None
        for node_id in _nodes_for(cfg, cst.With)
        for statement in cfg.nodes[node_id]["block"].stmts
        if isinstance(statement, cst.With)
    )
    assert _nodes_for(cfg, cst.For)

    source = function.node
    assert isinstance(source, cst.FunctionDef)
    calls = {
        small.value.func.value
        for _, data in cfg.nodes(data=True)
        for statement in data["block"].stmts
        if isinstance(statement, cst.SimpleStatementLine)
        for small in statement.body
        if isinstance(small, cst.Expr)
        and isinstance(small.value, cst.Call)
        and isinstance(small.value.func, cst.Name)
    }
    assert {
        "first_action",
        "second_action",
        "fallback_action",
        "consume",
        "nested_action",
    } <= calls


def test_cfg_break_bypasses_loop_else_but_reaches_following_statement():
    function = _function(
        "def scan(items):\n"
        "    for item in items:\n"
        "        if item:\n"
        "            break\n"
        "    else:\n"
        "        completed()\n"
        "    after_loop()\n"
    )
    cfg = function.cfg
    break_node = _nodes_for(cfg, cst.Break)[0]

    def call_node(name):
        return next(
            node_id
            for node_id, data in cfg.nodes(data=True)
            if any(
                isinstance(statement, cst.SimpleStatementLine)
                and any(
                    isinstance(small, cst.Expr)
                    and isinstance(small.value, cst.Call)
                    and isinstance(small.value.func, cst.Name)
                    and small.value.func.value == name
                    for small in statement.body
                )
                for statement in data["block"].stmts
            )
        )

    assert not nx.has_path(cfg, break_node, call_node("completed"))
    assert nx.has_path(cfg, break_node, call_node("after_loop"))


def test_cfg_runs_finally_before_return_without_reaching_following_statement():
    function = _function(
        "def load(value):\n"
        "    try:\n"
        "        if value:\n"
        "            return value\n"
        "        raise ValueError()\n"
        "    finally:\n"
        "        cleanup()\n"
        "    after_try()\n"
    )
    cfg = function.cfg
    terminal_nodes = (*_nodes_for(cfg, cst.Return), *_nodes_for(cfg, cst.Raise))
    cleanup_nodes = [
        node_id
        for node_id, data in cfg.nodes(data=True)
        if any(
            isinstance(statement, cst.SimpleStatementLine)
            and any(
                isinstance(small, cst.Expr)
                and isinstance(small.value, cst.Call)
                and isinstance(small.value.func, cst.Name)
                and small.value.func.value == "cleanup"
                for small in statement.body
            )
            for statement in data["block"].stmts
        )
    ]
    after_node = next(
        node_id
        for node_id, data in cfg.nodes(data=True)
        if any(
            isinstance(statement, cst.SimpleStatementLine)
            and any(
                isinstance(small, cst.Expr)
                and isinstance(small.value, cst.Call)
                and isinstance(small.value.func, cst.Name)
                and small.value.func.value == "after_try"
                for small in statement.body
            )
            for statement in data["block"].stmts
        )
    )

    assert all(
        any(nx.has_path(cfg, terminal, cleanup) for cleanup in cleanup_nodes)
        for terminal in terminal_nodes
    )
    assert all(not nx.has_path(cfg, terminal, after_node) for terminal in terminal_nodes)
