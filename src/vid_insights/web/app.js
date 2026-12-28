/* Vid Insights 前端主程序：路由、主题、后端连接与四个业务视图。
   纯静态、零依赖；Trace Studio 的渲染逻辑在 trace.js（window.VidInsightsTrace）。 */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const state = {
    work_pk: null, detail: null, route: "", dataTab: "comments", works: [],
    pendingAsk: null,     // 从分析面板带到细节对话的问题 { text, ctx }
    pendingTraceRun: null, // 从对话 / 报告链接跳到 Trace 时指定要看的 run
    dockCtx: null,        // 分析面板底部对话框的上下文作品 { pk, title }
    biliLogin: null,      // B 站登录状态摘要（脱敏）：{ logged_in, uname, saved_at, ... }
    coverage: null,       // 最近一次采集的评论覆盖率诊断 { fetched, server_total, coverage, capped, auth, note }
  };
  const PAGES = {
    dashboard: "分析面板",
    report: "分析报告",
    works: "洞察记录",
    agent: "细节对话",
    trace: "Trace 追踪",
  };
  const reduceMotion = () => window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  /* ---------- 工具 ---------- */
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const fmt = (n) => (n == null || n === "" ? "—" : Number(n).toLocaleString("en-US"));
  const dur = (s) => (s ? `${Math.floor(s / 60)} 分 ${s % 60} 秒` : "—");
  const icon = (name, cls = "ic") => `<svg class="${cls}"><use href="#i-${name}"/></svg>`;
  const when = (iso) => (iso ? iso.slice(0, 19).replace("T", " ") : "—");
  const bytes = (n) => (n == null ? "—" : n >= 1024 ? (n / 1024).toFixed(1) + " KB" : n + " B");
  const apiBase = () => (localStorage.getItem("vp_api") || "").replace(/\/$/, "");
  const fmtMs = (ms) => (ms == null ? "" : ms < 1000 ? `${ms} ms` : `${(ms / 1000).toFixed(ms < 10000 ? 2 : 1)} s`);
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  function toast(msg, isErr) {
    const host = $("toasts");
    const el = document.createElement("div");
    el.className = "toast" + (isErr ? " err" : "");
    el.textContent = msg;
    host.appendChild(el);
    setTimeout(() => el.remove(), 4200);
  }

  async function api(path, opts) {
    let r;
    try {
      r = await fetch(apiBase() + path, opts);
    } catch (e) {
      throw new Error(`连不上后端（${apiBase() || location.origin}）：请确认服务已启动，或在左下角设置后端地址`);
    }
    if (!r.ok) {
      const body = await r.text().catch(() => "");
      let msg = body;
      try { msg = JSON.parse(body).detail || body; } catch (e) {}
      const friendly = r.status === 400 && msg; // 400 校验类错误：detail 本身就是给人看的提示，不加状态前缀
      throw new Error(friendly ? String(msg).slice(0, 300) : `HTTP ${r.status}：${String(msg).slice(0, 300) || r.statusText}`);
    }
    return r.json();
  }

  /* ---------- 主题 ---------- */
  function applyTheme(theme) {
    document.documentElement.dataset.theme = theme;
    $("theme-icon").setAttribute("href", theme === "dark" ? "#i-sun" : "#i-moon");
    try { localStorage.setItem("vp_theme", theme); } catch (e) {}
  }
  $("theme-toggle").onclick = () => applyTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark");
  applyTheme(document.documentElement.dataset.theme || "light");

  /* ---------- 后端连接 ---------- */
  async function checkConn() {
    const btn = $("conn");
    try {
      const h = await api("/api/health");
      btn.className = "conn ok";
      $("conn-text").textContent = "后端已连接";
      $("rail-meta").textContent = `v${h.version || "0.1.0"} · ${location.host || "本机文件"}`;
    } catch (e) {
      btn.className = "conn bad";
      $("conn-text").textContent = "后端未连接 · 点此设置";
      $("rail-meta").textContent = "请确认服务已启动";
    }
  }
  $("conn").onclick = () => { $("api-pop").hidden = !$("api-pop").hidden; $("api").value = localStorage.getItem("vp_api") || ""; };
  $("api-save").onclick = async () => {
    const v = $("api").value.trim().replace(/\/$/, "");
    try { localStorage.setItem("vp_api", v); } catch (e) {}
    $("api-pop").hidden = true;
    await checkConn();
    route();
    toast(v ? `后端地址已设为 ${v}` : "已恢复为本机后端");
  };
  $("api").addEventListener("keydown", (e) => { if (e.key === "Enter") $("api-save").click(); });
  document.addEventListener("click", (e) => {
    if (!$("api-pop").hidden && !e.target.closest("#api-pop") && !e.target.closest("#conn")) $("api-pop").hidden = true;
  });

  /* ---------- 面包屑：分析面板 / 视频标题 / 分析报告（层级可点击返回） ---------- */
  function renderCrumbs(page) {
    const host = $("crumbs");
    const detail = state.detail;
    const crumb = (label, href, cls = "", action = "") =>
      href
        ? `<a class="crumb ${cls}" href="${href}"${action ? ` ${action}` : ""}>${esc(label)}</a>`
        : `<span class="crumb ${cls}">${esc(label)}</span>`;
    let html = "";
    if (page === "dashboard") {
      if (detail && state.work_pk) {
        const title = detail.title || detail.bvid || "视频";
        // 「分析面板」回到首页启动态；「BV号 标题」是当前作品
        html += crumb("分析面板", "#/dashboard", "crumb-home", 'data-crumb-home="1"');
        html += `<span class="sep">/</span>` + crumb(`${detail.bvid} ${title}`, null, "current crumb-work");
      } else {
        html += crumb("分析面板", null, "current");
      }
    } else if (page === "report") {
      html += crumb("分析面板", "#/dashboard", "crumb-home", 'data-crumb-home="1"');
      if (detail && state.work_pk) {
        const title = detail.title || detail.bvid || "视频";
        html += `<span class="sep">/</span>` + crumb(`${detail.bvid} ${title}`, "#/dashboard", "crumb-work", 'data-crumb-work="1"');
      }
      html += `<span class="sep">/</span>` + crumb("分析报告", null, "current");
    } else {
      html += crumb(PAGES[page], null, "current");
    }
    host.innerHTML = html;
  }

  // 面包屑点击：「分析面板」→ 首页启动态（清空当前作品）；「BV号 标题」→ 该作品的分析面板结果态
  $("crumbs").onclick = (e) => {
    if (e.target.closest("[data-crumb-home]")) {
      e.preventDefault();
      showDashboardResult(false);
      if (location.hash !== "#/dashboard") location.hash = "#/dashboard";
    } else if (e.target.closest("[data-crumb-work]")) {
      e.preventDefault();
      location.hash = "#/dashboard";
    }
  };

  /* ---------- 路由 ---------- */
  function route() {
    const name = (location.hash || "#/dashboard").slice(2).split("/")[0] || "dashboard";
    const page = PAGES[name] ? name : "dashboard";
    const changed = state.route !== page;
    state.route = page;
    for (const k of Object.keys(PAGES)) $("view-" + k).hidden = k !== page;
    document.querySelectorAll("#nav a").forEach((a) => a.classList.toggle("on", a.dataset.r === page));
    renderCrumbs(page);
    $("views").classList.toggle("locked", page === "trace");
    if (changed && !reduceMotion()) {
      const v = $("view-" + page);
      v.classList.remove("view-enter");
      void v.offsetWidth;
      v.classList.add("view-enter");
    }
    if (page === "dashboard") refreshDashboard();
    if (page === "report") renderReportPage();
    if (page === "works") loadWorksTable();
    if (page === "agent") {
      const pending = state.pendingAsk;
      state.pendingAsk = null;
      resetAgentView(pending);
    }
    if (page === "trace") window.VidInsightsTrace.open();
  }
  window.addEventListener("hashchange", route);

  /* ---------- 分析面板 ---------- */
  async function refreshDashboard() {
    await checkConn();
    if (state.work_pk) { await selectWork(state.work_pk, { quiet: true }); return; }
    renderRecentPicks();
  }

  async function renderRecentPicks() {
    try {
      const works = await api("/api/works");
      $("recent-picks").innerHTML = works.length
        ? works.map((w) => `<button class="recent-item" type="button" data-pk="${w.work_pk}" title="${esc(w.title)}">
            <span class="recent-thumb">${w.pic ? `<img src="${esc(https(w.pic))}" alt="" referrerpolicy="no-referrer">` : ""}</span>
            <span class="recent-info"><b>${esc(w.title)}</b><span class="faint">${esc(w.author_name || "")} · ${fmt(w.play)} 播放</span></span>
          </button>`).join("")
        : `<p class="empty">还没有采集记录</p>`;
      $("recent-picks").querySelectorAll(".recent-item").forEach((b) => (b.onclick = () => { selectWork(+b.dataset.pk); setRecentDrawer(false); }));
    } catch (e) { $("recent-picks").innerHTML = `<p class="empty">加载失败</p>`; }
  }

  function setRecentDrawer(open) {
    $("recent-drawer").classList.toggle("open", open);
    $("recent-drawer").setAttribute("aria-hidden", open ? "false" : "true");
    $("recent-tab").setAttribute("aria-expanded", open ? "true" : "false");
    $("recent-tab").classList.toggle("open", open);
    $("recent-tab").querySelector("span").textContent = open ? "收起" : "最近采集";
  }
  $("recent-tab").onclick = () => setRecentDrawer(!$("recent-drawer").classList.contains("open"));
  $("recent-close").onclick = () => setRecentDrawer(false);

  /* ---------- 采集流程轮播 ---------- */
  const carouselSlides = [
    { text: "正在读取作品信息与公开数据…", hint: "标题 · 分区 · 播放/点赞/投币" },
    { text: "正在采集评论与楼中楼…", hint: "按热度翻页 · 自动核验覆盖率" },
    { text: "正在采集弹幕与补充数据…", hint: "时间轴 · 博主数据 · 视频标签" },
    { text: "正在归纳观众反馈并生成报告…", hint: "主题聚类 · 引用核验 · 情绪分布" },
  ];
  let carouselTimer = null;
  function startCarousel() {
    const track = $("carousel-track"), dots = $("carousel-dots");
    $("carousel").hidden = false;
    $("err").hidden = true;
    let i = 0;
    const render = () => {
      track.innerHTML = carouselSlides.map((s, n) => `<div class="carousel-slide ${n === i ? "on" : ""}">
        <span class="carousel-orb"><i></i><i></i><i></i></span>
        <b>${esc(s.text)}</b><span class="faint">${esc(s.hint)}</span>
      </div>`).join("");
      dots.innerHTML = carouselSlides.map((_, n) => `<i class="${n === i ? "on" : ""}"></i>`).join("");
    };
    render();
    clearInterval(carouselTimer);
    carouselTimer = setInterval(() => { i = (i + 1) % carouselSlides.length; render(); }, 2600);
  }
  function stopCarousel() {
    clearInterval(carouselTimer);
    carouselTimer = null;
    $("carousel").hidden = true;
  }

  function showDashboardResult(show) {
    $("dash-launch").hidden = show;
    $("dash-result").hidden = !show;
    if (!show) {
      state.work_pk = null;
      state.detail = null;
      renderCrumbs("dashboard");
      state.dockCtx = null;
      updateDockContext();
      $("bvid").value = "";
      $("cards").innerHTML = "";
      $("report-entry").hidden = true;
      $("report-page-body").innerHTML = "";
      $("workinfo").innerHTML = "";
      $("authorinfo").innerHTML = "";
      $("tagbox").innerHTML = "";
      $("tagbox").hidden = true;
      $("summarybox").innerHTML = "";
      $("summarybox").hidden = true;
      $("player-box").innerHTML = `<span>采集后在这里播放视频</span>`;
      stopCarousel();
      $("err").hidden = true;
    }
  }

  /* ---------- 播放器封面 / 视频数据 / 博主数据 / 标签 / 视频内容总结 ---------- */
  const mmss = (s) => (s == null ? "—" : `${Math.floor(s / 60)}:${String(Math.round(s % 60)).padStart(2, "0")}`);
  const seekSec = (t) => {
    const m = String(t || "").match(/(\d+):(\d+)/);
    return m ? +m[1] * 60 + +m[2] : 0;
  };
  window.VidInsightsSeekSec = seekSec;
  const https = (u) => String(u || "").replace(/^http:/, "https:");
  // 仿 B 站卡片计数：超过 1 万显示「x.x万」，超过 1 亿显示「x.x亿」
  const compact = (n) => {
    const v = Number(n || 0);
    if (v >= 1e8) return (v / 1e8).toFixed(1).replace(/\.0$/, "") + "亿";
    if (v >= 1e4) return (v / 1e4).toFixed(1).replace(/\.0$/, "") + "万";
    return fmt(v);
  };

  function playVideo(offsetSec = 0) {
    const d = state.detail;
    if (!d) return false;
    $("player-box").innerHTML = `<iframe src="https://player.bilibili.com/player.html?bvid=${encodeURIComponent(d.bvid)}&page=1&autoplay=1&t=${offsetSec | 0}&high_quality=1&danmaku=1" allowfullscreen scrolling="no" title="${esc(d.title)}"></iframe>`;
    return false;
  }

  // 播放器区域先放封面（不加载播放器，省流量也不黑屏）；点击后再换成播放器
  // 卡片样式模仿 B 站首页：封面 + 底部渐变数据条（播放/弹幕/时长）+ 标题；点封面或标题即播放
  function renderPlayerPoster(d) {
    const isDouyin = d.platform === "douyin";
    // 按封面真实宽高比显示，避免 object-fit: cover 裁掉标题/字幕；加载失败再退回 16:9
    const dim = (d.dimension || "").match(/(\d+)\s*[×x]\s*(\d+)/);
    const ratio = dim ? `${+dim[1]} / ${+dim[2]}` : (isDouyin && d.aweme_type === 2 ? "4 / 3" : "16 / 9");
    const box = $("player-box");
    box.style.setProperty("--player-ratio", ratio);
    const pic = https(isDouyin ? d.cover_url : d.pic);
    if (isDouyin) return renderDouyinPlayer(d, pic);
    if (!pic) {
      box.innerHTML = `<iframe src="https://player.bilibili.com/player.html?bvid=${encodeURIComponent(d.bvid)}&page=1&autoplay=0&high_quality=1&danmaku=1" allowfullscreen scrolling="no" title="${esc(d.title)}"></iframe>`;
      return;
    }
    const L = d.latest || {};
    // B 站卡片的「最新」角标：7 天内发布的新投稿
    const pubDays = d.published_at ? (Date.now() - new Date(d.published_at).getTime()) / 86400000 : 999;
    const isNew = pubDays >= 0 && pubDays <= 7;
    box.innerHTML = `<div class="poster-card">
      <button type="button" class="poster" id="player-poster" aria-label="播放视频">
      <img src="${esc(pic)}" alt="" referrerpolicy="no-referrer">
      ${isNew ? `<span class="poster-new">最新</span>` : ""}
      <span class="poster-hover"><svg class="ic"><use href="#i-play"/></svg></span>
      <span class="poster-stats">
        <span title="播放 ${fmt(L.play)}">${icon("play-count", "stat-ic")}${compact(L.play)}</span>
        <span title="弹幕 ${fmt(L.danmaku)}">${icon("danmaku-count", "stat-ic")}${compact(L.danmaku)}</span>
        <span>${mmss(d.duration_s)}</span>
      </span>
      </button>
      <button type="button" class="poster-title" id="player-poster-title" title="${esc(d.title)}">${esc(d.title)}</button>
    </div>`;
    const img = $("player-poster").querySelector("img");
    if (img.complete && img.naturalWidth) box.style.setProperty("--player-ratio", `${img.naturalWidth} / ${img.naturalHeight}`);
    else img.onload = () => box.style.setProperty("--player-ratio", `${img.naturalWidth} / ${img.naturalHeight}`);
    $("player-poster").onclick = () => playVideo(0);
    $("player-poster-title").onclick = () => playVideo(0);
  }

  // 抖音预览：图集显示首页大图（可翻页）；视频作品点封面即内嵌 <video> 播放（302 播放链 CORS *）
  function renderDouyinPlayer(d, pic) {
    const box = $("player-box");
    const L = d.latest || {};
    const imgs = (d.images || []).map(https).filter(Boolean);
    const bgm = d.music_info;
    const bgmBar = bgm ? `<div class="dy-bgm" title="背景音乐：${esc(bgm.title)} · ${esc(bgm.author)}"><svg class="ic"><use href="#i-play"/></svg><span class="dy-bgm-title">${esc(bgm.title)}</span><span class="dy-bgm-author muted">${esc(bgm.author)}${bgm.duration_s ? ` · ${mmss(bgm.duration_s)}` : ""}</span></div>` : "";
    if (imgs.length) {
      const stats = `<span class="poster-stats"><span title="点赞 ${fmt(L.like)}">${icon("play-count", "stat-ic")}${compact(L.like)}</span><span title="评论 ${fmt(L.reply)}">${icon("danmaku-count", "stat-ic")}${compact(L.reply)}</span><span>${imgs.length} 张</span></span>`;
      const draw = (i) => {
        box.innerHTML = `<div class="poster-card">
          <div class="poster douyin-note" aria-label="抖音图集预览">
            <img src="${esc(imgs[i])}" alt="" referrerpolicy="no-referrer">
            ${imgs.length > 1 ? `<button type="button" class="dprev" aria-label="上一张" ${i === 0 ? "disabled" : ""}>‹</button><button type="button" class="dnext" aria-label="下一张" ${i === imgs.length - 1 ? "disabled" : ""}>›</button><span class="dcount">${i + 1}/${imgs.length}</span>` : ""}
            ${stats}
          </div>
          <a class="poster-title" href="${esc(douyinUrl(d))}" target="_blank" rel="noopener" title="在抖音打开（图集不支持内嵌播放）">${esc(d.title)} ${icon("ext")}</a>
          ${bgmBar}
        </div>`;
        const prev = box.querySelector(".dprev"), next = box.querySelector(".dnext");
        if (prev) prev.onclick = () => draw(i - 1);
        if (next) next.onclick = () => draw(i + 1);
        const img = box.querySelector("img");
        const fit = () => { if (img.naturalWidth) box.style.setProperty("--player-ratio", `${img.naturalWidth} / ${img.naturalHeight}`); };
        if (img.complete && img.naturalWidth) fit(); else img.onload = fit;
      };
      draw(0);
      return;
    }
    // 视频作品：封面海报，点击换 <video>（302 播放链带签名时效，点开时实时拼）
    if (!pic) {
      box.innerHTML = `<div class="poster-card"><div class="poster douyin-note"><span class="muted" style="font-size:13px">抖音作品（无封面数据）</span></div><a class="poster-title" href="${esc(douyinUrl(d))}" target="_blank" rel="noopener">${esc(d.title)} ${icon("ext")}</a></div>`;
      return;
    }
    const stats = `<span class="poster-stats"><span title="点赞 ${fmt(L.like)}">${icon("play-count", "stat-ic")}${compact(L.like)}</span><span title="评论 ${fmt(L.reply)}">${icon("danmaku-count", "stat-ic")}${compact(L.reply)}</span><span>${mmss(d.duration_s)}</span></span>`;
    box.innerHTML = `<div class="poster-card">
      <button type="button" class="poster" id="player-poster" aria-label="播放视频">
      <img src="${esc(pic)}" alt="" referrerpolicy="no-referrer">
      <span class="poster-hover"><svg class="ic"><use href="#i-play"/></svg></span>
      ${stats}
      </button>
      <button type="button" class="poster-title" id="player-poster-title" title="${esc(d.title)}">${esc(d.title)}</button>
      ${bgmBar}
    </div>`;
    const img = $("player-poster").querySelector("img");
    const fit = () => { if (img.naturalWidth) box.style.setProperty("--player-ratio", `${img.naturalWidth} / ${img.naturalHeight}`); };
    if (img.complete && img.naturalWidth) fit(); else img.onload = fit;
    const play = async () => {
      const url = d.video_play_url;
      if (!url) return toast("该作品暂无可内嵌播放的视频流，请在抖音打开", true);
      box.innerHTML = `<div class="poster douyin-note"><span class="muted" style="font-size:13px">正在拉取视频流…</span></div>`;
      // 302 签名链跨域被 CORS 拦（中间域无 Allow-Origin），走自家后端代理（同源流式转发）
      const proxied = `${apiBase()}/api/proxy/video?url=${encodeURIComponent(url)}`;
      box.innerHTML = `<video class="douyin-video" src="${esc(proxied)}" controls autoplay playsinline style="width:100%;height:100%;object-fit:contain;background:#000;border-radius:inherit"></video>`;
      const el = box.querySelector("video");
      el.onerror = () => {
        box.innerHTML = `<div class="poster douyin-note"><span class="muted" style="font-size:13px">视频流拉取失败（签名可能已过期），<a href="${esc(douyinUrl(d))}" target="_blank" rel="noopener">在抖音打开</a> 或刷新页面重新采集</span></div>`;
      };
    };
    $("player-poster").onclick = play;
    $("player-poster-title").onclick = play;
  }

  function douyinUrl(d) {
    return `https://www.douyin.com/video/${encodeURIComponent(d.bvid)}`;
  }

  function renderVideoData(d) {
    const isDouyin = d.platform === "douyin";
    const copy = d.copyright === 2 ? "转载" : d.copyright === 1 ? "自制" : "";
    const originLink = isDouyin
      ? `<a class="link-btn faint" href="https://www.douyin.com/video/${encodeURIComponent(d.bvid)}" target="_blank" rel="noopener" title="在抖音打开">${icon("ext")}原链</a>`
      : `<a class="link-btn faint" href="https://www.bilibili.com/video/${encodeURIComponent(d.bvid)}" target="_blank" rel="noopener" title="在 B 站打开">${icon("ext")}原链</a>`;
    $("workinfo").innerHTML = `<div class="panel-title row-title">视频数据${originLink}</div>
      <div class="kv" style="margin-top:4px">
        <div class="kv-title"><b>${esc(d.title)}</b></div>
        <div><span class="k">${isDouyin ? "作者" : "UP主"}</span><span class="v">${esc(d.author_name)}${!isDouyin && d.author_id ? `<span class="faint">（UID ${esc(d.author_id)}）</span>` : ""}</span></div>
        <div><span class="k">发布时间</span><span class="v num">${(d.published_at || "").slice(0, 10) || "—"}</span></div>
        <div><span class="k">时长</span><span class="v">${dur(d.duration_s)}${d.pages > 1 ? `<span class="faint"> · ${d.pages} P</span>` : ""}</span></div>
        ${d.dimension ? `<div><span class="k">分辨率</span><span class="v num">${esc(d.dimension)}</span></div>` : ""}
        ${isDouyin
          ? `<div><span class="k">类型</span><span class="v">${d.aweme_type === 2 ? "图集" : "视频"}${d.images && d.images.length ? `<span class="faint"> · ${d.images.length}+ 张图</span>` : ""}</span></div>
        <div><span class="k">作品 ID</span><span class="v mono">${esc(d.bvid)}</span></div>`
          : `<div><span class="k">分区</span><span class="v">${esc(d.tname || "—")}${copy ? `<span class="faint"> · ${copy}</span>` : ""}</span></div>
        <div><span class="k">BV 号</span><span class="v mono">${esc(d.bvid)}</span></div>`}
        <div><span class="k">简介</span><span class="v muted">${esc((d.desc || "—").slice(0, 120))}</span></div>
      </div>`;
  }

  function renderAuthor(d) {
    const p = d.profile || {}, a = p.author, box = $("authorinfo");
    if (!a) {
      box.innerHTML = `<div class="panel-title">博主数据</div><p class="muted pending-note">${p.fetched_at ? "未能获取博主资料（可能被 B 站风控，稍后刷新重试）" : "正在获取博主数据…"}</p>`;
      return;
    }
    const L = d.latest || {};
    const perFan = a.follower && L.play ? L.play / a.follower : null;
    const face = https(a.face);
    box.innerHTML = `<div class="panel-title row-title">博主数据<a class="link-btn faint" href="https://space.bilibili.com/${encodeURIComponent(a.mid || d.author_id)}" target="_blank" rel="noopener" title="打开 B 站主页">${icon("ext")}主页</a></div>
      <div class="author-head">
        ${face ? `<img class="author-face" src="${esc(face)}" alt="" referrerpolicy="no-referrer">` : `<span class="author-face placeholder">${esc((a.name || "?").slice(0, 1))}</span>`}
        <div class="author-id">
          <div class="author-name"><b>${esc(a.name || d.author_name)}</b>${a.level ? `<span class="lv-badge">LV${a.level}</span>` : ""}${a.official_title ? `<span class="official-badge">${esc(a.official_title)}</span>` : ""}</div>
          <span class="faint">UID ${esc(a.mid || d.author_id)}${a.vip_status ? " · 大会员" : ""}</span>
        </div>
      </div>
      ${a.sign ? `<p class="author-sign muted">${esc(a.sign)}</p>` : ""}
      <div class="author-stats">
        <div><b>${fmt(a.follower)}</b><span>粉丝</span></div>
        <div><b>${fmt(a.following)}</b><span>关注</span></div>
        <div title="本视频播放量 ÷ 粉丝数：>1 说明流量主要来自推荐页而非粉丝"><b>${perFan != null ? perFan.toFixed(1) : "—"}<span class="faint" style="font-size:11px"> 倍</span></b><span>播放 / 粉丝</span></div>
      </div>`;
  }

  function renderTags(d) {
    const p = d.profile || {}, tags = p.tags || [], box = $("tagbox");
    box.hidden = false;
    if (!tags.length) {
      box.innerHTML = `<div class="panel-title">视频标签</div><p class="muted pending-note">${p.fetched_at ? "该视频没有标签" : "正在获取标签…"}</p>`;
      return;
    }
    const hasClick = tags.some((t) => t.view);
    box.innerHTML = `<div class="panel-title">视频标签<span class="faint count">${tags.length} 个</span></div>
      <div class="tag-cloud" style="margin-top:8px">${tags.map((t) => `<a class="chip tag-chip" href="https://search.bilibili.com/all?keyword=${encodeURIComponent(t.name)}" target="_blank" rel="noopener" title="${esc(t.name)}${t.view ? ` · 标签点击 ${fmt(t.view)}` : t.likes ? ` · ${fmt(t.likes)} 人赞过` : ""}">${esc(t.name)}${t.view ? `<span class="faint"> ${fmt(t.view)}</span>` : t.likes ? `<span class="faint"> 赞 ${fmt(t.likes)}</span>` : ""}</a>`).join("")}</div>
      ${hasClick ? "" : `<p class="faint tag-note">B 站已停止下发标签点击量，这里显示标签与点赞数</p>`}`;
  }

  function renderSummary(d) {
    const p = d.profile || {}, s = p.summary, c = p.ai_conclusion, player = p.player || {};
    const box = $("summarybox"), chapters = player.view_points || [], subs = (player.subtitles || []).filter((x) => x.url);
    box.hidden = false;
    let source = "", body = "";
    if (s && s.ok) {
      source = "基于字幕 · LLM";
      body = `<p class="summary-text">${esc(s.text)}</p>
        ${s.points && s.points.length ? `<ol class="summary-points">${s.points.map((x) => `<li>${esc(x)}</li>`).join("")}</ol>` : ""}
        ${s.highlights && s.highlights.length ? `<div class="kv highlights">${s.highlights.map((h) => `<div><span class="k"><a href="#" class="mono" onclick="return VidInsightsSeek(window.VidInsightsSeekSec('${h.time}'))">▶ ${esc(h.time)}</a></span><span class="v">${esc(h.content)}</span></div>`).join("")}</div>` : ""}
        <div class="summary-meta faint">字幕 ${fmt(s.subtitle_lines)} 行${s.subtitle_lan ? `（${esc(s.subtitle_lan)}）` : ""} · ${esc((s.model || "").split("/").pop())} · ${(s.generated_at || "").slice(0, 10)}<button class="link-btn" type="button" id="summary-regen">${icon("refresh")}重新生成</button></div>`;
    } else if (c && c.summary) {
      source = "B 站官方 AI 总结";
      body = `<p class="summary-text">${esc(c.summary)}</p>
        ${c.outline && c.outline.length ? `<div class="kv highlights">${c.outline.map((o) => `<div><span class="k"><a href="#" class="mono" onclick="return VidInsightsSeek(${o.timestamp || 0})">▶ ${mmss(o.timestamp)}</a></span><span class="v">${esc(o.title)}</span></div>`).join("")}</div>` : ""}`;
    } else {
      const reason = s && s.reason ? s.reason : !subs.length && p.fetched_at ? "该视频没有可用字幕（B 站未提供 CC / AI 字幕），无法基于字幕生成内容总结" : "读取视频字幕，用 LLM 总结视频讲了什么、要点与看点。";
      body = `<p class="muted" style="margin-top:6px;font-size:12.5px">${esc(reason)}</p>
        <button class="btn sm" type="button" id="summary-gen" ${!subs.length && p.fetched_at ? "disabled" : ""}>${icon("spark")}生成视频内容总结</button>
        ${p.logged_in ? "" : `<span class="faint tag-note" style="margin-left:8px">B 站官方 AI 总结需登录后才会尝试获取</span>`}`;
    }
    box.innerHTML = `<div class="panel-title">视频内容总结${source ? `<span class="faint count">${source}</span>` : ""}</div>
      ${chapters.length ? `<div class="tag-cloud" style="margin-top:8px">${chapters.map((ch) => `<a href="#" class="chip tag-chip" onclick="return VidInsightsSeek(${ch.from_s})" title="${esc(ch.content)}"><span class="mono">${mmss(ch.from_s)}</span> ${esc(ch.content)}</a>`).join("")}</div>` : ""}
      <div id="summary-body">${body}</div>
      ${player.online_count != null ? `<div class="faint tag-note">当前在线观看 ${fmt(player.online_count)} 人 · 章节 ${chapters.length} 个 · 字幕 ${subs.length} 种</div>` : ""}`;
    const gen = $("summary-gen"), regen = $("summary-regen");
    if (gen) gen.onclick = () => generateSummary(false);
    if (regen) regen.onclick = () => generateSummary(true);
  }

  async function generateSummary(refresh) {
    const pk = state.work_pk;
    if (!pk) return;
    const body = $("summary-body"), btn = $("summary-gen") || $("summary-regen");
    if (btn) btn.disabled = true;
    if (body) body.innerHTML = `<p class="muted" style="margin-top:6px;font-size:12.5px">正在读取字幕并生成总结，通常需要 10–30 秒…</p>`;
    try {
      const model = ($("dock-model") && $("dock-model").value) || ($("model") && $("model").value) || "";
      const r = await api(`/api/works/${pk}/summary?refresh=${refresh ? "true" : "false"}${model ? `&model=${encodeURIComponent(model)}` : ""}`, { method: "POST" });
      if (state.work_pk !== pk || !state.detail) return;
      state.detail.profile = { ...(state.detail.profile || {}), summary: r };
      renderSummary(state.detail);
    } catch (e) {
      if (body) body.innerHTML = `<p class="empty err-text">${esc(String(e.message || e))}</p>`;
      if (btn) btn.disabled = false;
    }
  }

  // 博主数据 / 标签 / 在线人数 / 字幕清单：后端有 24 小时缓存，过期或从未抓取时后台补齐再重绘
  async function loadProfile(pk, refresh = false) {
    try {
      const p = await api(`/api/works/${pk}/profile${refresh ? "?refresh=true" : ""}`);
      if (state.work_pk !== pk || !state.detail) return p;
      state.detail.profile = p;
    } catch (e) {
      if (state.work_pk !== pk || !state.detail) return null;
      state.detail.profile = { ...(state.detail.profile || {}), fetched_at: (state.detail.profile || {}).fetched_at || new Date().toISOString() };
    }
    renderAuthor(state.detail);
    renderTags(state.detail);
    renderSummary(state.detail);
    return state.detail.profile;
  }
  window.VidInsightsRefreshProfile = (refresh) => (state.work_pk ? loadProfile(state.work_pk, !!refresh) : null);

  async function selectWork(pk, opts = {}) {
    state.work_pk = pk;
    try {
      const d = await api(`/api/works/${pk}`);
      state.detail = d;
      state.dockCtx = { pk, title: d.title };
      updateDockContext();
      showDashboardResult(true);
      renderCrumbs("dashboard");
      renderCoverage();
      $("dash-data").hidden = false;
      renderPlayerPoster(d);
      renderVideoData(d);
      renderDouyinLogin(d);
      renderAuthor(d);
      renderTags(d);
      renderSummary(d);
      // 博主数据 / 标签 / 在线人数 / 字幕清单：有 24h 缓存，过期或从未抓取时后台补齐再重绘
      const prof = d.profile || {};
      if (!prof.fresh || !(prof.author || prof.tags.length || prof.player)) loadProfile(pk);
      const L = d.latest;
      $("cards").innerHTML = L ? `
        <div class="kpi"><b>${fmt(L.play)}</b><span>播放</span></div>
        <div class="kpi"><b class="pos">${fmt(L.like)}</b><span>点赞</span></div>
        <div class="kpi"><b class="neu">${fmt(L.coin)}</b><span>投币</span></div>
        <div class="kpi"><b>${fmt(L.favorite)}</b><span>收藏</span></div>
        <div class="kpi"><b>${fmt(L.share)}</b><span>分享</span></div>
        <div class="kpi"><b>${fmt(L.danmaku)}</b><span>弹幕（全站）</span></div>
        <div class="kpi ${L && L.reply && d.comment_count < L.reply ? "warn-kpi" : ""}" title="${L && L.reply ? `平台计数 ${fmt(L.reply)} 条 · 接口可枚举 ${fmt(d.comment_count)} 条${L.reply > d.comment_count ? ` · 差额 ${fmt(L.reply - d.comment_count)} 条（平台折叠/仅 App 可见/已过滤，接口取不到）` : ""}` : ""}"><b>${fmt(d.comment_count)}</b><span>已采评论${L && L.reply ? ` / 平台计数 ${fmt(L.reply)}` : ""}${L && L.reply && d.comment_count < L.reply ? ` · 差额 ${fmt(L.reply - d.comment_count)}` : ""}</span></div>
        <div class="kpi"><b>${fmt(d.danmaku_count)}</b><span>已采弹幕</span></div>
        <div class="kpi wide"><b style="font-size:14px">${esc(L.snap_time || L.snap_date)}</b><span>快照时间</span></div>` : "";
      // 看板只放「报告入口 + 一句话摘要」；完整报告在独立「分析报告」页
      const r = d.latest_report;
      $("report-entry").hidden = !r;
      if (r) {
        state.reportRun = r.run_id;
        const cov = r.coverage || {};
        $("report-entry-meta").textContent = `${r.theme_count} 个主题 · 负面 ${r.neg_ratio != null ? r.neg_ratio + "%" : "—"} · ${r.use_llm ? "LLM 归纳" : "规则分桶"} · ${fmt(r.comments_at_generation)} 条评论${r.is_stale ? "（已过期）" : ""}${cov.coverage_ratio != null ? " · 覆盖 " + cov.coverage_ratio + "%" : ""}`;
        $("open-report-page").onclick = () => openReportPage(r.run_id);
      }
      if (opts.scroll) $("player-box").scrollIntoView({ behavior: reduceMotion() ? "auto" : "smooth", block: "start" });
      if (opts.toDashboard) {
        if (location.hash !== "#/dashboard") location.hash = "#/dashboard";
        // 视口滚回顶部，让用户立刻看到结果态（预览 + KPI）
        $("dash-scroll").scrollTop = 0;
        window.scrollTo(0, 0);
      }
    } catch (e) {
      if (!opts.quiet) toast(String(e.message || e), true);
    }
  }
  window.VidInsightsSelectWork = selectWork;

  function openReportPage(runId) {
    if (runId) state.reportRun = runId;
    if (location.hash === "#/report") renderReportPage();
    else location.hash = "#/report";
  }

  async function renderReportPage() {
    const body = $("report-page-body");
    if (!state.work_pk) {
      body.innerHTML = `<div class="panel"><p class="empty">请先在分析面板采集一个视频，再查看分析报告。</p></div>`;
      return;
    }
    const pk = state.work_pk;
    const runId = state.reportRun || (state.detail && state.detail.latest_report && state.detail.latest_report.run_id);
    if (!runId) {
      body.innerHTML = `<div class="panel"><p class="empty">该作品还没有报告。</p></div>`;
      return;
    }
    body.innerHTML = `<div class="panel"><p class="empty">正在载入报告…</p></div>`;
    try {
      const rep = await api(`/api/reports/${encodeURIComponent(runId)}`);
      const d = state.detail || {};
      state.reportRun = runId;
      $("report-page-sub").textContent = `${fmt(rep.comments_at_generation)} 条评论 · ${rep.theme_count} 个主题 · ${rep.use_llm ? "LLM 归纳" : "规则分桶"}`;
      if (state.work_pk !== pk) return;
      renderReport(rep);
    } catch (e) {
      body.innerHTML = `<div class="panel"><p class="empty err-text">${esc(String(e.message || e))}</p></div>`;
    }
  }

  /* ---------- 报告图表（内联 SVG / HTML 条形，零依赖，随主题自动适配） ---------- */
  const CH = { pos: "#1f8a5b", neu: "#b58a2b", neg: "#c0392b", accent: "#1f6b58", info: "#2a6aa8", muted: "var(--muted)", line: "var(--line)", paper2: "var(--paper-2)" };

  function chartSentimentDonut(pos, neu, neg) {
    const total = pos + neu + neg;
    if (!total) return "";
    const size = 168, r = 60, cx = size / 2, cy = size / 2, circ = 2 * Math.PI * r;
    const segs = [[pos, CH.pos, "正面"], [neu, CH.neu, "中性"], [neg, CH.neg, "负面"]];
    let offset = 0, arcs = "";
    for (const [n, color, label] of segs) {
      if (n <= 0) continue;
      const dash = (n / total) * circ;
      arcs += `<circle cx="${cx}" cy="${cy}" r="${r}" fill="none" stroke="${color}" stroke-width="21" stroke-dasharray="${dash.toFixed(2)} ${(circ - dash).toFixed(2)}" stroke-dashoffset="${(-offset).toFixed(2)}" transform="rotate(-90 ${cx} ${cy})"><title>${label} ${n} 条（${((n / total) * 100).toFixed(1)}%）</title></circle>`;
      offset += dash;
    }
    const svg = `<svg viewBox="0 0 ${size} ${size}" width="${size}" height="${size}" role="img" aria-label="情绪分布环形图"><circle cx="${cx}" cy="${cy}" r="${r}" fill="none" stroke="${CH.paper2}" stroke-width="21"/>${arcs}<text x="${cx}" y="${cy - 1}" text-anchor="middle" font-size="23" font-weight="700" fill="var(--ink)">${fmt(total)}</text><text x="${cx}" y="${cy + 17}" text-anchor="middle" font-size="11" fill="var(--ink-2)">条评论</text></svg>`;
    const lg = segs.map(([n, color, label]) => `<span class="ch-lg"><i style="background:${color}"></i>${label} <b>${fmt(n)}</b>（${((n / total) * 100).toFixed(1)}%）</span>`).join("");
    return `<div class="ch-donut">${svg}<div class="ch-lg-col">${lg}</div></div>`;
  }

  function chartCoverageBar(platform, en, gap) {
    if (!platform || platform <= 0) platform = (en || 0) + (gap || 0);
    if (!platform) return "";
    const enPct = (en / platform) * 100, gapPct = Math.max(0, 100 - enPct);
    return `<div class="ch-covbar" role="img" aria-label="评论覆盖率：接口可枚举 ${enPct.toFixed(0)}%"><div class="ch-cov-seg en" style="width:${enPct.toFixed(1)}%" title="接口可枚举 ${fmt(en)} 条"><span>${fmt(en)}</span></div>${gap > 0 ? `<div class="ch-cov-seg gap" style="width:${gapPct.toFixed(1)}%" title="平台折叠/仅 App 可见/已过滤 ${fmt(gap)} 条"><span>${fmt(gap)}</span></div>` : ""}</div>
      <div class="ch-cov-lg"><span><i style="background:${CH.accent}"></i>接口可枚举 ${fmt(en)} 条（${enPct.toFixed(1)}%）</span>${gap > 0 ? `<span><i class="hatch"></i>平台折叠/仅 App 可见 ${fmt(gap)} 条（${gapPct.toFixed(1)}%）</span>` : ""}<span class="muted">平台计数 ${fmt(platform)} 条</span></div>`;
  }

  function chartThemeBars(themes) {
    if (!themes || !themes.length) return "";
    const max = Math.max(...themes.map((t) => t.count || 0), 1);
    const colors = { "正面": CH.pos, "中性": CH.neu, "负面": CH.neg };
    return `<div class="ch-hbars">` + themes.map((t, i) => {
      const n = t.count || 0, w = Math.max(2, (n / max) * 100), color = colors[t.sentiment] || CH.neu;
      return `<div class="ch-hb-row"><span class="ch-hb-rank num">${String(i + 1).padStart(2, "0")}</span><span class="ch-hb-label" title="${esc(t.title)}">${esc(t.title)}</span><span class="ch-hb-track"><span class="ch-hb-fill" style="width:${w.toFixed(1)}%;background:${color}"></span></span><span class="ch-hb-val num">${fmt(n)} 条</span></div>`;
    }).join("") + `</div>`;
  }

  function chartAspectStacked(rows) {
    if (!rows || !rows.length) return "";
    const max = Math.max(...rows.map((r) => r.count || 0), 1);
    const body = rows.map((r) => {
      const n = r.count || 0, p = r.pos || 0, nu = r.neu || 0, ng = r.neg || 0, den = Math.max(p + nu + ng, 1), w = Math.max(3, (n / max) * 100);
      const segs = [[p, CH.pos, "正面"], [nu, CH.neu, "中性"], [ng, CH.neg, "负面"]].filter(([c]) => c > 0).map(([c, color, label]) => `<span class="ch-st-seg" style="width:${((c / den) * 100).toFixed(1)}%;background:${color}" title="${label} ${c} 条"></span>`).join("");
      const words = (r.top_words || []).join("、");
      return `<div class="ch-hb-row aspect"><span class="ch-hb-label" title="${esc(r.name)}">${esc(r.name)}</span><span class="ch-hb-track stack" style="width:${w.toFixed(1)}%">${segs}</span><span class="ch-hb-val num">${fmt(n)} 条 · ${r.share}%</span>${words ? `<span class="ch-hb-words" title="高频词">${esc(words)}</span>` : ""}</div>`;
    }).join("");
    const lg = `<div class="ch-cov-lg ch-legend-inline"><span><i style="background:${CH.pos}"></i>正面</span><span><i style="background:${CH.neu}"></i>中性</span><span><i style="background:${CH.neg}"></i>负面</span><span class="muted">条长按命中条数等比；色段=情绪构成</span></div>`;
    return `<div class="ch-hbars aspect-chart">${body}${lg}</div>`;
  }

  function chartDailyBars(rows) {
    if (!rows || rows.length < 2) return "";
    const max = Math.max(...rows.map((r) => r.count || 0), 1);
    const W = 560, H = 128, PB = 22, PT = 14, n = rows.length, slot = W / n, bw = Math.max(8, Math.min(36, slot * 0.56));
    let bars = "";
    rows.forEach((r, i) => {
      const c = r.count || 0, h = Math.max(2, (c / max) * (H - PB - PT)), x = i * slot + (slot - bw) / 2, y = H - PB - h;
      bars += `<rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${bw.toFixed(1)}" height="${h.toFixed(1)}" rx="3" fill="${CH.accent}" opacity=".88"><title>${esc(r.date)}：${c} 条</title></rect>`;
      if (c > 0) bars += `<text x="${(x + bw / 2).toFixed(1)}" y="${(y - 4).toFixed(1)}" text-anchor="middle" font-size="10" fill="var(--ink-2)">${c}</text>`;
      const step = Math.max(1, Math.ceil(n / 8));
      if (i % step === 0) bars += `<text x="${(x + bw / 2).toFixed(1)}" y="${H - 6}" text-anchor="middle" font-size="10" fill="var(--muted)">${esc(String(r.date || "").slice(5))}</text>`;
    });
    return `<div class="ch-svg"><svg viewBox="0 0 ${W} ${H}" width="100%" role="img" aria-label="评论量按天分布柱状图"><line x1="0" y1="${H - PB}" x2="${W}" y2="${H - PB}" stroke="${CH.line}" stroke-width="1"/>${bars}</svg></div>`;
  }

  function chartDanmakuBars(rows) {
    if (!rows || !rows.length) return "";
    const counts = rows.map((r) => r.count || 0), max = Math.max(...counts, 1), peak = counts.indexOf(Math.max(...counts));
    const W = 560, H = 124, PB = 24, PT = 14, n = rows.length, slot = W / n, bw = Math.max(8, Math.min(40, slot * 0.62));
    let bars = "";
    rows.forEach((r, i) => {
      const c = counts[i], h = Math.max(1.5, (c / max) * (H - PB - PT)), x = i * slot + (slot - bw) / 2, y = H - PB - h, isPeak = i === peak && c > 0;
      bars += `<rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${bw.toFixed(1)}" height="${h.toFixed(1)}" rx="3" fill="${isPeak ? CH.accent : CH.info}" opacity="${isPeak ? ".95" : ".72"}"><title>${esc(r.range)}：${c} 条</title></rect>`;
      if (c > 0) bars += `<text x="${(x + bw / 2).toFixed(1)}" y="${(y - 4).toFixed(1)}" text-anchor="middle" font-size="10" fill="var(--ink-2)">${c}</text>`;
      bars += `<text x="${(x + bw / 2).toFixed(1)}" y="${H - 7}" text-anchor="middle" font-size="10" fill="var(--muted)">${esc(r.range)}</text>`;
    });
    const peakNote = peak >= 0 && counts[peak] > 0 ? `<span class="ch-note">峰值在 ${esc(rows[peak].range)}（${counts[peak]} 条）</span>` : "";
    return `<div class="ch-svg"><svg viewBox="0 0 ${W} ${H}" width="100%" role="img" aria-label="弹幕热度分布柱状图"><line x1="0" y1="${H - PB}" x2="${W}" y2="${H - PB}" stroke="${CH.line}" stroke-width="1"/>${bars}</svg></div>${peakNote}`;
  }

  function chartTopBars(items) {
    if (!items || !items.length) return "";
    const max = Math.max(...items.map((c) => c.like_count || 0), 1);
    return `<div class="ch-hbars">` + items.slice(0, 5).map((c) => {
      const n = c.like_count || 0, w = Math.max(2, (n / max) * 100);
      return `<div class="ch-hb-row top"><span class="ch-hb-label clip" title="${esc(c.content)}">${esc(String(c.content || "").slice(0, 44))}</span><span class="ch-hb-track"><span class="ch-hb-fill" style="width:${w.toFixed(1)}%;background:${CH.info}"></span></span><span class="ch-hb-val num">${fmt(n)} 赞</span></div>`;
    }).join("") + `</div>`;
  }

  function chartTimeline(rows, peakS, durationS) {
    if (!rows || !rows.length || !rows.some((r) => r.count > 0)) return "";
    const counts = rows.map((r) => r.count || 0), peak = Math.max(...counts, 1), peakI = counts.indexOf(peak);
    const W = 720, H = 96, PB = 20, PT = 12, step = W / Math.max(rows.length - 1, 1);
    const pts = rows.map((r, i) => [i * step, H - PB - (counts[i] / peak) * (H - PB - PT)]);
    const line = pts.map(([x, y]) => `${x.toFixed(1)},${y.toFixed(1)}`).join(" ");
    const area = `0,${H - PB} ${line} ${W},${H - PB}`;
    const [px, py] = pts[peakI], pt = peakI * 10;
    const mm = Math.floor(pt / 60), ss = String(pt % 60).padStart(2, "0");
    let ticks = "";
    if (durationS > 0) {
      for (const frac of [0, .25, .5, .75, 1]) {
        const t = Math.floor(durationS * frac), x = Math.min(W - 18, Math.max(18, (t / durationS) * W));
        const anchor = frac === 0 ? "start" : frac === 1 ? "end" : "middle";
        ticks += `<text x="${x.toFixed(1)}" y="${H - 4}" text-anchor="${anchor}" font-size="10" fill="var(--muted)">${Math.floor(t / 60)}:${String(t % 60).padStart(2, "0")}</text>`;
      }
    }
    return `<div class="chart-timeline">
      <svg viewBox="0 0 ${W} ${H}" width="100%" role="img" aria-label="弹幕时间轴密度曲线，峰值在 ${mm}:${ss}">
        <defs><linearGradient id="chDmGrad" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="${CH.accent}" stop-opacity=".32"/><stop offset="100%" stop-color="${CH.accent}" stop-opacity=".02"/></linearGradient></defs>
        <line x1="0" y1="${H - PB}" x2="${W}" y2="${H - PB}" stroke="${CH.line}" stroke-width="1"/>
        <polygon points="${area}" fill="url(#chDmGrad)"/>
        <polyline points="${line}" fill="none" stroke="${CH.accent}" stroke-width="2" stroke-linejoin="round"/>
        <circle cx="${px.toFixed(1)}" cy="${py.toFixed(1)}" r="4.5" fill="${CH.accent}" stroke="var(--surface)" stroke-width="1.5"/>
        <text x="${Math.min(W - 40, Math.max(40, px)).toFixed(1)}" y="${Math.max(10, py - 8).toFixed(1)}" text-anchor="middle" font-size="10.5" font-weight="600" fill="${CH.accent}">峰值 ${mm}:${ss} · ${peak} 条</text>
        ${ticks}
      </svg><div class="ch-cov-lg"><span class="muted">每 10 秒窗口弹幕密度</span></div></div>`;
  }

  function chartKeywords(rows) {
    const words = [];
    for (const r of rows || []) for (const w of (r.top_words || [])) if (!words.includes(w)) words.push(w);
    if (!words.length) return "";
    return `<div class="kw-cloud">${words.slice(0, 12).map((w) => `<span class="kw-chip">${esc(w)}</span>`).join("")}</div>`;
  }

  function chartSentimentCompare(cc, dc) {
    if (!cc || !dc) return "";
    const rows = [["正面", CH.pos, "pos"], ["中性", CH.neu, "neu"], ["负面", CH.neg, "neg"]];
    const mx = Math.max(...rows.map(([, , k]) => Math.max(cc[k] || 0, dc[k] || 0)), 1);
    return `<div class="ch-hbars">` + rows.map(([label, color, k]) => `
      <div class="ch-hb-row"><span class="ch-hb-label" style="width:46px">${label}</span>
        <span class="ch-hb-track"><span class="ch-hb-fill" style="width:${((cc[k] || 0) / mx) * 100}%;background:${color}"></span></span>
        <span class="ch-hb-val num" style="width:66px">评论 ${fmt(cc[k] || 0)}</span>
        <span class="ch-hb-track"><span class="ch-hb-fill" style="width:${((dc[k] || 0) / mx) * 100}%;background:${color};opacity:.55"></span></span>
        <span class="ch-hb-val num" style="width:66px">弹幕 ${fmt(dc[k] || 0)}</span></div>`).join("") + `</div>`;
  }

  // 视频侧上下文 + 传播表现：报告不再只有评论区，还交代「视频讲了什么」「数据表现如何」
  function reportVideoContextHtml(s, overall) {
    const vc = s.video_context || {}, perf = s.performance || {};
    let html = "";
    const hasVc = vc.description || (vc.tags && vc.tags.length) || (vc.chapters && vc.chapters.length) || vc.content_summary;
    if (hasVc) {
      html += `<div class="sec-title">视频内容概览（内容侧）</div><div class="panel panel-pad">`;
      if (vc.description) html += `<div class="chart-title">视频简介</div><p style="white-space:pre-wrap;font-size:13.5px;margin:0 0 10px">${esc(vc.description)}</p>`;
      if (overall) html += `<div class="chart-title" style="margin-top:12px">总体结论（LLM）</div><div class="callout" style="margin:6px 0 0">${esc(overall)}</div>`;
      if (vc.tags && vc.tags.length) html += `<div class="chart-title" style="margin-top:12px">视频标签</div><div class="kw-cloud">${vc.tags.map((t) => `<span class="kw-chip">${esc(t)}</span>`).join("")}</div>`;
      const a = vc.author || {};
      if (a.follower != null || a.official_title) html += `<p class="faint" style="font-size:12.5px;margin:8px 0 0">UP主 粉丝 ${fmt(a.follower)}${a.official_title ? " · " + esc(a.official_title) : ""}</p>`;
      const cs = vc.content_summary;
      if (cs) html += `<div class="chart-title" style="margin-top:12px">视频内容摘要 <span class="faint">· ${esc(cs.source || "")}</span></div><p style="margin:0;font-size:13.5px">${esc(cs.text || "")}</p>`
        + ((cs.points || []).length ? `<ol style="font-size:13px">${cs.points.map((p) => `<li>${esc(p)}</li>`).join("")}</ol>` : "");
      if (vc.chapters && vc.chapters.length) {
        html += `<div class="chart-title" style="margin-top:12px">章节 × 弹幕热度（★ 为弹幕最密集章节）</div><div class="table-wrap"><table><thead><tr><th>章节</th><th>时间段</th><th class="num">弹幕</th><th class="num">占弹幕</th><th class="num">每分钟</th></tr></thead><tbody>`
          + vc.chapters.map((c) => `<tr><td>${esc(c.content)}${c.is_peak ? " ★" : ""}</td><td class="num">${esc(c.from)}–${esc(c.to)}</td><td class="num">${fmt(c.danmaku_count)}</td><td class="num">${c.danmaku_share}%</td><td class="num">${c.danmaku_per_min}</td></tr>`).join("")
          + `</tbody></table></div>`;
        if (vc.peak_moment) html += `<p class="faint" style="font-size:12px">弹幕峰值时刻 ${esc(vc.peak_moment.time)} 落在章节「${esc(vc.peak_moment.content)}」。章节热度只反映弹幕注意力，不等于质量评价。</p>`;
      }
      html += `</div>`;
    }
    const m = perf.metrics;
    if (m) {
      const rates = perf.rates || {};
      const rateRows = [["engagement", "互动率"], ["like", "点赞率"], ["coin", "投币率"], ["favorite", "收藏率"], ["share", "分享率"]].filter(([k]) => rates[k] != null);
      html += `<div class="sec-title">传播表现（数据侧）</div>`
        + `<div class="kpis perf-kpis">` + [["play", "播放"], ["like", "点赞"], ["coin", "投币"], ["favorite", "收藏"], ["share", "分享"], ["danmaku_count", "弹幕"], ["reply", "评论"]].map(([k, l]) => `<div class="kpi"><b>${fmt(m[k])}</b><span>${l}</span></div>`).join("") + `</div>`
        + (rateRows.length ? `<div class="kpis perf-rates">` + rateRows.map(([k, l]) => `<div class="kpi"><b>${rates[k]}%</b><span>${l}</span></div>`).join("") + `</div>` : "")
        + `<p class="faint" style="font-size:12px;margin:4px 0 0">互动率 =（点赞+投币+收藏+分享）/ 播放。</p>`;
    }
    return html;
  }

  function renderReport(rep) {
    const s = rep.stats || {};
    const cov = s.data_coverage || rep.coverage || {};
    $("alert").hidden = !s.alert;
    $("alert-text").textContent = s.alert || "";
    const cls = (v) => (v === "正面" ? "pos" : v === "负面" ? "neg" : "neu");
    let html = "";

    // 数据已过期提示（历史报告 vs 最新数据）
    if (rep.is_stale) {
      html += `<div class="panel callout warn-callout" style="border-color:#f0c36d;background:#fff9ec">
        <b>⚠️ 这份报告的数据已过期</b>：生成时库内评论 ${fmt(rep.comments_at_generation)} 条，当前已有 ${fmt(rep.current_comments)} 条。
        <button class="row-btn" type="button" id="regen-report" style="margin-left:8px">${icon("spark")}用最新数据重新生成</button>
      </div>`;
    }

    // 数据来源与口径（报告扣紧的核心）：平台计数 / 接口可枚举 / 折叠差额 分开披露
    if (cov && (cov.fetched_total != null || cov.server_total != null)) {
      const auth = cov.auth === "login" ? "登录态" : cov.auth === "anonymous" ? "匿名（受限）" : "未知";
      const platform = cov.platform_total != null ? cov.platform_total : cov.server_total;
      const en = cov.enumerable != null ? cov.enumerable : cov.fetched_total;
      const gap = cov.unreachable != null ? cov.unreachable : (platform && en != null ? Math.max(0, platform - en) : 0);
      const ratio = cov.coverage_ratio;
      const ratioCls = cov.capped ? "neg" : (gap > 0 && !cov.capped ? "neu" : (ratio != null && ratio < 70 ? "neg" : "pos"));
      html += `<div class="sec-title">数据来源与口径</div><div class="panel panel-pad coverage-panel">
        <div class="cov-grid">
          <div><span class="k">采集方式</span><span class="v">${auth}</span></div>
          <div><span class="k">采集时间</span><span class="v num muted">${esc((cov.snap_time || "").slice(0, 19).replace("T", " ") || "—")}</span></div>
          <div><span class="k">评论构成（接口实际取到）</span><span class="v num">一级 ${fmt(cov.top_level)} + 楼中楼 ${fmt(cov.replies)} = <b>${fmt(cov.fetched_total)}</b></span></div>
          <div><span class="k">平台计数</span><span class="v num" title="平台返回的评论总数（cursor.all_count），包含被折叠/仅 App 可见/已过滤的评论">${platform ? fmt(platform) + " 条" : "未提供"}</span></div>
          <div><span class="k">接口可枚举</span><span class="v num" title="分页接口实际能枚举到的评论数（一级 + 楼中楼）">${en != null ? fmt(en) + " 条" : "—"}</span></div>
          <div><span class="k">平台计数 vs 可枚举</span><span class="v num">${ratio != null ? `<b class="${ratioCls}">${ratio}%</b>` : "—"}${gap > 0 ? ` · 差额 ${fmt(gap)} 条（平台折叠/仅 App 可见/已过滤，接口取不到）` : " · 已取全"}</span></div>
          <div><span class="k">主题样本</span><span class="v">${esc((s.sample && s.sample.desc) || "—")}</span></div>
          <div><span class="k">引用核验</span><span class="v num">${fmt(s.citations_verified)} / ${fmt(s.citations_total)} 通过${s.citations_dropped ? ` · 剔除 ${fmt(s.citations_dropped)}` : ""}</span></div>
        </div>
      </div>`;
    }

    // —— 数据总览：情绪环形 + 覆盖率条 + 评论量按天 ——
    if (s.pos_ratio != null) {
      const pn = Math.round((s.pos_ratio / 100) * s.cleaned_count), nn = Math.round((s.neutral_ratio / 100) * s.cleaned_count), gn = Math.max(0, s.cleaned_count - pn - nn);
      const platform = cov.platform_total != null ? cov.platform_total : cov.server_total;
      const en = cov.enumerable != null ? cov.enumerable : cov.fetched_total;
      const gap = cov.unreachable != null ? cov.unreachable : (platform && en != null ? Math.max(0, platform - en) : 0);
      const daily = s.comment_volume_by_day || [];
      html += `<div class="sec-title">数据总览</div><div class="chart-grid">
        <div class="chart-card"><div class="chart-title">情绪分布</div>${chartSentimentDonut(pn, nn, gn)}</div>
        <div class="chart-card"><div class="chart-title">评论覆盖率：平台计数 vs 接口可枚举</div>${chartCoverageBar(platform, en, gap)}
          <div class="ch-kpis"><div><b>${fmt(s.cleaned_count)}</b><span>去重后评论</span></div><div><b>${fmt(s.citations_verified)}/${fmt(s.citations_total)}</b><span>引用核验通过</span></div></div>
        </div>
        ${daily.length >= 2 ? `<div class="chart-card wide"><div class="chart-title">评论量按天分布（最近 ${daily.length} 天）</div>${chartDailyBars(daily)}</div>` : ""}
        ${chartTimeline(s.danmaku_timeline, s.danmaku_peak_s, state.detail ? state.detail.duration_s : 0) ? `<div class="chart-card wide"><div class="chart-title">弹幕时间轴密度（视频进度）</div>${chartTimeline(s.danmaku_timeline, s.danmaku_peak_s, state.detail ? state.detail.duration_s : 0)}</div>` : ""}
      </div>`;
    }

    html += reportVideoContextHtml(s, rep.overall || s.overall || "");

    if (rep.themes && rep.themes.length) {
      html += `<div class="sec-title">主题反馈 · ${rep.themes.length} 个主题 <span class="pill ${rep.use_llm ? "ok" : ""}" style="margin-left:4px">${rep.use_llm ? "LLM 归纳" : "规则分桶"}</span></div><div class="panel panel-pad" style="margin-bottom:10px"><div class="chart-title">各主题声量（条数，颜色=主流情绪）</div>${chartThemeBars(rep.themes)}</div>`;
      // 主题卡片不再单独展示：01–06 的说明与引用统一收进下面的大折叠
      let allRefs = "", refCount = 0;
      rep.themes.forEach((t, i) => {
        const n = t.count ?? (t.comments || []).length;
        allRefs += `<div class="theme-ref-group"><div class="theme-ref-head"><span class="faint num">${String(i + 1).padStart(2, "0")}</span>${esc(t.title)} · ${n} 条
          <span class="pill ${t.sentiment === "正面" ? "ok" : t.sentiment === "负面" ? "failed" : ""}">${esc(t.sentiment)}</span></div>`
          + (t.summary ? `<p class="theme-ref-summary">${esc(t.summary)}</p>` : "");
        for (const c of t.comments || []) {
          refCount += 1;
          allRefs += `<blockquote><b>「${esc(c.content.slice(0, 140))}」</b><footer>${esc(c.author_name)} · 赞 ${fmt(c.like_count)}</footer></blockquote>`;
        }
        allRefs += `</div>`;
      });
      if (refCount || allRefs) html += `<details class="theme-refs"><summary>${refCount ? `查看全部主题与评论引用（${refCount} 条引用）` : "展开主题说明"}</summary>${allRefs}</details>`;
    } else {
      html += `<div class="panel"><p class="empty"><b>没有形成主题</b>评论太少或全部去重后不足 2 条/桶，调大评论上限或换评论多的视频。</p></div>`;
    }

    if (s.aspect_breakdown && s.aspect_breakdown.length) {
      const kw = chartKeywords(s.aspect_breakdown);
      if (kw) html += `<div class="sec-title">高频关键词</div><div class="chart-card wide">${kw}${(s.deep_insights?.text?.top_emotes || []).length ? `<div class="kw-cloud" style="margin-top:10px"><span class="chart-title" style="flex-basis:100%">表情 / 梗</span>${s.deep_insights.text.top_emotes.map((x) => `<span class="kw-chip">${esc(x.name)} ×${x.count}</span>`).join("")}</div>` : ""}</div>`;
      const sc = chartSentimentCompare(s.comment_sentiment, s.danmaku_sentiment);
      if (sc) html += `<div class="sec-title">评论 vs 弹幕情感对比</div><div class="chart-card wide">${sc}</div>`;
      html += `<div class="sec-title">讨论面分布</div><div class="chart-card wide"><div class="chart-title">各反馈维度命中条数与情绪构成（${fmt(s.aspect_breakdown.reduce((a, x) => a + x.count, 0))} 条命中）</div>${chartAspectStacked(s.aspect_breakdown)}</div>`;
    }

    // 深度洞察（文本与讨论）：从分析面板「深度洞察」迁移进报告；高频词在讨论面分布已有，表情/梗并入高频关键词
    const di = s.deep_insights || {}, dit = di.text || {}, did = di.discussion || {};
    if (di && (dit.question_ratio != null || did.dist)) {
      html += `<div class="sec-title">深度洞察（文本与讨论）</div><div class="panel panel-pad">`;
      if (did.dist) {
        html += `<div class="chart-title">讨论深度（楼中楼）</div><div class="kv"><div><span class="k">平均每条评论回复数</span><span class="v num">${fmt(did.avg_replies)}</span></div>`
          + Object.entries(did.dist).map(([k, v]) => `<div><span class="k">回复 ${esc(k)} 条</span><span class="v num">${fmt(v)} 条评论</span></div>`).join("") + `</div>`;
        if ((did.top_discussed || []).length) html += `<p class="muted" style="margin:12px 0 0;font-size:12.5px">最能引发讨论的评论：</p>`
          + did.top_discussed.map((c) => `<blockquote><b>「${esc(c.content)}」</b><footer>${esc(c.author_name)} · ${c.reply_count} 条回复 · 赞 ${fmt(c.like_count)}</footer></blockquote>`).join("");
      }
      if (dit.question_ratio != null) html += `<div class="chart-title" style="margin-top:12px">提问类评论 ${dit.question_ratio}%</div>`
        + ((dit.top_questions || []).length ? dit.top_questions.map((q) => `<blockquote><b>「${esc(q.content)}」</b><footer>${esc(q.author_name)} · 赞 ${fmt(q.like_count)}</footer></blockquote>`).join("") : `<p class="muted" style="margin:6px 0 0;font-size:12.5px">未检测到提问类评论</p>`);
      html += `</div>`;
    }

    // 负面评论专项分析：消极观众在吐槽什么、集中在哪类问题；评论（绿）与弹幕（橙）分列展示
    const neg = (s.deep_insights || {}).negative || {};
    const negDm = neg.danmaku || {};
    if ((neg.count != null && neg.count > 0) || (negDm.count || 0) > 0) {
      const negList = (neg.comments || []).slice(0, 20);
      const negDmList = (negDm.list || []).slice(0, 20);
      const dedupNote = neg.dedup_removed ? `（已去重 ${fmt(neg.dedup_removed)} 条相似重复）` : "";
      html += `<div class="sec-title">负面反馈分析 <span class="pill failed" style="margin-left:4px">评论 ${fmt(neg.count || 0)} 条 · 弹幕 ${fmt(negDm.count || 0)} 条</span></div><div class="panel panel-pad">`;
      html += `<div class="kv"><div><span class="k"><i class="neg-dot comment-dot"></i>负面评论</span><span class="v num">${fmt(neg.count || 0)} 条（占评论 ${neg.share ?? 0}%）${dedupNote}</span></div>`
        + `<div><span class="k"><i class="neg-dot danmaku-dot"></i>负面弹幕</span><span class="v num">${fmt(negDm.count || 0)} 条</span></div>`
        + `<div><span class="k">负面评论累计获赞</span><span class="v num">${fmt(neg.total_likes || 0)}</span></div>`
        + (neg.total_replies ? `<div><span class="k">负面评论累计回复</span><span class="v num">${fmt(neg.total_replies)}</span></div>` : "") + `</div>`;
      if ((neg.top_words || []).length) html += `<div class="chart-title" style="margin-top:12px">负面评论高频词</div><div class="tag-cloud">${neg.top_words.map((w) => `<span class="chip">${esc(w)}</span>`).join("")}</div>`;
      if ((neg.hit_words || []).length) html += `<div class="chart-title" style="margin-top:12px">负面词命中（规则词表）</div><div class="kw-cloud">${neg.hit_words.map((x) => `<span class="kw-chip">${esc(x.word)} ×${x.count}</span>`).join("")}</div>`;
      if ((negDm.hit_words || []).length) html += `<div class="chart-title" style="margin-top:12px">弹幕负面词命中</div><div class="kw-cloud">${negDm.hit_words.map((x) => `<span class="kw-chip dm-chip">${esc(x.word)} ×${x.count}</span>`).join("")}</div>`;
      if ((neg.topics || []).length) {
        html += `<div class="chart-title" style="margin-top:12px">吐槽关注点分布（基于评论）</div><div class="kv">`
          + neg.topics.map((tp) => `<div><span class="k">${esc(tp.name)}</span><span class="v num">${tp.count} 条 · ${tp.share}%${tp.top_likes ? ` · 最高赞 ${fmt(tp.top_likes)}` : ""}</span></div>`).join("") + `</div>`;
      }
      if (negList.length) {
        html += `<div class="chart-title" style="margin-top:12px"><i class="neg-dot comment-dot"></i>负面评论（按赞+回复排序，最多 20 条）</div>`
          + negList.map((c) => `<blockquote class="neg-quote comment"><b>「${esc(String(c.content || "").slice(0, 160))}${String(c.content || "").length > 160 ? "…" : ""}」</b><footer>${esc(c.author_name)} · 赞 ${fmt(c.like_count)}${c.reply_count ? ` · ${c.reply_count} 条回复` : ""}${(c.hits || []).length ? ` · 命中词：${esc((c.hits || []).slice(0, 4).join("、"))}` : ""}</footer></blockquote>`).join("");
      }
      if (negDmList.length) {
        html += `<div class="chart-title" style="margin-top:12px"><i class="neg-dot danmaku-dot"></i>负面弹幕（按时间排序，最多 20 条）</div>`
          + negDmList.map((d) => `<blockquote class="neg-quote danmaku"><b>「${esc(String(d.content || "").slice(0, 80))}」</b><footer>${esc(mmss((d.offset_ms || 0) / 1000))} 处${(d.hits || []).length ? ` · 命中词：${esc((d.hits || []).slice(0, 3).join("、"))}` : ""}</footer></blockquote>`).join("");
      }
      html += `<p class="faint" style="font-size:12px;margin:10px 0 0">负面判定来自规则词表（与全报告情绪分布同一口径）；相似重复已合并；评论与弹幕分开排列——评论偏理性反馈，弹幕更情绪化。</p></div>`;
    } else {
      html += `<div class="sec-title">负面反馈分析</div><div class="panel panel-pad"><p class="empty" style="padding:8px">本次样本中没有判定为负面的评论或弹幕。</p></div>`;
    }

    if (s.top_comments && s.top_comments.length) {
      html += `<div class="sec-title">高赞评论 TOP5</div><div class="panel table-wrap"><table><thead><tr><th>评论</th><th style="width:130px">作者</th><th class="num" style="width:70px">赞</th><th style="width:64px">情绪</th></tr></thead><tbody>`;
      for (const c of s.top_comments.slice(0, 5)) {
        const full = String(c.content || "");
        const clipped = full.length > 110;
        html += `<tr><td><div class="cell-clip" data-full="${esc(full)}">${esc(clipped ? full.slice(0, 110) + "…" : full)}</div>`
          + (clipped ? `<button class="link-btn cell-expand" type="button" data-target="full">展开全文</button>` : "")
          + `</td><td>${esc(c.author_name)}</td><td class="num">${fmt(c.like_count)}</td><td class="${cls(c.sentiment_label)}">${esc(c.sentiment_label)}</td></tr>`;
      }
      html += `</tbody></table></div>`;
    }

    if (s.danmaku_distribution && s.danmaku_distribution.length) {
      html += `<div class="sec-title">弹幕热度分布（按视频进度）</div><div class="chart-card wide"><div class="chart-title">按视频进度（10 等分）的弹幕条数，深色为峰值区间</div>${chartDanmakuBars(s.danmaku_distribution)}</div>`;
    }

    const overall = rep.overall || s.overall || "";

    // 局限与说明（与 HTML 报告同口径，避免两边内容不一致）
    const level = cov.level || "";
    html += `<div class="sec-title">局限与说明</div><div class="panel panel-pad limits-panel"><ul>
      <li>主题与总体结论由模型基于上述样本归纳，可能与全站真实分布存在偏差；代表性以引用原话为准，每条引用均可在库内按评论 ID 回溯。</li>
      <li>本次引用核验：${fmt(s.citations_verified)}/${fmt(s.citations_total)} 条通过，剔除无法回溯的引用 ${fmt(s.citations_dropped)} 条。</li>
      ${["partial", "insufficient", "unknown"].includes(level) ? `<li>数据覆盖不足时，报告结论仅代表已采样本，不应直接当作全站结论；建议登录后重采并重新生成报告。</li>` : ""}
      <li>图表由本地内联 SVG 生成，离线可用，可直接打印为 PDF。</li>
    </ul></div>`;

    html += `<div class="foot-links">
      <a href="#/trace" data-trace="${esc(rep.run_id)}">${icon("clock")}查看本次 Trace</a>
      <span class="mono faint">${esc(rep.run_id)}</span>
    </div>`;
    $("report-page-body").innerHTML = html;
    $("report-page-body").querySelectorAll("[data-trace]").forEach((a) => (a.onclick = (e) => { e.preventDefault(); openTrace(a.dataset.trace); }));
    // 高赞评论「展开全文 / 收起」：完整内容存在 data-full 里，切换显示并去掉两行截断
    $("report-page-body").querySelectorAll(".cell-expand").forEach((btn) => (btn.onclick = () => {
      const cell = btn.parentElement.querySelector(".cell-clip");
      if (!cell) return;
      const expand = btn.dataset.target === "full";
      cell.textContent = expand ? cell.dataset.full : String(cell.dataset.full || "").slice(0, 110) + "…";
      cell.classList.toggle("expanded", expand);
      btn.dataset.target = expand ? "clip" : "full";
      btn.textContent = expand ? "收起" : "展开全文";
    }));
    const regen = $("regen-report");
    if (regen)
      regen.onclick = async () => {
        if (!state.work_pk) return;
        regen.disabled = true;
        regen.textContent = "正在重新生成…";
        try {
          const rep2 = await api("/api/report", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ work_pk: state.work_pk, use_llm: $("usellm").checked, model: $("model").value }),
          });
          state.reportRun = rep2.run_id;
          await selectWork(state.work_pk, { quiet: true });
          renderReport(rep2);
          renderCoverage();
          loadWorksTable();
          toast("已用最新数据重新生成报告");
        } catch (e) {
          toast(String(e.message || e), true);
          regen.disabled = false;
          regen.textContent = "重试";
        }
      };
  }

  function openTrace(runId) {
    state.pendingTraceRun = runId;
    if (window.VidInsightsTrace) window.VidInsightsTrace.show(runId);
    if (location.hash === "#/trace") { route(); return; }
    location.hash = "#/trace";
  }

  const log = () => {}; // 采集流程改为轮播展示，不再逐条输出日志

  function sniffPlatform(text) {
    if (/BV[0-9A-Za-z]{10}/i.test(text)) return "bilibili";
    if (/douyin|v\.douyin|抖音|iesdouyin/i.test(text)) return "douyin";
    return null;
  }
  // 打印 / 导出：打开独立的静态 HTML 报告页（自带打印样式），再用浏览器打印为 PDF
  $("report-page-print").onclick = () => {
    const runId = state.reportRun || (state.detail && state.detail.latest_report && state.detail.latest_report.run_id);
    if (!runId) { toast("还没有可导出的报告", true); return; }
    window.open(apiBase() + `/api/reports/${encodeURIComponent(runId)}/html`, "_blank");
  };

  /* ---------- 评论覆盖率提示 + B 站登录状态（脱敏） ---------- */
  function renderCoverage() {
    const login = state.biliLogin || {};
    const logged = !!login.logged_in;
    const banner = $("coverage-banner");
    const d = state.detail || {};
    // 以作品最新一次采集的覆盖率记录为准（state.coverage 来自本次采集返回值或刷新作品详情时补齐）
    const cov = (d.coverage && (d.coverage.run_id === (state.coverage && state.coverage.run_id) || !state.coverage)) ? d.coverage : (state.coverage || d.coverage || null);
    const L = d.latest;
    let show = false, html = "", canLogin = false;
    if (cov && cov.coverage === "unsupported_platform") {
      // 抖音等无公开评论数据源的平台：说明口径，不引导 B 站登录
      show = true;
      html = `${esc(d.platform === "douyin" ? "抖音" : "该平台")}公开链路不提供评论内容，本作品仅采集到元信息与互动计数（平台评论计数 <b>${fmt(cov.server_total)}</b> 条可得，内容不可得）。报告以数据侧分析为主。`;
      canLogin = false;
    } else if (cov && cov.coverage === "guest_sample") {
      // 抖音游客态样本：采到了部分评论，提示登录可采更全
      show = true;
      html = `抖音游客态采集：已取 <b>${fmt(cov.fetched)}</b> / 平台计数 <b>${fmt(cov.server_total)}</b> 条评论（样本覆盖，其余为平台折叠/敏感过滤）。<b>扫码登录抖音后重新采集可采更全</b>。`;
      canLogin = false;
    } else if (cov && cov.capped) {
      show = true;
      const why = cov.auth === "anonymous" || !logged
        ? "B 站对<b>未登录</b>请求每页只返回 3 条且直接标记「到底了」，无法翻页。"
        : "登录态下接口仍提前返回「到底了」（可能被风控或评论区受限）。";
      html = `评论覆盖率不足：本次仅取到 <b>${fmt(cov.fetched)}</b> 条一级评论 / 平台计数 <b>${fmt(cov.platform_total != null ? cov.platform_total : cov.server_total)}</b> 条（${cov.coverage_ratio ?? "—"}%）。${why}${logged ? "" : "扫码登录 B 站后会自动用登录态重新采集这个视频。"}`;
      canLogin = !logged;
    } else if (cov && cov.unreachable > 0) {
      // 平台计数 > 接口可枚举：差额是平台折叠/仅 App 可见/已过滤的评论，说明清楚，避免误以为漏采
      show = true;
      html = `本次已取到平台接口<b>可枚举的全部</b>评论 <b>${fmt(cov.enumerable != null ? cov.enumerable : d.comment_count)}</b> 条；平台计数 <b>${fmt(cov.platform_total)}</b> 条，差额 <b>${fmt(cov.unreachable)}</b> 条是平台折叠/仅 App 可见/已过滤的评论，接口本身取不到（不是漏采）。`;
      canLogin = false;
    } else if (L && L.reply && d.coverage && d.coverage.coverage_ratio != null && d.coverage.coverage_ratio < 50 && d.coverage.auth === "anonymous") {
      show = true;
      html = `当前为匿名采集，仅取到 <b>${fmt(d.comment_count)}</b> 条 / 平台计数 <b>${fmt(L.reply)}</b> 条。扫码登录 B 站后重新采集可拉满评论。`;
      canLogin = true;
    } else if (!cov && L && L.reply && d.comment_count < L.reply * 0.5 && d.comment_count < 50) {
      show = true;
      html = `已采评论 <b>${fmt(d.comment_count)}</b> 条 / 平台计数 <b>${fmt(L.reply)}</b> 条。${logged ? "登录态已保存，可重新采集以补全评论。" : "当前为匿名采集（每页仅 3 条）。扫码登录 B 站后重新采集可拉取完整评论。"}`;
      canLogin = !logged;
    }
    banner.hidden = !show;
    if (show) $("coverage-text").innerHTML = html;
    // 登录状态与操作统一收敛到右上角一个按钮（未登录→扫码登录；已登录→账号+退出）
    $("bili-login-open-text").textContent = logged ? `B 站已登录${login.uname ? " · " + login.uname : ""}` : "扫码登录 B 站";
    $("bili-login-open").classList.toggle("ok", logged);
    $("bili-login-open").title = logged ? "已登录 B 站，点击查看账号或退出登录" : "扫码登录 B 站，提升评论采集覆盖率";
    $("launch-login-state").textContent = logged ? `B 站已登录${login.uname ? "：" + login.uname : ""} · 评论可正常翻页` : "B 站未登录（匿名评论每页仅 3 条）";
    $("launch-login-btn").innerHTML = logged ? `${icon("check")}已登录，重新采集即可拉满评论` : `${icon("login")}扫码登录 B 站，采集更完整`;
    $("launch-login-btn").dataset.mode = logged ? "logged" : "login";
  }

  /* ---------- 抖音登录状态按钮：与 B 站按钮并列，点开说明卡 ---------- */
  function renderDouyinLogin(d) {
    const isDouyin = d && d.platform === "douyin";
    const btn = $("dy-login-open");
    btn.hidden = false;
    // 拉一次登录态更新文案；未登录时按钮直接发起扫码登录
    api("/api/douyin/login/poll").then((st) => {
      const logged = st.status === "ok";
      $("dy-login-open-text").textContent = logged ? "抖音已登录" : "扫码登录抖音";
      btn.classList.toggle("ok", logged);
    }).catch(() => {});
    btn.onclick = async () => {
      if (!isDouyin) {
        // B 站作品：按钮仍可用（登录一次，抖音评论更全）
        const st = await api("/api/douyin/login/poll").catch(() => ({}));
        if (st.status === "ok") return toast("抖音已登录");
      }
      openDouyinLogin();
    };
  }

  /* 抖音扫码登录弹窗：展示二维码截图 + 轮询状态；成功后自动刷新当前作品评论 */
  let dyQrTimer = null;
  function openDouyinLogin() {
    const old = $("dy-login-modal");
    if (old) old.remove();
    const mask = document.createElement("div");
    mask.id = "dy-login-modal";
    mask.className = "modal-mask";
    mask.innerHTML = `<div class="modal dy-login-modal">
      <div class="modal-head"><b>登录抖音</b><button type="button" class="modal-x" id="dy-cx">${icon("x")}</button></div>
      <div class="dy-login-tabs">
        <button type="button" class="dy-tab on" data-tab="qr">扫码登录</button>
        <button type="button" class="dy-tab" data-tab="cookie">Cookie 粘贴</button>
      </div>
      <div class="dy-login-body" id="dy-body-qr">
        <img id="dy-qr-img" src="" alt="二维码加载中" style="width:210px;height:210px;background:var(--paper-2);border-radius:10px">
        <p class="muted" style="font-size:12.5px;margin:12px 0 0" id="dy-login-tip">二维码生成中…</p>
        <p class="muted" style="font-size:12px;margin:6px 0 0">打开抖音 App「扫一扫」；登录态仅保存在本机，用于采集评论。</p>
      </div>
      <div class="dy-login-body" id="dy-body-cookie" hidden>
        <p class="muted" style="font-size:12.5px;margin:4px 0 10px;line-height:1.6">① Chrome 打开 douyin.com 并登录 → ② 按 F12 打开控制台 → ③ 输入 <code>copy(document.cookie)</code> 回车 → ④ 在此粘贴：</p>
        <textarea id="dy-cookie-input" rows="5" placeholder="name=value; name=value; ..." style="width:100%;font-size:11.5px"></textarea>
        <button class="btn sm" id="dy-cookie-save" type="button" style="margin-top:8px">保存并登录</button>
        <p class="muted" id="dy-cookie-tip" style="font-size:12px;margin:8px 0 0"></p>
      </div>
    </div>`;
    document.body.appendChild(mask);
    const close = () => { mask.remove(); if (dyQrTimer) { clearInterval(dyQrTimer); dyQrTimer = null; } };
    $("dy-cx").onclick = close;
    mask.querySelectorAll(".dy-tab").forEach((tab) => (tab.onclick = () => {
      mask.querySelectorAll(".dy-tab").forEach((t) => t.classList.toggle("on", t === tab));
      $("dy-body-qr").hidden = tab.dataset.tab !== "qr";
      $("dy-body-cookie").hidden = tab.dataset.tab !== "cookie";
    }));
    $("dy-cookie-save").onclick = async () => {
      const tip = $("dy-cookie-tip");
      tip.textContent = "保存中…";
      try {
        const r = await api("/api/douyin/login/cookie", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ cookie: $("dy-cookie-input").value }) });
        if (r.logged_in) {
          tip.innerHTML = `<b style="color:var(--accent-ink)">登录态已保存 ✓</b> 重新采集当前作品即可拉取更多评论`;
          $("dy-login-open-text").textContent = "抖音已登录";
          setTimeout(close, 1600);
          if (state.work_pk && state.detail && state.detail.platform === "douyin") loadComments();
        } else {
          tip.textContent = r.hint || "已保存，但未见登录态字段";
        }
      } catch (e) {
        tip.textContent = String(e.message || e).slice(0, 120);
      }
    };
    mask.onclick = (e) => { if (e.target === mask) close(); };
    const poll = async () => {
      try {
        const st = await api("/api/douyin/login/poll");
        if (st.qr_path) {
          $("dy-qr-img").src = `${apiBase()}/api/douyin/login/qr-image?t=${Date.now()}`;
          $("dy-login-tip").textContent = "等待扫码…";
        }
        if (st.status === "ok") {
          $("dy-login-tip").innerHTML = `<b style="color:var(--accent-ink)">登录成功 ✓</b> 重新采集当前作品即可拉取更多评论`;
          clearInterval(dyQrTimer); dyQrTimer = null;
          setTimeout(close, 1800);
          if (state.work_pk && state.detail && state.detail.platform === "douyin") loadComments();
        } else if (st.status === "expired" || st.status === "failed") {
          $("dy-login-tip").textContent = st.error || "登录未完成，请重试";
          clearInterval(dyQrTimer); dyQrTimer = null;
        }
      } catch (e) {}
    };
    poll();
    dyQrTimer = setInterval(poll, 2500);
  }
  async function refreshBiliLogin() {
    try { state.biliLogin = await api("/api/bili/login/status"); } catch (e) { state.biliLogin = { logged_in: false }; }
    renderCoverage();
  }

  // 扫码登录弹窗
  const qrState = { key: null, timer: null, deadline: 0, polling: false, reingestBvid: null, maxComments: 1000, useLlm: true, model: null, loggedInAtOpen: false };
  function stopQrTimers() { if (qrState.timer) { clearTimeout(qrState.timer); qrState.timer = null; } qrState.key = null; }
  function setLoginStatus(kind, text) {
    const box = $("bili-login-status");
    box.className = "login-status " + kind;
    $("bili-login-status-text").textContent = text;
  }
  function openBiliLogin(opts = {}) {
    qrState.reingestBvid = opts.reingestBvid || null;
    qrState.maxComments = opts.maxComments || 1000;
    // 登录成功后自动重采会顺带生成报告：沿用主界面的 LLM 开关与模型选择，避免登录重采静默退回规则版
    qrState.useLlm = opts.useLlm === undefined ? !!$("usellm").checked : !!opts.useLlm;
    qrState.model = opts.model || ($("model").value || null);
    qrState.loggedInAtOpen = !!(state.biliLogin && state.biliLogin.logged_in);
    $("bili-reingest-step").hidden = !qrState.reingestBvid;
    $("bili-login-err").hidden = true;
    $("bili-logout-btn").hidden = !(state.biliLogin && state.biliLogin.logged_in);
    // 若已有登录态且正有/刚有重采任务，打开弹窗时直接显示重采进度而不是再生成二维码
    if (state.biliLogin && state.biliLogin.logged_in) resumeReingestIfAny();
    $("bili-login-account").textContent = state.biliLogin && state.biliLogin.logged_in ? `当前已登录${state.biliLogin.uname ? "：" + state.biliLogin.uname : ""}（${(state.biliLogin.saved_at || "").slice(0, 16).replace("T", " ")} 保存）` : "";
    $("bili-reingest-box").hidden = true;
    $("bili-modal").hidden = false;
    document.body.classList.add("modal-open");
    startQr();
  }
  function closeBiliLogin() {
    stopQrTimers();
    if (typeof stopReingestPoll === "function") stopReingestPoll();
    $("bili-modal").hidden = true;
    document.body.classList.remove("modal-open");
    renderCoverage();
  }
  async function startQr() {
    stopQrTimers();
    $("bili-login-err").hidden = true;
    $("bili-login-countdown").textContent = "";
    $("bili-qr").innerHTML = `<div class="login-qr-loading"><span class="spinner"></span>正在生成二维码…</div>`;
    setLoginStatus("waiting", "正在生成二维码…");
    try {
      const r = await api("/api/bili/login/qr", { method: "POST" });
      qrState.key = r.qrcode_key;
      qrState.deadline = Date.now() + (r.expires_in || 180) * 1000;
      $("bili-qr").innerHTML = r.svg;
      setLoginStatus("waiting", "请用手机哔哩哔哩 App 扫码");
      schedulePoll(1500);
      tickCountdown();
    } catch (e) {
      $("bili-qr").innerHTML = `<div class="login-qr-loading err-text">${esc(String(e.message || e))}</div>`;
      setLoginStatus("error", "二维码生成失败");
    }
  }
  function tickCountdown() {
    if (!qrState.key || $("bili-modal").hidden) return;
    const left = Math.max(0, Math.round((qrState.deadline - Date.now()) / 1000));
    $("bili-login-countdown").textContent = left > 0 ? `二维码 ${left} 秒后过期` : "";
    if (left > 0) setTimeout(tickCountdown, 1000);
  }
  function schedulePoll(ms) {
    if (qrState.timer) clearTimeout(qrState.timer);
    qrState.timer = setTimeout(pollQr, ms);
  }
  async function pollQr() {
    if (!qrState.key || $("bili-modal").hidden || qrState.polling) return;
    qrState.polling = true;
    const key = qrState.key;
    try {
      const r = await api("/api/bili/login/poll", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ qrcode_key: key, reingest_bvid: qrState.reingestBvid, max_comments: qrState.maxComments, use_llm: qrState.useLlm, model: qrState.model }) });
      if (key !== qrState.key) return; // 已刷新/关闭
      if (r.status === "waiting_scan") { setLoginStatus("waiting", "等待扫码…"); schedulePoll(1600); }
      else if (r.status === "waiting_confirm") { setLoginStatus("confirm", "已扫码，请在手机上点「确认登录」"); schedulePoll(1200); }
      else if (r.status === "expired") { setLoginStatus("expired", "二维码已过期，请点「刷新二维码」"); $("bili-login-countdown").textContent = ""; qrState.key = null; }
      else if (r.status === "success") {
        qrState.key = null;
        setLoginStatus("success", `登录成功${r.uname ? "：" + r.uname : ""}，Cookie 已保存到本机`);
        $("bili-login-account").textContent = `已登录${r.uname ? "：" + r.uname : ""}（${(r.saved_at || "").slice(0, 16).replace("T", " ")} 保存）`;
        $("bili-logout-btn").hidden = false;
        $("bili-login-countdown").textContent = "";
        $("bili-qr").innerHTML = `<div class="login-qr-done">${icon("check")}<span>已登录</span></div>`;
        state.biliLogin = { logged_in: true, uname: r.uname || "", saved_at: r.saved_at || "" };
        refreshBiliLogin(); // 顶部按钮 / 启动页状态立即变为已登录
        if (r.reingest && (r.reingest.started || r.reingest.status === "running")) {
          // 登录态重采要跑 1~2 分钟：不阻塞轮询，立刻在弹窗里显示进度，并开始轮询重采任务
          beginReingestProgress();
        } else if (r.reingest_error) {
          $("bili-login-err").hidden = false; $("bili-login-err").textContent = `登录成功，但自动重采失败：${r.reingest_error}`;
        } else {
          setTimeout(() => { if (!$("bili-modal").hidden) closeBiliLogin(); }, 1200);
        }
      } else {
        $("bili-login-err").hidden = false; $("bili-login-err").textContent = r.message || "登录状态异常，请刷新二维码重试";
        setLoginStatus("error", "登录未完成"); qrState.key = null;
      }
    } catch (e) {
      if (key !== qrState.key) return;
      $("bili-login-err").hidden = false; $("bili-login-err").textContent = String(e.message || e);
      schedulePoll(3000); // 网络抖动：稍后自动重试
    } finally {
      qrState.polling = false;
    }
  }
  async function resumeReingestIfAny() {
    try {
      const j = await api("/api/bili/login/reingest");
      if (j.status === "running") {
        $("bili-qr").innerHTML = `<div class="login-qr-done">${icon("check")}<span>已登录</span></div>`;
        setLoginStatus("success", `已登录${state.biliLogin.uname ? "：" + state.biliLogin.uname : ""}，正在用登录态重采评论…`);
        beginReingestProgress();
      }
    } catch (e) {}
  }
  // 自动重采进度：轮询 /api/bili/login/reingest，完成后刷新看板
  let reingestTimer = null;
  function stopReingestPoll() { if (reingestTimer) { clearTimeout(reingestTimer); reingestTimer = null; } }
  function beginReingestProgress() {
    stopReingestPoll();
    $("bili-reingest-box").hidden = false;
    $("bili-reingest-msg").textContent = "已用登录态开始重采评论…";
    $("bili-reingest-detail").textContent = "";
    $("bili-reingest-close").hidden = true;
    pollReingest();
  }
  async function pollReingest() {
    if ($("bili-modal").hidden) { stopReingestPoll(); return; }
    let j;
    try { j = await api("/api/bili/login/reingest"); } catch (e) { reingestTimer = setTimeout(pollReingest, 2000); return; }
    if ($("bili-modal").hidden) return;
    if (j.status === "running") {
      $("bili-reingest-msg").textContent = j.phase === "report" ? "评论已采完，正在重新生成报告…" : `正在用登录态采集评论… 已用 ${Math.round(j.elapsed_s || 0)} 秒`;
      $("bili-reingest-detail").textContent = j.comments != null ? `已采 ${fmt(j.comments)} 条一级评论 + ${fmt(j.replies || 0)} 条楼中楼（全站 ${fmt(j.server_total || 0)} 条）` : "登录态采集约需 1~2 分钟（限速 1.2 秒/请求），请稍候，不要关闭页面";
      reingestTimer = setTimeout(pollReingest, 1500);
    } else if (j.status === "done") {
      $("bili-reingest-msg").textContent = `重采完成：评论 ${fmt(j.comments)} 条 + 楼中楼 ${fmt(j.replies)} 条`;
      const cov = j.coverage || {};
      $("bili-reingest-detail").textContent = `全站 ${fmt(j.server_total || 0)} 条 · 覆盖 ${cov.coverage_ratio != null ? cov.coverage_ratio + "%" : "—"}${cov.coverage === "target_reached" ? "（已按评论上限采满）" : ""} · 报告已重新生成（${j.themes || 0} 个主题）`;
      $("bili-reingest-close").hidden = false;
      state.coverage = cov;
      toast(`已用登录态重采：评论 ${j.comments} 条 + 楼中楼 ${j.replies} 条`);
      try {
        await selectWork(j.work_pk, { quiet: true });
        renderCoverage();
        if (state.dataTab === "comments") loadComments();
      } catch (e) {}
    } else if (j.status === "error") {
      $("bili-reingest-msg").textContent = "重采未完成";
      $("bili-reingest-detail").textContent = j.message || "请稍后在分析面板重新采集";
      $("bili-reingest-close").hidden = false;
    } else {
      $("bili-reingest-msg").textContent = "登录成功";
      $("bili-reingest-close").hidden = false;
    }
  }

  async function biliLogout() {
    try {
      await api("/api/bili/login", { method: "DELETE" });
      toast("已退出 B 站登录，本机保存的 Cookie 已删除");
      await refreshBiliLogin();
      $("bili-logout-btn").hidden = true;
      $("bili-login-account").textContent = "";
      if (!$("bili-modal").hidden) startQr();
    } catch (e) { toast(String(e.message || e), true); }
  }
  $("bili-modal-close").onclick = closeBiliLogin;
  $("bili-modal").addEventListener("click", (e) => { if (e.target === $("bili-modal")) closeBiliLogin(); });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape" && !$("bili-modal").hidden) closeBiliLogin(); });
  $("bili-qr-refresh").onclick = startQr;
  $("bili-reingest-close").onclick = async () => {
    closeBiliLogin();
    // 重采完成后点「完成，查看结果」：刷新当前作品的详情、覆盖率与评论列表
    if (state.work_pk) {
      await selectWork(state.work_pk, { quiet: true });
      renderCoverage();
      if (state.dataTab === "comments") loadComments();
    }
  };
  $("bili-logout-btn").onclick = biliLogout;
  $("bili-login-open").onclick = () => openBiliLogin({ reingestBvid: state.detail ? state.detail.bvid : null, maxComments: +$("maxc").value || 1000 });
  $("launch-login-btn").onclick = () => {
    if ($("launch-login-btn").dataset.mode === "logged") toast("B 站已登录，直接输入链接重新采集即可拉满评论");
    else openBiliLogin({});
  };

  /* ---------- 分析面板底部全宽对话框 ---------- */
  function updateDockContext() {
    const ctx = state.dockCtx;
    $("dock-context").hidden = !ctx;
    if (ctx) $("dock-ctx-title").textContent = ctx.title.length > 26 ? ctx.title.slice(0, 26) + "…" : ctx.title;
    const input = $("dash-ask-q");
    if (input) input.placeholder = ctx ? "针对这个视频继续追问，例如：观众主要在吐槽什么？" : "直接问 AI，例如：库里哪个视频互动率最高？BV1GJ411x7h7 的观众在聊什么？";
  }
  $("dock-ctx-clear").onclick = () => { state.dockCtx = null; updateDockContext(); $("dash-ask-q").focus(); };

  function autoGrow(el, max) {
    el.style.height = "auto";
    el.style.height = Math.min(max, el.scrollHeight) + "px";
  }
  $("dash-ask-q").addEventListener("input", () => autoGrow($("dash-ask-q"), 140));
  $("dash-ask-q").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); dashAsk(); }
  });

  // 发送：底部对话框形变飞入「细节对话」，再在对话页里流式执行
  function dashAsk() {
    if (state.transitioning) return;
    const q = $("dash-ask-q").value.trim();
    if (!q) {
      const box = $("dock-composer");
      box.classList.remove("shake"); void box.offsetWidth; box.classList.add("shake");
      return toast("先输入你的问题", true);
    }
    const ctx = state.dockCtx ? { pk: state.dockCtx.pk, title: state.dockCtx.title } : null;
    state.pendingAsk = { text: q, ctx };
    state.dockCtx = null;
    updateDockContext();
    flyToChat(q);
    $("dash-ask-q").value = "";
    $("dash-ask-q").style.height = "auto";
  }
  $("dash-ask-go").onclick = dashAsk;

  function flyToChat(typed) {
    const src = $("dock-composer");
    const from = src.getBoundingClientRect();
    const hadFocus = document.activeElement === $("dash-ask-q");
    state.transitioning = true;
    // 先把路由切过去（同步调用 route，避免等 hashchange 一帧的抖动）
    location.hash = "#/agent";
    route();
    const dst = $("agent-composer");
    const to = dst.getBoundingClientRect();
    const finish = () => {
      state.transitioning = false;
      dst.classList.remove("morph-hidden");
      const ghost = document.querySelector(".dock-fly");
      if (ghost) ghost.remove();
      if (hadFocus) $("agent-q").focus();
    };
    if (reduceMotion() || !from.width || !to.width) { finish(); return; }
    dst.classList.add("morph-hidden");
    // 克隆底部输入框做「形变飞行」：从底部全宽矩形过渡到对话页输入框的位置与尺寸
    const ghost = document.createElement("div");
    ghost.className = "dock-fly";
    ghost.setAttribute("aria-hidden", "true");
    ghost.innerHTML = `<div class="dock-composer">${src.innerHTML}</div>`;
    const gta = ghost.querySelector("textarea");
    if (gta) { gta.value = typed || ""; gta.style.height = "auto"; gta.style.height = Math.min(140, gta.scrollHeight) + "px"; }
    ghost.style.cssText = `position:fixed;left:${from.left}px;top:${from.top}px;width:${from.width}px;height:${from.height}px;z-index:80;pointer-events:none;`;
    document.body.appendChild(ghost);
    const dx = to.left - from.left, dy = to.top - from.top, sx = to.width / from.width, sy = to.height / from.height;
    const anim = ghost.animate(
      [
        { transform: "translate(0,0) scale(1,1)", opacity: 1, offset: 0 },
        { transform: `translate(${dx * 0.35}px, ${dy * 0.55 - 10}px) scale(${1 + (sx - 1) * 0.35}, ${1 + (sy - 1) * 0.55})`, opacity: 1, offset: 0.55 },
        { transform: `translate(${dx}px, ${dy}px) scale(${sx}, ${sy})`, opacity: 0.25, offset: 1 },
      ],
      { duration: 560, easing: "cubic-bezier(.22,.8,.24,1)", fill: "forwards" }
    );
    // 对话页元素依次入场
    const view = $("view-agent");
    view.classList.add("arriving");
    anim.onfinish = () => {
      view.classList.remove("arriving");
      finish();
      view.classList.add("landed");
      setTimeout(() => view.classList.remove("landed"), 700);
    };
    setTimeout(() => { if (state.transitioning) { anim.cancel(); view.classList.remove("arriving"); finish(); } }, 900);
  }

  $("go").onclick = async () => {
    const bvid = $("bvid").value.trim();
    if (!bvid) return toast("先填一个视频链接或 BV 号", true);
    const platform = sniffPlatform(bvid);
    if (platform === "douyin") {
      // 抖音口令直接走公开分享页链路：自动清洗口令 → 短链还原 → 分享页解析
      // 评论/弹幕抖音公开侧拿不到，报告会如实披露口径
      toast("识别到抖音口令：正在解析分享页…");
    }
    startCarousel();
    $("go").disabled = true;
    let goSec = 0;
    const goTimer = setInterval(() => {
      goSec += 1;
      $("go").innerHTML = `${icon("clock")}处理中… ${goSec}s`;
    }, 1000);
    $("go").innerHTML = `${icon("clock")}处理中…`;
    try {
      log("① 采集：作品信息 / 评论（含楼中楼）/ 弹幕 → 落库");
      const ing = await api("/api/ingest", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ bvid, max_comments: +$("maxc").value || 100 }),
      });
      log(`   完成：${esc(ing.title)}（评论 ${ing.comments_fetched} + 楼中楼 ${ing.replies_fetched} / 弹幕 ${ing.danmaku_fetched}）run=${esc(ing.run_id)}`);
      if (ing.platform === "douyin") {
        log(`   <span class="log-warn">ℹ️ 抖音公开链路仅得元信息与互动计数（赞/评/转/藏），评论内容与弹幕无公开数据源，报告以数据侧分析为主</span>`);
      }
      // 评论与弹幕已采完，轮播推进到「归纳报告」
      $("carousel-track").querySelectorAll(".carousel-slide").forEach((s, n) => s.classList.toggle("on", n === 3));
      $("carousel-dots").querySelectorAll("i").forEach((d, n) => d.classList.toggle("on", n === 3));
      const cov = ing.comment_coverage || {};
      state.coverage = cov;
      try { state.detail = await api(`/api/works/${ing.work_pk}`); } catch (e) {}
      if (cov.capped) {
        log(`   <span class="log-warn">⚠️ 评论覆盖率不足：仅取到 ${cov.fetched} 条 / 全站 ${cov.server_total} 条（${cov.coverage_ratio ?? "—"}%）。${esc(cov.note || "")}</span>`);
        if (cov.auth === "anonymous") {
          // 匿名被截断：先把视频落库并展示，然后自动弹出扫码登录，扫码成功后自动重采
          log("   评论被平台限流截断：即将弹出 B 站扫码登录，登录成功后自动重采这个视频");
        }
      } else if (cov.coverage === "unsupported_platform") {
        // 抖音等平台无公开评论数据源：不弹登录、不告警，口径已在上面说明
      } else if (cov.coverage === "target_reached") {
        log(`   <span class="log-warn">ℹ️ 已按评论上限 ${cov.requested} 条采集（全站 ${cov.server_total} 条），调大评论上限可继续采集</span>`);
      }
      log("② 分析：清洗去重 → 主题归纳 → 引用核验 → 生成报告" + ($("usellm").checked ? "（LLM 归纳，可能要几十秒）" : "（规则版）"));
      const rep = await api("/api/report", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ work_pk: ing.work_pk, use_llm: $("usellm").checked, model: $("model").value }),
      });
      log(`   完成：${rep.themes.length} 个主题，负面 ${rep.stats ? rep.stats.neg_ratio : "—"}%，run=${esc(rep.run_id)}`);
      state.reportRun = rep.run_id;
      stopCarousel();
      await selectWork(ing.work_pk, { quiet: true });
      renderCoverage();
      loadDataTab();
      $("dash-scroll").scrollTo({ top: 0, behavior: reduceMotion() ? "auto" : "smooth" });
      toast(`报告已生成：${rep.themes.length} 个主题`);
      if (cov.capped && cov.auth === "anonymous") {
        // 评论只采到 3 条：不假装成功，直接引导扫码登录（成功后自动用登录态重采并刷新看板）
        openBiliLogin({ reingestBvid: ing.work_id || ing.bvid, maxComments: +$("maxc").value || 1000 });
      }
    } catch (e) {
      stopCarousel();
      $("err").hidden = false;
      $("err").textContent = String(e.message || e);
    } finally {
      stopCarousel();
      clearInterval(goTimer);
      $("go").disabled = false;
      $("go").innerHTML = `${icon("spark")}开始 AI 分析`;
    }
  };
  $("bvid").addEventListener("keydown", (e) => { if (e.key === "Enter") $("go").click(); });

  /* ---------- 采集历史 ---------- */
  async function loadWorksTable() {
    const tb = $("works-table").querySelector("tbody");
    try {
      const works = await api("/api/works");
      state.works = works;
      if (!works.length) {
        tb.innerHTML = `<tr><td colspan="7"><p class="empty"><b>还没有采集记录</b>到分析面板输入一个链接或 BV 号开始。</p></td></tr>`;
        return;
      }
      tb.innerHTML = works.map((w, idx) => {
        const rep = w.latest_report;
        const repCell = rep
          ? `<td class="rep-cell" data-pk="${w.work_pk}">
              <span class="rep-caret" title="展开报告详情">▸</span>
              ${rep.is_stale ? `<span class="pill failed" title="生成时 ${rep.comments_at_generation} 条评论，当前 ${rep.current_comments} 条">数据已过期</span>` : ""}
              <button class="row-btn" type="button" data-report="${w.work_pk}" title="查看分析报告（${esc(when(rep.created_at))}）">${icon("doc")}分析报告</button>
              <button class="row-btn" type="button" data-open="${w.work_pk}" title="进入分析面板查看该报告与数据">${icon("gauge")}分析面板</button>
            </td>`
          : `<td class="rep-cell" data-pk="${w.work_pk}"><span class="faint" style="font-size:12px">未生成</span></td>`;
        // 标题最多两行（CSS line-clamp），溢出自动省略；无展开按钮——点击行进面板后可看完整标题
        const fullTitle = String(w.title || "");
        const titleCell = `<td><b class="title-clip2" title="${esc(fullTitle)}">${esc(fullTitle)}</b><span class="sub mono">${esc(w.bvid)}</span></td>`;
        return `<tr data-pk="${w.work_pk}">
        <td class="pick-cell"><input type="checkbox" class="row-pick" data-pick="${w.work_pk}" aria-label="选择记录 ${idx + 1}"></td>
        <td class="idx-cell num">${idx + 1}</td>
        ${titleCell}
        <td>${esc(w.author_name)}</td>
        <td class="num">${fmt(w.comment_count)}</td>
        <td class="num">${fmt(w.latest_play)}</td>
        <td class="num">${fmt(w.latest_like)}</td>
        <td class="num muted">${esc(w.latest_snap_time || "—")}</td>
        ${repCell}</tr>`;
      }).join("");
      tb.querySelectorAll("tr[data-pk]").forEach((tr) => {
        const pk = +tr.dataset.pk;
        tr.querySelectorAll("td:not(.rep-cell):not(.pick-cell)").forEach((td) => (td.onclick = (e) => {
          if (e.target.closest(".row-pick")) return;
          selectWork(pk, { toDashboard: true });
        }));
        const repCell = tr.querySelector(".rep-cell");
        if (repCell && repCell.querySelector(".rep-caret")) {
          repCell.querySelector(".rep-caret").onclick = (e) => { e.stopPropagation(); toggleReportRow(tr, pk); };
          repCell.querySelector("[data-open]").onclick = (e) => { e.stopPropagation(); selectWork(pk, { toDashboard: true }); };
          repCell.querySelector("[data-report]").onclick = async (e) => {
            e.stopPropagation();
            const w = (state.works || []).find((x) => x.work_pk === pk);
            if (!w || !w.latest_report) return;
            state.reportRun = w.latest_report.run_id;
            await selectWork(pk, { quiet: true });
            location.hash = "#/report";
          };
          // 点单元格其他空白区域展开详情
          repCell.onclick = (e) => { if (!e.target.closest("button, .rep-caret")) { e.stopPropagation(); toggleReportRow(tr, pk); } };
        }
        const pick = tr.querySelector(".row-pick");
        if (pick) pick.onclick = (e) => { e.stopPropagation(); };
        if (pick) pick.onchange = () => syncBulkDeleteState();
      });
      updateBulkDeleteButton();
    } catch (e) {
      tb.innerHTML = `<tr><td colspan="7"><p class="empty err-text">${esc(String(e.message || e))}</p></td></tr>`;
    }
  }

  function toggleReportRow(tr, pk) {
    const existing = tr.nextElementSibling;
    if (existing && existing.classList.contains("report-row")) { existing.remove(); tr.classList.remove("report-row-open"); return; }
    document.querySelectorAll("#works-table .report-row").forEach((r) => r.remove());
    const w = (state.works || []).find((x) => x.work_pk === pk);
    const rep = w && w.latest_report;
    if (!rep) return;
    const row = document.createElement("tr");
    row.className = "report-row";
    tr.classList.add("report-row-open");
    row.innerHTML = `<td colspan="7"><div class="kv">
      <div><span class="k">报告时间</span><span class="v num muted">${esc(when(rep.created_at))}</span></div>
      <div><span class="k">主题 / 负面占比</span><span class="v num">${rep.theme_count} 主题 · ${rep.neg_ratio != null ? rep.neg_ratio + "%" : "—"}</span></div>
      <div><span class="k">归纳方式</span><span class="v">${rep.use_llm ? '<span class="pill ok">LLM</span>' : '<span class="pill">规则</span>'}</span></div>
      <div><span class="k">数据口径</span><span class="v num">生成时 ${fmt(rep.comments_at_generation)} 条 / 当前 ${fmt(rep.current_comments)} 条${rep.is_stale ? ' · <span class="pill failed">已过期</span>' : ''}</span></div>
      <div><span class="k">覆盖率</span><span class="v num">${rep.coverage && rep.coverage.coverage_ratio != null ? rep.coverage.coverage_ratio + "%" : "—"}${rep.coverage && rep.coverage.server_total ? "（全站 " + fmt(rep.coverage.server_total) + " 条）" : ""}</span></div>
      <div><span class="k">run_id</span><span class="v mono">${esc(rep.run_id)}</span></div>
      <div><span class="k">继续查看</span><span class="v"><a href="#/trace" data-trace="${esc(rep.run_id)}">${icon("clock")}查看本次 Trace</a></span></div>
    </div></td>`;
    row.querySelector("[data-trace]").onclick = (e) => { e.preventDefault(); openTrace(rep.run_id); };
    tr.after(row);
  }
  $("works-refresh").onclick = loadWorksTable;
  // 全选框：勾/取消所有行选框
  $("works-pick-all").onclick = (e) => {
    e.stopPropagation();
  };
  $("works-pick-all").onchange = () => {
    const on = $("works-pick-all").checked;
    document.querySelectorAll("#works-table .row-pick").forEach((b) => (b.checked = on));
    syncBulkDeleteState();
  };

  // 批量删除：勾选 ≥1 条后「删除所选」亮起；确认用页面内弹层（原生 confirm 常被浏览器拦截）
  function checkedPks() {
    return Array.from(document.querySelectorAll("#works-table .row-pick:checked")).map((c) => +c.dataset.pick);
  }
  function syncBulkDeleteState() {
    const btn = $("works-delete");
    if (!btn) return;
    const n = checkedPks().length;
    btn.disabled = n === 0;
    btn.innerHTML = n ? `${icon("trash")}删除所选（${n}）` : `${icon("trash")}删除所选`;
    // 全选框联动
    const all = $("works-pick-all");
    const boxes = Array.from(document.querySelectorAll("#works-table .row-pick"));
    if (all) {
      all.checked = boxes.length > 0 && boxes.every((b) => b.checked);
      all.indeterminate = boxes.some((b) => b.checked) && !all.checked;
    }
  }
  function updateBulkDeleteButton() {
    syncBulkDeleteState();
    const btn = $("works-delete");
    if (!btn) return;
    btn.onclick = async () => {
      const pks = checkedPks();
      if (!pks.length) return;
      const names = pks.map((pk) => (state.works || []).find((w) => w.work_pk === pk)).filter(Boolean).map((w) => `「${(w.title || "").slice(0, 20)}${(w.title || "").length > 20 ? "…" : ""}」`);
      openDelConfirm(pks, names);
    };
  }
  function openDelConfirm(pks, names) {
    const old = $("del-confirm-mask");
    if (old) old.remove();
    const mask = document.createElement("div");
    mask.id = "del-confirm-mask";
    mask.className = "modal-mask";
    mask.innerHTML = `<div class="modal del-confirm-modal">
      <div class="modal-head"><b>删除 ${pks.length} 条洞察记录</b><button type="button" class="modal-x" id="del-cx">${icon("x")}</button></div>
      <div class="del-confirm-body">
        <p>将永久删除以下记录及其全部数据（评论 / 弹幕 / 快照 / 报告 / Trace）：</p>
        <ul>${names.slice(0, 5).map((n) => `<li>${n}</li>`).join("")}${names.length > 5 ? `<li class="muted">…等共 ${names.length} 条</li>` : ""}</ul>
        <p class="del-confirm-warn"><b>此操作不可撤销。</b></p>
      </div>
      <div class="del-confirm-foot">
        <button class="btn ghost sm" id="del-cancel" type="button">取消</button>
        <button class="btn danger sm" id="del-go" type="button">${icon("trash")}确认删除</button>
      </div>
    </div>`;
    document.body.appendChild(mask);
    const close = () => mask.remove();
    $("del-cx").onclick = close;
    $("del-cancel").onclick = close;
    mask.onclick = (e) => { if (e.target === mask) close(); };
    $("del-go").onclick = async () => {
      close();
      let ok = 0, fail = 0;
      for (const pk of pks) {
        try {
          await api(`/api/works/${pk}`, { method: "DELETE" });
          ok++;
          if (state.work_pk === pk) {
            state.work_pk = null;
            state.detail = null;
            location.hash = "#/dashboard";
            refreshDashboard();
          }
        } catch (e) {
          fail++;
          toast(`删除 pk=${pk} 失败：${String(e.message || e).slice(0, 80)}`, true);
        }
      }
      if (ok) toast(`已删除 ${ok} 条记录${fail ? `，${fail} 条失败` : ""}`);
      loadWorksTable();
    };
  }

  /* ---------- 数据维度（并入分析面板） ---------- */
  function loadDataTab() {
    if (!state.work_pk || $("dash-result").hidden) return;
    if (state.dataTab === "comments") loadComments();
    if (state.dataTab === "danmaku") loadDanmaku();
    if (state.dataTab === "metrics") loadMetrics();
    if (state.dataTab === "audience") loadAudience();
  }
  $("data-tabs").querySelectorAll("button").forEach((b) => (b.onclick = () => {
    $("data-tabs").querySelectorAll("button").forEach((x) => x.classList.remove("on"));
    b.classList.add("on");
    state.dataTab = b.dataset.tab;
    ["comments", "danmaku", "metrics", "audience"].forEach((t) => ($("sub-" + t).hidden = t !== state.dataTab));
    loadDataTab();
  }));
  $("comments-refresh").onclick = () => loadComments();

  async function loadComments() {
    const pk = state.work_pk;
    if (!pk) return;
    const tb = $("comments-table").querySelector("tbody");
    tb.innerHTML = `<tr><td colspan="5"><p class="empty">加载中…</p></td></tr>`;
    try {
      const rows = await api(`/api/works/${pk}/comments?limit=${+$("climit").value || 100}&min_like=${+$("minlike").value || 0}`);
      if (!rows.length) {
        const note = `<p class="empty">没有符合条件的评论</p>`;
        return void (tb.innerHTML = `<tr><td colspan="5">${note}</td></tr>`);
      }
      tb.innerHTML = rows.map((c) => `<tr class="${c.is_reply ? "row-reply" : "row-top"}">
        <td>${c.is_reply ? '<span class="pill skipped">楼中楼</span>' : '<span class="pill ok type-top">主评论</span>'}</td>
        <td>${esc(c.author_name)}</td>
        <td><div class="cell-clip">${esc(c.content.slice(0, 200))}</div></td>
        <td class="num">${fmt(c.like_count)}</td>
        <td class="num muted">${esc(c.published_at || "—")}</td></tr>`).join("");
    } catch (e) {
      tb.innerHTML = `<tr><td colspan="5"><p class="empty err-text">${esc(String(e.message || e))}</p></td></tr>`;
    }
  }

  async function loadDanmaku() {
    const pk = state.work_pk;
    if (!pk) return;
    try {
      const d = await api(`/api/works/${pk}/danmaku?limit=500`);
      const dist = {};
      for (const x of d) dist[Math.floor(x.offset_ms / 30000)] = (dist[Math.floor(x.offset_ms / 30000)] || 0) + 1;
      const max = Math.max(...Object.values(dist), 1);
      const rows = Object.entries(dist).sort((a, b) => a[0] - b[0]);
      $("danmaku-dist").innerHTML = rows.length
        ? `<div class="cols">${rows.map(([b, c]) => `<div class="col ${c === max ? "peak" : ""}" title="${Math.floor((b * 30) / 60)}:${String((b * 30) % 60).padStart(2, "0")} · ${c} 条"><i style="height:${Math.max(2, (c / max) * 86)}%"></i>${c === max ? `<b>${c}</b>` : ""}</div>`).join("")}</div>
           <div class="cols-axis"><span>${rows.length ? Math.floor((rows[0][0] * 30) / 60) + ":" + String((rows[0][0] * 30) % 60).padStart(2, "0") : ""}</span><span>每 30 秒一格 · 共 ${d.length} 条</span><span>${rows.length ? Math.floor((rows[rows.length - 1][0] * 30) / 60) + ":" + String((rows[rows.length - 1][0] * 30) % 60).padStart(2, "0") : ""}</span></div>`
        : `<p class="empty">${state.detail && state.detail.platform === "douyin" ? "抖音没有弹幕体系，该平台不适用此维度" : "没有弹幕数据"}</p>`;
      const tb = $("danmaku-table").querySelector("tbody");
      tb.innerHTML = d.length
        ? d.map((x) => `<tr><td class="mono muted">${esc(x.time)}</td><td>${esc(x.content.slice(0, 120))}</td></tr>`).join("")
        : `<tr><td colspan="2"><p class="empty">${state.detail && state.detail.platform === "douyin" ? "抖音没有弹幕体系，该平台不适用此维度" : "没有弹幕数据"}</p></td></tr>`;
    } catch (e) {
      $("danmaku-dist").innerHTML = `<p class="empty err-text">${esc(String(e.message || e))}</p>`;
    }
  }

  function lineChart(points, label) {
    if (!points.length) return `<p class="empty">还没有快照，明天再采集一次就会形成趋势。</p>`;
    const W = 720, H = 190, pad = { l: 54, r: 14, t: 14, b: 26 };
    const max = Math.max(...points.map((p) => p.v), 1);
    const min = Math.min(...points.map((p) => p.v));
    const lo = Math.max(0, min - (max - min) * 0.25);
    const x = (i) => (points.length === 1 ? pad.l + (W - pad.l - pad.r) / 2 : pad.l + (i / (points.length - 1)) * (W - pad.l - pad.r));
    const y = (v) => pad.t + (1 - (v - lo) / (max - lo || 1)) * (H - pad.t - pad.b);
    const line = points.map((p, i) => `${i ? "L" : "M"}${x(i).toFixed(1)},${y(p.v).toFixed(1)}`).join("");
    const area = `${line}L${x(points.length - 1).toFixed(1)},${H - pad.b}L${x(0).toFixed(1)},${H - pad.b}Z`;
    const grids = [0, 0.5, 1].map((t) => {
      const v = lo + (max - lo) * t;
      return `<line class="grid" x1="${pad.l}" x2="${W - pad.r}" y1="${y(v).toFixed(1)}" y2="${y(v).toFixed(1)}"/><text class="axis-text" x="${pad.l - 8}" y="${(y(v) + 4).toFixed(1)}" text-anchor="end">${Math.round(v).toLocaleString("en-US")}</text>`;
    }).join("");
    const dots = points.map((p, i) => `<circle class="pt" cx="${x(i).toFixed(1)}" cy="${y(p.v).toFixed(1)}" r="3.5"><title>${esc(p.k)} · ${label} ${fmt(p.v)}</title></circle>`).join("");
    const first = points[0].k, last = points[points.length - 1].k;
    return `<svg class="chart" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" role="img" aria-label="${label}趋势">
      ${grids}<path class="area" d="${area}"/><path class="line" d="${line}"/>${dots}
      <text class="axis-text" x="${pad.l}" y="${H - 6}">${esc(first)}</text><text class="axis-text" x="${W - pad.r}" y="${H - 6}" text-anchor="end">${esc(last)}</text></svg>`;
  }

  async function loadMetrics() {
    const pk = state.work_pk;
    if (!pk) return;
    try {
      const d = await api(`/api/works/${pk}`);
      const snaps = d.snapshots || [];
      $("metrics-chart").innerHTML = lineChart(snaps.map((s) => ({ k: s.date, v: s.play })), "播放");
      $("metrics-table").querySelector("tbody").innerHTML = snaps.length
        ? snaps.slice().reverse().map((s) => `<tr><td class="num muted">${esc(s.time)}</td><td class="num">${fmt(s.play)}</td><td class="num">${fmt(s.like)}</td><td class="num">${fmt(s.coin)}</td><td class="num">${fmt(s.favorite)}</td><td class="num">${fmt(s.share)}</td><td class="num">${fmt(s.danmaku)}</td><td class="num">${fmt(s.reply)}</td></tr>`).join("")
        : `<tr><td colspan="8"><p class="empty">还没有快照</p></td></tr>`;
    } catch (e) {
      $("metrics-chart").innerHTML = `<p class="empty err-text">${esc(String(e.message || e))}</p>`;
    }
  }

  /* ---------- 观众分析：画像解读（跨作品对比）+ 构成明细（数据来自 /api/works/{pk}/insights 的 audience 区块） ---------- */
  const AUD_ICONS = {
    core: '<circle cx="12" cy="12" r="3"/><circle cx="12" cy="5" r="2"/><circle cx="5" cy="14" r="2"/><circle cx="19" cy="14" r="2"/>',
    new: '<path d="M12 3v10M12 3l-4 4M12 3l4 4"/><path d="M4 17h16"/>',
    loc: '<path d="M12 21s-6-5.4-6-10a6 6 0 1 1 12 0c0 4.6-6 10-6 10z"/><circle cx="12" cy="10.5" r="2"/>',
    vip: '<path d="M3 8l4.5 4L12 5l4.5 7L21 8l-1.6 9H4.6L3 8z"/>',
    sex: '<circle cx="9" cy="14" r="4"/><path d="M12.5 10.5L19 4M15 4h4v4"/>',
    repeat: '<path d="M4 11a8 8 0 0 1 14-4.5M20 13a8 8 0 0 1-14 4.5"/><path d="M18 3v4h-4M6 21v-4h4"/>',
  };
  function hbRows(items, color) {
    const max = Math.max(...items.map((r) => r.count || 0), 1);
    return `<div class="ch-hbars">` + items.map((r) => {
      const w = Math.max(2, ((r.count || 0) / max) * 100);
      return `<div class="ch-hb-row"><span class="ch-hb-label clip">${esc(r.name)}</span><span class="ch-hb-track"><span class="ch-hb-fill" style="width:${w.toFixed(1)}%;background:${color}"></span></span><span class="ch-hb-val num">${fmt(r.count)} · ${r.share}%</span></div>`;
    }).join("") + `</div>`;
  }
  async function loadAudience() {
    const pk = state.work_pk;
    if (!pk) return;
    try {
      const a = (await api(`/api/works/${pk}/insights`)).audience || {};
      const totalLv = (a.lv_dist || []).reduce((s, r) => s + (r.count || 0), 0);
      const pct = (n, d) => (d ? Math.round((n / d) * 1000) / 10 : null);
      // ① 构成概览 KPI（当前视频自己的观众数据）
      const kpis = [
        a.unique_commenters ? { k: "评论独立观众", v: fmt(a.unique_commenters), s: esc(a.commenter_note || "") } : null,
        a.unique_senders ? { k: "弹幕独立发送者", v: fmt(a.unique_senders), s: esc(a.sender_note || "") } : null,
        a.sender_repeat_rate != null ? { k: "弹幕重复率", v: a.sender_repeat_rate + "%", s: "同一观众发多条弹幕的占比，越高说明回头互动越多（仅弹幕侧）" } : null,
        a.vip_count ? { k: "大会员", v: a.vip_count + " 人", s: `占已知资料观众 ${a.vip_ratio}%` } : null,
        a.sex_known ? { k: "性别已知", v: fmt(a.sex_known) + " 人", s: "未填性别的观众不计入性别分布" } : null,
        totalLv ? { k: "等级已知", v: fmt(totalLv) + " 人", s: "等级来自评论者资料，未登录或隐藏者不计入" } : null,
      ].filter(Boolean);
      $("audience-kpis").innerHTML = kpis.length
        ? kpis.map((r) => `<div><b>${r.v}</b><span>${r.k}</span>${r.s ? `<i class="aud-note">${r.s}</i>` : ""}</div>`).join("")
        : `<span class="muted" style="font-size:13px">暂无观众资料数据</span>`;
      // ② 分布明细
      const lvRows = (a.lv_dist || []).map((r) => ({ name: `Lv${r.lv}`, count: r.count, share: pct(r.count, totalLv) }));
      $("audience-lv").innerHTML = lvRows.length ? hbRows(lvRows, CH.info) : `<p class="empty">暂无等级数据</p>`;
      const locRows = (a.locations || []).map((r) => ({ name: r.name, count: r.count, share: pct(r.count, (a.locations || []).reduce((s, x) => s + (x.count || 0), 0)) }));
      $("audience-loc").innerHTML = locRows.length ? hbRows(locRows, CH.accent) : `<p class="empty">评论未提供 IP 属地（老数据采集时未登录；用登录态重采后会有）</p>`;
      const sexRows = (a.sex_dist || []).map((r) => ({ name: r.name, count: r.count, share: pct(r.count, a.sex_known) }));
      $("audience-sex").innerHTML = sexRows.length ? hbRows(sexRows, CH.neu) : `<p class="empty">暂无性别数据</p>`;
      // ③ 粉丝团与身份装扮（评论接口原生返回，此前一直没算）
      const medal = a.medal || {}, decor = a.decor || {};
      const medalParts = [];
      if (medal.available) {
        medalParts.push(`<p class="aud-medal-note">${esc(medal.note || "")}</p>`);
        const lvRows2 = (medal.top_medals || []).map((r) => ({ name: r.name, count: r.count, share: pct(r.count, medal.seen || r.count) }));
        if (lvRows2.length) medalParts.push(hbRows(lvRows2, CH.pos));
      } else {
        medalParts.push(`<p class="empty">已采集评论中无人佩戴本 UP 粉丝牌</p>`);
      }
      if (decor.available) {
        const rows = [];
        if (decor.pendant_count) rows.push({ name: "佩戴挂件装扮", count: decor.pendant_count, share: pct(decor.pendant_count, a.sex_known || decor.pendant_count) });
        if (decor.nameplate_count) rows.push({ name: "佩戴勋章", count: decor.nameplate_count, share: pct(decor.nameplate_count, a.sex_known || decor.nameplate_count) });
        if (decor.senior_count) rows.push({ name: "硬核会员", count: decor.senior_count, share: pct(decor.senior_count, a.sex_known || decor.senior_count) });
        if (rows.length) medalParts.push(`<div class="aud-decor">` + rows.map((r) => `<span class="pill">${esc(r.name)} <b class="num">${fmt(r.count)}</b> · ${r.share}%</span>`).join("") + `</div>`);
        if ((decor.pendants || []).length) medalParts.push(`<p class="aud-base muted">热门挂件：${decor.pendants.map((p) => esc(p.name) + "×" + p.count).join("、")}</p>`);
      }
      $("audience-medal").innerHTML = medalParts.join("");
      // ④ 横向参照：跨作品对比（辅助信息，放最后）
      const prof = a.profile || {};
      const findings = prof.findings || [];
      $("audience-profile").innerHTML = findings.length
        ? `<div class="aud-profile">` + findings.map((f) => `<div class="aud-finding"><svg class="ic" viewBox="0 0 24 24">${AUD_ICONS[f.icon] || AUD_ICONS.core}</svg><p>${esc(f.text)}</p></div>`).join("") + `</div>`
        : `<p class="empty">与库里其他视频没有显著差异，属常规分布${prof.baseline ? `（对比样本：其他 ${prof.baseline.work_count} 个视频）` : ""}</p>`;
    } catch (e) {
      $("audience-kpis").innerHTML = `<p class="empty err-text">${esc(String(e.message || e))}</p>`;
    }
  }

  window.VidInsightsSeek = function (offsetSec) {
    if (!state.detail) return false;
    $("player-box").innerHTML = `<iframe src="https://player.bilibili.com/player.html?bvid=${encodeURIComponent(state.detail.bvid)}&page=1&autoplay=1&t=${offsetSec | 0}&high_quality=1&danmaku=1" allowfullscreen scrolling="no"></iframe>`;
    toast(`已跳到 ${Math.floor(offsetSec / 60)}:${String(offsetSec % 60).padStart(2, "0")}（切到分析面板可看画面）`);
    return false;
  };

  /* ======================================================================
     细节对话（Agent 会话）：Markdown 渲染 / 步骤时间线 / SSE 流式 / 长期记忆
     ====================================================================== */

  /* ---------- 轻量 Markdown 渲染（先转义再解析，禁止原始 HTML 注入） ---------- */
  function mdInline(s) {
    let t = s;
    t = t.replace(/`([^`]+)`/g, (_, c) => `<code>${c}</code>`);
    t = t.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    t = t.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');
    return t;
  }
  function renderMarkdown(src) {
    const text = String(src ?? "").replace(/\r\n/g, "\n");
    const codeBlocks = [];
    const fenced = text.replace(/```([\w-]*)\n([\s\S]*?)```/g, (_, lang, code) => {
      codeBlocks.push(`<pre class="md-code"><code>${code.replace(/\n$/, "")}</code></pre>`);
      return `\u0000CODE${codeBlocks.length - 1}\u0000`;
    });
    const lines = esc(fenced).split("\n");
    const out = [];
    let i = 0;
    const isTableSep = (ln) => /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$/.test(ln);
    const cells = (ln) => ln.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => c.trim());
    while (i < lines.length) {
      let ln = lines[i];
      if (!ln.trim()) { i++; continue; }
      const cm = ln.trim().match(/^\u0000CODE(\d+)\u0000$/);
      if (cm) { out.push(codeBlocks[+cm[1]]); i++; continue; }
      let m = ln.match(/^(#{1,4})\s+(.*)$/);
      if (m) { const lv = Math.min(m[1].length + 2, 6); out.push(`<h${lv}>${mdInline(m[2])}</h${lv}>`); i++; continue; }
      if (/^\s*(-{3,}|\*{3,})\s*$/.test(ln)) { out.push("<hr>"); i++; continue; }
      if (/^\s*(>|&gt;)\s?/.test(ln)) {
        const buf = [];
        while (i < lines.length && /^\s*(>|&gt;)\s?/.test(lines[i])) { buf.push(lines[i].replace(/^\s*(>|&gt;)\s?/, "")); i++; }
        out.push(`<blockquote>${buf.map(mdInline).join("<br>")}</blockquote>`);
        continue;
      }
      if (ln.includes("|") && i + 1 < lines.length && isTableSep(lines[i + 1])) {
        const head = cells(ln);
        i += 2;
        const rows = [];
        while (i < lines.length && lines[i].includes("|") && lines[i].trim()) { rows.push(cells(lines[i])); i++; }
        out.push(`<div class="md-table-wrap"><table><thead><tr>${head.map((c) => `<th>${mdInline(c)}</th>`).join("")}</tr></thead><tbody>${rows.map((r) => `<tr>${r.map((c) => `<td>${mdInline(c)}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`);
        continue;
      }
      if (/^\s*([-*+]|\d+[.)])\s+/.test(ln)) {
        const ordered = /^\s*\d+[.)]\s+/.test(ln);
        const items = [];
        while (i < lines.length && /^\s*([-*+]|\d+[.)])\s+/.test(lines[i])) {
          let item = lines[i].replace(/^\s*([-*+]|\d+[.)])\s+/, "");
          i++;
          while (i < lines.length && lines[i].trim() && !/^\s*([-*+]|\d+[.)])\s+/.test(lines[i]) && !/^\s*(#{1,4}\s|>|&gt;|\u0000CODE)/.test(lines[i]) && !(lines[i].includes("|") && i + 1 < lines.length && isTableSep(lines[i + 1]))) {
            item += " " + lines[i].trim(); i++;
          }
          items.push(`<li>${mdInline(item)}</li>`);
        }
        out.push(ordered ? `<ol>${items.join("")}</ol>` : `<ul>${items.join("")}</ul>`);
        continue;
      }
      const para = [ln];
      i++;
      while (i < lines.length && lines[i].trim() && !/^(#{1,4}\s|>|&gt;|\s*([-*+]|\d+[.)])\s+|\s*(-{3,})\s*$|\u0000CODE)/.test(lines[i]) && !(lines[i].includes("|") && i + 1 < lines.length && isTableSep(lines[i + 1]))) {
        para.push(lines[i]); i++;
      }
      out.push(`<p>${para.map(mdInline).join("<br>")}</p>`);
    }
    return out.join("\n");
  }

  /* ---------- 会话存储 ---------- */
  const CHAT_KEY = "vp_agent_sessions";
  let chatSessions = [];
  let chatActiveId = null;
  let chatBusy = false;
  let chatCtx = null;      // 当前对话的上下文作品 { pk, title }
  let activeLive = null;   // 正在流式生成的会话 { sessId, live, ctrl }
  let memories = [];

  function loadChatSessions() {
    try { chatSessions = JSON.parse(localStorage.getItem(CHAT_KEY) || "[]"); } catch (e) { chatSessions = []; }
    if (!Array.isArray(chatSessions)) chatSessions = [];
    chatSessions.forEach((s) => { if (!Array.isArray(s.messages)) s.messages = []; });
  }
  function saveChatSessions() {
    try {
      // 只持久化需要的字段，避免 localStorage 被大段步骤明细撑爆
      const slim = chatSessions.slice(0, 30).map((s) => ({ ...s, messages: s.messages.map(slimMsg) }));
      localStorage.setItem(CHAT_KEY, JSON.stringify(slim));
    } catch (e) {}
  }
  function slimMsg(m) {
    if (m.role !== "agent") return m;
    const steps = (m.steps || []).map((st) => ({ id: st.id, parent: st.parent, name: st.name, kind: st.kind, round: st.round, status: st.status, detail: (st.detail || "").slice(0, 400), ms: st.ms, tokens_in: st.tokens_in, tokens_out: st.tokens_out, attrs: slimAttrs(st.name, st.attrs) }));
    return { ...m, steps, toolCalls: (m.toolCalls || []).map((t) => ({ tool: t.tool, arguments: t.arguments, status: t.status, round: t.round, ms: t.ms })) };
  }
  function slimAttrs(name, attrs) {
    const a = { ...(attrs || {}) };
    delete a.body_preview; delete a.result_preview; delete a.raw;
    if (a.candidates) a.candidates = a.candidates.map((c) => ({ name: c.name, title: c.title, score: c.score, hits: c.hits, selected: c.selected }));
    if (a.tool_calls) delete a.tool_calls;
    return a;
  }
  const activeSession = () => chatSessions.find((c) => c.id === chatActiveId);
  function rememberActive() { try { sessionStorage.setItem("vp_agent_active", chatActiveId || ""); } catch (e) {} }

  function updateChatCtx() {
    $("chat-ctx-row").hidden = !chatCtx;
    if (chatCtx) $("chat-ctx-title").textContent = chatCtx.title.length > 30 ? chatCtx.title.slice(0, 30) + "…" : chatCtx.title;
  }
  $("chat-ctx-clear").onclick = () => { chatCtx = null; updateChatCtx(); $("agent-q").focus(); };

  function resetAgentView(pendingAsk) {
    if (!$("agent-go").dataset.bound) {
      $("agent-go").dataset.bound = "1";
      loadChatSessions();
      if (!chatSessions.length) newChat({ silent: true });
      else {
        // 刷新 / 重新进入后恢复上次选中的会话；没有记录时默认选最近一条（旧版此处 chatActiveId 为空，导致看起来像会话丢了）
        let lastId = null;
        try { lastId = sessionStorage.getItem("vp_agent_active"); } catch (e) {}
        chatActiveId = chatSessions.some((c) => c.id === lastId) ? lastId : chatSessions[0].id;
        renderChatList();
        renderChatMessages();
      }
      $("agent-new").onclick = () => newChat();
      $("agent-go").onclick = () => agentAsk();
      $("agent-stop").onclick = () => stopAgent();
      $("agent-q").addEventListener("keydown", (e) => {
        if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); agentAsk(); }
      });
      $("chat-examples").querySelectorAll("button").forEach((b) => (b.onclick = () => { $("agent-q").value = b.dataset.q; autoGrow($("agent-q"), 160); agentAsk(); }));
      $("agent-q").addEventListener("input", () => autoGrow($("agent-q"), 160));
      $("chat-messages").addEventListener("click", onChatClick);
      $("mem-list").addEventListener("click", onMemClick);
      loadMemories();
    }
    if (pendingAsk && pendingAsk.text) {
      chatCtx = pendingAsk.ctx || null;
      updateChatCtx();
      $("agent-q").value = pendingAsk.text;
      autoGrow($("agent-q"), 160);
      agentAsk();
    }
  }

  function onChatClick(e) {
    const head = e.target.closest(".process-head");
    if (head) {
      const card = head.closest(".process");
      const live = activeLive && activeLive.sessId === chatActiveId;
      if (live) {
        activeLive.live.collapsed = !activeLive.live.collapsed;
        renderChatMessages();
      } else {
        const mid = card.dataset.mid;
        const sess = activeSession();
        const msg = sess && sess.messages.find((m) => m.mid === mid);
        if (msg) { msg.collapsed = msg.collapsed === false; saveChatSessions(); renderChatMessages(); }
      }
      return;
    }
    const retry = e.target.closest("[data-retry]");
    if (retry) {
      const sess = activeSession();
      if (!sess || chatBusy) return;
      // 找到出错的那条回答之前最近的用户提问，重新发送
      const idx = sess.messages.findIndex((m) => m.mid === retry.dataset.retry);
      for (let i = idx; i >= 0; i--) {
        if (sess.messages[i].role === "user") { $("agent-q").value = sess.messages[i].text; agentAsk(); return; }
      }
      return;
    }
    const trace = e.target.closest("[data-trace-link]");
    if (trace) { e.preventDefault(); openTrace(trace.dataset.traceLink); }
  }

  function newChat(opts = {}) {
    if (chatBusy && activeLive) { /* 旧会话继续在后台跑，新对话独立开始 */ }
    const sess = { id: "c" + Date.now().toString(36) + Math.random().toString(36).slice(2, 5), title: "新对话", createdAt: new Date().toISOString(), messages: [] };
    chatSessions.unshift(sess);
    chatActiveId = sess.id;
    rememberActive();
    chatCtx = null;
    updateChatCtx();
    saveChatSessions();
    renderChatList();
    renderChatMessages();
    $("agent-q").value = "";
    $("agent-q").style.height = "auto";
    $("agent-q").focus();
    if (!opts.silent) toast("已开始新对话");
  }

  function renderChatList() {
    const box = $("chat-list");
    box.innerHTML = chatSessions.length
      ? chatSessions.map((c) => `<button type="button" class="chat-item ${c.id === chatActiveId ? "on" : ""}" data-id="${c.id}">
          <span class="title">${esc(c.title)}</span>
          ${activeLive && activeLive.sessId === c.id ? '<span class="live-dot" title="正在生成"></span>' : ""}
          <span class="when">${esc((c.createdAt || "").slice(5, 10).replace("-", "/"))}</span>
          <span class="del" title="删除对话" data-del="${c.id}">${icon("x")}</span>
        </button>`).join("")
      : `<p class="chat-list-empty">还没有对话</p>`;
    box.querySelectorAll(".chat-item").forEach((b) => {
      b.onclick = (e) => {
        if (e.target.closest("[data-del]")) return;
        if (chatActiveId === b.dataset.id) return;
        chatActiveId = b.dataset.id;
        rememberActive();
        chatCtx = null;
        updateChatCtx();
        renderChatList();
        renderChatMessages();
      };
      const del = b.querySelector("[data-del]");
      if (del) del.onclick = (e) => {
        e.stopPropagation();
        const id = del.dataset.del;
        if (activeLive && activeLive.sessId === id) { toast("这条对话正在生成中，请先停止再删除", true); return; }
        if (!confirm("删除这条对话？")) return;
        chatSessions = chatSessions.filter((c) => c.id !== id);
        if (chatActiveId === id) {
          chatActiveId = chatSessions[0]?.id || null;
          rememberActive();
          chatCtx = null;
          updateChatCtx();
          if (!chatSessions.length) newChat({ silent: true });
        }
        saveChatSessions();
        renderChatList();
        renderChatMessages();
      };
    });
  }

  function renderChatMessages() {
    const sess = activeSession();
    const live = activeLive && activeLive.sessId === chatActiveId ? activeLive.live : null;
    const msgs = (sess && sess.messages) || [];
    const has = msgs.length || live;
    $("chat-empty").hidden = !!has;
    $("chat-messages").hidden = !has;
    const box = $("chat-messages");
    if (!has) return void (box.innerHTML = "");
    box.innerHTML = msgs.map(renderMsg).join("") + (live ? renderLiveMsg(live) : "");
    box.scrollTop = box.scrollHeight;
    // 底部输入区随对话状态切换：生成中显示停止按钮
    const busy = !!live;
    $("agent-go").disabled = busy;
    $("agent-stop").hidden = !busy;
    $("agent-stop").disabled = !!(live && live.stopping);
    $("chat-composer").classList.toggle("is-busy", busy);
  }

  function renderMsg(m) {
    if (m.role === "user") {
      const ctx = m.ctx ? `<div class="msg-ctx">${icon("spark")}关于《${esc(m.ctx.title.length > 22 ? m.ctx.title.slice(0, 22) + "…" : m.ctx.title)}》</div>` : "";
      return `<div class="msg msg-user"><div class="bubble">${esc(m.text)}</div>${ctx}</div>`;
    }
    return renderAgentMsg(m);
  }

  function renderAgentMsg(m) {
    const steps = m.steps || [];
    const collapsed = m.collapsed !== false; // 已完成的回答默认折叠为一行状态条，把版面留给回答内容
    const summary = procSummary(m);
    const chips = procChips(m);
    return `<div class="msg msg-agent ${m.error ? "msg-error" : ""} ${m.error ? "" : "has-answer"}">
      ${steps.length ? `<div class="process compact ${collapsed ? "collapsed" : ""}" data-mid="${esc(m.mid || "")}">
        <button class="process-head" type="button" aria-expanded="${!collapsed}" title="${collapsed ? "展开执行过程" : "收起执行过程"}">
          <span class="proc-orb ${m.error ? "err" : "ok"}">${icon(m.error ? "alert" : "check")}</span>
          <span class="proc-title">${m.error ? "执行未完成" : "执行过程"}</span>
          <span class="proc-summary">${esc(summary)}</span>
          <span class="proc-caret">${icon("down")}</span>
        </button>
        <div class="process-body"><div class="process-inner">
          ${chips ? `<div class="proc-chips">${chips}</div>` : ""}
          <ol class="steps-list">${steps.map(renderStep).join("")}</ol>
        </div></div>
      </div>` : ""}
      <div class="bubble md ${m.error ? "" : "answer-enter"}">${m.error ? esc(m.text) : renderMarkdown(m.text)}</div>
      <div class="meta">
        ${m.tokens_in != null && (m.tokens_in || m.tokens_out) ? `<span>Token ${fmt(m.tokens_in)} 入 / ${fmt(m.tokens_out)} 出</span>` : ""}
        ${m.runId ? `<a href="#/trace" data-trace-link="${esc(m.runId)}">${icon("clock")}查看本次 Trace</a>` : ""}
        ${m.error ? `<button type="button" class="link-btn retry-btn" data-retry="${esc(m.mid)}">${icon("retry")}重试</button>` : ""}
      </div>
    </div>`;
  }

  function statusText(s) {
    return { failed: "失败", denied: "被白名单拒绝", bad_arguments: "参数不合法", running: "进行中", ok: "成功", skipped: "已跳过" }[s] || s || "";
  }

  function procSummary(m) {
    const parts = [];
    const skills = (m.steps || []).filter((s) => s.name === "skill.load" && s.status === "ok");
    if (skills.length) parts.push(`Skill ${skills.length} 个`);
    if (m.rounds) parts.push(`${m.rounds} 轮思考`);
    if ((m.toolCalls || []).length) parts.push(`${m.toolCalls.length} 次工具调用`);
    if (m.compressions) parts.push(`压缩 ${m.compressions} 次`);
    if (m.ms != null) parts.push(fmtMs(m.ms));
    return parts.join(" · ") || "查看执行过程";
  }

  function procChips(m) {
    const out = [];
    const skills = (m.steps || []).filter((s) => s.name === "skill.load" && s.status === "ok" && s.attrs && s.attrs.skill);
    skills.forEach((s) => out.push(`<span class="pchip skill">${icon("book")}${esc(s.attrs.title || s.attrs.skill)}</span>`));
    if (m.memories_recalled) out.push(`<span class="pchip mem">${icon("mem")}召回记忆 ${m.memories_recalled}</span>`);
    if ((m.memories_saved || []).length) out.push(`<span class="pchip mem saved">${icon("mem")}写入记忆 ${m.memories_saved.length}</span>`);
    if (m.tokens_in != null && (m.tokens_in || m.tokens_out)) out.push(`<span class="pchip">${fmt((m.tokens_in || 0) + (m.tokens_out || 0))} tokens</span>`);
    return out.join("");
  }

  const STEP_META = {
    "agent.intent": { icon: "flow", label: "意图识别" },
    "memory.recall": { icon: "mem", label: "召回长期记忆" },
    "memory.write": { icon: "mem", label: "提取长期记忆" },
    "skill.route": { icon: "book", label: "路由 Skill" },
    "skill.load": { icon: "book", label: "读取 Skill" },
    "agent.load_tools": { icon: "box", label: "读取工具集" },
    "agent.load_history": { icon: "clock", label: "载入历史上下文" },
    "agent.think": { icon: "spark", label: "模型思考" },
    "agent.compress": { icon: "box", label: "上下文压缩" },
    "agent.verify": { icon: "check", label: "回答核验" },
    "agent.context_stop": { icon: "alert", label: "上下文超限中止" },
    "agent.budget_stop": { icon: "alert", label: "预算中止" },
    "agent.repeat_stop": { icon: "alert", label: "重复调用保护" },
    "agent.answer": { icon: "send", label: "结果交付" },
  };
  function stepTitle(st) {
    const a = st.attrs || {};
    if (st.name === "agent.think") return `模型思考 · 第 ${a.round || st.round || st._round || "?"} 轮`;
    if (st.name === "skill.load") return a.title ? `读取 Skill · ${a.title}` : "读取 Skill";
    if (st.name && st.name.startsWith("tool.")) return `工具 · ${st.name.slice(5)}`;
    return (STEP_META[st.name] && STEP_META[st.name].label) || st.name;
  }
  function stepIcon(st) {
    if (st.name && st.name.startsWith("tool.")) return "box";
    return (STEP_META[st.name] && STEP_META[st.name].icon) || "box";
  }
  function renderStep(st, idx, arr) {
    const a = st.attrs || {};
    const running = st.status === "running";
    const cls = `kind-${st.kind || "step"} st-${st.status || "ok"} ${st.name && st.name.startsWith("tool.") ? "kind-tool" : ""}`;
    let detail = st.detail || "";
    let extra = "";
    if (st.name === "skill.load") {
      if (st.status === "ok") {
        const hit = (a.triggers_hit || []).slice(0, 6).map((t) => `<span class="chip hit">${esc(t.replace(/^re:/, ""))}</span>`).join("");
        const tools = (a.tools || []).map((t) => `<span class="chip mono">${esc(t)}</span>`).join("");
        extra = `<div class="step-sub"><span class="sub-k">命中触发词</span>${hit || '<span class="faint">—</span>'}<span class="sub-k" style="margin-left:6px">允许工具</span>${tools}<span class="sub-k" style="margin-left:6px">来源</span><span class="mono faint">${esc(a.source || "")}</span></div>`;
      }
    } else if (st.name === "skill.route") {
      if (st.status === "ok") {
        const cands = (a.candidates || []).filter((c) => c.score > 0).map((c) => `<span class="chip ${c.selected ? "hit" : ""}">${esc(c.title)} · ${c.score} 分</span>`).join("");
        extra = `<div class="step-sub">${cands || '<span class="faint">没有 Skill 的触发词命中 → 不载入方法论</span>'}</div>`;
      }
    } else if (st.name === "agent.think") {
      const t = st.thought || a.thought || "";
      if (t) extra = `<div class="step-thought"><span class="q">“</span>${esc(t)}<span class="q">”</span></div>`;
      if (st.status === "ok") {
        const bits = [];
        if (a.latency_ms != null) bits.push(`思考耗时 ${fmtMs(a.latency_ms)}`);
        if (st.tokens_in || st.tokens_out) bits.push(`Token ${fmt(st.tokens_in)} 入 / ${fmt(st.tokens_out)} 出`);
        if (bits.length) extra += `<div class="step-sub">${bits.join(" · ")}</div>`;
      }
    } else if (st.name && st.name.startsWith("tool.")) {
      const args = a.arguments ? JSON.stringify(a.arguments) : "";
      if (args && args !== "{}") extra += `<div class="step-sub"><span class="sub-k">参数</span><code class="arg">${esc(args.length > 160 ? args.slice(0, 160) + "…" : args)}</code></div>`;
    } else if (st.name === "memory.recall") {
      const mems = a.memories || [];
      if (mems.length) extra = `<div class="step-sub">${mems.map((m) => `<span class="chip mem-chip" title="${esc(m.content)}">${esc(m.content.length > 34 ? m.content.slice(0, 34) + "…" : m.content)}</span>`).join("")}</div>`;
    } else if (st.name === "memory.write") {
      const saved = a.saved || [], extracted = a.extracted || [];
      if (saved.length) extra = `<div class="step-sub">${saved.map((m) => `<span class="chip hit">${icon("mem")}${esc(m.content.length > 40 ? m.content.slice(0, 40) + "…" : m.content)}</span>`).join("")}</div>`;
      else if (extracted.length) extra = `<div class="step-sub"><span class="faint">已存在，未重复写入</span></div>`;
    } else if (st.name === "agent.compress") {
      const b = a.folded_messages != null ? `折叠 ${a.folded_messages} 条较早消息，保留最近 ${Math.floor((a.kept_messages || 0) / 2)} 轮原文 · 节省 ${fmt(a.removed_chars)} 字符` : "";
      if (b) detail = detail || b;
    } else if (st.name === "agent.load_tools") {
      if (a.tools) extra = `<div class="step-sub"><span class="sub-k">本轮可用</span>${a.tools.map((t) => `<span class="chip mono">${esc(t)}</span>`).join("")}${a.whitelisted ? '<span class="sub-k" style="margin-left:6px">由 Skill 白名单收窄</span>' : ""}</div>`;
    } else if (st.name === "agent.answer") {
      detail = "";
    }
    const ms = running ? "" : st.ms != null ? fmtMs(st.ms) : "";
    return `<li class="step ${cls} ${st._enter ? "enter" : ""}" data-step-id="${st.id}">
      <span class="step-ico">${running ? '<span class="spinner"></span>' : icon(st.status === "failed" ? "x" : st.status === "skipped" ? "minus" : stepIcon(st))}</span>
      <div class="step-main">
        <div class="step-row"><b class="step-title">${esc(stepTitle(st))}</b>${st.status && !running && st.status !== "ok" ? `<span class="step-flag ${st.status}">${esc(statusText(st.status))}</span>` : ""}</div>
        ${detail ? `<div class="step-detail">${esc(detail.length > 200 ? detail.slice(0, 200) + "…" : detail)}</div>` : ""}
        ${extra}
      </div>
      <span class="step-ms">${ms}</span>
    </li>`;
  }

  /* ---------- 实时过程消息 ---------- */
  function liveToMsg(live) {
    return {
      _live: true, role: "agent", text: live.text || "", error: !!live.error, errorText: live.error || "",
      steps: live.steps, toolCalls: live.toolCalls, rounds: live.rounds, runId: live.runId,
      tokens_in: live.tokens_in, tokens_out: live.tokens_out, compressions: live.compressions,
      memories_recalled: live.memories_recalled, memories_saved: live.memories_saved,
      collapsed: !!live.collapsed, ms: Date.now() - live.startedAt,
    };
  }
  // 当前进行到的步骤：优先取正在运行的节点；没有则取最后一个节点（步骤之间的事件间隙）
  function liveTicker(live) {
    const steps = live.steps || [];
    const total = Math.max(steps.length, 1);
    if (live.stopping) return { key: "stopping", index: steps.length, total, label: "正在停止", detail: "等待模型返回当前步骤后结束…", running: true };
    if (live.text) return { key: "writing", index: steps.length, total, label: "正在整理回答…", detail: "", running: true };
    let idx = -1;
    for (let i = steps.length - 1; i >= 0; i--) { if (steps[i].status === "running") { idx = i; break; } }
    const gap = idx < 0;
    if (gap) idx = steps.length - 1;
    const st = steps[idx];
    if (!st) return { key: "boot", index: 0, total: 1, label: "正在准备上下文…", detail: "", running: true };
    const a = st.attrs || {};
    const running = st.status === "running" || gap;
    let label = stepTitle(st);
    let detail = "";
    if (st.name === "agent.think") {
      if (running) {
        if (live.thinking && live.thinking.retrying) detail = "输出无法解析，正在自动重试…";
        else if ((live.thinking && live.thinking.forced) || a.forced) detail = "预算已尽，正在强制作答…";
        else detail = "正在思考…";
      } else {
        const act = a.action || {};
        detail = act.tool ? `已决定调用 ${act.tool}` : (a.thought ? "已形成判断" : "");
      }
    } else if (st.name && st.name.startsWith("tool.")) {
      const t = (live.toolCalls || []).slice().reverse().find((x) => x.tool === st.name.slice(5));
      if (running) detail = "调用中…";
      else if (t && t.status === "ok") detail = "已返回结果";
      else if (t && t.error) detail = t.error;
    } else if (running) {
      detail = { "skill.route": "匹配方法论…", "skill.load": "载入方法论原文…", "agent.load_tools": "组装工具清单…", "agent.load_history": "整理本次会话的历史对话…", "memory.recall": "查找相关记忆…", "memory.write": "判断是否值得记住…", "agent.answer": "整理最终输出…", "agent.compress": "折叠较早的对话…", "agent.verify": "核对数字与引文…", "agent.context_stop": "上下文超限，停止会话…" }[st.name] || "";
    } else {
      detail = (st.detail || "").replace(/\s+/g, " ").slice(0, 46);
    }
    const key = `${st.id}:${st.status}:${st.name}:${(live.thinking && live.thinking.retrying) ? "retry" : ""}`;
    return { key, index: idx + 1, total, label, detail, running };
  }

  function renderLiveMsg(live) {
    const msg = liveToMsg(live);
    const steps = msg.steps.map((st) => ({ ...st, _enter: !live.animated[st.id] }));
    steps.forEach((st) => { live.animated[st.id] = true; });
    msg.steps = steps;
    const collapsed = msg.collapsed;
    const cur = liveTicker(live);
    const animate = live.tickKey !== cur.key; // 只有步骤变化时才播放入场动画，普通重绘保持静止
    live.tickKey = cur.key;
    const chips = procChips(msg);
    return `<div class="msg msg-agent has-answer is-live" data-live="1">
      <div class="process compact live ${collapsed ? "collapsed" : ""}">
        <i class="proc-progress" aria-hidden="true"></i>
        <button class="process-head" type="button" aria-expanded="${!collapsed}" title="${collapsed ? "展开查看每一步" : "收起"}">
          <span class="proc-orb live"></span>
          <span class="proc-title">正在执行</span>
          <span class="proc-ticker ${animate ? "tick-enter" : ""}" data-tick="${esc(cur.key)}" aria-live="polite">
            <span class="tick-count">第 ${cur.index} 步</span>
            <span class="tick-label">${esc(cur.label)}</span>
            ${cur.detail ? `<span class="tick-detail">${esc(cur.detail)}</span>` : ""}
          </span>
          <span class="live-dots" aria-hidden="true"><i></i><i></i><i></i></span>
          <span class="proc-caret">${icon("down")}</span>
        </button>
        <div class="process-body"><div class="process-inner">
          ${chips ? `<div class="proc-chips">${chips}</div>` : ""}
          <ol class="steps-list">${steps.map(renderStep).join("")}</ol>
        </div></div>
      </div>
      ${live.text ? `<div class="bubble md answer-enter">${renderMarkdown(live.text)}</div>` : ""}
      <div class="meta"><span class="live-elapsed" data-t0="${live.startedAt}">已用时 ${((Date.now() - live.startedAt) / 1000).toFixed(1)} s</span>${live.tokens_in || live.tokens_out ? `<span>Token ${fmt(live.tokens_in || 0)} 入 / ${fmt(live.tokens_out || 0)} 出</span>` : ""}</div>
    </div>`;
  }

  /* ---------- SSE 流式调用 ---------- */
  function applyEvent(live, ev) {
    switch (ev.type) {
      case "start":
        live.runId = ev.run_id;
        break;
      case "thinking": {
        if (ev.retrying) { live.thinking = { round: ev.round, retrying: true }; toast("模型输出无法解析，正在自动重试…", true); }
        else live.thinking = { round: ev.round, forced: !!ev.forced };
        live.rounds = Math.max(live.rounds || 0, ev.round || 0);
        // 后端的 agent.think begin 事件里没有轮次，用紧随其后的 thinking 事件补上
        const running = live.steps.find((s) => s.name === "agent.think" && s.status === "running" && s._round == null);
        if (running) running._round = ev.round;
        break;
      }
      case "thought": {
        live.thinking = null;
        const th = live.steps.find((s) => s.name === "agent.think" && (s.attrs.round === ev.round));
        if (th) { th.thought = ev.thought || ""; th.attrs = { ...th.attrs, thought: ev.thought || "", decision: ev.decision }; }
        live.rounds = Math.max(live.rounds || 0, ev.round || 0);
        live.thoughts = live.thoughts || [];
        live.thoughts.push({ round: ev.round, thought: ev.thought, decision: ev.decision, latency_ms: ev.latency_ms, tokens_in: ev.tokens_in, tokens_out: ev.tokens_out });
        break;
      }
      case "tool": {
        const name = ev.name;
        const existing = live.toolCalls.find((t) => t.round === ev.round && t.tool === name && t.status === "running");
        const rec = existing || { tool: name, arguments: ev.arguments || {}, round: ev.round };
        rec.status = ev.status; rec.ms = ev.ms;
        if (ev.status !== "ok" && ev.error) rec.error = ev.error;
        live.toolCalls = live.toolCalls.filter((t) => t !== existing).concat([rec]);
        break;
      }
      case "node": {
        if (ev.phase === "begin") {
          const st = { id: ev.id, parent: ev.parent, name: ev.name, kind: ev.kind, round: ev.name === "agent.think" ? (ev.attrs && ev.attrs.round) : undefined, status: "running", detail: ev.detail || "", ms: null, tokens_in: 0, tokens_out: 0, attrs: ev.attrs || {} };
          live.steps.push(st);
        } else {
          const st = live.steps.find((s) => s.id === ev.id);
          if (st) {
            st.status = ev.status; st.detail = ev.detail || st.detail; st.ms = ev.ms; st.tokens_in = ev.tokens_in || 0; st.tokens_out = ev.tokens_out || 0;
            st.attrs = { ...st.attrs, ...(ev.attrs || {}) };
            if (st.name === "agent.think") { live.tokens_in += st.tokens_in; live.tokens_out += st.tokens_out; }
            if (st.name === "agent.compress") live.compressions = (live.compressions || 0) + 1;
            if (st.name === "memory.recall" && st.status === "ok") live.memories_recalled = (st.attrs.memories || []).length;
            if (st.name === "memory.write" && st.status === "ok") live.memories_saved = st.attrs.saved || [];
            if (st.name === "agent.load_tools" && st.status === "ok") live.tools_ready = st.attrs.tools || [];
          }
          if (ev.status !== "running") live.thinking = live.thinking && live.thinking.round === st?.round ? null : live.thinking;
        }
        break;
      }
      case "answer":
        live.text = ev.text || "";
        live.thinking = null;
        break;
      case "done":
        live.result = ev.result;
        break;
      case "error":
        live.error = ev.message || "执行出错";
        break;
      default:
        break;
    }
  }

  async function agentAsk() {
    if (chatBusy) return;
    const q = $("agent-q").value.trim();
    if (!q) { toast("先输入你的问题", true); return; }
    let sess = activeSession();
    if (!sess) { newChat({ silent: true }); sess = activeSession(); }
    const ctx = chatCtx ? { ...chatCtx } : null;
    const sent = ctx ? `关于《${ctx.title}》（pk=${ctx.pk}）：${q}` : q;
    const history = [];
    for (const m of sess.messages) {
      if (m.role === "user") history.push({ role: "user", content: m.sent || m.text });
      else if (m.role === "agent" && !m.error && m.text) history.push({ role: "assistant", content: m.text });
    }
    const model = $("agent-model").value;
    chatBusy = true;
    $("agent-err").hidden = true;
    pushMsg(sess, { role: "user", text: q, sent, ts: new Date().toISOString(), ctx });
    $("agent-q").value = "";
    $("agent-q").style.height = "auto";
    const live = { steps: [], toolCalls: [], text: "", runId: null, tokens_in: 0, tokens_out: 0, rounds: 0, thinking: { round: 1 }, startedAt: Date.now(), animated: {}, collapsed: true, tickKey: null, result: null, error: null, stopping: false };
    const ctrl = new AbortController();
    activeLive = { sessId: sess.id, live, ctrl };
    renderChatList();
    renderChatMessages();
    const elTimer = setInterval(() => {
      if (!activeLive || activeLive.live !== live) return;
      const el = $("chat-messages").querySelector(".live-elapsed");
      if (el) el.textContent = `已用时 ${((Date.now() - live.startedAt) / 1000).toFixed(1)} s`;
    }, 100);
    let finished = false;
    try {
      const r = await fetch(apiBase() + "/api/agent/stream", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ question: q, model, work_pk: ctx ? ctx.pk : null, history }),
        signal: ctrl.signal,
      });
      if (!r.ok || !r.body) {
        const body = await r.text().catch(() => "");
        let msg = body;
        try { msg = JSON.parse(body).detail || body; } catch (e) {}
        throw new Error(msg ? String(msg).slice(0, 300) : `HTTP ${r.status}`);
      }
      const reader = r.body.getReader();
      const dec = new TextDecoder();
      let buf = "";
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        let sep;
        while ((sep = buf.indexOf("\n\n")) >= 0) {
          const chunk = buf.slice(0, sep);
          buf = buf.slice(sep + 2);
          for (const line of chunk.split("\n")) {
            if (!line.startsWith("data:")) continue;
            let ev;
            try { ev = JSON.parse(line.slice(5).trim()); } catch (e) { continue; }
            applyEvent(live, ev);
          }
          if (activeLive && activeLive.live === live) renderChatMessages();
        }
      }
      finished = true;
      const res = live.result || {};
      if (res.cancelled) {
        pushMsg(sess, { role: "agent", text: "已停止本次生成。已完成的步骤保留在 Trace 中，可以重新提问。", error: true, steps: live.steps, toolCalls: live.toolCalls, rounds: null, runId: live.runId || res.run_id, tokens_in: live.tokens_in, tokens_out: live.tokens_out, ts: new Date().toISOString(), mid: "m" + Date.now().toString(36) + Math.random().toString(36).slice(2, 5), cancelled: true });
      } else if (live.error) {
        pushMsg(sess, { role: "agent", text: live.error || "执行出错", error: true, steps: live.steps, toolCalls: live.toolCalls, rounds: live.rounds, runId: live.runId || res.run_id, tokens_in: live.tokens_in, tokens_out: live.tokens_out, ts: new Date().toISOString(), mid: "m" + Date.now().toString(36) + Math.random().toString(36).slice(2, 5) });
      } else {
        pushMsg(sess, {
          role: "agent", text: res.answer || live.text, rounds: res.rounds, toolCalls: res.tool_calls || live.toolCalls, runId: res.run_id || live.runId,
          tokens_in: res.tokens_in, tokens_out: res.tokens_out, steps: live.steps, skills: res.skills || [], memories_recalled: res.memories_recalled, memories_saved: res.memories_saved || [], compressions: res.compressions || 0,
          ms: Date.now() - live.startedAt, ts: new Date().toISOString(), mid: "m" + Date.now().toString(36) + Math.random().toString(36).slice(2, 5),
          collapsed: live.collapsed === false ? false : undefined,
        });
        const skillTxt = (res.skills || []).length ? ` · Skill：${res.skills.map((s) => s.title).join("、")}` : "";
        toast(`Agent 已完成：${res.rounds} 轮 · ${(res.tool_calls || []).length} 次工具调用${skillTxt}`);
        if ((res.memories_saved || []).length) { toast(`已写入 ${res.memories_saved.length} 条长期记忆`); loadMemories(); }
      }
    } catch (e) {
      const aborted = e && (e.name === "AbortError" || ctrl.signal.aborted);
      if (!aborted) {
        pushMsg(sess, { role: "agent", text: String(e.message || e), error: true, steps: live.steps, toolCalls: live.toolCalls, runId: live.runId, ts: new Date().toISOString(), mid: "m" + Date.now().toString(36) + Math.random().toString(36).slice(2, 5) });
      } else if (!live.result) {
        pushMsg(sess, { role: "agent", text: "已中断等待本次回答（连接已断开）。", error: true, steps: live.steps, toolCalls: live.toolCalls, runId: live.runId, ts: new Date().toISOString(), mid: "m" + Date.now().toString(36) + Math.random().toString(36).slice(2, 5), cancelled: true });
      }
    } finally {
      clearInterval(elTimer);
      chatBusy = false;
      if (activeLive && activeLive.live === live) activeLive = null;
      renderChatList();
      renderChatMessages();
      if (state.route === "agent" && !chatBusy) $("agent-q").focus({ preventScroll: true });
    }
  }

  async function stopAgent() {
    if (!activeLive) return;
    const { live } = activeLive;
    if (live.stopping) return;
    if (!live.runId) { toast("正在建立会话，请稍候再停止", true); return; }
    live.stopping = true;
    renderChatMessages();
    try {
      await api(`/api/agent/cancel/${encodeURIComponent(live.runId)}`, { method: "POST" });
      toast("已请求停止：模型返回当前步骤后结束，不会影响已写入的 Trace");
    } catch (e) {
      live.stopping = false;
      renderChatMessages();
      toast(String(e.message || e), true);
    }
  }

  function pushMsg(sess, msg) {
    if (msg.role === "agent" && !msg.mid) msg.mid = "m" + Date.now().toString(36) + Math.random().toString(36).slice(2, 5);
    sess.messages.push(msg);
    if (sess.title === "新对话" && msg.role === "user") sess.title = msg.text.slice(0, 20) + (msg.text.length > 20 ? "…" : "");
    saveChatSessions();
  }

  /* ---------- 长期记忆面板 ---------- */
  async function loadMemories() {
    try { memories = await api("/api/memories"); } catch (e) { memories = []; }
    renderMemList();
  }
  const MEM_KIND = { preference: "偏好", identity: "身份", focus: "关注" };
  function renderMemList() {
    const box = $("mem-list");
    $("mem-count").textContent = memories.length ? ` · ${memories.length}` : "";
    box.innerHTML = memories.length
      ? memories.map((m) => `<div class="mem-item" title="${esc(m.content)}"><span class="mem-kind k-${esc(m.kind)}">${esc(MEM_KIND[m.kind] || m.kind)}</span><span class="mem-text">${esc(m.content)}</span><button type="button" class="mem-del" data-mem-del="${m.id}" title="忘记这条记忆">${icon("x")}</button></div>`).join("")
      : `<p class="mem-empty">还没有长期记忆。在对话里说「记住：回答先给结论」即可写入，之后每次提问都会自动召回。</p>`;
  }
  async function onMemClick(e) {
    const b = e.target.closest("[data-mem-del]");
    if (!b) return;
    try {
      await api(`/api/memories/${b.dataset.memDel}`, { method: "DELETE" });
      toast("已忘记这条记忆");
      loadMemories();
    } catch (err) { toast(String(err.message || err), true); }
  }

  /* ---------- 启动 ---------- */
  window.VidInsights = {
    state,
    api,
    apiBase,
    esc,
    fmt,
    when,
    bytes,
    icon,
    toast,
    renderMarkdown,
    openTrace,
    start() {
      if (location.protocol === "file:") $("api").placeholder = "http://127.0.0.1:8000（直接打开文件时必填）";
      if (!location.hash) location.hash = "#/dashboard";
      checkConn();
      updateDockContext();
      refreshBiliLogin();
      route();
    },
  };
})();
