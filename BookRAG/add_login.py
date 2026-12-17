import os, sys, json, py_compile
import os, sys

def swap(path, old, new, count=1, marker=None):
    s = open(path).read()
    if marker and marker in s:
        return
    if old not in s:
        sys.exit(f"PATCH FAILED in {path}: text not found:\n{old}")
    if count and s.count(old) != count:
        sys.exit(f"PATCH FAILED in {path}: expected {count} match(es), found {s.count(old)}:\n{old}")
    open(path, "w").write(s.replace(old, new))

def patch_repo(root):
    j = lambda *p: os.path.join(root, *p)
    swap(j("app/config.py"), "    RATE_LIMIT_PER_MINUTE: int = 60\n",
         "    RATE_LIMIT_PER_MINUTE: int = 60\n    ADMIN_USERNAME: Optional[str] = None\n    ADMIN_PASSWORD: Optional[str] = None\n    JWT_SECRET: Optional[str] = None\n    TOKEN_HOURS: int = 72\n",
         marker="ADMIN_USERNAME")
    m = j("app/main.py")
    swap(m, "from app.services.cache_service import cache_service\n",
         "from app.services.cache_service import cache_service\nfrom app.auth import router as auth_router, init_auth, current_user\nfrom app.chat_routes import router as chat_router, owner_filter\n",
         marker="init_auth")
    swap(m, "        await rag_service.initialize(document_service.vector_store)\n",
         "        await rag_service.initialize(document_service.vector_store)\n        await init_auth()\n", marker="await init_auth()")
    swap(m, "app.add_middleware(GZipMiddleware, minimum_size=1000)\n",
         "app.add_middleware(GZipMiddleware, minimum_size=1000)\napp.include_router(auth_router)\napp.include_router(chat_router)\n",
         marker="include_router(auth_router)")
    s = open(m).read()
    if 'metadata_dict["user_id"]' not in s:
        s = s.replace("api_key: str = Depends(verify_api_key)", "user: dict = Depends(current_user)")
        s = s.replace("            filters=request.filters,\n",
                      "            filters=owner_filter(user[\"id\"], ((request.filters or {}).get(\"document_id\") or {}).get(\"$in\")),\n")
        s = s.replace("        # Upload document\n", "        metadata_dict[\"user_id\"] = user[\"id\"]\n\n        # Upload document\n")
        s = s.replace("await document_service.list_documents()", "await document_service.list_documents(user[\"id\"])")
        s = s.replace("await document_service.delete_document(document_id)", "await document_service.delete_document(document_id, user[\"id\"])")
        open(m, "w").write(s)
    for need in ("owner_filter(user[", "metadata_dict[\"user_id\"]", "list_documents(user[", "delete_document(document_id, user["):
        if need not in s:
            sys.exit("PATCH FAILED in main.py: " + need)
    d = j("app/services/document_service.py")
    swap(d, "    async def list_documents(self):\n", "    async def list_documents(self, user_id):\n", marker="list_documents(self, user_id)")
    swap(d, "\"FROM langchain_pg_embedding GROUP BY 1, 2 ORDER BY 2\")",
         "\"FROM langchain_pg_embedding WHERE cmetadata->>'user_id' = :uid GROUP BY 1, 2 ORDER BY 2\", {\"uid\": str(user_id)})",
         marker="WHERE cmetadata->>'user_id' = :uid")
    swap(d, "    async def delete_document(self, document_id):\n", "    async def delete_document(self, document_id, user_id):\n", marker="delete_document(self, document_id, user_id)")
    swap(d, "WHERE cmetadata->>'document_id' = :id\",\n            {\"id\": document_id})",
         "WHERE cmetadata->>'document_id' = :id AND cmetadata->>'user_id' = :uid\",\n            {\"id\": document_id, \"uid\": str(user_id)})",
         marker="AND cmetadata->>'user_id' = :uid")
    swap(d, "        files = glob.glob(f\"/tmp/{document_id}_*\")\n", "        files = glob.glob(f\"/tmp/{document_id}_*\") if deleted else []\n", marker="if deleted else []")

