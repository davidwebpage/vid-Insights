"""适配层公共契约：归一化错误码（借鉴 Douyin_TikTok_Download_API 的失败归因设计）。"""

from __future__ import annotations


class AdapterError(Exception):
    """所有平台采集错误的统一出口，code 用于调度层决定重试/熔断/跳过。"""

    def __init__(self, code: str, platform: str, message: str, retriable: bool = False):
        super().__init__(f"[{platform}] {code}: {message}")
        self.code = code
        self.platform = platform
        self.message = message
        self.retriable = retriable


# 错误码约定
RATE_LIMITED = "RATE_LIMITED"            # 被风控/限流，应退避重试
AUTH_REQUIRED = "AUTH_REQUIRED"          # 凭证缺失或过期
NOT_FOUND = "NOT_FOUND"                  # 目标不存在
UNSUPPORTED_CONTENT = "UNSUPPORTED_CONTENT"  # 该平台适配器不提供此能力
UPSTREAM_CHANGED = "UPSTREAM_CHANGED"    # 平台接口结构变化，需要维护
