"""数据库引擎与会话。SQLite 本地起步，部署时通过环境变量切 PostgreSQL。"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine, inspect as sa_inspect, text
from sqlalchemy.orm import Session, sessionmaker

from .models import Base
from .settings import get_settings


def make_engine():
    settings = get_settings()
    kwargs: dict = {"future": True}
    if settings.db_url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
    return create_engine(settings.db_url, **kwargs)


engine = None
SessionLocal = None


def init_db() -> None:
    """初始化引擎并建表（幂等）。FastAPI 启动与 CLI 入口都会调用。"""
    global engine, SessionLocal
    if engine is None:
        engine = make_engine()
        SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
        Base.metadata.create_all(engine)
        _ensure_columns(
            engine,
            "work_metrics_snapshots",
            {"snap_time": "DATETIME"},
        )
        # 轻量迁移：旧报告补「生成时评论数 / 覆盖率口径 / 质量指标」三列
        _ensure_columns(
            engine,
            "analysis_reports",
            {
                "comments_at_generation": "INTEGER DEFAULT 0",
                "coverage": "JSON",
                "quality": "JSON",
            },
        )
        _ensure_columns(engine, "ingest_coverages", {"stop_reason": "VARCHAR(32) DEFAULT ''"})
        # 作品补充数据缓存（博主 / 标签 / 播放器元信息 / 摘要）：老库补一个空 JSON 列
        _ensure_columns(engine, "works", {"extra": "JSON"})
        # 弹幕样式与真实发送时间：老弹幕没有这些列，补列后保持 NULL，洞察层按缺失降级
        _ensure_columns(
            engine,
            "danmaku",
            {
                "mode": "INTEGER",
                "color": "INTEGER",
                "sent_unix": "INTEGER",
                "pool": "INTEGER",
                "dmid": "VARCHAR(32) DEFAULT ''",
            },
        )


def _ensure_columns(engine, table: str, columns: dict[str, str]) -> None:
    """幂等补列：只加缺失的列，不改已有数据（SQLite/PostgreSQL 通用写法）。"""
    existing = {c["name"] for c in sa_inspect(engine).get_columns(table)}
    missing = [(name, ddl) for name, ddl in columns.items() if name not in existing]
    if not missing:
        return
    with engine.begin() as conn:
        for name, ddl in missing:
            conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))


@contextmanager
def session_scope() -> Iterator[Session]:
    init_db()
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
