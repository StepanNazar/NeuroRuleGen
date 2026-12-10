from pathlib import Path

import libcst as cst
import pytest
from libcst.metadata import PositionProvider

from neurorulegen.ai_agent_runtime.rule_analysis_engine.models import Repo


def _file(source: str) -> cst.Module:
    return cst.parse_module(source)


def _calls(repo: Repo):
    for file_unit in repo.files.values():
        class Calls(cst.CSTVisitor):
            METADATA_DEPENDENCIES = (PositionProvider,)

            def __init__(self):
                self.nodes = []

            def visit_Call(self, node):
                self.nodes.append((node, self.get_metadata(PositionProvider, node)))

        visitor = Calls()
        file_unit.cst_wrapper.visit(visitor)
        yield from ((file_unit, node, pos) for node, pos in visitor.nodes)


def _dotted(node: cst.CSTNode) -> str:
    if isinstance(node, cst.Name):
        return node.value
    if isinstance(node, cst.Attribute):
        return f"{_dotted(node.value)}.{node.attr.value}"
    return ""


def _contains(repo: Repo, source: str, predicate) -> bool:
    file_name = "sample.py"
    repo = Repo({file_name: source}, Path("."))
    return any(predicate(repo, unit, node, pos) for unit, node, pos in _calls(repo))


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("for item in items:\n    session.execute(query)\n", True),
        ("for item in items:\n    pass\nsession.execute(query)\n", False),
    ],
)
def test_rule_1_n_plus_one_calls_inside_loop(source, expected):
    assert _contains(
        Repo({}, Path(".")),
        source,
        lambda repo, unit, node, pos: _dotted(node.func).endswith(".execute")
        and repo.is_inside(node, (cst.For, cst.While, cst.CompFor)),
    ) is expected


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("async def load():\n    time.sleep(1)\n", True),
        ("def load():\n    time.sleep(1)\n", False),
        ("async def load():\n    await asyncio.sleep(1)\n", False),
    ],
)
def test_rule_2_blocking_calls_in_async_functions(source, expected):
    def matches(repo, unit, node, pos):
        return (
            _dotted(node.func) in {"time.sleep", "requests.get"}
            and any(
                isinstance(parent, cst.FunctionDef)
                and parent.asynchronous is not None
                for parent in repo.ancestors(node)
            )
        )

    assert _contains(Repo({}, Path(".")), source, matches) is expected


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ('cursor.execute(f"SELECT * FROM users WHERE id={user_id}")\n', True),
        ('cursor.execute("SELECT * FROM users WHERE id=%s", (user_id,))\n', False),
    ],
)
def test_rule_3_interpolated_sql_query(source, expected):
    def matches(repo, unit, node, pos):
        return (
            _dotted(node.func).endswith(".execute")
            and bool(node.args)
            and isinstance(node.args[0].value, cst.FormattedString)
        )

    assert _contains(Repo({}, Path(".")), source, matches) is expected


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("def read(filename):\n    return open(Path('/base') / filename)\n", True),
        (
            "def read(filename):\n"
            "    path = (Path('/base') / filename).resolve()\n"
            "    if not path.is_relative_to(Path('/base')):\n"
            "        raise ValueError()\n"
            "    return open(path)\n",
            False,
        ),
    ],
)
def test_rule_4_unchecked_path_join(source, expected):
    module = _file(source)
    calls = []

    class Calls(cst.CSTVisitor):
        def visit_Call(self, node):
            calls.append(node)

    module.visit(Calls())
    has_open_join = any(
        _dotted(call.func) == "open"
        and call.args
        and isinstance(call.args[0].value, cst.BinaryOperation)
        and isinstance(call.args[0].value.operator, cst.Divide)
        for call in calls
    )
    has_boundary_check = any(
        _dotted(call.func).endswith("is_relative_to") for call in calls
    )
    assert (has_open_join and not has_boundary_check) is expected


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("subprocess.run(command, shell=True)\n", True),
        ("eval(user_input)\n", True),
        ("subprocess.run(['git', 'status'], shell=False)\n", False),
    ],
)
def test_rule_5_dangerous_command_execution(source, expected):
    calls = []

    class Calls(cst.CSTVisitor):
        def visit_Call(self, node):
            calls.append(node)

    _file(source).visit(Calls())
    detected = any(
        _dotted(call.func) == "eval"
        or (
            _dotted(call.func) in {"subprocess.run", "run"}
            and any(
                keyword.keyword
                and keyword.keyword.value == "shell"
                and isinstance(keyword.value, cst.Name)
                and keyword.value.value == "True"
                for keyword in call.args
            )
        )
        for call in calls
    )
    assert detected is expected


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("def endpoint(db=Depends(get_db)):\n    pass\n", True),
        (
            "def endpoint(db: Annotated[Session, Depends(get_db)]):\n    pass\n",
            False,
        ),
    ],
)
def test_rule_6_fastapi_depends_parameter_style(source, expected):
    found = []

    class Functions(cst.CSTVisitor):
        def visit_FunctionDef(self, node):
            for parameter in node.params.params:
                default = parameter.default
                if (
                    default is not None
                    and isinstance(default, cst.Call)
                    and _dotted(default.func) == "Depends"
                    and not (
                        parameter.annotation
                        and isinstance(parameter.annotation.annotation, cst.Subscript)
                        and _dotted(parameter.annotation.annotation.value) == "Annotated"
                    )
                ):
                    found.append(parameter)

    _file(source).visit(Functions())
    assert bool(found) is expected


