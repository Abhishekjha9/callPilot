import asyncio
import re
import sys
from datetime import datetime
from pathlib import PurePath
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import delete, func, literal_column, select, tuple_

from .agents import internal
from .database import now
from .lifecycle import sessions
from .models import Agent, AgentKnowledge, Call, KnowledgeChunk, KnowledgeSource
from .auth import admin_required, dashboard_required, tenant
from .security import check_origin

router = APIRouter(prefix="/api/knowledge", dependencies=[Depends(dashboard_required)])
MAX_UPLOAD = 8 * 1024 * 1024
MAX_TEXT = 300_000
EXTENSIONS = {".txt": "txt", ".md": "md", ".markdown": "md", ".pdf": "pdf"}
STOPWORDS = set("what when how can could does would should tell me about please which their your with have there this that where".split())
pdf_slots = asyncio.Semaphore(2)


def chunks(text):
    words = text.replace("\x00", "").split()
    segments = []
    start = 0
    while start < len(words):
        end = min(start + 175, len(words))
        segments.append(" ".join(words[start:end])[:4000])
        if end == len(words):
            break
        start = end - 24
    return segments


async def pdf_text(data):
    async with pdf_slots:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "backend.app.knowledge_extract", stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            output, error = await asyncio.wait_for(process.communicate(data), timeout=12)
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.wait()
        if process.returncode:
            raise ValueError(error.decode(errors="ignore")[:250] or "Unable to extract text from this PDF.")
        return output.decode()


async def parse_document(data, filename, faq=False):
    kind = "faq" if faq else EXTENSIONS.get(PurePath(filename).suffix.lower())
    if kind is None:
        raise HTTPException(415, "Choose a PDF, TXT, or Markdown file.")
    try:
        content = await pdf_text(data) if kind == "pdf" else data.decode("utf-8-sig")
    except (ValueError, TimeoutError) as exc:
        message = str(exc) if kind == "pdf" and str(exc) else "Document processing failed. Use UTF-8 text or a readable PDF."
        raise HTTPException(422, message) from None
    if len(content) > MAX_TEXT:
        raise HTTPException(422, "A source may contain up to 300,000 extracted characters.")
    if "\x00" in content:
        raise HTTPException(422, "The selected file contains binary content.")
    pieces = chunks(content)
    if not pieces:
        raise HTTPException(422, "No text found. Scanned PDFs require OCR before uploading.")
    return kind, pieces