F = {}
F['app/db.py'] = r'''from sqlalchemy import create_engine, text
from app.config import get_settings

settings = get_settings()
_engine = None


def engine():
    global _engine
    if _engine is None:
        _engine = create_engine(settings.database_url, pool_pre_ping=True, pool_size=5)
    return _engine


def sql(query, params=None):
    with engine().begin() as conn:
        r = conn.execute(text(query), params or {})
        return r.fetchall() if r.returns_rows else r.rowcount
'''
F['app/auth.py'] = r'''"""Login, users, per-user chats. Plain SQL on the same Postgres."""
import asyncio
import hashlib
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import bcrypt
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError, jwt
from pydantic import BaseModel, Field

from app.config import get_settings
from app.db import sql

settings = get_settings()
logger = logging.getLogger(__name__)
router = APIRouter()
bearer = HTTPBearer(auto_error=False)

SECRET = settings.JWT_SECRET or hashlib.sha256(("bookrag-jwt:" + settings.POSTGRES_PASSWORD).encode()).hexdigest()


# ---------- schema + first admin ----------
SCHEMA = [
    """CREATE TABLE IF NOT EXISTS users (
        id SERIAL PRIMARY KEY,
        username TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        is_admin BOOLEAN NOT NULL DEFAULT FALSE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now())""",
    """CREATE TABLE IF NOT EXISTS chats (
        id SERIAL PRIMARY KEY,
        user_id INT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        title TEXT NOT NULL DEFAULT 'New chat',
        created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT now())""",
    """CREATE TABLE IF NOT EXISTS messages (
        id SERIAL PRIMARY KEY,
        chat_id INT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
        role TEXT NOT NULL,
        content TEXT NOT NULL,
        citations JSONB,
        created_at TIMESTAMPTZ NOT NULL DEFAULT now())""",
    "CREATE INDEX IF NOT EXISTS messages_chat_idx ON messages(chat_id, id)",
    "CREATE INDEX IF NOT EXISTS chats_user_idx ON chats(user_id, updated_at DESC)",
]


def hash_password(p: str) -> str:
    return bcrypt.hashpw(p.encode()[:72], bcrypt.gensalt()).decode()


def check_password(p: str, h: str) -> bool:
    try:
        return bcrypt.checkpw(p.encode()[:72], h.encode())
    except ValueError:
        return False


def _init_sync():
    for stmt in SCHEMA:
        sql(stmt)
    if sql("SELECT count(*) FROM users")[0][0] == 0:
        if settings.ADMIN_USERNAME and settings.ADMIN_PASSWORD:
            sql("INSERT INTO users (username, password_hash, is_admin) VALUES (:u, :p, TRUE)",
                {"u": settings.ADMIN_USERNAME.strip().lower(), "p": hash_password(settings.ADMIN_PASSWORD)})
            logger.info("Created first admin user '%s'", settings.ADMIN_USERNAME)
        else:
            logger.warning("No users exist and ADMIN_USERNAME / ADMIN_PASSWORD are not set - nobody can log in")
    # documents uploaded before login existed belong to the first admin
    try:
        admin = sql("SELECT id FROM users WHERE is_admin ORDER BY id LIMIT 1")
        if admin:
            n = sql("UPDATE langchain_pg_embedding SET cmetadata = cmetadata || jsonb_build_object('user_id', CAST(:u AS int)) "
                    "WHERE NOT (cmetadata ? 'user_id')", {"u": admin[0][0]})
            if n:
                logger.info("Assigned %s old chunks to admin", n)
    except Exception as e:
        logger.warning("Old-document assignment skipped: %s", str(e)[:200])


async def init_auth():
    await asyncio.to_thread(_init_sync)


# ---------- tokens ----------
def make_token(user) -> str:
    exp = datetime.now(timezone.utc) + timedelta(hours=settings.TOKEN_HOURS)
    return jwt.encode({"sub": str(user["id"]), "exp": exp}, SECRET, algorithm="HS256")


def _user_by_id(uid: int):
    rows = sql("SELECT id, username, is_admin FROM users WHERE id = :i", {"i": uid})
    return {"id": rows[0][0], "username": rows[0][1], "is_admin": rows[0][2]} if rows else None


async def current_user(creds: Optional[HTTPAuthorizationCredentials] = Depends(bearer)):
    if not creds:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not logged in")
    try:
        uid = int(jwt.decode(creds.credentials, SECRET, algorithms=["HS256"])["sub"])
    except (JWTError, KeyError, ValueError):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Session expired, log in again")
    user = await asyncio.to_thread(_user_by_id, uid)
    if not user:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "User no longer exists")
    return user


async def admin_user(user=Depends(current_user)):
    if not user["is_admin"]:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Admin only")
    return user


# ---------- login ----------
_fails: dict = {}


def _throttle_check(key: str):
    now = time.time()
    recent = [t for t in _fails.get(key, []) if now - t < 300]
    _fails[key] = recent
    if len(recent) >= 5:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many failed logins. Wait 5 minutes.")


class LoginRequest(BaseModel):
    username: str = Field(..., max_length=100)
    password: str = Field(..., max_length=200)


class NewUser(BaseModel):
    username: str = Field(..., min_length=2, max_length=50, pattern=r"^[A-Za-z0-9._-]+$")
    password: str = Field(..., min_length=8, max_length=200)
    is_admin: bool = False


class PasswordChange(BaseModel):
    old_password: str
    new_password: str = Field(..., min_length=8, max_length=200)


@router.post("/auth/login")
async def login(body: LoginRequest, request: Request):
    username = body.username.strip().lower()
    key = username + "|" + (request.client.host if request.client else "")
    _throttle_check(key)
    rows = await asyncio.to_thread(sql, "SELECT id, username, is_admin, password_hash FROM users WHERE username = :u", {"u": username})
    if not rows or not await asyncio.to_thread(check_password, body.password, rows[0][3]):
        _fails.setdefault(key, []).append(time.time())
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Wrong username or password")
    _fails.pop(key, None)
    user = {"id": rows[0][0], "username": rows[0][1], "is_admin": rows[0][2]}
    return {"token": make_token(user), "user": user}


@router.get("/auth/me")
async def me(user=Depends(current_user)):
    return user


@router.post("/auth/password")
async def change_password(body: PasswordChange, user=Depends(current_user)):
    h = (await asyncio.to_thread(sql, "SELECT password_hash FROM users WHERE id = :i", {"i": user["id"]}))[0][0]
    if not await asyncio.to_thread(check_password, body.old_password, h):
        raise HTTPException(400, "Old password is wrong")
    await asyncio.to_thread(sql, "UPDATE users SET password_hash = :h WHERE id = :i",
                            {"h": await asyncio.to_thread(hash_password, body.new_password), "i": user["id"]})
    return {"ok": True}


# ---------- admin: users ----------
@router.get("/admin/users")
async def list_users(admin=Depends(admin_user)):
    rows = await asyncio.to_thread(sql, "SELECT id, username, is_admin FROM users ORDER BY id")
    return [{"id": r[0], "username": r[1], "is_admin": r[2]} for r in rows]


@router.post("/admin/users")
async def create_user(body: NewUser, admin=Depends(admin_user)):
    name = body.username.lower()
    if await asyncio.to_thread(sql, "SELECT 1 FROM users WHERE username = :u", {"u": name}):
        raise HTTPException(409, "Username already exists")
    h = await asyncio.to_thread(hash_password, body.password)
    await asyncio.to_thread(sql, "INSERT INTO users (username, password_hash, is_admin) VALUES (:u, :h, :a)",
                            {"u": name, "h": h, "a": body.is_admin})
    return {"ok": True, "username": name}


@router.delete("/admin/users/{user_id}")
async def delete_user(user_id: int, admin=Depends(admin_user)):
    if user_id == admin["id"]:
        raise HTTPException(400, "You cannot delete yourself")
    # delete the user's documents too, then the user (chats cascade)
    await asyncio.to_thread(sql, "DELETE FROM langchain_pg_embedding WHERE cmetadata->>'user_id' = :u", {"u": str(user_id)})
    n = await asyncio.to_thread(sql, "DELETE FROM users WHERE id = :i", {"i": user_id})
    if not n:
        raise HTTPException(404, "User not found")
    return {"ok": True}


# ---------- chats ----------
def own_chat(chat_id: int, user_id: int):
    rows = sql("SELECT id, title FROM chats WHERE id = :c AND user_id = :u", {"c": chat_id, "u": user_id})
    if not rows:
        raise HTTPException(404, "Chat not found")
    return {"id": rows[0][0], "title": rows[0][1]}


def add_message(chat_id: int, role: str, content: str, citations=None):
    sql("INSERT INTO messages (chat_id, role, content, citations) VALUES (:c, :r, :t, CAST(:x AS jsonb))",
        {"c": chat_id, "r": role, "t": content, "x": json.dumps(citations) if citations else None})
    sql("UPDATE chats SET updated_at = now() WHERE id = :c", {"c": chat_id})


def recent_messages(chat_id: int, limit: int = 8):
    rows = sql("SELECT role, content FROM (SELECT id, role, content FROM messages WHERE chat_id = :c ORDER BY id DESC LIMIT :n) t ORDER BY id",
               {"c": chat_id, "n": limit})
    return [{"role": r[0], "content": r[1]} for r in rows]


@router.get("/chats")
async def list_chats(user=Depends(current_user)):
    rows = await asyncio.to_thread(sql, "SELECT id, title FROM chats WHERE user_id = :u ORDER BY updated_at DESC LIMIT 200", {"u": user["id"]})
    return [{"id": r[0], "title": r[1]} for r in rows]


@router.post("/chats")
async def new_chat(user=Depends(current_user)):
    rows = await asyncio.to_thread(sql, "INSERT INTO chats (user_id) VALUES (:u) RETURNING id", {"u": user["id"]})
    return {"id": rows[0][0], "title": "New chat"}


@router.get("/chats/{chat_id}/messages")
async def chat_messages(chat_id: int, user=Depends(current_user)):
    await asyncio.to_thread(own_chat, chat_id, user["id"])
    rows = await asyncio.to_thread(sql, "SELECT role, content, citations FROM messages WHERE chat_id = :c ORDER BY id", {"c": chat_id})
    return [{"role": r[0], "content": r[1], "citations": r[2] or []} for r in rows]


@router.delete("/chats/{chat_id}")
async def delete_chat(chat_id: int, user=Depends(current_user)):
    await asyncio.to_thread(own_chat, chat_id, user["id"])
    await asyncio.to_thread(sql, "DELETE FROM chats WHERE id = :c", {"c": chat_id})
    return {"ok": True}
'''
F['app/chat_routes.py'] = r'''"""Ask endpoint: saves the question and answer, streams the reply."""
import asyncio
import json
import logging
import time
from typing import List, Optional

import httpx
from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.auth import add_message, current_user, own_chat, recent_messages
from app.config import get_settings
from app.db import sql
from app.services.rag_service import rag_service

settings = get_settings()
logger = logging.getLogger(__name__)
router = APIRouter()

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


@router.post("/chats/{chat_id}/ask")
async def ask(chat_id: int, body: AskRequest, user=Depends(current_user)):
    chat = await asyncio.to_thread(own_chat, chat_id, user["id"])
    query = body.query.strip()
    history = await asyncio.to_thread(recent_messages, chat_id, 6)
    await asyncio.to_thread(add_message, chat_id, "user", query)
    if chat["title"] == "New chat":
        await asyncio.to_thread(sql, "UPDATE chats SET title = :t WHERE id = :c", {"t": query[:60], "c": chat_id})

    async def stream():
        answer, citations = "", []
        try:
            if body.use_docs:
                ids = body.document_ids[:50]
                result = await rag_service.query(
                    query=query, session_id=f"chat-{chat_id}",
                    filters=owner_filter(user["id"], ids),
                    top_k=min(3 * len(ids), 8) if ids else 3)
                answer = result.answer
                citations = [{"document_name": c.document_name, "page_number": c.page_number, "chunk_text": c.chunk_text}
                             for c in result.citations]
                yield _line({"delta": answer})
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
                                yield _line({"delta": piece})
            if answer:
                await asyncio.to_thread(add_message, chat_id, "assistant", answer, citations)
            yield _line({"done": True, "citations": citations})
        except Exception as e:
            logger.error("Ask failed: %s", str(e)[:300])
            yield _line({"error": str(e)[:300]})

    # text/event-stream is not gzip-buffered by the GZip middleware, so tokens arrive live
    return StreamingResponse(stream(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no", "Cache-Control": "no-cache"})
'''
F['index.html'] = r'''<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>BookRAG</title>
<style>
  *{box-sizing:border-box}
  [hidden]{display:none!important}
  body{margin:0;font:15px/1.55 system-ui,sans-serif;background:#f5f6f8;color:#1c2330}
  #app{display:grid;grid-template-columns:300px 1fr;height:100vh}
  aside{background:#fff;border-right:1px solid #e3e6ec;padding:18px;overflow:auto}
  h1{font-size:19px;margin:0}
  h2{font-size:12px;text-transform:uppercase;color:#6b7385;margin:22px 0 8px}
  .row{display:flex;gap:8px;align-items:center;justify-content:space-between}
  .small{font-size:13px;color:#6b7385}
  #drop{display:block;border:2px dashed #b9c0cf;border-radius:10px;padding:20px 12px;text-align:center;cursor:pointer;color:#4a5266;margin-top:14px}
  #drop.over{border-color:#3b5bdb;background:#eef2ff}
  #status{font-size:13px;color:#6b7385;margin-top:8px;overflow-wrap:anywhere}
  ul.items{padding:0;margin:0;list-style:none;font-size:13px}
  ul.items li{padding:6px 0;border-bottom:1px solid #eef0f4;overflow-wrap:anywhere}
  ul.chats li{cursor:pointer;display:flex;justify-content:space-between;gap:6px;padding:7px 8px;border-radius:8px;border-bottom:0}
  ul.chats li:hover{background:#f1f3f8}
  ul.chats li.on{background:#e6ebff}
  main{display:flex;flex-direction:column;min-width:0;min-height:0}
  #chat{flex:1;overflow:auto;padding:24px max(24px,calc(50% - 380px))}
  .msg{padding:12px 16px;border-radius:12px;margin-bottom:14px;white-space:pre-wrap;overflow-wrap:anywhere}
  .you{background:#3b5bdb;color:#fff;margin-left:20%}
  .bot{background:#fff;border:1px solid #e3e6ec;margin-right:8%}
  .error{color:#b42318}
  details{margin-top:10px;font-size:13px;color:#4a5266}
  details p{margin:8px 0;padding-left:10px;border-left:3px solid #dfe3ec;white-space:pre-wrap}
  form#ask{display:flex;gap:10px;padding:16px max(24px,calc(50% - 380px));background:#fff;border-top:1px solid #e3e6ec}
  input[type=text],input[type=password]{flex:1;min-width:0;padding:11px 13px;border:1px solid #cfd4df;border-radius:10px;font:inherit}
  button{padding:0 18px;min-height:34px;border:0;border-radius:10px;background:#3b5bdb;color:#fff;font:inherit;cursor:pointer}
  button.ghost{background:#eef0f4;color:#1c2330}
  button.x{padding:0 8px;min-height:24px;background:transparent;color:#8a92a6}
  button:disabled{opacity:.5;cursor:default}
  #login{max-width:340px;margin:12vh auto;background:#fff;border:1px solid #e3e6ec;border-radius:14px;padding:28px}
  #login form{display:flex;flex-direction:column;gap:10px;margin-top:16px}
  #login button{padding:11px}
  #adduser{display:flex;flex-direction:column;gap:6px;margin-top:8px}
  @media(max-width:700px){#app{grid-template-columns:1fr;grid-template-rows:auto 1fr}aside{max-height:42vh}}
  .md{white-space:normal}
  .md>:first-child{margin-top:0}.md>:last-child{margin-bottom:0}
  .md h4{margin:14px 0 6px;font-size:16px}
  .md code{background:#eef0f4;padding:1px 5px;border-radius:4px}
  .md pre{background:#eef0f4;padding:12px;border-radius:8px;white-space:pre-wrap}
</style>
</head>
<body>
<div id="login" hidden>
  <h1>📚 BookRAG</h1>
  <div class="small">Log in to see your documents and chats.</div>
  <form id="loginform">
    <input id="lu" type="text" placeholder="Username" autocomplete="username" required>
    <input id="lp" type="password" placeholder="Password" autocomplete="current-password" required>
    <button>Log in</button>
    <div id="lerr" class="error small"></div>
  </form>
</div>
<div id="app" hidden>
<aside>
  <div class="row"><h1>📚 BookRAG</h1><button class="ghost" id="logout">Log out</button></div>
  <div class="small" id="who" style="margin-top:6px"></div>
  <h2>Chats</h2>
  <button id="newchat" style="width:100%;margin-bottom:8px">+ New chat</button>
  <ul class="items chats" id="chats"></ul>
  <h2>My documents</h2>
  <label id="drop">Drop a PDF or image here<br>or click to choose
    <input id="file" type="file" accept=".pdf,.jpg,.jpeg,.png" hidden>
  </label>
  <div id="status"></div>
  <div class="small" style="margin-top:8px">Tick documents to search only those.</div>
  <ul class="items" id="list"></ul>
  <div id="adminbox" hidden>
    <h2>Users (admin)</h2>
    <ul class="items" id="users"></ul>
    <form id="adduser">
      <input id="nu" type="text" placeholder="New username" autocomplete="off">
      <input id="np" type="password" placeholder="Password (8+ chars)" autocomplete="new-password">
      <label class="small"><input id="na" type="checkbox"> admin</label>
      <button>Add user</button>
    </form>
  </div>
  <h2>Account</h2>
  <button class="ghost" id="chpw">Change my password</button>
</aside>
<main>
  <div id="chat"></div>
  <form id="ask">
    <label style="align-self:center;white-space:nowrap"><input type="checkbox" id="usedocs" checked> Use my documents</label>
    <input id="q" type="text" placeholder="Ask a question…" maxlength="1000" autocomplete="off">
    <button id="send">Ask</button>
  </form>
</main>
</div>
<script>
const $ = id => document.getElementById(id);
const el = (tag, text, cls) => {
  const n = document.createElement(tag);
  n.textContent = text || '';
  if (cls) n.className = cls;
  return n;
};
let me = null, chatId = null;
const picked = new Set();
const token = () => { try { return localStorage.getItem('token'); } catch { return null; } };

async function api(path, options = {}) {
  options.headers = Object.assign({}, options.headers, token() ? { Authorization: 'Bearer ' + token() } : {});
  const res = await fetch('/api' + path, options);
  const body = await res.json().catch(() => ({}));
  if (res.status === 401 && path !== '/auth/login') { showLogin(); throw new Error(body.detail || 'Please log in'); }
  if (!res.ok) throw new Error(typeof body.detail === 'string' ? body.detail : (body.detail ? JSON.stringify(body.detail) : 'HTTP ' + res.status));
  return body;
}
const json = data => ({ method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) });

/* ---------- login ---------- */
let timers = [];
function showLogin() {
  timers.forEach(clearInterval); timers = [];
  try { localStorage.removeItem('token'); } catch {}
  me = null; chatId = null; picked.clear();
  $('app').hidden = true; $('login').hidden = false;
  $('chat').replaceChildren(); $('lp').value = '';
}
$('loginform').onsubmit = async e => {
  e.preventDefault();
  $('lerr').textContent = '';
  try {
    const r = await api('/auth/login', json({ username: $('lu').value, password: $('lp').value }));
    try { localStorage.setItem('token', r.token); } catch {}
    start();
  } catch (err) { $('lerr').textContent = err.message; }
};
$('logout').onclick = showLogin;

async function start() {
  try { me = await api('/auth/me'); } catch { return; }
  $('login').hidden = true; $('app').hidden = false;
  $('who').textContent = 'Signed in as ' + me.username + (me.is_admin ? ' (admin)' : '');
  $('adminbox').hidden = !me.is_admin;
  newChatView();
  refreshChats(); refreshDocs();
  if (me.is_admin) refreshUsers();
  timers.push(setInterval(refreshDocs, 10000));
}

/* ---------- chats ---------- */
const add = node => { $('chat').append(node); $('chat').scrollTop = $('chat').scrollHeight; return node; };
function sources(box, list) {
  if (!list || !list.length) return;
  const d = el('details');
  d.append(el('summary', 'Sources (' + list.length + ')'));
  for (const c of list) {
    const page = c.page_number == null ? '' : ', page ' + (c.page_number + 1);
    d.append(el('p', c.document_name + page + '\n' + c.chunk_text));
  }
  box.append(d);
}
function newChatView() {
  chatId = null;
  $('chat').replaceChildren(el('div', 'Ask anything. Tick "Use my documents" to answer from your uploaded files; untick for a general chat. Answers can take a while on CPU.', 'msg bot'));
  document.querySelectorAll('#chats li').forEach(li => li.classList.remove('on'));
}
$('newchat').onclick = newChatView;
async function refreshChats() {
  try {
    const list = await api('/chats');
    $('chats').replaceChildren(...list.map(c => {
      const li = el('li');
      if (c.id === chatId) li.classList.add('on');
      li.append(el('span', c.title));
      const del = el('button', '✕', 'x');
      del.title = 'Delete chat';
      del.onclick = async ev => {
        ev.stopPropagation();
        if (!confirm('Delete this chat?')) return;
        try { await api('/chats/' + c.id, { method: 'DELETE' }); } catch {}
        if (c.id === chatId) newChatView();
        refreshChats();
      };
      li.append(del);
      li.onclick = () => openChat(c.id);
      return li;
    }));
  } catch {}
}
async function openChat(id) {
  try {
    const msgs = await api('/chats/' + id + '/messages');
    chatId = id;
    $('chat').replaceChildren(...msgs.map(m => {
      if (m.role === 'user') return el('div', m.content, 'msg you');
      const box = el('div', '', 'msg bot');
      box.append(markdown(m.content));
      sources(box, m.citations);
      return box;
    }));
    $('chat').scrollTop = $('chat').scrollHeight;
    refreshChats();
  } catch (e) { $('status').textContent = e.message; }
}

$('ask').onsubmit = async e => {
  e.preventDefault();
  const query = $('q').value.trim();
  if (!query || $('send').disabled) return;
  $('q').value = '';
  $('send').disabled = true;
  if (chatId === null) $('chat').replaceChildren();
  add(el('div', query, 'msg you'));
  const reply = add(el('div', 'Thinking… 0s', 'msg bot'));
  const start = Date.now();
  const timer = setInterval(() => reply.textContent = 'Thinking… ' + Math.round((Date.now() - start) / 1000) + 's', 1000);
  let answer = '', cites = [];
  try {
    if (chatId === null) chatId = (await api('/chats', { method: 'POST' })).id;
    const res = await fetch('/api/chats/' + chatId + '/ask', Object.assign(json({
      query, use_docs: $('usedocs').checked, document_ids: [...picked]
    }), { headers: { 'Content-Type': 'application/json', Authorization: 'Bearer ' + token() } }));
    if (res.status === 401) { showLogin(); return; }
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const reader = res.body.getReader(), decoder = new TextDecoder();
    let buffer = '';
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split('\n');
      buffer = lines.pop();
      for (const line of lines) {
        if (!line) continue;
        const part = JSON.parse(line);
        if (part.error) throw new Error(part.error);
        if (part.delta) { answer += part.delta; clearInterval(timer); reply.replaceChildren(markdown(answer)); }
        if (part.done) cites = part.citations || [];
      }
      $('chat').scrollTop = $('chat').scrollHeight;
    }
    clearInterval(timer);
    if (!answer) reply.textContent = '(no answer)';
    sources(reply, cites);
  } catch (err) {
    clearInterval(timer);
    reply.textContent = 'Failed: ' + err.message;
    reply.classList.add('error');
  }
  $('send').disabled = false;
  $('chat').scrollTop = $('chat').scrollHeight;
  refreshChats();
};

/* ---------- documents ---------- */
async function upload(file) {
  if (!file) return;
  if (!/\.(pdf|jpe?g|png)$/i.test(file.name)) { $('status').textContent = 'Only PDF, JPG or PNG files work.'; return; }
  $('status').textContent = 'Uploading ' + file.name + '…';
  const form = new FormData();
  form.append('file', file);
  try {
    await api('/documents', { method: 'POST', body: form });
    $('status').textContent = 'Queued. It appears in the list when processing finishes.';
  } catch (e) { $('status').textContent = 'Upload failed: ' + e.message; }
}
$('file').onchange = e => { upload(e.target.files[0]); e.target.value = ''; };
$('drop').ondragover = e => { e.preventDefault(); $('drop').classList.add('over'); };
$('drop').ondragleave = () => $('drop').classList.remove('over');
$('drop').ondrop = e => { e.preventDefault(); $('drop').classList.remove('over'); upload(e.dataTransfer.files[0]); };

async function refreshDocs() {
  if (!token()) return;
  try {
    const docs = await api('/documents');
    for (const id of picked) if (!docs.some(d => d.document_id === id)) picked.delete(id);
    $('list').replaceChildren(...docs.map(d => {
      const li = el('li');
      const pick = el('input');
      pick.type = 'checkbox';
      pick.checked = picked.has(d.document_id);
      pick.onchange = () => pick.checked ? picked.add(d.document_id) : picked.delete(d.document_id);
      const label = el('label');
      label.append(pick, ' ' + d.file_name + ' ');
      li.append(label);
      const del = el('button', 'Delete', 'ghost');
      del.style.padding = '0 8px';
      del.onclick = async () => {
        if (!confirm('Delete ' + d.file_name + '?')) return;
        del.disabled = true;
        try { await api('/documents/' + d.document_id, { method: 'DELETE' }); $('status').textContent = 'Deleted ' + d.file_name; }
        catch (e) { $('status').textContent = 'Delete failed: ' + e.message; }
        refreshDocs();
      };
      li.append(del);
      return li;
    }));
  } catch {}
}

/* ---------- admin + account ---------- */
async function refreshUsers() {
  try {
    const users = await api('/admin/users');
    $('users').replaceChildren(...users.map(u => {
      const li = el('li');
      li.append(el('span', u.username + (u.is_admin ? ' (admin)' : '') + ' '));
      if (u.id !== me.id) {
        const del = el('button', 'Delete', 'ghost');
        del.style.padding = '0 8px';
        del.onclick = async () => {
          if (!confirm('Delete user ' + u.username + ' and all their documents and chats?')) return;
          try { await api('/admin/users/' + u.id, { method: 'DELETE' }); } catch (e) { alert(e.message); }
          refreshUsers();
        };
        li.append(del);
      }
      return li;
    }));
  } catch {}
}
$('adduser').onsubmit = async e => {
  e.preventDefault();
  try {
    await api('/admin/users', json({ username: $('nu').value.trim(), password: $('np').value, is_admin: $('na').checked }));
    $('status').textContent = 'User ' + $('nu').value.trim() + ' created.';
    $('nu').value = ''; $('np').value = ''; $('na').checked = false;
    refreshUsers();
  } catch (err) { $('status').textContent = 'Could not add user: ' + err.message; }
};
$('chpw').onclick = async () => {
  const oldp = prompt('Current password'); if (!oldp) return;
  const newp = prompt('New password (8+ characters)'); if (!newp) return;
  try { await api('/auth/password', json({ old_password: oldp, new_password: newp })); $('status').textContent = 'Password changed.'; }
  catch (e) { $('status').textContent = 'Password not changed: ' + e.message; }
};

/* ---------- markdown ---------- */
function inline(parent, text) {
  for (const part of text.split(/(`[^`]+`|\*\*[^*]+\*\*|\*[^*\s][^*]*\*)/)) {
    if (/^`.+`$/.test(part)) parent.append(el('code', part.slice(1, -1)));
    else if (/^\*\*.+\*\*$/.test(part)) parent.append(el('strong', part.slice(2, -2)));
    else if (/^\*.+\*$/.test(part)) parent.append(el('em', part.slice(1, -1)));
    else parent.append(part);
  }
}
function markdown(source) {
  const root = el('div', '', 'md');
  let list = null, code = null;
  for (const line of source.split('\n')) {
    if (line.trim().startsWith('```')) {
      if (code) code = null;
      else { code = el('pre'); root.append(code); }
      list = null;
      continue;
    }
    if (code) { code.append(line + '\n'); continue; }
    const item = line.match(/^\s*(?:[-*+]|(\d+)[.)])\s+(.*)/);
    if (item) {
      const tag = item[1] ? 'ol' : 'ul';
      if (!list || list.tagName !== tag.toUpperCase()) {
        list = el(tag);
        if (item[1]) list.start = Number(item[1]);
        root.append(list);
      }
      const li = el('li');
      inline(li, item[2]);
      list.append(li);
    } else if (line.trim()) {
      list = null;
      const heading = line.match(/^#{1,6}\s+(.*)/);
      const block = el(heading ? 'h4' : 'p');
      inline(block, heading ? heading[1] : line);
      root.append(block);
    }
  }
  return root;
}

if (token()) start(); else showLogin();
</script>
</body>
</html>
'''
F['default.conf'] = r'''server {
  listen 80;
  client_max_body_size 26m;
  location / { root /usr/share/nginx/html; index index.html; }
  location /api/ {
    proxy_pass http://bookrag:8000/;
    proxy_buffering off;
    proxy_read_timeout 1800s;
    proxy_send_timeout 1800s;
  }
}
'''

root = os.getcwd()
if not os.path.isfile(os.path.join(root, "app", "main.py")):
    sys.exit("Run this inside the BookRAG folder (where the app/ folder is).")
for rel in ("app/db.py", "app/auth.py", "app/chat_routes.py"):
    open(os.path.join(root, rel), "w").write(F[rel])
patch_repo(root)
for rel in ("app/main.py", "app/auth.py", "app/chat_routes.py", "app/db.py", "app/config.py", "app/services/document_service.py"):
    py_compile.compile(os.path.join(root, rel), doraise=True)
out = os.path.expanduser("~/Downloads/bookrag-ui-v6.yaml")
os.makedirs(os.path.dirname(out), exist_ok=True)
with open(out, "w") as f:
    json.dump({"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "bookrag-ui", "namespace": "bookrag"},
               "data": {"index.html": F["index.html"], "default.conf": F["default.conf"]}}, f, ensure_ascii=False)
print("OK - code patched, UI file written to", out)
