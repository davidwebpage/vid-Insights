"""LLM 客户端（OpenAI 兼容接口）与 LLM 版主题归纳。未配置 key 时上层自动降级为规则版。"""

from __future__ import annotations

import json
import re
import time

import httpx

from ..settings import Settings

# 只允许使用这两个模型（用户指定）
ALLOWED_MODELS = ("Qwen/Qwen3.5-4B", "Qwen/Qwen3-8B", "sensenova-6.9-flash")

SYSTEM_PROMPT = (
    "你是视频反馈分析助手。根据给定评论，归纳出观众反馈的主题。"
    "只输出一个 JSON 对象，格式："
    '{"themes":[{"title":"主题名","sentiment":"正面|中性|负面","summary":"两句话概括","comment_ids":["引用的评论ID"],"count":该主题覆盖的评论条数}],'
    '"overall":"一段总体结论与建议"}。'
    "要求：3-6 个主题；comment_ids 只能从输入的 id 里选，每个主题最多 8 个，必须选最能代表该主题的；"
    "count 必须约等于输入中属于该主题的评论条数（同一批内每条评论只归入一个最贴切的主题）；"
    "如果输入是「已有主题目录 + 一批新评论」，已有主题能覆盖的直接用原编号（id）与原标题，只有确实无法归入时才新建主题并给 id 为 null；"
    "视频简介、标签、章节、内容摘要是背景信息，只用于理解评论所指，绝不能当作观众反馈或引用；"
    "不要输出 JSON 以外的任何文字。"
)

BATCH_MAX = 120          # 每批最多送入模型的评论条数
BATCH_CHAR_BUDGET = 9000  # 每批评论正文的总字符预算（超出按点赞高者优先纳入）


class LLMNotConfigured(Exception):
    pass


def llm_available(settings: Settings) -> bool:
    return bool(settings.llm_api_key and settings.llm_base_url and settings.llm_model)


# 进程级限速器：服务商按 RPM 计费限制（实测 Qwen3-8B 约 8-10 RPM），
# 多轮 Agent / 多个请求并发打过去会瞬间烧完额度。全局串行 + 最小间隔（默认 8s，可用 VID_INSIGHTS_LLM_MIN_INTERVAL 调整）。
# 用锁保证多线程并发时也严格串行，避免两次调用同时绕过间隔。
import threading as _threading

_LLM_MIN_INTERVAL = 8.0
_llm_last_call = [0.0]
_llm_throttle_lock = _threading.Lock()


def _llm_throttle(min_interval: float | None = None) -> None:
    interval = float(min_interval) if min_interval is not None else _LLM_MIN_INTERVAL
    with _llm_throttle_lock:
        wait = interval - (time.monotonic() - _llm_last_call[0])
        if wait > 0:
            time.sleep(wait)
        _llm_last_call[0] = time.monotonic()


def chat(settings: Settings, messages: list[dict], max_tokens: int = 1500, model: str | None = None, retries: int = 3) -> tuple[str, dict]:
    if not llm_available(settings):
        raise LLMNotConfigured("未配置 LLM（.env 里的 VID_INSIGHTS_LLM_* 三项）")
    model = model or settings.llm_model
    if model not in ALLOWED_MODELS:
        raise ValueError(f"不允许的模型 {model}，可选：{' / '.join(ALLOWED_MODELS)}")
    payload = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": 0.3,
        # Qwen3 系列是混合思考模型：关闭思考，输出更快更省且内容直接可解析
        "enable_thinking": False,
        # sensenova 混合思考模型的关闭参数（不识别的参数网关会忽略）
        "thinking": {"type": "disabled"},
        "top_p": 0.95,
    }
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        _llm_throttle(getattr(settings, "llm_min_interval", None))
        if attempt:
            # 限流退避：5s、15s、30s（服务商 RPM 额度恢复需要时间）
            time.sleep(20.0 * attempt)
        try:
            resp = httpx.post(
                f"{settings.llm_base_url.rstrip('/')}/chat/completions",
                headers={"Authorization": f"Bearer {settings.llm_api_key}"},
                json=payload,
                timeout=60.0,
            )
            # 429/5xx 属于可重试错误；4xx 参数错误重试无意义
            if resp.status_code in (429, 500, 502, 503, 504):
                body_snippet = ""
                try:
                    body_snippet = resp.json().get("message", "")[:120]
                except Exception:
                    body_snippet = resp.text[:120]
                last_exc = RuntimeError(f"HTTP {resp.status_code}（服务限流或暂时不可用）{body_snippet}")
                continue
            resp.raise_for_status()
            body = resp.json()
            msg = body["choices"][0].get("message") or {}
            text = msg.get("content")
            if not text or not str(text).strip():
                # 混合思考模型（如 sensenova）可能把 token 全耗在 reasoning 上：content 为空时
                # 从 reasoning 里兜底提取 JSON；再不行视为失败走重试。
                reasoning = str(msg.get("reasoning") or "")
                match = re.search(r"\{[\s\S]*\}", reasoning)
                text = match.group(0) if match else ""
            if not text or not str(text).strip():
                raise ValueError("模型返回 content 为空（reasoning 占满 token）")
            return text, body.get("usage") or {}
        except httpx.TimeoutException as exc:
            last_exc = exc
            continue
        except httpx.HTTPStatusError:
            raise
    raise last_exc or RuntimeError("LLM 调用失败")


