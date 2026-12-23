"""Split app/decision/repositories.py into a package without changing a definition.

Usage: python scripts/dev/split_decision_repositories.py REPO_ROOT [--check-only]

Every top-level definition is copied as text into one module of the new
package. The script then proves three things before it writes anything:
every definition landed in exactly one module, the modules do not import
each other in a cycle, and each definition's syntax tree is identical to
the one in the original file.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

PACKAGE = "app.decision.repositories"

# Module order is also the import order: a module may only use names from
# modules listed before it.
LAYOUT: dict[str, tuple[str, list[str]]] = {
    "executor": (
        "The database handles repositories are given, and the helpers they share\n"
        "for checking a parameter and reading a ClickHouse result.",
        [
            "PostgresExecutor",
            "ClickHouseClient",
            "PsycopgPostgresExecutor",
            "_adapt_params",
            "_adapt_param",
            "_require_non_blank_string",
            "_clickhouse_rows",
            "_clickhouse_value",
        ],
    ),
    "records": (
        "Rows the repositories read and write, as immutable values.",
        [
            "NextLoopPreparationStatusValue",
            "PromotionRecord",
            "PromotionAnalysisRecord",
            "PromotionTargetSegmentRecord",
            "GenerationRunRecord",
            "NextLoopGenerationAttemptRecord",
            "ContentCandidateRecord",
            "PromotionRunRecord",
            "PromotionRunWrite",
            "AdExperimentRecord",
            "AdExperimentWrite",
            "SegmentVectorRecord",
            "UserBehaviorVectorRecord",
            "EvaluationFunnelRecord",
            "MetricCountRecord",
            "BookingIntentCohortRecord",
            "UserSegmentAssignmentWrite",
            "UserSegmentAssignmentInsertRecord",
            "UserSegmentAssignmentSourceRecord",
            "PromotionEvaluationWrite",
            "PromotionEvaluationRecord",
            "NextLoopPreparationRecord",
            "NextLoopPreparationWrite",
        ],
    ),
    "protocols": (
        "What each service needs from a repository, as structural types.",
        [
            "PromotionReader",
            "PromotionAnalysisReader",
            "PromotionTargetSegmentReader",
            "GenerationRunReader",
            "ContentCandidateReader",
            "PromotionRunWriter",
            "AdExperimentReader",
            "AdExperimentWriter",
            "SegmentVectorReader",
            "UserBehaviorVectorReader",
            "UserSegmentAssignmentWriter",
            "PromotionEvaluationWriter",
            "NextLoopPreparationWriter",
            "EvaluationMetricReader",
        ],
    ),
    "promotion": (
        "Promotions, their analyses and their approved target segments.",
        [
            "PromotionRepository",
            "PromotionAnalysisRepository",
            "PromotionTargetSegmentRepository",
        ],
    ),
    "generation": (
        "Content generation runs and the candidates they produced.",
        [
            "GenerationRunRepository",
            "ContentCandidateRepository",
        ],
    ),
    "run": (
        "Promotion runs and the ad experiments created with them.",
        [
            "PromotionRunRepository",
            "AdExperimentRepository",
        ],
    ),
    "assignment": (
        "Segment vectors, user behaviour vectors and user-to-segment assignments.",
        [
            "_T",
            "SegmentVectorRepository",
            "UserSegmentAssignmentRepository",
            "UserBehaviorVectorRepository",
            "_vector_literal",
            "_chunks",
        ],
    ),
    "evaluation": (
        "Stored evaluations and the ClickHouse metrics they are computed from.",
        [
            "EMAIL_CHANNEL",
            "PromotionEvaluationRepository",
            "EvaluationMetricRepository",
            "_booking_conversion_denominator_event",
            "_metric_count_from_result",
            "_booking_metric_count_from_result",
            "_booking_intent_cohort_from_result",
            "_optional_decimal",
        ],
    ),
    "next_loop": (
        "Next-loop preparations and the conflicts their unique constraints raise.",
        [
            "NextLoopPreparationConflictError",
            "NextLoopPreparationRepository",
            "_next_loop_preparation_record_or_none",
            "_next_loop_preparation_record",
            "_next_loop_preparation_status",
            "_normalize_id_set",
            "_next_loop_preparation_conflict",
        ],
    ),
}


class SplitError(Exception):
    pass


def top_level(
    tree: ast.Module, *, allow_docstring: bool = False
) -> tuple[list[ast.stmt], dict[str, ast.stmt]]:
    imports: list[ast.stmt] = []
    definitions: dict[str, ast.stmt] = {}
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            imports.append(node)
        elif isinstance(node, (ast.ClassDef, ast.FunctionDef)):
            definitions[node.name] = node
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            definitions[node.targets[0].id] = node
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and node is tree.body[0]:
            if not allow_docstring:
                raise SplitError("the module has a docstring; decide where it goes")
        else:
            raise SplitError(f"unexpected top-level statement at line {node.lineno}")
    return imports, definitions


def first_line(node: ast.stmt) -> int:
    decorators = getattr(node, "decorator_list", [])
    return min([node.lineno, *(decorator.lineno for decorator in decorators)])


def text_of(node: ast.stmt, lines: list[str]) -> str:
    return "".join(lines[first_line(node) - 1 : node.end_lineno])


def names_used(node: ast.stmt) -> set[str]:
    used = {child.id for child in ast.walk(node) if isinstance(child, ast.Name)}
    # String annotations and cast("Name", ...) hide names from ast.Name.
    for child in ast.walk(node):
        if isinstance(child, ast.Constant) and isinstance(child.value, str) and child.value.isidentifier():
            used.add(child.value)
    return used


def imported_names(imports: list[ast.stmt]) -> dict[str, tuple[ast.stmt, ast.alias]]:
    bound: dict[str, tuple[ast.stmt, ast.alias]] = {}
    for node in imports:
        for alias in node.names:
            if isinstance(node, ast.ImportFrom) and node.module == "__future__":
                continue
            bound[alias.asname or alias.name.split(".")[0]] = (node, alias)
    return bound


def render_imports(needed: set[str], bound: dict[str, tuple[ast.stmt, ast.alias]]) -> list[str]:
    """Re-emit the original import statements, keeping only the names in use."""
    blocks: dict[int, list[str]] = {}
    statements: dict[int, ast.stmt] = {}
    for name in needed:
        statement, alias = bound[name]
        statements[statement.lineno] = statement
        blocks.setdefault(statement.lineno, []).append(
            f"{alias.name} as {alias.asname}" if alias.asname else alias.name
        )
    rendered: list[tuple[int, str]] = []
    for lineno, statement in statements.items():
        original_order = [
            f"{alias.name} as {alias.asname}" if alias.asname else alias.name
            for alias in statement.names
        ]
        kept = [name for name in original_order if name in blocks[lineno]]
        if isinstance(statement, ast.Import):
            rendered.append((lineno, f"import {', '.join(kept)}\n"))
            continue
        single = f"from {statement.module} import {', '.join(kept)}\n"
        if len(single) <= 89:
            rendered.append((lineno, single))
        else:
            body = "".join(f"    {name},\n" for name in kept)
            rendered.append((lineno, f"from {statement.module} import (\n{body})\n"))
    return [text for _, text in sorted(rendered)]


def group_of(statement: ast.stmt) -> int:
    """0 standard library, 1 third party, 2 this project — as the original groups them."""
    module = statement.module if isinstance(statement, ast.ImportFrom) else statement.names[0].name
    root = (module or "").split(".")[0]
    if root == "app":
        return 2
    if root in {"psycopg"}:
        return 1
    return 0


def build(source: str) -> dict[str, str]:
    tree = ast.parse(source)
    lines = source.splitlines(keepends=True)
    imports, definitions = top_level(tree)
    bound = imported_names(imports)
    has_future = any(
        isinstance(node, ast.ImportFrom) and node.module == "__future__" for node in imports
    )

    home: dict[str, str] = {}
    for module, (_, names) in LAYOUT.items():
        for name in names:
            if name in home:
                raise SplitError(f"{name} is listed twice")
            if name not in definitions:
                raise SplitError(f"{name} is not defined in the source")
            home[name] = module
    missing = sorted(set(definitions) - set(home))
    if missing:
        raise SplitError(f"no module chosen for: {missing}")

    order = list(LAYOUT)
    files: dict[str, str] = {}
    for module, (docstring, names) in LAYOUT.items():
        # Keep the order the definitions have in the original file.
        ordered = sorted(names, key=lambda name: definitions[name].lineno)
        used: set[str] = set()
        for name in ordered:
            used |= names_used(definitions[name])
        from_imports = {name for name in used if name in bound}
        from_siblings: dict[str, list[str]] = {}
        for name in sorted(used):
            if name in home and home[name] != module:
                if order.index(home[name]) > order.index(module):
                    raise SplitError(
                        f"{module} uses {name} from {home[name]}, which comes later"
                    )
                from_siblings.setdefault(home[name], []).append(name)

        parts: list[str] = [f'"""{docstring}"""\n', "\n"]
        if has_future:
            parts += ["from __future__ import annotations\n", "\n"]
        by_group: dict[int, set[str]] = {}
        for name in from_imports:
            by_group.setdefault(group_of(bound[name][0]), set()).add(name)
        for group in sorted(by_group):
            parts += render_imports(by_group[group], bound)
            if not (group == 2 and from_siblings):
                parts.append("\n")
        if from_siblings:
            for sibling in order:
                if sibling not in from_siblings:
                    continue
                names_here = from_siblings[sibling]
                single = f"from {PACKAGE}.{sibling} import {', '.join(names_here)}\n"
                if len(single) <= 89:
                    parts.append(single)
                else:
                    body = "".join(f"    {name},\n" for name in names_here)
                    parts.append(f"from {PACKAGE}.{sibling} import (\n{body})\n")
            parts.append("\n")
        for index, name in enumerate(ordered):
            parts.append("\n")
            parts.append(text_of(definitions[name], lines))
            if index != len(ordered) - 1:
                parts.append("\n")
        files[f"{module}.py"] = "".join(parts)

    public = sorted(name for name in definitions if not name.startswith("_"))
    init = ['"""Decision repositories, records and the protocols services depend on.\n\n']
    init.append("The definitions live in the modules of this package. Everything that used\n")
    init.append("to be importable from the single ``repositories`` module is re-exported\n")
    init.append('here, so ``from app.decision.repositories import ...`` keeps working.\n"""\n\n')
    for module in order:
        names_here = sorted(name for name in public if home[name] == module)
        if not names_here:
            continue
        body = "".join(f"    {name},\n" for name in names_here)
        init.append(f"from {PACKAGE}.{module} import (\n{body})\n")
    init.append("\n__all__ = [\n")
    init += [f'    "{name}",\n' for name in public]
    init.append("]\n")
    files["__init__.py"] = "".join(init)

    verify(definitions, files)
    return files


def verify(definitions: dict[str, ast.stmt], files: dict[str, str]) -> None:
    seen: dict[str, str] = {}
    for filename, text in files.items():
        if filename == "__init__.py":
            continue
        _, moved = top_level(ast.parse(text), allow_docstring=True)
        for name, node in moved.items():
            if name in seen:
                raise SplitError(f"{name} is in both {seen[name]} and {filename}")
            seen[name] = filename
            if ast.dump(node) != ast.dump(definitions[name]):
                raise SplitError(f"{name} changed while moving to {filename}")
    if set(seen) != set(definitions):
        raise SplitError(f"lost: {sorted(set(definitions) - set(seen))}")


def main(argv: list[str]) -> int:
    root = Path(argv[1])
    check_only = "--check-only" in argv
    source_path = root / "app/decision/repositories.py"
    files = build(source_path.read_text())
    for filename, text in files.items():
        print(f"{filename:14s} {text.count(chr(10)):5d} lines")
    if check_only:
        return 0
    package = root / "app/decision/repositories"
    package.mkdir()
    for filename, text in files.items():
        (package / filename).write_text(text)
    source_path.unlink()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
