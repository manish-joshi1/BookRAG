from sqlalchemy import create_engine, text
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
