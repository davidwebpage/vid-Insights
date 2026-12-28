"""平台适配层：每个平台一个适配器，声明能力、归一化错误，绝不把平台原始结构泄漏到上层。"""

from .base import AdapterError
from .bilibili import BilibiliAdapter
from .douyin_official import DouyinOfficialAdapter

__all__ = ["AdapterError", "BilibiliAdapter", "DouyinOfficialAdapter"]
