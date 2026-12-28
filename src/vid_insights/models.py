"""统一数据模型（核心资产）。

设计要点：
1. 所有平台数据映射到同一套表，(platform, work_id) 唯一；
2. raw 字段永远保留平台原始响应（JSON），可回溯；
3. 指标是按天快照的时间序列（work_metrics_snapshot），绝不覆盖历史。
"""

from __future__ import annotations

from datetime import date, datetime, timezone

from sqlalchemy import Boolean, Date, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.sqlite import JSON as SQLiteJSON
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import JSON as SAJSON

# SQLite 用自己的 JSON 实现，其他库用通用 JSON；两者行为一致
JSON = SAJSON().with_variant(SQLiteJSON(), "sqlite")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class Work(Base):
    """作品主表：一个平台作品一行。"""

    __tablename__ = "works"
    __table_args__ = (UniqueConstraint("platform", "work_id", name="uq_work"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    platform: Mapped[str] = mapped_column(String(32), index=True)
    work_id: Mapped[str] = mapped_column(String(64), index=True)  # B站 bvid / 抖音 aweme_id
    title: Mapped[str] = mapped_column(Text, default="")
    author_name: Mapped[str] = mapped_column(String(128), default="")
    author_id: Mapped[str] = mapped_column(String(64), default="")
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_s: Mapped[int] = mapped_column(Integer, default=0)
    desc: Mapped[str] = mapped_column(Text, default="")
    raw: Mapped[dict] = mapped_column(JSON, default=dict)
    # 补充数据缓存：博主信息 / 视频标签 / 播放器元信息（在线人数、章节、字幕清单）/ AI 总结 / 字幕摘要
    # 与 raw 分离：raw 每次采集都会被平台响应覆盖，extra 由 profile 补全流程单独维护，不随采集丢失。
    extra: Mapped[dict] = mapped_column(JSON, default=dict)

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Work {self.platform}:{self.work_id} {self.title[:20]}>"


class WorkMetricsSnapshot(Base):
    """指标快照：每天一行，播放/点赞等永远按时间序列保留。"""

    __tablename__ = "work_metrics_snapshots"
    __table_args__ = (UniqueConstraint("work_fk", "snap_date", name="uq_snapshot"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    work_fk: Mapped[int] = mapped_column(ForeignKey("works.id"), index=True)
    snap_date: Mapped[date] = mapped_column(Date)
    snap_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)  # 本次快照采集时刻
    play: Mapped[int] = mapped_column(Integer, default=0)
    danmaku_count: Mapped[int] = mapped_column(Integer, default=0)
    reply: Mapped[int] = mapped_column(Integer, default=0)
    favorite: Mapped[int] = mapped_column(Integer, default=0)
    coin: Mapped[int] = mapped_column(Integer, default=0)
    share: Mapped[int] = mapped_column(Integer, default=0)
    like: Mapped[int] = mapped_column(Integer, default=0)


class Comment(Base):
    """评论：支持楼中楼（parent_comment_id 空为主评论）。"""

    __tablename__ = "comments"
    __table_args__ = (UniqueConstraint("platform", "comment_id", name="uq_comment"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    platform: Mapped[str] = mapped_column(String(32), index=True)
    comment_id: Mapped[str] = mapped_column(String(64), index=True)
    work_fk: Mapped[int] = mapped_column(ForeignKey("works.id"), index=True)
    parent_comment_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    author_name: Mapped[str] = mapped_column(String(128), default="")
    content: Mapped[str] = mapped_column(Text, default="")
    like_count: Mapped[int] = mapped_column(Integer, default=0)
    reply_count: Mapped[int] = mapped_column(Integer, default=0)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    raw: Mapped[dict] = mapped_column(JSON, default=dict)


class Danmaku(Base):
    """弹幕：offset_ms 是在视频中的位置（毫秒）。"""

    __tablename__ = "danmaku"
    __table_args__ = (UniqueConstraint("work_fk", "offset_ms", "content", name="uq_danmaku"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    work_fk: Mapped[int] = mapped_column(ForeignKey("works.id"), index=True)
    offset_ms: Mapped[int] = mapped_column(Integer, index=True)
    content: Mapped[str] = mapped_column(Text, default="")
    sender_hash: Mapped[str] = mapped_column(String(64), default="")
    # 弹幕 XML 里 p 属性携带的样式/时间信息（老数据为空，前端按缺失降级）
    mode: Mapped[int | None] = mapped_column(Integer, nullable=True)         # 1/2/3 滚动 4 底部 5 顶部 6 逆向 7 高级 8 代码 9 BAS
    color: Mapped[int | None] = mapped_column(Integer, nullable=True)        # 十进制 RGB
    sent_unix: Mapped[int | None] = mapped_column(Integer, nullable=True)    # 真实发送时间（秒级时间戳）
    pool: Mapped[int | None] = mapped_column(Integer, nullable=True)         # 0 普通 1 字幕 2 特殊
    dmid: Mapped[str] = mapped_column(String(32), default="")                # 弹幕唯一 id


class AgentRun(Base):
    """一次采集或分析执行：Trace JSONL 与费用账本的索引。"""

    __tablename__ = "agent_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    kind: Mapped[str] = mapped_column(String(32), default="pipeline")  # ingest / report
    status: Mapped[str] = mapped_column(String(16), default="running")  # running/ok/failed
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    tokens_in: Mapped[int] = mapped_column(Integer, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0)
    note: Mapped[str] = mapped_column(Text, default="")


class AgentMemory(Base):
    """长期记忆：跨会话保留用户明确表达的偏好 / 身份 / 关注对象，供 Agent 召回注入提示词。"""

    __tablename__ = "agent_memories"

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(24), default="preference")  # preference / identity / focus
    content: Mapped[str] = mapped_column(Text, default="")
    source: Mapped[str] = mapped_column(String(32), default="agent")
    work_pk: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AnalysisReport(Base):
    """分析报告：themes/citations 以 JSON 存储，md/html 落盘到 data/reports/。"""

    __tablename__ = "analysis_reports"

    id: Mapped[int] = mapped_column(primary_key=True)
    work_fk: Mapped[int] = mapped_column(ForeignKey("works.id"), index=True)
    run_id: Mapped[str] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    use_llm: Mapped[bool] = mapped_column(default=False)
    themes: Mapped[list] = mapped_column(JSON, default=list)
    stats: Mapped[dict] = mapped_column(JSON, default=dict)
    md_path: Mapped[str] = mapped_column(Text, default="")
    html_path: Mapped[str] = mapped_column(Text, default="")
    # 生成报告时库内的评论数（用于判断历史报告是否已被新数据超越 → 「数据已过期」）
    comments_at_generation: Mapped[int] = mapped_column(Integer, default=0)
    # 生成报告时采用的数据口径快照（覆盖率/采集方式/全站总数/样本说明）
    coverage: Mapped[dict] = mapped_column(JSON, default=dict)
    # 报告质量指标（引用核验、样本量、局限性）
    quality: Mapped[dict] = mapped_column(JSON, default=dict)


class IngestCoverage(Base):
    """每次采集的评论覆盖率快照：回答「这次到底采到全站多少」并可追溯到具体 run。"""

    __tablename__ = "ingest_coverages"

    id: Mapped[int] = mapped_column(primary_key=True)
    work_fk: Mapped[int] = mapped_column(ForeignKey("works.id"), index=True)
    run_id: Mapped[str] = mapped_column(String(64), index=True)
    snap_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    requested: Mapped[int] = mapped_column(Integer, default=0)      # 本次设定的评论上限
    fetched: Mapped[int] = mapped_column(Integer, default=0)        # 一级评论实采条数
    top_level: Mapped[int] = mapped_column(Integer, default=0)      # 一级评论条数（含 reply_count=0 的）
    replies: Mapped[int] = mapped_column(Integer, default=0)        # 楼中楼条数
    server_total: Mapped[int] = mapped_column(Integer, default=0)   # 全站评论数（含楼中楼）
    coverage: Mapped[str] = mapped_column(String(24), default="unknown")  # complete / target_reached / capped_by_platform / partial
    coverage_ratio: Mapped[float] = mapped_column(Float, default=0.0)
    capped: Mapped[bool] = mapped_column(Boolean, default=False)
    auth: Mapped[str] = mapped_column(String(16), default="anonymous")  # login / anonymous
    stop_reason: Mapped[str] = mapped_column(String(32), default="")   # reached_target / upstream_is_end / empty_page / no_new_items
    note: Mapped[str] = mapped_column(Text, default="")
