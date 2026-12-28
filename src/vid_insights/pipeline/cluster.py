"""主题聚类（规则版）：按反馈维度分桶，每桶给出声量、主流情绪、高频词与代表评论。"""

from __future__ import annotations

import re
from collections import Counter

# 反馈维度分桶：关键词命中即归入（顺序即优先级）
ASPECT_BUCKETS: list[tuple[str, list[str]]] = [
    ("内容与信息量", ["内容", "干货", "有用", "学到", "知识", "讲解", "讲得", "无聊", "水", "冗长", "没意思", "废话", "信息"]),
    ("节奏与时长", ["节奏", "时长", "太长", "太短", "拖", "快进", "进度", "剪辑", "铺垫", "压缩", "精简"]),
    ("画质与制作", ["画质", "清晰", "音质", "收音", "背景", "字幕", "特效", "制作", "卡顿", "卡", "糊", "分辨率"]),
    ("创作者表现", ["声音", "语气", "口音", "表达", "主播", "up主", "幽默", "搞笑", "尬", "气质", "台风"]),
    ("建议与吐槽", ["建议", "希望", "改进", "下次", "不如", "应该", "要是", "吐槽", "缺点", "问题", "不足", "遗憾"]),
    ("支持与打卡", ["支持", "加油", "打卡", "来了", "前排", "三连", "关注", "火钳", "好耶", "赞", "顶"]),
]

_STOPWORDS = {"这个", "那个", "就是", "但是", "感觉", "什么", "没有", "真的", "可以", "自己", "一个", "还是", "不是", "你们", "我们"}


def _top_words(texts: list[str], n: int = 5) -> list[str]:
    counter: Counter[str] = Counter()
    for text in texts:
        for seg in re.findall(r"[A-Za-z0-9]+|[\u4e00-\u9fff]+", text):
            if seg.isascii():
                if len(seg) >= 3:
                    counter[seg.lower()] += 1
            else:
                for i in range(len(seg) - 1):
                    bigram = seg[i : i + 2]
                    if bigram not in _STOPWORDS:
                        counter[bigram] += 1
    return [w for w, _ in counter.most_common(n)]


def _majority_sentiment(items: list[dict]) -> int:
    score = sum(item["sentiment"] * item["weight"] for item in items)
    if score > 0:
        return 1
    if score < 0:
        return -1
    return 0


def heuristic_themes(cleaned: list[dict]) -> list[dict]:
    """规则版主题：分桶 → 声量/情绪统计 → 高频词 → 代表评论（按点赞取前3）。"""
    buckets: dict[str, list[dict]] = {title: [] for title, _ in ASPECT_BUCKETS}
    buckets["其他讨论"] = []
    for item in cleaned:
        text = item["content"].lower()
        for title, keywords in ASPECT_BUCKETS:
            if any(k in text for k in keywords):
                buckets[title].append(item)
                break
        else:
            buckets["其他讨论"].append(item)

    label = {1: "正面", 0: "中性", -1: "负面"}
    themes = []
    for title, items in buckets.items():
        if len(items) < 2:
            continue
        major = _majority_sentiment(items)
        themes.append(
            {
                "title": title,
                "sentiment": label[major],
                "count": len(items),
                "weight": sum(i["weight"] for i in items),
                "summary": f"共 {len(items)} 条讨论（声量 {sum(i['weight'] for i in items)}），高频词：{'、'.join(_top_words([i['content'] for i in items]))}",
                "comments": [
                    {"comment_id": c["comment_id"], "author_name": c["author_name"], "content": c["content"], "like_count": c["like_count"]}
                    for c in sorted(items, key=lambda x: x["like_count"], reverse=True)[:3]
                ],
            }
        )
    themes.sort(key=lambda t: t["weight"], reverse=True)
    return themes


def bucket_stats(cleaned: list[dict]) -> list[dict]:
    """反馈维度分布：每个维度命中的条数与情绪构成（报告「讨论面」一节用）。"""
    buckets: dict[str, list[dict]] = {title: [] for title, _ in ASPECT_BUCKETS}
    buckets["其他讨论"] = []
    for item in cleaned:
        text = item["content"].lower()
        for title, keywords in ASPECT_BUCKETS:
            if any(k in text for k in keywords):
                buckets[title].append(item)
                break
        else:
            buckets["其他讨论"].append(item)
    total = max(len(cleaned), 1)
    rows = []
    for title, items in buckets.items():
        if not items:
            continue
        pos = sum(1 for i in items if i["sentiment"] == 1)
        neg = sum(1 for i in items if i["sentiment"] == -1)
        rows.append(
            {
                "name": title,
                "count": len(items),
                "share": round(len(items) / total * 100, 1),
                "pos": pos,
                "neu": len(items) - pos - neg,
                "neg": neg,
                "top_words": _top_words([i["content"] for i in items], n=4),
            }
        )
    rows.sort(key=lambda r: r["count"], reverse=True)
    return rows
