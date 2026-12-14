RULE_SDK_DESCRIPTION = '''## Deterministic Rule SDK (`rule_sdk`) Reference

### 1. Rule Structure & Environment
Every rule file must expose a single entry-point function:

```python
from rule_sdk import BasicBlock, CFGBuilder, FileUnit, Finding, FunctionUnit, Repo


def check(repo: Repo) -> None:
    ...
    repo.report(file="path/to/file.py", line=10, message="Explanation")

```

* Emit violations exclusively via `repo.report(...)`. Leave the return value as `None`.
* Rules are analyzed in a network-isolated sandbox and must not write files or rely on external processes.
* If high-level helpers are not enough, you may import the pre-installed packages `libcst`, `networkx`, and `grimp`, alongside the Python standard library.

---

### 2. Data Models

```python
@dataclass(frozen=True)
class Finding:
    file: str                          # Repo-relative path, e.g. "src/app/api.py"
    line: int                          # 1-based start line
    end_line: int                      # 1-based end line
    message: str                       # Human-readable rule violation description
    trace: list[str] = ...             # Optional interprocedural call/dataflow steps

@dataclass
class FileUnit:
    path: str                          # Repo-relative path
    module: str                        # Dotted module name ("src/" prefix and "__init__" stripped)
    source: str                        # Raw file text
    cst_tree: cst.Module               # Parsed LibCST tree
    cst_wrapper: MetadataWrapper       # Wrapper with PositionProvider; built with unsafe_skip_copy=True
    comments: dict[int, str]           # {1-based line: comment text without leading '#'}
    imports: dict[str, str]            # {local_alias: "full.qualified.target"} (relative imports resolved)
    class_fields: dict[str, str]       # {"pkg.ClassName.attr": "InferredType"} (from annotations & __init__)

@dataclass
class BasicBlock:
    id: int                            # Unique block ID within a function's CFG
    stmts: tuple[cst.BaseStatement, ...]  # Sequential statements in this block

@dataclass
class FunctionUnit:
    name: str                          # Short function/method name
    qualname: str                      # Unique dotted name, e.g. "app.services.UserService.get"
    module: str                        # Dotted module name
    file: str                          # Repo-relative path
    line: int                          # 1-based start line
    end_line: int                      # 1-based end line
    is_async: bool                     # True if declared with `async def`
    decorators: tuple[cst.Decorator, ...]
    params: tuple[cst.Param, ...]      # Positional parameters
    node: cst.FunctionDef              # Exact LibCST node (identity matches cst_wrapper & _parents)

    @property
    def cfg(self) -> nx.DiGraph: ...   # Lazily builds and caches CFG via CFGBuilder().build(self.node)

```

---

### 3. Graph Structures

#### A. Call Graph (`repo.call_graph: nx.DiGraph`)

* **Nodes:** `qualname: str` with node attribute `function: FunctionUnit`.
* **Edges:** `(caller_qualname, callee_qualname)` with edge attributes:
* `file: str` — caller file path.
* `line: int` — 1-based line of the call/injection site.
* `ast_node: cst.CSTNode` — `cst.Call` (for direct calls) or parameter/decorator expression.
* `kind: str` — `"call"` (direct/method/attribute call), `"default_arg"` (callable in param default/annotation, e.g. FastAPI `Depends`), or `"decorator_arg"` (callable passed to decorator).



#### B. Control-Flow Graph (`fn.cfg: nx.DiGraph` or `CFGBuilder().build(func_node)`)

Use `CFGBuilder().build(nested_func_node)` when you need a CFG for nested functions not indexed in `repo.functions`.

* **Nodes:** `block_id: int` with node attribute `block: BasicBlock`:
* Node `0` is always the shared function exit block (`stmts=()`).
* Node `1` is always the function entry block (`stmts=()`).


* **Edges:** `(src_id, dst_id)` with edge attribute `kind: str`:
* `"normal"` — sequential flow, `with`/`finally` entry, or branch convergence into a join block.
* `"true"` / `"false"` — `if` / `elif` / `else` branch outcomes.
* `"loop_body"` / `"loop_exit"` / `"loop_back"` — `for` / `while` entry, exit, and back-edge.
* `"try"` / `"exception"` — `try` body and `except` handler entries.
* `"exit"` — `return` or `raise` (routed through any enclosing `finally` blocks first, then to node `0`).
* `"break"` / `"continue"` — loop jumps (routed through enclosing `finally` blocks first).



#### C. Import Graph (`repo.import_graph` — lazy property)

* **Packaged repositories (with `__init__.py`):** Returns a `grimp.ImportGraph` (e.g., `graph.modules`, `graph.find_modules_directly_imported_by(mod)`, `graph.find_downstream_modules(mod)`, `graph.direct_import_exists(importer=..., imported=...)`).
* **Flat repositories (without `__init__.py`):** Falls back to `nx.DiGraph` where nodes are dotted module names and edges `(importer_module, imported_target)` represent internal imports.

---

### 4. `Repo` API

```python
class Repo:
    root_dir: Path
    files: dict[str, FileUnit]             # Keyed by repo-relative path
    functions: dict[str, FunctionUnit]     # Keyed by qualname
    call_graph: nx.DiGraph
    findings: list[Finding]

    @property
    def import_graph(self) -> Any: ...     # grimp.ImportGraph or nx.DiGraph fallback

    def ancestors(self, node: cst.CSTNode) -> list[cst.CSTNode]:
        """Return parent CST nodes from immediate parent up to cst.Module."""

    def is_inside(
        self, node: cst.CSTNode, parent_types: tuple[type[cst.CSTNode], ...]
    ) -> bool:
        """Return True if any ancestor of `node` is an instance of `parent_types`."""

    def trace_dataflow(
        self,
        source: str | Iterable[str],
        sinks: set[str],
        sanitizers: set[str] | None = None,
    ) -> list[tuple[FunctionUnit, cst.Call]]:
        """Interprocedural fixed-point taint analysis.
        - `source`: variable/parameter name(s) or call name(s) (trailing '()' is stripped).
        - `sinks`: dotted call names treated as vulnerable sinks.
        - `sanitizers`: dotted call names that stop taint propagation on their arguments.
        Tracks taint across `=`, `AnnAssign`, `AugAssign` (`+=`), `return` values (upward to callers),
        and positional/keyword call arguments (downward to callees).
        Returns `(containing_function, sink_call_node)` pairs.
        """

    def report(
        self,
        file: str,
        line: int,
        message: str,
        end_line: int | None = None,
        trace: list[str] | None = None,
    ) -> Finding:
        """Record and return a Finding."""

```
'''