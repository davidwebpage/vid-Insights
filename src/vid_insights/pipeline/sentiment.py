"""规则版中文情感分类：正面/负面词表 + 命中计分。

这是零成本的启发式基线；接入 LLM 后主题归纳质量更高，但情绪分布仍用词表，
保证可解释、可复现、零费用。
"""

from __future__ import annotations

import re

POSITIVE_WORDS = [
    "好", "棒", "赞", "强", "牛", "厉害", "优秀", "精彩", "喜欢", "爱了", "支持", "加油",
    "有用", "学到了", "干货", "清晰", "清楚", "实用", "帮助", "感谢", "谢谢", "舒服",
    "流畅", "幽默", "有趣", "搞笑", "好玩", "绝了", "神", "顶", "认可", "期待", "太棒",
    "讲得好", "受益", "收藏", "三连", "好耶", "温馨", "治愈", "专业", "到位", "满分",
    "感动", "震撼", "泪目", "入迷", "上头", "沉浸", "享受", "最屌", "无敌", "天花板",
]

NEGATIVE_WORDS = [
    "差", "烂", "垃圾", "无语", "失望", "无聊", "水", "水货", "废话", "冗长", "拖沓",
    "拖", "慢", "急", "难受", "烦", "讨厌", "恶心", "尴尬", "尬", "离谱", "迷惑",
    "看不懂", "听不懂", "糊涂", "混乱", "糊", "模糊", "卡", "卡顿", "闪退", "报错",
    "标题党", "骗", "坑", "割", "广告", "恰饭", "摆烂", "敷衍", "退钱",
    "不适", "难听", "难看", "难用", "错误", "槽点", "吐槽", "拉胯", "下头", "反感",
]

# —— 误判防护（见 classify 文档）：保护短语 / 否定前缀 / 单字弱负面词 ——
NEG_PROTECT_PHRASES = [
    "差不多", "差一点", "差点", "不差", "绚烂", "灿烂", "烂漫", "烂熟",
    "泪水", "眼泪", "流泪", "看哭", "感动到哭", "哭死", "笑哭", "笑死", "笑了", "笑不活",
    "细嚼慢咽", "慢炖", "慢煮", "慢享", "慢悠悠", "慢生活", "慢下来", "慢节奏", "慢走", "缓慢的", "慢慢",
    "山水", "水晶", "香水", "墨水", "口水", "喝水", "山水画", "水灵灵", "泪水般的",
    "水汽", "水杉", "水彩", "水墨",
    "无语桑", "@无语",  # 昵称片段
    "史上最", "目前没有之一", "屌",  # 褒义俚语语境（最屌=最强）
    "刀割般", "割舍", "不可割", "迫不及待",
    "丑萌", "萌萌",
    "不慢", "不急", "不卡", "不糊", "不烂", "不烦", "不水", "不差", "不乱", "不尬",
]
NEG_EMPH_PREFIX = ["怎么这么", "怎么会这么", "也太", "真的太", "实在太", "最", "太", "真的很", "实在很", "超级", "贼", "巨", "真的", "好"]
NEG_EMPH_SUFFIX = ["透了", "死了", "得很", "得不行", "到爆", "得要命", "到家", "得离谱", "得一批"]
NEG_SINGLE_WEAK = {"差", "烂", "糊", "卡", "慢", "水", "割", "急", "拖", "烦", "乱", "尬", "坑"}
NEG_NEGATION_PREFIX = ("不", "别", "没", "无", "非", "莫")


def _hit_positions(text: str, words: list[str]) -> list[tuple[str, int]]:
    out: list[tuple[str, int]] = []
    for w in words:
        start = 0
        while True:
            i = text.find(w, start)
            if i < 0:
                break
            out.append((w, i))
            start = i + len(w)
    return out


def _is_protected(text: str, word: str, pos: int) -> bool:
    """命中位置落在保护短语内，或紧跟否定前缀，或处于 @提及昵称内 → 该次命中不计。"""
    ctx = text[max(0, pos - 3): pos + len(word) + 3]
    if any(p in ctx for p in NEG_PROTECT_PHRASES):
        return True
    if pos >= 1 and text[pos - 1] in NEG_NEGATION_PREFIX:
        return True
    if pos >= 2 and text[pos - 2: pos] in ("并不", "毫不", "从不", "毫无"):
        return True
    # @提及昵称：负面词落在 @ 到分隔符（空白/中文标点）之间视为昵称
    for m in re.finditer(r"@[^，。：:！!\s]{1,20}", text):
        if m.start() <= pos < m.end():
            return True
    return False


def classify(text: str) -> tuple[int, dict]:
    """返回 (label, hits)。label: 1 正面 / 0 中性 / -1 负面。

    三层误判防护（单字负面词的子串误命中是重灾区，如「绚**烂**」「泪**水**」「差**不多**」）：
    1) 保护短语：负面词落在褒义/中性惯用语里 → 不计；
    2) 否定前缀：「不 / 别 / 没 / 并不」+ 负面词 → 不计；
    3) 单字负面词弱化：差/烂/糊/卡/慢/水/割/急/拖/烦/乱/尬/坑 单独命中一次不算负面，
       需要吐槽句式加成（怎么这么差 / 最差的 / 太拉胯…）或 ≥2 个负面词同时命中。
    """
    hits = {"pos": [], "neg": []}
    for w in POSITIVE_WORDS:
        if w in text:
            hits["pos"].append(w)
    raw_neg = _hit_positions(text, NEGATIVE_WORDS)
    clean_neg: list[str] = []
    for w, pos in raw_neg:
        if _is_protected(text, w, pos):
            continue
        clean_neg.append(w)
    # 单字弱负面词需要额外信号才算数
    strong = [w for w in clean_neg if w not in NEG_SINGLE_WEAK]
    weak = [w for w in clean_neg if w in NEG_SINGLE_WEAK]
    if weak:
        emphatic = any(
            f"{pre}{w}" in text
            for w in set(weak)
            for pre in NEG_EMPH_PREFIX
        ) or any(
            (i := text.find(w)) >= 0 and text[i + len(w): i + len(w) + len(suf)] == suf
            for w in set(weak)
            for suf in NEG_EMPH_SUFFIX
        )
        if emphatic or len(clean_neg) >= 2:
            strong = strong + weak
    hits["neg"] = strong
    if len(hits["neg"]) > len(hits["pos"]):
        return -1, hits
    if len(hits["pos"]) > len(hits["neg"]):
        return 1, hits
    return 0, hits
