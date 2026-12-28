/* Trace Studio：执行图 / 原始节点 / 时间线 / 节点详情。
   数据来自 GET /api/trace/{run_id}（或本地导入的 JSONL），结构见 pipeline/trace.py 的 parse_trace。 */
(function () {
  "use strict";

  const VP = window.VidInsights;
  const { api, esc, fmt, when, bytes, icon, toast } = VP;
  const $ = (id) => document.getElementById(id);
  const SVGNS = "http://www.w3.org/2000/svg";

  const KINDS = {
    run: { label: "运行", icon: "pulse", color: "var(--k-run)" },
    adapter: { label: "平台采集", icon: "net", color: "var(--k-adapter)" },
    tool: { label: "工具调用", icon: "box", color: "var(--k-tool)" },
    llm: { label: "模型调用", icon: "spark", color: "var(--k-llm)" },
    db: { label: "数据库", icon: "db", color: "var(--k-db)" },
    pipeline: { label: "流水线", icon: "flow", color: "var(--k-pipeline)" },
    skill: { label: "Skill", icon: "book", color: "var(--k-skill)" },
    memory: { label: "记忆", icon: "mem", color: "var(--k-memory)" },
    step: { label: "步骤", icon: "box", color: "var(--k-step)" },
  };
  const NAME_LABELS = {
    "bilibili.fetch_work": "作品信息",
    "bilibili.fetch_wbi_keys": "WBI 密钥",
    "bilibili.fetch_comments": "一级评论",
    "bilibili.fetch_replies": "楼中楼回复",
    "bilibili.fetch_danmaku": "弹幕",
    "db.persist": "落库",
    "clean.dedupe_sentiment": "清洗去重 · 情感",
    "cluster.heuristic": "规则主题分桶",
    "llm.themes": "LLM 主题归纳",
    "llm.build_prompt": "构建提示词",
    "llm.call": "调用模型",
    "llm.parse": "解析返回",
    "report.verify_citations": "引用核验",
    "report.render": "报告渲染",
    "report.load_data": "加载数据",
    "report.save": "报告落库",
    "agent.intent": "意图识别",
    "agent.load_tools": "读取工具集",
    "agent.load_history": "载入历史上下文",
    "agent.think": "模型思考",
    "agent.answer": "结果交付",
    "agent.budget_stop": "预算中止",
    "agent.repeat_stop": "重复调用保护",
    "agent.compress": "上下文压缩",
    "agent.verify": "回答核验",
    "agent.context_stop": "上下文超限中止",
    "skill.route": "路由 Skill",
    "skill.load": "读取 Skill",
    "memory.recall": "召回长期记忆",
    "memory.write": "提取长期记忆",
    "tool.list_works": "作品列表",
    "tool.get_work_stats": "作品统计",
    "tool.search_comments": "搜索评论",
    "tool.get_danmaku": "弹幕样本",
    "tool.get_trend": "指标趋势",
    "tool.get_insights": "深度洞察摘要",
    "tool.generate_report": "生成分析报告",
    "tool.invalid": "无效工具调用",
  };
  const STATUS = {
    ok: { label: "成功", cls: "ok" },
    failed: { label: "失败", cls: "failed" },
    running: { label: "进行中", cls: "running" },
    skipped: { label: "已跳过", cls: "skipped" },
    cancelled: { label: "已取消", cls: "skipped" },
  };
  const RUN_STATUS = { cancelled: { label: "已取消", cls: "skipped" } };
  const ATTR_LABELS = {
    platform: "平台", rate_limit_s: "限速（秒）", max_comments: "评论上限", max_danmaku: "弹幕上限",
    reply_scope: "楼中楼范围", max_replies_per_comment: "每条主评论回复上限", bvid: "BV 号", aid: "aid", cid: "cid",
    endpoint: "接口", sort: "排序", author: "UP主", duration_s: "时长（秒）", stats: "作品统计",
    fetched: "抓取条数", with_replies: "含回复的主评论", unique_senders: "独立发送者", roots: "主评论 ID",
    roots_failed: "失败主评论数", tables: "写入表", work_pk: "作品 ID", comments_upserted: "upsert 评论",
    comments_new: "新增评论", danmaku_written: "写入弹幕", snapshot_date: "快照日期", reason: "原因",
    error_code: "错误码", retriable: "可重试", error: "错误类型", fallback: "降级", step: "步骤",
    buckets: "分桶", themes: "主题", citations: "引用数", usage: "用量", overall_chars: "结论字数",
    model: "模型", base_url: "接口地址", sampled_comments: "送入评论数", temperature: "温度", max_tokens: "最大输出",
    title: "标题", comments_in_db: "库内评论", danmaku_in_db: "库内弹幕", work_id: "作品 ID",
    valid_comment_ids: "有效评论 ID 数", citations_checked: "核验引用数", citations_dropped: "剔除引用数",
    themes_kept: "保留主题", outputs: "产出", md_path: "Markdown 路径", html_path: "HTML 路径",
    md_bytes: "Markdown 大小", html_bytes: "HTML 大小",
    requests: "HTTP 请求数", throttle_s: "限速等待（秒）", purpose: "用途",
    prompt_chars: "提示词字符", response_chars: "返回字符", latency_ms: "调用耗时",
    table: "数据表", alert: "预警", order: "读取顺序",
    thought: "思考", round: "轮次", rounds_left: "剩余轮次", tokens_left: "剩余 Token", forced: "强制作答",
    question: "提问", keywords: "命中关键词", matched_bv: "识别到 BV 号", bv_in_db: "BV 已入库",
    context_work_pk: "上下文作品", context_title: "上下文标题", tools: "可用工具", tools_chars: "工具集大小",
    max_rounds: "轮次上限", max_tokens_total: "Token 预算", action: "模型决定", result_rows: "返回行数",
    result_chars: "返回字符", answer_chars: "回答字数", rounds_used: "使用轮次", tool_calls: "工具调用记录",
    tokens_used: "累计 Token", history_messages: "上下文消息数", note: "说明",
    threshold: "路由阈值", catalog: "已注册 Skill", candidates: "候选与得分", selected: "选中的 Skill",
    skill: "Skill", version: "版本", triggers_hit: "命中触发词", source: "来源文件", skill_chars: "载入字符数",
    body_preview: "方法论预览", skills_loaded: "载入的 Skill", compressions: "压缩次数",
    query: "查询", scope: "召回范围", recalled: "召回条数", memories: "召回的长期记忆", extracted: "抽取结果",
    saved: "新写入记忆", duplicates_skipped: "去重跳过", rule: "写入规则",
    folded_messages: "折叠消息数", kept_messages: "保留原文消息数", before_messages: "压缩前消息数",
    after_messages: "压缩后消息数", removed_chars: "节省字符", digest_chars: "摘要字符", before_chars: "压缩前字符",
    compressed_chars_total: "累计节省字符", whitelisted: "Skill 白名单收窄", all_tools: "全部工具",
    prompt_chars: "系统提示字数", result_preview: "结果预览", history_turns: "携带历史消息数",
    decision: "决策", raw: "原始输出", retrying: "重试中", tool_not_allowed: "白名单拒绝",
    turns_total: "历史来回数", turns_folded: "折叠为摘要的来回", turns_kept_verbatim: "保留原文的来回",
    turns_dropped: "超出回看上限丢弃", messages_in: "传入历史消息数", messages_out: "带入上下文消息数",
    chars_in: "历史原始字符", chars_out: "带入上下文字符", est_tokens_out: "历史估算 Token",
    char_budget: "历史字符预算", token_budget: "历史 Token 预算", folded_preview: "折叠摘要预览",
    context_bytes: "上下文字节", context_max_bytes: "上下文字节上限", verify_status: "核验状态",
    attempts: "尝试次数", attempt: "第几次核验", issues: "问题", numbers_checked: "核对数字数",
    numbers_matched: "数字通过数", numbers_unmatched: "无法回溯的数字", quotes_checked: "核对引文数",
    quotes_unmatched: "无法回溯的引文", source_mentioned: "提到数据来源", evidence_tools: "证据工具",
  };

  const state = {
    runs: [],          // 执行记录（后端 + 本地导入）
    local: {},         // run_id -> {meta, nodes}（导入的）
    runId: null,
    trace: null,       // {meta, nodes}
    selected: 0,       // node_id；0 = 本次运行
    mode: "flow",      // flow | raw
    rel: "order",      // order | tree
    zoom: 1,
    loaded: false,
  };

  /* ---------- 格式化 ---------- */
  function fmtMs(ms) {
    if (ms == null) return "未提供";
    if (ms < 1000) return ms + " ms";
    if (ms < 60000) return (ms / 1000).toFixed(2) + " s";
    const m = Math.floor(ms / 60000);
    return m + " 分 " + ((ms % 60000) / 1000).toFixed(1) + " 秒";
  }
  const kindOf = (k) => KINDS[k] || KINDS.step;
  const titleOf = (n) => {
    if (n.isRoot) return "本次运行";
    if (n.isEnd) return "运行结束";
    if (n.name === "agent.think" && n.attrs && n.attrs.round) return `模型思考 · 第 ${n.attrs.round} 轮`;
    if (n.name === "skill.load") return n.attrs && n.attrs.title ? `读取 Skill · ${n.attrs.title}` : "读取 Skill";
    if (n.name && n.name.startsWith("tool.")) return "工具 · " + (NAME_LABELS[n.name] || n.name.slice(5));
    // LLM 分批调用：批次上下文进标题，25 张「调用模型」变成可辨识的「归纳批次 3/25」
    if (n.name === "llm.call" && n.attrs && n.attrs.batch && n.attrs.total) return `LLM 归纳批次 ${n.attrs.batch}/${n.attrs.total}`;
    if (n.name === "llm.batch_failed") return "LLM 批次失败";
    if (n.name === "llm.merge") return "合并批次结果";
    if (n.name === "llm.build_prompt") return "构建分批提示词";
    return NAME_LABELS[n.name] || n.name;
  };
  const statusOf = (s) => STATUS[s] || { label: s || "未知", cls: "skipped" };
  const tsMs = (iso) => {
    if (!iso) return null;
    const t = Date.parse(iso);
    return Number.isNaN(t) ? null : t;
  };
  const clip = (text, maxWidth) => {
    const s = String(text);
    let w = 0;
    for (let i = 0; i < s.length; i++) {
      w += s.charCodeAt(i) > 255 ? 14 : 7.6;
      if (w > maxWidth) return s.slice(0, Math.max(1, i)).trim() + "…";
    }
    return s;
  };
  async function copy(text, okMsg) {
    try {
      await navigator.clipboard.writeText(text);
      toast(okMsg || "已复制");
    } catch (e) {
      const ta = document.createElement("textarea");
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      ta.remove();
      toast(okMsg || "已复制");
    }
  }

  /* ---------- 本地 JSONL 解析（与后端 parse_trace 同逻辑） ---------- */
  function parseTraceText(text) {
    const meta = {};
    const nodes = [];
    const index = {};
    for (const line of String(text).split(/\r?\n/)) {
      if (!line.trim()) continue;
      let ev;
      try { ev = JSON.parse(line); } catch (e) { continue; }
      if (ev.type === "run_start") {
        Object.assign(meta, { run_id: ev.run_id, kind: ev.kind, started_at: ev.ts, ended_at: null, status: "running", note: "", tokens_in: 0, tokens_out: 0 });
      } else if (ev.type === "node_begin") {
        const n = {
          node_id: ev.node_id, parent: ev.parent ?? null, kind: ev.kind || "step", name: ev.name || "", detail: ev.detail || "",
          status: "running", ms: null, tokens_in: 0, tokens_out: 0, started_at: ev.ts, ended_at: null, attrs: Object.assign({}, ev.attrs || {}),
        };
        nodes.push(n);
        index[n.node_id] = n;
      } else if (ev.type === "node_end") {
        const n = index[ev.node_id];
        if (!n) continue;
        n.status = ev.status || "ok";
        n.ms = ev.ms ?? null;
        n.detail = ev.detail || n.detail || "";
        n.tokens_in = ev.tokens_in || 0;
        n.tokens_out = ev.tokens_out || 0;
        n.ended_at = ev.ts;
        Object.assign(n.attrs, ev.attrs || {});
      } else if (ev.type === "run_end") {
        Object.assign(meta, { status: ev.status, note: ev.note || "", tokens_in: ev.tokens_in || 0, tokens_out: ev.tokens_out || 0, ended_at: ev.ts });
      }
    }
    if (!meta.run_id) return null;
    const starts = nodes.map((n) => tsMs(n.started_at)).filter((t) => t != null);
    const ends = nodes.map((n) => tsMs(n.ended_at)).filter((t) => t != null);
    for (const n of nodes) {
      if (n.ms == null) {
        const s = tsMs(n.started_at), e = tsMs(n.ended_at);
        if (s != null && e != null) n.ms = Math.max(0, Math.round(e - s));
      }
    }
    const rs = tsMs(meta.started_at), re = tsMs(meta.ended_at);
    let duration = null;
    if (rs != null && re != null) duration = Math.max(0, Math.round(re - rs));
    else if (starts.length && ends.length) duration = Math.max(0, Math.round(Math.max(...ends) - Math.min(...starts)));
    else duration = nodes.filter((n) => n.parent == null).reduce((a, n) => a + (n.ms || 0), 0) || null;
    meta.duration_ms = duration;
    meta.node_count = nodes.length;
    return { meta, nodes };
  }

  /* ---------- 运行列表 ---------- */
  function kindLabel(kind) {
    return kind === "agent" ? "Agent" : kind === "ingest" ? "采集" : kind === "report" ? "报告" : kind === "summary" ? "摘要" : kind || "运行";
  }
  // run 类型 → KINDS 图标归类（本地导入的 run 也有 kind）
  function kindKey(r) {
    return r.kind === "agent" ? "step" : r.kind === "ingest" ? "adapter" : r.kind === "report" ? "pipeline" : "step";
  }
  function statusPill(status) {
    const s = RUN_STATUS[status] || statusOf(status);
    return `<span class="pill ${s.cls}">${esc(s.label)}</span>`;
  }

  async function loadRuns() {
    try {
      const remote = await api("/api/runs?limit=50");
      state.runs = remote;
    } catch (e) {
      state.runs = [];
      if (!Object.keys(state.local).length) toast(String(e.message || e), true);
    }
    renderRunOptions();
  }

  function allRuns() {
    const local = Object.values(state.local).map((t) => ({
      run_id: t.meta.run_id, kind: t.meta.kind, status: t.meta.status, started_at: t.meta.started_at,
      note: t.meta.note || "本地导入", tokens_in: t.meta.tokens_in, tokens_out: t.meta.tokens_out, local: true,
    }));
    const ids = new Set(local.map((r) => r.run_id));
    return local.concat(state.runs.filter((r) => !ids.has(r.run_id)));
  }

  function renderRunOptions() {
    const q = ($("runpick-search").value || "").trim().toLowerCase();
    const runs = allRuns().filter((r) => !q || r.run_id.toLowerCase().includes(q) || (r.note || "").toLowerCase().includes(q) || kindLabel(r.kind).includes(q));
    $("runpick-list").innerHTML = runs.length
      ? runs.map((r) => {
          const st = (r.status || "ok").toLowerCase();
          const tokens = (r.tokens_in || 0) + (r.tokens_out || 0);
          const meta = tokens ? `${fmt(tokens)} tok` : kindOf(kindKey(r)).label;
          // 旧格式 agent note（无「」前缀）没有记录问题，给个占位说明
          let note = r.note || "";
          if (r.kind === "agent" && !note.startsWith("「") && note) note = "（问题未记录）" + note;
          if (!note) note = "(无备注)";
          return `<button type="button" class="runopt ${r.run_id === state.runId ? "on" : ""}" data-run="${esc(r.run_id)}" role="option">
          <span class="row1">
            <span class="status ${st}" title="${esc(statusOf(st).label)}"></span>
            <span class="kind">${esc(kindLabel(r.kind))}</span>
            <span class="note" title="${esc(r.note || "")}">${esc(note)}</span>
            <span class="when">${esc((r.started_at || "").slice(5, 16).replace("T", " "))}</span>
          </span>
          <span class="row2">
            <span class="rid">${esc(r.run_id)}</span>
            <span class="meta">${esc(meta)}</span>
          </span>
        </button>`;
        }).join("")
      : `<p class="empty" style="padding:14px">没有匹配的执行记录</p>`;
    $("runpick-list").querySelectorAll(".runopt").forEach((b) => (b.onclick = () => {
      closePicker();
      selectRun(b.dataset.run);
    }));
  }

  function closePicker() { $("runpick-pop").hidden = true; }
  $("runpick-btn").onclick = (e) => {
    e.stopPropagation();
    const open = $("runpick-pop").hidden;
    $("runpick-pop").hidden = !open;
    if (open) { renderRunOptions(); $("runpick-search").focus(); }
  };
  $("runpick-search").oninput = renderRunOptions;
  document.addEventListener("click", (e) => { if (!e.target.closest("#runpick")) closePicker(); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") { closePicker(); $("api-pop").hidden = true; } });

  async function selectRun(runId) {
    if (!runId) return;
    try {
      const trace = state.local[runId] || (await api(`/api/trace/${encodeURIComponent(runId)}`));
      state.runId = runId;
      state.trace = trace;
      state.selected = 0;
      const r = allRuns().find((x) => x.run_id === runId);
      $("runpick-kind").textContent = kindLabel(trace.meta.kind) + " · " + runId.slice(-6);
      $("runpick-when").textContent = (trace.meta.started_at || r?.started_at || "").slice(5, 16).replace("T", " ");
      renderAll();
      try { sessionStorage.setItem("vp_trace_run", runId); } catch (e) {}
    } catch (e) {
      toast(`读取 Trace 失败：${e.message || e}`, true);
    }
  }

  /* ---------- 派生数据 ---------- */
  function ordered() {
    const t = state.trace;
    const nodes = t.nodes.slice().sort((a, b) => {
      const ta = tsMs(a.started_at), tb = tsMs(b.started_at);
      if (ta != null && tb != null && ta !== tb) return ta - tb;
      return a.node_id - b.node_id;
    });
    const root = {
      node_id: 0, parent: null, kind: "run", name: "agent.run", isRoot: true,
      detail: t.meta.note || "", status: t.meta.status || "ok", ms: t.meta.duration_ms,
      tokens_in: t.meta.tokens_in || 0, tokens_out: t.meta.tokens_out || 0,
      started_at: t.meta.started_at, ended_at: t.meta.ended_at, attrs: {},
    };
    return { root, nodes };
  }
  const byId = (id) => (id === 0 ? ordered().root : state.trace.nodes.find((n) => n.node_id === id));

  function layoutTiming(root, nodes) {
    // 有时间戳就按真实起止排布；否则按耗时顺序累加
    const base = tsMs(root.started_at) ?? Math.min(...nodes.map((n) => tsMs(n.started_at)).filter((t) => t != null), Infinity);
    let cursor = 0;
    const spans = new Map();
    let total = 0;
    for (const n of nodes) {
      const s = tsMs(n.started_at), e = tsMs(n.ended_at);
      let start, end;
      if (Number.isFinite(base) && s != null && e != null) {
        start = s - base;
        end = e - base;
      } else if (n.ms != null) {
        start = cursor;
        end = cursor + n.ms;
        cursor = end;
      } else {
        spans.set(n.node_id, null);
        continue;
      }
      spans.set(n.node_id, [Math.max(0, start), Math.max(start, end)]);
      total = Math.max(total, end);
    }
    const runTotal = root.ms != null ? Math.max(root.ms, total) : total;
    if (!Number.isFinite(runTotal) || runTotal <= 0) return { spans, total: 1, real: false };
    return { spans, total: runTotal, real: Number.isFinite(base) };
  }

  /* ---------- 渲染入口 ---------- */
  function renderAll() {
    if (!state.trace) return;
    renderKpis();
    renderRunInfo();
    renderGraph();
    renderRaw();
    renderTimeline();
    renderDrawer();
  }

  function renderKpis() {
    const m = state.trace.meta;
    const tokens = (m.tokens_in || 0) + (m.tokens_out || 0);
    $("trace-kpis").innerHTML = `
      <span class="k" title="运行自身记录的耗时；可能与所有节点覆盖的时间跨度不同">${icon("clock")}耗时 <b>${fmtMs(m.duration_ms)}</b></span>
      <span class="k">${icon("spark")}Token <b>${fmt(tokens)}</b></span>
      <span class="k">${icon("net")}节点 <b>${m.node_count}</b></span>
      ${statusPill(m.status)}`;
  }

  function renderRunInfo() {
    const m = state.trace.meta;
    const { nodes } = ordered();
    const counts = {};
    for (const n of nodes) counts[n.kind] = (counts[n.kind] || 0) + 1;
    $("runinfo").innerHTML = `
      <div class="kv"><div><span class="k">开始时间</span><span class="v num">${when(m.started_at)}</span></div><div><span class="k">结束时间</span><span class="v num">${when(m.ended_at)}</span></div></div>
      <div class="kv"><div><span class="k">run_id</span><span class="v mono">${esc(m.run_id)} <button class="link-btn" type="button" data-copy="${esc(m.run_id)}" title="复制">${icon("copy")}</button></span></div><div><span class="k">来源</span><span class="v">${esc(kindLabel(m.kind))}${state.local[m.run_id] ? " · 本地导入" : " · Vid Insights"}</span></div></div>
      <div class="kv"><div><span class="k">节点</span><span class="v num">${m.node_count} 个（${Object.entries(counts).map(([k, v]) => `${esc(kindOf(k).label)} ${v}`).join(" · ") || "—"}）</span></div><div><span class="k">Token</span><span class="v num">${fmt(m.tokens_in)} 入 / ${fmt(m.tokens_out)} 出</span></div></div>
      <div class="kv"><div><span class="k">备注</span><span class="v">${esc(m.note || "—")}</span></div><div><span class="k">状态</span><span class="v">${statusPill(m.status)}</span></div></div>`;
    $("runinfo").querySelectorAll("[data-copy]").forEach((b) => (b.onclick = () => copy(b.dataset.copy, "run_id 已复制")));
  }
  $("runinfo-toggle").onclick = () => {
    const open = $("runinfo").hidden;
    $("runinfo").hidden = !open;
    $("runinfo-toggle").setAttribute("aria-expanded", String(open));
    $("runinfo-toggle").classList.toggle("subtle", open);
  };

  /* ---------- 执行图 ---------- */
  const CARD = { w: 176, h: 66, gap: 44, pad: 24 };

  function el(tag, attrs, text) {
    const node = document.createElementNS(SVGNS, tag);
    for (const k in attrs) node.setAttribute(k, attrs[k]);
    if (text != null) node.textContent = text;
    return node;
  }

  function drawCard(svg, n, x, y) {
    const st = statusOf(n.status);
    const g = el("g", { class: `gnode ${n.kind} ${st.cls} ${n.node_id === state.selected ? "sel" : ""}`, transform: `translate(${x},${y})`, tabindex: "0", role: "button", "data-id": n.node_id });
    g.appendChild(el("rect", { class: "box", width: CARD.w, height: CARD.h, rx: 12 }));
    g.appendChild(el("text", { class: "title", x: 16, y: 28 }, clip(titleOf(n), CARD.w - 40)));
    // 状态标记
    const mx = 17, my = 47;
    if (st.cls === "ok") g.appendChild(el("path", { class: "mark", d: `M${mx},${my}l3.4,3.4L${mx + 7.6},${my - 3.6}` }));
    else if (st.cls === "failed") g.appendChild(el("path", { class: "mark mark-x", d: `M${mx},${my - 3.4}l7,7M${mx + 7},${my - 3.4}l-7,7` }));
    else if (st.cls === "running") g.appendChild(el("circle", { class: "mark-run", cx: mx + 3.5, cy: my, r: 3.4 }));
    else g.appendChild(el("path", { class: "mark mark-skip", d: `M${mx},${my}h7` }));
    const durText = n.isEnd
      ? (state.trace.meta.ended_at ? state.trace.meta.ended_at.slice(11, 19) : "未结束")
      : n.ms == null ? (st.cls === "running" ? "进行中" : "未提供") : fmtMs(n.ms);
    g.appendChild(el("text", { class: "dur", x: 31, y: 51 }, durText));
    if (!n.isRoot && !n.isEnd) g.appendChild(el("circle", { class: `kinddot kd-${n.kind}`, cx: CARD.w - 17, cy: 19, r: 3.5 }));
    g.appendChild(el("rect", { class: "underline", x: CARD.w / 2 - 13, y: CARD.h - 7, width: 26, height: 2.6, rx: 1.3 }));
    const target = n.isEnd ? 0 : n.node_id; // 运行结束卡片点开的是运行概况
    g.addEventListener("click", () => select(target));
    g.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); select(target); } });
    svg.appendChild(g);
    return g;
  }

  function arrow(svg, x1, y1, x2, y2, cls) {
    const mid = (x1 + x2) / 2;
    const d = Math.abs(y1 - y2) < 1 ? `M${x1},${y1}H${x2}` : `M${x1},${y1}H${mid}V${y2}H${x2}`;
    svg.appendChild(el("path", { class: "gedge " + (cls || ""), d, "marker-end": "url(#arrowhead)" }));
  }

  function renderGraph() {
    const canvas = $("graph-canvas");
    const isFlow = state.mode === "flow";
    $("graph-canvas").hidden = !isFlow;
    $("graph-raw").hidden = isFlow;
    $("graph-ctrl").hidden = !isFlow;
    $("graph-rel").hidden = !isFlow;
    $("graph-legend").innerHTML = isFlow
      ? ["adapter", "tool", "llm", "skill", "memory", "db", "pipeline"].map((k) => `<span><i style="background:${KINDS[k].color}"></i>${KINDS[k].label}</span>`).join("")
      : "";
    if (!isFlow) return;

    const { root, nodes } = ordered();
    const z = state.zoom;
    let W, H;
    const svg = el("svg", { width: 10, height: 10 });
    const defs = el("defs");
    const marker = el("marker", { id: "arrowhead", viewBox: "0 0 10 10", refX: 8.5, refY: 5, markerWidth: 6, markerHeight: 6, orient: "auto-start-reverse" });
    marker.appendChild(el("path", { class: "arrowhead", d: "M0,1L9,5L0,9z" }));
    defs.appendChild(marker);
    svg.appendChild(defs);

    if (state.rel === "order") {
      // EchoFrame 式收尾：显式补一张「运行结束」卡片（合成节点，不入原始节点表）
      const endCard = { node_id: -1, isEnd: true, kind: "run", name: "run.end", parent: null, status: state.trace.meta.status || "ok", ms: null, detail: "", tokens_in: 0, tokens_out: 0 };
      const items = [root].concat(nodes, [endCard]);
      W = CARD.pad * 2 + items.length * CARD.w + (items.length - 1) * CARD.gap;
      H = CARD.pad * 2 + CARD.h;
      items.forEach((n, i) => {
        const x = CARD.pad + i * (CARD.w + CARD.gap);
        drawCard(svg, n, x, CARD.pad);
        if (i) arrow(svg, x - CARD.gap + 8, CARD.pad + CARD.h / 2, x - 8, CARD.pad + CARD.h / 2, n.node_id === state.selected ? "on" : "");
      });
    } else {
      // 父子关系：本次运行在左，节点树向右展开；父节点缺失的按根处理
      const ids = new Set(nodes.map((n) => n.node_id));
      const kids = new Map();
      for (const n of nodes) {
        const p = n.parent != null && ids.has(n.parent) ? n.parent : 0;
        if (!kids.has(p)) kids.set(p, []);
        kids.get(p).push(n);
      }
      const roots = kids.get(0) || [];
      const leaves = (id) => {
        const ch = kids.get(id) || [];
        return ch.length ? ch.reduce((a, c) => a + leaves(c.node_id), 0) : 1;
      };
      const rowH = CARD.h + 18;
      const colW = CARD.w + 60;
      const rootSpan = (roots.reduce((a, r) => a + leaves(r.node_id), 0) || 1) * rowH;
      const rootY = CARD.pad + rootSpan / 2 - CARD.h / 2;
      drawCard(svg, root, CARD.pad, rootY);
      let maxDepth = 1;
      const place = (id, depth, top) => {
        const ch = kids.get(id) || [];
        const fromY = depth === 1 ? rootY + CARD.h / 2 : top + (leaves(id) * rowH) / 2;
        let cursor = top;
        for (const c of ch) {
          const cs = leaves(c.node_id) * rowH;
          const cy = cursor + cs / 2;
          const cx = CARD.pad + (depth + 1) * colW;
          maxDepth = Math.max(maxDepth, depth + 1);
          drawCard(svg, byId(c.node_id), cx, cy - CARD.h / 2);
          arrow(svg, CARD.pad + depth * colW + CARD.w + 8, fromY, cx - 8, cy, c.node_id === state.selected ? "on" : "");
          place(c.node_id, depth + 1, cursor);
          cursor += cs;
        }
      };
      let top = CARD.pad;
      for (const r of roots) {
        const cs = leaves(r.node_id) * rowH;
        const cy = top + cs / 2;
        drawCard(svg, byId(r.node_id), CARD.pad + colW, cy - CARD.h / 2);
        arrow(svg, CARD.pad + CARD.w + 8, rootY + CARD.h / 2, CARD.pad + colW - 8, cy, r.node_id === state.selected ? "on" : "");
        place(r.node_id, 1, top);
        top += cs;
      }
      W = CARD.pad * 2 + (maxDepth + 1) * colW - (colW - CARD.w);
      H = CARD.pad * 2 + rootSpan - 18;
    }

    svg.setAttribute("width", Math.round(W * z));
    svg.setAttribute("height", Math.round(H * z));
    svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
    canvas.innerHTML = "";
    canvas.appendChild(svg);
    const sel = canvas.querySelector(".gnode.sel");
    if (sel && sel.scrollIntoView) sel.scrollIntoView({ block: "nearest", inline: "nearest" });
  }

  $("graph-tabs").querySelectorAll("button").forEach((b) => (b.onclick = () => {
    $("graph-tabs").querySelectorAll("button").forEach((x) => x.classList.remove("on"));
    b.classList.add("on");
    state.mode = b.dataset.mode;
    renderGraph();
    renderRaw();
  }));
  $("graph-rel").querySelectorAll("button").forEach((b) => (b.onclick = () => {
    $("graph-rel").querySelectorAll("button").forEach((x) => x.classList.remove("on"));
    b.classList.add("on");
    state.rel = b.dataset.rel;
    renderGraph();
  }));

  $("graph-ctrl").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-act]");
    if (!btn) return;
    const canvas = $("graph-canvas");
    const act = btn.dataset.act;
    const step = Math.max(120, canvas.clientWidth * 0.7);
    if (act === "in" || act === "out") {
      state.zoom = Math.min(1.8, Math.max(0.5, +(state.zoom + (act === "in" ? 0.15 : -0.15)).toFixed(2)));
      renderGraph();
    } else if (act === "start") {
      canvas.scrollTo({ left: 0, top: 0, behavior: "smooth" });
    } else if (act === "prev") {
      canvas.scrollBy({ left: -step, behavior: "smooth" });
    } else if (act === "next") {
      canvas.scrollBy({ left: step, behavior: "smooth" });
    } else if (act === "fit") {
      const svg = canvas.querySelector("svg");
      if (!svg) return;
      const vb = svg.viewBox.baseVal;
      const fit = Math.min((canvas.clientWidth - 8) / vb.width, (canvas.clientHeight - 8) / vb.height, 1.6);
      state.zoom = Math.max(0.5, +fit.toFixed(2));
      renderGraph();
    }
  });

  /* ---------- 原始节点 ---------- */
  function renderRaw() {
    if (state.mode !== "raw" || !state.trace) return;
    const { root, nodes } = ordered();
    const rows = [root].concat(nodes).map((n) => {
      const st = statusOf(n.status);
      return `<tr data-id="${n.node_id}" class="${n.node_id === state.selected ? "on" : ""}" style="${n.node_id === state.selected ? "background:var(--accent-soft)" : ""}">
        <td class="num muted">${n.isRoot ? "—" : "#" + n.node_id}</td>
        <td><b>${esc(titleOf(n))}</b><span class="sub mono">${esc(n.name)}</span></td>
        <td><span class="pill kind">${esc(kindOf(n.kind).label)}</span></td>
        <td><span class="pill ${st.cls}">${esc(st.label)}</span></td>
        <td class="num muted">${n.parent == null ? "—" : "#" + n.parent}</td>
        <td class="num">${n.ms == null ? "—" : fmtMs(n.ms)}</td>
        <td class="num">${n.tokens_in ? fmt(n.tokens_in) : "—"}</td>
        <td class="num">${n.tokens_out ? fmt(n.tokens_out) : "—"}</td>
        <td><div class="cell-clip muted">${esc(n.detail || "—")}</div></td></tr>`;
    }).join("");
    $("graph-raw").innerHTML = `<table class="click"><thead><tr><th class="num" style="width:52px">#</th><th>节点</th><th style="width:92px">类型</th><th style="width:78px">状态</th><th class="num" style="width:64px">父</th><th class="num" style="width:92px">耗时</th><th class="num" style="width:84px">Token 入</th><th class="num" style="width:84px">Token 出</th><th>说明</th></tr></thead><tbody>${rows}</tbody></table>`;
    $("graph-raw").querySelectorAll("tr[data-id]").forEach((tr) => (tr.onclick = () => select(+tr.dataset.id)));
  }

  /* ---------- 时间线 ---------- */
  function renderTimeline() {
    const { root, nodes } = ordered();
    const { spans, total, real } = layoutTiming(root, nodes);
    const ticks = [0, total / 2, total];
    $("tl-ticks").innerHTML = ticks.map((t, i) => `<span style="left:${(t / total) * 100}%">${i === 0 ? "0 ms" : fmtMs(Math.round(t))}</span>`).join("");
    $("tl-note").textContent = real ? "按节点实际起止时间排布" : "节点无时间戳，按耗时顺序排布";
    const rowHtml = (n) => {
      const st = statusOf(n.status);
      const sp = spans.get(n.node_id);
      let bar = `<span class="span none"></span>`;
      if (n.isRoot) {
        bar = `<span class="span run" style="left:0;width:100%"></span>`;
      } else if (sp) {
        const left = (sp[0] / total) * 100;
        const width = Math.max(0.6, ((sp[1] - sp[0]) / total) * 100);
        bar = `<span class="span ${n.kind} ${st.cls === "failed" ? "failed" : st.cls === "skipped" ? "skipped" : ""}" style="left:${left.toFixed(2)}%;width:${width.toFixed(2)}%" title="${esc(titleOf(n))} · ${fmtMs(n.ms)}"></span>`;
      }
      return `<button type="button" class="tl-row ${n.node_id === state.selected ? "sel" : ""}" data-id="${n.node_id}">
        <span class="name"><b>${esc(titleOf(n))}</b><small>${esc(n.name)}</small></span>
        <span class="track">${bar}</span>
        <span class="ms ${n.ms == null ? "na" : ""}">${n.ms == null ? (st.cls === "running" ? "进行中" : "未提供") : fmtMs(n.ms)}</span>
      </button>`;
    };
    $("tl-rows").innerHTML = [rowHtml(root)].concat(nodes.map(rowHtml)).join("");
    $("tl-rows").querySelectorAll(".tl-row").forEach((b) => (b.onclick = () => select(+b.dataset.id)));
    const selRow = $("tl-rows").querySelector(".tl-row.sel");
    if (selRow && selRow.scrollIntoView) selRow.scrollIntoView({ block: "nearest" });
  }

  /* ---------- 节点详情 ---------- */
  function select(id) {
    state.selected = id;
    renderGraph();
    renderRaw();
    renderTimeline();
    renderDrawer();
  }

  function renderValue(v, key) {
    if (v == null) return `<span class="faint">—</span>`;
    if (typeof v === "boolean") return v ? "是" : "否";
    if (typeof v === "number") return `<span class="num">${Number.isInteger(v) ? fmt(v) : v}</span>`;
    if (typeof v === "string") {
      if (/^https?:\/\//.test(v)) return `<a href="${esc(v)}" target="_blank" rel="noopener" class="mono" style="font-size:12px">${esc(v)} ${icon("ext")}</a>`;
      if (/^[\w.-]+\/[\w./{}:-]+$/.test(v) && v.length > 12) return `<span class="mono" style="font-size:12px">${esc(v)}</span>`;
      if (key && /path$/.test(key)) return `<span class="mono" style="font-size:12px" title="${esc(v)}">${esc(v.split("/").slice(-2).join("/"))}</span>`;
      if (key && /bytes$/.test(key)) return `<span class="num">${bytes(v)}</span>`;
      return esc(v.length > 160 ? v.slice(0, 160) + "…" : v);
    }
    if (Array.isArray(v)) {
      if (!v.length) return `<span class="faint">（空）</span>`;
      if (v.every((x) => x == null || typeof x !== "object")) {
        return v.slice(0, 24).map((x) => `<span class="chip">${esc(typeof x === "number" ? fmt(x) : x)}</span>`).join("") + (v.length > 24 ? `<span class="faint"> …共 ${v.length} 项</span>` : "");
      }
      return `<details class="code"><summary>${v.length} 项对象</summary><pre class="json">${esc(JSON.stringify(v, null, 2))}</pre></details>`;
    }
    return `<div class="kv nested">${Object.entries(v).map(([k, val]) => `<div><span class="k">${esc(ATTR_LABELS[k] || k)}</span><span class="v">${renderValue(val, k)}</span></div>`).join("")}</div>`;
  }

  function splitBar(parts) {
    const total = parts.reduce((a, p) => a + p.value, 0) || 1;
    return `<div class="split-bar">${parts.filter((p) => p.value > 0).map((p) => `<i style="width:${(p.value / total) * 100}%;background:${p.color}" title="${esc(p.label)} ${fmt(p.value)}"></i>`).join("")}</div>
      <div class="split-legend">${parts.map((p) => `<div><i style="background:${p.color}"></i>${esc(p.label)}<span>${p.hint || ""}</span><b>${fmt(p.value)}</b></div>`).join("")}</div>`;
  }

  function renderDrawer() {
    const box = $("drawer");
    if (!state.trace) {
      box.innerHTML = `<p class="empty"><b>还没有选中执行</b>在左上角选一次运行，或导入 JSONL 日志。</p>`;
      return;
    }
    const { root, nodes } = ordered();
    const n = state.selected === 0 ? root : nodes.find((x) => x.node_id === state.selected) || root;
    const k = kindOf(n.kind);
    const st = statusOf(n.status);
    const runMs = root.ms || 0;
    const offset = n.isRoot ? null : (() => {
      const b = tsMs(root.started_at);
      const s = tsMs(n.started_at);
      return b != null && s != null ? Math.max(0, Math.round(s - b)) : null;
    })();
    const children = nodes.filter((x) => x.parent === n.node_id);
    const parent = n.parent == null ? null : nodes.find((x) => x.node_id === n.parent);
    const attrs = Object.entries(n.attrs || {});

    let lead = "";
    if (n.isRoot) {
      lead = `<div class="dr-lead"><div class="callout">${esc(n.detail || "本次运行没有备注")}</div></div>`;
    } else if (n.detail) {
      const prefix = n.kind === "llm" && n.attrs.model ? `调用 ${n.attrs.model}` : n.kind === "adapter" ? "调用结果" : n.kind === "db" ? "写入结果" : n.kind === "skill" ? "载入内容" : n.kind === "memory" ? "记忆操作" : "结果";
      lead = `<div class="dr-lead"><div class="callout"><span class="muted">${prefix}：</span>${esc(n.detail)}</div></div>`;
    }

    const stats = n.isRoot
      ? `<div class="dr-stat"><b>${fmtMs(n.ms)}</b><span>运行耗时</span></div>
         <div class="dr-stat"><b>${nodes.length}</b><span>节点数</span></div>
         <div class="dr-stat"><b>${fmt((n.tokens_in || 0) + (n.tokens_out || 0))}</b><span>Token 合计</span></div>
         <div class="dr-stat"><b>${nodes.filter((x) => x.status === "failed").length}</b><span>失败节点</span></div>`
      : `<div class="dr-stat"><b>${fmtMs(n.ms)}</b><span>节点耗时</span></div>
         <div class="dr-stat"><b>${runMs && n.ms != null ? ((n.ms / runMs) * 100).toFixed(1) + "%" : "—"}</b><span>占运行耗时</span></div>
         <div class="dr-stat"><b>${offset == null ? "—" : "+" + fmtMs(offset)}</b><span>开始偏移</span></div>
         <div class="dr-stat"><b>#${n.node_id}</b><span>节点序号</span></div>`;

    let html = `
      <div class="dr-head">
        <div class="top">
          <span class="kindicon ${n.kind}">${icon(k.icon)}</span>
          <div style="min-width:0">
            <h3>${esc(titleOf(n))} ${statusPill(n.status)}</h3>
            <div class="dr-rawname">${esc(n.name)} · ${esc(k.label)}</div>
          </div>
          <span class="ms">${n.ms == null ? (st.cls === "running" ? "进行中" : "未提供") : fmtMs(n.ms)}</span>
        </div>
        ${lead}
      </div>
      <div class="dr-body">
        <div class="dr-sec"><h4>${n.isRoot ? "运行概况" : "耗时"}</h4><div class="dr-stats">${stats}</div></div>`;

    if (n.isRoot) {
      // 按类型拆解耗时
      const byKind = {};
      for (const x of nodes) {
        const key = x.kind;
        byKind[key] = byKind[key] || { ms: 0, count: 0 };
        byKind[key].ms += x.ms || 0;
        byKind[key].count += 1;
      }
      const parts = Object.entries(byKind).sort((a, b) => b[1].ms - a[1].ms).map(([kind, v]) => ({ label: kindOf(kind).label, value: v.ms, color: kindOf(kind).color, hint: `${v.count} 个 · ` }));
      if (parts.length) {
        html += `<div class="dr-sec"><h4>耗时构成（按节点类型）</h4>${splitBar(parts)}</div>`;
      }
    }

    if (n.tokens_in || n.tokens_out || n.kind === "llm") {
      html += `<div class="dr-sec"><h4>Token 分布</h4>${splitBar([
        { label: "输入", value: n.tokens_in || 0, color: "var(--k-adapter)" },
        { label: "输出", value: n.tokens_out || 0, color: "var(--k-run)" },
      ])}</div>`;
    }

    if (attrs.length) {
      html += `<div class="dr-sec"><h4>节点属性<span class="faint" style="font-weight:400">${attrs.length} 项</span></h4>
        <div class="kv">${attrs.map(([key, val]) => `<div><span class="k">${esc(ATTR_LABELS[key] || key)}</span><span class="v">${renderValue(val, key)}</span></div>`).join("")}</div></div>`;
    }

    if (!n.isRoot) {
      html += `<div class="dr-sec"><h4>父子关系</h4><div class="kv">
        <div><span class="k">父节点</span><span class="v">${parent ? `<button class="link-btn" type="button" data-goto="${parent.node_id}">${esc(titleOf(parent))} →</button>` : '<span class="faint">根节点</span>'}</span></div>
        <div><span class="k">子节点</span><span class="v">${children.length ? children.map((c) => `<button class="link-btn" type="button" data-goto="${c.node_id}">${esc(titleOf(c))}</button>`).join("、") : '<span class="faint">无</span>'}</span></div>
      </div></div>`;
      if (n.started_at || n.ended_at) {
        html += `<div class="dr-sec"><h4>时间</h4><div class="kv">
          <div><span class="k">开始</span><span class="v num">${when(n.started_at)}</span></div>
          <div><span class="k">结束</span><span class="v num">${when(n.ended_at)}</span></div></div></div>`;
      }
    }

    const rawJson = JSON.stringify(n.isRoot ? state.trace.meta : n, null, 2);
    html += `<div class="dr-sec"><h4>原始属性 <button class="link-btn" type="button" data-copyraw="1" style="font-weight:400;font-size:12px">复制 JSON</button></h4>
      <details class="code"><summary>JSON</summary><pre class="json">${esc(rawJson)}</pre></details></div>
      </div>`;

    box.innerHTML = html;
    box.scrollTop = 0;
    box.querySelectorAll("[data-goto]").forEach((b) => (b.onclick = () => select(+b.dataset.goto)));
    const copyBtn = box.querySelector("[data-copyraw]");
    if (copyBtn) copyBtn.onclick = () => copy(rawJson, "节点 JSON 已复制");
  }

  /* ---------- 查询 / 导入 ---------- */
  $("trace-form").onsubmit = (e) => {
    e.preventDefault();
    const id = $("trace-id").value.trim();
    if (!id) return toast("先填 run_id", true);
    selectRun(id);
  };

  $("trace-file").onchange = async (e) => {
    const file = e.target.files && e.target.files[0];
    if (!file) return;
    try {
      const trace = parseTraceText(await file.text());
      if (!trace) throw new Error("文件里没有 run_start 记录");
      state.local[trace.meta.run_id] = trace;
      $("trace-id").value = trace.meta.run_id;
      toast(`已导入 ${trace.meta.run_id}（${trace.nodes.length} 个节点）`);
      await selectRun(trace.meta.run_id);
    } catch (err) {
      toast(`导入失败：${err.message || err}`, true);
    } finally {
      e.target.value = "";
    }
  };

  /* ---------- 抽屉宽度 ---------- */
  (function splitter() {
    const sp = $("splitter");
    let startX = 0, startW = 0;
    const onMove = (e) => {
      const w = Math.min(680, Math.max(300, startW - (e.clientX - startX)));
      document.documentElement.style.setProperty("--drawer-w", w + "px");
    };
    const onUp = () => {
      sp.classList.remove("dragging");
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      if (state.trace && state.mode === "flow") renderGraph();
    };
    sp.addEventListener("pointerdown", (e) => {
      startX = e.clientX;
      startW = $("drawer").getBoundingClientRect().width;
      sp.classList.add("dragging");
      window.addEventListener("pointermove", onMove);
      window.addEventListener("pointerup", onUp);
    });
  })();

  /* ---------- 对外接口 ---------- */
  window.VidInsightsTrace = {
    async open() {
      renderDrawer();
      await loadRuns();
      // 显式指定的 run（来自对话「查看本次 Trace」/ 报告链接）优先于上次看的那一条
      let wanted = state.want;
      state.want = null;
      if (!wanted) { try { wanted = sessionStorage.getItem("vp_trace_run"); } catch (e) {} }
      const runs = allRuns();
      if (wanted && (state.local[wanted] || runs.some((r) => r.run_id === wanted))) {
        if (state.runId !== wanted || !state.trace) await selectRun(wanted);
        state.loaded = true;
        return;
      }
      if (state.runId && state.trace) { state.loaded = true; return; } // 回到 Trace 页时保留当前选中的运行
      const pick = runs.find((r) => r.run_id === wanted) || runs[0];
      if (pick) await selectRun(pick.run_id);
      else $("drawer").innerHTML = `<p class="empty"><b>还没有执行记录</b>到分析面板跑一次"采集并分析"，或导入 data/traces/*.jsonl。</p>`;
      state.loaded = true;
    },
    show(runId) {
      $("trace-id").value = runId;
      if (VP.state.route === "trace") { state.want = null; selectRun(runId); }
      else state.want = runId; // 不在 Trace 页时：链接会切到 #/trace，open() 按 state.want 选中
    },
    state,
  };
})();