def _call_json(settings: Settings, messages: list[dict], max_tokens: int, model: str | None, trace=None, parent=None, label: str = "", ctx: dict | None = None) -> tuple[dict, dict, str]:
    """一次结构化 LLM 调用（含 Trace 埋点），返回 (parsed_dict, usage, raw_text)。

    ctx: 批次上下文（batch/total/comments），让 Trace 里每次调用可辨识——
    「LLM 归纳批次 3/25 · 120 条评论 · 7912 tokens」而不是 25 张一模一样的「调用模型」。
    """
    model_name = model or settings.llm_model
    n_call = trace.begin("llm.call", kind="llm", parent=parent, attrs={"model": model_name, "endpoint": "/chat/completions", "label": label, **(ctx or {})}) if trace else None
    t0 = time.monotonic()
    try:
        text, usage = chat(settings, messages, max_tokens=max_tokens, model=model)
    except Exception as exc:
        if trace:
            trace.end(n_call, status="failed", detail=str(exc)[:160], attrs={"latency_ms": int((time.monotonic() - t0) * 1000), "error": type(exc).__name__})
        raise
    if trace:
        tokens = usage.get('total_tokens', usage.get('prompt_tokens', 0) + usage.get('completion_tokens', 0))
        batch_bit = f"批次 {ctx['batch']}/{ctx['total']} · {ctx['comments']} 条评论 · " if ctx else ""
        trace.end(n_call, detail=f"{batch_bit}{tokens} tokens",
                  tokens_in=usage.get("prompt_tokens", 0), tokens_out=usage.get("completion_tokens", 0),
                  attrs={"latency_ms": int((time.monotonic() - t0) * 1000), "usage": usage})
    match = re.search(r"\{.*\}", text or "", re.DOTALL)
    if not match:
        raise ValueError(f"LLM 返回不是 JSON：{(text or '')[:200]}")
    return json.loads(match.group(0)), (usage or {}), text


def _comment_item(c: dict) -> dict:
    return {"id": c["comment_id"], "like": c["like_count"], "s": {1: "正", 0: "中", -1: "负"}[c["sentiment"]], "text": c["content"][:80]}


def _video_context_block(work: dict) -> str:
    """把视频侧背景（简介/标签/章节/字幕摘要）压缩成一段提示词，避免模型只看见评论而丢失语境。"""
    bits: list[str] = []
    desc = " ".join(str(work.get("desc") or "").split())
    if desc:
        bits.append("视频简介：" + desc[:240])
    tags = [str(t) for t in (work.get("tags") or []) if str(t).strip()]
    if tags:
        bits.append("视频标签：" + " / ".join(tags[:12]))
    chapters = [str(c.get("content") or "").strip() for c in (work.get("chapters") or []) if isinstance(c, dict)]
    chapters = [c for c in chapters if c]
    if chapters:
        bits.append("视频章节：" + " → ".join(chapters[:8]))
    summary = work.get("content_summary") or {}
    if isinstance(summary, dict) and summary.get("text"):
        bits.append("视频内容摘要：" + str(summary["text"])[:300])
    if not bits:
        return ""
    return "【视频内容背景｜仅帮助理解评论，不是观众反馈，禁止当作观点引用】\n" + "\n".join(bits) + "\n"


