import difflib
import os

import numpy as np
import pytest

from app.pipeline import files as f
from app.templating import KEY_LIKE, build_index_files, default_slots, prepare_index, render_bot

MAIN = (
    "from fastapi import FastAPI\nfrom app.api import (\n    users,\n)\n\n"
    "app = FastAPI(\n    title='x',\n)\napp.include_router(users.router)\n"
)
RECORDS = [{"name": "a", "price": 1}, {"name": "b", "price": 2}]
TARGET = {"repo": "acme/shop", "auto_router": True, "fastapi_app": "app/main.py"}


def _added_only(old: str, new: str) -> list[str]:
    diff = [d for d in difflib.ndiff(old.splitlines(), new.splitlines()) if d[:1] in "+-"]
    assert all(d.startswith("+ ") for d in diff), diff
    return [d[2:] for d in diff]


def test_router_lines_added_once():
    once = f.add_router_lines(MAIN)
    assert _added_only(MAIN, once) == [f.ROUTER_IMPORT, "app.include_router(obot_router)"]
    lines = once.splitlines()
    assert lines.index(f.ROUTER_IMPORT) == 4  # after the multi-line import
    assert lines.index("app.include_router(obot_router)") == 9  # after `app = FastAPI(...)`
    assert f.add_router_lines(once) is None


def test_router_partial_presence_adds_only_missing():
    text = MAIN.replace(
        "from fastapi import FastAPI\n", f"from fastapi import FastAPI\n{f.ROUTER_IMPORT}\n"
    )
    assert _added_only(text, f.add_router_lines(text)) == ["app.include_router(obot_router)"]


def test_router_without_fastapi_assignment_is_unchanged():
    assert f.add_router_lines("from x import make\napp = make()\n") is None


FACTORY = (
    "import fastapi\n\n\ndef create_app():\n    app = fastapi.FastAPI(\n        title='x (y',\n"
    "    )  # main\n    return app\n\n\napp = create_app()\n"
)


@pytest.mark.parametrize("nl", ["\n", "\r\n"])
def test_router_lines_inside_an_app_factory(nl):
    once = f.add_router_lines(FACTORY.replace("\n", nl))
    lines = once.split(nl)
    assert lines[1] == f.ROUTER_IMPORT
    assert lines[8] == "    app.include_router(obot_router)" and lines[9] == "    return app"
    compile(once, "main.py", "exec")
    assert f.add_router_lines(once) is None


def test_router_keeps_a_bom_at_the_start():
    text = "\ufeffdef create_app():\n    from fastapi import FastAPI\n    app = FastAPI()\n"
    assert f.add_router_lines(text).startswith(f"\ufeff{f.ROUTER_IMPORT}\ndef create_app():\n")


def test_router_prefers_the_module_level_app_and_ignores_docstrings():
    text = '"""Usage:\n    app = FastAPI()\n"""\nfrom fastapi import FastAPI\n\n'
    text += "def demo():\n    api = FastAPI()\n\napp: FastAPI = FastAPI()\n"
    assert _added_only(text, f.add_router_lines(text)) == [
        f.ROUTER_IMPORT,
        "app.include_router(obot_router)",
    ]


@pytest.mark.parametrize(
    "text",
    [
        "def make():\n    return FastAPI()\n",
        "class S:\n    def __init__(self):\n        self.app = FastAPI()\n",
        "if x: app = FastAPI()\n",
        "app = FastAPI(); run(app)\n",
        "app = FastAPI(\n",
        "if x:\n    app = FastAPI()\nelse:\n    app = FastAPI(title='y')\n",
        "import os; X = (\n    1,\n)\napp = FastAPI()\n",
        "app = FastAPI()\n" + "#" * 200_000,
    ],
)
def test_router_is_not_added_where_a_line_would_not_fit(text):
    assert f.add_router_lines(text) is None


def test_router_import_goes_above_a_decorated_function_without_top_level_imports():
    text = "@cache\ndef make():\n    from fastapi import FastAPI\n    app = FastAPI()\n"
    assert f.add_router_lines(text).startswith(f"{f.ROUTER_IMPORT}\n@cache\ndef make():\n")


def test_env_names_idempotent_and_names_only():
    old = "OBOT_EMBED_KEY=x\nexport FOO=1\n"
    new = f.add_env_names(old, f.env_names("obot"))
    assert _added_only(old, new) == [f"{n}=" for n in f.ANSWER_LLM_KEYS]
    assert f.add_env_names(new, f.env_names("obot")) is None
    assert f.add_env_names(None, ["A"]) == "A=\n"


PYPROJECT = (
    '[project]\nname = "x"\ndependencies = [\n    "fastapi[all]>=0.1",\n    "numpy>=2"\n]\n'
    "\n[tool.x]\ndependencies = []\n"
)


