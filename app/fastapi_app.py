"""Find `app = FastAPI(...)` in a Python file (spec F-06, §9). Repo detection and the router edit
share this, so OBot never promises an automatic router it cannot add."""

import ast
import re
from dataclasses import dataclass


@dataclass
class AppStatement:
    name: str  # the variable holding the app
    indent: str
    end_line: int  # 1-based last line of the statement
    import_line: int  # insert a top-level import after this 1-based line

    @property
    def nested(self) -> bool:
        """Inside a function, e.g. `def create_app()`."""
        return bool(self.indent)


def split_lines(text: str) -> list[str]:
    """Lines as `ast` counts them (str.splitlines also splits on form feeds, U+2028, …)."""
    lines = re.split(r"\r\n|\r|\n", text)
    return lines[:-1] if lines[-1] == "" else lines


def _app_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Assign) and len(node.targets) == 1:
        target = node.targets[0]
    elif isinstance(node, ast.AnnAssign):
        target = node.target
    else:
        return None
    if not isinstance(target, ast.Name) or not isinstance(node.value, ast.Call):
        return None
    func = node.value.func
    called = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
    return target.id if called == "FastAPI" else None


def _import_line(tree: ast.Module, app_line: int) -> int:
    before = [n for n in tree.body if n.lineno <= app_line]
    imports = [n.end_lineno for n in before if isinstance(n, ast.Import | ast.ImportFrom)]
    if imports:
        return imports[-1]
    holder = before[-1]  # the top-level statement with the app: go above it and its decorators
    decorators = getattr(holder, "decorator_list", [])
    return min(n.lineno for n in [holder, *decorators]) - 1


def find_app(text: str) -> AppStatement | None:
    """The first module-level app, else the first one inside a function; None if there is none on
    lines of its own (a line can only be added after a whole statement)."""
    if "FastAPI" not in text:
        return None
    try:
        tree = ast.parse(text.removeprefix("\ufeff"))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None
    lines = split_lines(text.removeprefix("\ufeff"))
    found = []
    for node in ast.walk(tree):
        name = _app_name(node)
        if name is None:
            continue
        first, last = lines[node.lineno - 1].encode(), lines[node.end_lineno - 1].encode()
        indent = first[: node.col_offset].decode()
        rest = last[node.end_col_offset :].decode().strip()
        if not indent.strip() and (not rest or rest.startswith("#")):
            found.append(
                AppStatement(name, indent, node.end_lineno, _import_line(tree, node.lineno))
            )
    return min(found, key=lambda a: (a.nested, a.end_line), default=None)
