"""Ask endpoint: the answer is produced in the background, so it keeps going and is saved even if you switch chats."""
import asyncio
import json
import logging
from typing import List, Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.auth import RUNNING, add_message, current_user, own_chat, recent_messages
from app.config import get_settings
from app.db import sql
from app.services.rag_service import rag_service

settings = get_settings()
logger = logging.getLogger(__name__)
router = APIRouter()
BG = set()

SYSTEM = ("Answer clearly in Markdown with short paragraphs and lists. "
          "If you do not know what something is, say you do not know. Never invent facts.")


class AskRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=1000)
    use_docs: bool = True
    document_ids: List[str] = Field(default_factory=list)


def owner_filter(user_id: int, document_ids: Optional[List[str]] = None):
    mine = {"user_id": {"$eq": user_id}}
    if document_ids:
        return {"$and": [mine, {"document_id": {"$in": document_ids}}]}
    return mine


def _line(obj) -> str:
    return json.dumps(obj, ensure_ascii=False) + "\n"


async def _work(chat_id, user_id, body, history, query, queue):
    answer, citations = "", []
    try:
        if body.use_docs:
            ids = body.document_ids[:50]
            result = await rag_service.query(
                query=query, session_id=f"chat-{chat_id}",
                filters=owner_filter(user_id, ids),
                top_k=min(3 * len(ids), 8) if ids else 3)
            answer = result.answer
            citations = [{"document_name": c.document_name, "page_number": c.page_number, "chunk_text": c.chunk_text}
                         for c in result.citations]
            RUNNING[chat_id] = answer
            queue.put_nowait(_line({"delta": answer}))
        else:
            payload = {"model": settings.MODEL_NAME, "think": False, "stream": True,
                       "messages": [{"role": "system", "content": SYSTEM}, *history, {"role": "user", "content": query}]}
            async with httpx.AsyncClient(timeout=None) as client:
                async with client.stream("POST", settings.OLLAMA_BASE_URL.rstrip("/") + "/api/chat", json=payload) as r:
                    if r.status_code != 200:
                        raise RuntimeError(f"model server returned HTTP {r.status_code}")
                    async for line in r.aiter_lines():
                        if not line:
                            continue
                        part = json.loads(line)
                        if part.get("error"):
                            raise RuntimeError(part["error"])
                        piece = part.get("message", {}).get("content", "")
                        if piece:
                            answer += piece
                            RUNNING[chat_id] = answer
                            queue.put_nowait(_line({"delta": piece}))
        if answer:
            await asyncio.to_thread(add_message, chat_id, "assistant", answer, citations)
        queue.put_nowait(_line({"done": True, "citations": citations}))
    except Exception as e:
        msg = str(e)[:300]
        logger.error("Ask failed: %s", msg)
        try:
            await asyncio.to_thread(add_message, chat_id, "assistant", "Failed: " + msg)
        except Exception:
            pass
        queue.put_nowait(_line({"error": msg}))
    finally:
        RUNNING.pop(chat_id, None)
        queue.put_nowait(None)


@router.post("/chats/{chat_id}/ask")
async def ask(chat_id: int, body: AskRequest, user=Depends(current_user)):
    chat = await asyncio.to_thread(own_chat, chat_id, user["id"])
    if chat_id in RUNNING:
        raise HTTPException(409, "This chat is still answering")
    RUNNING[chat_id] = ""
    query = body.query.strip()
    try:
        history = await asyncio.to_thread(recent_messages, chat_id, 6)
        await asyncio.to_thread(add_message, chat_id, "user", query)
        if chat["title"] == "New chat":
            await asyncio.to_thread(sql, "UPDATE chats SET title = :t WHERE id = :c", {"t": query[:60], "c": chat_id})
    except Exception:
        RUNNING.pop(chat_id, None)
        raise
    queue: asyncio.Queue = asyncio.Queue()
    task = asyncio.create_task(_work(chat_id, user["id"], body, history, query, queue))
    BG.add(task)
    task.add_done_callback(BG.discard)

    async def stream():
        while True:
            item = await queue.get()
            if item is None:
                break
            yield item

    # text/event-stream is not gzip-buffered by the GZip middleware, so tokens arrive live
    return StreamingResponse(stream(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"})