def test_pyproject_deps_inserted_minimally():
    new = f.add_pyproject_deps(PYPROJECT, ["numpy>=1.26", "httpx>=0.27"])
    assert new.count("httpx") == 1 and new.count("numpy") == 1
    assert '    "numpy>=2",\n    "httpx>=0.27",\n]' in new
    assert "[tool.x]\ndependencies = []" in new
    assert f.add_pyproject_deps(new, ["numpy>=1.26", "httpx>=0.27"]) is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("[project]\ndependencies = []\n", '[project]\ndependencies = ["httpx"]\n'),
        ('[project]\ndependencies = ["a"]\n', '[project]\ndependencies = ["a", "httpx"]\n'),
        (
            '[project]\ndependencies = [\n    "a",\n    "b"]\n',
            '[project]\ndependencies = [\n    "a",\n    "b",\n    "httpx",\n]\n',
        ),
    ],
)
def test_pyproject_array_shapes(text, expected):
    assert f.add_pyproject_deps(text, ["httpx"]) == expected


def test_pyproject_without_project_deps():
    assert not f.has_project_deps("[tool.poetry]\nname='x'\n")


def test_requirements_name_normalization():
    old = "# deps\nNumPy==2.0\n-r base.txt\n"
    assert _added_only(old, f.add_requirements(old, ["numpy>=1.26", "httpx>=0.27"])) == [
        "httpx>=0.27"
    ]


def test_edits_keep_crlf_and_missing_newline():
    new = f.add_env_names("A=1\r\nB=2", ["C"])
    assert new == "A=1\r\nB=2\r\nC=\r\n"
    crlf_main = MAIN.replace("\n", "\r\n")
    out = f.add_router_lines(crlf_main)
    assert "\r\n" in out and "\n" not in out.replace("\r\n", "")
    assert f.add_gitignore("node_modules") == "node_modules\n.obot_cache/\n"


def _doc(slug="products", mode="obot"):
    slots = default_slots(RECORDS, "p.csv")
    recs, chunks = prepare_index(RECORDS, slots)
    vectors = np.ones((len(chunks), 4), dtype=np.float32) if mode == "obot" else None
    model = "obot-embed" if mode == "obot" else None
    index = build_index_files(slug, recs, chunks, mode, model, vectors)
    return f.DocBuild("doc_1", slug, "p.csv", slots, index)


USER_FILES = {"app/main.py": MAIN, ".env.example": "", "pyproject.toml": PYPROJECT}


def _build(mode="obot", **kw):
    args = dict(
        mode=mode,
        target=TARGET,
        docs=[_doc(mode=mode)],
        bots={},
        removed_slugs=[],
        user_files=USER_FILES,
        bot_only=False,
    )
    return f.build_file_set(**(args | kw))


def test_file_set_create_obot():
    bots = render_bot("shop", ["products"], "friendly", "ko", "안내해")
    fs = _build(bots=bots)
    assert set(fs.kinds.values()) == {
        "template",
        "generated",
        "env_names",
        "router",
        "dependency",
        "bot",
    }
    assert fs.kinds[".gitattributes"] == "generated" and ".gitignore" not in fs.files
    assert any(p.endswith(".f16.npy") for p in fs.files)
    assert fs.kinds["obot_rag/router.py"] == "template"
    assert fs.notes == []


def test_file_set_user_mode():
    fs = _build(mode="user")
    assert not any(p.endswith(".npy") for p in fs.files) and ".gitattributes" not in fs.files
    assert fs.files[".gitignore"] == b".obot_cache/\n"
    assert b"EMBED_API_KEY=" in fs.files[".env.example"]


def test_file_set_bot_only():
    bots = render_bot("shop", ["products"], "friendly", "ko", "안내해")
    fs = _build(bots=bots, bot_only=True)
    assert list(fs.files) == ["obot_rag/bots/shop.md"] and fs.sync_dirs == []


def test_removed_slugs_become_dirs_and_bad_slug_rejected():
    assert _build(removed_slugs=["faq"]).sync_dirs == [
        "obot_rag/data/products",
        "obot_rag/data/faq",
    ]
    with pytest.raises(ValueError):
        _build(removed_slugs=["../app"])


def test_notes_when_router_or_deps_cannot_be_added():
    fs = _build(user_files={"app/main.py": "app = make()\n"})
    assert len(fs.notes) == 2 and "app/main.py" not in fs.files


def test_no_key_values_in_files(monkeypatch):
    secret = "obk_live_" + "a1" * 20
    monkeypatch.setenv("OBOT_EMBED_KEY", secret)
    fs = _build()
    assert os.environ["OBOT_EMBED_KEY"] == secret
    for path, data in fs.files.items():
        assert secret.encode() not in data
        if fs.kinds[path] in ("env_names", "router", "dependency"):  # user files we edit
            assert not KEY_LIKE.search(data.decode()), path
