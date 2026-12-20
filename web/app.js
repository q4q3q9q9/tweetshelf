/* TweetShelf front-end: vanilla JS, hash routes, no external resources. */
(() => {
  "use strict";
  const root = document.getElementById("root");
  const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const store = { get(k, d) { try { const v = localStorage.getItem(k); return v == null ? d : JSON.parse(v); } catch { return d; } },
                  set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch {} } };
  const money = v => v == null ? "—" : "$" + Number(v).toFixed(2);
  const money3 = v => v == null ? "—" : "$" + Number(v).toFixed(3);
  const dt = s => s ? new Date(s.endsWith("Z") ? s : s + "Z") : null;
  const short = s => { const d = dt(s); if (!d) return ""; const n = new Date();
    return d.getFullYear() === n.getFullYear() ? `${d.getMonth() + 1}/${d.getDate()}` : `${d.getFullYear()}/${d.getMonth() + 1}/${d.getDate()}`; };
  const full = s => { const d = dt(s); if (!d) return "—"; const p = n => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`; };
  const ago = s => { const d = dt(s); if (!d) return "从未"; const m = Math.round((Date.now() - d) / 60000);
    return m < 1 ? "刚刚" : m < 60 ? `${m} 分钟前` : m < 1440 ? `${Math.round(m / 60)} 小时前` : `${Math.round(m / 1440)} 天前`; };

  let toastTimer;
  const toast = msg => { let t = document.querySelector(".toast"); if (!t) { t = document.createElement("div"); t.className = "toast"; t.setAttribute("role", "status"); document.body.append(t); }
    t.textContent = msg; clearTimeout(toastTimer); toastTimer = setTimeout(() => t.remove(), 3200); };

  async function api(path, opts = {}) {
    const init = { method: opts.method || "GET", headers: {}, credentials: "same-origin" };
    if (opts.body !== undefined) { init.body = JSON.stringify(opts.body); init.headers["Content-Type"] = "application/json"; }
    const r = await fetch(path, init);
    if (r.status === 401 && !path.startsWith("/api/login")) { showLogin(); throw new Error("login required"); }
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(j.detail || j.error || `HTTP ${r.status}`);
    return j;
  }

  // ------------------------------------------------------------------ state
  const S = {
    route: { page: "all", id: null }, status: null, folders: [], items: [], older: null, newer: null,
    loading: false, done: false, layout: store.get("layout", "grid"), density: store.get("density", "m"), usersFilter: store.get("usersFilter", "all"), userHide: store.get("userHide", {}), usersList: null, q: "", sugg: [], hl: 0, showSugg: false,
    date: "", userTab: "all", user: null, refresh: { state: "idle" }, lb: null, history: null,
  };
  const parseHash = () => {
    const h = decodeURIComponent(location.hash.slice(1)) || "all";
    const [page, ...rest] = h.split("-");
    return { page, id: rest.join("-") || null };
  };

  // ------------------------------------------------------------------ login
  async function showLogin() {
    const setup = false;
    root.innerHTML = `<div class="login"><form id="loginf">
      <h1><i style="width:22px;height:22px;border-radius:6px;background:var(--accent);display:inline-block"></i>TweetShelf</h1>
      <p class="muted" style="margin:0">${setup ? "" : "输入访问密码。第一次部署时，密码在容器日志里，也可以用 xb set-password 设置。"}</p>
      <input id="pw" type="password" autocomplete="${setup ? "new-password" : "current-password"}" aria-label="密码" autofocus>
      <div class="err" id="err"></div>
      <button class="tool primary" style="justify-content:center">${setup ? "设置并进入" : "进入"}</button></form></div>`;
    document.getElementById("loginf").addEventListener("submit", async e => {
      e.preventDefault();
      try { await api("/api/login", { method: "POST", body: { password: document.getElementById("pw").value } }); boot(); }
      catch (err) { document.getElementById("err").textContent = err.message; }
    });
  }

  // ------------------------------------------------------------------ shell
  function shell() {
    root.innerHTML = `<div class="app">
      <nav class="side" aria-label="导航" id="side"></nav>
      <div class="main">
        <header class="top">
          <div class="search"><input id="q" type="search" autocomplete="off" placeholder="搜推文，或输入 @ 搜推主" aria-label="搜索"><div id="sugg"></div></div>
          <div id="viewctl" class="row" style="gap:8px;flex-wrap:nowrap"></div>
          <span id="runchip"></span>
          <span class="balance" id="topbal"></span>
        </header>
        <div class="scroll" id="scroll"><div id="content"></div><div id="sentinel" style="height:1px"></div></div>
        <nav class="bnav" aria-label="底部导航" id="bnav"></nav>
      </div></div><div id="lbroot"></div>`;
    renderLayoutBtn();
    new IntersectionObserver(es => { if (es.some(e => e.isIntersecting)) loadMore(); }, { root: document.getElementById("scroll"), rootMargin: "800px" })
      .observe(document.getElementById("sentinel"));
  }
  const DENSITY = { s: ["密", 180], m: ["中", 230], l: ["疏", 320] };
  const renderLayoutBtn = () => {
    document.getElementById("viewctl").innerHTML =
      `<div class="seg" role="group" aria-label="视图"><button data-layout="grid" aria-pressed="${S.layout === "grid"}" title="瀑布流">▦<span class="wide"> 瀑布流</span></button><button data-layout="feed" aria-pressed="${S.layout === "feed"}" title="信息流">☰<span class="wide"> 信息流</span></button></div>` +
      (S.layout === "grid" ? `<div class="seg density" role="group" aria-label="列宽">${Object.entries(DENSITY).map(([k, [t]]) => `<button data-density="${k}" aria-pressed="${S.density === k}" title="列宽：${t}">${t}</button>`).join("")}</div>` : "");
    document.documentElement.style.setProperty("--colw", DENSITY[S.density][1] + "px");
  };

  function renderSide() {
    const st = S.status || {}, c = st.counts || {}, r = S.route;
    const item = (hash, ico, label, count, cur, two) => `<a href="#${hash}" aria-current="${cur}" title="${esc(label)}">${two ? `<span class="ico full-only">▤</span><span class="ico two rail-only">${ico}</span>` : `<span class="ico">${ico}</span>`}<span class="label">${esc(label)}</span>${count != null ? `<span class="count">${count}</span>` : ""}</a>`;
    document.getElementById("side").innerHTML = `
      <div class="brand"><i></i><span>TweetShelf</span></div>
      ${sideNav(item, st, c, r)}
      <div class="side-foot"><button class="linkish" id="side-edit" style="font-size:12px;padding:0;margin-bottom:6px">✎ 编辑侧边栏</button><br>余额 <b>${money(st.balance)}</b><br>本月花费 ${money3(st.spent_month)}<br>总花费 ${money3(st.spent_total)} / 上限 ${money(st.budget?.total_usd)}<br>${st.halted ? `<span class="halt">已暂停抓取</span>` : `上次同步 ${ago(st.last_daily?.finished_at)}`}</div>`;
    document.getElementById("bnav").innerHTML = `
      <a href="#all" aria-current="${["all", "likes", "mine", "tag"].includes(r.page)}"><span class="ico">◫</span>全部</a>
      <a href="#bookmarks" aria-current="${r.page === "bookmarks" || r.page === "folder" || r.page === "manual"}"><span class="ico">★</span>书签</a>
      <a href="#users" aria-current="${r.page === "users" || r.page === "user"}"><span class="ico">☺</span>推主</a>
      <a href="#${st.connected === false ? "setup" : "tasks"}" aria-current="${r.page === "tasks" || r.page === "costs" || r.page === "setup"}"><span class="ico">⟳</span>任务</a>`;
    document.getElementById("topbal").innerHTML = `余额 <b>${money(st.balance)}</b>`;
    document.getElementById("runchip").innerHTML = runchipHtml(st.running);
  }
  // top-right: the running job, and while media downloads, how many files of how many
  const runchipHtml = r => r ? `<span class="running"><span class="spin"></span>${esc(jobName(r.name))}${r.step ? " · " + esc(stepName(r.step)) : ""}${r.media?.total
    ? ` <span class="mono">${r.media.done}/${r.media.total}</span><span class="minibar" aria-hidden="true"><i style="width:${Math.round(100 * r.media.done / r.media.total)}%"></i></span>` : ""}</span>` : "";
  // ---- sidebar layout (stored on the server: same on every device)
  const SIDE = {
    all: ["◫", "全部"], bookmarks: ["★", "书签"], users: ["☺", "推主"], manual: ["⊕", "单独保存"], likes: ["♥", "喜欢"], mine: ["✎", "我的推文"],
    folders: ["", "X 书签文件夹"], tags: ["", "本地标签"], setup: ["⚙", "连接 X"], tasks: ["⟳", "抓取任务"], follow: ["☷", "关注列表"], costs: ["$", "费用与日志"] };
  const SIDE_GROUP = id => ["folders", "tags"].includes(id) ? "section" : ["setup", "tasks", "follow", "costs"].includes(id) ? "manage" : "main";
  const SIDE_REQUIRED = ["setup", "tasks"];
  const sideLayout = () => S.status?.sidebar || Object.keys(SIDE).map(id => ({ id, hidden: false, icon: null }));
  function sideNav(item, st, c, r) {
    const L = sideLayout().filter(x => !x.hidden || SIDE_REQUIRED.includes(x.id));
    const ico = x => x.icon || SIDE[x.id][0];
    const cur = { users: r.page === "users" || r.page === "user" };
    const count = { all: c.all, bookmarks: c.bookmarks, manual: c.manual, likes: c.likes, mine: c.mine };
    const one = x => item(x.id, esc(x.id === "setup" && st.connected === false ? "!" : ico(x)), SIDE[x.id][1], count[x.id] ?? null, cur[x.id] ?? r.page === x.id);
    const sec = {
      folders: () => `<div class="nav"><h4>X 书签文件夹</h4>${S.folders.map(f => item("folder-" + f.folder_id, esc(mark2(f.name)), f.name, f.stored, r.page === "folder" && r.id === f.folder_id, true)).join("") || `<span class="muted full-only" style="padding:0 8px;font-size:12px">还没有同步</span>`}</div>`,
      tags: () => `<div class="nav"><h4>本地标签</h4>${(S.tags || []).map(g => item("tag-" + g.id, esc(mark2(g.name)), g.name, g.count, r.page === "tag" && r.id === String(g.id), true)).join("") || `<span class="muted full-only" style="padding:0 8px;font-size:12px">在大图页给推文加标签</span>`}</div>` };
    const main = L.filter(x => SIDE_GROUP(x.id) === "main"), manage = L.filter(x => SIDE_GROUP(x.id) === "manage");
    return `${main.length ? `<div class="nav">${main.map(one).join("")}</div>` : ""}
      ${L.filter(x => SIDE_GROUP(x.id) === "section").map(x => sec[x.id]()).join("")}
      <div class="nav"><h4>管理</h4>${manage.map(one).join("")}</div>`;
  }
  function sideEditor() {
    let L = sideLayout().map(x => ({ ...x }));
    const el = document.createElement("div");
    el.className = "modal"; el.setAttribute("role", "dialog"); el.setAttribute("aria-modal", "true");
    const groupName = { main: "浏览", section: "分组", manage: "管理" };
    const draw = () => {
      let last = null;
      el.innerHTML = `<div class="box" style="max-width:460px"><h3>编辑侧边栏</h3>
        <p class="muted" style="margin:0;font-size:12px">勾掉的不在侧边栏显示（内容不会删除）；↑↓ 调顺序；图标可以换成任意 1–2 个字符或 emoji，留空用默认。「连接 X」和「抓取任务」不能隐藏。保存在服务器上，所有设备一样。</p>
        <div style="display:grid;gap:6px;max-height:60vh;overflow:auto">${L.map((x, i) => {
          const g = SIDE_GROUP(x.id), head = g !== last ? `<div class="muted" style="font-size:12px;margin-top:6px">${groupName[g]}</div>` : ""; last = g;
          const same = j => L[j] && SIDE_GROUP(L[j].id) === g;
          return `${head}<div class="row" style="flex-wrap:nowrap;gap:8px" data-si="${i}">
            <input type="checkbox" data-sv ${x.hidden ? "" : "checked"} ${SIDE_REQUIRED.includes(x.id) ? "disabled" : ""} aria-label="显示 ${esc(SIDE[x.id][1])}">
            ${g === "section" ? `<span style="width:3.2em"></span>` : `<input data-sicon value="${esc(x.icon || "")}" placeholder="${esc(SIDE[x.id][0])}" maxlength="8" aria-label="${esc(SIDE[x.id][1])} 的图标" style="width:3.2em;text-align:center">`}
            <span style="flex:1">${esc(SIDE[x.id][1])}</span>
            <button class="tool" data-sup ${same(i - 1) ? "" : "disabled"} aria-label="上移">↑</button><button class="tool" data-sdown ${same(i + 1) ? "" : "disabled"} aria-label="下移">↓</button></div>`; }).join("")}</div>
        <div class="row"><button class="tool" data-sreset>恢复默认</button><span style="flex:1"></span><button class="tool" data-scancel>取消</button><button class="tool primary" data-ssave>保存</button></div></div>`;
    };
    const read = () => el.querySelectorAll("[data-si]").forEach(row => { const x = L[+row.dataset.si];
      x.hidden = !row.querySelector("[data-sv]").checked && !SIDE_REQUIRED.includes(x.id);
      const ic = row.querySelector("[data-sicon]"); if (ic) x.icon = [...ic.value.trim()].slice(0, 2).join("") || null; });
    const close = () => el.remove();
    el.addEventListener("click", async e => {
      if (e.target === el || e.target.closest("[data-scancel]")) return close();
      const row = e.target.closest("[data-si]"), i = row ? +row.dataset.si : -1;
      if (e.target.closest("[data-sup]") || e.target.closest("[data-sdown]")) { read(); const j = e.target.closest("[data-sup]") ? i - 1 : i + 1;
        [L[i], L[j]] = [L[j], L[i]]; draw(); return; }
      if (e.target.closest("[data-sreset]")) { L = Object.keys(SIDE).map(id => ({ id, hidden: false, icon: null })); draw(); return; }
      if (e.target.closest("[data-ssave]")) { read();
        try { const r = await api("/api/sidebar", { method: "PUT", body: { items: L } }); S.status.sidebar = r.items; renderSide(); toast("侧边栏已保存"); close(); }
        catch (err) { toast("没有保存：" + err.message); } }
    });
    el.addEventListener("keydown", e => { if (e.key === "Escape") close(); });
    draw(); document.body.append(el); el.querySelector("[data-ssave]").focus();
  }
  // two-character mark for the collapsed rail: "Art works" -> "AR", "旅行照片" -> "旅行"
  const mark2 = name => {
    const latin = name.match(/^[A-Za-z0-9]+/);
    if (latin) return latin[0].slice(0, 2).toUpperCase();
    return [...name.replace(/\s+/g, "")].slice(0, 2).join("") || "▤";
  };
  const jobName = n => ({ daily: "每日同步", bookmarks: "书签", folders: "文件夹", users: "推主", user: "单个推主", media: "媒体下载", following: "关注列表", "folder-import": "导入到文件夹", "folder-fetch": "抓取待确认书签", likes: "喜欢", mine: "我的推文", "likes-fill": "补全喜欢", import: "导入数据存档" }[n] || n);
  const stepName = n => ({ bookmarks: "书签", folders: "文件夹", accounts: "推主", account: "推主", media: "下载媒体", backup: "备份数据库", following: "关注列表", likes: "喜欢", mine: "我的推文", "likes-fill": "补全喜欢", import: "读取压缩包" }[n] || n);

  async function refreshStatus() {
    try {
      const [st, fo, tg] = await Promise.all([api("/api/status"), api("/api/folders"), api("/api/tags")]);
      const wasRunning = S.status?.running; S.status = st; S.folders = fo.folders; S.foldersMeta = fo; S.tags = tg; renderSide();
      if (st.running?.step === "media" || (wasRunning && !st.running)) kickMedia();
      if (wasRunning && !st.running) { toast("任务完成"); if (S.route.page === "tasks") renderTasks(); if (S.route.page === "follow") renderFollow(); }
    } catch {}
  }

  // ------------------------------------------------------------------ browse
  const isBrowse = p => ["all", "bookmarks", "folder", "user", "manual", "tag", "likes", "mine"].includes(p);
  function query(extra = {}) {
    const r = S.route, p = new URLSearchParams();
    p.set("view", r.page === "user" ? "all" : r.page);
    if (r.page === "folder") p.set("folder", r.id);
    if (r.page === "tag") p.set("tag", r.id);
    if (r.page === "user") { p.set("user", r.id); if (S.userTab === "bm") p.set("bm", "1");
      for (const k of ["rt", "re", "qt"]) if (S.userHide[k]) p.set("hide_" + k, "1"); }
    if (S.q && !S.q.startsWith("@")) p.set("q", S.q);
    for (const [k, v] of Object.entries(extra)) if (v) p.set(k, v);
    return "/api/tweets?" + p;
  }
  async function loadFirst() {
    S.items = []; S.older = null; S.newer = null; S.done = false; S.loading = true;
    renderContent();
    try {
      const j = await api(query(S.date ? { before: new Date(S.date + "T23:59:59.999").toISOString() } : {}));
      S.items = j.items; S.older = j.older; S.newer = j.newer; S.done = !j.older;
    } catch (e) { toast(e.message); }
    S.loading = false; renderContent();
  }
  async function loadMore() {
    if (!isBrowse(S.route.page) || S.loading || S.done || !S.older) return;
    S.loading = true;
    try { const j = await api(query({ before: S.older })); S.items.push(...j.items); S.older = j.older; S.done = !j.older; appendCards(j.items); }
    catch (e) { toast(e.message); }
    S.loading = false;
  }
  async function loadNewer() {
    if (!S.newer) return;
    const j = await api(query({ after: S.newer, limit: 40 }));
    S.items.unshift(...j.items); S.newer = j.newer; renderContent();
  }

  const thumbOf = m => m.thumb || m.src;
  const mb = b => b && b < 102400 ? Math.max(1, Math.round(b / 1024)) + " KB" : b ? (b / 1048576 >= 10 ? Math.round(b / 1048576) : (b / 1048576).toFixed(1)) + " MB" : "";
  // normal-length posts (X's classic limit) show in full; long-form posts are clamped
  const LONG = 300;
  const cardText = t => t.replace(/\n[ \t]*\n(?:[ \t]*\n)+/g, "\n\n").trim();
  const clampCls = t => t.length > LONG ? "ctext long" : "ctext full";
  const big = m => m.status === "skipped" && m.skip === "too_large";
  const dur = ms => ms ? `${Math.floor(ms / 60000)}:${String(Math.floor(ms / 1000) % 60).padStart(2, "0")}` : "";
  // ---- media state on cards: downloaded or not, how big, a download button, live progress
  const canDl = m => ["skipped", "failed"].includes(m.status) || (m.status === "pending" && m.skip !== "forced");
  const queuedDl = m => m.status === "pending" && m.skip === "forced";
  const sizeTxt = m => m.bytes ? (m.bytes_min ? "≥ " : "") + mb(m.bytes) : "";
  function mstate(m) {
    const [label, cls] = m.status === "done" ? ["已下载", "ok"] : queuedDl(m) ? ["排队下载", "q"] : m.status === "pending" ? ["等待下载", "q"]
      : big(m) ? ["过大未下载", "warn"] : m.status === "skipped" ? ["未下载", "warn"] : m.status === "failed" ? ["下载失败", "bad"]
      : m.status === "gone" ? ["X 上已删除", "bad"] : ["无法下载", "bad"];
    const sz = sizeTxt(m);
    return { label: label + (sz ? " · " + sz : ""), cls };
  }
  // one chip for a list of media (a grid card shows the post's first one): the first one not
  // downloaded decides the label; the button downloads every one of them that can be
  function mchip(list, showDone) {
    const m = list.find(x => x.status !== "done") || list[0];
    if (!m || (m.status === "done" && !showDone)) return "";
    const st = mstate(m), todo = list.filter(canDl);
    return `<span class="mchip ${st.cls}" data-mk="${esc(list.map(x => x.key).join(" "))}"><span class="mlabel">${esc(st.label)}</span>${todo.length
      ? `<button class="mdl" data-forcekeys="${esc(todo.map(x => x.key).join(" "))}" title="从 X 的图片服务器下载，不花 API 钱">下载${todo.length > 1 ? " " + todo.length + " 个" : ""}</button>` : ""}<span class="mbar" hidden><i></i></span></span>`;
  }
  // show "全文 ›" only on cards whose text is actually cut off
  const markOverflow = () => requestAnimationFrame(() => document.querySelectorAll("#cards.grid .card > .cbody > .ctext").forEach(p => {
    const more = p.nextElementSibling; if (more?.classList.contains("more")) more.hidden = p.scrollHeight <= p.clientHeight + 2; }));

  function quoteHtml(q) {
    if (!q) return "";
    if (q.missing) return `<div class="quote muted">引用的推文没有存档（可能已删除）</div>`;
    return `<div class="quote"><div class="cmeta"><img class="ava" alt="" src="${esc(q.author?.avatar || "")}"><span class="who" data-user="${esc(q.author?.id)}">${esc(q.author?.name)}</span></div>
      <p class="ctext">${esc(q.text)}</p>${q.media?.length ? `<div class="qimgs">${q.media.map(m => m.thumb ? `<img alt="" loading="lazy" src="${esc(thumbOf(m))}">` : "").join("")}</div>` : ""}</div>`;
  }
  function metaHtml(t) {
    if (t.partial) return `<div class="cmeta"><span class="who muted">作者未知</span><time datetime="${esc(t.created_at)}">${short(t.created_at)}</time></div>`;
    return `<div class="cmeta"><img class="ava" alt="" loading="lazy" src="${esc(t.author?.avatar || "")}"><span class="who" data-user="${esc(t.author?.id)}">${esc(t.author?.name)}</span><time datetime="${esc(t.created_at)}">${short(t.created_at)}</time></div>`;
  }
  function tagsHtml(t, showBm) {
    const tags = [];
    if (showBm && t.bookmarked) tags.push(`<span class="tag acc">★ 已收藏</span>`);
    if (t.retweeted_by) tags.push(`<span class="tag">↻ ${esc(t.retweeted_by.name)} 转推</span>`);
    for (const f of t.folders) tags.push(`<span class="tag">${esc(f.name)}</span>`);
    for (const g of t.tags || []) tags.push(`<a class="tag local" href="#tag-${g.id}"># ${esc(g.name)}</a>`);
    if (t.is_reply) tags.push(`<span class="tag">回复</span>`);
    if (t.partial) tags.push(`<span class="tag" title="来自 X 数据导出：只有文字，作者和图片要补全才有">未补全</span>`);
    return tags.length ? `<div class="tags">${tags.join("")}</div>` : "";
  }
  function gridCard(t, i) {
    const m = t.media[0];
    if (!m) return `<article class="card textonly" data-i="${i}" tabindex="0"><div class="cbody">
        ${t.bookmarked ? `<div class="tags"><span class="tag acc">★ 已收藏</span></div>` : ""}
        <p class="${clampCls(t.text)}">${esc(cardText(t.text))}</p><span class="more" hidden>全文 ›</span>
        ${quoteHtml(t.quoted)}${metaHtml(t)}${tagsHtml(t, false)}</div></article>`;
    const ratio = m.w && m.h ? `aspect-ratio:${m.w}/${Math.min(m.h, m.w * 2.2)}` : "aspect-ratio:4/5";
    return `<article class="card" data-i="${i}" tabindex="0">
      <div class="thumb" style="${ratio}">${m.thumb ? `<img alt="${esc(m.alt || "")}" loading="lazy" src="${esc(thumbOf(m))}" style="height:100%;object-fit:cover">` : ""}
        ${t.bookmarked ? `<span class="star">★ 已收藏</span>` : ""}
        ${t.media.length > 1 ? `<span class="badge n">${t.media.length} 张</span>` : ""}
        ${m.type !== "photo" ? `<span class="badge play">▶</span>${m.duration_ms ? `<span class="badge dur">${dur(m.duration_ms)}</span>` : ""}` : ""}
        ${mchip(t.media, m.type !== "photo")}</div>
      <div class="cbody">${t.text ? `<p class="${clampCls(t.text)}">${esc(cardText(t.text))}</p><span class="more" hidden>全文 ›</span>` : ""}${quoteHtml(t.quoted)}${metaHtml(t)}${tagsHtml(t, false)}</div></article>`;
  }
  function feedCard(t, i) {
    const n = t.media.length;
    const imgs = n ? `<div class="mgrid ${n === 1 ? "one" : ""}" data-i="${i}">${t.media.map((m, k) =>
      `<div style="${n === 1 && m.w && m.h ? `aspect-ratio:${m.w}/${m.h};max-width:calc(72vh * ${(m.w / m.h).toFixed(4)})` : "aspect-ratio:1/1"}"><img alt="${esc(m.alt || "")}" loading="lazy" data-k="${k}" src="${esc(thumbOf(m) || "")}">${m.type !== "photo" ? `<span class="badge play">▶</span>` : ""}${mchip([m], m.type !== "photo")}</div>`).join("")}</div>` : "";
    const long = (t.text.match(/\n/g) || []).length > 12 || t.text.length > 700;
    return `<article class="card" data-fi="${i}">${imgs}<div class="cbody">
      ${metaHtml(t)}<p class="ctext ${long ? "clamp" : ""}">${esc(t.text)}</p>${long ? `<button class="linkish" data-expand>展开全文</button>` : ""}
      ${quoteHtml(t.quoted)}${tagsHtml(t, true)}
      <div class="btnrow"><a class="linkish" href="${esc(t.url)}" target="_blank" rel="noopener noreferrer">X 原推 ↗</a></div></div></article>`;
  }
  function cardsHtml(items, offset = 0) { return items.map((t, k) => (S.layout === "grid" ? gridCard : feedCard)(t, offset + k)).join(""); }

  // Masonry: posts go one by one, in time order, into the currently shortest column, so the
  // posts on one screen are neighbours in time (CSS columns would fill column 1 top to bottom
  // first, putting far-apart posts side by side). Columns follow the same rule CSS columns use.
  const narrow = () => matchMedia("(max-width: 700px)").matches;
  const gridCols = box => {
    if (narrow()) return 2;
    const g = 14, cw = DENSITY[S.density][1];
    return Math.max(1, Math.min(8, Math.floor((box.clientWidth + g) / (cw + g))));
  };
  const M = { n: 0, h: [] };
  function placeCards(box, items, offset) {
    const cols = box.children;
    items.forEach((t, k) => {
      let c = 0; for (let j = 1; j < M.n; j++) if (M.h[j] < M.h[c] - 1) c = j;
      cols[c].insertAdjacentHTML("beforeend", gridCard(t, offset + k));
      const p = cols[c].lastElementChild.querySelector(":scope > .cbody > .ctext"), more = p?.nextElementSibling;
      if (more?.classList.contains("more")) more.hidden = p.scrollHeight <= p.clientHeight + 2;
      M.h[c] = cols[c].offsetHeight;
    });
  }
  function layoutGrid() {
    const box = document.getElementById("cards"); if (!box || !box.classList.contains("masonry")) return;
    M.n = gridCols(box); M.h = Array(M.n).fill(0);
    box.innerHTML = Array(M.n).fill('<div class="mcol"></div>').join("");
    placeCards(box, S.items, 0);
  }
  const relayoutIfNeeded = () => { const box = document.getElementById("cards");
    if (box?.classList.contains("masonry") && gridCols(box) !== M.n) layoutGrid(); };
  let resizeTimer;
  addEventListener("resize", () => { clearTimeout(resizeTimer); resizeTimer = setTimeout(relayoutIfNeeded, 120); });

  function appendCards(items) {
    const box = document.getElementById("cards"); if (!box) return;
    if (box.classList.contains("masonry")) {
      if (gridCols(box) !== M.n) layoutGrid(); else placeCards(box, items, S.items.length - items.length);
    } else box.insertAdjacentHTML("beforeend", cardsHtml(items, S.items.length - items.length));
    const tail = document.getElementById("tail"); if (tail) tail.innerHTML = tailHtml();
    markOverflow(); probeSizes();
  }
  function rerenderCard(i) {
    const t = S.items[i], el = document.querySelector(`#cards article.card[data-i="${i}"], #cards article.card[data-fi="${i}"]`);
    if (!t || !el) return;
    const col = el.parentElement;
    el.outerHTML = (el.dataset.fi != null ? feedCard : gridCard)(t, i);
    if (col?.classList.contains("mcol")) { const c = [...col.parentElement.children].indexOf(col); if (c >= 0) M.h[c] = col.offsetHeight; }
  }
  // media rows that changed (key -> fields): update every post showing them, and the lightbox
  function mediaChanged(map) {
    const hit = new Set();
    S.items.forEach((t, i) => { for (const m of [...t.media, ...(t.quoted?.media || [])]) if (map[m.key]) { Object.assign(m, map[m.key]); hit.add(i); } });
    hit.forEach(rerenderCard);
    if (S.lb && hit.has(S.lb.i)) renderLb();
  }
  function markQueued(keys) {
    const ks = new Set(keys), map = {};
    for (const t of S.items) for (const m of t.media) if (ks.has(m.key) && m.status !== "done") map[m.key] = { status: "pending", skip: "forced" };
    mediaChanged(map);
  }
  // live download progress: a light in-memory poll, every second while something downloads
  const MP = { since: 0, epoch: "", timer: null, busy: false, probed: new Set() };
  function applyProgress(items) {
    const live = new Map(items.map(x => [x.key, x]));
    document.querySelectorAll("[data-mk]").forEach(el => {
      const p = el.dataset.mk.split(" ").map(k => live.get(k)).find(Boolean); if (!p) return;
      const bar = el.querySelector(".mbar"), lab = el.querySelector(".mlabel");
      el.classList.add("dling"); el.querySelector(".mdl")?.remove();
      if (bar) { bar.hidden = false; bar.classList.toggle("indet", !p.total); bar.firstElementChild.style.width = p.total ? Math.min(100, 100 * p.got / p.total).toFixed(1) + "%" : ""; }
      if (lab) lab.textContent = `下载中 ${mb(p.got) || "0 KB"}${p.total ? " / " + mb(p.total) : ""}`;
    });
  }
  async function pollMedia() {
    if (MP.busy) return; MP.busy = true; clearTimeout(MP.timer); MP.timer = null;
    let r;
    try { r = await api(`/api/media/progress?since=${MP.since}&epoch=${MP.epoch}`); } catch { MP.busy = false; return; }
    MP.busy = false; MP.since = r.seq; MP.epoch = r.epoch;
    if (r.lost) await reloadMediaState();
    if (Object.keys(r.media).length) mediaChanged(r.media);
    applyProgress(r.items);
    // only the chip: S.status stays with refreshStatus, which notices the job ending (toast,
    // re-enabling the task page's buttons); when this poll sees the end first, it asks for that
    document.getElementById("runchip").innerHTML = runchipHtml(r.running);
    if (S.status?.running && !r.running) refreshStatus();
    const waiting = S.items.some(t => t.media.some(queuedDl));
    if (r.more) MP.timer = setTimeout(pollMedia, 0);
    else if (r.active || (r.running && waiting)) MP.timer = setTimeout(pollMedia, document.hidden ? 4000 : 1000);
  }
  // changes were dropped before this page asked for them: read what it shows again
  async function reloadMediaState() {
    const keys = [...new Set(S.items.flatMap(t => [...t.media, ...(t.quoted?.media || [])].map(m => m.key)))];
    for (let k = 0; k < keys.length; k += 500) {
      try { mediaChanged((await api("/api/media/state", { method: "POST", body: { keys: keys.slice(k, k + 500) } })).media); } catch {}
    }
  }
  const kickMedia = () => { if (!MP.timer && !MP.busy) pollMedia(); };
  // sizes of media not downloaded yet: asked once per item (a free HEAD request on the server)
  async function probeSizes() {
    const keys = [];
    for (const t of S.items) for (const m of [...t.media, ...(t.quoted?.media || [])])
      if (!m.bytes && ["skipped", "failed", "pending"].includes(m.status) && !MP.probed.has(m.key)) { MP.probed.add(m.key); keys.push(m.key); }
    for (let k = 0; k < keys.length; k += 60) {
      let r; try { r = await api("/api/media/sizes", { method: "POST", body: { keys: keys.slice(k, k + 60) } }); } catch { continue; }
      const map = {}; for (const [key, n] of Object.entries(r.sizes)) map[key] = { bytes: n };
      if (Object.keys(map).length) mediaChanged(map);
    }
  }
  const tailHtml = () => S.loading ? `<span class="muted">加载中…</span>` : S.done && S.items.length ? `<span class="muted">到底了 · 共 ${S.items.length} 条</span>` : "";

  function userHeader() {
    const u = S.user; if (!u) return `<div class="empty">加载中…</div>`;
    const R = S.refresh;
    let btn, note;
    if (R.state === "busy") { btn = `<button class="refresh" disabled aria-label="正在刷新"><span class="spin"></span></button>`; note = "正在从 X 获取最新资料…"; }
    else if (R.state === "confirm") { btn = `<button class="refresh undo" id="rf-confirm">仍然更新</button><button class="refresh" id="rf-cancel">保留旧资料</button>`;
      note = `新资料看起来不对劲：<b>${esc(R.result.reasons.join("、"))}</b>。可能是临时状态，确认后才会写入。`; }
    else if (R.state === "done") { btn = `<button class="refresh undo" id="rf-undo">↶ 撤销</button>`;
      const ch = R.result.changed || [];
      note = R.result.result === "updated" ? (ch.length ? `刷新完成：<b>${ch.map(fieldName).join("、")}</b> 有变化。不对的话点「撤销」。` : "刷新完成，资料没有变化。")
        : R.result.result === "suspended" ? "X 显示该账号<b>已被封禁</b>，资料保持不变。" : "X 上找不到该账号，资料保持不变。"; }
    else { btn = `<button class="refresh" id="rf">↻ 刷新资料</button>`; note = `上次刷新 ${ago(u.profile_fetched_at)} · 约 $0.01`; }
    const status = u.status === "active" ? `<span class="pill ok">正常</span>` : u.status === "suspended" ? `<span class="pill bad">已封禁 · 存档照常可看</span>` : `<span class="pill bad">${u.status === "protected" ? "已锁推" : "找不到"}</span>`;
    return `<section class="uhead">
      <img class="ava" alt="" src="${esc(u.avatar || "")}">
      <div style="min-width:0"><h2>${esc(u.name)} ${status} ${u.watch?.enabled ? `<span class="pill dim">抓取中</span>` : ""}</h2>
        <div class="handle">@${esc(u.username)} · id ${esc(u.id)}</div>
        ${u.bio ? `<p class="bio">${esc(u.bio)}</p>` : `<p class="bio muted">（没有简介）</p>`}
        <div class="stats">${u.tweet_count != null ? `<span>推文 ${u.tweet_count}</span>` : ""}${u.followers != null ? `<span>粉丝 ${u.followers}</span>` : ""}<span>本地已存 ${u.stored}</span><span>已收藏 ${u.bookmarked}</span>${safeUrl(u.url) ? `<a href="${esc(u.url)}" target="_blank" rel="noopener noreferrer">${esc(u.url.replace(/^https?:\/\//, "").slice(0, 40))}</a>` : u.url ? `<span>${esc(u.url.slice(0, 40))}</span>` : ""}</div></div>
      <div class="uactions"><div class="row" style="justify-content:flex-end">${btn}</div><div class="note">${note}</div>
        <button class="linkish" id="rf-history">资料历史（${u.history_count} 个版本）</button>
        <a class="linkish" href="https://x.com/${esc(u.username)}" target="_blank" rel="noopener noreferrer">在 X 打开 ↗</a>
        <button class="linkish danger" id="user-delete">本地删除这个推主</button></div>
    </section>
    ${S.history ? historyHtml() : ""}
    <div class="bar"><div class="seg" role="group" aria-label="推主内容"><button data-utab="all" aria-pressed="${S.userTab === "all"}">全部推文</button><button data-utab="bm" aria-pressed="${S.userTab === "bm"}">仅已收藏</button></div>
      <div class="row" role="group" aria-label="隐藏" style="gap:6px">${[["rt", "隐藏转推"], ["re", "隐藏回复"], ["qt", "隐藏引用"]].map(([k, l]) => `<button class="chip" data-uhide="${k}" aria-pressed="${!!S.userHide[k]}">${l}</button>`).join("")}</div>
      <span class="spacer"></span>${dateJump()}</div>`;
  }
  const safeUrl = u => /^https?:\/\//i.test(u || "") ? u : null;
  const fieldName = k => ({ username: "用户名", display_name: "昵称", bio: "简介", url: "链接", location: "位置", profile_image_url: "头像", status: "状态" }[k] || k);
  function historyHtml() {
    const reason = r => ({ before_refresh: "刷新前", observed_change: "抓取时发现变化", before_restore: "恢复前" }[r] || r);
    return `<section class="panel"><div class="row"><h3>资料历史</h3><span class="spacer" style="flex:1"></span><button class="linkish" id="hist-close">收起</button></div>
      ${S.history.length ? `<div class="tablewrap"><table><thead><tr><th>保存于</th><th>原因</th><th>昵称 / 用户名</th><th>简介</th><th></th></tr></thead><tbody>
      ${S.history.map(h => `<tr><td class="mono">${full(h.captured_at)}</td><td>${reason(h.reason)}</td><td>${esc(h.display_name)}<br><span class="muted mono">@${esc(h.username)}</span>${h.status !== "active" ? ` <span class="pill bad">${esc(h.status)}</span>` : ""}</td>
        <td class="wrap">${esc(h.bio || "")}</td><td><button class="tool" data-restore="${h.id}">恢复这个版本</button></td></tr>`).join("")}</tbody></table></div>` : `<p class="muted">还没有历史版本。刷新资料时会自动保存一份。</p>`}</section>`;
  }
  const dateJump = () => `<label class="datejump">跳到 <input id="date" type="date" value="${esc(S.date)}"></label>${S.date ? `<button class="chip" id="date-clear">回到最新</button>` : ""}`;

  const setupHint = () => {
    const st = S.status;
    if (st && st.connected === false) return `<section class="panel"><h3>第一步：连接你的 X 开发者账号</h3>
      <p class="help" style="margin:0">程序通过 X 官方 API 读取你的书签，需要先填入你自己的开发者凭据并授权账号。跟着「连接 X」页一步步来，大约 10 分钟；每一步都会检查常见错误。</p>
      <div class="row"><a class="tool primary" href="#setup">去连接 X</a></div></section>`;
    if (!st || st.counts?.all || !st.configured || st.configured.any) return "";
    return `<section class="panel"><h3>还没有选择要抓取的内容</h3>
      <p class="help" style="margin:0">程序默认什么都不下载。到「抓取任务」里选择：要下载的 X 书签文件夹、要抓取的推主，或者打开「同步全部书签」。每一项保存前都会显示预计花费。</p>
      <div class="row"><a class="tool primary" href="#tasks">去设置</a></div></section>`;
  };
  const tokenBanner = () => S.status?.token_error && S.status?.connected !== false ? `<div class="banner">和 X 的连接失效了，抓取会失败。<a href="#setup">去「连接 X」检查 ›</a></div>` : "";

  function browseHeader() {
    const r = S.route, c = S.status?.counts || {};
    const f = r.page === "folder" ? S.folders.find(x => x.folder_id === r.id) : null;
    const g = r.page === "tag" ? (S.tags || []).find(x => String(x.id) === r.id) : null;
    const title = r.page === "folder" ? `X 文件夹 · ${f?.name || ""}` : r.page === "bookmarks" ? "书签" : r.page === "manual" ? "单独保存"
      : r.page === "tag" ? `标签 · ${g?.name || ""}` : r.page === "likes" ? "喜欢" : r.page === "mine" ? "我的推文" : "全部";
    const tagTools = r.page === "tag" && g ? `<button class="linkish" id="tag-rename">改名</button><button class="linkish" id="tag-delete">删除标签</button>` : "";
    const sub = r.page === "tag" ? tagTools : r.page === "folder" && f ? `<span class="muted mono" style="font-size:12px">已存 ${f.stored} · 已知 ${f.item_count ?? 0} · ${f.media_policy === "download" ? "下载媒体" : f.media_policy === "text_only" ? "只存文字" : "跳过"}</span>` : "";
    const chip = (h, label, on) => `<a class="chip" href="#${h}" aria-pressed="${on}" style="text-decoration:none;white-space:nowrap">${label}</a>`;
    const chips = ["tag", "all", "likes", "mine"].includes(r.page) ? `<div class="bar phone-only" role="navigation" aria-label="分类" style="flex-wrap:nowrap;overflow-x:auto;padding-bottom:2px">
        ${chip("all", "全部", r.page === "all")}${chip("likes", "♥ 喜欢", r.page === "likes")}${chip("mine", "我的推文", r.page === "mine")}
        ${(S.tags || []).map(t => `<a class="chip" href="#tag-${t.id}" aria-pressed="${r.page === "tag" && r.id === String(t.id)}" style="text-decoration:none;white-space:nowrap"># ${esc(t.name)}</a>`).join("")}</div>`
      : ["bookmarks", "folder", "manual"].includes(r.page) ? `<div class="bar phone-only" role="navigation" aria-label="书签分类" style="flex-wrap:nowrap;overflow-x:auto;padding-bottom:2px">
        <a class="chip" href="#bookmarks" aria-pressed="${r.page === "bookmarks"}" style="text-decoration:none;white-space:nowrap">全部书签</a>
        ${S.folders.map(f => `<a class="chip" href="#folder-${esc(f.folder_id)}" aria-pressed="${r.page === "folder" && r.id === f.folder_id}" style="text-decoration:none;white-space:nowrap">${esc(f.name)}</a>`).join("")}
        <a class="chip" href="#manual" aria-pressed="${r.page === "manual"}" style="text-decoration:none;white-space:nowrap">单独保存</a></div>` : "";
    return `${chips}${tokenBanner()}${setupHint()}${S.status?.halted ? `<div class="banner">抓取已暂停：${esc(S.status.halted)} <a href="#tasks">去处理</a></div>` : ""}
      <div class="bar"><h2>${esc(title)}</h2>${sub}${S.q && !S.q.startsWith("@") ? `<span class="chip" aria-pressed="true">搜索：${esc(S.q)}</span><button class="chip" id="q-clear">清除</button>` : ""}
      <span class="spacer"></span>${dateJump()}</div>
      ${r.page === "likes" || r.page === "mine" ? ownedHelp(r.page, c) : ""}
      ${r.page === "manual" ? `<section class="panel" style="gap:10px"><div class="row"><h3>粘贴推文链接保存</h3><span class="muted" style="font-size:12px">一行一个，或用空格隔开；本地已有的不花钱，没有的每条约 $0.005 + 每个图片/视频 $0.005</span></div>
        <textarea id="m-text" rows="3" placeholder="https://x.com/xxx/status/123…" aria-label="推文链接" style="width:100%;border:1px solid var(--line);background:var(--bg);border-radius:8px;padding:8px 10px;resize:vertical;font:13px var(--f-mono)"></textarea>
        <div class="row"><span class="muted" id="m-count" style="font-size:12px"></span><span style="flex:1"></span><button class="tool primary" id="m-save">保存</button></div></section>` : ""}`;
  }

  function ownedHelp(page, c) {
    const st = S.status || {}, miss = (st.missing_scopes || []).includes("like.read");
    if (page === "likes") return `<section class="panel" style="gap:8px">
      ${miss ? `<div class="banner">读取喜欢需要 like.read 权限，你现在的授权里没有。<a href="#setup">去「连接 X」重新授权一次 ›</a></div>` : ""}
      <p class="help" style="margin:0">这里是你自己账号点过的喜欢。X 从 2024 年 6 月起把所有人的喜欢都设为私密，所以只能读你自己的，别人的读不到。
        在「抓取任务」里可以打开每天同步；更早的喜欢可以从 X 的数据导出压缩包免费导入。</p>
      ${c.likes_partial ? `<div class="row"><span class="muted" style="font-size:12px">${c.likes_partial} 条来自压缩包，只有文字（没有作者和图片）</span><span style="flex:1"></span><button class="tool" id="likes-fill">补全它们…</button></div>` : ""}
      <div class="row"><a class="tool" href="#tasks" data-goto="likes" style="text-decoration:none">同步设置</a><a class="tool" href="#tasks" data-goto="import" style="text-decoration:none">导入压缩包</a></div></section>`;
    return `<section class="panel" style="gap:8px"><p class="help" style="margin:0">你自己发的推文（不含转推）。在「抓取任务」里可以打开每天同步；以前的推文从 X 的数据导出压缩包导入最省钱（免费，图片视频也在包里）。</p>
      <div class="row"><a class="tool" href="#tasks" data-goto="mine" style="text-decoration:none">同步设置</a><a class="tool" href="#tasks" data-goto="import" style="text-decoration:none">导入压缩包</a></div></section>`;
  }

  function renderContent() {
    const box = document.getElementById("content"); if (!box) return;
    const p = S.route.page;
    if (p === "users") return renderUsers();
    if (p === "follow") return renderFollow();
    if (p === "tasks") return renderTasks();
    if (p === "costs") return renderCosts();
    if (p === "setup") return renderSetup();
    const head = p === "user" ? userHeader() : browseHeader();
    const newer = S.newer ? `<button class="tool loadmore" id="newer">↑ 加载更新的</button>` : "";
    const empty = !S.loading && !S.items.length ? `<div class="empty">${S.q ? "没有搜到相关推文。" : "这里还没有推文。"}</div>` : "";
    box.innerHTML = `<div style="display:grid;gap:16px">${head}${newer}
      <div id="cards" class="${S.layout === "grid" ? "grid masonry" : "feed"}">${S.layout === "grid" ? "" : cardsHtml(S.items)}</div>${empty}
      <div id="tail" style="justify-self:center">${tailHtml()}</div></div>`;
    if (S.layout === "grid") layoutGrid();
    markOverflow(); probeSizes();
  }


  // ------------------------------------------------------------------ setup ("连接 X")
  const USE_CASE = "Personal, read-only backup of my own X bookmarks (and posts from a few accounts I choose) to my home server, for private viewing only. No data is shared, published or resold.";
  const SCOPE_TEXT = [["tweet.read", "读取推文内容"], ["users.read", "读取用户资料（头像、昵称、简介）"], ["bookmark.read", "读取你的书签和书签文件夹"],
    ["follows.read", "读取你的关注列表（用来勾选要抓的推主）"], ["offline.access", "保持连接、自动续期，不用每两小时重新授权"]];
  const SRC = { env: "来自环境变量（这里改不了）", web: "已在本页保存", keys_file: "来自 KEYS 文件", null: "未填写" };
  async function renderSetup(checkNow = false) {
    const box = document.getElementById("content");
    const [info, cfg] = await Promise.all([api("/api/setup"), api("/api/settings")]);
    const f = info.fields, ru = info.redirect_uri;
    const copy = v => `<button class="linkish" data-copy="${esc(v)}">复制</button>`;
    const fld = (k, label, hint) => `<label class="field"><span>${label} · <i class="muted">${SRC[f[k].source]}${f[k].masked ? "：" + esc(f[k].masked) : ""}</i></span>
      <input data-key="${k}" type="password" autocomplete="off" spellcheck="false" placeholder="${f[k].masked ? "留空 = 不修改" : "粘贴到这里"}" ${f[k].source === "env" ? "disabled" : ""}>
      <span class="muted" style="font-size:11.5px">${hint}</span></label>`;
    const warn = info.warnings.map(w => `<li class="${w.level === "error" ? "warn-text" : ""}">${w.level === "error" ? "✗" : "!"} ${esc(w.msg)}</li>`).join("");
    box.innerHTML = `<div class="panels">
      <section class="panel"><h3>连接 X ${info.connected ? `<span class="tag acc">已连接${info.username ? " @" + esc(info.username) : ""}</span>` : `<span class="tag">未连接</span>`}</h3>
        <p class="help">程序用你自己的 X 开发者账号调用官方 API，按量付费，费用从你的开发者余额扣。下面 4 步做完就能用；凭据只保存在本机（data/secrets，权限 600），不会上传到任何地方。</p></section>

      <section class="panel"><h3>① 开通 X 开发者账号并建一个 App（第一次大约 10 分钟）</h3>
        <p class="help">不需要会编程。你需要：一个 X 账号、一张信用卡或借记卡（用来充值 API 余额，预付卡不行）。X 的后台是英文的，下面括号里是按钮上的原文；X 偶尔会改界面，名字对不上时找意思相近的。</p>
        <ol class="help steps" style="margin:0;padding-left:18px;display:grid;gap:10px">
          <li><b>登录开发者后台</b>：打开 <a href="https://console.x.com" target="_blank" rel="noopener noreferrer">console.x.com</a> ↗，用你平时的 X 账号登录。第一次进入会让你同意《开发者协议》（Developer Agreement），勾选同意。</li>
          <li><b>填写用途</b>（Complete your profile / use case）：简单说明你要拿 API 做什么，可以直接用这段英文：
            <div class="row" style="margin-top:4px"><code class="mono" style="font-size:11.5px;white-space:normal">${esc(USE_CASE)}</code> ${copy(USE_CASE)}</div></li>
          <li><b>充值</b>（Billing → Credits）：X API 现在是<b>按量付费</b>，没有月费，先充值再按用量扣。先充 $5 就够试用。X 有新账户赠送额度的活动（第一次用卡充值、第一次自动充值，最多约 $70，以后台显示为准），赠送的额度会先扣，3 个月后过期。</li>
          <li><b>新建 App</b>（New App / Create App）：名字随便起（例如 my-bookmark-archive，名字全站不能重复），描述和用途同上一步。</li>
          <li><b>打开 OAuth 2.0 登录</b>：进入这个 App 的设置（App settings）→ 身份验证设置（Authentication settings / User authentication settings）→ 设置（Set up / Edit）：
            <ul style="margin:4px 0 0;padding-left:18px;display:grid;gap:3px">
              <li>应用类型（Type of App）：选 <b>Web App</b>（或 Automated App / Bot，都是带 Secret 的「Confidential client」）。</li>
              <li>回调地址（Callback URI / Redirect URL）：<code class="mono">${esc(ru)}</code> ${copy(ru)}，必须<b>一字不差</b>，要用 127.0.0.1，不能写 localhost。</li>
              <li>如果还要求填网站（Website URL），随便填一个，例如 https://example.com。</li>
              <li>如果页面上有权限级别（App permissions），选只读（Read）就够。</li>
              <li>点保存（Save）。</li>
            </ul></li>
          <li><b>复制三样东西</b>：在 App 的「Keys and tokens」页，生成并复制下面三项，填到下面第②步：
            <ul style="margin:4px 0 0;padding-left:18px;display:grid;gap:3px">
              <li><b>Client ID</b>（OAuth 2.0 Client ID）：三十几位，通常以 MTpjaQ 结尾。</li>
              <li><b>Client Secret</b>：在 Client ID 下面。</li>
              <li><b>Bearer Token</b>：以一长串 AAAA 开头，用来查余额。</li>
            </ul>
            <span class="warn-text">这些值只显示一次，生成后马上复制保存。</span>丢了只能重新生成（Regenerate），旧的会立刻失效，这里也要跟着改。<br>
            <span class="muted">「API Key / API Secret」「Access Token / Secret」是旧版 OAuth 1.0a 用的，新建的 App 已经没有了；即使看到也<b>不要</b>填到这里。</span></li>
        </ol>
        <details><summary class="muted" style="cursor:pointer;font-size:12.5px">这个程序会要哪些权限？</summary>
          <ul class="help" style="margin:6px 0 0;padding-left:18px;display:grid;gap:3px">
            ${SCOPE_TEXT.map(([k, v]) => `<li><code class="mono">${k}</code>：${v}</li>`).join("")}
            <li>全部是<b>只读</b>：不能发推、点赞、转推、关注，也不能读私信。可以随时在 X 的「设置 → 安全和账号权限 → 应用和会话」里取消授权。</li></ul></details>
        <details><summary class="muted" style="cursor:pointer;font-size:12.5px">官方文档（英文，界面变了以这里为准）</summary>
          <ul class="help" style="margin:6px 0 0;padding-left:18px;display:grid;gap:3px">
            <li><a href="https://docs.x.com/x-api/getting-started/getting-access" target="_blank" rel="noopener noreferrer">Getting access（注册、建 App、拿凭据）↗</a></li>
            <li><a href="https://docs.x.com/fundamentals/developer-apps" target="_blank" rel="noopener noreferrer">Apps（App 设置、回调地址规则）↗</a></li>
            <li><a href="https://docs.x.com/x-api/getting-started/free-credits" target="_blank" rel="noopener noreferrer">Free credits（新账户赠送额度）↗</a></li>
            <li><a href="https://docs.x.com/resources/fundamentals/authentication/oauth-2-0/authorization-code" target="_blank" rel="noopener noreferrer">OAuth 2.0 授权与权限（scope）↗</a></li></ul></details></section>

      <section class="panel"><h3>② 填入凭据</h3>
        <div class="form">${fld("client_id", "OAuth 2.0 Client ID", "三十几位，通常以 MTpjaQ 结尾")}${fld("client_secret", "Client Secret", "五十位左右")}${fld("bearer_token", "Bearer Token", "以一长串 AAAA 开头；用来查余额")}</div>
        ${warn ? `<ul class="help" style="margin:0;padding-left:18px;display:grid;gap:4px">${warn}</ul>` : ""}
        <div class="row"><button class="tool primary" id="su-save">保存凭据</button></div>
        <details><summary class="muted" style="cursor:pointer;font-size:12.5px">回调地址要改？（比如 8765 端口被占用）</summary>
          <p class="help" style="margin:8px 0">回调地址不需要真的能打开：授权后浏览器跳过去，就算显示「无法访问」也没关系，只要把地址栏里的地址复制回来。改了这里，后台登记的也要一起改。</p>
          <div class="form"><label class="field"><span>回调地址</span><input data-key="auth.redirect_uri" type="url" value="${esc(cfg["auth.redirect_uri"] ?? ru)}"></label></div>
          <div class="row"><button class="tool" data-save="xauth">保存回调地址</button></div></details></section>

      <section class="panel"><h3>③ 检查</h3>
        <p class="help">只做免费的检查（格式、回调地址、查余额），不会产生费用。</p>
        <div id="su-check" style="display:grid;gap:8px"></div>
        <div class="row"><button class="tool" id="su-run">${checkNow ? "重新检查" : "开始检查"}</button></div></section>

      <section class="panel" id="xauth"><h3>④ 授权你的 X 账号</h3>
        <p class="help">授权一次以后会自动续期，平时不用管。会在 X 授权页上看到要读取的内容：推文、用户资料、书签、关注列表，全部只读（明细见第①步「这个程序会要哪些权限？」）。</p>
        <div class="row"><button class="tool ${info.connected ? "" : "primary"}" id="xa-start">${info.connected ? "重新授权" : "打开 X 授权页"}</button></div>
        <div id="xa-step" hidden style="display:grid;gap:8px">
          <p class="help" style="margin:0">1. 点下面的链接，在新标签页登录 X，点「Authorize app」。<br>2. 浏览器会跳到 <code class="mono">${esc(ru)}?state=…&code=…</code>，页面很可能打不开，<b>没关系</b>：把<b>地址栏里的完整地址</b>复制过来。<br>3. 30 秒内粘贴并点「完成授权」（X 的授权码很快过期）。</p>
          <a id="xa-link" class="tool" target="_blank" rel="noopener noreferrer" href="#">打开 X 授权页 ↗</a>
          <div class="row"><input id="xa-url" placeholder="粘贴跳转后的完整地址" aria-label="授权后的地址" style="flex:1 1 260px;border:1px solid var(--line);background:var(--bg);border-radius:8px;padding:7px 10px;min-width:0"><button class="tool primary" id="xa-finish">完成授权</button></div>
          <details><summary class="muted" style="cursor:pointer;font-size:12.5px">X 授权页显示「Something went wrong」或「Callback URL not approved」？</summary>
            <ul class="help" style="margin:6px 0 0;padding-left:18px;display:grid;gap:3px">
              <li>后台登记的 Callback URI 和上面的地址不完全一样（http/https、127.0.0.1/localhost、端口、末尾斜杠）。</li>
              <li>还没在「User authentication settings」里启用 OAuth 2.0，或改完没点保存。</li>
              <li>Client ID 填的是 API Key。</li></ul></details>
        </div></section>

      <section class="panel"><h3>⑤ 读取书签文件夹</h3>
        <p class="help">文件夹列表直接从你的 X 账号读（免费）。读到后所有文件夹默认「跳过」，到「抓取任务」里选哪些要下载。没有文件夹（X Premium 才有）的话，可以在「抓取任务」打开「同步全部书签」。</p>
        <div class="row"><button class="tool" id="su-folders" ${info.connected ? "" : "disabled"}>读取文件夹列表</button><a class="tool" href="#tasks">去「抓取任务」选择 ›</a></div></section>
    </div>`;
    if (checkNow) runSetupCheck();
  }
  async function runSetupCheck() {
    const el = document.getElementById("su-check"); if (!el) return;
    el.innerHTML = `<span class="muted">检查中…</span>`;
    try {
      const r = await api("/api/setup/check", { method: "POST" });
      el.innerHTML = r.items.map(i => `<div style="display:grid;grid-template-columns:22px 1fr;gap:2px 8px;font-size:13px">
        <b class="${i.ok === false ? "warn-text" : ""}">${i.ok === true ? "✓" : i.ok === false ? "✗" : "–"}</b><b>${esc(i.title)}</b>
        <span></span><span class="muted">${esc(i.detail)}</span>
        ${i.fix ? `<span></span><span${i.ok === false ? ` class="warn-text"` : ""}>怎么办：${esc(i.fix)}</span>` : ""}</div>`).join("");
    } catch (e) { el.innerHTML = `<span class="warn-text">${esc(e.message)}</span>`; }
  }

  // ------------------------------------------------------------------ users page
  const USER_FILTERS = { all: "全部", watched: "抓取中", unwatched: "未抓取", suspended: "已封禁" };
  async function renderUsers(reload = true) {
    const box = document.getElementById("content");
    if (reload || !S.usersList) {
      if (!S.usersList) box.innerHTML = `<div class="bar"><h2>推主</h2></div><div class="empty">加载中…</div>`;
      S.usersList = await api("/api/users?limit=1000");
    }
    const all = S.usersList, f = S.usersFilter || "all";
    const test = { all: () => true, watched: u => u.watched, unwatched: u => !u.watched, suspended: u => u.status !== "active" };
    const list = all.filter(test[f]);
    const counts = Object.fromEntries(Object.keys(USER_FILTERS).map(k => [k, all.filter(test[k]).length]));
    box.innerHTML = `<div style="display:grid;gap:16px"><div class="bar"><h2>推主</h2>
        <div class="seg" role="group" aria-label="筛选推主">${Object.entries(USER_FILTERS).filter(([k]) => k !== "suspended" || counts.suspended)
          .map(([k, t]) => `<button data-ufilter="${k}" aria-pressed="${f === k}">${t} <span class="mono" style="font-size:11px;opacity:.7">${counts[k]}</span></button>`).join("")}</div>
        <span class="spacer"></span>${f === "watched" ? `<a class="linkish" href="#tasks">管理抓取任务 ›</a>` : ""}</div>
      <p class="help" style="margin:0">这里只列出本地存有 TA 推文的人（比如收藏过 TA 的推文）和正在抓取的人。你在 X 上关注的全部账号在<a href="#follow">关注列表 ›</a>里，勾选后才会开始抓取。</p>
      ${list.length ? `<div class="grid" style="columns:auto 280px">${list.map(u => `<a class="card" href="#user-${esc(u.id)}" style="text-decoration:none;color:inherit">
        <div class="cbody" style="grid-template-columns:auto 1fr;align-items:center"><img alt="" loading="lazy" src="${esc(u.avatar || "")}" style="width:44px;height:44px;border-radius:50%;object-fit:cover;background:var(--raised)">
        <div style="min-width:0"><div style="font-weight:500;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(u.name)} ${u.status !== "active" ? `<span class="pill bad">${u.status === "suspended" ? "已封禁" : esc(u.status)}</span>` : ""}${u.watched ? ` <span class="pill dim">抓取中</span>` : ""}</div>
        <div class="mono muted" style="font-size:12px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">@${esc(u.username)} · 已存 ${u.stored} 条${u.bookmarked ? ` · 其中收藏 ${u.bookmarked} 条` : ""}</div></div></div></a>`).join("")}</div>`
        : `<div class="empty">${f === "watched" ? `还没有在抓取的推主。<a href="#tasks">去添加</a>` : "这里没有推主。"}</div>`}</div>`;
  }

  // ------------------------------------------------------------------ following page
  const F = { users: [], pick: {}, q: "", synced: null };
  const visibleFollow = () => { const q = F.q.trim().toLowerCase().replace(/^@/, "");
    return F.users.filter(u => !q || u.username.toLowerCase().includes(q) || (u.name || "").toLowerCase().includes(q) || (u.bio || "").toLowerCase().includes(q)); };
  async function renderFollow() {
    const box = document.getElementById("content");
    const r = await api("/api/following");
    F.users = r.users; F.synced = r.synced_at; F.pick = Object.fromEntries(r.users.map(u => [u.id, u.watched]));
    const running = S.status?.running?.name === "following";
    box.innerHTML = `<div class="panels">
      <section class="panel"><div class="row"><h3>关注列表</h3><span class="muted" style="font-size:12px">${F.synced ? `${F.users.length} 人 · 同步于 ${ago(F.synced)}` : "还没有同步"}</span><span style="flex:1"></span>
        ${running ? `<span class="running"><span class="spin"></span>正在同步…</span>` : `<button class="tool" id="f-sync">${F.synced ? "重新同步" : "同步关注列表"}</button>`}</div>
        <p class="help">勾选要抓取的推主，保存前会显示预计花费。默认一个都不选；取消勾选就是停止抓取，已存的推文保留。新加的人按「其他设置」里的默认回溯方式（现在是：${esc(modeLabel(S.settings?.["watch.default_backfill"] || "now", S.settings?.["watch.default_value"]))}）。</p>
        ${F.users.length ? `<div class="row"><input id="f-q" placeholder="搜昵称、@用户名或简介" aria-label="搜索关注列表" value="${esc(F.q)}" style="flex:1 1 220px;border:1px solid var(--line);background:var(--bg);border-radius:999px;padding:7px 14px;min-width:0">
          <button class="tool" id="f-all">全选当前</button><button class="tool" id="f-none">全不选当前</button></div>` : ""}
      </section>
      <div id="f-list"></div>
      ${F.users.length ? `<div class="panel f-footer"><div class="row"><span id="f-summary"></span><span style="flex:1"></span><button class="tool primary" id="f-save">保存</button></div></div>` : ""}
    </div>`;
    if (!S.settings) { try { S.settings = await api("/api/settings"); } catch {} }
    renderFollowList();
  }
  function renderFollowList() {
    const el = document.getElementById("f-list"); if (!el) return;
    const list = visibleFollow();
    el.innerHTML = list.length ? `<div class="flist">${list.map(u => `<label class="frow">
        <input type="checkbox" data-fpick="${esc(u.id)}" ${F.pick[u.id] ? "checked" : ""} aria-label="抓取 ${esc(u.name)}">
        <img alt="" loading="lazy" src="${esc(u.avatar || "")}">
        <span class="fmain"><span class="fname">${esc(u.name)} <span class="muted mono" style="font-size:12px">@${esc(u.username)}</span>
          ${u.status !== "active" ? `<span class="pill bad">${u.status === "suspended" ? "已封禁" : esc(u.status)}</span>` : ""}${u.watched ? ` <span class="pill dim">抓取中</span>` : ""}</span>
          ${u.bio ? `<span class="fbio">${esc(u.bio)}</span>` : ""}</span>
        <span class="muted mono fstat">${u.tweet_count != null ? `推文 ${u.tweet_count}` : ""}${u.stored ? `<br>已存 ${u.stored}` : ""}</span></label>`).join("")}</div>`
      : `<div class="empty">${F.users.length ? "没有匹配的人" : "点上面的「同步关注列表」"}</div>`;
    updateFollowFooter();
  }
  function updateFollowFooter() {
    const el = document.getElementById("f-summary"); if (!el) return;
    const add = F.users.filter(u => F.pick[u.id] && !u.watched).length, rem = F.users.filter(u => !F.pick[u.id] && u.watched).length;
    const total = F.users.filter(u => F.pick[u.id]).length;
    el.textContent = `已选 ${total} 人` + (add || rem ? `（新增 ${add}，停止 ${rem}）` : "");
  }

  // ------------------------------------------------------------------ tasks page
  const T = { cand: null, est: null };
  const WATCH_FOLD = 8;
  const watchOpen = n => store.get("watchOpen", null) ?? n <= WATCH_FOLD;
  async function renderTasks() {
    const box = document.getElementById("content");
    const [cfg, watch, jobs, fo, files] = await Promise.all([api("/api/settings"), api("/api/watch"), api("/api/jobs?limit=1"), api("/api/folders"), api("/api/import/files").catch(() => [])]);
    IMP.files = files;
    S.settings = cfg;
    const st = S.status || {};
    const inp = (k, label, type = "number", extra = "") => `<label class="field"><span>${label}</span><input data-key="${k}" type="${type}" value="${esc(cfg[k] ?? "")}" ${extra}></label>`;
    const sel = (k, label, opts) => `<label class="field"><span>${label}</span><select data-key="${k}">${opts.map(([v, t]) => `<option value="${v}" ${String(cfg[k]) === v ? "selected" : ""}>${t}</option>`).join("")}</select></label>`;
    const chk = (k, label) => `<label class="check"><input type="checkbox" data-key="${k}" ${cfg[k] ? "checked" : ""}>${label}</label>`;
    const pol = [["download", "下载图片和视频"], ["text_only", "只存文字"], ["skip", "跳过"]];
    const modes = [["now", "从现在开始（不回溯）"], ["count", "最近 N 条"], ["months", "最近 N 个月"], ["all", "全部 · 省钱（只翻最近一段）"], ["all-max", "全部 · 完整（全量搜索，只为要的付费）"]];
    const modeHelp = `省钱模式按时间线翻，X 只翻最近约 800 条动态（转推、回复也占名额）就停，爱回复、爱转推的人可能只剩几条原创。完整模式用 X 的全量搜索，一直能找到开号时，并且按每个推主的「转推 / 回复 / 引用」开关让 X 先过滤，不要的不收钱。`;
    const running = st.running;
    const parts = jobs.parts || {};
    const every = k => esc(Math.max(1, Math.round(cfg[k] || 1)));
    // one part of the daily run: its own switch and interval, a button to run it now, when it last ran
    const partRow = (part, everyKey, label, run, runLabel, save = "") => `<div class="row partrow">${chk(part + ".enabled", label)}
      <label class="field inline"><span>每</span><input data-key="${everyKey}" type="number" min="1" max="60" step="1" value="${every(everyKey)}" aria-label="${label}：隔几天一次" style="width:4.5em"><span>天一次</span></label>
      <button class="tool" data-run="${run}" ${running ? "disabled" : ""}>${runLabel}</button>
      <span class="muted" style="font-size:12px">上次 ${ago(parts[part]?.last_run)}</span>${save ? `<button class="tool primary partsave" data-save="${save}">保存</button>` : ""}</div>`;
    const PART_UI = [["bookmarks", "全部书签", "bookmarks"], ["folders", "书签文件夹", "folders"], ["watch", "推主", "watch"], ["likes", "喜欢", "likes"], ["mine", "我的推文", "mine"]];
    const auto = cfg["schedule.enabled"];
    const chip = ([part, label, jump]) => { const p = parts[part] || {};
      const state = !p.on ? "关" : p.every === 1 ? "每天" : `每 ${p.every} 天`;
      return `<button class="partchip ${p.on ? "on" : "off"}" data-jump="${jump}" title="去设置「${label}」"><b>${label}</b><span>${state}${p.on && !p.due ? " · 今天不到期" : ""}</span></button>`; };
    box.innerHTML = `<div class="panels">
      ${tokenBanner()}
      ${st.halted ? `<div class="banner">抓取已暂停：${esc(st.halted)} <button class="tool" id="resume">调整上限后恢复抓取</button></div>` : ""}

      ${st.held?.posts ? `<div class="banner">文件夹里有 ${st.held.posts} 条还没存的推文在等你确认，全部抓取约 $${st.held.usd.toFixed(2)}。在下面的「X 书签文件夹」里决定抓不抓。</div>` : ""}

      <section class="panel" data-panel="schedule" id="p-schedule"><h3>运行</h3>
        <p class="help">总开关打开后，每天到点按顺序跑下面打开了、并且到了间隔的部分，最后下载媒体。每一项的开关和频率在它自己的设置里，点下面的标签可以跳过去。</p>
        <div class="row">${chk("schedule.enabled", "每天自动同步")}<label class="field inline"><span>时间</span><input data-key="schedule.daily_time" type="time" value="${esc(cfg["schedule.daily_time"])}"></label>
          <button class="tool primary" data-save="schedule">保存</button></div>
        <div class="parts ${auto ? "" : "paused"}">${PART_UI.map(chip).join("")}<button class="partchip on" data-jump="adv" title="去设置媒体"><b>下载媒体</b><span>每次同步后</span></button></div>
        ${auto ? "" : `<p class="help" style="margin:0">总开关关着：上面这些都不会自动运行，只能手动。</p>`}
        <div class="row"><button class="tool" data-run="daily" ${running ? "disabled" : ""}>立即全部同步</button><button class="tool" data-run="media" ${running ? "disabled" : ""}>只下载媒体</button>
          ${running ? `<span class="running"><span class="spin"></span>正在运行：${esc(jobName(running.name))}</span>` : ""}<span style="flex:1"></span><a class="linkish" href="#costs">运行记录和费用 ›</a></div></section>

      <section class="panel" data-panel="watch" id="p-watch"><h3>推主抓取</h3>
        ${partRow("watch", "watch.every_days", "每日同步时抓推主的新推文", "users", "立即抓全部推主", "watch")}
        <p class="help">想从关注的人里挑？<a href="#follow">去关注列表勾选 ›</a>　也可以直接输入 @用户名、主页链接、推文链接或数字 ID。本地已经有的推主不花钱；没有的要查一次资料，约 $0.01。</p>
        <div class="row"><div class="field" style="flex:1 1 260px"><input id="w-target" placeholder="@用户名 / x.com/... / 数字 ID" aria-label="要添加的推主"></div><button class="tool" id="w-find">查找</button></div>
        <div id="w-cand">${T.cand ? candHtml(modes) : ""}</div>
        ${watch.length ? `<details class="wlist" ${watchOpen(watch.length) ? "open" : ""}><summary>已添加 ${watch.length} 个推主${watch.some(w => !w.enabled) ? `<span class="muted">（${watch.filter(w => w.enabled).length} 个在抓）</span>` : ""}</summary>` : ""}
        ${watch.length ? `<div class="row wbulk"><span class="muted" style="font-size:12px" id="wb-count">勾选推主后批量修改回溯：</span>
          <select id="wb-mode" aria-label="新的回溯方式">${modes.map(([v, t]) => `<option value="${v}" ${(W.mode || "all-max") === v ? "selected" : ""}>${t}</option>`).join("")}</select>
          <input id="wb-value" type="number" min="1" value="${esc(W.value || 50)}" aria-label="条数或月数" style="width:6em" ${["count", "months"].includes(W.mode || "all-max") ? "" : "hidden"}>
          <button class="tool" id="wb-apply">修改选中的回溯</button></div>
        <p class="help" style="margin:0">${modeHelp} 改回溯方式时，已经抓过的部分不会重复付费，只从已存最旧的那条继续往前。</p>` : ""}
        <div class="tablewrap"><table><thead><tr><th><input type="checkbox" id="wb-all" aria-label="全选推主"></th><th>推主</th><th>抓取</th><th>转推</th><th>回复</th><th>引用</th><th>回溯</th><th class="num">已存</th><th>上次</th><th></th></tr></thead><tbody>
          ${watch.map(w => `<tr data-w="${esc(w.user_id)}">
            <td><input type="checkbox" data-wpick aria-label="选中 @${esc(w.username)}" ${W.pick[w.user_id] ? "checked" : ""}></td>
            <td><a class="wuser" href="#user-${esc(w.user_id)}" style="color:inherit;text-decoration:none"><img alt="" src="${esc(w.avatar || "")}"><span>${esc(w.display_name || w.username)}<br><span class="muted mono" style="font-size:12px">@${esc(w.username)}</span></span></a></td>
            ${["enabled", "include_retweets", "include_replies", "keep_quotes"].map(k => `<td><input type="checkbox" data-wflag="${k}" ${w[k] ? "checked" : ""} aria-label="${k}"></td>`).join("")}
            <td class="muted" style="font-size:12px;white-space:normal;min-width:150px;max-width:240px">${esc(modeLabel(w.backfill_mode, w.backfill_value))}${w.backfill_mode && w.backfill_mode !== "now" ? (w.backfill_done ? " ✓" : " · 待执行") : ""}${fewHint(w)}</td>
            <td class="num">${w.stored}</td><td class="muted" style="font-size:12px">${ago(w.last_run_at)}</td>
            <td><div class="row" style="flex-wrap:nowrap"><button class="tool" data-wrun ${running ? "disabled" : ""}>立即抓</button><button class="tool danger" data-wdel>移除</button></div></td></tr>`).join("") || `<tr><td colspan="10" class="muted">还没有添加推主</td></tr>`}
        </tbody></table></div>${watch.length ? "</details>" : ""}</section>

      <section class="panel" data-panel="bookmarks" id="p-bookmarks"><h3>书签</h3>
        <p class="help">默认什么都不抓。两种方式可以单用，也可以一起用：<br>
          <b>按 X 书签文件夹抓</b>：下面每个文件夹选「下载」或「只存文字」才会抓。读文件夹清单免费，只为还没存的推文付费。文件夹是 X Premium 的功能。<br>
          <b>同步全部书签</b>：读 X 的书签总列表，能补上不在任何文件夹里的书签，但只看得到最近 800 条（第一次有花费，保存前会显示预估）。打开后，设成「跳过」的文件夹里的书签也会存下文字；图片和视频仍按各文件夹的设置。</p>
        ${partRow("bookmarks", "bookmarks.every_days", "同步全部书签", "bookmarks", "立即同步全部书签")}
        <div class="form" data-unfiled style="${cfg["bookmarks.enabled"] ? "" : "display:none"}">${sel("folders.unfiled_policy", "不在任何文件夹的书签：图片和视频", pol)}</div>
        <h4 class="sub" id="p-folders">X 书签文件夹</h4>
        ${partRow("folders", "folders.check_every_days", "检查 X 书签文件夹", "folders", "立即检查文件夹")}
        <p class="help sub">读文件夹清单免费，抓推文内容收费。一次检查里，所有文件夹合计最多自动抓下面设置的条数；放不下的文件夹先不抓，显示预计费用等你确认。上次检查：${ago(fo.last_check)}。<br>第一次会把每个文件夹的清单读到底，X 有频率限制，书签多时要等几十分钟；之后读到没有新内容的一页就停。也可以点「导入链接」粘贴推文链接，按这个文件夹的设置保存。</p>
        <div class="tablewrap"><table><thead><tr><th>文件夹</th><th>媒体</th><th class="num">已知</th><th class="num">已存</th><th>上次检查</th><th></th></tr></thead><tbody>
          ${fo.folders.map(f => `<tr><td>${esc(f.name)}</td><td><select data-fpol="${esc(f.folder_id)}" aria-label="${esc(f.name)} 的下载方式">${pol.map(([v, t]) => `<option value="${v}" ${f.media_policy === v ? "selected" : ""}>${t}</option>`).join("")}</select></td>
            <td class="num">${f.item_count ?? 0}</td><td class="num">${f.stored}</td><td class="muted" style="font-size:12px">${ago(f.last_synced_at)}</td>
            <td><button class="tool" data-fimport="${esc(f.folder_id)}" ${f.media_policy === "skip" ? `disabled title="先把下载方式改成「下载」或「只存文字」"` : ""}>导入链接</button>${f.held ? `<div class="row" style="margin-top:6px"><span class="warn-text" style="font-size:12px">${f.held.posts} 条待确认 · 约 $${f.held.usd.toFixed(2)}</span><button class="tool" data-held="fetch" data-fid="${esc(f.folder_id)}" data-posts="${f.held.posts}" ${running ? "disabled" : ""}>抓取</button><button class="tool" data-held="decline" data-fid="${esc(f.folder_id)}" data-posts="${f.held.posts}">不抓</button></div>` : ""}</td></tr>`).join("") || `<tr><td colspan="6" class="muted">还没有同步，点上面的「只检查文件夹」</td></tr>`}
        </tbody></table></div>
        <div class="form">${inp("folders.confirm_above", "每次检查最多自动抓多少条新推文", "number", 'step="1" min="1"')}${sel("folders.default_policy", "新出现的文件夹默认", pol)}</div>
        <div class="row"><button class="tool primary" data-save="bookmarks">保存</button></div></section>

      <section class="panel" data-panel="likes" id="p-likes"><h3>喜欢</h3>
        <p class="help">只能读你自己账号的喜欢：X 从 2024 年 6 月起把所有人的喜欢设为私密，别人的读不到。第一次同步会读 X 给得出的全部（约 800 条，有花费，保存前显示预估），之后只读新的。
          更早的喜欢用下面的「导入 X 数据导出」免费导入。${(st.missing_scopes || []).includes("like.read") ? `<br><span class="warn-text">你的授权缺少 like.read，喜欢读不了：<a href="#setup">去重新授权</a></span>` : ""}</p>
        ${partRow("likes", "likes.every_days", "同步我的喜欢", "likes", "立即同步喜欢")}
        <div class="form">${sel("likes.media_policy", "喜欢里的图片和视频", pol)}</div>
        <div class="row"><button class="tool primary" data-save="likes">保存</button></div></section>

      <section class="panel" data-panel="mine" id="p-mine"><h3>我的推文</h3>
        <p class="help">你自己发的推文（不含转推），图片和视频一起保存。第一次同步会读 X 给得出的全部（约 3200 条，有花费，保存前显示预估），之后只读新的。更早的推文用下面的「导入 X 数据导出」免费导入。</p>
        ${partRow("mine", "mine.every_days", "同步我发的推文", "mine", "立即同步我的推文", "mine")}</section>

      ${importPanel()}

      <section class="panel" data-panel="budget"><h3>费用闸门</h3>
        <p class="help">任何一道触发都会停下来，等你在这里恢复。当前余额 ${money(st.balance)}，累计估算花费 ${money3(st.spent_total)}，今天 ${money3(st.spent_today)}。</p>
        <div class="form">${inp("budget.total_usd", "累计花费上限（$）", "number", 'step="0.5" min="0"')}${inp("budget.min_balance_usd", "余额低于此值时停止（$）", "number", 'step="0.5" min="0"')}${inp("budget.daily_usd", "每天花费上限（$，0 为不限）", "number", 'step="0.1" min="0"')}</div>
        <div class="row"><button class="tool primary" data-save="budget">保存</button></div></section>

      <section class="panel" data-panel="adv" id="p-adv"><h3>其他设置</h3>
        <div class="form">${sel("watch.default_backfill", "添加推主时默认回溯", modes)}${inp("watch.default_value", "默认 N（条或月）", "number", 'min="1"')}
          ${inp("bookmarks.first_page_size", "书签增量第一页条数（0 = 自动）", "number", 'min="0" max="100"')}${inp("bookmarks.stop_after_known", "连续遇到几条已存就停", "number", 'min="1" max="50"')}
          ${inp("media.max_video_mb", "视频大小上限（MB，0 为不限）", "number", 'min="0"')}</div>
        <p class="help" style="margin:0">${modeHelp}</p>
        <p class="help" style="margin:0">超过视频大小上限的视频只保存封面，不下载；在大图页可以单独下载某一个，调高上限后下次同步会自动补下。</p>
        <div class="row">${chk("watch.default_retweets", "默认抓转推")}${chk("watch.default_replies", "默认抓回复")}</div>
        <details><summary class="muted" style="cursor:pointer">单价（用于估算，按开发者后台实际扣费调整）</summary><div class="form" style="margin-top:10px">
          ${inp("prices.post_read", "推文 / 条", "number", 'step="0.001"')}${inp("prices.mine_read", "自己的推文 / 条", "number", 'step="0.001"')}${inp("prices.media_read", "媒体 / 个", "number", 'step="0.001"')}${inp("prices.user_read", "用户资料 / 个", "number", 'step="0.001"')}${inp("prices.owned_read", "自己的书签 / 条", "number", 'step="0.001"')}${inp("prices.folder_read", "文件夹 ID / 个", "number", 'step="0.001"')}</div></details>
        <div class="row"><button class="tool primary" data-save="adv">保存</button><span style="flex:1"></span><button class="tool" data-side-edit>编辑侧边栏…</button></div></section>
    </div>`;
    if (S.gotoPanel) { document.getElementById("p-" + S.gotoPanel)?.scrollIntoView({ block: "start" }); S.gotoPanel = null; }
  }
  // ---- X archive import ("下载你的数据" zip)
  const IMP = { files: null, scan: null, file: null, up: null };
  function importPanel() {
    const files = IMP.files || [], sc = IMP.scan;
    return `<section class="panel" id="p-import"><h3>导入 X 数据导出（压缩包）</h3>
      <p class="help">X 可以把你账号的数据打包下载，里面有你<b>全部的喜欢</b>（只有推文 ID 和文字）和<b>你发过的推文</b>（含图片视频）。导入本身不花钱。<br>
        申请：X → 设置和隐私 → 你的账号 → 下载数据存档 → 验证身份后申请，X 准备好（一般一两天）会通知你，下载那个 zip。<br>
        只读取喜欢和推文两部分，不碰私信等其他内容；X 的数据导出里一般没有书签。压缩包含个人数据，导入后建议在这里删掉。</p>
      <div class="row"><input type="file" id="imp-file" accept=".zip,application/zip" aria-label="选择压缩包">
        <button class="tool" id="imp-up" ${IMP.up ? "disabled" : ""}>上传</button>
        ${IMP.up ? `<progress id="imp-prog" max="1" value="${IMP.up.p || 0}" style="flex:1 1 160px"></progress><span class="muted mono" id="imp-pct" style="font-size:12px">${Math.round((IMP.up.p || 0) * 100)}%</span>` : ""}</div>
      ${files.length ? `<div class="tablewrap"><table><thead><tr><th>已上传</th><th class="num">大小</th><th></th></tr></thead><tbody>
        ${files.map(f => `<tr><td class="mono">${esc(f.name)}</td><td class="num">${mb(f.bytes)}</td><td><div class="row" style="flex-wrap:nowrap">
          <button class="tool" data-impscan="${esc(f.name)}">检查内容</button><button class="tool danger" data-impdel="${esc(f.name)}">删除</button></div></td></tr>`).join("")}</tbody></table></div>` : ""}
      ${sc ? scanHtml(sc) : ""}</section>`;
  }
  function scanHtml(sc) {
    const f = sc.fill, mismatch = sc.account_matches === false;
    return `<div class="ucard" style="grid-template-columns:1fr"><div style="display:grid;gap:10px">
      <div><b>${esc(IMP.file)}</b> <span class="muted">· 账号 @${esc(sc.account.username || sc.account.id)}</span></div>
      ${mismatch ? `<div class="banner">这个压缩包属于另一个账号，不是你在「连接 X」里授权的账号，不能导入。</div>` : sc.account_matches == null ? `<div class="banner">还没连接 X 账号，没法确认压缩包是你的：先去「连接 X」授权。</div>` : ""}
      <label class="check"><input type="checkbox" id="imp-likes" ${sc.likes.total ? "checked" : "disabled"}>导入喜欢：共 ${sc.likes.total} 条，新的 ${sc.likes.new} 条（免费，只有文字）</label>
      <label class="check"><input type="checkbox" id="imp-mine" ${sc.mine.total ? "checked" : "disabled"}>导入我的推文：共 ${sc.mine.total} 条（不含转推），新的 ${sc.mine.new} 条，图片视频 ${sc.mine.media_files} 个（免费，从压缩包里拿）</label>
      <label class="check"><input type="checkbox" id="imp-fill" ${f.posts ? "" : "disabled"}>导入后向 X 补全喜欢的作者、全文和图片信息：${f.posts} 条，约 <b>${money3(f.total_usd)}</b></label>
      <p class="help" style="margin:0 0 0 26px">推文 ${f.posts} × $${(S.settings?.["prices.post_read"] ?? 0.005)} ≈ ${money3(f.posts_usd)}；图片视频信息按每条 1 个估 ≈ ${money3(f.media_usd)}；没存过的作者按 4 成估 ≈ ${money3(f.authors_usd)}。
        已删除或设为私密的推文 X 不返回，不收费。不补全也能看和搜索文字，以后可以在「喜欢」页随时补。</p>
      <label class="check" style="margin-left:26px"><input type="checkbox" id="imp-media" ${S.settings?.["likes.media_policy"] === "download" ? "checked" : ""}>补全后把喜欢里的图片和视频下载到本地（下载本身不花钱，占硬盘）</label>
      <div class="row"><span style="flex:1"></span><button class="tool" id="imp-cancel">取消</button>
        <button class="tool primary" id="imp-run" ${mismatch || sc.account_matches == null ? "disabled" : ""}>开始导入</button></div></div></div>`;
  }
  async function refreshImport() {
    try { IMP.files = await api("/api/import/files"); } catch { IMP.files = []; }
    const el = document.getElementById("p-import"); if (el) el.outerHTML = importPanel();
  }
  function uploadArchive() {
    const inp = document.getElementById("imp-file"), file = inp?.files?.[0];
    if (!file) return toast("先选择压缩包");
    IMP.up = { p: 0 }; refreshImport();
    const xhr = new XMLHttpRequest();
    xhr.open("PUT", "/api/import/upload?name=" + encodeURIComponent(file.name));
    xhr.upload.onprogress = e => { if (!e.lengthComputable) return; IMP.up.p = e.loaded / e.total;
      const pr = document.getElementById("imp-prog"), pc = document.getElementById("imp-pct");
      if (pr) pr.value = IMP.up.p; if (pc) pc.textContent = Math.round(IMP.up.p * 100) + "%"; };
    xhr.onload = () => { IMP.up = null; if (xhr.status === 200) { const r = JSON.parse(xhr.responseText); toast("已上传"); scanArchive(r.name); } else { toast("上传失败：" + xhr.status); refreshImport(); } };
    xhr.onerror = () => { IMP.up = null; toast("上传失败：网络中断"); refreshImport(); };
    xhr.send(file);
  }
  async function scanArchive(name) {
    IMP.file = name; IMP.scan = null;
    try { IMP.scan = await api("/api/import/scan", { method: "POST", body: { file: name } }); } catch (err) { toast(err.message); }
    await refreshImport();
    document.getElementById("p-import")?.scrollIntoView({ block: "start", behavior: "smooth" });
  }

  // "全部 · 省钱" finished with far fewer posts than the account has: most of its recent activity
  // is replies / retweets, which count against X's 800 limit
  const fewHint = w => w.backfill_check && !w.backfill_done
    ? `<br><span class="warn-text">升级后无法确定这次回溯已经存了多少条，已暂停。勾选后再应用一次「最近 ${w.backfill_value} 条」继续，会按「还要再存 ${w.backfill_value} 条」计算（可以改小），先显示费用</span>`
    : w.backfill_check
    ? `<br><span class="warn-text">旧版本少存了：只存了 ${w.backfill_kept || 0} 条（设的是 ${w.backfill_value} 条），跳过的引用被算进去了。勾选后再应用一次「最近 ${w.backfill_value} 条」可以补齐，会先显示费用</span>`
    : w.backfill_mode === "all" && w.backfill_done && w.tweet_count
    && (w.backfill_progress || 0) < Math.min(w.tweet_count, 800) / 2
    ? `<br><span class="warn-text">只拿到 ${w.backfill_progress || 0} 条，多半是回复/转推太多；可改成「全部 · 完整」</span>`
    : w.backfill_mode === "all-max" && w.backfill_done && (w.reached || 0) < 4 && w.older_missing
    ? `<br><span class="warn-text">旧版没翻到底；勾选后再应用一次「全部 · 完整」，会从已存最旧的那条往前搜</span>` : "";
  const W = { pick: {}, mode: null, value: null };
  const modeLabel = (m, v) => ({ now: "从现在开始", count: `最近 ${v} 条`, months: `最近 ${v} 个月`, all: "全部 · 省钱", "all-max": "全部 · 完整" }[m] || "—");
  // what one run changed, one line per kind, with counts (names from /api/jobs)
  function runDetail(r, names) {
    let s; try { s = JSON.parse(r.summary_json || "{}"); } catch { return []; }
    const out = [], fn = names?.folders || {}, un = names?.users || {}, n = v => Number(v) || 0;
    if (s.bookmarks && typeof s.bookmarks === "object") out.push(`全部书签：新增 ${n(s.bookmarks.new)} 条`);
    if (s.folders && typeof s.folders === "object") {
      const fs = Object.entries(s.folders).filter(([, f]) => f && typeof f === "object");
      const got = fs.filter(([, f]) => n(f.fetched)).map(([id, f]) => `「${fn[id] || id}」${n(f.fetched)}`);
      const held = fs.reduce((a, [, f]) => a + n(f.held), 0), listed = fs.reduce((a, [, f]) => a + n(f.new), 0);
      out.push(`书签文件夹：检查 ${fs.length} 个，${got.length ? "新存 " + got.join("、") : "没有新存的推文"}${listed ? `（清单里新出现 ${listed} 条）` : ""}${held ? `，${held} 条等你确认费用` : ""}`);
    }
    if (s.users && typeof s.users === "object") {
      const us = Object.entries(s.users), kept = ([, u]) => n(u?.incremental?.kept) + n(u?.backfill?.kept);
      const got = us.filter(u => kept(u)).sort((a, b) => kept(b) - kept(a));
      const errs = us.filter(([, u]) => u?.error).length;
      out.push(`推主：检查 ${us.length} 个，${got.length ? `${got.length} 个有新推文共 ${got.reduce((a, u) => a + kept(u), 0)} 条（${got.slice(0, 6).map(u => "@" + (un[u[0]] || u[0]) + " " + kept(u)).join("、")}${got.length > 6 ? " 等" : ""}）` : "没有新推文"}${errs ? `，${errs} 个出错` : ""}`);
    }
    if (s.user) out.push(`单个推主：新存 ${n(s.user.incremental?.kept) + n(s.user.backfill?.kept)} 条`);
    if (s.likes) out.push(`喜欢：新增 ${n(s.likes.new)} 条`);
    if (s.mine) out.push(`我的推文：新增 ${n(s.mine.new)} 条`);
    if (s.likes_fill) out.push(`补全喜欢：${n(s.likes_fill.fetched ?? s.likes_fill.got)} 条`);
    if (s.folder_fetch) out.push(`「${s.folder_fetch.folder}」待确认的：新存 ${n(s.folder_fetch.fetched)} 条，拿不到 ${n(s.folder_fetch.unavailable)} 条`);
    if (s.folder_import) out.push(`导入到「${s.folder_import.folder}」：${n(s.folder_import.pasted)} 条，新存 ${n(s.folder_import.fetched)} 条，拿不到 ${n(s.folder_import.unavailable)} 条`);
    if (s.import) out.push(`导入压缩包：${["likes", "mine"].filter(k => s.import[k]).map(k => `${k === "likes" ? "喜欢" : "推文"} ${n(s.import[k].new)} 条新的`).join("、") || "没有新内容"}`);
    if (s.following) out.push(`关注列表：${n(s.following.following)} 人`);
    if (s.media && typeof s.media === "object") {
      if (s.media.error) out.push(`下载媒体出错：${s.media.error}`);
      else { const m = s.media, extra = [["dedup", "重复的"], ["too_large", "过大跳过"], ["failed", "失败"], ["gone", "已删除"]].filter(([k]) => n(m[k])).map(([k, t]) => `${t} ${n(m[k])}`);
        out.push(`下载媒体：${n(m.done)} 个${extra.length ? "（" + extra.join("，") + "）" : ""}`); }
    }
    if (s.recovered_payloads) out.push(`补存上次中断时已付费的内容：${n(s.recovered_payloads)} 页`);
    return out;
  }

  function candHtml(modes) {
    const u = T.cand, d = S.settings || {};
    const mode = T.mode ?? d["watch.default_backfill"] ?? "now", val = T.value ?? d["watch.default_value"] ?? 50;
    return `<div class="ucard"><img alt="" src="${esc(u.avatar || "")}"><div style="min-width:0;display:grid;gap:10px">
      <div><b>${esc(u.name)}</b> <span class="muted mono">@${esc(u.username)}</span> ${u.status !== "active" ? `<span class="pill bad">${esc(u.status)}</span>` : ""}
        <div class="muted mono" style="font-size:12px">推文 ${u.tweet_count ?? "?"} · 粉丝 ${u.followers ?? "?"}</div>${u.bio ? `<p class="bio">${esc(u.bio)}</p>` : ""}
        ${u.already ? `<p class="muted" style="font-size:12px;margin:4px 0 0">已经在抓取列表里，再次添加会更新设置并重新执行回溯。</p>` : ""}</div>
      <div class="form"><label class="field"><span>回溯范围</span><select id="w-mode">${modes.map(([v, t]) => `<option value="${v}" ${mode === v ? "selected" : ""}>${t}</option>`).join("")}</select></label>
        ${mode === "count" || mode === "months" ? `<label class="field"><span>${mode === "count" ? "条数" : "月数"}</span><input id="w-value" type="number" min="1" value="${esc(val)}"></label>` : ""}</div>
      <div class="row"><label class="check"><input type="checkbox" id="w-rt" ${(T.rt ?? d["watch.default_retweets"]) ? "checked" : ""}>抓转推</label><label class="check"><input type="checkbox" id="w-rp" ${(T.rp ?? d["watch.default_replies"]) ? "checked" : ""}>抓回复</label><label class="check"><input type="checkbox" id="w-qt" ${(T.qt ?? true) ? "checked" : ""}>保留引用转推</label></div>
      <div class="row"><span class="muted" id="w-est">${estText(T.est)}</span><span style="flex:1"></span>
        <button class="tool" id="w-cancel">取消</button><button class="tool primary" id="w-add" ${T.est && T.estFor === T.estKey ? "" : "disabled"}>确认添加</button></div></div></div>`;
  }
  function estText(e) {
    return e ? `预计最多 ${e.max_posts} 条，约 ${money3(e.max_usd)}（按本地平均每条 ${e.avg_media} 个媒体估算；作者资料和被引用推文另算）${e.note ? "。" + e.note : ""}` : "";
  }
  // what the add form currently asks for; a cost shown or confirmed must belong to exactly this
  function candForm() {
    const g = id => document.getElementById(id);
    const mode = g("w-mode")?.value ?? T.mode ?? S.settings["watch.default_backfill"];
    const vEl = g("w-value"), qt = g("w-qt");
    return { user_id: T.cand?.id, mode, value: vEl ? Number(vEl.value) : null, quotes: qt ? qt.checked : (T.qt ?? true) };
  }
  async function updateEstimate() {
    if (!T.cand) return;
    const body = candForm(), key = JSON.stringify(body), seq = (T.estSeq = (T.estSeq || 0) + 1);
    T.estKey = key; T.est = null;          // the old quote no longer applies: hide it, block "确认添加"
    const el = document.getElementById("w-est"), btn = document.getElementById("w-add");
    if (el) el.textContent = "正在计算费用…";
    if (btn) btn.disabled = true;
    let est = null;
    try { est = await api("/api/watch/estimate", { method: "POST", body }); } catch { est = null; }
    if (T.estSeq !== seq) return;          // a newer request was sent since: only the last one counts
    T.est = est; T.estFor = key;
    const el2 = document.getElementById("w-est"), btn2 = document.getElementById("w-add");
    if (el2) el2.textContent = est ? estText(est) : "费用算不出来，请稍后再试";
    if (btn2) btn2.disabled = !est;
  }

  // ------------------------------------------------------------------ costs page
  async function renderCosts() {
    const box = document.getElementById("content");
    const [c, jb] = await Promise.all([api("/api/costs"), api("/api/jobs?limit=50")]); const st = S.status || {};
    box.innerHTML = `<div class="panels">
      <section class="panel"><h3>概况</h3><div class="row mono" style="gap:24px">
        <span>余额 <b>${money(st.balance)}</b></span><span>本月估算 ${money3(st.spent_month)}</span><span>今天 ${money3(st.spent_today)}</span><span>累计 ${money3(st.spent_total)}</span></div>
        <p class="help" style="margin:0">「实际」是两次余额快照之间的差，「估算」是同一时段本地按单价算的。两者对不上说明单价需要调整（在抓取任务页的「单价」里改）。X 的扣费偶尔会延迟几分钟入账。</p></section>
      <section class="panel" id="p-runs"><h3>运行记录</h3>
        <p class="help" style="margin:0">每次同步（自动或手动）更新了什么、更新了多少，花了多少钱。「估算花费」按本地单价算，「余额」是运行结束时 X 给的余额。</p>
        <div class="tablewrap"><table class="runs"><thead><tr><th>开始</th><th>任务</th><th>结果</th><th>更新内容</th><th class="num">估算花费</th><th class="num">余额</th></tr></thead><tbody>
          ${jb.runs.map(r => { const d = runDetail(r, jb.names); return `<tr><td class="mono">${full(r.started_at)}</td><td>${esc(jobName(r.job_key) || r.job_key)}</td>
            <td>${r.status === "ok" ? `<span class="pill ok">完成</span>` : r.status === "running" ? `<span class="pill dim">运行中</span>` : `<span class="pill bad">${r.status === "halted" ? "被闸门停止" : "出错"}</span>`}</td>
            <td class="wrap upd">${r.error ? `<div class="warn-text">${esc(r.error)}</div>` : ""}${d.length ? d.map(x => `<div>${esc(x)}</div>`).join("") : r.error ? "" : `<span class="muted">没有更新</span>`}</td>
            <td class="num">${money3(r.est_cost_usd)}</td><td class="num">${money(r.balance_after)}</td></tr>`; }).join("") || `<tr><td colspan="6" class="muted">还没有运行记录</td></tr>`}
        </tbody></table></div></section>
      <section class="panel"><h3>对账</h3><div class="tablewrap"><table><thead><tr><th>从</th><th>到</th><th class="num">实际</th><th class="num">估算</th><th class="num">调用</th></tr></thead><tbody>
        ${c.reconcile.map(r => `<tr class="${Math.abs(r.actual - r.estimate) >= 0.01 ? "mismatch" : ""}"><td class="mono">${full(r.from)}</td><td class="mono">${full(r.to)}</td><td class="num">${money3(r.actual)}</td><td class="num">${money3(r.estimate)}</td><td class="num">${r.calls}</td></tr>`).join("") || `<tr><td colspan="5" class="muted">还没有数据</td></tr>`}</tbody></table></div></section>
      <section class="panel"><h3>按接口</h3><div class="tablewrap"><table><thead><tr><th>接口</th><th class="num">调用</th><th class="num">返回条数</th><th class="num">估算</th></tr></thead><tbody>
        ${c.by_endpoint.map(r => `<tr><td class="mono">${esc(r.endpoint)}</td><td class="num">${r.calls}</td><td class="num">${r.items}</td><td class="num">${money3(r.est)}</td></tr>`).join("")}</tbody></table></div></section>
      <section class="panel"><h3>按天</h3><div class="tablewrap"><table><thead><tr><th>日期</th><th class="num">调用</th><th class="num">返回条数</th><th class="num">估算</th></tr></thead><tbody>
        ${c.daily.map(r => `<tr><td class="mono">${esc(r.day)}</td><td class="num">${r.calls}</td><td class="num">${r.items}</td><td class="num">${money3(r.est)}</td></tr>`).join("")}</tbody></table></div></section>
      ${c.unknown.length ? `<section class="panel"><h3>结果未知的请求</h3>
        <p class="help" style="margin:0">这些请求发出后没收到回复，X 可能扣了费也可能没扣，所以先按最坏情况计入累计花费。对照上面的余额对账确认后，在这里结清。</p>
        <div class="tablewrap"><table><thead><tr><th>时间</th><th>任务</th><th>接口</th><th class="num">暂计</th><th></th></tr></thead><tbody>
        ${c.unknown.map(r => `<tr><td class="mono">${full(r.called_at)}</td><td>${esc(r.job_key)}</td><td class="mono">${esc(r.endpoint)}</td><td class="num">${money3(r.est_cost_usd)}</td>
          <td><div class="row" style="flex-wrap:nowrap"><button class="tool" data-settle="${r.id}" data-billed="0">没扣费，清零</button><button class="tool" data-settle="${r.id}" data-billed="1">扣了，保留</button></div></td></tr>`).join("")}</tbody></table></div></section>` : ""}
      <section class="panel"><h3>最近的接口错误</h3><div class="tablewrap"><table><thead><tr><th>时间</th><th>任务</th><th>接口</th><th class="num">状态</th><th>信息</th></tr></thead><tbody>
        ${c.errors.map(r => `<tr><td class="mono">${full(r.called_at)}</td><td>${esc(r.job_key)}</td><td class="mono">${esc(r.endpoint)}</td><td class="num">${r.http_status}</td><td class="wrap mono" style="font-size:12px">${esc(r.error)}</td></tr>`).join("") || `<tr><td colspan="5" class="muted">没有错误</td></tr>`}</tbody></table></div>
        <p class="help" style="margin:0">更详细的运行日志在服务器的 data/logs/xb.log（只记录 ID、数量和金额，不含推文内容）。</p></section>
    </div>`;
  }

  // ------------------------------------------------------------------ change preview
  const fmtCost = v => v > 0.0005 ? `+$${v.toFixed(3)}` : v < -0.0005 ? `−$${(-v).toFixed(3)}` : "不花钱";
  // quiet: no dialog when nothing would be charged
  async function confirmChange(changes, title, quiet = false) {
    let r;
    try { r = await api("/api/preview", { method: "POST", body: { changes } }); }
    catch (err) { toast("无法预估：" + err.message); return false; }
    if (r.invalid?.length) { toast("有填错的项：" + r.invalid.join("、")); return false; }
    if (!r.items.length) { toast("没有改动"); return false; }
    if (quiet && !r.costs_money) return r;
    return new Promise(resolve => {
      const el = document.createElement("div");
      el.className = "modal"; el.setAttribute("role", "dialog"); el.setAttribute("aria-modal", "true");
      const costOf = i => [i.once_usd ? "一次性 " + fmtCost(i.once_usd) : "", i.daily_usd ? "每天 " + fmtCost(i.daily_usd) : "",
                           !i.once_usd && !i.daily_usd ? "不花钱" : "", i.disk_mb ? `硬盘 +${i.disk_mb} MB` : ""].filter(Boolean).join(" · ");
      el.innerHTML = `<div class="box"><h3>${esc(title)}：会有什么影响</h3><ul class="impact">${r.items.map(i => `<li><div class="head"><b>${esc(i.label)}</b>
          <span class="cost ${i.once_usd + i.daily_usd > 0.0005 ? "up" : i.once_usd + i.daily_usd < -0.0005 ? "down" : ""}">${costOf(i)}</span></div>
          ${i.detail ? `<div class="detail">${esc(i.detail)}</div>` : ""}</li>`).join("")}</ul>
        <div class="totals"><span>一次性 ${fmtCost(r.once_usd)}</span><span>每天 ${fmtCost(r.daily_usd)}</span><span>约每月 ${fmtCost(r.monthly_usd)}</span></div>
        <p class="muted" style="margin:0;font-size:12px">按本地记录的平均值和你设置的单价估算，实际以 X 扣费为准。</p>
        <div class="row" style="justify-content:flex-end"><button class="tool" data-m="0">取消</button><button class="tool primary" data-m="1">确认${r.costs_money ? "，接受这些花费" : ""}</button></div></div>`;
      const finish = ok => { el.parentNode && el.parentNode.removeChild(el); resolve(ok ? r : false); };
      el.addEventListener("click", e => { const b = e.target.closest("[data-m]"); if (b) finish(b.dataset.m === "1"); else if (e.target === el) finish(false); });
      el.addEventListener("keydown", e => { if (e.key === "Escape") finish(false); });
      document.body.append(el); el.querySelector('[data-m="1"]').focus();
    });
  }

  const countIds = text => new Set((text.match(/(?:status(?:es)?\/|^|\s)(\d{5,20})\b/g) || []).map(x => x.replace(/\D/g, ""))).size;
  function folderImportDialog(fid) {
    const f = S.folders.find(x => x.folder_id === fid); if (!f) return;
    const el = document.createElement("div");
    el.className = "modal"; el.setAttribute("role", "dialog"); el.setAttribute("aria-modal", "true");
    el.innerHTML = `<div class="box"><h3>导入链接到文件夹「${esc(f.name)}」</h3>
      <p class="help" style="margin:0">把推文链接粘贴到这里（一行一个，或用空格隔开）。
        本地已有的不花钱，只记为这个文件夹的成员；没有的按 ID 向 X 查询，下一步会先显示预计花费。媒体按这个文件夹的设置下载。</p>
      <textarea id="fi-text" rows="8" placeholder="https://x.com/xxx/status/123…" aria-label="推文链接" style="width:100%;border:1px solid var(--line);background:var(--bg);border-radius:8px;padding:8px 10px;resize:vertical;font:13px var(--f-mono)"></textarea>
      <div class="row"><span class="muted" id="fi-count" style="font-size:12px"></span><span style="flex:1"></span><button class="tool" data-fi="0">取消</button><button class="tool primary" data-fi="1">下一步：看预计花费</button></div></div>`;
    const close = () => el.parentNode && el.parentNode.removeChild(el);
    el.addEventListener("input", e => { if (e.target.id === "fi-text") { const n = countIds(e.target.value); el.querySelector("#fi-count").textContent = n ? `识别到 ${n} 条` : ""; } });
    el.addEventListener("keydown", e => { if (e.key === "Escape") close(); });
    el.addEventListener("click", async e => {
      if (e.target === el) return close();
      const b = e.target.closest("[data-fi]"); if (!b) return;
      if (b.dataset.fi === "0") return close();
      const text = el.querySelector("#fi-text").value;
      if (!countIds(text)) return toast("没有识别到推文链接或 ID");
      if (!(await confirmChange({ [`folder_import:${fid}`]: text }, `导入到「${f.name}」`))) return;
      b.disabled = true;
      try { const r = await api(`/api/folders/${encodeURIComponent(fid)}/import`, { method: "POST", body: { text } });
        toast(`开始导入 ${r.count} 条，完成后会自动下载媒体`); close(); await refreshStatus(); if (S.route.page === "tasks") renderTasks(); }
      catch (err) { toast("没有开始：" + err.message); b.disabled = false; }
    });
    document.body.append(el); el.querySelector("#fi-text").focus();
  }

  // ------------------------------------------------------------------ lightbox
  function openLb(i, k = 0) { S.lb = { i, k }; renderLb(); }
  function closeLb() { S.lb = null; document.getElementById("lbroot").innerHTML = "";
    if (S.tagsDirty) { S.tagsDirty = false; const sc = document.getElementById("scroll"), top = sc.scrollTop; renderContent(); sc.scrollTop = top; } }
  async function addTagFromInput() {
    const inp = document.getElementById("lb-tag"), name = (inp?.value || "").trim(); if (!name || !S.lb) return;
    const post = S.items[S.lb.i];
    try { const r = await api(`/api/tweets/${post.id}/tags`, { method: "POST", body: { name } });
      if (!(post.tags || []).some(g => g.id === r.id)) post.tags = [...(post.tags || []), { id: r.id, name }];
      S.tagsDirty = true; await refreshStatus(); renderLb(); document.getElementById("lb-tag")?.focus(); }
    catch (err) { toast(err.message); } }
  function renderLb() {
    const host = document.getElementById("lbroot");
    if (!S.lb) { host.innerHTML = ""; return; }
    const t = S.items[S.lb.i]; if (!t) return closeLb();
    const n = t.media.length, k = Math.min(S.lb.k, Math.max(0, n - 1)), m = t.media[k];
    const what = m && m.type === "photo" ? "图片" : "视频";
    const notDone = t.media.filter(canDl);
    const allBtn = notDone.length > 1 ? `<button class="tool" data-forceall>下载这条的全部 ${notDone.length} 个</button>` : "";
    const why = m && (m.skip === "policy" ? "按文件夹的设置没有下载" : m.status === "failed" ? "上次下载失败" : m.status === "pending" ? "还在等待下载"
      : m.status === "gone" ? "在 X 上已经删除，下载不到了" : m.status === "unsupported" ? "地址不在 X 的图片服务器上，没有下载" : "没有下载");
    const szNote = m?.bytes ? `（${m.bytes_min ? "至少" : "约"} ${mb(m.bytes)}）` : "";
    const dlBtn = m && canDl(m) ? `<button class="tool primary" data-forcedl="${esc(m.key)}">下载这个${what}${szNote}</button>` : "";
    const media = !m ? `<div class="textonly">${esc(t.text)}</div>`
      : big(m) ? `<div class="textonly" style="font-size:14px;display:grid;gap:14px;justify-items:center;text-align:center">${m.thumb ? `<img alt="" src="${esc(m.thumb)}" style="max-height:50vh;opacity:.6">` : ""}<span>这个视频${m.bytes ? (m.bytes_min ? "至少 " : "约 ") + mb(m.bytes) + "，" : ""}超过了大小上限，没有下载。</span><div class="row" style="justify-content:center">${dlBtn}${allBtn}</div><span class="muted" style="font-size:12px">上限在「抓取任务 → 其他设置」里改，调高后会自动补下。</span></div>`
      : queuedDl(m) ? `<div class="textonly" style="font-size:14px;display:grid;gap:14px;justify-items:center;text-align:center">${m.thumb ? `<img alt="" src="${esc(m.thumb)}" style="max-height:50vh;opacity:.6">` : ""}
          <span class="mchip big q" data-mk="${esc(m.key)}"><span class="mlabel">这个${what}已排队${szNote}，轮到时开始下载</span><span class="mbar" hidden><i></i></span></span>
          <span class="muted" style="font-size:12px">下载完成后这里会自动显示，不用刷新。</span></div>`
      : m.status !== "done" ? `<div class="textonly" style="font-size:14px;display:grid;gap:14px;justify-items:center;text-align:center">${m.thumb ? `<img alt="" src="${esc(m.thumb)}" style="max-height:50vh;opacity:.6">` : ""}<span>这个${what}${why}。</span>
          <div class="row" style="justify-content:center">${dlBtn}${allBtn}</div>
          <span class="muted" style="font-size:12px">从 X 的图片服务器下载，不花 API 钱；下载后一直保留。</span></div>`
      : m.type === "photo" ? `<img alt="${esc(m.alt || "")}" src="${esc(m.src)}">`
      : `<video src="${esc(m.src)}" controls autoplay playsinline ${m.type === "animated_gif" ? "loop muted" : ""} poster="${esc(m.thumb || "")}"></video>`;
    host.innerHTML = `<div class="lb" role="dialog" aria-modal="true" aria-label="推文详情">
      <div class="lb-media" data-lbbg>${media}
        ${n > 1 ? `<button class="lb-btn prev" data-lbk="-1" aria-label="上一张">‹</button><button class="lb-btn next" data-lbk="1" aria-label="下一张">›</button><span class="lb-count">${k + 1} / ${n}</span>` : ""}
        <button class="lb-btn post prev" data-lbi="-1" ${S.lb.i === 0 ? "disabled" : ""}>上一条</button><button class="lb-btn post next" data-lbi="1">下一条</button></div>
      <aside class="lb-side"><button class="lb-close" data-lbclose aria-label="关闭">✕</button>
        ${metaHtml(t)}<p class="ctext">${esc(t.text)}</p>${quoteHtml(t.quoted)}${tagsHtml(t, true)}
        <dl class="kv"><dt>发布</dt><dd>${full(t.created_at)}</dd><dt>推文 ID</dt><dd>${esc(t.id)}</dd>${m ? `<dt>尺寸</dt><dd>${m.w || "?"}×${m.h || "?"}${m.duration_ms ? " · " + dur(m.duration_ms) : ""}</dd><dt>文件</dt><dd>${esc(mstate(m).label)}</dd>` : ""}</dl>
        <div class="tagedit"><span class="muted" style="font-size:12px">本地标签</span>
          <div class="tags">${(t.tags || []).map(g => `<span class="tag local"># ${esc(g.name)} <button class="untag" data-untag="${g.id}" aria-label="去掉标签 ${esc(g.name)}">×</button></span>`).join("")}</div>
          <div class="row" style="gap:6px"><input id="lb-tag" list="lb-tags" placeholder="输入标签，回车添加" aria-label="添加标签" autocomplete="off">
          <datalist id="lb-tags">${(S.tags || []).filter(g => !(t.tags || []).some(x => x.id === g.id)).map(g => `<option value="${esc(g.name)}">`).join("")}</datalist>
          <button class="tool" id="lb-tag-add">添加</button></div></div>
        <div class="btnrow"><a class="tool" href="${esc(t.url)}" target="_blank" rel="noopener noreferrer">在 X 打开原推 ↗</a>${m?.src ? `<a class="tool" href="${esc(m.src)}" target="_blank" rel="noopener">打开原文件</a>` : ""}<button class="tool danger" data-del="${esc(t.id)}">本地删除</button></div>
      </aside></div>`;
  }
  async function lbStep(di) {
    let i = S.lb.i + di;
    if (i >= S.items.length && !S.done) { await loadMore(); }
    if (i < 0 || i >= S.items.length) return;
    S.lb = { i, k: 0 }; renderLb();
  }

  // ------------------------------------------------------------------ routing
  async function route() {
    const r = parseHash(); const prev = S.route; S.route = r; closeLb();
    renderSide();
    if (r.page === "user") {
      if (prev.page !== "user" || prev.id !== r.id) { S.user = null; S.userTab = "all"; S.refresh = { state: "idle" }; S.history = null; }
      try { S.user = await api(`/api/users/${encodeURIComponent(r.id)}`); } catch (e) { toast(e.message); }
    }
    document.getElementById("scroll").scrollTop = 0;
    if (isBrowse(r.page)) loadFirst(); else renderContent();
  }

  // ------------------------------------------------------------------ search suggestions
  let suggTimer;
  async function updateSugg() {
    const box = document.getElementById("sugg"); const q = S.q.trim();
    if (!S.showSugg || !q) { box.innerHTML = ""; return; }
    try { S.sugg = await api("/api/users?limit=8&q=" + encodeURIComponent(q)); } catch { S.sugg = []; }
    box.innerHTML = `<div class="suggest" role="listbox"><div class="hint">${q.startsWith("@") ? "按 @用户名 匹配" : "推主（昵称或用户名）· 回车搜推文正文"}</div>
      ${S.sugg.map((u, i) => `<button role="option" data-user="${esc(u.id)}" class="${i === S.hl ? "hl" : ""}"><img alt="" src="${esc(u.avatar || "")}" style="width:24px;height:24px;border-radius:50%;object-fit:cover;flex:none"><span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(u.name)} <small>@${esc(u.username)} · ${u.stored} 条</small></span></button>`).join("") || `<div class="hint">没有匹配的推主</div>`}</div>`;
  }

  // ------------------------------------------------------------------ events
  function bind() {
    addEventListener("hashchange", route);
    const q = document.getElementById("q");
    document.addEventListener("input", e => {
      if (e.target.id !== "m-text") return;
      const n = countIds(e.target.value);
      document.getElementById("m-count").textContent = n ? `识别到 ${n} 条` : "";
    });
    document.addEventListener("input", e => { if (e.target.id === "f-q") { F.q = e.target.value; renderFollowList(); } });
    document.addEventListener("keydown", e => { if (e.target.id === "lb-tag" && e.key === "Enter") { e.preventDefault(); e.stopPropagation(); addTagFromInput(); } }, true);
    q.addEventListener("input", () => { S.q = q.value; S.showSugg = true; S.hl = 0; clearTimeout(suggTimer); suggTimer = setTimeout(updateSugg, 150);
      if (!q.value && isBrowse(S.route.page)) loadFirst(); });
    q.addEventListener("keydown", e => {
      const opts = S.sugg || [];
      if (e.key === "ArrowDown") { S.hl = Math.min(S.hl + 1, opts.length - 1); updateSugg(); e.preventDefault(); }
      else if (e.key === "ArrowUp") { S.hl = Math.max(S.hl - 1, 0); updateSugg(); e.preventDefault(); }
      else if (e.key === "Enter") {
        if (S.q.startsWith("@") && opts[S.hl]) { location.hash = "user-" + opts[S.hl].id; S.q = q.value = ""; }
        else if (!isBrowse(S.route.page)) { location.hash = "all"; }
        else loadFirst();
        S.showSugg = false; updateSugg();
      } else if (e.key === "Escape") { S.showSugg = false; updateSugg(); }
    });
    document.addEventListener("click", async e => {
      const t = e.target;
      if (!t.closest(".search")) { if (S.showSugg) { S.showSugg = false; updateSugg(); } }
      const sb = t.closest(".suggest [data-user]"); if (sb) { location.hash = "user-" + sb.dataset.user; S.q = ""; document.getElementById("q").value = ""; S.showSugg = false; updateSugg(); return; }
      const who = t.closest(".who[data-user]"); if (who) { e.stopPropagation(); closeLb(); location.hash = "user-" + who.dataset.user; return; }
      const lay = t.closest("[data-layout]"); if (lay) { if (S.layout !== lay.dataset.layout) { S.layout = lay.dataset.layout; store.set("layout", S.layout); renderLayoutBtn(); if (isBrowse(S.route.page)) renderContent(); } return; }
      const den = t.closest("[data-density]"); if (den) { S.density = den.dataset.density; store.set("density", S.density); renderLayoutBtn(); relayoutIfNeeded(); markOverflow(); return; }
      if (t.closest("#newer")) return loadNewer();
      if (t.closest("#q-clear")) { S.q = ""; document.getElementById("q").value = ""; return loadFirst(); }
      if (t.closest("#date-clear")) { S.date = ""; return loadFirst(); }
      if (t.closest("[data-expand]")) { const p = t.closest(".cbody").querySelector(".ctext"); p.classList.remove("clamp"); t.remove(); return; }
      const uf = t.closest("[data-ufilter]"); if (uf) { S.usersFilter = uf.dataset.ufilter; store.set("usersFilter", S.usersFilter); return renderUsers(false); }
      const ut = t.closest("[data-utab]"); if (ut) { S.userTab = ut.dataset.utab; return loadFirst(); }
      const uh = t.closest("[data-uhide]"); if (uh) { S.userHide = { ...S.userHide, [uh.dataset.uhide]: !S.userHide[uh.dataset.uhide] }; store.set("userHide", S.userHide); return loadFirst(); }
      // lightbox
      if (t.closest("[data-lbclose]") || t.matches("[data-lbbg]")) return closeLb();
      const lk = t.closest("[data-lbk]"); if (lk) { const n = S.items[S.lb.i].media.length; S.lb.k = (S.lb.k + Number(lk.dataset.lbk) + n) % n; return renderLb(); }
      const li = t.closest("[data-lbi]"); if (li) return lbStep(Number(li.dataset.lbi));
      // download buttons: in the lightbox and on the cards (a card's button does not open it)
      const fd = t.closest("[data-forcedl], [data-forceall], [data-forcekeys]"); if (fd) { e.stopPropagation();
        const keys = fd.dataset.forcedl ? [fd.dataset.forcedl] : fd.dataset.forcekeys ? fd.dataset.forcekeys.split(" ")
          : S.items[S.lb.i].media.filter(canDl).map(x => x.key);
        const label = fd.textContent; fd.disabled = true; fd.textContent = "排队…";
        try { const r = await api("/api/media/download", { method: "POST", body: { keys } });
          toast(r.started ? `开始下载 ${r.queued} 个，完成后会自动显示` : `已排队 ${r.queued} 个，当前任务跑到下载媒体时会一起下`);
          markQueued(keys); refreshStatus(); kickMedia(); }
        catch (err) { toast(err.message); fd.disabled = false; fd.textContent = label; } return; }
      const del = t.closest("[data-del]"); if (del) {
        if (del.dataset.confirm !== "1") { del.dataset.confirm = "1"; del.textContent = "确认删除？再点一次"; return; }
        await api("/api/tweets/" + del.dataset.del, { method: "DELETE" }); toast("已从本地删除，以后同步也不会再存"); S.items.splice(S.lb.i, 1); closeLb(); renderContent(); return; }
      const card = t.closest("[data-i]"); if (card && !t.closest("a")) { const img = t.closest("[data-k]"); return openLb(Number(card.dataset.i), img ? Number(img.dataset.k) : 0); }
      const mg = t.closest(".mgrid"); if (mg) { const img = t.closest("img"); return openLb(Number(mg.dataset.i), img ? Number(img.dataset.k) : 0); }
      // user refresh
      if (t.closest("#rf")) { S.refresh = { state: "busy" }; renderContent();
        try { const r = await api(`/api/users/${S.user.id}/refresh`, { method: "POST" }); S.refresh = { state: r.result === "needs_confirm" ? "confirm" : "done", result: r }; }
        catch (err) { S.refresh = { state: "idle" }; toast("刷新失败：" + err.message); }
        S.user = await api(`/api/users/${S.user.id}`); refreshStatus(); return renderContent(); }
      if (t.closest("#rf-confirm")) { const r = await api(`/api/users/${S.user.id}/confirm`, { method: "POST" }); S.refresh = { state: "done", result: r }; S.user = await api(`/api/users/${S.user.id}`); return renderContent(); }
      if (t.closest("#rf-cancel")) { S.refresh = { state: "idle" }; toast("保留了旧资料"); return renderContent(); }
      if (t.closest("#rf-undo")) { await api(`/api/users/${S.user.id}/restore`, { method: "POST", body: { history_id: S.refresh.result.undo_id } });
        S.refresh = { state: "idle" }; toast("已撤销，恢复到刷新前的资料"); S.user = await api(`/api/users/${S.user.id}`); return renderContent(); }
      if (t.closest("#rf-history")) { S.history = S.history ? null : await api(`/api/users/${S.user.id}/history`); return renderContent(); }
      if (t.closest("#hist-close")) { S.history = null; return renderContent(); }
      if (t.closest("#user-delete")) { const b = t.closest("#user-delete");
        if (b.dataset.confirm !== "1") { b.dataset.confirm = "1";
          b.textContent = `确认删除？本地 ${S.user.stored} 条推文、媒体、资料历史和抓取任务都会删掉，再点一次`; return; }
        try { const r = await api(`/api/users/${encodeURIComponent(S.user.id)}`, { method: "DELETE" });
          toast(`已删除 @${S.user.username} 和 ${r.posts} 条推文；这些推文以后同步也不会再存`);
          S.usersList = null; await refreshStatus(); location.hash = "users"; }
        catch (err) { toast("没删除：" + err.message); b.dataset.confirm = ""; b.textContent = "本地删除这个推主"; }
        return; }
      const rs = t.closest("[data-restore]"); if (rs) { await api(`/api/users/${S.user.id}/restore`, { method: "POST", body: { history_id: Number(rs.dataset.restore) } });
        toast("已恢复"); S.user = await api(`/api/users/${S.user.id}`); S.history = await api(`/api/users/${S.user.id}/history`); return renderContent(); }
      const st_ = t.closest("[data-settle]"); if (st_) {
        try { await api(`/api/costs/unknown/${st_.dataset.settle}`, { method: "POST", body: { billed: st_.dataset.billed === "1" } });
          toast("已结清"); await refreshStatus(); return renderCosts(); } catch (err) { toast(err.message); } return; }
      // tasks
      const go = t.closest("[data-goto]"); if (go) { S.gotoPanel = go.dataset.goto; }
      const jp = t.closest("[data-jump]"); if (jp) { const el = document.getElementById("p-" + jp.dataset.jump); if (el) {
        el.scrollIntoView({ behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth", block: "start" });
        const pan = el.closest(".panel") || el; pan.classList.remove("flash"); void pan.offsetWidth; pan.classList.add("flash"); } return; }
      if (t.closest("#side-edit, [data-side-edit]")) return sideEditor();
      if (t.closest("#imp-up")) return uploadArchive();
      const isc = t.closest("[data-impscan]"); if (isc) return scanArchive(isc.dataset.impscan);
      const idl = t.closest("[data-impdel]"); if (idl) { await api("/api/import/files/" + encodeURIComponent(idl.dataset.impdel), { method: "DELETE" });
        if (IMP.file === idl.dataset.impdel) IMP.scan = null; toast("已删除压缩包"); return refreshImport(); }
      if (t.closest("#imp-cancel")) { IMP.scan = null; return refreshImport(); }
      if (t.closest("#imp-run")) { const v = id => document.getElementById(id)?.checked;
        const body = { file: IMP.file, likes: v("imp-likes"), mine: v("imp-mine"), fill: v("imp-fill"), media: v("imp-media") };
        if (!body.likes && !body.mine) return toast("没有勾选要导入的内容");
        if (body.fill && !(await confirmChange({ "action:likes-fill": true }, "补全喜欢"))) return;
        try { await api("/api/import/run", { method: "POST", body }); toast("开始导入；完成后可以在这里删掉压缩包"); IMP.scan = null; await refreshStatus(); renderTasks(); }
        catch (err) { toast(err.message); } return; }
      if (t.closest("#likes-fill")) { if (!(await confirmChange({ "action:likes-fill": true }, "补全喜欢"))) return;
        try { await api("/api/jobs/likes-fill", { method: "POST", body: {} }); toast("已开始补全"); await refreshStatus(); } catch (err) { toast(err.message); } return; }
      const hb = t.closest("[data-held]"); if (hb) {
        const { held: action, fid, posts } = hb.dataset;
        if (action === "fetch" && !(await confirmChange({ [`folder_held:${fid}`]: true }, "抓取待确认的推文"))) return;
        if (action === "decline" && hb.dataset.confirm !== "1") { hb.dataset.confirm = "1"; hb.textContent = "确认不抓？再点一次"; return; }
        try { await api(`/api/folders/${encodeURIComponent(fid)}/held`, { method: "POST", body: { action, posts: Number(posts) } });
          toast(action === "fetch" ? "已开始抓取" : "好的，这些不会再抓；把文件夹改成「跳过」再改回来可以重新选择"); }
        catch (err) { toast(err.message); }
        await refreshStatus(); return renderTasks(); }
      const run = t.closest("[data-run]"); if (run) {
        const job = run.dataset.run;
        // the daily run carries the plan the user accepted; if it changed meanwhile, show the new one
        for (let i = 0; i < 2; i++) {
          let ok = true;
          if (job !== "media" && !(ok = await confirmChange({ ["action:" + job]: true }, jobName(job)))) return;
          try {
            await api("/api/jobs/" + job, { method: "POST", body: ok.plan ? { parts: ok.plan.daily } : {} });
            toast("已开始：" + jobName(job)); await refreshStatus(); renderTasks(); return;
          } catch (err) {
            if (!String(err.message).startsWith("plan_changed") || i) { toast(err.message.replace(/^plan_changed: /, "")); return; }
            toast("要同步的内容变了，请看一下新的预估");
          }
        }
        return; }
      const save = t.closest("[data-save]"); if (save) {
        const panel = save.closest("details, .panel"), body = {};
        panel.querySelectorAll("[data-key]:not([type=password])").forEach(el => { body[el.dataset.key] = el.type === "checkbox" ? el.checked : el.type === "number" ? Number(el.value) : el.value; });
        if (!(await confirmChange(body, "保存设置"))) return;
        try { await api("/api/settings", { method: "PUT", body }); toast("已保存"); refreshStatus(); S.route.page === "setup" ? renderSetup() : renderTasks(); } catch (err) { toast("没有保存：" + err.message); } return; }
      if (t.closest("#resume")) { await api("/api/resume", { method: "POST" }); toast("已恢复抓取"); await refreshStatus(); return renderTasks(); }
      if (t.closest("#w-find")) { const v = document.getElementById("w-target").value.trim(); if (!v) return;
        t.closest("#w-find").disabled = true;
        try { T.cand = await api("/api/watch/resolve", { method: "POST", body: { target: v } }); T.mode = T.value = T.rt = T.rp = T.qt = undefined; T.est = null; await renderTasks(); updateEstimate(); }
        catch (err) { toast("没找到：" + err.message); t.closest("#w-find") && (t.closest("#w-find").disabled = false); } return; }
      if (t.closest("#m-save")) {
        const ta = document.getElementById("m-text"), btn = t.closest("#m-save");
        if (!ta.value.trim()) return;
        const text = ta.value;
        if (!(await confirmChange({ "action:manual": text }, "保存推文", true))) return;
        btn.disabled = true; btn.textContent = "保存中…";
        try {
          const r = await api("/api/manual", { method: "POST", body: { text } });
          const parts = [];
          const rec = r.recovered || [];
          if (r.fetched.length) parts.push(`新保存 ${r.fetched.length} 条`);
          if (rec.length) parts.push(`${rec.length} 条用上次已付费的结果补存`);
          const old = r.already.length - rec.length;
          if (old) parts.push(`${old} 条本地已有（已加入单独保存）`);
          if (r.unavailable.length) parts.push(`${r.unavailable.length} 条拿不到（可能已删除或锁推）`);
          toast(parts.join("，") + (r.fetched.length || rec.length ? "；图片正在下载" : ""));
          ta.value = ""; await refreshStatus(); loadFirst();
        } catch (err) { toast("没保存：" + err.message); btn.disabled = false; btn.textContent = "保存"; }
        return; }
      if (t.closest("#xa-start")) {
        try { const r = await api("/api/xauth/start", { method: "POST" });
          const step = document.getElementById("xa-step"); step.hidden = false; document.getElementById("xa-link").href = r.url; }
        catch (err) { toast(err.message); } return; }
      if (t.closest("#xa-finish")) {
        try { const r = await api("/api/xauth/finish", { method: "POST", body: { url: document.getElementById("xa-url").value } });
          toast(`已授权 @${r.username || ""}` + (r.folders != null ? `，读到 ${r.folders} 个书签文件夹` : r.folders_error ? `；读取文件夹失败：${r.folders_error}` : ""));
          await refreshStatus(); renderSetup(true); }
        catch (err) { toast("授权没完成：" + err.message); } return; }
      if (t.closest("#su-save")) {
        const body = {}; document.querySelectorAll("#content input[type=password][data-key]").forEach(i => { if (i.value.trim()) body[i.dataset.key] = i.value.trim(); });
        if (!Object.keys(body).length) { toast("没有填写新的值"); return; }
        try { const r = await api("/api/setup/keys", { method: "PUT", body });
          const errs = r.warnings.filter(w => w.level === "error");
          toast(errs.length ? "已保存，但有问题：" + errs[0].msg : `已保存 ${r.changed.length} 项`); await refreshStatus(); renderSetup(true); }
        catch (err) { toast("没保存：" + err.message); } return; }
      if (t.closest("#su-run")) return runSetupCheck();
      if (t.closest("#su-folders")) {
        const b = t.closest("#su-folders"); b.disabled = true; b.textContent = "读取中…";
        try { const r = await api("/api/folders/refresh", { method: "POST" });
          toast(r.folders ? `读到 ${r.folders} 个文件夹，默认都「跳过」，去「抓取任务」选择` : "你的账号没有书签文件夹，可以改用「同步全部书签」"); await refreshStatus(); runSetupCheck(); }
        catch (err) { toast("读取失败：" + err.message); } finally { b.disabled = false; b.textContent = "读取文件夹列表"; } return; }
      const cp = t.closest("[data-copy]"); if (cp) {
        try { await navigator.clipboard.writeText(cp.dataset.copy); toast("已复制"); } catch { toast("复制失败，请手动选中复制"); } return; }
      // local tags
      if (t.closest("#lb-tag-add")) return addTagFromInput();
      const ut_ = t.closest("[data-untag]"); if (ut_) {
        const post = S.items[S.lb.i], id = Number(ut_.dataset.untag);
        await api(`/api/tweets/${post.id}/tags/${id}`, { method: "DELETE" });
        post.tags = (post.tags || []).filter(g => g.id !== id); S.tagsDirty = true; await refreshStatus(); return renderLb(); }
      if (t.closest("#tag-rename")) {
        const g = (S.tags || []).find(x => String(x.id) === S.route.id); if (!g) return;
        const h = t.closest(".bar").querySelector("h2");
        h.innerHTML = `<input id="tag-newname" value="${esc(g.name)}" aria-label="新标签名" style="font:inherit;border:1px solid var(--line);background:var(--bg);border-radius:6px;padding:2px 6px;width:12em"> <button class="tool" id="tag-rename-ok">保存</button>`;
        document.getElementById("tag-newname").focus(); return; }
      if (t.closest("#tag-rename-ok")) {
        try { await api(`/api/tags/${S.route.id}`, { method: "PATCH", body: { name: document.getElementById("tag-newname").value } }); toast("已改名"); }
        catch (err) { toast(err.message); }
        await refreshStatus(); return loadFirst(); }
      if (t.closest("#tag-delete")) { const b = t.closest("#tag-delete");
        if (b.dataset.confirm !== "1") { b.dataset.confirm = "1"; b.textContent = "确认删除？推文本身不受影响"; return; }
        await api(`/api/tags/${S.route.id}`, { method: "DELETE" }); toast("标签已删除"); await refreshStatus(); location.hash = "all"; return; }
      // following page
      if (t.closest("#f-sync")) {
        if (!(await confirmChange({ "action:following": true }, "同步关注列表"))) return;
        try { await api("/api/jobs/following", { method: "POST", body: {} }); toast("开始同步关注列表"); await refreshStatus(); renderFollow(); } catch (err) { toast(err.message); } return; }
      if (t.closest("#f-all") || t.closest("#f-none")) { const on = !!t.closest("#f-all");
        visibleFollow().forEach(u => { F.pick[u.id] = on; }); return renderFollowList(); }
      if (t.closest("#f-save")) {
        const add = F.users.filter(u => F.pick[u.id] && !u.watched).map(u => u.id);
        const remove = F.users.filter(u => !F.pick[u.id] && u.watched).map(u => u.id);
        if (!add.length && !remove.length) return toast("没有改动");
        const d = S.settings || await api("/api/settings"); S.settings = d;
        const changes = {};
        add.forEach(id => { changes[`watch_add:${id}`] = { mode: d["watch.default_backfill"], value: d["watch.default_value"] }; });
        remove.forEach(id => { changes[`watch:${id}:enabled`] = false; });
        if (!(await confirmChange(changes, `开始抓取 ${add.length} 人、停止 ${remove.length} 人`))) return;
        const r = await api("/api/following/apply", { method: "POST", body: { add, remove } });
        toast(`已开始抓取 ${r.added} 人，停止 ${r.removed} 人；下次同步时生效`); await refreshStatus(); return renderFollow(); }
      if (t.closest("#w-cancel")) { T.cand = null; return renderTasks(); }
      if (t.closest("#w-add")) {
        if (!T.est || T.estFor !== JSON.stringify(candForm())) { toast("费用还在计算，稍等一下"); return updateEstimate(); }
        const mode = document.getElementById("w-mode").value, vEl = document.getElementById("w-value");
        await api("/api/watch", { method: "POST", body: { user_id: T.cand.id, mode, value: vEl ? Number(vEl.value) : null,
          retweets: document.getElementById("w-rt").checked, replies: document.getElementById("w-rp").checked, quotes: document.getElementById("w-qt").checked } });
        toast(`已添加 @${T.cand.username}，下次同步时开始抓取`); T.cand = null; return renderTasks(); }
      const fim = t.closest("[data-fimport]"); if (fim) return folderImportDialog(fim.dataset.fimport);
      if (t.closest("#wb-apply")) {
        const uids = Object.keys(W.pick).filter(k => W.pick[k]);
        if (!uids.length) return toast("先在左边勾选要改的推主");
        const mode = document.getElementById("wb-mode").value, vEl = document.getElementById("wb-value");
        const value = ["count", "months"].includes(mode) ? Number(vEl.value) : null;
        if (["count", "months"].includes(mode) && !(value >= 1)) return toast("请填条数或月数");
        const changes = Object.fromEntries(uids.map(u => [`watch_mode:${u}`, { mode, value }]));
        if (!(await confirmChange(changes, `修改 ${uids.length} 个推主的回溯`))) return;
        let ok = 0;
        for (const u of uids) { try { await api("/api/watch/" + u, { method: "PATCH", body: { backfill_mode: mode, backfill_value: value } }); ok++; } catch (err) { toast(err.message); } }
        W.pick = {}; toast(`已修改 ${ok} 个，下次同步（或点「立即抓」）时继续回溯`); return renderTasks(); }
      const wrow = t.closest("tr[data-w]");
      if (wrow && t.closest("[data-wdel]")) { const b = t.closest("[data-wdel]"); if (b.dataset.confirm !== "1") { b.dataset.confirm = "1"; b.textContent = "确认移除"; return; }
        await api("/api/watch/" + wrow.dataset.w, { method: "DELETE" }); toast("已移除（已存的推文保留）"); return renderTasks(); }
      if (wrow && t.closest("[data-wrun]")) { if (!(await confirmChange({ ["action:user:" + wrow.dataset.w]: true }, "立即抓取"))) return; try { await api("/api/jobs/user", { method: "POST", body: { user_id: wrow.dataset.w } }); toast("开始抓取"); await refreshStatus(); renderTasks(); } catch (err) { toast(err.message); } return; }
    });
    // remember the account list folded or open only when the user clicks it (rendering it open fires "toggle" too)
    document.addEventListener("click", e => { const sm = e.target.closest?.("details.wlist > summary"); if (sm) store.set("watchOpen", !sm.parentElement.open); }, true);
    document.addEventListener("change", async e => {
      if (e.target.matches('[data-key="bookmarks.enabled"]')) { const u = document.querySelector("[data-unfiled]"); if (u) u.style.display = e.target.checked ? "" : "none"; }
      const t = e.target;
      if (t.id === "date") { S.date = t.value; return loadFirst(); }
      if (t.id === "w-mode") { T.mode = t.value; const v = document.getElementById("w-value"); if (v) T.value = Number(v.value); saveCandOpts(); await renderTasks(); return updateEstimate(); }
      if (t.id === "w-value") { T.value = Number(t.value); return updateEstimate(); }
      if (t.id === "w-qt") { saveCandOpts(); return updateEstimate(); }
      if (["w-rt", "w-rp"].includes(t.id)) return saveCandOpts();
      if (t.id === "m-text") return;
      if (t.id === "wb-mode") { W.mode = t.value; const v = document.getElementById("wb-value"); if (v) v.hidden = !["count", "months"].includes(t.value); return; }
      if (t.id === "wb-value") { W.value = Number(t.value); return; }
      if (t.id === "wb-all") { document.querySelectorAll("tr[data-w]").forEach(r => { W.pick[r.dataset.w] = t.checked; const c = r.querySelector("[data-wpick]"); if (c) c.checked = t.checked; }); return; }
      if (t.matches("[data-wpick]")) { W.pick[t.closest("tr").dataset.w] = t.checked; return; }
      if (t.dataset.fpick) { F.pick[t.dataset.fpick] = t.checked; return updateFollowFooter(); }
      if (t.dataset.wflag) {
        const uid = t.closest("tr").dataset.w, val = t.checked;
        t.checked = !val;                                   // only apply after confirming
        if (!(await confirmChange({ [`watch:${uid}:${t.dataset.wflag}`]: val }, "修改抓取设置"))) return;
        await api("/api/watch/" + uid, { method: "PATCH", body: { [t.dataset.wflag]: val } }); t.checked = val; return toast("已更新"); }
      if (t.dataset.fpol) {
        const fid = t.dataset.fpol, val = t.value, old = S.folders.find(f => f.folder_id === fid)?.media_policy;
        t.value = old;
        if (!(await confirmChange({ [`folder:${fid}`]: val }, "修改文件夹下载方式"))) return;
        await api("/api/folders/" + fid, { method: "PUT", body: { media_policy: val } }); t.value = val; toast("已更新"); return refreshStatus(); }
    });
    const saveCandOpts = () => { const g = id => document.getElementById(id); if (g("w-rt")) { T.rt = g("w-rt").checked; T.rp = g("w-rp").checked; T.qt = g("w-qt").checked; } };
    document.addEventListener("keydown", e => {
      if (S.lb && !/^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName)) {
        const t = S.items[S.lb.i], n = t ? t.media.length : 0;
        if (e.key === "Escape") closeLb();
        else if (e.key === "ArrowRight") { if (S.lb.k < n - 1) { S.lb.k++; renderLb(); } else lbStep(1); }
        else if (e.key === "ArrowLeft") { if (S.lb.k > 0) { S.lb.k--; renderLb(); } else lbStep(-1); }
        return;
      }
      if (e.key === "Enter" && e.target.matches(".card[data-i]")) e.target.click();
      if (e.key === "/" && document.activeElement.tagName !== "INPUT") { e.preventDefault(); document.getElementById("q").focus(); }
    });
    // touch swipe in the lightbox
    let sx = null;
    document.addEventListener("touchstart", e => { if (S.lb && e.target.closest(".lb-media")) sx = e.touches[0].clientX; }, { passive: true });
    document.addEventListener("touchend", e => { if (sx == null || !S.lb) return; const dx = e.changedTouches[0].clientX - sx; sx = null;
      if (Math.abs(dx) < 50) return; const n = S.items[S.lb.i].media.length;
      if (dx < 0) { if (S.lb.k < n - 1) { S.lb.k++; renderLb(); } else lbStep(1); } else { if (S.lb.k > 0) { S.lb.k--; renderLb(); } else lbStep(-1); } }, { passive: true });
  }

  // ------------------------------------------------------------------ boot
  let pollTimer, fastTimer;
  async function boot() {
    try { const a = await (await fetch("/api/auth")).json(); if (!a.logged_in) return showLogin(); } catch { return showLogin(); }
    shell();
    if (!boot.bound) { bind(); boot.bound = true; }
    await refreshStatus();
    route();
    clearInterval(pollTimer);
    pollTimer = setInterval(() => { if (!document.hidden) refreshStatus(); }, S.status?.running ? 3000 : 15000);
    clearInterval(fastTimer);
    fastTimer = setInterval(() => { if (S.status?.running && !document.hidden) refreshStatus(); }, 3000);
  }
  boot();
})();
