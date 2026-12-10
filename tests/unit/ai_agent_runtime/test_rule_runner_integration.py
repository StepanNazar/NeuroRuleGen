import asyncio
from pathlib import Path

from neurorulegen.ai_agent_runtime.repo_source import InMemoryRepoSource
from neurorulegen.ai_agent_runtime.sandbox.session import LocalTempDirSandbox
from neurorulegen.ai_agent_runtime.scan_runner import (
    DeterministicScanRunner,
    RulePayload,
)


SDK_SOURCE_DIR = (
    Path(__file__).parents[3]
    / "src"
    / "neurorulegen"
    / "ai_agent_runtime"
    / "rule_analysis_engine"
)


def _run_rule(rule_code: str, files: dict[str, str]) -> list[dict]:
    async def run():
        runner = DeterministicScanRunner(
            sandbox_factory=LocalTempDirSandbox,
            sdk_source_dir=SDK_SOURCE_DIR,
        )
        results = await runner.run_scan(
            InMemoryRepoSource(files),
            [RulePayload(1, "integration-rule", rule_code)],
        )
        assert results[0].error is None, results[0].error
        return results[0].findings

    return asyncio.run(run())


def test_runner_detects_database_calls_reached_from_loop_across_modules():
    rule = r'''
import libcst as cst

def _dotted(node):
    if isinstance(node, cst.Name):
        return node.value
    if isinstance(node, cst.Attribute):
        return _dotted(node.value) + "." + node.attr.value
    return ""

def check(repo):
    for function in repo.functions.values():
        loop_calls = []
        class Calls(cst.CSTVisitor):
            def visit_Call(self, node):
                if repo.is_inside(node, (cst.For, cst.While, cst.CompFor)):
                    loop_calls.append(node)
        function.node.visit(Calls())
        if not loop_calls:
            continue
        reachable = {function.qualname}
        pending = [function.qualname]
        while pending:
            current = pending.pop()
            for callee in repo.call_graph.successors(current):
                if callee not in reachable:
                    reachable.add(callee)
                    pending.append(callee)
        for target in reachable:
            class DatabaseCalls(cst.CSTVisitor):
                found = False
                def visit_Call(self, node):
                    if _dotted(node.func).endswith(".execute"):
                        self.found = True
            visitor = DatabaseCalls()
            repo.functions[target].node.visit(visitor)
            if visitor.found:
                repo.report(function.file, function.line, "database call in loop")
                break
'''
    files = {
        "app/__init__.py": "",
        "app/routes.py": (
            "from app.storage import persist\n"
            "def import_records(records):\n"
            "    for record in records:\n"
            "        persist(record)\n"
            "def import_one(record):\n"
            "    persist(record)\n"
        ),
        "app/storage.py": (
            "def persist(record):\n"
            "    session.execute('INSERT', record)\n"
        ),
    }

    findings = _run_rule(rule, files)

    assert [(item["file"], item["message"]) for item in findings] == [
        ("app/routes.py", "database call in loop")
    ]


def test_runner_finds_blocking_io_reached_from_async_endpoint_across_modules():
    rule = r'''
import libcst as cst

def _dotted(node):
    if isinstance(node, cst.Name):
        return node.value
    if isinstance(node, cst.Attribute):
        return _dotted(node.value) + "." + node.attr.value
    return ""

def check(repo):
    for function in repo.functions.values():
        if not function.is_async or repo.call_graph.in_degree(function.qualname) > 0:
            continue
        reachable = {function.qualname}
        pending = [function.qualname]
        while pending:
            current = pending.pop()
            for callee in repo.call_graph.successors(current):
                if callee not in reachable:
                    reachable.add(callee)
                    pending.append(callee)
        for target in reachable:
            class Calls(cst.CSTVisitor):
                found = False
                def visit_Call(self, node):
                    if _dotted(node.func) in {"time.sleep", "requests.get"}:
                        self.found = True
            visitor = Calls()
            repo.functions[target].node.visit(visitor)
            if visitor.found:
                repo.report(function.file, function.line, "blocking call in async flow")
                break
'''
    files = {
        "app/__init__.py": "",
        "app/routes.py": (
            "from app.service import load\n"
            "async def endpoint():\n"
            "    return await load()\n"
            "def unrelated_sync():\n"
            "    return 1\n"
        ),
        "app/service.py": (
            "from app.worker import wait\n"
            "async def load():\n"
            "    return wait()\n"
        ),
        "app/worker.py": (
            "import time\n"
            "def wait():\n"
            "    time.sleep(1)\n"
            "    return 'ready'\n"
        ),
    }

    findings = _run_rule(rule, files)

    assert [(item["file"], item["message"]) for item in findings] == [
        ("app/routes.py", "blocking call in async flow")
    ]


