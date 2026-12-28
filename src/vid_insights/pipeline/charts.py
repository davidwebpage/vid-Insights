"""报告图表（纯内联 SVG，零外部依赖、离线可用、可打印）。

每个函数返回一段 SVG/HTML 字符串；空数据返回空字符串，模板用 {% if %} 包裹即可。
配色与看板一致：松绿主色 / 正面绿 / 负面红 / 中性琥珀 / 信息蓝。
"""

from __future__ import annotations

from html import escape

POS = "#1f8a5b"
NEU = "#b58a2b"
NEG = "#c0392b"
ACCENT = "#1f6b58"
ACCENT_SOFT = "#e2efe9"
MUTED = "#9a968c"
INFO = "#2a6aa8"
INK = "#1a1a1c"
INK_2 = "#403f45"
LINE = "#e4e0d4"
PAPER_2 = "#efece3"


def _e(text) -> str:
    return escape(str(text if text is not None else ""), quote=True)


def _fmt(n) -> str:
    try:
        return f"{int(n):,}"
    except Exception:
        return str(n)


# ---------------------------------------------------------------------------
# 1) 情绪分布：环形图（donut）
# ---------------------------------------------------------------------------
def sentiment_donut(pos: int, neu: int, neg: int, size: int = 176) -> str:
    total = pos + neu + neg
    if total <= 0:
        return ""
    r = 62
    cx = cy = size / 2
    circ = 2 * 3.141592653589793 * r
    segs = [(pos, POS, "正面"), (neu, NEU, "中性"), (neg, NEG, "负面")]
    parts = []
    offset = 0.0
    for count, color, _label in segs:
        if count <= 0:
            continue
        frac = count / total
        dash = frac * circ
        parts.append(
            f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="none" stroke="{color}" stroke-width="22" '
            f'stroke-dasharray="{dash:.2f} {circ - dash:.2f}" stroke-dashoffset="{-offset:.2f}" '
            f'transform="rotate(-90 {cx} {cy})"><title>{_e(_label)} {count} 条（{frac * 100:.1f}%）</title></circle>'
        )
        offset += dash
    center = (
        f'<text x="{cx}" y="{cy - 2}" text-anchor="middle" font-size="24" font-weight="700" fill="{INK}">{_fmt(total)}</text>'
        f'<text x="{cx}" y="{cy + 17}" text-anchor="middle" font-size="11.5" fill="{INK_2}">条评论</text>'
    )
    svg = (
        f'<svg viewBox="0 0 {size} {size}" width="{size}" height="{size}" role="img" aria-label="情绪分布环形图">'
        f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="none" stroke="{PAPER_2}" stroke-width="22"/>'
        + "".join(parts)
        + center
        + "</svg>"
    )
    legend = "".join(
        f'<span class="lg"><i style="background:{c}"></i>{_e(l)} <b>{_fmt(n)}</b>（{n / total * 100:.1f}%）</span>'
        for n, c, l in segs
    )
    return f'<div class="chart-donut">{svg}<div class="lg-col">{legend}</div></div>'


# ---------------------------------------------------------------------------
# 2) 覆盖率：平台计数 vs 接口可枚举 堆叠条
# ---------------------------------------------------------------------------
def coverage_bar(cov: dict) -> str:
    if not cov:
        return ""
    platform = int(cov.get("platform_total") or 0)
    enum = int(cov.get("enumerable") or 0)
    gap = int(cov.get("unreachable") or 0)
    if platform <= 0:
        platform = enum + gap
    if platform <= 0:
        return ""
    enum_pct = enum / platform * 100
    gap_pct = max(0.0, 100 - enum_pct)
    ratio = cov.get("coverage_ratio")
    bar = (
        f'<div class="covbar" role="img" aria-label="评论覆盖率：接口可枚举 {enum_pct:.0f}%">'
        f'<div class="covbar-seg enum" style="width:{enum_pct:.1f}%" title="接口可枚举 {enum} 条"><span>{_fmt(enum)}</span></div>'
        + (
            f'<div class="covbar-seg gap" style="width:{gap_pct:.1f}%" title="平台折叠/仅 App 可见/已过滤 {gap} 条"><span>{_fmt(gap)}</span></div>'
            if gap > 0
            else ""
        )
        + "</div>"
    )
    legend = (
        f'<div class="covbar-lg">'
        f'<span><i style="background:{ACCENT}"></i>接口可枚举 {_fmt(enum)} 条（{enum_pct:.1f}%）</span>'
        + (f'<span><i class="hatch"></i>平台折叠/仅 App 可见 {_fmt(gap)} 条（{gap_pct:.1f}%）</span>' if gap > 0 else "")
        + f'<span class="muted">平台计数 {_fmt(platform)} 条</span></div>'
    )
    return f'<div class="chart-cov">{bar}{legend}</div>'


