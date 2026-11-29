"""Web 控制台 + PWA。

一个单文件前端：登录后把 token 存在 localStorage，所有请求走已有的 JSON API。
没有构建步骤，也不引入前端框架，方便自托管。
"""

from __future__ import annotations

from . import __version__

PAGE = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#111827">
<title>nest 控制台</title>
<link rel="manifest" href="/manifest.webmanifest">
<link rel="icon" href="/icon.svg" type="image/svg+xml">
<style>
:root { --bg:#0b1020; --panel:#141b31; --line:#232d4a; --text:#e7ecf8; --muted:#8b98b8; --accent:#6ea8fe; --ok:#4ade80; --bad:#f87171; }
* { box-sizing: border-box; }
body { margin:0; font:14px/1.55 -apple-system, "Segoe UI", "PingFang SC", sans-serif; background:var(--bg); color:var(--text); }
header { display:flex; align-items:center; gap:14px; padding:16px 22px; border-bottom:1px solid var(--line); }
header h1 { font-size:16px; margin:0; letter-spacing:1px; }
header .spacer { flex:1; }
header .who { color:var(--muted); font-size:12px; }
nav { display:flex; gap:6px; padding:12px 22px; border-bottom:1px solid var(--line); flex-wrap:wrap; }
nav button { background:transparent; color:var(--muted); border:1px solid transparent; padding:7px 14px; border-radius:999px; cursor:pointer; }
nav button.on { color:var(--text); background:var(--panel); border-color:var(--line); }
main { padding:22px; max-width:1100px; margin:0 auto; }
.card { background:var(--panel); border:1px solid var(--line); border-radius:14px; padding:16px; margin-bottom:16px; }
.row { display:flex; gap:10px; align-items:center; flex-wrap:wrap; }
input, button, select { font:inherit; }
input[type=text], input[type=password], input[type=file] { background:#0d1426; color:var(--text); border:1px solid var(--line); border-radius:10px; padding:9px 12px; }
button.primary { background:var(--accent); color:#08122a; border:0; border-radius:10px; padding:9px 16px; font-weight:600; cursor:pointer; }
button.ghost { background:transparent; color:var(--muted); border:1px solid var(--line); border-radius:10px; padding:7px 12px; cursor:pointer; }
table { width:100%; border-collapse:collapse; }
td, th { text-align:left; padding:9px 6px; border-bottom:1px solid var(--line); font-weight:400; }
th { color:var(--muted); font-size:12px; letter-spacing:1px; }
a { color:var(--accent); text-decoration:none; }
.muted { color:var(--muted); }
.tag { display:inline-block; padding:2px 8px; border-radius:999px; background:#1b2440; color:var(--muted); font-size:12px; }
.kpis { display:grid; grid-template-columns:repeat(auto-fit, minmax(150px, 1fr)); gap:12px; }
.kpi { background:#0f1730; border:1px solid var(--line); border-radius:12px; padding:12px; }
.kpi b { display:block; font-size:22px; margin-top:4px; }
#login { max-width:420px; margin:12vh auto; }
#toast { position:fixed; right:20px; bottom:20px; background:#1b2440; border:1px solid var(--line); padding:10px 16px; border-radius:12px; opacity:0; transition:opacity .2s; }
#toast.on { opacity:1; }
.done { color:var(--ok); } .failed { color:var(--bad); } .pending, .running { color:var(--accent); }
@media (max-width: 640px) { main { padding:14px; } header { padding:12px 14px; } }
</style>
</head>
<body>
<div id="toast"></div>

<section id="login" class="card" hidden>
  <h2 style="margin-top:0">nest</h2>
  <p class="muted">个人数据中枢 · 本地优先</p>
  <div class="row" style="margin:14px 0"><input id="user" type="text" placeholder="用户名" autocomplete="username"></div>
  <div class="row" style="margin:14px 0"><input id="pass" type="password" placeholder="口令" autocomplete="current-password"></div>
  <div class="row"><button class="primary" id="login-btn">登录</button><span class="muted" id="login-msg"></span></div>
</section>

<div id="app" hidden>
  <header>
    <h1>🪺 nest</h1>
    <span class="tag" id="ver"></span>
    <div class="spacer"></div>
    <span class="who" id="who"></span>
    <button class="ghost" id="logout">登出</button>
  </header>
  <nav>
    <button data-tab="files" class="on">文件</button>
    <button data-tab="search">搜索</button>
    <button data-tab="jobs">任务</button>
    <button data-tab="stats">状态</button>
  </nav>
  <main>
    <section id="tab-files">
      <div class="card">
        <div class="row">
          <input type="file" id="upload-file">
          <input type="text" id="upload-path" placeholder="远端路径，比如 docs/note.md" style="flex:1;min-width:220px">
          <button class="primary" id="upload-btn">上传</button>
        </div>
      </div>
      <div class="card"><table><thead><tr><th>路径</th><th>大小</th><th>版本</th><th>更新</th><th></th></tr></thead><tbody id="files"></tbody></table></div>
    </section>

    <section id="tab-search" hidden>
      <div class="card">
        <div class="row"><input type="text" id="q" placeholder="搜文件内容，比如「冲突」「sync」" style="flex:1"><button class="primary" id="search-btn">搜索</button></div>
      </div>
      <div class="card" id="results"><p class="muted">输入关键词开始搜索</p></div>
    </section>

    <section id="tab-jobs" hidden>
      <div class="card">
        <div class="row">
          <button class="ghost" data-kind="index.reindex">重建索引</button>
          <button class="ghost" data-kind="blob.verify">校验 blob</button>
          <button class="ghost" data-kind="storage.gc">清理孤儿 blob</button>
          <span class="muted" id="job-msg"></span>
        </div>
      </div>
      <div class="card"><table><thead><tr><th>任务</th><th>类型</th><th>状态</th><th>进度</th><th></th></tr></thead><tbody id="jobs"></tbody></table></div>
    </section>

    <section id="tab-stats" hidden>
      <div class="card"><div class="kpis" id="kpis"></div></div>
      <div class="card"><p class="muted" id="stat-extra"></p></div>
    </section>
  </main>
</div>

<script>
const state = { token: localStorage.getItem("nest_token") || "", user: localStorage.getItem("nest_user") || "" };
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s).replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const human = (n) => { n = Number(n||0); const u=["B","KB","MB","GB","TB"]; let i=0; while(n>=1024&&i<u.length-1){n/=1024;i++;} return n.toFixed(i?1:0)+" "+u[i]; };

function toast(message) { const el=$("toast"); el.textContent=message; el.classList.add("on"); setTimeout(()=>el.classList.remove("on"), 2200); }

async function api(path, options = {}) {
  const headers = Object.assign({}, options.headers || {});
  if (state.token) headers["Authorization"] = "Bearer " + state.token;
  if (options.json !== undefined) { headers["Content-Type"]="application/json"; options.body = JSON.stringify(options.json); }
  const response = await fetch(path, Object.assign({}, options, { headers }));
  if (response.status === 401) { localStorage.removeItem("nest_token"); location.reload(); throw new Error("登录过期"); }
  if (!response.ok) {
    let detail = response.status;
    try { detail = (await response.json()).error?.message || detail; } catch (e) {}
    throw new Error(detail);
  }
  if (response.status === 204) return null;
  return response.json();
}

function showApp() {
  $("login").hidden = true;
  $("app").hidden = false;
  $("who").textContent = state.user;
  loadFiles(); loadStats();
}

$("login-btn").onclick = async () => {
  $("login-msg").textContent = "";
  try {
    const data = await api("/api/v1/auth/login", { method:"POST", json:{ username: $("user").value.trim(), password: $("pass").value } });
    // 登录接口本身不需要 token，这里先清掉再发
    state.token = data.token; state.user = data.user.username;
    localStorage.setItem("nest_token", state.token); localStorage.setItem("nest_user", state.user);
    showApp();
  } catch (e) { $("login-msg").textContent = "登录失败：" + e.message; }
};

$("logout").onclick = async () => {
  try { await api("/api/v1/auth/logout", { method:"POST" }); } catch (e) {}
  localStorage.removeItem("nest_token"); localStorage.removeItem("nest_user"); location.reload();
};

document.querySelectorAll("nav button").forEach(btn => btn.onclick = () => {
  document.querySelectorAll("nav button").forEach(b => b.classList.toggle("on", b === btn));
  ["files","search","jobs","stats"].forEach(tab => $("tab-"+tab).hidden = tab !== btn.dataset.tab);
  if (btn.dataset.tab === "jobs") loadJobs();
  if (btn.dataset.tab === "stats") loadStats();
});

async function loadFiles() {
  try {
    const data = await api("/api/v1/files");
    const body = $("files");
    body.innerHTML = "";
    if (!data.files.length) body.innerHTML = "<tr><td colspan=5 class='muted'>还没有文件，先上传一个吧</td></tr>";
    for (const row of data.files) {
      const tr = document.createElement("tr");
      tr.innerHTML = `<td>${esc(row.path)}</td><td>${human(row.size)}</td><td>${row.versions}</td>
        <td class="muted">${esc(row.updated_at)}</td>
        <td><a href="#" data-act="get">下载</a> · <a href="#" data-act="versions">版本</a> · <a href="#" data-act="rm">删除</a></td>`;
      tr.querySelector('[data-act="get"]').onclick = async (ev) => { ev.preventDefault(); await download(row.path); };
      tr.querySelector('[data-act="versions"]').onclick = async (ev) => { ev.preventDefault(); await showVersions(row.path); };
      tr.querySelector('[data-act="rm"]').onclick = async (ev) => { ev.preventDefault(); if (!confirm("删除 " + row.path + "？历史版本也会一起没")) return; await api("/api/v1/files/" + encodeURI(row.path), { method:"DELETE" }); toast("已删除"); loadFiles(); loadStats(); };
      body.appendChild(tr);
    }
  } catch (e) { toast("读取文件失败：" + e.message); }
}

async function download(path) {
  const response = await fetch("/api/v1/files/" + encodeURI(path), { headers: { Authorization: "Bearer " + state.token } });
  if (!response.ok) { toast("下载失败"); return; }
  const blob = await response.blob();
  const link = document.createElement("a");
  link.href = URL.createObjectURL(blob);
  link.download = path.split("/").pop();
  link.click(); URL.revokeObjectURL(link.href);
}

async function showVersions(path) {
  try {
    const data = await api("/api/v1/files/" + encodeURI(path) + "/versions");
    const lines = data.versions.map(v => `${v.id.slice(0,8)}  ${human(v.size)}  ${v.created_at}  ${v.note || ""}`);
    alert("版本历史：\\n" + lines.join("\\n"));
  } catch (e) { toast("读取版本失败：" + e.message); }
}

$("upload-btn").onclick = async () => {
  const file = $("upload-file").files[0];
  if (!file) { toast("先选一个文件"); return; }
  const path = $("upload-path").value.trim() || file.name;
  try {
    const response = await fetch("/api/v1/files/" + encodeURI(path), { method:"PUT", headers:{ Authorization:"Bearer "+state.token }, body:file });
    if (!response.ok) throw new Error((await response.json()).error?.message || response.status);
    toast("已上传 " + path);
    $("upload-file").value = ""; $("upload-path").value = "";
    loadFiles(); loadStats();
  } catch (e) { toast("上传失败：" + e.message); }
};

$("search-btn").onclick = async () => {
  const q = $("q").value.trim();
  if (!q) return;
  try {
    const data = await api("/api/v1/search?q=" + encodeURIComponent(q));
    const box = $("results");
    if (!data.results.length) { box.innerHTML = "<p class='muted'>没搜到</p>"; return; }
    box.innerHTML = data.results.map(r => `<div style="margin-bottom:14px"><a href="#" data-path="${esc(r.path)}">${esc(r.path)}</a>
      <div class="muted" style="margin-top:4px">${esc(r.snippet)}</div></div>`).join("");
    box.querySelectorAll("a[data-path]").forEach(a => a.onclick = (ev) => { ev.preventDefault(); download(a.dataset.path); });
  } catch (e) { toast("搜索失败：" + e.message); }
};
$("q").addEventListener("keydown", (ev) => { if (ev.key === "Enter") $("search-btn").click(); });

async function loadJobs() {
  try {
    const data = await api("/api/v1/jobs");
    const body = $("jobs");
    body.innerHTML = "";
    if (!data.jobs.length) { body.innerHTML = "<tr><td colspan=5 class='muted'>还没有任务</td></tr>"; return; }
    for (const job of data.jobs) {
      const tr = document.createElement("tr");
      tr.innerHTML = `<td>${esc(job.id.slice(0,8))}</td><td>${esc(job.kind)}</td>
        <td class="${esc(job.status)}">${esc(job.status)}</td>
        <td>${Math.round(job.progress * 100)}%${job.last_error ? " · " + esc(job.last_error) : ""}</td>
        <td>${job.status === "pending" || job.status === "running" ? "<a href='#' data-cancel='1'>取消</a>" : ""}</td>`;
      const cancel = tr.querySelector("[data-cancel]");
      if (cancel) cancel.onclick = async (ev) => { ev.preventDefault(); await api("/api/v1/jobs/" + job.id + "/cancel", { method:"POST" }); toast("已取消"); loadJobs(); };
      body.appendChild(tr);
    }
  } catch (e) { toast("读取任务失败：" + e.message); }
}

document.querySelectorAll("[data-kind]").forEach(btn => btn.onclick = async () => {
  try {
    await api("/api/v1/jobs", { method:"POST", json:{ kind: btn.dataset.kind } });
    $("job-msg").textContent = "已排队：" + btn.dataset.kind;
    loadJobs();
  } catch (e) { toast("排队失败：" + e.message); }
});

async function loadStats() {
  try {
    const data = await api("/api/v1/stats");
    $("kpis").innerHTML = [
      ["文件", data.files], ["版本", data.versions], ["blob", data.blobs],
      ["实际占用", human(data.blob_bytes)], ["逻辑大小", human(data.logical_bytes)],
      ["去重省下", human(data.saved_bytes)], ["索引文档", data.search?.documents ?? 0],
      ["用户", data.users]
    ].map(([label, value]) => `<div class="kpi"><span class="muted">${label}</span><b>${value}</b></div>`).join("");
    $("stat-extra").textContent = `schema v${data.schema} · 索引模式 ${data.search?.mode || "-"} · nest ${data.version || ""}`;
  } catch (e) { /* 未登录时静默 */ }
}

(async function boot() {
  try {
    const health = await fetch("/api/v1/health").then(r => r.json());
    $("ver").textContent = "v" + health.version;
  } catch (e) {}
  if (state.token) {
    showApp();
    const tab = new URLSearchParams(location.search).get("tab");
    const button = tab && document.querySelector('nav button[data-tab="' + tab + '"]');
    if (button) button.click();
  } else { $("login").hidden = false; }
  if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
})();
</script>
</body>
</html>
"""

MANIFEST = """{
  "name": "nest 控制台",
  "short_name": "nest",
  "start_url": "/",
  "display": "standalone",
  "background_color": "#0b1020",
  "theme_color": "#111827",
  "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any"}]
}"""

SW = """const CACHE = "nest-shell-v%s";
const SHELL = ["/", "/manifest.webmanifest", "/icon.svg"];

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((cache) => cache.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) => Promise.all(keys.filter((key) => key !== CACHE).map((key) => caches.delete(key))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  if (event.request.method !== "GET" || url.pathname.startsWith("/api/")) return;
  event.respondWith(
    fetch(event.request)
      .then((response) => {
        const copy = response.clone();
        caches.open(CACHE).then((cache) => cache.put(event.request, copy));
        return response;
      })
      .catch(() => caches.match(event.request).then((hit) => hit || caches.match("/")))
  );
});
""" % __version__

ICON = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128">
<rect width="128" height="128" rx="28" fill="#0b1020"/>
<path d="M32 74c0-18 14-32 32-32s32 14 32 32" fill="none" stroke="#6ea8fe" stroke-width="7" stroke-linecap="round"/>
<circle cx="48" cy="80" r="6" fill="#6ea8fe"/><circle cx="80" cy="80" r="6" fill="#6ea8fe"/>
<path d="M52 96c6 6 18 6 24 0" fill="none" stroke="#4ade80" stroke-width="6" stroke-linecap="round"/>
<path d="M40 44c4-10 14-16 24-16s20 6 24 16" fill="none" stroke="#232d4a" stroke-width="6" stroke-linecap="round"/>
</svg>"""