def test_runner_traces_sql_taint_through_typed_assignments_and_helper_returns():
    rule = r'''
import libcst as cst

def check(repo):
    for function, call in repo.trace_dataflow(
        {"request_value", "cursor.fetchone()"},
        {"cursor.execute"},
        {"int"},
    ):
        repo.report(function.file, function.line, "tainted SQL value")
'''
    files = {
        "app/__init__.py": "",
        "app/routes.py": (
            "from app.query import build_query\n"
            "def endpoint(request_value):\n"
            "    cursor.execute(build_query(request_value))\n"
            "def safe_endpoint(request_value):\n"
            "    cursor.execute(int(request_value))\n"
        ),
        "app/query.py": (
            "def build_query(value):\n"
            "    query: str = 'SELECT * FROM accounts WHERE name = \"'\n"
            "    query += value\n"
            "    return query\n"
            "def database_value():\n"
            "    value: str = cursor.fetchone()\n"
            "    return value\n"
            "def second_order():\n"
            "    query = database_value()\n"
            "    cursor.execute(query)\n"
        ),
    }

    findings = _run_rule(rule, files)

    assert [item["message"] for item in findings] == [
        "tainted SQL value",
        "tainted SQL value",
    ]
    assert {item["file"] for item in findings} == {"app/query.py", "app/routes.py"}


def test_runner_uses_cfg_to_allow_paths_guarded_by_terminal_traversal_rejection():
    rule = r'''
import libcst as cst
import networkx as nx

def _dotted(node):
    if isinstance(node, cst.Name):
        return node.value
    if isinstance(node, cst.Attribute):
        return _dotted(node.value) + "." + node.attr.value
    return ""

def check(repo):
    for function in repo.functions.values():
        open_nodes = []
        class Calls(cst.CSTVisitor):
            def visit_Call(self, node):
                if _dotted(node.func) == "open":
                    open_nodes.append(node)
        function.node.visit(Calls())
        if not open_nodes:
            continue
        cfg = function.cfg
        guarded = False
        for node_id, data in cfg.nodes(data=True):
            for statement in data["block"].stmts:
                if not isinstance(statement, cst.If):
                    continue
                class ChecksBoundary(cst.CSTVisitor):
                    found = False
                    def visit_Call(self, call):
                        if _dotted(call.func).endswith(".is_relative_to"):
                            self.found = True
                check = ChecksBoundary()
                statement.test.visit(check)
                if not check.found:
                    continue
                open_ids = [
                    candidate
                    for candidate, candidate_data in cfg.nodes(data=True)
                    if any(
                        isinstance(item, cst.SimpleStatementLine)
                        and any(
                            isinstance(small, cst.Expr)
                            and isinstance(small.value, cst.Call)
                            and _dotted(small.value.func) == "open"
                            for small in item.body
                        )
                        for item in candidate_data["block"].stmts
                    )
                ]
                for successor in cfg.successors(node_id):
                    if cfg[node_id][successor]["kind"] != "true":
                        continue
                    raises = [
                        candidate
                        for candidate, candidate_data in cfg.nodes(data=True)
                        if nx.has_path(cfg, successor, candidate)
                        and any(
                            isinstance(item, cst.SimpleStatementLine)
                            and any(isinstance(small, cst.Raise) for small in item.body)
                            for item in candidate_data["block"].stmts
                        )
                    ]
                    if raises and not any(
                        nx.has_path(cfg, successor, target) for target in open_ids
                    ):
                        guarded = True
        if not guarded:
            repo.report(function.file, function.line, "unchecked filesystem path")
'''
    files = {
        "app/__init__.py": "",
        "app/routes.py": (
            "from app.storage import read_unchecked, read_checked\n"
            "def download(root, filename):\n"
            "    return read_unchecked(root, filename)\n"
            "def safe_download(root, filename):\n"
            "    return read_checked(root, filename)\n"
        ),
        "app/storage.py": (
            "def read_unchecked(root, filename):\n"
            "    path = (root / filename).resolve()\n"
            "    return open(path)\n"
            "def read_checked(root, filename):\n"
            "    path = (root / filename).resolve()\n"
            "    if not path.is_relative_to(root.resolve()):\n"
            "        raise ValueError('path escapes root')\n"
            "    return open(path)\n"
        ),
    }

    findings = _run_rule(rule, files)

    assert [(item["file"], item["message"]) for item in findings] == [
        ("app/storage.py", "unchecked filesystem path")
    ]