def test_repo_indexes_calls_import_aliases_and_dependency_arguments():
    repo = Repo(
        {
            "pkg/__init__.py": "",
            "pkg/dependencies.py": "def get_user():\n    return None\n",
            "pkg/routes.py": (
                "from .dependencies import get_user as current_user\n"
                "def endpoint(user=Depends(current_user)):\n"
                "    return endpoint_helper()\n"
                "def endpoint_helper():\n"
                "    return None\n"
            ),
        },
        Path("."),
    )
    kinds = {
        (repo.call_graph.nodes[source]["function"].name, repo.call_graph.nodes[target]["function"].name): data["kind"]
        for source, target, data in repo.call_graph.edges(data=True)
    }
    assert kinds[("endpoint", "endpoint_helper")] == "call"
    assert kinds[("endpoint", "get_user")] == "default_arg"


def test_repo_traces_tainted_arguments_across_function_calls_and_sanitizers():
    repo = Repo(
        {
            "pkg/__init__.py": "",
            "pkg/routes.py": (
                "def route(user_input):\n"
                "    return query(user_input)\n"
                "def query(value):\n"
                "    return cursor.execute(value)\n"
                "def safe_query(value):\n"
                "    return cursor.execute(int(value))\n"
            ),
        },
        Path("."),
    )
    traces = repo.trace_dataflow("user_input", {"cursor.execute"}, {"int"})
    assert [(function.name, call.args[0].value.value) for function, call in traces] == [
        ("query", "value")
    ]


def test_repo_traces_source_calls_through_typed_augmented_assignments_and_returns():
    repo = Repo(
        {
            "pkg/__init__.py": "",
            "pkg/source.py": (
                "def load_value():\n"
                "    value: str = cursor.fetchone()\n"
                "    return value\n"
            ),
            "pkg/routes.py": (
                "from pkg.source import load_value\n"
                "def route():\n"
                "    query: str = 'SELECT * FROM records WHERE name = \"'\n"
                "    query += load_value()\n"
                "    cursor.execute(query)\n"
                "def safe_route():\n"
                "    query: str = 'SELECT * FROM records WHERE id = '\n"
                "    query += str(int(load_value()))\n"
                "    cursor.execute(query)\n"
            ),
        },
        Path("."),
    )

    traces = repo.trace_dataflow(
        {"cursor.fetchone()"},
        {"cursor.execute"},
        {"int"},
    )

    assert [function.name for function, _ in traces] == ["route"]


def test_repo_maps_src_layout_to_importable_module_names():
    repo = Repo(
        {
            "src/neuro/__init__.py": "",
            "src/neuro/api.py": "def endpoint():\n    pass\n",
        },
        Path("."),
    )
    assert "neuro.api.endpoint" in repo.functions
    assert repo.files["src/neuro/api.py"].imports == {}


def test_import_graph_disables_grimp_disk_cache(monkeypatch, tmp_path):
    import grimp

    calls = []

    def build_graph(*packages, **options):
        calls.append((packages, options))
        return object()

    monkeypatch.setattr(grimp, "build_graph", build_graph)
    repo = Repo(
        {"src/neuro/__init__.py": "", "src/neuro/api.py": ""},
        tmp_path,
    )
    graph = repo.import_graph
    assert graph is not None
    assert calls == [
        (
            ("neuro",),
            {"include_external_packages": True, "cache_dir": None},
        )
    ]
