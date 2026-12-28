"""抖音官方授权链路适配器（M1 里程碑实现）。

2026-12-25 实测结论（docs 里有完整记录）：抖音开放平台 CLI 已收窄为
"自己的作品列表 / 作品文本 / 收藏"；搜索与评论接口已下线。
因此本适配器的能力边界是：授权账号自己的作品与统计，评论/弹幕不可得。
实现方式：复用 douyin-open-cli 的已授权登录态（token 自动续期）。
"""

from __future__ import annotations

from .base import UNSUPPORTED_CONTENT, AdapterError


class DouyinOfficialAdapter:
    platform = "douyin"
    capabilities = {
        "fetch_work": True,          # 仅授权账号自己的作品
        "fetch_comments": False,     # 官方接口已下线评论查询
        "fetch_danmaku": False,
        "search": False,             # 全站搜索线已下线（2026-12 实测），留插槽观察
    }

    def __init__(self):
        # M1：这里接入 douyin-open-cli 登录态（auth status / video list / video text）
        raise NotImplementedError(
            "抖音官方链路在 M1 里程碑实现：需要先用 douyin-open-cli auth login 扫码授权。"
            "当前版本请使用 B 站链路（vid_insights ingest BV...）。"
        )

    def _unsupported(self, method: str) -> AdapterError:
        return AdapterError(
            UNSUPPORTED_CONTENT,
            self.platform,
            f"{method} 在抖音官方链路不可用（接口已下线）；抖音侧互动数据需爬虫兜底插槽（默认关闭）",
        )