# ---------------------------------------------------------------------------
# 3) 主题分布：水平条形（按主题条数，颜色=情绪）
# ---------------------------------------------------------------------------
def theme_bars(themes: list[dict]) -> str:
    if not themes:
        return ""
    colors = {"正面": POS, "中性": NEU, "负面": NEG}
    rows = []
    max_n = max([int(t.get("count") or 0) for t in themes] + [1])
    for i, t in enumerate(themes, 1):
        n = int(t.get("count") or 0)
        color = colors.get(t.get("sentiment"), NEU)
        w = max(2.0, n / max_n * 100)
        rows.append(
            f'<div class="hbar-row"><span class="hbar-rank num">{i:02d}</span>'
            f'<span class="hbar-label" title="{_e(t.get("title"))}">{_e(t.get("title"))}</span>'
            f'<span class="hbar-track"><span class="hbar-fill" style="width:{w:.1f}%;background:{color}"></span></span>'
            f'<span class="hbar-val num">{_fmt(n)} 条</span></div>'
        )
    return '<div class="chart-hbars">' + "".join(rows) + "</div>"


# ---------------------------------------------------------------------------
# 4) 讨论面分布：正/中/负 堆叠条
# ---------------------------------------------------------------------------
def aspect_stacked(rows: list[dict]) -> str:
    if not rows:
        return ""
    max_n = max([int(r.get("count") or 0) for r in rows] + [1])
    out = []
    for r in rows:
        n = int(r.get("count") or 0)
        p, nu, ng = int(r.get("pos") or 0), int(r.get("neu") or 0), int(r.get("neg") or 0)
        denom = max(p + nu + ng, 1)
        w = max(3.0, n / max_n * 100)
        segs = []
        for cnt, color, label in ((p, POS, "正面"), (nu, NEU, "中性"), (ng, NEG, "负面")):
            if cnt <= 0:
                continue
            segs.append(
                f'<span class="stack-seg" style="width:{cnt / denom * 100:.1f}%;background:{color}" title="{label} {cnt} 条"></span>'
            )
        words = "、".join(r.get("top_words") or [])
        out.append(
            f'<div class="hbar-row aspect"><span class="hbar-label" title="{_e(r.get("name"))}">{_e(r.get("name"))}</span>'
            f'<span class="hbar-track stack" style="width:{w:.1f}%">{"".join(segs)}</span>'
            f'<span class="hbar-val num">{_fmt(n)} 条 · {r.get("share", 0)}%</span>'
            + (f'<span class="hbar-words" title="高频词">{_e(words)}</span>' if words else "")
            + "</div>"
        )
    legend = (
        f'<div class="covbar-lg stack-lg"><span><i style="background:{POS}"></i>正面</span>'
        f'<span><i style="background:{NEU}"></i>中性</span><span><i style="background:{NEG}"></i>负面</span>'
        f'<span class="muted">条长按该维度命中条数等比；色段=情绪构成</span></div>'
    )
    return '<div class="chart-hbars aspect-chart">' + "".join(out) + legend + "</div>"


