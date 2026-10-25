/* Claude Inbox — mini app.
   Plain JS, no build step. Screens are rendered from server state with
   innerHTML and wired with event delegation; the live parts (timers, the
   terminal, session state) refresh by polling, paused while hidden. */
(() => {
  "use strict";

  const tg = window.Telegram && window.Telegram.WebApp;
  const inTelegram = !!(tg && tg.initData);
  const $app = document.getElementById("app");
  const FA = new Intl.NumberFormat("fa-IR");
  const params = new URLSearchParams(location.search);

  /* ------------------------------------------------------------ helpers */
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const fa = (n) => FA.format(Number(n) || 0);
  const faDigits = (str) => String(str).replace(/\d/g, (d) => "۰۱۲۳۴۵۶۷۸۹"[d]);
  const icon = (name, cls = "") => `<svg class="i ${cls}" aria-hidden="true"><use href="#i-${name}"/></svg>`;
  const clip = (s, n) => { s = String(s || "").trim(); return s.length > n ? s.slice(0, n - 1).trimEnd() + "…" : s; };
  const oneLine = (s, n) => clip(String(s || "").replace(/\s+/g, " "), n);
  const rich = (s) => esc(s)
    .replace(/`([^`\n]{1,200})`/g, '<code class="ltr">$1</code>')
    .replace(/\*\*([^*\n]{1,200})\*\*/g, "<b>$1</b>");
  const ts = (iso) => (iso ? new Date(iso).getTime() : 0);

  function ago(ms) {
    if (!ms) return "";
    const s = Math.max(0, (Date.now() - ms) / 1000);
    if (s < 45) return "همین الان";
    if (s < 3600) return `${fa(Math.round(s / 60))} دقیقه پیش`;
    if (s < 86400) return `${fa(Math.round(s / 3600))} ساعت پیش`;
    if (s < 86400 * 30) return `${fa(Math.round(s / 86400))} روز پیش`;
    return new Date(ms).toLocaleDateString("fa-IR");
  }
  function clock(sec) {
    sec = Math.max(0, Math.floor(sec));
    const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
    const p = (x) => String(x).padStart(2, "0");
    return faDigits(h ? `${h}:${p(m)}:${p(s)}` : `${p(m)}:${p(s)}`);
  }
  function hhmm(ms) {
    return new Date(ms).toLocaleTimeString("fa-IR", { hour: "2-digit", minute: "2-digit" });
  }
  function modelLabel(m) {
    m = String(m || "").toLowerCase();
    for (const name of ["opus", "sonnet", "haiku", "fable"]) {
      if (m.includes(name)) {
        const v = m.split(name)[1].replace(/^-/, "").replace(/-/g, ".").replace(/\[.*$/, "");
        return `${name[0].toUpperCase()}${name.slice(1)} ${v}`.trim();
      }
    }
    return m || "—";
  }
  function tokens(n) {
    n = Number(n) || 0;
    return n >= 1000 ? `${fa(Math.round(n / 1000))}k` : fa(n);
  }
  const haptic = {
    tap() { try { tg.HapticFeedback.impactOccurred("light"); } catch (e) {} },
    pick() { try { tg.HapticFeedback.selectionChanged(); } catch (e) {} },
    ok() { try { tg.HapticFeedback.notificationOccurred("success"); } catch (e) {} },
    bad() { try { tg.HapticFeedback.notificationOccurred("error"); } catch (e) {} },
  };

  const STATUS = {
    busy: { word: "در حال کار", cls: "busy" },
    asking: { word: "منتظر جواب تو", cls: "asking" },
    idle: { word: "بیکار", cls: "idle" },
    closed: { word: "بسته", cls: "closed" },
  };
  const statusOf = (s) => STATUS[s.status] || (s.live ? { word: "باز", cls: "idle" } : STATUS.closed);
  const TOOL_ICON = { Bash: "terminal", Edit: "pen", MultiEdit: "pen", Write: "file-plus", NotebookEdit: "pen", Read: "book", Grep: "search", Glob: "search", WebFetch: "globe", WebSearch: "globe", Agent: "spark", Task: "spark", Skill: "spark", AskUserQuestion: "help", TodoWrite: "check", TaskCreate: "check", TaskUpdate: "check", ToolSearch: "wrench" };
  const toolIcon = (name) => TOOL_ICON[name] || (String(name).startsWith("mcp__") ? "plug" : "wrench");
  const DELIVERY = { channel: "از کانال رسید — کادر ورودی دست نخورد", tmux: "در ترمینالش تایپ شد", headless: "در پس‌زمینه اجرا شد؛ نتیجه در تلگرام می‌آید" };

  /* ------------------------------------------------------------- toast */
  let toastTimer;
  function toast(text, bad = false) {
    document.querySelectorAll(".toast").forEach((t) => t.remove());
    const el = document.createElement("div");
    el.className = "toast" + (bad ? " bad" : "");
    el.innerHTML = `${icon(bad ? "x" : "check", "sm")}<span>${esc(text)}</span>`;
    document.body.appendChild(el);
    bad ? haptic.bad() : haptic.ok();
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { el.classList.add("out"); setTimeout(() => el.remove(), 260); }, 2600);
  }

  function confirmBox(text) {
    return new Promise((resolve) => {
      if (tg && tg.showConfirm && tg.isVersionAtLeast && tg.isVersionAtLeast("6.2")) {
        try { tg.showConfirm(text, (ok) => resolve(!!ok)); return; } catch (e) {}
      }
      resolve(window.confirm(text));
    });
  }

  /* --------------------------------------------------------------- api */
  let token = null;
  try { token = sessionStorage.getItem("inbox-token"); } catch (e) {}

  async function login() {
    const r = await fetch("api/login", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ init_data: (tg && tg.initData) || "" }),
    });
    if (!r.ok) throw new Error("forbidden");
    const data = await r.json();
    token = data.token;
    try { sessionStorage.setItem("inbox-token", token); } catch (e) {}
    return data;
  }

  async function api(path, body) {
    const go = () => fetch(path.replace(/^\//, ""), {
      method: body ? "POST" : "GET",
      headers: Object.assign({ Authorization: `Bearer ${token}` }, body ? { "Content-Type": "application/json" } : {}),
      body: body ? JSON.stringify(body) : undefined,
      cache: "no-store",
    });
    let r = await go();
    if (r.status === 401) { await login(); r = await go(); }
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw Object.assign(new Error(data.error || `HTTP ${r.status}`), { status: r.status });
    return data;
  }
  const mediaUrl = (item, name) => `media?m=${encodeURIComponent(item.id)}&f=${encodeURIComponent(name)}&t=${encodeURIComponent(token)}`;

  /* ------------------------------------------------------------- state */
  const S = {
    overview: null,
    session: {},          // id -> detail
    tab: "sessions",
    filter: "open",       // open | all
    queueProject: null,
    stack: [],            // [{kind:'tabs'} , {kind:'session', id, view}]
    sheet: null,
    termSize: 9,
  };
  try { S.termSize = Number(localStorage.getItem("inbox-term-size")) || 9; } catch (e) {}

  /* --------------------------------------------------- telegram chrome */
  function setupTelegram() {
    if (!tg) return;
    document.documentElement.classList.add("tg");
    try { tg.ready(); } catch (e) {}
    try { tg.expand(); } catch (e) {}
    const at = (v) => tg.isVersionAtLeast && tg.isVersionAtLeast(v);
    try { if (at("7.7")) tg.disableVerticalSwipes(); } catch (e) {}
    try { if (at("6.1")) { tg.setHeaderColor("secondary_bg_color"); tg.setBackgroundColor("secondary_bg_color"); } } catch (e) {}
    try { if (at("7.10")) tg.setBottomBarColor("secondary_bg_color"); } catch (e) {}
    try { tg.BackButton.onClick(back); } catch (e) {}
    const scheme = () => document.documentElement.classList.toggle("tg-dark", tg.colorScheme === "dark");
    scheme();
    try { tg.onEvent("themeChanged", () => { scheme(); lastRenderKey = ""; render(); }); } catch (e) {}
  }
  function syncBack() {
    if (!tg || !tg.BackButton) return;
    try { (S.stack.length > 1 || S.sheet) ? tg.BackButton.show() : tg.BackButton.hide(); } catch (e) {}
  }

  /* ------------------------------------------------------------ router */
  const current = () => S.stack[S.stack.length - 1];

  function push(entry) {
    haptic.tap();
    S.stack.push(entry);
    render("enter");
  }
  function back() {
    if (S.sheet) { closeSheet(); return; }
    if (S.stack.length > 1) {
      const leaving = $app.querySelector(".screen");
      S.stack.pop();
      if (leaving) {
        leaving.classList.add("leave");
        setTimeout(() => render(), 160);
      } else render();
    }
  }

  let lastRenderKey = "";
  function render(anim) {
    const top = current();
    syncBack();
    let html;
    if (top.kind === "session") html = sessionScreen(top);
    else html = tabsScreen();
    const key = html;
    if (!anim && key === lastRenderKey) return;
    lastRenderKey = key;

    const old = $app.querySelector(".screen");
    const keep = old && old.dataset.key === screenKey(top);
    if (keep && !anim) {
      patchScreen(old, html);
    } else {
      $app.innerHTML = html;
      const scr = $app.querySelector(".screen");
      if (anim === "enter" && scr) scr.classList.add("enter");
      afterMount();
    }
    tickTimers();
  }
  const screenKey = (top) => (top.kind === "session" ? `s:${top.id}` : `t:${S.tab}`);

  /* Replace only the regions that change, so the composer, scroll position
     and the terminal keep their state across refreshes. */
  function patchScreen(old, html) {
    const tmp = document.createElement("div");
    tmp.innerHTML = html;
    const fresh = tmp.firstElementChild;
    for (const region of fresh.querySelectorAll("[data-region]")) {
      const name = region.dataset.region;
      const target = old.querySelector(`[data-region="${name}"]`);
      if (target && target.innerHTML !== region.innerHTML) {
        // these keep live state of their own (typed text, terminal output)
        if (name === "terminal" || name === "composer" || name === "view-terminal") continue;
        target.innerHTML = region.innerHTML;
        for (const attr of ["class", "style"]) {
          if (region.getAttribute(attr) !== target.getAttribute(attr)) {
            region.hasAttribute(attr) ? target.setAttribute(attr, region.getAttribute(attr)) : target.removeAttribute(attr);
          }
        }
      }
    }
    const quick = fresh.querySelector("[data-region=quick]");
    const oldQuick = old.querySelector("[data-region=quick]");
    if (quick && oldQuick && (quick.innerHTML !== oldQuick.innerHTML || quick.className !== oldQuick.className)) {
      oldQuick.innerHTML = quick.innerHTML;
      oldQuick.className = quick.className;
    }
  }

  function afterMount() {
    const ta = $app.querySelector(".composer textarea");
    if (ta) {
      const grow = () => { ta.style.height = "auto"; ta.style.height = Math.min(ta.scrollHeight, 140) + "px"; updateSend(); };
      ta.addEventListener("input", grow);
      grow();
    }
    const top = current();
    if (top.kind === "session" && top.view === "terminal") loadTerminal(true);
    if (top.kind === "session" && top.view === "diff") loadDiff();
  }
  function updateSend() {
    const ta = $app.querySelector(".composer textarea");
    const btn = $app.querySelector(".composer .send");
    if (ta && btn) btn.disabled = !ta.value.trim();
  }

  /* -------------------------------------------------------- tab screens */
  function tabsScreen() {
    const o = S.overview;
    let body;
    if (!o) body = `<div class="pad">${'<div class="skeleton"></div>'.repeat(5)}</div>`;
    else if (S.tab === "sessions") body = sessionsTab(o);
    else if (S.tab === "queue") body = queueTab(o);
    else if (S.tab === "projects") body = projectsTab(o);
    else body = settingsTab(o);

    const busy = o ? o.sessions.filter((s) => s.status === "busy").length : 0;
    const asking = o ? o.sessions.filter((s) => s.status === "asking").length : 0;
    const queued = o ? o.projects.reduce((a, p) => a + (p.queue || 0), 0) : 0;
    const tab = (name, ic, label, badge = "") =>
      `<button data-act="tab" data-tab="${name}" class="${S.tab === name ? "on" : ""}"><span class="ic">${icon(ic)}${badge}</span><span>${label}</span></button>`;
    return `<section class="screen" data-key="t:${S.tab}">
      <div class="scroll" data-scroll="tab-${S.tab}"><div class="pad" data-region="body">${body}</div></div>
      <nav class="tabbar" data-region="tabbar">
        ${tab("sessions", "sessions", "سشن‌ها", asking ? `<span class="badge">${fa(asking)}</span>` : busy ? `<span class="badge spark">${fa(busy)}</span>` : "")}
        ${tab("queue", "inbox", "صف", queued ? `<span class="badge">${fa(queued)}</span>` : "")}
        ${tab("projects", "folder", "پروژه‌ها")}
        ${tab("settings", "settings", "تنظیمات")}
      </nav>
    </section>`;
  }

  function sessionRow(s) {
    const st = statusOf(s);
    const a = s.activity || {};
    const tool = (a.tools || [])[a.tools ? a.tools.length - 1 : 0];
    let now = "";
    if (s.status === "asking" && a.question) {
      now = `<div class="now asking">${icon("help")}<span>${esc(oneLine(a.question.question, 80))}</span></div>`;
    } else if (s.status === "busy" && tool) {
      now = `<div class="now">${icon(toolIcon(tool.name))}<span class="ltr">${esc(oneLine(tool.summary, 70))}</span></div>`;
    } else if (s.live && a.last_text) {
      now = `<div class="now" style="color:var(--hint)"><span>${esc(oneLine(a.last_text, 90))}</span></div>`;
    }
    const pills = [];
    if (s.queue) pills.push(`<span class="pill accent">${icon("inbox")}${fa(s.queue)}</span>`);
    if (s.autopilot) pills.push(`<span class="pill ok">${icon("autopilot")}</span>`);
    const end = s.status === "busy" && a.turn_started
      ? `<span class="timer" data-since="${ts(a.turn_started)}"></span>`
      : `<span>${esc(ago(s.live ? s.updated_at : s.updated_at))}</span>`;
    const meta = [s.project || "", a.model ? modelLabel(a.model) : ""].filter(Boolean).join(" · ");
    return `<button class="row session-row" data-act="open" data-id="${esc(s.id)}">
      ${avatar(s, st)}
      <div class="body">
        <div class="title"><span class="name">${esc(s.name)}</span>${s.channel ? `<span class="chev" title="channel">${icon("plug", "sm")}</span>` : ""}</div>
        <div class="meta">${esc(meta)}</div>
        ${now}
      </div>
      <div class="end">${pills.join("")}${end}</div>
    </button>`;
  }

  /* Two letters of the project (or the session name) on a soft tile; the
     corner dot speaks the status, and a working session's tile glows. */
  function avatar(s, st) {
    const base = String(s.project || s.name || "?").replace(/[^\p{L}\p{N}]+/gu, " ").trim();
    const words = base.split(" ").filter((w) => /\p{L}/u.test(w));
    const caps = base.match(/\p{Lu}/gu) || [];
    let mono = caps.length >= 2 ? caps[0] + caps[1] : words.length > 1 ? words[0][0] + words[1][0] : base.slice(0, 2);
    mono = mono.charAt(0).toUpperCase() + mono.slice(1).toLowerCase();
    let h = 0;
    for (const c of String(s.project || s.name || "")) h = (h * 31 + c.codePointAt(0)) % 360;
    return `<span class="avatar ${st.cls}" style="--h:${h}"><b>${esc(mono)}</b><span class="dot ${st.cls}"></span></span>`;
  }

  function sessionsTab(o) {
    const order = { asking: 0, busy: 1, idle: 2 };
    const live = o.sessions.filter((s) => s.live).sort((a, b) => (order[a.status] ?? 3) - (order[b.status] ?? 3) || b.updated_at - a.updated_at);
    const closed = o.sessions.filter((s) => !s.live);
    const busy = live.filter((s) => s.status === "busy").length;
    const asking = live.filter((s) => s.status === "asking").length;
    const parts = [];
    if (busy) parts.push(`<b>${fa(busy)}</b> در حال کار`);
    if (asking) parts.push(`<b>${fa(asking)}</b> منتظر تو`);
    parts.push(`<b>${fa(live.length)}</b> باز`);

    const working = live.filter((s) => s.status === "busy" || s.status === "asking");
    const rest = live.filter((s) => !(s.status === "busy" || s.status === "asking"));
    let html = `<header class="top">
        <div><h1>سشن‌ها</h1><div class="sub">${parts.join(" · ")}</div></div>
        <button class="icon-btn" data-act="new-session" aria-label="سشن تازه">${icon("plus")}</button>
      </header>
      <div class="seg" role="tablist">
        <button data-act="filter" data-filter="open" class="${S.filter === "open" ? "on" : ""}">باز <span class="count">${fa(live.length)}</span></button>
        <button data-act="filter" data-filter="all" class="${S.filter === "all" ? "on" : ""}">همه <span class="count">${fa(o.sessions.length)}</span></button>
      </div>`;
    if (!live.length && S.filter === "open") {
      html += emptyState("sessions", "هیچ سشنی باز نیست", "یک سشن تازه بساز؛ در tmux بالا می‌آید و از همین‌جا کنترلش می‌کنی.", `<button class="btn" style="margin-top:18px" data-act="new-session">${icon("plus")}سشن تازه</button>`);
    }
    if (working.length) html += section("الان", working.map(sessionRow).join(""));
    if (rest.length) html += section(working.length ? "باز" : "", rest.map(sessionRow).join(""));
    if (S.filter === "all" && closed.length) html += section("بسته‌ها", closed.map(sessionRow).join(""));
    return html;
  }

  function section(title, inner, action = "") {
    return `<section class="section">${title ? `<div class="section-head"><span>${title}</span>${action}</div>` : ""}<div class="group">${inner}</div></section>`;
  }
  function emptyState(ic, title, text, extra = "") {
    return `<div class="empty-state"><div class="art">${icon(ic)}</div><h4>${title}</h4><p>${text}</p>${extra}</div>`;
  }

  function itemRow(item, opts = {}) {
    const kinds = item.kinds || {};
    const tags = [];
    if (item.priority) tags.push(`<span class="pill accent">${icon("pin")}بالای صف</span>`);
    if (item.delivered_at) tags.push(`<span class="pill">${icon("check")}تحویل‌شده</span>`);
    if (kinds.voice || kinds.audio) tags.push(`<span class="pill">${icon("mic")}ویس${item.transcript ? " · متن شد" : ""}</span>`);
    if (item.forwarded_from) tags.push(`<span class="pill">${esc(clip(item.forwarded_from, 24))}</span>`);
    const images = (item.media || []).filter((n) => /\.(jpe?g|png|webp|gif)$/i.test(n));
    const files = (item.media || []).filter((n) => !images.includes(n));
    if (files.length) tags.push(`<span class="pill">${icon("file")}${fa(files.length)} فایل</span>`);
    const thumbs = images.length
      ? `<div class="thumbs">${images.slice(0, 6).map((n) => `<img loading="lazy" alt="" src="${mediaUrl(item, n)}">`).join("")}</div>` : "";
    const text = item.text ? `<div class="txt" dir="auto">${rich(item.text)}</div>` : `<div class="txt empty">(بدون متن)</div>`;
    return `<div class="item ${item.delivered_at ? "delivered" : ""}">
      <div class="body">
        ${text}${thumbs}
        <div class="foot"><span>#${faDigits(item.id)}</span><span>·</span><span>${esc(ago(ts(item.date)))}</span>${opts.project ? `<span>·</span><span>${esc(item.project)}</span>` : ""}${tags.join("")}</div>
      </div>
      <button class="menu-btn" data-act="item-menu" data-item="${item.id}" aria-label="گزینه‌ها">${icon("more")}</button>
    </div>`;
  }

  function queueTab(o) {
    const withItems = o.projects.filter((p) => p.queue);
    if (!S.queueProject || !o.projects.some((p) => p.name === S.queueProject)) {
      S.queueProject = (withItems[0] && withItems[0].name) || o.sticky || (o.projects[0] && o.projects[0].name);
    }
    const project = S.queueProject;
    const chips = o.projects.filter((p) => p.queue || p.name === project || p.name === o.sticky)
      .map((p) => `<button class="chip ${p.name === project ? "on" : ""}" data-act="queue-project" data-project="${esc(p.name)}">${esc(p.name === "_holding" ? "بی‌پروژه" : p.name)}${p.queue ? `<span class="c">${fa(p.queue)}</span>` : ""}</button>`).join("")
      + `<button class="chip" data-act="pick-queue-project">${icon("folder", "sm")}همه‌ی پروژه‌ها</button>`;
    const items = (S.queueItems && S.queueItems.project === project) ? S.queueItems.items : null;
    const liveSession = o.sessions.find((s) => s.live && s.project === project);
    const fresh = items ? items.filter((i) => !i.delivered_at).length : 0;

    let html = `<header class="top">
        <div><h1>صف</h1><div class="sub">${items ? `<b>${fa(items.length)}</b> پیام در ${esc(project || "—")}` : "&nbsp;"}</div></div>
        <button class="icon-btn" data-act="add-item" aria-label="افزودن به صف">${icon("plus")}</button>
      </header>
      <div class="chips">${chips}</div>`;
    if (items && items.length && liveSession) {
      html += `<button class="btn" style="margin-bottom:16px" data-act="continue" data-id="${esc(liveSession.id)}" ${fresh ? "" : "disabled"}>
        ${icon("play")}${fresh ? `${fa(fresh)} پیام به ${esc(liveSession.name)} بده` : "همه به سشن داده شده‌اند"}</button>`;
    }
    if (!items) html += '<div class="skeleton"></div><div class="skeleton"></div>';
    else if (!items.length) html += emptyState("inbox", "صف خالی است", "هرچه در ربات بفرستی (متن، عکس، ویس) این‌جا می‌نشیند تا کلاد انجامش دهد.");
    else html += `<div class="group">${items.map((i) => itemRow(i)).join("")}</div>`;
    return html;
  }

  function projectsTab(o) {
    const rows = o.projects.filter((p) => p.name !== "_holding").map((p) => {
      const meta = [];
      if (p.live) meta.push(`${fa(p.live)} سشن باز`);
      if (p.queue) meta.push(`${fa(p.queue)} در صف`);
      return `<button class="row tap" data-act="project-menu" data-project="${esc(p.name)}">
        <span class="leading ${p.live ? "spark" : ""}">${icon("folder", "sm")}</span>
        <div class="body"><div class="title"><span class="name">${esc(p.name)}</span>${p.name === o.sticky ? '<span class="pill accent">مقصد پیام‌ها</span>' : ""}</div>
        <div class="meta">${meta.join(" · ") || "آرام"}</div></div>
        <span class="chev">${icon("chev")}</span>
      </button>`;
    }).join("");
    return `<header class="top"><div><h1>پروژه‌ها</h1><div class="sub"><b>${fa(o.projects.length)}</b> پروژه در workspace</div></div></header>
      <div class="group">${rows}</div>`;
  }

  function toggleRow(key, title, sub, ic, on, tone = "") {
    return `<label class="row plain">
      <span class="leading ${tone}">${icon(ic, "sm")}</span>
      <div class="body"><div class="title">${title}</div><div class="meta" style="white-space:normal">${sub}</div></div>
      <span class="switch"><input type="checkbox" data-act="setting" data-key="${key}" ${on ? "checked" : ""}><i></i></span>
    </label>`;
  }

  function settingsTab(o) {
    const l = o.live || {};
    let html = `<header class="top"><div><h1>تنظیمات</h1><div class="sub">رفتار ربات در تلگرام</div></div></header>`;
    html += section("داشبورد زنده", [
      toggleRow("dashboards", "داشبورد زنده", "یک پیام در چت که حین کار سشن مدام به‌روز می‌شود", "layout", l.dashboards),
      toggleRow("notify_done", "اعلان «تمام شد»", "پایان هر کار با خلاصه، diff و دکمه‌ی کامیت", "bell", l.notify_done, "ok"),
      toggleRow("stream", "نوشتن زنده‌ی جواب", "جواب آخر کلاد قبل از کارت پایان، تایپ‌شونده می‌آید", "spark", l.stream, "spark"),
      toggleRow("questions", "سؤال‌های کلاد", "سؤال‌های چندگزینه‌ای با دکمه به تلگرام بیاید", "help", l.questions, "ask"),
      toggleRow("watch_all", "همه‌ی سشن‌ها", "خاموش: فقط سشن‌هایی که دنبال می‌کنی یا به آن‌ها کار داده‌ای", "eye", l.watch_all),
    ].join(""));
    const sched = (o.scheduled || []).slice().sort((a, b) => a.at - b.at);
    html += section("ارسال‌های زمان‌دار", sched.length ? sched.map((e) => `<div class="row plain">
        <span class="leading">${icon("clock", "sm")}</span>
        <div class="body"><div class="title"><span class="name">${esc(oneLine(e.text, 60))}</span></div>
        <div class="meta">${hhmm(e.at * 1000)} · ${esc(e.project || "")}</div></div>
        <button class="menu-btn" style="color:var(--danger)" data-act="unschedule" data-entry="${esc(e.id)}" aria-label="لغو">${icon("x")}</button>
      </div>`).join("") : `<div class="row plain"><div class="body"><div class="meta" style="white-space:normal">چیزی زمان‌بندی نشده. از صفحه‌ی هر سشن «بعداً بفرست» را بزن.</div></div></div>`);
    html += `<p class="note" style="color:var(--hint);font-size:12.5px;padding:0 16px;line-height:1.8">
      سشن‌هایی که با <span class="mono ltr">claude-inbox</span> باز شوند پیام‌ها را از «کانال» می‌گیرند: بدون تایپ در ترمینال، و پیش‌نویس تو دست‌نخورده می‌ماند.</p>`;
    return html;
  }

  /* ------------------------------------------------------ session screen */
  function sessionScreen(top) {
    const d = S.session[top.id];
    const fromList = S.overview && S.overview.sessions.find((s) => s.id === top.id);
    const s = d || fromList;
    if (!s) {
      return `<section class="screen" data-key="s:${esc(top.id)}">${navbar({ name: "…", id: top.id })}
        <div class="scroll"><div class="pad" style="padding-top:8px">${'<div class="skeleton"></div>'.repeat(3)}</div></div></section>`;
    }
    const view = top.view || "activity";
    const a = s.activity || {};
    return `<section class="screen" data-key="s:${esc(top.id)}">
      ${navbar(s)}
      <div class="scroll" data-scroll="session"><div class="pad" style="padding-top:4px">
        <div data-region="hero">${hero(s, a)}</div>
        <div class="tabs" data-region="tabs">
          ${[["activity", "activity", "فعالیت"], ["chat", "chat", "گفتگو"], ["terminal", "terminal", "ترمینال"], ["diff", "branch", "تغییرات"]]
            .map(([k, ic, label]) => `<button data-act="view" data-view="${k}" class="${view === k ? "on" : ""}">${icon(ic, "sm")}${label}</button>`).join("")}
        </div>
        <div data-region="view-${view}">${viewBody(s, a, view, top)}</div>
      </div></div>
      ${s.live ? composer(s) : `<div class="composer"><button class="btn" data-act="resume" data-id="${esc(s.id)}">${icon("play")}باز کردن زنده در tmux</button></div>`}
    </section>`;
  }

  function navbar(s) {
    const st = s.status ? statusOf(s) : null;
    return `<header class="navbar" data-region="navbar">
      ${inTelegram ? "" : `<button class="back" data-act="back" aria-label="بازگشت">${icon("right")}</button>`}
      <div class="who"><h2>${esc(s.name || "")}</h2>
        <div class="meta">${st ? `<span class="dot ${st.cls}" style="width:7px;height:7px"></span>` : ""}${s.project ? `<span>${esc(s.project)}</span>` : ""}${s.channel ? `<span>${s.project ? "· " : ""}${icon("plug", "sm")}</span>` : ""}</div></div>
      ${s.id && s.live !== undefined ? `<button class="icon-btn" data-act="session-menu" data-id="${esc(s.id)}" aria-label="گزینه‌ها">${icon("more")}</button>` : ""}
    </header>`;
  }

  function hero(s, a) {
    const st = statusOf(s);
    const ctx = Number(a.context_tokens) || 0;
    const limit = ctx > 200000 || String(a.model || "").includes("1m") ? 1000000 : 200000;
    const pct = Math.min(100, Math.round((ctx / limit) * 100));
    const meterCls = pct > 85 ? "hot" : pct > 65 ? "warm" : "";
    let stateLine;
    if (s.status === "busy" && a.turn_started) stateLine = `<span class="timer" data-since="${ts(a.turn_started)}"></span>`;
    else if (a.turn_ms) stateLine = `<span class="pill">${icon("clock")}آخرین کار ${fa(Math.round(a.turn_ms / 1000))} ثانیه</span>`;
    else stateLine = "";
    const prompt = a.prompt ? `<div class="prompt" data-act="toggle-prompt"><div class="via">${icon(a.prompt_via === "channel" ? "plug" : "chat", "sm")}${a.prompt_via === "channel" ? "از تلگرام" : "آخرین درخواست"}</div><div class="clamp" dir="auto">${rich(a.prompt)}</div></div>` : "";
    const compact = ["terminal", "diff"].includes((current() || {}).view);
    return `<div class="hero ${st.cls} ${compact ? "compact" : ""}">
      <div class="hero-top"><span class="state"><span class="dot ${st.cls}"></span>${st.word}</span>${stateLine}</div>
      <div class="stats">
        <div class="stat"><div class="k">مدل</div><div class="v">${esc(modelLabel(a.model))}</div></div>
        <div class="stat"><div class="k">کانتکست</div><div class="v num">${tokens(ctx)}</div><div class="meter ${meterCls}"><i style="--p:${(pct / 100).toFixed(3)}"></i></div></div>
        <div class="stat"><div class="k">${s.status === "busy" ? "ابزار این کار" : "ابزار آخرین کار"}</div><div class="v num">${fa(a.tool_count || 0)}</div></div>
      </div>
      ${prompt}
    </div>
    ${a.question && s.status === "asking" ? questionCard(s, a.question) : ""}
    ${!compact && !s.channel && s.live && s.tmux ? `<div class="banner info">${icon("plug")}<div><b>کانال inbox خاموش است</b>پیام‌ها فعلاً در ترمینالش تایپ می‌شوند (پیش‌نویس با Ctrl+S کنار می‌رود). با کانال، بی‌صدا و مستقیم می‌رسند.<br><button data-act="channel" data-id="${esc(s.id)}">روشن کردن کانال</button></div></div>` : ""}`;
  }

  function questionCard(s, q) {
    const opts = (q.options || []).map((label, i) => `<button data-act="answer" data-id="${esc(s.id)}" data-key="${i + 1}"><span class="k">${fa(i + 1)}</span><span>${esc(label)}</span></button>`).join("");
    return `<div class="banner">${icon("help")}<div style="flex:1;min-width:0"><b>${esc(q.question)}</b>
      <div class="qopts">${opts}</div></div></div>`;
  }

  function viewBody(s, a, view, top) {
    if (view === "chat") return chatView(s);
    if (view === "terminal") return terminalView(s);
    if (view === "diff") return diffView(s, top);
    return activityView(s, a);
  }

  function activityView(s, a) {
    let html = "";
    const todos = a.todos || [];
    if (todos.length) {
      const done = todos.filter((t) => t.status === "completed").length;
      html += section(`کارها · ${fa(done)}/${fa(todos.length)}`, todos.map((t) => `<div class="todo ${esc(t.status)}">
        <span class="box">${t.status === "completed" ? icon("check") : ""}</span>
        <span class="txt" dir="auto">${esc(t.status === "in_progress" && t.active ? t.active : t.content)}</span></div>`).join(""));
    }
    const tools = (a.tools || []).slice().reverse();
    if (tools.length) {
      html += section(s.status === "busy" ? "الان دارد…" : "آخرین کارها", `<div class="tl">${tools.map((t, i) => {
        const running = t.ok === null && i === 0 && s.status === "busy";
        const cls = running ? "running" : t.ok === false ? "fail" : "";
        return `<div class="ev ${cls}"><span class="ic">${running ? icon("loader", "spin") : icon(toolIcon(t.name))}</span>
          <div class="what"><div class="n">${esc(t.name.startsWith("mcp__") ? t.name.split("__").slice(1).join(" · ") : t.name)}</div><div class="s ltr">${esc(t.summary || "—")}</div></div>
          <span class="t">${t.at ? hhmm(ts(t.at)) : ""}</span></div>`;
      }).join("")}</div>`);
    }
    if (a.last_text) {
      const long = a.last_text.length > 700;
      html += section("کلاد گفت", `<div class="said" dir="auto">${rich(long ? clip(a.last_text, 700) : a.last_text)}</div>${long ? `<button class="more" data-act="view" data-view="chat">ادامه در گفتگو</button>` : ""}`);
    }
    if (a.recap) html += section("خلاصه", `<div class="said" dir="auto" style="color:var(--subtle)">${rich(a.recap)}</div>`);
    if (s.git && s.git.branch) {
      const g = s.git;
      html += section("گیت", `<button class="row tap" data-act="view" data-view="diff">
        <span class="leading">${icon("branch", "sm")}</span>
        <div class="body"><div class="title"><span class="name ltr">${esc(g.branch)}</span></div>
        <div class="meta">${g.dirty && g.dirty.length ? `${fa(g.dirty.length)} فایل تغییرکرده · <span class="ltr">+${g.insertions || 0} −${g.deletions || 0}</span>` : "تمیز"}${g.ahead ? ` · ${fa(g.ahead)} کامیت پوش‌نشده` : ""}</div></div>
        <span class="chev">${icon("chev")}</span></button>`);
    }
    if (!html) html = emptyState("activity", "هنوز خبری نیست", "وقتی کلاد کار کند، قدم‌به‌قدمش این‌جا می‌آید.");
    return html;
  }

  function chatView(s) {
    const turns = (s.turns || []).slice(-30);
    if (!turns.length) return emptyState("chat", "گفتگویی نیست", "اولین پیام را از پایین بفرست.");
    return `<div class="chat">${turns.map((t) => {
      const long = t.text.length > 1400;
      return `<div class="bubble ${t.role === "user" ? "user" : ""} ${long ? "clip" : ""}" dir="auto" ${long ? 'data-act="unclip"' : ""}>${rich(long ? t.text.slice(0, 2400) : t.text)}<span class="at">${t.via === "channel" ? "تلگرام · " : ""}${t.at ? hhmm(ts(t.at)) : ""}</span></div>`;
    }).join("")}</div>`;
  }

  function terminalView(s) {
    if (!s.live || !s.tmux) return emptyState("terminal", "ترمینالی در کار نیست", s.live ? "این سشن بیرون از tmux اجرا شده." : "سشن بسته است؛ بازش کن تا ترمینالش را ببینی.");
    const key = (k, label, cls = "") => `<button class="${cls}" data-act="key" data-key="${k}">${label}</button>`;
    return `<div class="term-wrap">
      <div class="term-bar"><span class="live"><span class="dot busy"></span>زنده</span>
        <span><button data-act="term-size" data-d="-1" aria-label="کوچک‌تر">A−</button><button data-act="term-size" data-d="1" aria-label="بزرگ‌تر">A+</button><button data-act="shot" data-id="${esc(s.id)}">${icon("camera", "sm")}به تلگرام</button></span></div>
      <pre class="term" data-region="terminal" style="--term-size:${S.termSize}px"></pre>
      <div class="keys">
        ${key("Escape", "Esc", "warn")}${key("Up", icon("up"))}${key("Down", icon("down"))}${key("Tab", "Tab")}${key("BTab", "⇧Tab")}${key("Enter", icon("enter"))}
        ${key("1", "1")}${key("2", "2")}${key("3", "3")}${key("4", "4")}${key("C-c", "^C", "warn")}${key("C-o", "^O")}
      </div></div>
      <p style="color:var(--hint);font-size:12.5px;line-height:1.7;margin:10px 4px 0">دیالوگ‌ها و منوهای کلاد را همین‌جا جواب بده. ^O جزئیات کار را باز و بسته می‌کند.</p>`;
  }

  function diffView(s, top) {
    const d = S.diff && S.diff.id === s.id ? S.diff : null;
    if (!d) return '<div class="skeleton"></div><div class="skeleton" style="height:240px"></div>';
    const g = d.git || {};
    let head = `<div class="hero" style="padding:12px 16px"><div class="hero-top">
      <span class="state">${icon("branch")}<span class="ltr">${esc(g.branch || "—")}</span></span>
      <span class="ltr num" style="font-weight:700"><span style="color:var(--ok)">+${g.insertions || 0}</span> <span style="color:var(--danger)">−${g.deletions || 0}</span></span></div>
      <div style="display:flex;gap:8px;margin-top:12px">
        <button class="btn" style="height:42px;font-size:14.5px" data-act="commit" data-id="${esc(s.id)}" ${d.text.trim() ? "" : "disabled"}>${icon("commit")}کامیت و پوش</button>
        <button class="btn ghost" style="height:42px;font-size:14.5px;width:auto;padding:0 16px" data-act="difffile" data-id="${esc(s.id)}" ${d.text.trim() ? "" : "disabled"}>${icon("file")}فایل</button>
        <button class="btn ghost" style="height:42px;width:46px;padding:0" data-act="reload-diff" aria-label="تازه کردن">${icon("refresh")}</button>
      </div></div>`;
    if (!d.text.trim()) return head + emptyState("check", "تغییری نیست", "working tree تمیز است.");
    const lines = d.text.split("\n");
    const shown = lines.slice(0, 2500).map((l) => {
      let cls = "";
      if (l.startsWith("diff --git")) { cls = "file"; l = l.replace(/^diff --git a\/(.*) b\/.*$/, "$1"); }
      else if (l.startsWith("+++") || l.startsWith("---") || l.startsWith("index ") || l.startsWith("new file") || l.startsWith("deleted file")) return "";
      else if (l.startsWith("@@")) cls = "hunk";
      else if (l.startsWith("+")) cls = "add";
      else if (l.startsWith("-")) cls = "del";
      else if (l.startsWith("# untracked")) cls = "file";
      return `<span class="${cls}">${esc(l) || " "}</span>`;
    }).join("");
    return head + `<pre class="diff">${shown}</pre>${lines.length > 2500 ? `<p style="color:var(--hint);font-size:12.5px;margin:8px 4px">${fa(lines.length - 2500)} خط دیگر — فایل کامل را با دکمه‌ی «فایل» بگیر.</p>` : ""}`;
  }

  function composer(s) {
    const a = s.activity || {};
    const fresh = (s.queue_items || []).filter((i) => !i.delivered_at).length;
    const quick = [];
    if (fresh) quick.push(`<button class="primary" data-act="continue" data-id="${esc(s.id)}">${icon("play")}${fa(fresh)} پیام صف</button>`);
    if (s.status === "busy" || s.status === "asking") quick.push(`<button data-act="stop" data-id="${esc(s.id)}">${icon("stop")}توقف</button>`);
    return `<div class="composer">
      <div class="quick ${quick.length ? "" : "empty"}" data-region="quick">${quick.join("")}</div>
      <div class="line" data-region="composer">
        <textarea rows="1" dir="auto" placeholder="${s.channel ? "بنویس… مستقیم به سشن می‌رود" : "بنویس… در ترمینالش تایپ می‌شود"}" enterkeyhint="send"></textarea>
        <button class="send" data-act="send" data-id="${esc(s.id)}" disabled aria-label="ارسال">${icon("send")}</button>
      </div></div>`;
  }

  /* ---------------------------------------------------------- terminal */
  const PALETTE = ["#282a36", "#ff5c57", "#5af78e", "#f3f99d", "#57c7ff", "#ff6ac1", "#9aedfe", "#f1f1f0", "#686868", "#ff6e67", "#5ffa68", "#fffc67", "#6871ff", "#ff77ff", "#60fdff", "#ffffff"];
  function xterm(n) {
    if (n < 16) return PALETTE[n];
    if (n < 232) { n -= 16; const st = [0, 95, 135, 175, 215, 255]; return `rgb(${st[Math.floor(n / 36)]},${st[Math.floor(n / 6) % 6]},${st[n % 6]})`; }
    const v = 8 + (n - 232) * 10; return `rgb(${v},${v},${v})`;
  }
  function ansiToHtml(text) {
    text = text.replace(/\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)/g, "").replace(/\x1b\[[0-9;?]*[A-Za-ln-z]/g, "").replace(/\x1b[()][A-Z0-9]/g, "");
    let out = "", fg = null, bg = null, bold = false, dim = false, open = false;
    const parts = text.split(/\x1b\[([0-9;:]*)m/);
    for (let i = 0; i < parts.length; i++) {
      if (i % 2 === 0) {
        if (!parts[i]) continue;
        const style = [fg && `color:${fg}`, bg && `background:${bg}`].filter(Boolean).join(";");
        const cls = [bold && "b", dim && "d"].filter(Boolean).join(" ");
        out += style || cls ? `<span${cls ? ` class="${cls}"` : ""}${style ? ` style="${style}"` : ""}>${esc(parts[i])}</span>` : esc(parts[i]);
        continue;
      }
      const codes = (parts[i] || "0").split(/[;:]/).filter((c) => c !== "");
      if (!codes.length) codes.push("0");
      for (let j = 0; j < codes.length; j++) {
        const c = Number(codes[j]);
        if (c === 0) { fg = bg = null; bold = dim = false; }
        else if (c === 1) bold = true;
        else if (c === 2) dim = true;
        else if (c === 22) bold = dim = false;
        else if (c >= 30 && c <= 37) fg = PALETTE[c - 30];
        else if (c >= 90 && c <= 97) fg = PALETTE[c - 82];
        else if (c >= 40 && c <= 47) bg = PALETTE[c - 40];
        else if (c >= 100 && c <= 107) bg = PALETTE[c - 92];
        else if (c === 39) fg = null;
        else if (c === 49) bg = null;
        else if ((c === 38 || c === 48) && codes[j + 1] === "5") { const col = xterm(Number(codes[j + 2])); c === 38 ? (fg = col) : (bg = col); j += 2; }
        else if ((c === 38 || c === 48) && codes[j + 1] === "2") { const col = `rgb(${codes[j + 2]},${codes[j + 3]},${codes[j + 4]})`; c === 38 ? (fg = col) : (bg = col); j += 4; }
      }
    }
    void open;
    return out.replace(/\s+$/, "");
  }

  let termBusy = false;
  async function loadTerminal(scrollDown) {
    const top = current();
    if (!top || top.kind !== "session" || top.view !== "terminal" || termBusy) return;
    const pre = $app.querySelector(".term");
    if (!pre) return;
    termBusy = true;
    try {
      const data = await api(`api/terminal?id=${encodeURIComponent(top.id)}`);
      const atBottom = pre.scrollHeight - pre.scrollTop - pre.clientHeight < 40;
      const html = ansiToHtml(data.text || "");
      if (pre.dataset.last !== html) {
        pre.innerHTML = html;
        pre.dataset.last = html;
        if (scrollDown || atBottom) pre.scrollTop = pre.scrollHeight;
      }
    } catch (e) { /* the next tick retries */ }
    termBusy = false;
  }

  async function loadDiff() {
    const top = current();
    if (!top || top.kind !== "session") return;
    try {
      const d = await api(`api/diff?id=${encodeURIComponent(top.id)}`);
      S.diff = { id: top.id, text: d.text || "", git: d.git || {} };
      lastRenderKey = "";
      render();
    } catch (e) { toast("diff نیامد", true); }
  }

  /* ------------------------------------------------------------ sheets */
  function openSheet(html, mount) {
    closeSheet(true);
    const scrim = document.createElement("div");
    scrim.className = "scrim";
    const sheet = document.createElement("div");
    sheet.className = "sheet";
    sheet.innerHTML = `<div class="grab"></div>${html}`;
    scrim.addEventListener("click", () => closeSheet());
    document.body.append(scrim, sheet);
    S.sheet = { scrim, sheet };
    syncBack();
    haptic.tap();
    if (mount) mount(sheet);
    sheet.addEventListener("click", onClick);
    sheet.addEventListener("change", onChange);
    return sheet;
  }
  function closeSheet(instant) {
    if (!S.sheet) return;
    const { scrim, sheet } = S.sheet;
    S.sheet = null;
    syncBack();
    if (instant) { scrim.remove(); sheet.remove(); return; }
    scrim.classList.add("out"); sheet.classList.add("out");
    setTimeout(() => { scrim.remove(); sheet.remove(); }, 260);
  }
  const menuRow = (act, ic, label, data = "", tone = "") =>
    `<button class="row tap" data-act="${act}" ${data}><span class="leading ${tone}">${icon(ic, "sm")}</span><div class="body"><div class="title" ${tone === "danger" ? 'style="color:var(--danger)"' : ""}>${label}</div></div></button>`;

  function sessionMenu(id) {
    const s = S.session[id] || (S.overview && S.overview.sessions.find((x) => x.id === id));
    if (!s) return;
    const d = `data-id="${esc(id)}"`;
    let body;
    if (s.live) {
      const a = s.activity || {};
      const tile = (act, ic, label, sub = "", tone = "") =>
        `<button class="tile ${tone}" data-act="${act}" ${d}>${icon(ic)}<span>${label}</span>${sub ? `<small>${esc(sub)}</small>` : ""}</button>`;
      const sw = (act, ic, title, sub, on, tone) => `<button class="row tap" data-act="${act}" ${d}>
        <span class="leading ${tone}">${icon(ic, "sm")}</span>
        <div class="body"><div class="title">${title}</div><div class="meta">${sub}</div></div>
        <span class="switch"><i class="${on ? "on" : ""}"></i></span></button>`;
      body = `<div class="tiles">
          ${tile("model", "cpu", "مدل", a.model ? modelLabel(a.model) : "")}
          ${tile("effort", "gauge", "فکر", "effort")}
          ${tile("later", "clock", "بعداً", "زمان‌دار")}
          ${tile("compact", "shrink", "compact", "با تأیید", "warn")}
        </div>
        <div class="group">
          ${sw("watch", "eye", "دنبال کن", "داشبورد زنده و اعلان پایان", s.watched, "")}
          ${sw("pilot", "autopilot", "خلبان خودکار", "بیکار شد، پیام بعدی صف را بده", s.autopilot, "ok")}
        </div>
        <div class="group">
          ${menuRow("rename", "pen", "تغییر نام", d)}
          ${menuRow("clear", "eraser", "گفتگوی تازه (clear)", d)}
          ${!s.channel && s.tmux ? menuRow("channel", "plug", "روشن کردن کانال inbox", d, "spark") : ""}
          ${menuRow("close", "power", "بستن سشن", d, "danger")}
        </div>`;
    } else {
      body = `<div class="group">${menuRow("resume", "play", "باز کردن زنده در tmux", d)}</div>`;
    }
    openSheet(`<h3>${esc(s.name)}</h3><div class="scroll">${body}</div>`);
  }

  function choiceSheet(title, note, options, onPick) {
    const sheet = openSheet(`<h3>${title}</h3>${note ? `<p class="note">${note}</p>` : ""}<div class="choices">${options.map((o) => `<button data-pick="${esc(o[0])}">${esc(o[1])}</button>`).join("")}</div>`);
    sheet.querySelectorAll("[data-pick]").forEach((b) => b.addEventListener("click", (e) => { e.stopPropagation(); closeSheet(); onPick(b.dataset.pick); }));
  }

  function formSheet(title, fields, submitLabel, onSubmit, note = "") {
    const sheet = openSheet(`<h3>${title}</h3>${note ? `<p class="note">${note}</p>` : ""}<div class="scroll"><form>${fields.map((f) => `<label class="field"><span>${f.label}</span>${f.type === "textarea"
      ? `<textarea name="${f.name}" dir="auto" placeholder="${esc(f.placeholder || "")}">${esc(f.value || "")}</textarea>`
      : `<input name="${f.name}" type="${f.type || "text"}" dir="auto" value="${esc(f.value || "")}" placeholder="${esc(f.placeholder || "")}" ${f.type === "time" ? 'style="direction:ltr;text-align:right"' : ""}>`}</label>`).join("")}
      <button class="btn" type="submit">${submitLabel}</button></form></div>`);
    const form = sheet.querySelector("form");
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const btn = form.querySelector("button[type=submit]");
      btn.disabled = true;
      const values = Object.fromEntries(new FormData(form).entries());
      try { if ((await onSubmit(values)) !== false) closeSheet(); } finally { btn.disabled = false; }
    });
    return sheet;
  }

  function newSessionSheet(project) {
    const projects = (S.overview ? S.overview.projects : []).filter((p) => p.name !== "_holding");
    const sheet = openSheet(`<h3>سشن تازه</h3><p class="note">در tmux و با کانال inbox بالا می‌آید، پس پیام‌ها بدون تایپ می‌رسند.</p>
      <div class="scroll"><div class="choices" data-projects>${projects.map((p) => `<button type="button" data-p="${esc(p.name)}" class="${p.name === project ? "on" : ""}">${esc(p.name)}</button>`).join("")}</div>
      <form><label class="field"><span>اسم (اختیاری)</span><input name="name" dir="auto" placeholder="مثلاً ${esc(project || "Karno")}-fix"></label>
      <label class="field"><span>اولین پیام (اختیاری)</span><textarea name="prompt" dir="auto" placeholder="چه کاری شروع کند؟"></textarea></label>
      <button class="btn" type="submit" ${project ? "" : "disabled"}>${icon("plus")}بساز</button></form></div>`);
    let chosen = project;
    sheet.querySelectorAll("[data-p]").forEach((b) => b.addEventListener("click", (e) => {
      e.stopPropagation(); haptic.pick();
      chosen = b.dataset.p;
      sheet.querySelectorAll("[data-p]").forEach((x) => x.classList.toggle("on", x === b));
      sheet.querySelector("button[type=submit]").disabled = false;
    }));
    sheet.querySelector("form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const v = Object.fromEntries(new FormData(e.target).entries());
      try {
        const r = await api("api/new", { project: chosen, name: v.name, prompt: v.prompt });
        if (r.ok) { closeSheet(); toast("سشن ساخته شد؛ چند ثانیه تا بالا آمدن"); setTimeout(refresh, 4000); }
        else toast(r.detail || "نشد", true);
      } catch (err) { toast(err.message, true); }
    });
  }

  function itemMenu(itemId) {
    const items = currentItems();
    const item = items.find((i) => String(i.id) === String(itemId));
    if (!item) return;
    const d = `data-item="${item.id}"`;
    openSheet(`<h3>پیام #${faDigits(item.id)}</h3><p class="note" dir="auto">${esc(oneLine(item.text, 140))}</p><div class="scroll">
      <div class="group">${menuRow("item-send", "zap", "همین الان به سشن بده", d)}${menuRow("item-up", "pin", "ببر بالای صف", d)}${item.priority ? menuRow("item-down", "down", "برگردان به ترتیب عادی", d) : ""}${menuRow("item-move", "folder", "انتقال به پروژه‌ی دیگر", d)}</div>
      <div class="group">${menuRow("item-delete", "trash", "حذف از صف", d, "danger")}</div></div>`);
  }
  function currentItems() {
    const top = current();
    if (top.kind === "session") { const s = S.session[top.id]; return (s && s.queue_items) || []; }
    return (S.queueItems && S.queueItems.items) || [];
  }

  /* ----------------------------------------------------------- actions */
  async function act(path, body, okText) {
    try {
      const r = await api(path, body);
      if (r.ok === false) { toast(r.detail || "نشد", true); return r; }
      if (okText) toast(typeof okText === "function" ? okText(r) : okText);
      setTimeout(refresh, 600);
      return r;
    } catch (e) {
      toast(e.status === 409 ? "سشن بازی برای این پروژه نیست" : e.message || "خطا", true);
      return null;
    }
  }
  const sessionAction = (id, action, value, okText) => act("api/action", { id, action, value }, okText);

  async function onClick(e) {
    const el = e.target.closest("[data-act]");
    if (!el) return;
    const a = el.dataset.act;
    const id = el.dataset.id;
    switch (a) {
      case "tab": if (S.tab !== el.dataset.tab) { haptic.pick(); S.tab = el.dataset.tab; lastRenderKey = ""; render(); refresh(); } else { const sc = $app.querySelector(".scroll"); sc && sc.scrollTo({ top: 0, behavior: "smooth" }); } break;
      case "filter": haptic.pick(); S.filter = el.dataset.filter; render(); break;
      case "open": push({ kind: "session", id: el.dataset.id, view: "activity" }); loadSession(el.dataset.id); break;
      case "back": back(); break;
      case "view": {
        haptic.pick();
        const top = current(); top.view = el.dataset.view; lastRenderKey = "";
        const pos = $app.querySelector(".scroll").scrollTop;
        $app.innerHTML = sessionScreen(top); afterMount();
        const sc = $app.querySelector(".scroll"); if (sc) sc.scrollTop = Math.min(pos, sc.querySelector("[data-region=hero]").offsetHeight + 8);
        tickTimers();
        break;
      }
      case "toggle-prompt": el.classList.toggle("open"); break;
      case "unclip": el.classList.remove("clip"); break;
      case "new-session": newSessionSheet(null); break;
      case "session-menu": sessionMenu(id); break;
      case "send": {
        const ta = $app.querySelector(".composer textarea");
        const text = ta.value.trim();
        if (!text) return;
        el.disabled = true;
        const r = await act("api/send", { id, text }, (res) => DELIVERY[res.method] || "رسید");
        if (r && r.ok !== false) { ta.value = ""; ta.style.height = "auto"; }
        updateSend();
        break;
      }
      case "continue": {
        closeSheet();
        await act("api/continue", { id }, (r) => `${fa(r.items || 0)} پیام رسید — ${DELIVERY[r.method] || ""}`);
        if (S.tab === "queue") loadQueue();
        break;
      }
      case "stop": await sessionAction(id, "stop", null, "Esc زده شد"); break;
      case "key": {
        haptic.tap();
        const top = current();
        await api("api/action", { id: top.id, action: "keys", value: [el.dataset.key] }).catch(() => toast("نشد", true));
        setTimeout(() => loadTerminal(false), 250);
        setTimeout(() => loadTerminal(false), 900);
        break;
      }
      case "term-size": {
        S.termSize = Math.max(6, Math.min(14, S.termSize + Number(el.dataset.d)));
        try { localStorage.setItem("inbox-term-size", S.termSize); } catch (e2) {}
        const pre = $app.querySelector(".term"); if (pre) pre.style.setProperty("--term-size", S.termSize + "px");
        haptic.pick();
        break;
      }
      case "answer": haptic.tap(); await sessionAction(id, "keys", [el.dataset.key], `گزینه‌ی ${fa(el.dataset.key)} زده شد`); break;
      case "shot": closeSheet(); await sessionAction(id, "shot", null, "اسکرین‌شات به تلگرام رفت"); break;
      case "difffile": closeSheet(); await sessionAction(id, "difffile", null, "فایل diff به تلگرام رفت"); break;
      case "reload-diff": S.diff = null; render(); loadDiff(); break;
      case "commit": {
        closeSheet();
        if (await confirmBox("به سشن بگویم تغییرات را کامیت و پوش کند؟")) await sessionAction(id, "commit", null, "به سشن گفتم کامیت و پوش کند");
        break;
      }
      case "watch": { closeSheet(); const s = findSession(id); await sessionAction(id, "watch", !(s && s.watched), s && s.watched ? "دیگر دنبالش نمی‌کنم" : "داشبورد زنده و اعلان روشن شد"); break; }
      case "pilot": { closeSheet(); const s = findSession(id); await sessionAction(id, "pilot", !(s && s.autopilot), s && s.autopilot ? "خلبان خودکار خاموش شد" : "خلبان خودکار روشن شد"); break; }
      case "model": choiceSheet("مدل", "", [["opus", "Opus"], ["sonnet", "Sonnet"], ["haiku", "Haiku"], ["fable", "Fable"]], (m) => sessionAction(id, "model", m, `مدل ← ${m}`)); break;
      case "effort": choiceSheet("میزان فکر", "", [["low", "کم"], ["medium", "متوسط"], ["high", "زیاد"], ["xhigh", "خیلی زیاد"], ["max", "حداکثر"]], (v) => sessionAction(id, "effort", v, "effort عوض شد")); break;
      case "compact": {
        closeSheet();
        const s = findSession(id);
        if (await confirmBox(`کانتکست «${s ? s.name : "این سشن"}» فشرده شود؟ جزئیات گفتگو به یک خلاصه تبدیل می‌شود و برنمی‌گردد.`)) {
          await sessionAction(id, "compact", "confirmed", "compact شروع شد");
        }
        break;
      }
      case "clear": closeSheet(); if (await confirmBox("گفتگوی این سشن پاک شود و از نو شروع کند؟")) await sessionAction(id, "clear", null, "گفتگوی تازه شروع شد"); break;
      case "rename": { closeSheet(); const s = findSession(id); formSheet("تغییر نام", [{ name: "name", label: "اسم تازه", value: s ? s.name : "" }], "ذخیره", (v) => sessionAction(id, "rename", v.name, "اسم عوض شد")); break; }
      case "channel": {
        closeSheet();
        if (await confirmBox("سشن بسته و با کانال inbox دوباره باز می‌شود (همان گفتگو ادامه پیدا می‌کند). فقط وقتی بیکار است. ادامه بدهم؟")) {
          toast("دارم دوباره بازش می‌کنم…");
          await sessionAction(id, "channel", null, "کانال روشن شد");
        }
        break;
      }
      case "close": closeSheet(); if (await confirmBox("این سشن بسته شود؟ (گفتگو ذخیره می‌ماند و بعداً قابل باز کردن است)")) { await sessionAction(id, "close", null, "بسته شد"); } break;
      case "resume": closeSheet(); await sessionAction(id, "resume", null, "در tmux باز شد"); setTimeout(() => loadSession(id), 4000); break;
      case "later": {
        closeSheet();
        const d = new Date(Date.now() + 3600e3);
        const def = `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
        formSheet("بعداً بفرست", [{ name: "time", label: "ساعت", type: "time", value: def }, { name: "text", label: "پیام", type: "textarea", value: ($app.querySelector(".composer textarea") || {}).value || "" }], "زمان‌بندی کن", async (v) => {
          const [h, m] = (v.time || "").split(":").map(Number);
          const at = new Date(); at.setHours(h, m, 0, 0); if (at.getTime() <= Date.now()) at.setDate(at.getDate() + 1);
          if (!v.text.trim()) { toast("پیام خالی است", true); return false; }
          const s = findSession(id);
          const r = await act("api/schedule", { at: at.getTime() / 1000, text: v.text, id, project: s && s.project }, `ساعت ${hhmm(at.getTime())} می‌رود`);
          return !!r;
        }, "ساعت به وقت همین گوشی است.");
        break;
      }
      case "unschedule": await act("api/unschedule", { entry: el.dataset.entry }, "لغو شد"); break;
      case "queue-project": haptic.pick(); S.queueProject = el.dataset.project; S.queueItems = null; render(); loadQueue(); break;
      case "pick-queue-project": {
        const ps = (S.overview ? S.overview.projects : []).map((p) => [p.name, p.name === "_holding" ? "بی‌پروژه" : p.name]);
        choiceSheet("صف کدام پروژه؟", "", ps, (p) => { S.queueProject = p; S.queueItems = null; render(); loadQueue(); });
        break;
      }
      case "add-item": {
        const project = S.queueProject;
        formSheet(`افزودن به صف ${esc(project || "")}`, [{ name: "text", label: "چه کاری؟", type: "textarea", placeholder: "مثلاً هدر صفحه‌ی اصلی در موبایل به‌هم ریخته" }], "بگذار در صف", async (v) => {
          if (!v.text.trim()) return false;
          const r = await act("api/queue/add", { project, text: v.text }, "در صف نشست");
          if (r) loadQueue();
          return !!r;
        });
        break;
      }
      case "item-menu": itemMenu(el.dataset.item); break;
      case "item-send": {
        closeSheet();
        const top = current();
        await act("api/queue/item", { item: Number(el.dataset.item), action: "send", id: top.kind === "session" ? top.id : undefined }, (r) => DELIVERY[r.method] || "رسید");
        reloadItems();
        break;
      }
      case "item-up": closeSheet(); await act("api/queue/item", { item: Number(el.dataset.item), action: "up" }, "رفت بالای صف"); reloadItems(); break;
      case "item-down": closeSheet(); await act("api/queue/item", { item: Number(el.dataset.item), action: "down" }, "برگشت"); reloadItems(); break;
      case "item-delete": closeSheet(); if (await confirmBox("از صف برداشته شود؟ (به پوشه‌ی انجام‌شده‌ها می‌رود، پاک نمی‌شود)")) { await act("api/queue/item", { item: Number(el.dataset.item), action: "delete" }, "از صف برداشته شد"); reloadItems(); } break;
      case "item-move": {
        const itemId = Number(el.dataset.item);
        closeSheet();
        const ps = (S.overview ? S.overview.projects : []).filter((p) => p.name !== "_holding").map((p) => [p.name, p.name]);
        setTimeout(() => choiceSheet("به کدام پروژه؟", "", ps, async (p) => { await act("api/queue/item", { item: itemId, action: "move", project: p }, `رفت به ${p}`); reloadItems(); }), 280);
        break;
      }
      case "project-menu": {
        const name = el.dataset.project;
        const live = (S.overview ? S.overview.sessions : []).filter((s) => s.live && s.project === name);
        const p = S.overview.projects.find((x) => x.name === name) || {};
        openSheet(`<h3>${esc(name)}</h3><div class="scroll">
          ${live.length ? `<div class="group">${live.map(sessionRow).join("")}</div>` : ""}
          <div class="group">
            ${menuRow("project-new", "plus", "سشن تازه در این پروژه", `data-project="${esc(name)}"`, "spark")}
            ${menuRow("project-queue", "inbox", p.queue ? `صف (${fa(p.queue)} پیام)` : "صف", `data-project="${esc(name)}"`)}
            ${menuRow("project-sticky", "pin", "پیام‌های بعدی ربات بیایند این‌جا", `data-project="${esc(name)}"`)}
          </div></div>`);
        break;
      }
      case "project-new": { const p = el.dataset.project; closeSheet(); setTimeout(() => newSessionSheet(p), 280); break; }
      case "project-queue": closeSheet(); S.tab = "queue"; S.queueProject = el.dataset.project; S.queueItems = null; lastRenderKey = ""; render(); loadQueue(); break;
      case "project-sticky": closeSheet(); await act("api/sticky", { project: el.dataset.project }, `پیام‌های ربات حالا می‌روند به ${el.dataset.project}`); break;
      default: break;
    }
    if (S.sheet && el.closest(".sheet") && el.classList.contains("session-row")) closeSheet(true);
  }

  async function onChange(e) {
    const el = e.target;
    if (el.dataset.act === "setting") {
      haptic.pick();
      try {
        const r = await api("api/settings", { live: { [el.dataset.key]: el.checked } });
        if (S.overview) S.overview.live = r.live;
      } catch (err) { el.checked = !el.checked; toast("ذخیره نشد", true); }
    }
  }

  function findSession(id) {
    return S.session[id] || (S.overview && S.overview.sessions.find((s) => s.id === id));
  }

  /* ----------------------------------------------------------- loading */
  async function loadOverview() {
    try {
      S.overview = await api("api/overview");
      return true;
    } catch (e) { return false; }
  }
  async function loadSession(id) {
    try {
      S.session[id] = await api(`api/session?id=${encodeURIComponent(id)}`);
      const top = current();
      if (top.kind === "session" && top.id === id) render();
    } catch (e) {
      if (e.status === 404) { toast("این سشن دیگر پیدا نمی‌شود", true); back(); }
    }
  }
  async function loadQueue() {
    const project = S.queueProject;
    if (!project) return;
    try {
      const r = await api(`api/queue?project=${encodeURIComponent(project)}`);
      S.queueItems = { project, items: r.items };
      if (current().kind === "tabs" && S.tab === "queue") render();
    } catch (e) {}
  }
  function reloadItems() {
    const top = current();
    if (top.kind === "session") loadSession(top.id); else loadQueue();
    loadOverview().then(() => render());
  }

  async function refresh() {
    const top = current();
    if (top.kind === "session") await loadSession(top.id);
    else {
      await loadOverview();
      if (S.tab === "queue") await loadQueue();
      render();
    }
  }

  /* ------------------------------------------------------------- timers */
  function tickTimers() {
    for (const t of document.querySelectorAll(".timer[data-since]")) {
      const since = Number(t.dataset.since);
      if (since) t.textContent = clock((Date.now() - since) / 1000);
    }
  }
  setInterval(tickTimers, 1000);

  let pollTimer = null, termTimer = null;
  function schedulePolling() {
    clearInterval(pollTimer); clearInterval(termTimer);
    pollTimer = setInterval(() => {
      if (document.hidden) return;
      const top = current();
      // do not yank content while the person is typing in a sheet
      if (S.sheet && S.sheet.sheet.querySelector("input:focus, textarea:focus")) return;
      if (top.kind === "session") loadSession(top.id);
      else refresh();
    }, 2500);
    termTimer = setInterval(() => { if (!document.hidden) loadTerminal(false); }, 1500);
  }
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });

  /* --------------------------------------------------------------- boot */
  function gate(title, text) {
    $app.innerHTML = `<div class="gate"><div><div class="mark">${icon("spark")}</div><h2>${title}</h2><p>${text}</p></div></div>`;
  }

  async function boot() {
    setupTelegram();
    $app.addEventListener("click", onClick);
    $app.addEventListener("change", onChange);
    $app.addEventListener("keydown", (e) => {
      if (e.target.matches(".composer textarea") && e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
        e.preventDefault(); $app.querySelector(".composer .send").click();
      }
    });
    S.stack = [{ kind: "tabs" }];
    render();
    try {
      if (!token) await login();
      await loadOverview() || (await login(), await loadOverview());
    } catch (e) {
      gate(inTelegram ? "اجازه‌ی دسترسی نیست" : "فقط از داخل تلگرام", inTelegram ? "این پنل فقط برای صاحب ربات باز می‌شود." : "این پنل را از دکمه‌ی «Panel» در ربات باز کن.");
      return;
    }
    const deep = params.get("s") || (tg && tg.initDataUnsafe && tg.initDataUnsafe.start_param);
    if (deep && S.overview.sessions.some((s) => s.id === deep || s.id.startsWith(deep))) {
      const s = S.overview.sessions.find((x) => x.id === deep || x.id.startsWith(deep));
      S.stack.push({ kind: "session", id: s.id, view: "activity" });
      loadSession(s.id);
    }
    lastRenderKey = "";
    render();
    schedulePolling();
  }
  boot();
})();