def _parse_themes(data: dict, known_ids: set[str], id_to_comment: dict[str, dict], catalog: dict | None = None) -> tuple[list[dict], dict[str, str]]:
    """解析模型返回的主题 → 统一结构；同时把 comment_ids 映射回真实评论。"""
    label = {"正面": "正面", "中性": "中性", "负面": "负面"}
    out: list[dict] = []
    id_map: dict[str, str] = {}
    for t in (data.get("themes") or [])[:12]:
        raw_ids = list(t.get("comment_ids") or [])
        # 兼容小模型把引用放进 ids / comments 字段的情况
        for alt in ("ids", "comments", "evidence", "references"):
            if not raw_ids and isinstance(t.get(alt), list):
                raw_ids = [x.get("comment_id") if isinstance(x, dict) else x for x in t.get(alt)]
        ids = [i for i in raw_ids if i in known_ids]
        # 只带可序列化的展示字段（cleaned 里可能含 datetime 等内部字段，不能直接入库为 JSON）
        refs = [
            {
                "comment_id": id_to_comment[i]["comment_id"],
                "author_name": id_to_comment[i].get("author_name", ""),
                "content": id_to_comment[i].get("content", ""),
                "like_count": id_to_comment[i].get("like_count", 0),
            }
            for i in ids[:8]
        ]
        for i in ids:
            id_map[i] = str(t.get("title", ""))
        tid = t.get("id")
        raw_title = str(t.get("title") or "").strip()
        # 防御小模型把评论 ID 当成主题名（纯数字或命中输入里的评论 id）：退回用摘要开头命名，避免出现「主题 = 327227111824」
        if not raw_title or raw_title in known_ids or raw_title.isdigit():
            base = str(t.get("summary") or "").strip().replace("\n", " ")
            raw_title = (base[:18] + "…") if base else f"主题 {len(out) + 1}"
        if tid is not None and catalog is not None and str(tid) in catalog:
            title, tkey, prev_count = catalog[str(tid)]["title"], str(tid), catalog[str(tid)]["count"]
        else:
            title, tkey, prev_count = raw_title, raw_title, 0
        try:
            cnt = int(t.get("count") or 0)
        except Exception:
            cnt = 0
        if cnt <= 0:
            cnt = max(len(ids), 1)
        out.append({"id": tkey, "title": title, "sentiment": label.get(t.get("sentiment"), "中性"), "summary": str(t.get("summary", "")), "count": cnt, "comments": refs})
    return out, id_map