def test_runner_traces_command_injection_across_imported_helpers():
    rule = r'''
import libcst as cst

def check(repo):
    traces = repo.trace_dataflow(
        {"request_value"},
        {"eval", "subprocess.run"},
    )
    for function, call in traces:
        repo.report(function.file, function.line, "tainted command execution")
'''
    files = {
        "app/__init__.py": "",
        "app/routes.py": (
            "from app.commands import run_expression\n"
            "def endpoint(request_value):\n"
            "    return run_expression(request_value)\n"
            "def safe_endpoint():\n"
            "    return run_expression('2 + 2')\n"
        ),
        "app/commands.py": (
            "def run_expression(expression):\n"
            "    return eval(expression)\n"
        ),
    }

    findings = _run_rule(rule, files)

    assert [(item["file"], item["message"]) for item in findings] == [
        ("app/commands.py", "tainted command execution")
    ]


def test_runner_enforces_annotated_fastapi_dependency_parameters_across_modules():
    rule = r'''
import libcst as cst

def _dotted(node):
    if isinstance(node, cst.Name):
        return node.value
    if isinstance(node, cst.Attribute):
        return _dotted(node.value) + "." + node.attr.value
    return ""

def check(repo):
    for function in repo.functions.values():
        for parameter in function.params:
            default = parameter.default
            if not isinstance(default, cst.Call) or _dotted(default.func) != "Depends":
                continue
            annotated = (
                parameter.annotation is not None
                and isinstance(parameter.annotation.annotation, cst.Subscript)
                and _dotted(parameter.annotation.annotation.value) == "Annotated"
            )
            if not annotated:
                repo.report(function.file, function.line, "use Annotated for Depends")
'''
    files = {
        "app/__init__.py": "",
        "app/routes.py": (
            "from fastapi import Depends\n"
            "from app.dependencies import get_db\n"
            "def endpoint(db=Depends(get_db)):\n"
            "    return db\n"
        ),
        "app/other_routes.py": (
            "from typing import Annotated\n"
            "from fastapi import Depends\n"
            "from app.dependencies import get_db\n"
            "def safe_endpoint(db: Annotated[object, Depends(get_db)]):\n"
            "    return db\n"
        ),
        "app/dependencies.py": "def get_db():\n    return object()\n",
    }

    findings = _run_rule(rule, files)

    assert [(item["file"], item["message"]) for item in findings] == [
        ("app/routes.py", "use Annotated for Depends")
    ]