# ---------------------------------------------------------------------------
# 5) 评论量按天：柱状图
# ---------------------------------------------------------------------------
def daily_bars(rows: list[dict]) -> str:
    if not rows:
        return ""
    max_n = max([int(r.get("count") or 0) for r in rows] + [1])
    W, H, PAD_B, PAD_T = 560, 132, 22, 14
    n = len(rows)
    slot = W / n
    bw = max(6.0, min(34.0, slot * 0.56))
    bars = []
    for i, r in enumerate(rows):
        c = int(r.get("count") or 0)
        h = max(2.0, c / max_n * (H - PAD_B - PAD_T))
        x = i * slot + (slot - bw) / 2
        y = H - PAD_B - h
        label = str(r.get("date") or "")[5:] or "—"
        bars.append(
            f'<rect x="{x:.1f}" y="{y:.1f}" width="{bw:.1f}" height="{h:.1f}" rx="3" fill="{ACCENT}" opacity=".88">'
            f'<title>{_e(r.get("date"))}：{c} 条</title></rect>'
        )
        if c > 0:
            bars.append(f'<text x="{x + bw / 2:.1f}" y="{y - 4:.1f}" text-anchor="middle" font-size="10" fill="{INK_2}">{c}</text>')
        # 日期标签（最多显示 8 个，避免拥挤）
        step = max(1, (n + 7) // 8)
        if i % step == 0:
            bars.append(f'<text x="{x + bw / 2:.1f}" y="{H - 6}" text-anchor="middle" font-size="10" fill="{MUTED}">{_e(label)}</text>')
    return (
        f'<div class="chart-svg"><svg viewBox="0 0 {W} {H}" width="100%" role="img" aria-label="评论量按天分布柱状图">'
        f'<line x1="0" y1="{H - PAD_B}" x2="{W}" y2="{H - PAD_B}" stroke="{LINE}" stroke-width="1"/>'
        + "".join(bars)
        + "</svg></div>"
    )


# ---------------------------------------------------------------------------
# 6) 弹幕热度分布：按视频进度 10 桶柱状图（峰值高亮）
# ---------------------------------------------------------------------------
def danmaku_bars(rows: list[dict]) -> str:
    if not rows:
        return ""
    counts = [int(r.get("count") or 0) for r in rows]
    max_n = max(counts + [1])
    peak_i = counts.index(max(counts)) if counts else -1
    W, H, PAD_B, PAD_T = 560, 132, 24, 14
    n = len(rows)
    slot = W / n
    bw = max(8.0, min(40.0, slot * 0.62))
    bars = []
    for i, r in enumerate(rows):
        c = counts[i]
        h = max(1.5, c / max_n * (H - PAD_B - PAD_T))
        x = i * slot + (slot - bw) / 2
        y = H - PAD_B - h
        is_peak = i == peak_i and c > 0
        color = INFO if not is_peak else ACCENT
        bars.append(
            f'<rect x="{x:.1f}" y="{y:.1f}" width="{bw:.1f}" height="{h:.1f}" rx="3" fill="{color}" opacity="{".95" if is_peak else ".72"}">'
            f'<title>{_e(r.get("range"))}：{c} 条</title></rect>'
        )
        if c > 0:
            bars.append(f'<text x="{x + bw / 2:.1f}" y="{y - 4:.1f}" text-anchor="middle" font-size="10" fill="{INK_2}">{c}</text>')
        bars.append(f'<text x="{x + bw / 2:.1f}" y="{H - 7}" text-anchor="middle" font-size="10" fill="{MUTED}">{_e(r.get("range"))}</text>')
    peak_note = f'<span class="muted">峰值在 {_e(rows[peak_i].get("range"))}（{counts[peak_i]} 条）</span>' if peak_i >= 0 and counts[peak_i] > 0 else ""
    return (
        f'<div class="chart-svg"><svg viewBox="0 0 {W} {H}" width="100%" role="img" aria-label="弹幕热度分布柱状图">'
        f'<line x1="0" y1="{H - PAD_B}" x2="{W}" y2="{H - PAD_B}" stroke="{LINE}" stroke-width="1"/>'
        + "".join(bars)
        + f"</svg></div>{peak_note}"
    )


# ---------------------------------------------------------------------------
# 7) 高赞评论：点赞数水平条
# ---------------------------------------------------------------------------
def top_comment_bars(items: list[dict]) -> str:
    if not items:
        return ""
    max_like = max([int(c.get("like_count") or 0) for c in items] + [1])
    rows = []
    for c in items[:5]:
        n = int(c.get("like_count") or 0)
        w = max(2.0, n / max_like * 100)
        rows.append(
            f'<div class="hbar-row top"><span class="hbar-label clip" title="{_e(c.get("content"))}">{_e(str(c.get("content") or "")[:42])}</span>'
            f'<span class="hbar-track"><span class="hbar-fill" style="width:{w:.1f}%;background:{INFO}"></span></span>'
            f'<span class="hbar-val num">{_fmt(n)} 赞</span></div>'
        )
    return '<div class="chart-hbars">' + "".join(rows) + "</div>"


# ---------------------------------------------------------------------------
# 8) 弹幕时间轴密度曲线（YouTube「Most Replayed」风格：面积曲线 + 峰值标记）
# ---------------------------------------------------------------------------
def danmaku_timeline(timeline: list[dict], peak_s: int | None, duration_s: int = 0) -> str:
    """timeline: [{"start_s": 0, "count": 12, "level": 80}, ...]；只展示密度，不做峰值跳转。"""
    if not timeline or not any(int(r.get("count") or 0) > 0 for r in timeline):
        return ""
    counts = [int(r.get("count") or 0) for r in timeline]
    peak = max(counts) or 1
    peak_i = counts.index(peak)
    W, H, PAD_B, PAD_T = 720, 96, 20, 12
    n = len(timeline)
    step = W / max(n - 1, 1)

    def xy(i):
        return (i * step, H - PAD_B - (counts[i] / peak) * (H - PAD_B - PAD_T))

    pts = [xy(i) for i in range(n)]
    line = " ".join(f"{x:.1f},{y:.1f}" for x, y in pts)
    area = f"0,{H - PAD_B} " + line + f" {W:.1f},{H - PAD_B}"
    px, py = pts[peak_i]
    peak_time = peak_i * 10
    mm, ss = divmod(peak_time, 60)
    # 时间轴刻度（0 / 25% / 50% / 75% / 100% 位置）
    ticks = []
    if duration_s > 0:
        for frac in (0, 0.25, 0.5, 0.75, 1.0):
            t = int(duration_s * frac)
            x = min(W - 18, max(18, (t / max(duration_s, 1)) * W))
            anchor = "start" if frac == 0 else ("end" if frac == 1.0 else "middle")
            m, s = divmod(t, 60)
            ticks.append(f'<text x="{x:.1f}" y="{H - 4}" text-anchor="{anchor}" font-size="10" fill="{MUTED}">{m}:{s:02d}</text>')
    peak_dot = (
        f'<circle cx="{px:.1f}" cy="{py:.1f}" r="4.5" fill="{ACCENT}" stroke="#fff" stroke-width="1.5"/>'
        f'<text x="{min(W - 40, max(40, px)):.1f}" y="{max(10, py - 8):.1f}" text-anchor="middle" font-size="10.5" font-weight="600" fill="{ACCENT}">'
        f'峰值 {mm}:{ss:02d} · {peak} 条</text>'
    )
    svg = (
        f'<svg viewBox="0 0 {W} {H}" width="100%" role="img" aria-label="弹幕时间轴密度曲线，峰值在 {mm}:{ss:02d}">'
        f'<defs><linearGradient id="dmGrad" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="{ACCENT}" stop-opacity=".32"/><stop offset="100%" stop-color="{ACCENT}" stop-opacity=".02"/></linearGradient></defs>'
        f'<line x1="0" y1="{H - PAD_B}" x2="{W}" y2="{H - PAD_B}" stroke="{LINE}" stroke-width="1"/>'
        f'<polygon points="{area}" fill="url(#dmGrad)"/>'
        f'<polyline points="{line}" fill="none" stroke="{ACCENT}" stroke-width="2" stroke-linejoin="round"/>'
        + peak_dot
        + "".join(ticks)
        + "</svg>"
    )
    return f'<div class="chart-timeline">{svg}<div class="covbar-lg"><span class="muted">每 10 秒窗口弹幕密度</span></div></div>'


# ---------------------------------------------------------------------------
# 9) 关键词 Top10 水平条（BCV 风格，按高频词）
# ---------------------------------------------------------------------------
def keyword_bars(words: list[str], title: str = "高频词 Top10") -> str:
    if not words:
        return ""
    top = [w for w in words if isinstance(w, str)][:10]
    return '<div class="kw-cloud">' + "".join(f'<span class="kw-chip">{_e(w)}</span>' for w in top) + "</div>"


# ---------------------------------------------------------------------------
# 10) 评论 vs 弹幕 情感对比（分组水平条）
# ---------------------------------------------------------------------------
def sentiment_compare(c_comments: dict | None, c_danmaku: dict | None) -> str:
    if not c_comments or not c_danmaku:
        return ""
    labels = [("正面", POS), ("中性", NEU), ("负面", NEG)]
    rows = []
    for label, color in labels:
        cv = int(c_comments.get(label.lower().replace("正面", "pos").replace("中性", "neu").replace("负面", "neg"), 0) or 0)
        dv = int(c_danmaku.get(label.lower().replace("正面", "pos").replace("中性", "neu").replace("负面", "neg"), 0) or 0)
        rows.append((label, color, cv, dv))
    mx = max([r[2] for r in rows] + [r[3] for r in rows] + [1])
    out = []
    for label, color, cv, dv in rows:
        out.append(
            f'<div class="ch-hb-row"><span class="ch-hb-label" style="width:46px">{label}</span>'
            f'<span class="ch-hb-track"><span class="ch-hb-fill" style="width:{cv / mx * 100:.1f}%;background:{color}"></span></span>'
            f'<span class="ch-hb-val num" style="width:60px">评论 {cv}</span>'
            f'<span class="ch-hb-track"><span class="ch-hb-fill" style="width:{dv / mx * 100:.1f}%;background:{color};opacity:.55"></span></span>'
            f'<span class="ch-hb-val num" style="width:60px">弹幕 {dv}</span></div>'
        )
    return '<div class="chart-hbars">' + "".join(out) + "</div>"