def themes_from_llm(
    settings: Settings,
    work: dict,
    comments: list[dict],
    model: str | None = None,
    trace=None,
    parent: int | None = None,
    cancel_event=None,
) -> tuple[list[dict], str, dict]:
    """LLM 主题归纳：**全部清洗后的评论都参与**，超过单批预算时分批分析再合并。

    小样本（≤ BATCH_MAX 条且正文 ≤ BATCH_CHAR_BUDGET 字符）走一次调用直接出主题；
    大样本按「点赞/权重降序」切批，每批携带已有主题目录（稳定 id + 标题 + 累计条数），
    模型决定归入已有主题或新建主题；最后由代码按稳定 id 合并计数与引用，不另调模型。

    返回 (themes, overall, usage)；usage 里含 batches / sampled / total。
    cancel_event 置位时在下一批开始前抛 RuntimeError（合作式取消，不再继续花 Token）。
    """
    model_name = model or settings.llm_model
    total = len(comments)
    sampled = sorted(comments, key=lambda c: (c["like_count"], c["weight"]), reverse=True)
    # —— 分批：每批 ≤ BATCH_MAX 条且正文 ≤ BATCH_CHAR_BUDGET 字符 ——
    batches: list[list[dict]] = []
    cur: list[dict] = []
    cur_chars = 0
    for c in sampled:
        ln = len(c["content"][:80]) + 40
        if cur and (len(cur) >= BATCH_MAX or cur_chars + ln > BATCH_CHAR_BUDGET):
            batches.append(cur)
            cur, cur_chars = [], 0
        cur.append(c)
        cur_chars += ln
    if cur:
        batches.append(cur)
    direct = len(batches) == 1
    merged: dict[str, dict] = {}
    order: list[str] = []
    id_to_comment = {c["comment_id"]: c for c in sampled}
    usage_total = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    overall_parts: list[str] = []
    covered_ids: set[str] = set()
    catalog: dict[str, dict] = {}

    n_build = trace.begin("llm.build_prompt", kind="llm", parent=parent, attrs={"model": model_name, "sampled_comments": len(sampled), "total_comments": total, "batches": len(batches), "mode": "direct" if direct else "batch"}) if trace else None
    if trace:
        trace.end(n_build, detail=f"{total} 条评论分 {len(batches)} 批进入提示词（{sampled[0]['content'][:12] if sampled else ''}…）", attrs={"prompt_chars": sum(sum(len(c["content"][:80]) + 40 for c in b) for b in batches)})

    for bi, batch in enumerate(batches, 1):
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("报告主题归纳已取消（工具调用超时）")
        items = [_comment_item(c) for c in batch]
        if direct:
            user_content = (
                f"视频：《{work['title']}》（UP主：{work['author_name']}，时长 {work['duration_s']} 秒）\n"
                + _video_context_block(work)
                + f"评论 {len(items)} 条（JSON 数组，id 为评论ID）：\n{json.dumps(items, ensure_ascii=False)}"
                "\n请覆盖以上全部评论，输出 3-6 个主题。"
            )
        else:
            cat = [{"id": k, "title": v["title"], "count": v["count"]} for k, v in catalog.items()] if catalog else []
            user_content = (
                f"视频：《{work['title']}》（UP主：{work['author_name']}，时长 {work['duration_s']} 秒）\n"
                + _video_context_block(work)
                + f"【已有主题目录】（可为空；归入已有主题时用其 id 与标题）\n{json.dumps(cat, ensure_ascii=False)}"
                + "\n【本批新评论】（共 " + str(len(items)) + " 条；请覆盖每一条，归入已有主题或新建主题）：\n"
                + json.dumps(items, ensure_ascii=False)
            )
        try:
            data, usage, text = _call_json(settings, [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user_content}], 4000, model, trace, parent, label=f"batch {bi}/{len(batches)}", ctx={"batch": bi, "total": len(batches), "comments": len(items)})
        except Exception as exc:
            # 单批失败：小样本直接抛；多批则跳过该批并在结果里标出缺失
            if direct:
                raise
            if trace:
                n_fail = trace.begin("llm.batch_failed", kind="llm", parent=parent, attrs={"batch": bi, "error": type(exc).__name__, "message": str(exc)[:120]})
                trace.end(n_fail, status="failed", detail=f"第 {bi}/{len(batches)} 批失败：{str(exc)[:80]}")
            continue
        for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
            usage_total[k] = usage_total.get(k, 0) + int(usage.get(k) or 0)
        themes, id_map = _parse_themes(data, set(id_to_comment), id_to_comment, catalog if not direct else None)
        if data.get("overall"):
            overall_parts.append(str(data["overall"]))
        # 合并：按稳定 key（已有主题 id 或 标题）累计
        batch_count = 0
        for t in themes:
            key = t["id"]
            if key not in merged:
                merged[key] = {"id": key, "title": t["title"], "sentiment": t["sentiment"], "summary": t["summary"], "count": 0, "comments": []}
                order.append(key)
                catalog[key] = {"id": key, "title": t["title"], "count": 0}
            m = merged[key]
            m["count"] += max(0, int(t["count"] or 0))
            if t["comments"]:
                # 每批最多保留 3 条代表引用，避免同一主题挂太多低赞评论
                for ref in t["comments"][:3]:
                    if all(x["comment_id"] != ref["comment_id"] for x in m["comments"]):
                        m["comments"].append(ref)
            if catalog.get(key) is not None:
                catalog[key]["count"] = m["count"]
            batch_count += t["count"]
        # 本批被模型用到的评论 id 计入覆盖
        for cid in id_map:
            covered_ids.add(cid)
        if trace:
            _ = batch_count

    themes_out = [merged[k] for k in order if merged[k]["count"] > 0 or merged[k]["comments"]]
    themes_out.sort(key=lambda t: t["count"], reverse=True)
    # 每条主题的引用最终最多 10 条（按赞排序）
    for t in themes_out:
        t["comments"] = sorted(t["comments"], key=lambda c: c.get("like_count", 0), reverse=True)[:10]
    # 多批时每批都会给一段总体结论：去重后最多保留两段各不相同且信息量足的（通常首批最完整）
    seen_overall: list[str] = []
    for part in overall_parts:
        part = str(part).strip()
        if part and part not in seen_overall:
            seen_overall.append(part)
    overall = "\n\n".join(seen_overall[:2])
    assigned = min(total, sum(int(t.get("count") or 0) for t in themes_out))
    usage_total["batches"] = len(batches)
    usage_total["sampled"] = len(sampled)
    usage_total["total"] = total
    usage_total["failed_batches"] = len(batches) - len(overall_parts) if not direct else 0
    usage_total["assigned"] = assigned
    if trace:
        n_fin = trace.begin("llm.merge", kind="llm", parent=parent, attrs={"batches": len(batches), "themes": len(themes_out), "assigned_comments": assigned, "total_comments": total, "failed_batches": usage_total["failed_batches"]})
        trace.end(n_fin, detail=f"{len(themes_out)} 个主题 · {len(batches)} 批 · 模型归类 {assigned}/{total} 条", attrs={"assigned_ratio": round(assigned / max(total, 1) * 100, 1)})
    return themes_out, overall, usage_total