def test_runner_builds_import_graph_for_layered_architecture_rules():
    rule = r'''
def check(repo):
    graph = repo.import_graph
    for module in graph.modules:
        if not module.startswith("app.domain"):
            continue
        for imported in graph.find_modules_directly_imported_by(module):
            if imported.startswith("app.infrastructure"):
                unit = repo.files["app/domain/orders.py"]
                repo.report(
                    unit.path,
                    1,
                    f"{module} must not import {imported}",
                    trace=[f"{module} -> {imported}"],
                )
'''
    files = {
        "app/__init__.py": "",
        "app/domain/__init__.py": "",
        "app/domain/orders.py": "from app.infrastructure import db\n",
        "app/infrastructure/__init__.py": "",
        "app/infrastructure/db.py": "URL = 'sqlite://'\n",
    }

    findings = _run_rule(rule, files)

    assert findings == [
        {
            "file": "app/domain/orders.py",
            "line": 1,
            "end_line": 1,
            "message": "app.domain.orders must not import app.infrastructure.db",
            "trace": ["app.domain.orders -> app.infrastructure.db"],
        }
    ]


def test_runner_resolves_class_field_calls_exact_lines_and_comment_suppressions():
    rule = r'''
import libcst as cst
from libcst.metadata import PositionProvider

def check(repo):
    for unit in repo.files.values():
        class CallLines(cst.CSTVisitor):
            METADATA_DEPENDENCIES = (PositionProvider,)
            def __init__(self):
                self.lines = {}
            def visit_Call(self, node):
                self.lines[node] = self.get_metadata(PositionProvider, node).start.line

        positions = CallLines()
        unit.cst_wrapper.visit(positions)

        for caller, callee, edge in repo.call_graph.edges(data=True):
            if edge.get("file") != unit.path or edge.get("kind") != "call":
                continue
            if callee.endswith(".dangerous_op"):
                line = positions.lines[edge["ast_node"]]
                if "noqa" in unit.comments.get(line, ""):
                    continue
                repo.report(
                    unit.path,
                    line,
                    "unprotected dangerous_op call",
                    end_line=line,
                    trace=[f"{caller} -> {callee}"],
                )
'''
    files = {
        "app/__init__.py": "",
        "app/storage.py": (
            "class Storage:\n"
            "    def dangerous_op(self):\n"
            "        pass\n"
        ),
        "app/service.py": (
            "from app.storage import Storage\n"
            "class OrderService:\n"
            "    def __init__(self):\n"
            "        self.storage = Storage()\n"
            "    def run(self):\n"
            "        self.storage.dangerous_op()\n"
            "    def run_ignored(self):\n"
            "        self.storage.dangerous_op()  # noqa\n"
        ),
    }

    findings = _run_rule(rule, files)

    assert findings == [
        {
            "file": "app/service.py",
            "line": 6,
            "end_line": 6,
            "message": "unprotected dangerous_op call",
            "trace": ["app.service.OrderService.run -> app.storage.Storage.dangerous_op"],
        }
    ]


def test_runner_traverses_injected_dependency_edges_in_call_graph():
    rule = r'''
def check(repo):
    for caller, callee, edge in repo.call_graph.edges(data=True):
        if edge.get("kind") == "default_arg" and callee.endswith(".open_session"):
            repo.report(edge["file"], edge["line"], f"injected {callee}")
'''
    files = {
        "app/__init__.py": "",
        "app/deps.py": "def open_session():\n    return object()\n",
        "app/api.py": (
            "from typing import Annotated\n"
            "from fastapi import Depends\n"
            "from app.deps import open_session\n"
            "def handler(db: Annotated[object, Depends(open_session)]):\n"
            "    return db\n"
        ),
    }

    findings = _run_rule(rule, files)

    assert [(item["file"], item["line"], item["message"]) for item in findings] == [
        ("app/api.py", 4, "injected app.deps.open_session")
    ]