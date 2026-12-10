---
name: api-design
description: REST API design guide for new OBot Server endpoints in FastAPI — URL shape, Pydantic request/response models, query parameter binding, the shared error body, auth/CSRF/ownership dependencies, and OpenAPI docs. Use when adding or changing an endpoint.
---

# REST API Design Guide (FastAPI)

The endpoint list and exact request/response shapes live in `docs/spec.md` §7. This skill covers *how* to write them. If §7 already defines the endpoint, match it exactly.

## URL Design

- Resources are plural nouns: `/rags`, `/bots`, `/pull-requests`.
- Nest only for real ownership: `/rags/{rag_id}/documents/{doc_id}`.
- IDs in paths are prefixed strings (`rag_8f2k`, `doc_1`), never database integers.
- Actions that are not CRUD get a sub-resource noun: `/rags/{rag_id}/api-key/rotate`.

## Everything Crosses a Boundary as a Pydantic Model

Routes and services never take a pile of loose arguments. Request bodies, query parameters, and responses are Pydantic v2 models.

```python
class CreateRagReq(BaseModel):
    embedding_mode: Literal["obot", "user"]
    provider: str | None = None
    model: str | None = None

    model_config = ConfigDict(extra="forbid")  # user mode must reject key fields (F-04)


class RagRes(BaseModel):
    rag_id: str
    status: RagStatus
    embedding_mode: Literal["obot", "user"]


@router.post("/rags", status_code=201, response_model=RagRes)
async def create_rag(
    req: CreateRagReq,
    user: User = Depends(current_user),
    _: None = Depends(require_csrf),
    service: RagService = Depends(get_rag_service),
) -> RagRes:
    return await service.create(user, req)  # service takes the same model, not (mode, provider, model)
```

### Query parameters

- Two or more query parameters → one model bound with `Annotated[Model, Query()]`.
- A single scalar that will never grow (`?limit=20`) may stay a plain parameter.
- Path parameters stay plain `str`.
- Validate ranges in the model (`Field(ge=1, le=100)`). Booleans: let Pydantic parse them. Never use `bool(str)`, which turns `"false"` into `True`.

```python
class RepoQuery(BaseModel):
    page: int = Field(1, ge=1)
    q: str | None = None


@router.get("/github/repos")
async def list_repos(query: Annotated[RepoQuery, Query()], user: User = Depends(current_user)): ...
```

## Dependencies Every Route Needs

- `current_user`: session auth → 401 if missing.
- `require_csrf` on POST/PUT/PATCH/DELETE (§4.2). Exempt: `/github/webhook`, `/embed/v1/*`, `/llm/v1/*`.
- Ownership: load the resource by `(id, user_id)` and return **404** when it is missing or someone else's. Never 403 for another user's resource (§4.3).
- `require_admin` for `/admin/*` → 403.

## Errors

Never return error dicts by hand. Raise a domain exception that maps to the shared body (§7.1):

```python
raise ApiError(409, "BRANCH_EXISTS", "같은 이름의 브랜치가 있어요", suggested_branch="obot/sangpum-annae-2")
# → {"error": {"code": "BRANCH_EXISTS", "message": "...", "suggested_branch": "..."}}
```

A global exception handler renders `ApiError` and turns FastAPI's `RequestValidationError` into `400 VALIDATION_ERROR`. Use only the codes listed in §7.1, plus any a feature defines (e.g. `SLUG_CONFLICT`).

## Responses

- Return the response model directly — no `{"data": ...}` envelope. The HTTP status carries the outcome.
- `201` on create, `202` for queued jobs (PR creation), `204` with no body for deletes and logout.
- Timestamps are ISO 8601 UTC.

## OpenAPI

FastAPI generates the docs. Keep them accurate: set `response_model`, `status_code`, a `summary=`, and declare non-default error responses with `responses={409: {"model": ErrorRes}}`. §11 requires the OpenAPI output to match §7.
