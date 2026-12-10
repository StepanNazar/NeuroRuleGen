"""CST-backed repository and function models for deterministic rules."""

from __future__ import annotations

import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import libcst as cst
import networkx as nx
from libcst.metadata import MetadataWrapper, PositionProvider


@dataclass(frozen=True)
class Finding:
    """A source location and explanation for one rule-analysis result.

    Attributes:
        file: Repository-relative path to the file containing the finding.
        line: First source line covered by the finding.
        end_line: Last source line covered by the finding.
        message: Human-readable explanation of the finding.
        trace: Steps in an interprocedural call-chain or data-flow chain leading
            to the finding; an empty list means no trace was recorded.
    """

    file: str
    line: int
    end_line: int
    message: str
    trace: list[str] = field(default_factory=list)


@dataclass
class FileUnit:
    """Indexed source-file data consumed by the repository analysis engine.

    Attributes:
        path: Repository-relative path to the Python source file.
        module: Dotted Python module name represented by the file.
        source: Original source text.
        cst_tree: Parsed LibCST module tree.
        cst_wrapper: Metadata-enabled(for example line numbers) wrapper for visiting the module tree.
        comments: Source comments keyed by their one-based line number.
        imports: Local import names mapped to their fully qualified targets.
        class_fields: Qualified class attributes mapped to their inferred types.
    """

    path: str
    module: str
    source: str
    cst_tree: cst.Module
    cst_wrapper: MetadataWrapper
    comments: dict[int, str]
    imports: dict[str, str] = field(default_factory=dict) # "Depends": "fastapi.Depends",
    class_fields: dict[str, str] = field(default_factory=dict) # "app.models.UserService.cache": "dict[str, str]"


@dataclass
class BasicBlock:
    """A control-flow graph node containing a straight-line statement group.

    Attributes:
        id: Unique numeric identifier within the containing CFG.
        stmts: Statements represented by this block, in source order.
    """

    id: int
    stmts: tuple[cst.BaseStatement, ...]


@dataclass
class FunctionUnit:
    """Indexed metadata and lazily built CFG for one Python function.

    Attributes:
        name: Unqualified function name.
        qualname: Dotted name unique within the repository index.
        module: Dotted module name containing the function.
        file: Repository-relative source path containing the function.
        line: One-based line where the function definition starts.
        end_line: One-based line where the function definition ends.
        is_async: Whether the function is declared with ``async``.
        decorators: Decorators attached to the function definition.
        params: Positional parameters used for call/data-flow matching.
        node: LibCST function-definition node from the indexed module.
        _cfg: Cached control-flow graph, built on first access to ``cfg``.
    """

    name: str
    qualname: str
    module: str
    file: str
    line: int
    end_line: int
    is_async: bool
    decorators: tuple[cst.Decorator, ...]
    params: tuple[cst.Param, ...]
    node: cst.FunctionDef
    _cfg: nx.DiGraph | None = field(default=None, repr=False)

    @property
    def cfg(self) -> nx.DiGraph:
        """Return the function CFG, building and caching it on first access.

        Returns:
            A directed graph whose nodes contain :class:`BasicBlock` objects.
        """
        if self._cfg is None:
            self._cfg = CFGBuilder().build(self.node)
        return self._cfg


