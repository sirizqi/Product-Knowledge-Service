import asyncio
import logging
from datetime import date, datetime
from threading import Lock
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, HttpUrl, StringConstraints, field_validator

from app.admin import require_admin
from app.agent_policy import SENSITIVE, safe_source_url

router = APIRouter(prefix="/admin/agents/product-knowledge/documents", dependencies=[Depends(require_admin)])
logger = logging.getLogger(__name__)
MODEL_NAME = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
MAX_DOCUMENTS = 80
_embedder = None
_embedder_lock = Lock()
_embedding_slots = asyncio.Semaphore(2)


class DocumentMeta(BaseModel):
    id: UUID
    title: str
    url: HttpUrl
    owner: str
    updated_on: date
    indexed_at: datetime


class DocumentInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=180)]
    url: HttpUrl
    owner: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=180)]
    updated_on: date
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=30000)]

    @field_validator("url")
    @classmethod
    def validate_url(cls, value):
        return safe_source_url(value)

    @field_validator("title", "owner", "text")
    @classmethod
    def validate_text(cls, value):
        if SENSITIVE.search(value):
            raise ValueError("Remove personal data and credentials from knowledge documents")
        return value

    @field_validator("updated_on")
    @classmethod
    def validate_date(cls, value):
        if value > date.today():
            raise ValueError("Knowledge update date cannot be in the future")
        return value


class DocumentInfo(DocumentMeta):
    text: str


def chunk_text(value: str) -> list[str]:
    # Short overlapping chunks fit the model's 128-token context in most languages.
    words = value.split()
    chunks = []
    for start in range(0, len(words), 52):
        chunk = " ".join(words[start:start + 64])
        chunks.extend(chunk[index:index + 500] for index in range(0, len(chunk), 500))
        if start + 64 >= len(words):
            break
    return chunks


def embed(texts: list[str]) -> list[list[float]]:
    global _embedder
    import numpy as np
    from fastembed import TextEmbedding

    with _embedder_lock:
        if _embedder is None:
            _embedder = TextEmbedding(model_name=MODEL_NAME, threads=2)
    vectors = np.asarray(list(_embedder.embed(texts, batch_size=16)), dtype=np.float32)
    return (vectors / np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-12)).tolist()


async def embeddings(texts: list[str]):
    async with _embedding_slots:
        return await asyncio.to_thread(embed, texts)


def rank_chunks(rows, search_vector):
    import numpy as np

    scores = np.asarray([row["embedding"] for row in rows], dtype=np.float32) @ np.asarray(search_vector, dtype=np.float32)
    return [
        {"text": rows[i]["content"], "url": rows[i]["url"], "title": rows[i]["title"],
         "owner": rows[i]["owner"], "updated_on": rows[i]["updated_on"].isoformat()}
        for i in np.argsort(-scores, kind="stable")[:5] if scores[i] >= 0.30
    ]


async def retrieve_knowledge(db, query: str, max_age_days: int | None) -> list[dict]:
    rows = await db.fetch(
        """SELECT c.content, c.embedding, d.url, d.title, d.owner, d.updated_on
           FROM knowledge_chunks c JOIN knowledge_documents d ON d.id = c.document_id
           WHERE $1::int IS NULL OR d.updated_on >= current_date - $1::int
           ORDER BY d.id, c.position""", max_age_days,
    )
    if not rows:
        return []
    try:
        vector, = await embeddings([query.strip()[:1000]])
        return await asyncio.to_thread(rank_chunks, rows, vector)
    except Exception:
        logger.warning("RAG retrieval unavailable")
        return []


@router.get("", response_model=list[DocumentMeta])
async def list_documents(request: Request):
    rows = await request.app.state.db.fetch(
        "SELECT id, title, url, owner, updated_on, indexed_at FROM knowledge_documents ORDER BY indexed_at DESC",
    )
    return [dict(row) for row in rows]


@router.get("/{document_id}", response_model=DocumentInfo)
async def read_document(document_id: UUID, request: Request):
    row = await request.app.state.db.fetchrow("SELECT * FROM knowledge_documents WHERE id = $1", document_id)
    if row is None:
        raise HTTPException(404, "Knowledge document not found")
    return dict(row)


async def index_document(body: DocumentInput, request: Request, document_id: UUID | None):
    db = request.app.state.db
    chunks = chunk_text(body.text)
    try:
        vectors = await embeddings(chunks)
    except Exception as exc:
        logger.warning("Knowledge document could not be indexed")
        raise HTTPException(503, "Local embedding model is unavailable") from exc

    async with db.acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext('knowledge-documents')::bigint)")
        if document_id is None:
            if await conn.fetchval("SELECT count(*) FROM knowledge_documents") >= MAX_DOCUMENTS:
                raise HTTPException(409, "The knowledge document limit has been reached")
            document_id = uuid4()
            sql = """INSERT INTO knowledge_documents (id, title, url, owner, updated_on, text)
                     VALUES ($1, $2, $3, $4, $5, $6) RETURNING *"""
        else:
            sql = """UPDATE knowledge_documents SET title = $2, url = $3, owner = $4,
                     updated_on = $5, text = $6, indexed_at = statement_timestamp()
                     WHERE id = $1 RETURNING *"""
        row = await conn.fetchrow(sql, document_id, body.title, str(body.url), body.owner, body.updated_on, body.text)
        if row is None:
            raise HTTPException(404, "Knowledge document not found")
        await conn.execute("DELETE FROM knowledge_chunks WHERE document_id = $1", document_id)
        await conn.executemany(
            "INSERT INTO knowledge_chunks (document_id, position, content, embedding) VALUES ($1, $2, $3, $4)",
            [(document_id, i, chunk, vector) for i, (chunk, vector) in enumerate(zip(chunks, vectors, strict=True))],
        )
    return dict(row)


@router.post("", response_model=DocumentInfo, status_code=201)
async def add_document(body: DocumentInput, request: Request):
    return await index_document(body, request, None)


@router.put("/{document_id}", response_model=DocumentInfo)
async def replace_document(document_id: UUID, body: DocumentInput, request: Request):
    return await index_document(body, request, document_id)


@router.delete("/{document_id}", status_code=204, response_class=Response)
async def delete_document(document_id: UUID, request: Request):
    removed = await request.app.state.db.fetchval(
        "DELETE FROM knowledge_documents WHERE id = $1 RETURNING true", document_id,
    )
    if not removed:
        raise HTTPException(404, "Knowledge document not found")
