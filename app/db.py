import os

from sqlalchemy import create_engine, event
from sqlalchemy.orm import declarative_base, sessionmaker

Base = declarative_base()
SessionLocal = sessionmaker(autoflush=False, expire_on_commit=False)
engine = None


def init_engine(database_path: str):
    """Create the engine for `database_path` and run migrations. Safe to
    call again (tests use a fresh path each time)."""
    global engine
    os.makedirs(os.path.dirname(os.path.abspath(database_path)) or ".", exist_ok=True)
    if engine is not None:
        engine.dispose()
    engine = create_engine(
        f"sqlite:///{database_path}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )

    @event.listens_for(engine, "connect")
    def _sqlite_pragmas(dbapi_conn, _record):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA journal_mode=WAL")
        cur.close()

    SessionLocal.configure(bind=engine)

    from . import migrations, models  # noqa: F401

    migrations.run(engine)
    return engine


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