class _IndexVisitor(cst.CSTVisitor):
    """Collect source locations, imports, functions, classes, and field types.

    Relative ``from .pkg import name`` imports are expanded against the current
    package and relative-import level. Class field types come from annotations
    directly in the class body and constructor assignments such as
    ``self.attribute = ClassName()`` in ``__init__``.

    Attributes:
        module: Dotted module containing the visited tree.
        package: Dotted package used to resolve relative imports.
        comments: Comment text indexed by one-based source line.
        imports: Local import names mapped to their expanded targets.
        functions: Function nodes with source ranges and enclosing scope names.
        classes: Class-definition nodes found in the tree.
        _scope: Names of all currently enclosing classes and functions.
        _class_scope: Names of currently enclosing classes.
        _function_scope: Names of currently enclosing functions.
        class_fields: Qualified class fields mapped to inferred type names.
    """

    METADATA_DEPENDENCIES = (PositionProvider,)

    def __init__(self, module: str, package: str) -> None:
        """Initialize collection state for one module.

        Args:
            module: Dotted module name used to qualify definitions.
            package: Dotted package name used to resolve relative imports.

        Returns:
            None.
        """
        super().__init__()
        self.module = module
        self.package = package
        self.comments: dict[int, str] = {}
        self.imports: dict[str, str] = {}
        self.functions: list[tuple[cst.FunctionDef, int, int, tuple[str, ...]]] = []
        self.classes: list[cst.ClassDef] = []
        self._scope: list[str] = []
        self._class_scope: list[str] = []
        self._function_scope: list[str] = []
        self.class_fields: dict[str, str] = {}

    def visit_Comment(self, node: cst.Comment) -> None:
        """Record a comment's normalized text at its source line.

        Args:
            node: Comment node supplied by LibCST traversal.

        Returns:
            None.
        """
        self.comments[self.get_metadata(PositionProvider, node).start.line] = (
            node.value.lstrip("#").strip()
        )

    def visit_Import(self, node: cst.Import) -> None:
        """Index each imported name and its local binding.

        Args:
            node: Import statement to record.

        Returns:
            None.
        """
        for alias in node.names:
            name = _dotted_name(alias.name)
            local = _dotted_name(alias.asname.name) if alias.asname else name.split(".")[0]
            self.imports[local] = name

    def visit_ImportFrom(self, node: cst.ImportFrom) -> None:
        """Index imported symbols, expanding relative module paths.

        Args:
            node: From-import statement to record.

        Returns:
            None. Star imports are intentionally not expanded.
        """
        if isinstance(node.names, cst.ImportStar):
            return
        module = _dotted_name(node.module) if node.module else ""
        if node.relative:
            # Drop one package component per relative level, then append the
            # imported module path to the remaining package prefix.
            package_parts = self.package.split(".") if self.package else []
            level = len(node.relative)
            package_parts = package_parts[: max(0, len(package_parts) - level + 1)]
            module = ".".join((*package_parts, module)).strip(".")
        for alias in node.names:
            imported = _dotted_name(alias.name)
            local = _dotted_name(alias.asname.name) if alias.asname else imported
            self.imports[local] = f"{module}.{imported}".strip(".")

    def visit_ClassDef(self, node: cst.ClassDef) -> bool:
        """Record a class and enter its lexical scope.

        Args:
            node: Class definition being visited.

        Returns:
            True so LibCST also visits the class body.
        """
        self.classes.append(node)
        self._scope.append(node.name.value)
        self._class_scope.append(node.name.value)
        return True

    def leave_ClassDef(self, original_node: cst.ClassDef) -> None:
        """Leave the class lexical scope after visiting its body.

        Args:
            original_node: Class definition whose body was just visited.

        Returns:
            None.
        """
        self._scope.pop()
        self._class_scope.pop()

    def visit_AnnAssign(self, node: cst.AnnAssign) -> None:
        """Record a directly declared annotated class field.

        Args:
            node: Annotated assignment being visited.

        Returns:
            None.
        """
        if (
            self._class_scope
            and not self._function_scope
            and isinstance(node.target, cst.Name)
        ):
            # Class-body annotations declare field types directly.
            class_name = ".".join((self.module, *self._class_scope))
            self.class_fields[f"{class_name}.{node.target.value}"] = _type_name(
                node.annotation.annotation
            )

    def visit_Assign(self, node: cst.Assign) -> None:
        """Infer constructor field types from ``self.field = Type()``.

        Args:
            node: Assignment being visited.

        Returns:
            None. Assignments outside a class ``__init__`` call are ignored.
        """
        if not (
            self._class_scope
            and self._function_scope
            and self._function_scope[-1] == "__init__"
            and isinstance(node.value, cst.Call)
        ):
            return
        # Constructor calls provide a lightweight type hint for instance fields.
        value_type = _dotted_name(node.value.func)
        for target in node.targets:
            expression = target.target
            if (
                isinstance(expression, cst.Attribute)
                and isinstance(expression.value, cst.Name)
                and expression.value.value == "self"
            ):
                class_name = ".".join((self.module, *self._class_scope))
                self.class_fields[f"{class_name}.{expression.attr.value}"] = value_type

    def visit_FunctionDef(self, node: cst.FunctionDef) -> bool:
        """Record a function's range and enter its lexical scope.

        Args:
            node: Function definition being visited.

        Returns:
            True so LibCST also visits the function body.
        """
        pos = self.get_metadata(PositionProvider, node)
        self.functions.append((node, pos.start.line, pos.end.line, tuple(self._scope)))
        self._scope.append(node.name.value)
        self._function_scope.append(node.name.value)
        return True

    def leave_FunctionDef(self, original_node: cst.FunctionDef) -> None:
        """Leave the function lexical scope after visiting its body.

        Args:
            original_node: Function definition whose body was just visited.

        Returns:
            None.
        """
        self._scope.pop()
        self._function_scope.pop()


class _CallVisitor(cst.CSTVisitor):
    """Collect call-expression nodes with their source line numbers.

    Attributes:
        calls: Calls paired with their one-based starting source lines.
    """

    METADATA_DEPENDENCIES = (PositionProvider,)

    def __init__(self) -> None:
        """Initialize an empty call collection.

        Returns:
            None.
        """
        super().__init__()
        self.calls: list[tuple[cst.Call, int]] = []

    def visit_Call(self, node: cst.Call) -> None:
        """Record a call expression and its starting line.

        Args:
            node: Call expression supplied by LibCST traversal.

        Returns:
            None.
        """
        position = self.get_metadata(PositionProvider, node)
        self.calls.append((node, position.start.line))


class _NameVisitor(cst.CSTVisitor):
    """Collect identifier spellings from a CST subtree.

    Attributes:
        names: Identifier values in traversal order.
    """

    def __init__(self) -> None:
        """Initialize an empty identifier collection.

        Returns:
            None.
        """
        super().__init__()
        self.names: list[str] = []

    def visit_Name(self, node: cst.Name) -> None:
        """Append one identifier to the collection.

        Args:
            node: Identifier node supplied by LibCST traversal.

        Returns:
            None.
        """
        self.names.append(node.value)


