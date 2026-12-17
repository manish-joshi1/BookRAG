import os, sys, json, py_compile

def swap(path, old, new, marker):
    s = open(path).read()
    if marker in s:
        return
    if s.count(old) != 1:
        sys.exit("PATCH FAILED in " + path + ": " + old[:60])
    open(path, "w").write(s.replace(old, new))

root = os.getcwd()
if not os.path.isfile(os.path.join(root, "app", "chat_routes.py")):
    sys.exit("Run this inside the BookRAG folder, after add_login.py.")
CHAT = r'''"""Ask endpoint: the answer is produced in the background, so it keeps going and is saved even if you switch chats."""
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
'''
open(os.path.join(root, "app/chat_routes.py"), "w").write(CHAT)
a = os.path.join(root, "app/auth.py")
swap(a, "router = APIRouter()\n", "router = APIRouter()\nRUNNING: dict = {}  # chat_id -> partial answer while the model is working\n", "RUNNING: dict")
swap(a, '    return [{"id": r[0], "title": r[1]} for r in rows]', '    return [{"id": r[0], "title": r[1], "busy": r[0] in RUNNING} for r in rows]', '"busy"')
swap(a, '    return [{"role": r[0], "content": r[1], "citations": r[2] or []} for r in rows]',
     '    return {"messages": [{"role": r[0], "content": r[1], "citations": r[2] or []} for r in rows],\n            "pending": chat_id in RUNNING, "partial": RUNNING.get(chat_id, "")}', '"pending"')
for rel in ("app/auth.py", "app/chat_routes.py"):
    py_compile.compile(os.path.join(root, rel), doraise=True)

# ---- UI: edit the v6 file and write v7 ----
EDITS = [('let me = null, chatId = null;\n', 'let me = null, chatId = null, currentAbort = null, pollTimer = null;\n'), ('  timers.forEach(clearInterval); timers = [];\n', '  timers.forEach(clearInterval); timers = [];\n  if (currentAbort) currentAbort.abort();\n  clearInterval(pollTimer);\n'), ('  timers.push(setInterval(refreshDocs, 10000));\n', '  timers.push(setInterval(refreshDocs, 10000));\n  timers.push(setInterval(refreshChats, 5000));\n'), ('function newChatView() {\n  chatId = null;\n', "function leaveView() {\n  if (currentAbort) currentAbort.abort();\n  currentAbort = null;\n  clearInterval(pollTimer);\n  $('send').disabled = false;\n}\nfunction newChatView() {\n  leaveView();\n  chatId = null;\n"), ("      li.append(el('span', c.title));\n", "      li.append(el('span', c.title + (c.busy ? ' …' : '')));\n"), ("    if (chatId === null) chatId = (await api('/chats', { method: 'POST' })).id;\n    const res = await fetch('/api/chats/' + chatId + '/ask', Object.assign(json({\n      query, use_docs: $('usedocs').checked, document_ids: [...picked]\n    }), { headers:", "    if (chatId === null) chatId = (await api('/chats', { method: 'POST' })).id;\n    currentAbort = new AbortController();\n    const res = await fetch('/api/chats/' + chatId + '/ask', Object.assign(json({\n      query, use_docs: $('usedocs').checked, document_ids: [...picked]\n    }), { signal: currentAbort.signal, headers:"), ("    if (!res.ok) throw new Error('HTTP ' + res.status);\n    const reader = res.body.getReader(), decoder", "    if (res.status === 409) throw new Error('This chat is still answering - wait a moment.');\n    if (!res.ok) throw new Error('HTTP ' + res.status);\n    const reader = res.body.getReader(), decoder"), ("  } catch (err) {\n    clearInterval(timer);\n    reply.textContent = 'Failed: ' + err.message;", "  } catch (err) {\n    clearInterval(timer);\n    if (err.name === 'AbortError') return;\n    reply.textContent = 'Failed: ' + err.message;")]
OPEN = "async function openChat(id) {\n  leaveView();\n  try {\n    const data = await api('/chats/' + id + '/messages');\n    chatId = id;\n    paint(data.messages);\n    if (data.pending) watch(id, data.partial);\n    refreshChats();\n  } catch (e) { $('status').textContent = e.message; }\n}\nfunction paint(msgs) {\n  $('chat').replaceChildren(...msgs.map(m => {\n    if (m.role === 'user') return el('div', m.content, 'msg you');\n    const box = el('div', '', 'msg bot');\n    box.append(markdown(m.content));\n    sources(box, m.citations);\n    return box;\n  }));\n  $('chat').scrollTop = $('chat').scrollHeight;\n}\nfunction watch(id, partial) {\n  $('send').disabled = true;\n  const live = add(el('div', '', 'msg bot'));\n  const show = text => { live.replaceChildren(text ? markdown(text) : el('span', 'Still working on this answer…')); $('chat').scrollTop = $('chat').scrollHeight; };\n  show(partial);\n  pollTimer = setInterval(async () => {\n    try {\n      const d = await api('/chats/' + id + '/messages');\n      if (chatId !== id) { clearInterval(pollTimer); return; }\n      if (d.pending) show(d.partial);\n      else { clearInterval(pollTimer); $('send').disabled = false; paint(d.messages); refreshChats(); }\n    } catch {}\n  }, 2000);\n}\n"
src = os.path.expanduser("~/Downloads/bookrag-ui-v6.yaml")
out = os.path.expanduser("~/Downloads/bookrag-ui-v7.yaml")
cm = json.load(open(src))
ui = cm["data"]["index.html"]
if "function watch(" not in ui:
    for old, new in EDITS:
        if ui.count(old) != 1:
            sys.exit("UI PATCH FAILED: " + old[:60])
        ui = ui.replace(old, new)
    i = ui.index("async function openChat(id) {")
    j = ui.index("\n$('ask').onsubmit")
    ui = ui[:i] + OPEN + ui[j:]
cm["data"]["index.html"] = ui
json.dump(cm, open(out, "w"), ensure_ascii=False)
print("OK - code patched, UI file written to", out)
