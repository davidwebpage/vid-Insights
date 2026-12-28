"""评论清洗：同人刷屏合并记"声量"（借鉴 FishTool），输出带权重与情绪标签的干净数据。"""

from __future__ import annotations

import re

from . import sentiment


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", (text or "").lower())


def clean_comments(raw_items: list[dict]) -> tuple[list[dict], dict]:
    """合并 (作者, 内容) 完全相同的刷屏评论；同文不同人保留但记录重复数。

    输入元素字段：comment_id / author_name / content / like_count / reply_count / published_at
    输出元素新增：weight（声量，被合并了几条）、sentiment（1/0/-1）、sentiment_hits
    """
    merged: dict[tuple[str, str], dict] = {}
    same_content: dict[str, int] = {}
    for item in raw_items:
        content = (item.get("content") or "").strip()
        if not content:
            continue
        key = (item.get("author_name") or "", _norm(content))
        norm_content = _norm(content)
        same_content[norm_content] = same_content.get(norm_content, 0) + 1
        if key in merged:
            row = merged[key]
            row["weight"] += 1
            row["like_count"] = max(row["like_count"], int(item.get("like_count") or 0))
            continue
        label, hits = sentiment.classify(content)
        merged[key] = {
            "comment_id": item.get("comment_id") or "",
            "author_name": item.get("author_name") or "",
            "content": content,
            "like_count": int(item.get("like_count") or 0),
            "reply_count": int(item.get("reply_count") or 0),
            "published_at": item.get("published_at"),
            "weight": 1,
            "sentiment": label,
            "sentiment_hits": hits,
        }
    cleaned = sorted(merged.values(), key=lambda r: (r["like_count"], r["weight"]), reverse=True)
    duplicated_content = sum(1 for c in same_content.values() if c > 1)
    stats = {
        "raw_count": len(raw_items),
        "cleaned_count": len(cleaned),
        "merged_duplicates": len(raw_items) - len(cleaned),
        "repeated_content_kinds": duplicated_content,
    }
    return cleaned, stats