class _AssignmentVisitor(cst.CSTVisitor):
    """Infer simple variable types from parameter annotations and calls.

    Attributes:
        module: Dotted module containing the visited function.
        imports: Local import names mapped to qualified targets.
        variable_types: Local variable names mapped to inferred types.
    """

    def __init__(self, module: str, imports: dict[str, str]) -> None:
        """Initialize type inference state for a module.

        Args:
            module: Dotted module name (retained for analysis context).
            imports: Import map used to qualify inferred annotation and call types.

        Returns:
            None.
        """
        super().__init__()
        self.module = module
        self.imports = imports
        self.variable_types: dict[str, str] = {}

    def visit_Param(self, node: cst.Param) -> None:
        """Record the type of an annotated parameter.

        Args:
            node: Function parameter being visited.

        Returns:
            None.
        """
        if node.annotation:
            type_name = _type_name(node.annotation.annotation)
            self.variable_types[node.name.value] = self.imports.get(
                type_name.split(".")[0], type_name
            )

    def visit_Assign(self, node: cst.Assign) -> None:
        """Infer simple name targets from a constructor call.

        Args:
            node: Assignment being visited.

        Returns:
            None. Non-call values and non-name targets are ignored.
        """
        if not isinstance(node.value, cst.Call):
            return
        value_type = _dotted_name(node.value.func)
        value_type = self.imports.get(value_type.split(".")[0], value_type)
        for target in node.targets:
            if isinstance(target.target, cst.Name):
                self.variable_types[target.target.value] = value_type


class _DataflowVisitor(cst.CSTVisitor):
    """Track local taint, identify sink calls, and detect tainted returns.

    Attributes:
        sources: Names treated as source calls in expressions.
        tainted: Names currently known to carry tainted values.
        sinks: Qualified sink-call names to report.
        sanitizers: Qualified sanitizer-call names that stop propagation.
        tainted_calls: Call nodes already known to return tainted values.
        findings: Sink call nodes receiving tainted arguments.
        has_tainted_return: Whether a return expression contains taint.
    """

    def __init__(
        self,
        sources: set[str],
        sinks: set[str],
        sanitizers: set[str],
        tainted_calls: set[cst.Call] | None = None,
        source_calls: set[str] | None = None,
    ) -> None:
        """Initialize the visitor with current interprocedural taint facts.

        Args:
            sources: Initially tainted names in this function.
            sinks: Call names considered sinks.
            sanitizers: Call names that sanitize their expression contents.
            tainted_calls: Calls known from prior fixed-point rounds to return taint.
            source_calls: Names of calls treated as taint sources.

        Returns:
            None.
        """
        super().__init__()
        self.sources = source_calls or set()
        self.tainted = set(sources)
        self.sinks = sinks
        self.sanitizers = sanitizers
        self.tainted_calls = tainted_calls or set()
        self.findings: list[cst.Call] = []
        self.has_tainted_return = False

    def visit_Call(self, node: cst.Call) -> None:
        """Record a sink call when any argument contains taint.

        Args:
            node: Call expression being visited.

        Returns:
            None.
        """
        name = _dotted_name(node.func)
        if name in self.sinks and any(
            self._contains_tainted(argument.value) for argument in node.args
        ):
            self.findings.append(node)

    def visit_Return(self, node: cst.Return) -> None:
        """Mark this function as returning a tainted expression when applicable.

        Args:
            node: Return statement being visited.

        Returns:
            None.
        """
        if node.value is not None and self._contains_tainted(node.value):
            self.has_tainted_return = True

    def leave_Assign(self, original_node: cst.Assign) -> None:
        """Set assignment-target taint from the value expression.

        Args:
            original_node: Assignment whose value and targets were visited.

        Returns:
            None.
        """
        is_tainted = self._contains_tainted(original_node.value)
        for target in original_node.targets:
            self._set_target_taint(target.target, is_tainted)

    def leave_AnnAssign(self, original_node: cst.AnnAssign) -> None:
        """Set an annotated target's taint from its optional value.

        Args:
            original_node: Annotated assignment whose value was visited.

        Returns:
            None.
        """
        if original_node.value is not None:
            self._set_target_taint(
                original_node.target, self._contains_tainted(original_node.value)
            )

    def leave_AugAssign(self, original_node: cst.AugAssign) -> None:
        """Preserve taint if either an augmented target or value is tainted.

        Args:
            original_node: Augmented assignment being completed.

        Returns:
            None.
        """
        is_tainted = self._contains_tainted(original_node.target) or self._contains_tainted(
            original_node.value
        )
        self._set_target_taint(original_node.target, is_tainted)

    def _set_target_taint(self, target: cst.CSTNode, is_tainted: bool) -> None:
        """Add or remove taint for every name referenced by an assignment target.

        Args:
            target: CST expression receiving an assigned value.
            is_tainted: Whether the assigned value carries taint.

        Returns:
            None.
        """
        target_names = _NameVisitor()
        target.visit(target_names)
        for name in target_names.names:
            if is_tainted:
                self.tainted.add(name)
            else:
                self.tainted.discard(name)

    def _contains_tainted(self, node: cst.CSTNode) -> bool:
        """Check whether a subtree contains a source, tainted call, or tainted name.

        Sanitizer calls stop traversal into their arguments; source and previously
        tainted calls mark the containing expression tainted.

        Args:
            node: CST subtree to inspect.

        Returns:
            True when the subtree contains a value currently known to be tainted.
        """
        class TaintVisitor(cst.CSTVisitor):
            """Inspect an expression for names and calls carrying taint.

            Attributes:
                found: Whether a tainted value has been encountered.
            """

            def __init__(inner_self) -> None:
                """Initialize the nested expression visitor.

                Returns:
                    None.
                """
                super().__init__()
                inner_self.found = False

            def visit_Call(inner_self, call: cst.Call) -> bool:
                """Apply sanitizer/source/known-tainted rules to a call.

                Args:
                    call: Call expression being visited.

                Returns:
                    False to stop at sanitizers or known source calls; otherwise
                    True to inspect the call's children.
                """
                name = _dotted_name(call.func)
                # Do not let data passed through a sanitizer taint its result.
                if name in self.sanitizers:
                    return False
                if name in self.sources or call in self.tainted_calls:
                    inner_self.found = True
                    return False
                return True

            def visit_Name(inner_self, name: cst.Name) -> None:
                """Mark the expression tainted when a name is in the taint set.

                Args:
                    name: Identifier node being visited.

                Returns:
                    None.
                """
                if name.value in self.tainted:
                    inner_self.found = True

        visitor = TaintVisitor()
        node.visit(visitor)
        return visitor.found


