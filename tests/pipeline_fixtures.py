"""Shared setup for the PR pipeline tests (`pytestmark = PIPELINE`): a RAG with parsed documents
on disk, a fake GitHub port for the request, and fake job dependencies (Claude, embedder, GitHub
writer)."""

import hashlib
from dataclasses import dataclass, field

import numpy as np
import pytest

from app.config import get_settings
from app.documents import service as documents_service
from app.documents import storage
from app.documents.schema import analyze
from app.github_port import get_github
from app.models import Bot, Document, Rag, new_id
from app.pipeline import job
from app.pipeline.files import FileSet
from app.pipeline.github_write import GitHubWriteError
from app.templating import default_slots
from tests.fakes import FakeGitHub

REPO = "acme/shop-api"
PIPELINE = pytest.mark.usefixtures("pipeline_env", "factory")
RECORDS = [{"name": "노트북", "price": 1200}, {"name": "마우스", "price": 30}]


@pytest.fixture
def pipeline_env(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("OBOT_EMBED_SERVER_URL", "http://embed.test/v1")
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


@pytest.fixture
def gh(app) -> FakeGitHub:
    fake = FakeGitHub()
    fake.add(REPO, id=101)
    app.dependency_overrides[get_github] = lambda: fake
    return fake


@pytest.fixture
def factory(app, sessionmaker):
    app.dependency_overrides[documents_service.get_db_factory] = lambda: sessionmaker
    return sessionmaker


async def make_rag(db, user, *, mode="user", status="draft", target=True) -> Rag:
    rag = Rag(
        rag_id=new_id("rag_"),
        user_id=user.user_id,
        name="상품 안내",
        status=status,
        embedding_mode=mode,
        embedding_model=None if mode == "obot" else "text-embedding-3-small",
        target={
            "repo": REPO,
            "base_branch": "main",
            "head_branch": "obot/sangpum-annae",
            "auto_router": True,
            "fastapi_app": "app/main.py",
        }
        if target
        else None,
    )
    db.add(rag)
    await db.commit()
    return rag


async def add_doc(
    db, rag, slug, records=RECORDS, *, status="ok", shipped=False, changed=False
) -> Document:
    doc = Document(
        doc_id=new_id("doc_"),
        rag_id=rag.rag_id,
        name=f"{slug} 문서",
        slug=slug,
        filename=f"{slug}.csv",
        format="csv",
        records=len(records),
        fields=list(records[0]),
        status=status,
        shipped=shipped,
        changed=changed,
        content_hash=hashlib.sha256(repr((slug, records)).encode()).hexdigest(),
    )
    storage.write_parsed(storage.doc_dir(rag.rag_id, doc.doc_id), records, analyze(records))
    db.add(doc)
    await db.commit()
    return doc


async def add_bot(db, rag, slug, doc_ids, *, status="draft", **kw) -> Bot:
    bot = Bot(
        bot_id=new_id("bot_"),
        user_id=rag.user_id,
        rag_id=rag.rag_id,
        name=f"{slug} 봇",
        slug=slug,
        doc_ids=doc_ids,
        status=status,
        system_prompt="친절하게 안내해 주세요",
        **({"tone": "friendly", "language": "ko"} | kw),
    )
    db.add(bot)
    await db.commit()
    return bot


@dataclass
class FakeWriter:
    commits: list[tuple[str, FileSet]] = field(default_factory=list)
    pulls: list[str] = field(default_factory=list)
    branches: set[str] = field(default_factory=set)
    user_files: dict[str, str] = field(default_factory=lambda: {"app/main.py": "app = FastAPI()\n"})
    fail_commit: bool = False

    async def branch_sha(self, branch):
        return "sha" if branch in self.branches else None

    async def read_text(self, path, ref):
        return self.user_files.get(path)

    async def commit_files(self, branch, base, fs, message):
        if self.fail_commit:
            raise GitHubWriteError("GitHub에 쓰지 못했어요")
        self.branches.add(branch)
        self.commits.append((branch, fs))
        return "tip", [*fs.files, *fs.remove_dirs]

    async def open_pr(self, head, base, title, body):
        self.pulls.append(body)
        n = len(self.pulls)
        return n, f"https://github.com/{REPO}/pull/{n}", True


@dataclass
class FakeDeps:
    writer: FakeWriter = field(default_factory=FakeWriter)
    fills: int = 0
    embeds: int = 0
    fill_error: Exception | None = None

    async def fill(self, name, filename, schema, records):
        self.fills += 1
        if self.fill_error:
            raise self.fill_error
        return default_slots(records, filename)

    async def embed(self, texts):
        self.embeds += 1
        return np.ones((len(texts), 1024), dtype=np.float32)

    async def writer_for(self, full_name):
        return self.writer

    def as_job_deps(self) -> job.JobDeps:
        return job.JobDeps(fill=self.fill, embed=self.embed, writer_for=self.writer_for)


@pytest.fixture
def deps(app) -> FakeDeps:
    fake = FakeDeps()
    app.dependency_overrides[job.get_job_deps] = fake.as_job_deps
    return fake
