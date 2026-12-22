<div align="center">

<!-- 로고 이미지가 준비되면 주석을 해제하세요 -->
<!-- <img src="./docs/assets/logo.png" alt="OBot" width="120" /> -->

<h1>OBot</h1>

<p><b>문서만 올리면, RAG 챗봇이 Pull Request로 도착합니다.</b></p>

<p>
사용자의 서비스에 챗봇을 추가하는 가장 빠른 방법.<br/>
청킹 · 임베딩 · 벡터 DB · 프롬프트 세팅을 OBot이 대신 만들어 사용자의 GitHub 레포에 PR로 올려 드립니다.
</p>

<!-- 실제 도메인으로 교체하세요 -->
<p>
<a href="https://{OBOT_HOST}"><b>Website</b></a> ·
<a href="#quick-start"><b>Quick Start</b></a> ·
<a href="#configuration"><b>Configuration</b></a> ·
<a href="#api-reference"><b>API</b></a> ·
<a href="#faq"><b>FAQ</b></a>
</p>

<p>
<a href="https://github.com/team-Aing/Obot-Server/stargazers"><img src="https://img.shields.io/github/stars/team-Aing/Obot-Server?style=flat&color=yellow" alt="GitHub stars" /></a>
<a href="./LICENSE"><img src="https://img.shields.io/github/license/team-Aing/Obot-Server?style=flat" alt="License" /></a>
<img src="https://img.shields.io/badge/docs-JSON%20%7C%20JSONL%20%7C%20CSV-4B5563?style=flat" alt="Supported docs" />
<img src="https://img.shields.io/badge/embedding-OpenAI%20compatible-2563EB?style=flat" alt="Embedding" />
</p>

<!-- 데모 GIF/스크린샷이 준비되면 주석을 해제하세요 -->
<!-- <img src="./docs/assets/demo.gif" alt="OBot demo" width="800" /> -->

</div>

<br/>

## What is OBot?

**OBot은 사용자의 프로젝트에 RAG 챗봇을 추가해 주는 서비스입니다.**

챗봇 하나를 붙이려면 데이터 가공, 청킹, 임베딩, 벡터 DB, 프롬프트, API 연결까지 매번 같은 과정을 반복해야 했습니다.
OBot은 이 과정을 템플릿 기반으로 자동화해, **문서 업로드부터 PR 생성까지 몇 번의 클릭으로 끝냅니다.**
사용자는 PR을 머지하고 배포하기만 하면 됩니다.

> [!TIP]
> RAG를 몰라도 괜찮습니다. FAQ, 상품 정보, 이용 규정처럼 이미 가지고 있는 문서만 있으면 됩니다.

<br/>

## Why OBot?

| 기존 방식 | OBot |
|---|---|
| 프로젝트마다 RAG 파이프라인을 처음부터 구축 | RAG 세팅 전체를 자동 생성해 **PR 한 번으로 전달** |
| 데이터를 RAG용 형식으로 직접 가공 | **JSON · JSONL · CSV를 그대로 업로드** |
| 시스템 프롬프트를 직접 작성 | **역할만 입력하면 AI가 프롬프트 초안 작성** |
| 문서가 바뀔 때마다 수동 재작업 | **문서 수정 · 삭제 시 변경 PR 자동 생성** |
| 임베딩 모델 선정 · 운영 부담 | **OBot 임베딩 제공**, 키 발급 한 번으로 사용 |
| 외부 서비스에 API 키를 맡기는 불안 | **Claude · GPT · Gemini 키는 OBot을 거치지 않음** |

<br/>

## Features

- **One-click RAG** — 임베딩 선택 → 문서 업로드 → 레포 · 브랜치 선택 → PR 생성. 4단계로 RAG 챗봇 완성
- **Auto PR & Router** — 챗봇 API가 사용자 프로젝트의 라우터에 연결된 상태로 PR 생성
- **Document Sync** — 문서 추가 · 교체 · 삭제를 변경 PR로 레포에 반영
- **Bot Builder** — 역할만 정하면 AI가 다듬은 시스템 프롬프트로 봇 생성, 하나의 RAG 위에 용도별 봇 구성
- **Swappable LLM** — `.env`에 넣은 LLM 키(Claude · GPT · Gemini · OBot LLM)에 따라 자동 선택, 코드 수정 없이 교체
- **Flexible Embedding** — OBot 임베딩 또는 사용자가 쓰던 OpenAI 호환 임베딩 선택
- **Key Management** — OBot 임베딩 키 복사 · 재발급 · 사용량 확인
- **Privacy by Design** — Claude · GPT · Gemini 키로 답변하면 생성은 사용자 서비스 안에서만, 키는 PR에 포함되지 않음

<br/>

## How it works

```mermaid
flowchart LR
    A["문서 업로드<br/>JSON · JSONL · CSV"] --> B["OBot<br/>RAG 세팅 생성"]
    B --> C["Pull Request<br/>사용자 GitHub 레포"]
    C --> D["머지 & 배포"]
    D --> E["챗봇 API 동작<br/>/obot/.../chat"]
```

