"""Builds the answer prompt from retrieved chunks (or SQL rows) and calls the LLM."""

import json

HISTORY_LIMIT = 10


def _ask(llm, system: str, history: list, prompt: str) -> str:
    messages = [*history[-HISTORY_LIMIT:], {"role": "user", "content": prompt}]
    return llm.chat(system, messages)


def _extra_fields(fields: list, record: dict, text: str) -> list:
    """Display fields whose value the chunk text does not already show."""
    return [
        f"{f}: {record[f]}"
        for f in fields
        if record.get(f) not in (None, "") and str(record[f]) not in text
    ]


def answer(llm, system: str, question: str, hits: list, docs: dict, history: list) -> str:
    records = {}
    blocks = []
    for h in hits:
        doc = docs[h.doc_slug]
        if h.doc_slug not in records:
            records[h.doc_slug] = {str(r.get("_id")): r for r in doc.records}
        text = doc.chunks[h.chunk_i]["text"]
        record = records[h.doc_slug].get(h.record_id, {})
        extra = _extra_fields(doc.config.get("display_fields") or [], record, text)
        blocks.append("\n".join([f"[document: {h.doc_slug} | id: {h.record_id}]", text, *extra]))
    context = "\n\n".join(blocks) or "(no records found)"
    return _ask(llm, system, history, f"Context:\n{context}\n\nQuestion: {question}")


def sql_answer(llm, system: str, question: str, sql: str, rows: list, history: list) -> str:
    data = json.dumps(rows, ensure_ascii=False, default=str) if rows else "(no rows)"
    return _ask(llm, system, history, f"Context:\nSQL: {sql}\nRows: {data}\n\nQuestion: {question}")
