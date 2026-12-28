"""深度洞察计算（全部规则化，零 LLM 费用）。

输入全部来自库内已有数据：作品指标快照、评论（含 raw）、弹幕。
产出八组洞察：互动质量 / 弹幕高能点 / 生命周期 / 观众构成 / 文本洞察 / 讨论深度 / 健康度 / 弹幕样式与发送节奏。
观众构成里的性别 / 大会员来自评论 raw（平台接口本来就返回，以前没有用上）；
弹幕样式 / 真实发送时间来自弹幕 XML 的 p 属性，2026-12-27 之前采集的老弹幕没有这些列，按缺失降级。
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import sentiment
from .cluster import _top_words

_CN_TZ = ZoneInfo("Asia/Shanghai")  # 面向中文观众：小时分布与发送日期都按北京时间统计
EMOTE_RE = re.compile(r"\[([A-Za-z\u4e00-\u9fff]{1,12})\]")
QUESTION_RE = re.compile(r"[?？]|怎么|为什么|什么时候|多少|哪里|吗[。！~\s]*$")
DANMAKU_MODE_NAMES = {1: "滚动", 2: "滚动", 3: "滚动", 4: "底部", 5: "顶部", 6: "逆向", 7: "高级", 8: "代码", 9: "BAS"}
DANMAKU_POOL_NAMES = {0: "普通", 1: "字幕", 2: "特殊"}


def _pct(x: float, y: float) -> float:
    return round(x / y * 100, 2) if y else 0.0


def _mmss(ms: int) -> str:
    s = int(ms / 1000)
    return f"{s // 60}:{s % 60:02d}"


def _ip_location(raw: dict) -> str:
    """匿名评论接口不返回 IP 属地（wbi/main 的 reply_control 无 location 字段），当前为空。
    保留解析逻辑：未来带 Cookie 采集或接口恢复字段时自动生效。"""
    for path in ("reply_control.location", "reply_control.ip_location"):
        node: dict = raw.get("reply_control") or {}
        for key in path.split(".")[1:]:
            node = node.get(key) or {} if isinstance(node, dict) else {}
        if isinstance(node, str) and node:
            return node.split("：", 1)[-1].strip()
    return ""


def _lv(raw: dict) -> int | None:
    level = ((raw.get("member") or {}).get("level_info") or {}).get("current_level")
    return int(level) if level else None


def _fans_medal(raw: dict) -> dict | None:
    """观众佩戴的粉丝团牌子：{name, level}；未佩戴返回 None。
    评论区接口的 fans_detail 只在「佩戴者拥有本视频 UP 粉丝牌」时返回（uid 已验证恒等于评论者 mid），
    所以 medal_name 就是本 UP 的粉丝牌名——佩戴即真实粉丝，别家牌子不会出现在这里。"""
    fd = ((raw.get("member") or {}).get("fans_detail") or {})
    name = (fd.get("medal_name") or "").strip()
    if not name:
        return None
    try:
        level = int(fd.get("level") or 0)
    except (TypeError, ValueError):
        level = 0
    return {"name": name, "level": level}


def build_audience_baseline(others: list[dict]) -> dict | None:
    """跨作品观众画像基线。others: 每个作品一份 audience dict（不含当前作品）。
    样本 <2 个作品时无法比较，返回 None。"""
    usable = [a for a in others if a and (a.get("lv_dist") or a.get("locations") or a.get("sex_dist"))]
    if len(usable) < 2:
        return None

    def _avg(key: str, sub: str | None = None) -> float | None:
        vals = []
        for a in usable:
            v = a.get(key)
            if sub is None:
                if isinstance(v, (int, float)):
                    vals.append(float(v))
            elif isinstance(v, list):
                vals.append(float(sum(r.get("count") or 0 for r in v if (sub == "*" or r.get("name") == sub or r.get("lv") == sub))))
        return round(sum(vals) / len(vals), 1) if vals else None

    lv_totals = [(sum(r.get("count") or 0 for r in a.get("lv_dist") or [])) for a in usable]
    lv_sums = [0.0, 0.0, 0.0]  # 高等级(≥5) / 中等级(3-4) / 低等级(≤2) 三段占比的平均
    for a, tot in zip(usable, lv_totals):
        if not tot:
            continue
        seg = {"hi": 0, "mid": 0, "lo": 0}
        for r in a.get("lv_dist") or []:
            lv = r.get("lv") or 0
            key = "hi" if lv >= 5 else "mid" if lv >= 3 else "lo"
            seg[key] += r.get("count") or 0
        lv_sums[0] += seg["hi"] / tot * 100
        lv_sums[1] += seg["mid"] / tot * 100
        lv_sums[2] += seg["lo"] / tot * 100
    n = len(usable)

    loc_share = {}  # 属地 → 各作品的占比列表（占比而非条数，避免样本量大的作品主导）
    for a in usable:
        counts = a.get("locations") or []
        tot = sum(r.get("count") or 0 for r in counts)
        if not tot:
            continue
        for r in counts:
            loc_share.setdefault(r.get("name") or "", []).append((r.get("count") or 0) / tot * 100)
    top_locs = sorted(loc_share.items(), key=lambda kv: -sum(kv[1]))[:3]

    sex_known_ratio = _avg("sex_known")
    return {
        "work_count": n,
        "unique_senders_avg": _avg("unique_senders"),
        "sender_repeat_avg": _avg("sender_repeat_rate"),
        "vip_ratio_avg": _avg("vip_ratio"),
        "sex_known_avg": sex_known_ratio,
        "sex_female_share_avg": _avg("sex_dist", "女"),
        "lv_hi_share_avg": round(lv_sums[0] / n, 1),
        "lv_mid_share_avg": round(lv_sums[1] / n, 1),
        "lv_lo_share_avg": round(lv_sums[2] / n, 1),
        "top_locations": [{"name": k, "avg_share": round(sum(v) / len(v), 1), "seen": len(v)} for k, v in top_locs],
    }


def build_audience_profile(audience: dict, baseline: dict | None) -> dict:
    """把观众构成与库内基线对比，生成「这个视频的观众有什么特别」的画像结论。
    零 LLM：全部由规则阈值计算，每个作品的结论随数据组合而不同。"""
    findings: list[dict] = []

    def add(icon: str, text: str) -> None:
        findings.append({"icon": icon, "text": text})

    lv_dist = audience.get("lv_dist") or []
    lv_total = sum(r.get("count") or 0 for r in lv_dist)
    if baseline and lv_total:
        seg = {"hi": 0, "mid": 0, "lo": 0}
        for r in lv_dist:
            lv = r.get("lv") or 0
            seg["hi" if lv >= 5 else "mid" if lv >= 3 else "lo"] += r.get("count") or 0
        hi = seg["hi"] / lv_total * 100
        d_hi = round(hi - baseline["lv_hi_share_avg"], 1)
        if d_hi >= 8:
            add("core", f"高等级观众（Lv5-6）占 {hi:.0f}%，比库里其他视频平均高 {d_hi} 个百分点——老观众、深度用户占比明显更大，内容对核心受众的吸引力强。")
        elif d_hi <= -8:
            add("new", f"高等级观众（Lv5-6）只占 {hi:.0f}%，比库里其他视频平均低 {abs(d_hi)} 个百分点——新观众或轻量用户更多，可能是这篇内容带来了圈外流量。")

    locations = audience.get("locations") or []
    if baseline and locations:
        total = sum(r.get("count") or 0 for r in locations)
        if total:
            base_map = {r["name"]: r["avg_share"] for r in baseline["top_locations"]}
            for r in locations[:3]:
                share = r.get("count") / total * 100
                base = base_map.get(r["name"])
                if base is None:
                    if r.get("count") >= 5:
                        add("loc", f"{r['name']}观众占比 {share:.0f}%，在库里其他视频的常见属地名单之外——这篇内容触达了一个不常互动的地域人群。")
                    continue
                d = share - base
                if d >= 6:
                    add("loc", f"{r['name']}观众明显更集中：本视频占 {share:.0f}%，其他视频平均只有 {base:.0f}%。")

    if baseline and audience.get("vip_count"):
        ratio = audience.get("vip_ratio") or 0
        d = ratio - (baseline["vip_ratio_avg"] or 0)
        if d >= 10:
            add("vip", f"大会员观众占 {ratio:.0f}%，比库里平均高 {d:.0f} 个百分点——付费意愿强的高价值观众浓度高。")
        elif d <= -10:
            add("vip", f"大会员观众仅占 {ratio:.0f}%，低于库里平均 {abs(d):.0f} 个百分点。")

    sex_dist = audience.get("sex_dist") or []
    sex_known = audience.get("sex_known") or 0
    if baseline and sex_known:
        female = next((r.get("count") for r in sex_dist if r.get("name") == "女"), 0)
        female_share = female / sex_known * 100
        base_f = baseline["sex_female_share_avg"] or 0
        d = female_share - base_f
        if d >= 12:
            add("sex", f"女性观众占比 {female_share:.0f}%，比库里其他视频平均高 {d:.0f} 个百分点——性别构成明显更偏女性。")
        elif d <= -12:
            add("sex", f"女性观众占比 {female_share:.0f}%，比库里其他视频平均低 {abs(d):.0f} 个百分点——性别构成明显更偏男性。")

    if baseline and audience.get("sender_repeat_rate") is not None and baseline.get("sender_repeat_avg") is not None:
        d = audience["sender_repeat_rate"] - baseline["sender_repeat_avg"]
        if d >= 10:
            add("repeat", f"弹幕重复率 {audience['sender_repeat_rate']:.0f}%，高于库里平均 {d:.0f} 个百分点——同一批观众反复发弹幕，回头互动更活跃。")
        elif d <= -10:
            add("repeat", f"弹幕重复率 {audience['sender_repeat_rate']:.0f}%，低于库里平均 {abs(d):.0f} 个百分点——弹幕几乎人人一条，参与面广但不深。")

    return {"findings": findings, "baseline": baseline}


def compute_insights(work: dict, comments: list[dict], danmaku: list[dict], snapshots: list[dict], baseline: dict | None = None) -> dict:
    """work: {title, duration_s, published_at}; comments: 含 content/like_count/reply_count/published_at/raw;
    danmaku: 含 offset_ms/content/sender_hash; snapshots: 按日期升序的指标快照。"""
    total_c = len(comments)
    total_d = len(danmaku)

    # ---------- ① 互动质量 ----------
    latest = snapshots[-1] if snapshots else {}
    play = latest.get("play") or 0
    like = latest.get("like") or 0
    coin = latest.get("coin") or 0
    fav = latest.get("favorite") or 0
    share = latest.get("share") or 0
    reply_total = latest.get("reply") or 0
    dmk_total = latest.get("danmaku") or 0
    engagement = {
        "like_rate": _pct(like, play),
        "coin_rate": _pct(coin, play),
        "fav_rate": _pct(fav, play),
        "share_rate": _pct(share, play),
        "reply_rate": _pct(reply_total, play),
        "danmaku_rate": _pct(dmk_total, play),
        "interaction_rate": _pct(like + coin + fav + share, play),
    }
    if fav and like and fav / like > 0.5:
        kind = "工具向（收藏远超常规，观众在存起来反复用）"
    elif share and play and share / play > 0.02:
        kind = "传播型（分享率高，观众愿意转发安利）"
    else:
        kind = "消费型（看与点赞为主，收藏/转发占比常规）"
    engagement["content_type_guess"] = kind

    # ---------- ② 弹幕高能点 ----------
    duration_s = work.get("duration_s") or 0
    peaks: list[dict] = []
    first30_share = 0.0
    head_vs_avg = None
    if total_d >= 30 and duration_s > 0:
        win_ms = 10_000
        n_windows = max(1, duration_s * 1000 // win_ms)
        buckets: dict[int, list[str]] = {}
        for d in danmaku:
            buckets.setdefault(int(d["offset_ms"] // win_ms), []).append(d["content"])
        counts = {b: len(v) for b, v in buckets.items()}
        first30_share = _pct(sum(c for b, c in counts.items() if b * win_ms < 30_000), total_d)
        avg = total_d / n_windows
        head = sum(c for b, c in counts.items() if b < 3) / 3  # 前 30 秒平均每窗
        head_vs_avg = round(head / avg, 1) if avg else None
        for b, c in sorted(counts.items(), key=lambda kv: -kv[1])[:3]:
            if c < max(3, avg):
                continue
            words = "、".join(_top_words(buckets[b], 3))
            peaks.append({"offset_s": b * 10, "time": _mmss(b * win_ms), "count": c, "words": words})

    # ---------- ③ 生命周期 ----------
    dates = [c["published_at"] for c in comments if c.get("published_at")]
    lifecycle: dict = {"by_bucket": [], "note": ""}
    if dates:
        dates = sorted(dates)
        span_days = (dates[-1] - dates[0]).days + 1
        if span_days <= 60:
            key_fmt, label = "%Y-%m-%d", "按日"
            def bucket_key(d): return d.strftime(key_fmt)
        elif span_days <= 730:
            label = "按周"
            def bucket_key(d): return f"{d - timedelta(days=d.weekday()):%Y-%m-%d}"
        else:
            label = "按月"
            def bucket_key(d): return d.strftime("%Y-%m")
        counter = Counter(bucket_key(d) for d in dates)
        lifecycle["by_bucket"] = [{"bucket": k, "count": v} for k, v in sorted(counter.items())]
        lifecycle["granularity"] = label
        lifecycle["span_days"] = span_days
        pub = work.get("published_at") or ""
        first_week = recent30 = 0
        try:
            pub_dt = datetime.fromisoformat(pub).replace(tzinfo=timezone.utc) if pub else dates[0]
            first_week = sum(1 for d in dates if d <= pub_dt.date() + timedelta(days=7))
        except ValueError:
            pass
        cutoff = date.today() - timedelta(days=30)
        recent30 = sum(1 for d in dates if d >= cutoff)
        lifecycle["first_week"] = first_week
        lifecycle["recent30"] = recent30
        lifecycle["note"] = f"发布后首周 {first_week} 条（占 {_pct(first_week, total_c)}%）；近 30 天仍有 {recent30} 条新评论（长尾{'活跃' if recent30 > total_c * 0.05 else '衰减'}）"
    # 评论时间结构（按北京时间的小时分布）：回答「观众在什么时段来讨论」
    hour_counter: Counter[int] = Counter()
    for c in comments:
        h = c.get("published_hour")
        if isinstance(h, int):
            hour_counter[h] += 1
    if hour_counter:
        lifecycle["hour_dist"] = [{"hour": h, "count": hour_counter.get(h, 0)} for h in range(24)]
        peak_hours = [h for h, n in hour_counter.most_common(3)]
        lifecycle["peak_hours"] = sorted(peak_hours)
        hour_total = sum(hour_counter.values())
        lifecycle["hour_note"] = f"最活跃时段 {'、'.join(f'{h} 点' for h in sorted(peak_hours))}（占 {_pct(sum(hour_counter[h] for h in peak_hours), hour_total)}%）"
        if sum(hour_counter[h] for h in range(0, 6)) > hour_total * 0.15:
            lifecycle["hour_note"] += "；凌晨 0–6 点讨论偏多，观众作息偏晚或跨时区"

    # ---------- ④ 观众构成 ----------
    lv_counter: Counter[int] = Counter()
    loc_counter: Counter[str] = Counter()
    sex_counter: Counter[str] = Counter()
    vip_count = 0
    profile_seen = 0
    for c in comments:
        raw = c.get("raw") or {}
        member = raw.get("member") or {}
        if member:
            profile_seen += 1
        lv = _lv(raw)
        if lv:
            lv_counter[lv] += 1
        sex = (member.get("sex") or "").strip()
        if sex:
            sex_counter[sex] += 1
        if int(((member.get("vip") or {}).get("vipStatus")) or 0):
            vip_count += 1
        loc = _ip_location(raw)
        if loc and loc != "其他":
            loc_counter[loc] += 1
    hashes = [d.get("sender_hash") or "" for d in danmaku if d.get("sender_hash")]
    unique_senders = len(set(hashes))
    # 评论侧独立观众：优先 mid（平台用户 ID，最准），缺 raw 时退回昵称
    comment_mids = set()
    comment_names = set()
    for c in comments:
        mid = (c.get("raw") or {}).get("mid_str") or (c.get("raw") or {}).get("mid")
        if mid:
            comment_mids.add(str(mid))
        if (c.get("author_name") or "").strip():
            comment_names.add(c["author_name"].strip())
    unique_commenters = len(comment_mids) if comment_mids else len(comment_names)
    locations_list = [{"name": k, "count": v} for k, v in loc_counter.most_common(6)]
    # 粉丝牌浓度：佩戴观众里多少戴的是本 UP 的牌子（真实粉丝），多少戴的是别家 UP 的（路人/跨圈观众）
    medal_seen = 0
    medal_names: Counter[str] = Counter()
    medal_lv5 = 0  # 粉丝牌 ≥10 级：长期铁粉
    for c in comments:
        medal = _fans_medal(c.get("raw") or {})
        if medal:
            medal_seen += 1
            medal_names[medal["name"]] += 1
            if medal["level"] >= 10:
                medal_lv5 += 1
    # 装扮：挂件 / 勋章 / 硬核会员，都是评论区接口原生返回的轻量身份信号
    pendant_counter: Counter[str] = Counter()
    nameplate_count = senior_count = 0
    for c in comments:
        m = (c.get("raw") or {}).get("member") or {}
        p = (m.get("pendant") or {}).get("name")
        if p:
            pendant_counter[p] += 1
        if (m.get("nameplate") or {}).get("name"):
            nameplate_count += 1
        if m.get("is_senior_member"):
            senior_count += 1
    audience = {
        "lv_dist": [{"lv": k, "count": v} for k, v in sorted(lv_counter.items())],
        "locations": locations_list,
        "locations_available": bool(locations_list),
        "unique_senders": unique_senders,
        "unique_commenters": unique_commenters,
        "commenter_note": (
            f"评论 {total_c} 条来自 {unique_commenters} 位独立观众（人均 {round(total_c / unique_commenters, 1) if unique_commenters else 0} 条）"
            if unique_commenters else ""
        ),
        "sender_repeat_rate": round((1 - unique_senders / len(hashes)) * 100, 1) if hashes else None,
        "sender_note": f"弹幕 {len(hashes)} 条来自 {unique_senders} 个独立发送者（人均 {round(len(hashes) / unique_senders, 1) if unique_senders else 0} 条）· 仅统计弹幕，评论独立观众见「评论独立观众」",
        "sex_dist": [{"name": k, "count": v} for k, v in sex_counter.most_common()],
        "sex_known": sum(sex_counter.values()),
        "vip_count": vip_count,
        "vip_ratio": _pct(vip_count, profile_seen),
        "profile_available": profile_seen > 0,
        "medal": {
            "available": medal_seen > 0,
            "seen": medal_seen,
            "fan_ratio": _pct(medal_seen, profile_seen),
            "core_fans": medal_lv5,
            "medal_name": next(iter(medal_names), ""),
            "top_medals": [{"name": k, "count": v} for k, v in medal_names.most_common(6)],
            "note": (
                f"{medal_seen} 位评论者佩戴本 UP 粉丝牌「{next(iter(medal_names), '')}」，占已知资料观众的 {_pct(medal_seen, profile_seen)}%"
                + (f"，其中 {medal_lv5} 人牌子 ≥10 级（长期铁粉）" if medal_lv5 else "")
                if medal_seen else ""
            ),
        },
        "decor": {
            "available": bool(pendant_counter) or nameplate_count > 0 or senior_count > 0,
            "pendants": [{"name": k, "count": v} for k, v in pendant_counter.most_common(5)],
            "pendant_count": sum(pendant_counter.values()),
            "nameplate_count": nameplate_count,
            "senior_count": senior_count,
        },
    }

    # ---------- ⑤ 文本洞察 ----------
    all_text = [c["content"] for c in comments] + [d["content"] for d in danmaku]
    questions = [c for c in comments if QUESTION_RE.search(c["content"])]
    c_labels = [sentiment.classify(c["content"])[0] for c in comments]
    d_labels = [sentiment.classify(d["content"])[0] for d in danmaku]
    text = {
        "top_words": _top_words(all_text, 20),
        "top_emotes": [{"name": k, "count": v} for k, v in Counter(m.group(1) for x in all_text for m in EMOTE_RE.finditer(x)).most_common(8)],
        "question_ratio": _pct(len(questions), total_c),
        "top_questions": [
            {"content": c["content"][:80], "like_count": c["like_count"], "author_name": c["author_name"]}
            for c in sorted(questions, key=lambda x: -x["like_count"])[:5]
        ],
        "sentiment_compare": {
            "comments": {"pos": c_labels.count(1), "neu": c_labels.count(0), "neg": c_labels.count(-1)},
            "danmaku": {"pos": d_labels.count(1), "neu": d_labels.count(0), "neg": d_labels.count(-1)},
        },
    }

    # ---------- ⑥ 讨论深度 ----------
    discussed = [c for c in comments if (c.get("reply_count") or 0) > 0]
    dist = {"0": 0, "1-5": 0, "6-20": 0, "20+": 0}
    for c in comments:
        n = c.get("reply_count") or 0
        dist["0" if n == 0 else "1-5" if n <= 5 else "6-20" if n <= 20 else "20+"] += 1
    discussion = {
        "avg_replies": round(sum(c.get("reply_count") or 0 for c in comments) / total_c, 2) if total_c else 0,
        "dist": dist,
        "top_discussed": [
            {"content": c["content"][:80], "author_name": c["author_name"], "reply_count": c["reply_count"], "like_count": c["like_count"]}
            for c in sorted(discussed, key=lambda x: -x["reply_count"])[:5]
        ],
    }

    # ---------- ⑦ 健康度 ----------
    flags: list[str] = []
    like_rate = engagement["like_rate"]
    if play:
        if like_rate < 0.5:
            flags.append(f"点赞率仅 {like_rate}%（<0.5%），可能标题引流严重或内容与预期不符")
        elif like_rate > 15:
            flags.append(f"点赞率 {like_rate}% 异常高，请人工核对数据真实性")
        if engagement["coin_rate"] > 5:
            flags.append(f"投币率 {engagement['coin_rate']}% 远超常规（B站强认可信号，内容质量极高）")
    growth = None
    if len(snapshots) >= 2:
        a, b = snapshots[-2], snapshots[-1]
        days = "N/A"
        try:
            da = datetime.fromisoformat(a["date"]).date()
            db = datetime.fromisoformat(b["date"]).date()
            days = (db - da).days
        except (ValueError, KeyError, TypeError):
            pass
        growth = {
            "days": days,
            "play_delta_pct": round((b["play"] - a["play"]) / a["play"] * 100, 2) if a.get("play") else None,
            "like_delta_pct": round((b["like"] - a["like"]) / a["like"] * 100, 2) if a.get("like") else None,
        }
    health = {"like_rate": like_rate, "flags": flags, "growth": growth}

    # ---------- ⑧ 弹幕样式与真实发送节奏 ----------
    # offset_ms 是弹幕出现在视频里的位置，sent_unix 才是观众真正按下发送的时刻——两者结合才能看出
    # 「弹幕是发布当天刷的，还是后来补的」「高能点是打卡还是实时反应」。
    mode_counter: Counter[str] = Counter()
    pool_counter: Counter[str] = Counter()
    color_counter: Counter[int] = Counter()
    styled = 0
    colored = 0
    sent_buckets: Counter[str] = Counter()
    sent_day_counter: Counter[str] = Counter()
    sent_total = 0
    pub_ts: float | None = None
    try:
        pub_ts = datetime.fromisoformat(work.get("published_at") or "").replace(tzinfo=timezone.utc).timestamp() if work.get("published_at") else None
    except ValueError:
        pub_ts = None
    for d in danmaku:
        if d.get("mode") is not None:
            styled += 1
            mode_counter[DANMAKU_MODE_NAMES.get(d["mode"], f"模式{d['mode']}")] += 1
            pool_counter[DANMAKU_POOL_NAMES.get(d.get("pool"), "其他")] += 1
            color = d.get("color")
            if color not in (None, 16777215):
                colored += 1
                color_counter[int(color)] += 1
        ts = d.get("sent_unix")
        if ts:
            sent_total += 1
            if pub_ts:
                days = max(0, (int(ts) - pub_ts) // 86400)
                sent_buckets["发布当天" if days == 0 else "1-7 天" if days <= 7 else "8-30 天" if days <= 30 else "30 天后"] += 1
            sent_day_counter[datetime.fromtimestamp(int(ts), tz=timezone.utc).astimezone(_CN_TZ).strftime("%Y-%m-%d")] += 1
    style_note = ""
    if styled:
        top_mode = mode_counter.most_common(1)[0]
        style_note = f"{top_mode[1] / styled * 100:.0f}% 是{top_mode[0]}弹幕"
        if colored:
            style_note += f"，彩色弹幕占 {_pct(colored, styled)}%"
        if pool_counter.get("字幕"):
            style_note += f"，字幕弹幕 {pool_counter['字幕']} 条"
    if sent_total and sent_buckets:
        total_b = sum(sent_buckets.values())
        style_note += ("；" if style_note else "") + f"{_pct(sent_buckets.get('发布当天', 0), total_b)}% 的弹幕在视频发布当天发送"
    danmaku_style = {
        "available": styled > 0,
        "styled_count": styled,
        "mode_dist": [{"name": k, "count": v} for k, v in mode_counter.most_common()],
        "pool_dist": [{"name": k, "count": v} for k, v in pool_counter.most_common()],
        "colored_ratio": _pct(colored, styled) if styled else None,
        "top_colors": [{"hex": f"#{c:06X}", "count": n} for c, n in color_counter.most_common(5)],
        "send_buckets": [{"name": k, "count": sent_buckets.get(k, 0)} for k in ("发布当天", "1-7 天", "8-30 天", "30 天后")],
        "send_days": [{"bucket": k, "count": v} for k, v in sorted(sent_day_counter.items())],
        "send_total": sent_total,
        "note": style_note,
    }

    return {
        "engagement": engagement,
        "danmaku_energy": {"peaks": peaks, "first30_share": first30_share, "head_vs_avg": head_vs_avg},
        "lifecycle": lifecycle,
        "audience": {**audience, "profile": build_audience_profile(audience, baseline)},
        "text": text,
        "discussion": discussion,
        "health": health,
        "danmaku_style": danmaku_style,
        "meta": {"comment_count": total_c, "danmaku_count": total_d, "snapshot_count": len(snapshots)},
    }
