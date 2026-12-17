"""Login, users, per-user chats. Plain SQL on the same Postgres."""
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
RUNNING: dict = {}  # chat_id -> partial answer while the model is working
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
    return [{"id": r[0], "title": r[1], "busy": r[0] in RUNNING} for r in rows]


@router.post("/chats")
async def new_chat(user=Depends(current_user)):
    rows = await asyncio.to_thread(sql, "INSERT INTO chats (user_id) VALUES (:u) RETURNING id", {"u": user["id"]})
    return {"id": rows[0][0], "title": "New chat"}


@router.get("/chats/{chat_id}/messages")
async def chat_messages(chat_id: int, user=Depends(current_user)):
    await asyncio.to_thread(own_chat, chat_id, user["id"])
    rows = await asyncio.to_thread(sql, "SELECT role, content, citations FROM messages WHERE chat_id = :c ORDER BY id", {"c": chat_id})
    return {"messages": [{"role": r[0], "content": r[1], "citations": r[2] or []} for r in rows],
            "pending": chat_id in RUNNING, "partial": RUNNING.get(chat_id, "")}


@router.delete("/chats/{chat_id}")
async def delete_chat(chat_id: int, user=Depends(current_user)):
    await asyncio.to_thread(own_chat, chat_id, user["id"])
    await asyncio.to_thread(sql, "DELETE FROM chats WHERE id = :c", {"c": chat_id})
    return {"ok": True}


# ---------- admin: read-only view of other users' chats ----------
@router.get("/admin/users/{user_id}/chats")
async def admin_user_chats(user_id: int, admin=Depends(admin_user)):
    rows = await asyncio.to_thread(sql, "SELECT id, title FROM chats WHERE user_id = :u ORDER BY updated_at DESC LIMIT 200", {"u": user_id})
    return [{"id": r[0], "title": r[1]} for r in rows]


@router.get("/admin/chats/{chat_id}/messages")
async def admin_chat_messages(chat_id: int, admin=Depends(admin_user)):
    logger.info("Admin '%s' viewed chat %s", admin["username"], chat_id)
    rows = await asyncio.to_thread(sql, "SELECT role, content, citations FROM messages WHERE chat_id = :c ORDER BY id", {"c": chat_id})
    return {"messages": [{"role": r[0], "content": r[1], "citations": r[2] or []} for r in rows], "pending": False, "partial": ""}


@router.delete("/admin/chats/{chat_id}")
async def admin_delete_chat(chat_id: int, admin=Depends(admin_user)):
    n = await asyncio.to_thread(sql, "DELETE FROM chats WHERE id = :c", {"c": chat_id})
    if not n:
        raise HTTPException(404, "Chat not found")
    logger.info("Admin '%s' deleted chat %s", admin["username"], chat_id)
    return {"ok": True}