class CFGBuilder:
    """Build a statement-level control-flow graph for a function.

    Edge ``kind`` values describe why control can move between blocks:
    ``normal`` is sequential flow; ``true`` and ``false`` are conditional
    branches; ``loop_body`` and ``loop_exit`` are loop condition outcomes;
    ``loop_back`` returns from a loop body to its header; ``try`` enters the
    protected body; ``exception`` enters an exception handler; ``finally``
    denotes flow through a finalizer (the current builder represents those
    transitions with ordinary ``normal`` edges); ``exit`` leaves via ``return``
    or ``raise``; and ``break``/``continue`` leave a loop body for its
    after/header target respectively.

    Attributes:
        _graph: Directed graph currently being assembled.
        _next_id: Identifier to assign to the next basic block.
        _finalizers: Active ``finally`` suites, ordered from outermost inward.
        _exit_id: Shared destination for function exits.
    """

    def build(self, function: cst.FunctionDef) -> nx.DiGraph:
        """Build and return a CFG for one function definition.

        Args:
            function: Function whose body should be represented.

        Returns:
            Directed graph containing basic blocks and typed control-flow edges.
        """
        self._graph = nx.DiGraph()
        self._next_id = 0
        self._finalizers: list[tuple[cst.BaseStatement, ...]] = []
        self._exit_id = self._new_block(())
        entry_id = self._new_block(())
        self._build_suite(_suite_statements(function.body), [entry_id], [])
        return self._graph

    def _new_block(self, statements: tuple[cst.BaseStatement, ...]) -> int:
        """Create a graph node containing the supplied statements.

        Args:
            statements: Ordered statements assigned to the new block.

        Returns:
            The unique numeric identifier assigned to the block.
        """
        block_id = self._next_id
        self._next_id += 1
        self._graph.add_node(block_id, block=BasicBlock(block_id, statements))
        return block_id

    def _connect(self, sources: list[int], target: int, kind: str = "normal") -> None:
        """Connect each source block to a target with a typed edge.

        Args:
            sources: Existing source block identifiers.
            target: Destination block identifier.
            kind: Edge semantics, defaulting to sequential ``normal`` flow.

        Returns:
            None.
        """
        for source in sources:
            self._graph.add_edge(source, target, kind=kind)

    def _build_suite(
        self,
        statements: tuple[cst.BaseStatement, ...],
        incoming: list[int],
        loop_targets: list[tuple[int, int]],
    ) -> list[int]:
        """Build statement flow for a suite, dispatching structured constructs.

        Args:
            statements: Statements in the suite, in source order.
            incoming: Blocks from which this suite can be entered.
            loop_targets: Enclosing loop header/after-block pairs.

        Returns:
            Blocks where ordinary control flow leaves the suite.
        """
        current = incoming
        for statement in statements:
            if not current:
                break
            if isinstance(statement, cst.If):
                current = self._build_if(statement, current, loop_targets)
            elif isinstance(statement, (cst.For, cst.While)):
                current = self._build_loop(statement, current, loop_targets)
            elif isinstance(statement, cst.Try):
                current = self._build_try(statement, current, loop_targets)
            elif isinstance(statement, cst.With):
                header = self._new_block((statement,))
                self._connect(current, header)
                current = self._build_suite(
                    _suite_statements(statement.body), [header], loop_targets
                )
            else:
                block = self._new_block((statement,))
                self._connect(current, block)
                current = self._finish_simple_statement(statement, block, loop_targets)
        return current

    def _build_if(
        self,
        statement: cst.If,
        incoming: list[int],
        loop_targets: list[tuple[int, int]],
        incoming_kind: str = "normal",
    ) -> list[int]:
        """Build condition, true/false branches, and their join block.

        Args:
            statement: Conditional statement to represent.
            incoming: Blocks flowing into the condition.
            loop_targets: Enclosing loop header/after-block pairs.
            incoming_kind: Edge label for a chained ``elif`` condition.

        Returns:
            The join block receiving normal exits from the branches.
        """
        header = self._new_block((statement,))
        self._connect(incoming, header, incoming_kind)
        join = self._new_block(())
        true_entry = self._new_block(())
        self._graph.add_edge(header, true_entry, kind="true")
        exits = self._build_suite(_suite_statements(statement.body), [true_entry], loop_targets)

        if isinstance(statement.orelse, cst.If):
            false_exits = self._build_if(
                statement.orelse, [header], loop_targets, incoming_kind="false"
            )
        elif statement.orelse is not None:
            false_entry = self._new_block(())
            self._graph.add_edge(header, false_entry, kind="false")
            false_exits = self._build_suite(
                _suite_statements(statement.orelse.body), [false_entry], loop_targets
            )
        else:
            false_exits = []
            self._graph.add_edge(header, join, kind="false")

        self._connect(exits, join)
        self._connect(false_exits, join)
        return [join]

    def _build_loop(
        self,
        statement: cst.For | cst.While,
        incoming: list[int],
        loop_targets: list[tuple[int, int]],
    ) -> list[int]:
        """Build a loop header, body, optional else suite, and back edge.

        Args:
            statement: ``for`` or ``while`` statement to represent.
            incoming: Blocks flowing into the loop header.
            loop_targets: Enclosing loop header/after-block pairs.

        Returns:
            The block following the loop's normal completion.
        """
        header = self._new_block((statement,))
        self._connect(incoming, header)
        after = self._new_block(())
        body_entry = self._new_block(())
        self._graph.add_edge(header, body_entry, kind="loop_body")
        else_entry = self._new_block(()) if statement.orelse else None
        self._graph.add_edge(
            header, else_entry if else_entry is not None else after, kind="loop_exit"
        )
        body_exits = self._build_suite(
            _suite_statements(statement.body),
            [body_entry],
            [*loop_targets, (header, after)],
        )
        self._connect(body_exits, header, "loop_back")
        if statement.orelse and else_entry is not None:
            else_exits = self._build_suite(
                _suite_statements(statement.orelse.body), [else_entry], loop_targets
            )
            self._connect(else_exits, after)
        return [after]

    def _build_try(
        self,
        statement: cst.Try,
        incoming: list[int],
        loop_targets: list[tuple[int, int]],
    ) -> list[int]:
        """Build protected, exception-handler, else, and finally flow.

        Args:
            statement: Try statement to represent.
            incoming: Blocks flowing into the try header.
            loop_targets: Enclosing loop header/after-block pairs.

        Returns:
            The join block reached after normal completion and finalization.
        """
        header = self._new_block((statement,))
        self._connect(incoming, header)
        join = self._new_block(())
        branches: list[tuple[str, tuple[cst.BaseStatement, ...]]] = [
            ("try", _suite_statements(statement.body))
        ]
        branches.extend(
            ("exception", _suite_statements(handler.body))
            for handler in statement.handlers
        )
        outer_finalizers = self._finalizers
        if statement.finalbody:
            self._finalizers = [
                *outer_finalizers,
                _suite_statements(statement.finalbody.body),
            ]
        try_entry = self._new_block(())
        self._graph.add_edge(header, try_entry, kind="try")
        try_exits = self._build_suite(branches[0][1], [try_entry], loop_targets)
        if statement.orelse:
            else_entry = self._new_block(())
            self._connect(try_exits, else_entry)
            try_exits = self._build_suite(
                _suite_statements(statement.orelse.body), [else_entry], loop_targets
            )
        exits = try_exits
        for kind, body in branches[1:]:
            branch_entry = self._new_block(())
            self._graph.add_edge(header, branch_entry, kind=kind)
            exits.extend(self._build_suite(body, [branch_entry], loop_targets))
        self._finalizers = outer_finalizers
        if statement.finalbody:
            final_entry = self._new_block(())
            # Normal completion enters the finalizer; abrupt completion is
            # routed through active finalizers by _route_abrupt above.
            self._connect(exits, final_entry)
            exits = self._build_suite(
                _suite_statements(statement.finalbody.body), [final_entry], loop_targets
            )
        self._connect(exits, join)
        return [join]

    def _finish_simple_statement(
        self,
        statement: cst.BaseStatement,
        block: int,
        loop_targets: list[tuple[int, int]],
    ) -> list[int]:
        """Route abrupt simple statements and retain ordinary fall-through.

        Args:
            statement: Statement whose small statements should be inspected.
            block: Block containing the statement.
            loop_targets: Enclosing loop header/after-block pairs.

        Returns:
            The block as a normal-flow exit, or an empty list after abrupt flow.
        """
        small_statements = (
            statement.body if isinstance(statement, cst.SimpleStatementLine) else ()
        )
        for small_statement in small_statements:
            if isinstance(small_statement, (cst.Return, cst.Raise)):
                self._route_abrupt(block, self._exit_id, "exit", loop_targets)
                return []
            if isinstance(small_statement, cst.Break) and loop_targets:
                self._route_abrupt(
                    block, loop_targets[-1][1], "break", loop_targets
                )
                return []
            if isinstance(small_statement, cst.Continue) and loop_targets:
                self._route_abrupt(
                    block, loop_targets[-1][0], "continue", loop_targets
                )
                return []
        return [block]

    def _route_abrupt(
        self,
        source: int,
        target: int,
        kind: str,
        loop_targets: list[tuple[int, int]],
    ) -> None:
        """Route return, raise, break, or continue through active finalizers.

        Finalizers are applied from innermost to outermost (reverse activation
        order) before the abrupt edge reaches its requested target. Each suite is
        temporarily removed from the active stack while it is built so an abrupt
        statement inside that finalizer does not re-run the same finalizer.

        Args:
            source: Block where abrupt control flow originates.
            target: Exit, loop-header, or loop-after destination.
            kind: Edge label describing the abrupt action.
            loop_targets: Enclosing loop header/after-block pairs.

        Returns:
            None.
        """
        current = [source]
        active_finalizers = self._finalizers
        for index in reversed(range(len(active_finalizers))):
            finalizer = active_finalizers[index]
            self._finalizers = active_finalizers[:index]
            current = self._build_suite(finalizer, current, loop_targets)
            if not current:
                self._finalizers = active_finalizers
                return
        self._finalizers = active_finalizers
        self._connect(current, target, kind)


