"""Find `app = FastAPI(...)` in a Python file (spec F-06, §9). Repo detection and the router edit
share this, so OBot never promises an automatic router it cannot add."""

import ast
import re
from dataclasses import dataclass

MAX_CHARS = 200_000  # parsing blocks the event loop; a real app file is far smaller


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


def is_python(text: str) -> bool:
    try:
        ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return False
    return True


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


def _is_whole_line(node: ast.stmt, lines: list[str]) -> bool:
    """Nothing else shares the statement's lines, so a line can be added after it."""
    before = lines[node.lineno - 1].encode()[: node.col_offset]
    rest = lines[node.end_lineno - 1].encode()[node.end_col_offset :].strip()
    return not before.strip() and (not rest or rest.startswith(b"#"))


def find_app(text: str) -> AppStatement | None:
    """The first module-level app, else the first one directly in a function body; None if there is
    none, or the file is too large or not valid Python for the server's own version."""
    if "FastAPI" not in text or len(text) > MAX_CHARS:
        return None
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None
    lines = split_lines(text)
    functions = (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef))
    for scope in (tree, *functions):
        for node in scope.body:
            name = _app_name(node)
            if name and _is_whole_line(node, lines):
                indent = lines[node.lineno - 1][: node.col_offset]
                return AppStatement(name, indent, node.end_lineno, _import_line(tree, node.lineno))
    return None
