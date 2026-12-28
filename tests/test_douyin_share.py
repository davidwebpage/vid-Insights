"""抖音分享链路：口令清洗 / 目标提取 / 分流判定（不联网的纯逻辑部分）。"""

import pytest

from vid_insights.adapters.base import NOT_FOUND, AdapterError
from vid_insights.adapters.douyin_share import DouyinShareAdapter, extract_douyin_target


@pytest.mark.parametrize(
    "text, want",
    [
        # 整段分享口令：中文文案 + 短链
        ("7.15 复制打开抖音，看看【xx的作品】标题 https://v.douyin.com/V1yQNxVJxfA/ 复制此链接，打开抖音搜索！", "https://v.douyin.com/V1yQNxVJxfA/"),
        # 短链单独出现
        ("https://v.douyin.com/iRNBho6N/", "https://v.douyin.com/iRNBho6N/"),
        # 长链 → 作品 ID（modal_id 优先级低，/video/ 里的 ID 先命中）
        ("https://www.douyin.com/video/7644225797263309433?modal_id=7301011157422630453", "7644225797263309433"),
        # 纯 ID
        ("7644225797263309433", "7644225797263309433"),
    ],
)
def test_extract_douyin_target(text, want):
    assert extract_douyin_target(text) == want


def test_extract_douyin_target_rejects_plain_text():
    with pytest.raises(AdapterError) as ei:
        extract_douyin_target("这段话里没有任何链接和数字作品ID")
    assert ei.value.code == NOT_FOUND


def test_adapter_capabilities_declare_no_comments():
    """评论/弹幕无公开数据源，必须显式声明，调度层据此跳过而不是报错。"""
    caps = DouyinShareAdapter().capabilities
    assert caps["fetch_work"] is True
    assert caps["fetch_comments"] is False
    assert caps["fetch_danmaku"] is False


def test_normalize_maps_stats_and_fields():
    """SSR item → work_data 映射：stats 键名与 B 站对齐，play=0 是平台口径要保留。"""
    a = DouyinShareAdapter()
    item = {
        "desc": "测试标题 #剪辑 #新手",
        "author": {"nickname": "作者甲", "unique_id": "author_a"},
        "statistics": {"aweme_id": "123", "digg_count": 100, "comment_count": 5, "share_count": 7, "collect_count": 20, "play_count": 0},
        "create_time": 1779810013,
        "duration": 61_500,
        "text_extra": [{"hashtag_name": "剪辑"}, {"hashtag_name": "新手"}, {"hashtag_name": "剪辑"}],
        "video": {"cover": {"url_list": ["https://example.com/cover.jpg"]}},
        "aweme_type": 0,
    }
    data = a._normalize(item, "7644225797263309433")
    assert data["platform"] == "douyin"
    assert data["work_id"] == "7644225797263309433"
    assert data["title"].startswith("测试标题")
    assert data["author_name"] == "作者甲"
    assert data["stats"] == {"play": 0, "like": 100, "comment": 5, "share": 7, "favorite": 20}
    assert data["tags"] == ["剪辑", "新手"]
    assert data["duration_s"] == 61
    assert data["published_at"] is not None


def test_bilibili_input_not_misdetected_as_douyin():
    """分流回归：BV 输入不能被 18-19 位数字规则误抓（BV 里没有长数字，但口令混排场景要防）。"""
    import re

    from vid_insights.adapters.bilibili import extract_bvid

    text = "BV1nPq2BoEf3"
    is_douyin = bool(re.search(r"douyin\.com|v\.douyin\.com|iesdouyin\.com", text, re.I) or re.search(r"\b\d{18,19}\b", text))
    assert is_douyin is False
    assert extract_bvid(text) == "BV1nPq2BoEf3"