class SourceResult(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    name: str
    category: str
    enabled: bool
    filename: str
    kind: str
    size_bytes: int
    revision: int
    updated_at: datetime
    status: str = "ready"


class SourceDetail(SourceResult):
    preview: str
    content: str
    agent_ids: list[UUID]


class KnowledgeEntry(BaseModel):
    name: str = Field(min_length=1, max_length=150)
    category: str = Field(default="General", min_length=1, max_length=80)
    content: str = Field(min_length=1, max_length=MAX_TEXT)
    enabled: bool = True

    @field_validator("name", "category")
    @classmethod
    def nonempty_label(cls, value):
        if not value.strip():
            raise ValueError("Enter a nonempty title and category.")
        return value.strip()


@router.post("/entries", status_code=201, dependencies=[Depends(admin_required)])
async def create_entry(request: Request, payload: KnowledgeEntry) -> SourceResult:
    check_origin(request)
    pieces = chunks(payload.content)
    if not pieces:
        raise HTTPException(422, "Enter knowledge content.")
    async with sessions(request).begin() as db:
        source = KnowledgeSource(organization_id=tenant(request), name=payload.name.strip(),
            category=payload.category.strip(), enabled=payload.enabled, body=payload.content,
            filename="entry.md", kind="md", size_bytes=len(payload.content.encode()))
        db.add(source)
        await db.flush()
        db.add_all([KnowledgeChunk(source_id=source.id, revision=source.revision, position=i, content=piece)
                    for i, piece in enumerate(pieces)])
        return SourceResult.model_validate(source)


@router.put("/{source_id}/entry", dependencies=[Depends(admin_required)])
async def update_entry(request: Request, source_id: UUID, payload: KnowledgeEntry) -> SourceResult:
    check_origin(request)
    pieces = chunks(payload.content)
    if not pieces:
        raise HTTPException(422, "Enter knowledge content.")
    async with sessions(request).begin() as db:
        source = await own_source(db, source_id, tenant(request), lock={})
        source.revision += 1
        source.name, source.category, source.enabled = payload.name.strip(), payload.category.strip(), payload.enabled
        source.body, source.kind, source.filename = payload.content, "md", "entry.md"
        source.size_bytes, source.updated_at = len(payload.content.encode()), now()
        await db.flush()
        db.add_all([KnowledgeChunk(source_id=source.id, revision=source.revision, position=i, content=piece)
                    for i, piece in enumerate(pieces)])
        return SourceResult.model_validate(source)


async def own_source(db, source_id, organization_id, lock=None):
    query = select(KnowledgeSource).where(KnowledgeSource.id == source_id, KnowledgeSource.organization_id == organization_id)
    source = await db.scalar(query.with_for_update(**lock) if lock is not None else query)
    if not source:
        raise HTTPException(404, "Knowledge source not found.")
    return source


async def source_upload(request, name, filename, faq, source_id=None):
    check_origin(request)
    organization_id = tenant(request)
    if not name.strip():
        raise HTTPException(422, "Enter a source name.")
    filename = PurePath(filename.replace("\\", "/")).name
    if not filename or any(ord(char) < 32 for char in filename):
        raise HTTPException(422, "Invalid file name.")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > MAX_UPLOAD:
            raise HTTPException(413, "Knowledge documents are limited to 8 MiB.")
        data.extend(chunk)
    kind, pieces = await parse_document(bytes(data), filename, faq)
    async with sessions(request).begin() as db:
        if source_id:
            source = await own_source(db, source_id, organization_id, lock={})
            source.revision += 1
            source.name, source.filename, source.kind, source.size_bytes = name.strip(), filename, kind, len(data)
            source.updated_at = now()
            source.body = data.decode("utf-8-sig") if kind != "pdf" else "\n\n".join(pieces)
        else:
            source = KnowledgeSource(organization_id=organization_id, name=name.strip(), filename=filename, kind=kind,
                                     size_bytes=len(data), body=data.decode("utf-8-sig") if kind != "pdf" else "\n\n".join(pieces))
            db.add(source)
        await db.flush()
        db.add_all([KnowledgeChunk(source_id=source.id, revision=source.revision, position=index, content=content)
                    for index, content in enumerate(pieces)])
        return SourceResult.model_validate(source)


@router.get("")
async def list_sources(request: Request, q: str = Query("", max_length=200)) -> list[SourceResult]:
    """List sources; ``q`` matches the title, category or the current revision's full text (PostgreSQL FTS)."""
    query = select(KnowledgeSource).where(KnowledgeSource.organization_id == tenant(request))
    text = q.strip()
    if text:
        terms = func.websearch_to_tsquery(literal_column("'english'::regconfig"), text)
        matching = select(KnowledgeChunk.source_id).where(
            KnowledgeChunk.source_id == KnowledgeSource.id, KnowledgeChunk.revision == KnowledgeSource.revision,
            KnowledgeChunk.search_vector.op("@@")(terms))
        pattern = "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        query = query.where(KnowledgeSource.name.ilike(pattern) | KnowledgeSource.category.ilike(pattern)
                            | matching.exists())
    async with sessions(request)() as db:
        return [SourceResult.model_validate(row) for row in await db.scalars(
            query.order_by(KnowledgeSource.updated_at.desc(), KnowledgeSource.id))]


@router.post("", status_code=201, dependencies=[Depends(admin_required)])
async def upload(request: Request, name: str = Query(max_length=150), filename: str = Query(max_length=180),
                 faq: bool = False) -> SourceResult:
    return await source_upload(request, name, filename, faq)


@router.put("/{source_id}", dependencies=[Depends(admin_required)])
async def replace(request: Request, source_id: UUID, name: str = Query(max_length=150),
                  filename: str = Query(max_length=180), faq: bool = False) -> SourceResult:
    return await source_upload(request, name, filename, faq, source_id)


