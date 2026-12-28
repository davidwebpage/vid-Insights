"""配置读取：环境变量 + 项目根 .env 文件（不覆盖已有环境变量）。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

# src/vid_insights/settings.py -> 项目根目录
PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


@dataclass(frozen=True)
class Settings:
    db_url: str
    data_dir: Path
    bili_rate_seconds: float
    llm_base_url: str
    llm_api_key: str
    llm_model: str
    cors_origins: list[str]
    bili_cookie: str = ""          # 可选：登录后的 B 站 Cookie（SESSDATA 等），用于突破匿名评论 3 条/页的限制
    bili_cookie_file: str = ""     # 可选：Cookie 文件路径（.env 里不方便放长串 Cookie 时用）
    bili_auto_reingest: bool = True  # 扫码登录成功后，自动用新登录态重采刚才那个「因匿名被截断」的作品
    # —— Agent 治理参数（可观测、可配置；默认值保守，部署时按模型容量调整）——
    agent_max_rounds: int = 6          # 单次提问内最多「模型思考」次数
    agent_max_tokens: int = 48000      # 单次提问内入+出 Token 预算（防失控循环）
    agent_tool_timeout_s: float = 45.0  # 单次工具调用超时（秒），超时按失败处理
    agent_context_max_bytes: int = 262144  # 发给模型的上下文 UTF-8 字节硬上限，超出直接拒绝而不是截断证据
    llm_min_interval: float = 8.0     # 同进程内两次 LLM 调用的最小间隔（秒，服务商 RPM 节流）


@lru_cache
def get_settings() -> Settings:
    _load_dotenv(PROJECT_ROOT / ".env")
    data_dir = Path(os.environ.get("VID_INSIGHTS_DATA_DIR") or PROJECT_ROOT / "data")
    data_dir.mkdir(parents=True, exist_ok=True)
    db_url = os.environ.get("VID_INSIGHTS_DB_URL") or f"sqlite:///{data_dir / 'vid_insights.db'}"
    cors_raw = os.environ.get("VID_INSIGHTS_CORS_ORIGINS", "*")
    return Settings(
        db_url=db_url,
        data_dir=data_dir,
        bili_rate_seconds=float(os.environ.get("VID_INSIGHTS_BILI_RATE", "1.2")),
        llm_base_url=os.environ.get("VID_INSIGHTS_LLM_BASE_URL", ""),
        llm_api_key=os.environ.get("VID_INSIGHTS_LLM_API_KEY", ""),
        llm_model=os.environ.get("VID_INSIGHTS_LLM_MODEL", ""),
        cors_origins=[o.strip() for o in cors_raw.split(",") if o.strip()],
        bili_cookie=os.environ.get("VID_INSIGHTS_BILI_COOKIE", "").strip(),
        bili_cookie_file=os.environ.get("VID_INSIGHTS_BILI_COOKIE_FILE", "").strip(),
        bili_auto_reingest=os.environ.get("VID_INSIGHTS_BILI_AUTO_REINGEST", "1").strip().lower() not in ("0", "false", "no", "off"),
        agent_max_rounds=int(os.environ.get("VID_INSIGHTS_AGENT_MAX_ROUNDS", "6")),
        agent_max_tokens=int(os.environ.get("VID_INSIGHTS_AGENT_MAX_TOKENS", "48000")),
        agent_tool_timeout_s=float(os.environ.get("VID_INSIGHTS_AGENT_TOOL_TIMEOUT", "45")),
        agent_context_max_bytes=int(os.environ.get("VID_INSIGHTS_AGENT_CONTEXT_MAX_BYTES", "262144")),
        llm_min_interval=float(os.environ.get("VID_INSIGHTS_LLM_MIN_INTERVAL", "8")),
    )