| 구성 요소 | 역할 |
|---|---|
| **OBot Web** | GitHub · DataGSM 로그인, 문서 업로드, 임베딩 · 레포 선택, 봇 관리 |
| **OBot Server** | RAG 세팅 생성, PR 생성, 임베딩 API 제공 |
| **사용자 서비스** | PR로 추가된 챗봇 API 실행, 설정된 LLM 키로 답변 생성 |

> [!NOTE]
> 챗봇은 **사용자 서비스 안에서** 동작합니다. Claude · GPT · Gemini 키를 쓰면 외부로 나가는 OBot 호출은 임베딩뿐입니다. OBot LLM(`OBOT_LLM_KEY`)을 고르면 답변 생성 요청도 OBot 서버로 갑니다.

<br/>

## Quick Start

### 1. RAG 만들고 PR 받기

[OBot](https://{OBOT_HOST})에 GitHub 또는 DataGSM으로 로그인한 뒤 **RAG 만들기**를 진행합니다.

| Step | 내용 |
|:---:|---|
| 1 | **임베딩 선택** — OBot 임베딩 또는 사용자 임베딩 (OpenAI 호환) |
| 2 | **문서 업로드** — RAG 이름을 정하고 문서를 업로드 (여러 개 한 번에 가능, 파일 1개 = 문서 1개) |
| 3 | **PR 대상 선택** — 레포 · 브랜치 선택, 라우터 자동 연결 여부 설정 |
| 4 | **확인 & PR 생성** — 요약 확인 후 `.env` 값을 복사하고 PR 생성 |

생성된 PR을 확인하고 머지합니다.

### 2. 환경 변수 설정

```env
# OBot 임베딩을 선택한 경우
OBOT_EMBED_KEY=

# 답변 LLM 키는 넷 중 하나만 설정
ANTHROPIC_API_KEY=
OPENAI_API_KEY=
GEMINI_API_KEY=
OBOT_LLM_KEY=
```

자세한 설명은 [Configuration](#configuration)을 참고하세요.

### 3. 배포하고 확인하기

```bash
# 설정 상태 확인
curl https://{YOUR_SERVICE}/obot/health

# 챗봇에 질문하기
curl -X POST https://{YOUR_SERVICE}/obot/rag/faq/chat \
  -H "Content-Type: application/json" \
  -d '{"message": "환불 규정 알려줘"}'
```

<br/>

## Configuration

PR이 추가된 사용자 서비스의 `.env`에 아래 값을 설정합니다.

| 변수 | 필수 | 설명 |
|---|:---:|---|
| `OBOT_EMBED_KEY` | OBot 임베딩 | RAG마다 발급되는 OBot 임베딩 키 (`obk_live_...`). 요약 단계에서 값까지 복사됩니다 |
| `OBOT_EMBED_BASE_URL` | | OBot 임베딩 API 주소. 기본값은 OBot 운영 주소 |
| `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` / `GEMINI_API_KEY` / `OBOT_LLM_KEY` | 넷 중 하나 | 답변 생성 LLM 키. Claude · GPT · Gemini 키는 **OBot 서버로 전송되지 않습니다** |
| `OBOT_LLM_MODEL` | | 사용할 모델명 |
| `EMBED_BASE_URL` | 사용자 임베딩 | OpenAI 호환 임베딩 엔드포인트 (예: `https://api.openai.com/v1`) |
| `EMBED_API_KEY` | 사용자 임베딩 | 사용자 임베딩 키. **OBot 서버로 전송되지 않습니다** |
| `EMBED_MODEL` | 사용자 임베딩 | 임베딩 모델명. 매 실행마다 같은 모델이어야 합니다 |
| `OBOT_CACHE_DIR` | | 사용자 임베딩 캐시 폴더, 기본값 `.obot_cache/` |

> [!TIP]
> 답변 LLM은 설정된 키로 자동 선택됩니다. LLM을 바꾸고 싶다면 키만 바꾸세요. 코드는 그대로입니다.

<br/>

## API Reference

PR을 머지하면 사용자 프로젝트에 아래 엔드포인트가 추가됩니다.

| Method | Endpoint | 설명 |
|:---:|---|---|
| `POST` | `/obot/rag/{doc_slug}/chat` | 문서 하나를 기반으로 채팅 (문서마다 엔드포인트 1개) |
| `POST` | `/obot/bots/{bot_slug}/chat` | 봇 시스템 프롬프트 + 봇에 연결된 문서로 답변 |
| `GET` | `/obot/health` | 키 설정 여부, 사용 중인 LLM, 로드된 문서 · 봇 확인 |

**Request Body** (`/chat` 공통)

| 필드 | 타입 | 필수 | 설명 |
|---|---|:---:|---|
| `message` | `string` | ✅ | 사용자 질문 |
| `history` | `array` | | 이전 대화 (`{"role", "content"}` 목록) |
| `top_k` | `integer` | | 검색할 문서 조각 수 |

```json
{
  "message": "환불 규정 알려줘",
  "history": [{ "role": "user", "content": "..." }],
  "top_k": 5
}
```

<br/>

## Security

OBot은 **사용자의 키를 보관하지 않는 구조**로 설계되었습니다.

- **Claude · GPT · Gemini API 키는 OBot 서버로 전송되지 않습니다.** 이 키로 답변하면 생성은 사용자 서비스 안에서 처리됩니다. (OBot LLM을 고르면 질문이 OBot 서버의 LLM으로 전송됩니다.)
- **PR 코드에는 어떤 키도 포함되지 않습니다.** 모든 키는 `.env`에서만 관리됩니다.
- **사용자 임베딩**을 선택하면 OBot은 임베딩 키 값을 받지 않습니다.
- **OBot 임베딩 키는 재발급 즉시 이전 키가 폐기됩니다.**

<br/>

## Supported

| 항목 | 지원 |
|---|---|
| 문서 형식 | JSON · JSONL · CSV |
| 임베딩 | OBot 임베딩 · OpenAI 호환 임베딩 |
| LLM | `.env` 설정으로 교체 |
| 프로젝트 | FastAPI (지원 확대 예정) |

<br/>

## FAQ

<details>
<summary><b>RAG를 몰라도 사용할 수 있나요?</b></summary>
<br/>
네. 문서를 업로드하고 옵션을 고르면 RAG 세팅은 OBot이 모두 만들어 드립니다.
</details>

<details>
<summary><b>LLM API 키를 OBot에 맡겨야 하나요?</b></summary>
<br/>
아니요. Claude · GPT · Gemini 키는 사용자 서비스의 <code>.env</code>에만 저장되며 OBot 서버로 전송되지 않습니다. 키가 없다면 OBot LLM 키(<code>OBOT_LLM_KEY</code>)를 쓸 수도 있습니다.
</details>

<details>
<summary><b>문서 내용이 바뀌면 어떻게 하나요?</b></summary>
<br/>
OBot의 RAG 관리에서 문서를 추가 · 교체 · 삭제하면 변경 PR이 생성됩니다. 머지하면 반영됩니다.
</details>

<details>
<summary><b>사용하던 임베딩 모델을 그대로 쓸 수 있나요?</b></summary>
<br/>
네. OpenAI 호환 임베딩이라면 RAG 만들기 단계에서 사용자 임베딩을 선택하면 됩니다.
</details>

<details>
<summary><b>FastAPI가 아닌 프로젝트도 지원하나요?</b></summary>
<br/>
현재는 FastAPI 프로젝트를 지원하며, 다른 프레임워크는 순차적으로 지원할 예정입니다.
</details>

<br/>

## Roadmap

- [ ] FastAPI 외 프레임워크 지원
- [ ] OpenAI 호환 `/chat/completions` 제공

<br/>

## Development

OBot Server 개발 환경입니다. 규칙은 [`CLAUDE.md`](./CLAUDE.md), 동작 기준은 [`docs/spec.md`](./docs/spec.md)입니다.

**준비물:** [uv](https://docs.astral.sh/uv/), [GitHub CLI](https://cli.github.com/), `jq` (Claude Code 훅용), Claude Code 플러그인 `/plugin install superpowers@claude-plugins-official`

새 컴퓨터에서는 먼저 Claude Code(또는 Codex)에 **"세팅 확인해줘"** 라고 하거나 `bash scripts/doctor.sh`를 실행하세요. 도구 · 훅 · 에이전트 · 스킬 · uv · GitHub 로그인이 실제로 동작하는지 점검하고, 안 되는 항목은 고치는 명령을 알려줍니다. Claude Code는 세션을 시작할 때마다 이 점검을 자동으로 돌립니다.

```bash
uv sync                    # Python 3.12 + 개발 도구 설치
uv run pytest -q
uv run ruff check . && uv run ruff format --check .
bash scripts/verify.sh     # 푸시 전 검사
bash scripts/doctor.sh     # 환경 점검
```

**작업 흐름 (spec §15):** 기능 하나 = 브랜치 하나 = PR 하나

```
main에서 브랜치 (feat/t1-f05-documents, feat/t2-f02-login …) → 구현 · 테스트 → 커밋
→ main pull → verify → 푸시 → PR (CI 실행) → 코드 리뷰 → 수정 → main pull → 머지
```

<br/>

## Contributing

버그 제보와 기능 제안은 [Issues](https://github.com/team-Aing/Obot-Server/issues)로 남겨 주세요.

<br/>

## License

[LICENSE](./LICENSE) 파일을 참고하세요.

<br/>

<div align="center">
<sub>Built by <a href="https://github.com/lkw-k">lkw-k</a></sub>
</div>