@router.get("/{source_id}")
async def detail(request: Request, source_id: UUID) -> SourceDetail:
    async with sessions(request)() as db:
        source = await own_source(db, source_id, tenant(request))
        preview = list(await db.scalars(select(KnowledgeChunk.content).where(
            KnowledgeChunk.source_id == source_id, KnowledgeChunk.revision == source.revision
        ).order_by(KnowledgeChunk.position).limit(3)))
        assigned = list(await db.scalars(select(AgentKnowledge.agent_id).where(AgentKnowledge.source_id == source_id)))
        return SourceDetail(**SourceResult.model_validate(source).model_dump(), preview="\n\n".join(preview)[:3500],
                            content=source.body,
                            agent_ids=assigned)


class Assignment(BaseModel):
    agent_ids: list[UUID] = Field(max_length=100)


@router.put("/{source_id}/agents", dependencies=[Depends(admin_required)])
async def assign(request: Request, source_id: UUID, payload: Assignment):
    check_origin(request)
    organization_id = tenant(request)
    async with sessions(request).begin() as db:
        await own_source(db, source_id, organization_id, lock={"key_share": True})
        assigned = set(await db.scalars(select(AgentKnowledge.agent_id).where(AgentKnowledge.source_id == source_id)))
        requested = set(payload.agent_ids)
        agents = {agent.id: agent for agent in await db.scalars(
            select(Agent).where(Agent.id.in_(assigned | requested), Agent.organization_id == organization_id)
            .order_by(Agent.id).with_for_update()
        )}
        if any(agent_id not in agents or agents[agent_id].archived_at for agent_id in requested):
            raise HTTPException(422, "Select agents that are not archived.")
        removal = {agent_id for agent_id in assigned - requested if not agents[agent_id].archived_at}
        addition = requested - assigned
        if addition:
            counts = dict((await db.execute(select(AgentKnowledge.agent_id, func.count()).where(
                AgentKnowledge.agent_id.in_(addition)
            ).group_by(AgentKnowledge.agent_id))).all())
            if any(count >= 50 for count in counts.values()):
                raise HTTPException(422, "An agent may have up to 50 knowledge sources.")
        await db.execute(delete(AgentKnowledge).where(
            AgentKnowledge.source_id == source_id, AgentKnowledge.agent_id.in_(removal)
        ))
        db.add_all([AgentKnowledge(organization_id=organization_id, source_id=source_id, agent_id=agent_id)
                    for agent_id in addition])
        for agent_id in addition | removal:
            agents[agent_id].updated_at = now()
    return {"agent_ids": sorted((assigned - removal) | addition)}


@router.delete("/{source_id}", dependencies=[Depends(admin_required)])
async def remove(request: Request, source_id: UUID):
    check_origin(request)
    async with sessions(request).begin() as db:
        await db.delete(await own_source(db, source_id, tenant(request), lock={}))
    return {"status": "deleted"}


class Lookup(BaseModel):
    query: str = Field(min_length=1, max_length=1000)


async def search(db, organization_id, revisions: dict, query: str):
    words = list(dict.fromkeys(re.findall(r"[a-z0-9]{3,40}", query.lower())))
    terms = [word for word in words if word not in STOPWORDS][:16]
    if not terms or not revisions:
        return []
    pairs = [(UUID(key), revision) for key, revision in revisions.items()]
    query = func.websearch_to_tsquery(literal_column("'english'::regconfig"), " OR ".join(terms))
    result = await db.execute(select(KnowledgeSource.name, KnowledgeChunk.content).join(
        KnowledgeSource, KnowledgeSource.id == KnowledgeChunk.source_id
    ).where(
        tuple_(KnowledgeChunk.source_id, KnowledgeChunk.revision).in_(pairs),
        KnowledgeSource.organization_id == organization_id, KnowledgeSource.enabled.is_(True),
        KnowledgeChunk.search_vector.op("@@")(query),
    ).order_by(func.ts_rank_cd(KnowledgeChunk.search_vector, query).desc(), KnowledgeChunk.id).limit(3))
    return [{"source": name, "text": content[:1400]} for name, content in result]


@internal.post("/{room}/knowledge")
async def retrieve(request: Request, room: str, payload: Lookup):
    async with sessions(request)() as db:
        call = await db.scalar(select(Call).where(Call.livekit_room_name == room))
        if not call or call.ended_at:
            raise HTTPException(404, "Active call not found.")
        return await search(db, call.organization_id, (call.agent_snapshot or {}).get("knowledge", {}), payload.query)
