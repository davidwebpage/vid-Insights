from vid_insights.pipeline.clean import clean_comments
from vid_insights.pipeline.sentiment import classify


def test_classify_sentiment():
    assert classify("这期内容太干货了，讲得非常清晰") [0] == 1
    assert classify("废话太多，看得无语") [0] == -1
    assert classify("哈哈哈哈") [0] == 0


def test_dedupe_merges_spam_and_counts_weight():
    raw = [
        {"comment_id": "1", "author_name": "甲", "content": "支持UP！", "like_count": 5},
        {"comment_id": "2", "author_name": "甲", "content": "支持UP！", "like_count": 7},
        {"comment_id": "3", "author_name": "乙", "content": "太干货了", "like_count": 100},
    ]
    cleaned, stats = clean_comments(raw)
    assert stats["raw_count"] == 3
    assert stats["cleaned_count"] == 2
    assert stats["merged_duplicates"] == 1
    spam = next(c for c in cleaned if c["author_name"] == "甲")
    assert spam["weight"] == 2
    assert spam["like_count"] == 7  # 保留最高赞


def test_classify_context_protection():
    """截图反馈：单字负面词的子串误命中造成假负面（绚烂/泪水/差不多/刀割般）。"""
    from vid_insights.pipeline.sentiment import classify

    # 假负面 → 中性/正面
    assert classify("我觉得和衷牢山差不多啊")[0] == 0        # 差 in 差不多
    assert classify("朝霞也足够绚烂")[0] == 0                 # 烂 in 绚烂
    assert classify("得细嚼慢咽[傲娇]")[0] == 0               # 慢 in 细嚼慢咽
    assert classify("卡在这，感觉丑萌丑萌的")[0] == 0          # 自嘲调侃
    assert classify("一点也不差，很好用")[0] == 1              # 否定前缀
    # 真负面 → 仍然判负
    assert classify("怎么画质这么差？可能是最差的画质")[0] == -1
    assert classify("烂透了，浪费时间")[0] == -1
    assert classify("台湾人被Links骗去阿布吉措")[0] == -1
    assert classify("废话太多，看得无语")[0] == -1
    # 正面保护
    assert classify("看完在被窝里流下感动的泪水")[0] == 1