def _suite_statements(suite: cst.BaseSuite) -> tuple[cst.BaseStatement, ...]:
    """Return a suite's statements as a consistent tuple.

    Args:
        suite: Indented or one-line LibCST suite.

    Returns:
        The suite body statements, preserving source order.
    """
    if isinstance(suite, cst.IndentedBlock):
        return tuple(suite.body)
    return (suite,)


def _dotted_name(node: cst.BaseExpression) -> str:
    """Render a name or attribute chain as a dotted string.

    Args:
        node: Expression to render.

    Returns:
        Dotted identifier for names/attributes, or an empty string otherwise.
    """
    if isinstance(node, cst.Name):
        return node.value
    if isinstance(node, cst.Attribute):
        return f"{_dotted_name(node.value)}.{node.attr.value}"
    return ""


def _type_name(node: cst.BaseExpression) -> str:
    """Extract a useful type name, including the first ``Annotated`` argument.

    Args:
        node: Type annotation expression.

    Returns:
        Dotted type name when representable, otherwise an empty string.
    """
    if isinstance(node, cst.Subscript) and _dotted_name(node.value) == "Annotated":
        if node.slice:
            subscript = node.slice[0].slice
            if isinstance(subscript, cst.Index):
                return _dotted_name(subscript.value)
    return _dotted_name(node)


class Repo:
    """Repository-wide index of Python files, functions, and analysis graphs.

    Attributes:
        root_dir: Root directory used to resolve import-graph search paths.
        files: Python file units indexed by repository-relative path.
        functions: Function units indexed by qualified function name.
        call_graph: Directed interprocedural graph with call-site metadata.
        findings: Findings emitted through :meth:`report`.
        _import_graph: Lazily constructed module-import graph, if available.
        _parents: CST node-to-parent index used for ancestry queries.
    """

    def __init__(self, files: dict[str, str], root_dir: Path) -> None:
        """Parse and index repository source files and construct the call graph.

        Args:
            files: Repository-relative paths mapped to source text.
            root_dir: Repository root used for import discovery.

        Returns:
            None.
        """
        self.root_dir = root_dir
        self.files: dict[str, FileUnit] = {}
        self.functions: dict[str, FunctionUnit] = {}
        self.call_graph = nx.DiGraph()
        self.findings: list[Finding] = []
        self._import_graph: nx.DiGraph | Any | None = None
        self._parents: dict[cst.CSTNode, cst.CSTNode] = {}
        for path, source in files.items():
            if not path.endswith(".py"):
                continue
            tree = cst.parse_module(source)
            # Keep the parsed CST objects themselves: parent indexing and
            # PositionProvider metadata must refer to the same node identities.
            wrapper = MetadataWrapper(tree, unsafe_skip_copy=True)
            module = _module_name(path)
            visitor = _IndexVisitor(module, _package_name(path))
            wrapper.visit(visitor)
            unit = FileUnit(
                path=path,
                module=module,
                source=source,
                cst_tree=tree,
                cst_wrapper=wrapper,
                comments=visitor.comments,
                imports=visitor.imports,
                class_fields=visitor.class_fields,
            )
            self.files[path] = unit
            for node, start, end, scope in visitor.functions:
                qualname = ".".join((module, *scope, node.name.value))
                function = FunctionUnit(
                    name=node.name.value,
                    qualname=qualname,
                    module=module,
                    file=path,
                    line=start,
                    end_line=end,
                    is_async=node.asynchronous is not None,
                    decorators=tuple(node.decorators),
                    params=tuple(node.params.params),
                    node=node,
                )
                self.functions[qualname] = function
                self.call_graph.add_node(qualname, function=function)
            for child in tree.children:
                self._index_parents(tree, child)
        self._build_call_graph()

    def _index_parents(self, parent: cst.CSTNode, node: cst.CSTNode) -> None:
        """Index a CST node's parent and recursively index its descendants.

        Args:
            parent: Parent node to associate with ``node``.
            node: Child node whose subtree should be indexed.

        Returns:
            None.
        """
        self._parents[node] = parent
        for child in node.children:
            self._index_parents(node, child)

    def _build_call_graph(self) -> None:
        """Resolve local calls and statically injected callable references.

        The module-wide call visitor is filtered to the current function: calls
        inside nested function definitions are excluded because they execute in
        the nested function's context, not as part of the enclosing function.
        Edges of kind ``call`` represent ordinary call expressions;
        ``default_arg`` edges capture callable references in parameter defaults
        and annotations; ``decorator_arg`` edges capture callable references in
        decorator arguments, including FastAPI ``Depends`` declarations.

        Returns:
            None.
        """
        for fn in self.functions.values():
            unit = self.files[fn.file]
            variable_types = _AssignmentVisitor(unit.module, unit.imports)
            fn.node.visit(variable_types)
            visitor = _CallVisitor()
            unit.cst_wrapper.visit(visitor)
            for node, call_line in visitor.calls:
                ancestors = self.ancestors(node)
                if fn.node not in ancestors:
                    continue
                # The module visitor also sees nested definitions; do not
                # attribute their body calls to the enclosing function.
                if any(
                    isinstance(parent, cst.FunctionDef)
                    for parent in ancestors[: ancestors.index(fn.node)]
                ):
                    continue
                target = _dotted_name(node.func)
                for callee in self._resolve_function(
                    target, fn, unit, variable_types.variable_types
                ):
                    self.call_graph.add_edge(
                        fn.qualname,
                        callee,
                        file=fn.file,
                        line=call_line,
                        ast_node=node,
                        kind="call",
                    )
            for parameter in fn.node.params.params:
                if parameter.default is not None:
                    self._add_injected_callable_edges(
                        fn,
                        parameter.default,
                        "default_arg",
                        unit,
                        variable_types.variable_types,
                    )
                if parameter.annotation is not None:
                    self._add_injected_callable_edges(
                        fn,
                        parameter.annotation.annotation,
                        "default_arg",
                        unit,
                        variable_types.variable_types,
                    )
            for decorator in fn.decorators:
                expression = decorator.decorator
                if isinstance(expression, cst.Call):
                    for argument in expression.args:
                        self._add_injected_callable_edges(
                            fn,
                            argument.value,
                            "decorator_arg",
                            unit,
                            variable_types.variable_types,
                        )

    def _add_injected_callable_edges(
        self,
        caller: FunctionUnit,
        expression: cst.CSTNode,
        kind: str,
        unit: FileUnit,
        variable_types: dict[str, str],
    ) -> None:
        """Add graph edges for callable names embedded in an expression.

        Args:
            caller: Function containing the injected expression.
            expression: Default, annotation, or decorator argument to inspect.
            kind: Call-graph edge kind describing the injection site.
            unit: File metadata used to resolve imported names.
            variable_types: Inferred local variable types used for resolution.

        Returns:
            None.
        """
        names = _NameVisitor()
        expression.visit(names)
        for name in names.names:
            for callee in self._resolve_function(name, caller, unit, variable_types):
                self.call_graph.add_edge(
                    caller.qualname,
                    callee,
                    file=caller.file,
                    line=caller.line,
                    ast_node=expression,
                    kind=kind,
                )

    def _resolve_function(
        self,
        target: str,
        caller: FunctionUnit,
        unit: FileUnit,
        variable_types: dict[str, str],
    ) -> list[str]:
        """Resolve a dotted call target to at most one indexed function.

        Args:
            target: Dotted spelling of the call target.
            caller: Calling function, used to resolve instance fields.
            unit: File metadata containing imports and inferred class fields.
            variable_types: Local variable-to-type mappings.

        Returns:
            A list containing the first matching qualified function, or empty.
        """
        parts = target.split(".")
        if parts[0] == "self" and len(parts) > 1:
            class_name = caller.qualname.rpartition(".")[0]
            field_type = unit.class_fields.get(f"{class_name}.{parts[1]}")
            if field_type:
                resolved_type = unit.imports.get(field_type.split(".")[0], field_type)
                target = ".".join((resolved_type, *parts[2:]))
        elif len(parts) > 1 and parts[0] in variable_types:
            target = ".".join((variable_types[parts[0]], *parts[1:]))
        else:
            imported = unit.imports.get(parts[0])
            if imported:
                target = ".".join((imported, *parts[1:]))
        return [
            name
            for name in self.functions
            if name == target or name.endswith(f".{target}")
        ][:1]

    @property
    def import_graph(self):
        """Return the lazily built module import graph.

        When top-level package initializers are unavailable, a lightweight graph
        is synthesized from indexed imports instead of invoking Grimp. Grimp is
        given ``cache_dir=None`` to prevent creation or reuse of a disk-backed
        ``.grimp_cache`` directory.

        Returns:
            A directed import graph from Grimp or NetworkX.
        """
        if self._import_graph is not None:
            return self._import_graph
        package_names = {unit.module.split(".")[0] for unit in self.files.values()}
        top_packages = sorted(
            {
                unit.module
                for path, unit in self.files.items()
                if path.endswith("/__init__.py") and "." not in unit.module
            }
        )
        if not top_packages:
            # Without top-level __init__.py files, use indexed imports instead
            # of passing invalid package roots to Grimp.
            graph = nx.DiGraph()
            for unit in self.files.values():
                for imported in unit.imports.values():
                    target = imported.split(".")[0]
                    if target in package_names:
                        graph.add_edge(unit.module, imported)
            self._import_graph = graph
            return graph
        import grimp
        search_paths = [
            str(path)
            for path in (self.root_dir.resolve() / "src", self.root_dir.resolve())
            if path.exists()
        ]
        sys.path[:0] = search_paths
        try:
            self._import_graph = grimp.build_graph(
                *top_packages, include_external_packages=True, cache_dir=None
            )
        finally:
            for path in search_paths:
                sys.path.remove(path)
        return self._import_graph

    def ancestors(self, node: cst.CSTNode) -> list[cst.CSTNode]:
        """Return all indexed ancestors of a CST node, nearest first.

        Args:
            node: CST node whose parent chain should be followed.

        Returns:
            Ancestor nodes ordered from the immediate parent to the root.
        """
        ancestors = []
        while node in self._parents:
            node = self._parents[node]
            ancestors.append(node)
        return ancestors

    def is_inside(
        self, node: cst.CSTNode, parent_types: tuple[type[cst.CSTNode], ...]
    ) -> bool:
        """Check whether any ancestor of a node has one of the requested types.

        Args:
            node: CST node whose ancestry should be checked.
            parent_types: Node classes that qualify as a containing ancestor.

        Returns:
            True when a matching ancestor exists; otherwise False.
        """
        return any(isinstance(parent, parent_types) for parent in self.ancestors(node))

    def trace_dataflow(
        self,
        source: str | Iterable[str],
        sinks: set[str],
        sanitizers: set[str] | None = None,
    ) -> list[tuple[FunctionUnit, cst.Call]]:
        """Find tainted flows from named values or source calls to named sinks.

        Propagation iterates until a fixed point: each ``while changed`` round
        visits functions using current tainted parameters/calls, then propagates
        new facts across call-graph edges. A tainted callee return marks its call
        expression tainted in the caller (``has_tainted_return``), while tainted
        positional and keyword arguments seed the corresponding callee parameter.
        Sanitizer calls stop taint traversal into their expression arguments.

        Args:
            source: One source value/call name or an iterable of source names.
                A trailing ``()`` is removed when matching source call names.
            sinks: Qualified call names to treat as sinks.
            sanitizers: Qualified call names that terminate taint propagation.

        Returns:
            Function/call pairs for sink calls reached by tainted arguments.
        """
        source_values = {source} if isinstance(source, str) else set(source)
        sources = {value.removesuffix("()") for value in source_values}
        safe_calls = sanitizers or set()
        visitors: dict[str, _DataflowVisitor] = {}
        seeds: dict[str, set[str]] = {}
        tainted_calls: dict[str, set[cst.Call]] = {}
        for qualname, function in self.functions.items():
            names = _NameVisitor()
            function.node.visit(names)
            params = {parameter.name.value for parameter in function.params}
            matching_sources = sources & (set(names.names) | params)
            if matching_sources:
                seeds[qualname] = matching_sources

        # Revisit functions until no call result or callee parameter gains taint.
        changed = True
        while changed:
            changed = False
            for qualname, function in self.functions.items():
                visitor = _DataflowVisitor(
                    seeds.get(qualname, set()),
                    sinks,
                    safe_calls,
                    tainted_calls.get(qualname, set()),
                    sources,
                )
                function.node.visit(visitor)
                visitors[qualname] = visitor
            for caller, callee, edge in self.call_graph.edges(data=True):
                visitor = visitors[caller]
                call = edge.get("ast_node")
                if not isinstance(call, cst.Call):
                    continue
                if visitors[callee].has_tainted_return:
                    # Propagate taint upward when the callee returns tainted data.
                    caller_calls = tainted_calls.setdefault(caller, set())
                    if call not in caller_calls:
                        caller_calls.add(call)
                        changed = True
                callee_params = self.functions[callee].params
                position = 0
                for argument in call.args:
                    if argument.keyword is not None:
                        param = next(
                            (
                                item
                                for item in callee_params
                                if item.name.value == argument.keyword.value
                            ),
                            None,
                        )
                    else:
                        # Positional arguments map by position; keyword arguments
                        # above map by the explicit parameter name.
                        param = callee_params[position] if position < len(callee_params) else None
                        position += 1
                    if param and visitor._contains_tainted(argument.value):
                        callee_seeds = seeds.setdefault(callee, set())
                        if param.name.value not in callee_seeds:
                            callee_seeds.add(param.name.value)
                            changed = True

        return [
            (self.functions[qualname], call)
            for qualname, visitor in visitors.items()
            for call in visitor.findings
        ]

    def report(
        self,
        file: str,
        line: int,
        message: str,
        end_line: int | None = None,
        trace: list[str] | None = None,
    ) -> Finding:
        """Create, retain, and return a finding for a source location.

        Args:
            file: Repository-relative path associated with the finding.
            line: One-based starting line.
            message: Human-readable finding description.
            end_line: Optional final line; defaults to ``line`` when falsey.
            trace: Optional interprocedural call/data-flow steps.

        Returns:
            The newly appended :class:`Finding`.
        """
        finding = Finding(file, line, end_line or line, message, trace or [])
        self.findings.append(finding)
        return finding


def _module_name(path: str) -> str:
    """Convert a repository-relative Python path to a dotted module name.

    Args:
        path: Source path, optionally rooted under ``src``.

    Returns:
        Dotted module name with package initializer and ``src`` removed.
    """
    parts = list(Path(path).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    if parts and parts[0] == "src":
        parts.pop(0)
    return ".".join(parts)


def _package_name(path: str) -> str:
    """Return the dotted package containing a Python source path.

    Args:
        path: Repository-relative Python path.

    Returns:
        The module name for ``__init__.py`` or its parent package otherwise.
    """
    module = _module_name(path)
    return module if path.endswith("/__init__.py") else module.rpartition(".")[0]
