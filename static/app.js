/* 网关路由指标台 frontend — vanilla JS, no external dependencies. */
"use strict";

const $ = (id) => document.getElementById(id);

const state = {
  rosterDirty: false,
  draftEvents: [],
  viewingResultId: null, // when set, scrape viewer shows a history record
  lastScrapeState: null,
};

/* ----------------------------- helpers ----------------------------- */

function escapeHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function escapeAttr(value) {
  return escapeHtml(value);
}

function fmtInt(value) {
  if (value === null || value === undefined) return "–";
  return Number(value).toLocaleString("zh-CN");
}

let toastTimer = null;
function toast(message, isError = false) {
  let el = document.querySelector(".toast");
  if (!el) {
    el = document.createElement("div");
    el.className = "toast";
    document.body.appendChild(el);
  }
  el.textContent = message;
  el.classList.toggle("err", !!isError);
  el.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove("show"), 3200);
}

async function api(path, options = {}) {
  const opts = {
    method: options.method || "GET",
    headers: { Accept: "application/json" },
  };
  if (options.body !== undefined) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = typeof options.body === "string" ? options.body : JSON.stringify(options.body);
  }
  const resp = await fetch(path, opts);
  let data = null;
  const text = await resp.text();
  try {
    data = text ? JSON.parse(text) : null;
  } catch (_) {
    data = { ok: false, error: `非 JSON 响应 (HTTP ${resp.status}): ${text.slice(0, 200)}` };
  }
  return { status: resp.status, data };
}

function showFeedback(el, kind, message) {
  el.hidden = false;
  el.className = `feedback ${kind}`;
  el.textContent = message;
}
function hideFeedback(el) {
  el.hidden = true;
  el.textContent = "";
  el.className = "feedback";
}

/* ----------------------------- state panel ----------------------------- */

function renderState(s) {
  $("stat-site-req").textContent = fmtInt(s.site.requests);
  $("stat-site-5xx").textContent = fmtInt(s.site["5xx"]);
  const rate = s.site.requests > 0 ? (s.site["5xx"] / s.site.requests) * 100 : 0;
  $("stat-5xx-rate").textContent = `${rate.toFixed(2)}%`;
  $("stat-roster-size").textContent = String(s.roster_size);
  $("stat-gen").textContent = `gen ${s.roster_generation}`;

  // Roster table
  const tbody = $("roster-tbody");
  if (!s.roster.length) {
    tbody.innerHTML =
      '<tr><td colspan="6" class="empty">名单为空：所有上报路径都归入 <code>__other__</code></td></tr>';
  } else {
    tbody.innerHTML = s.roster
      .map((entry, idx) => {
        // A series born in the current generation is a new sequence in this
        // swap; a continuing entry was born in an earlier generation.
        const fresh = entry.born_generation === s.roster_generation;
        const note = fresh
          ? '<span class="tag-new">本次新序列，从零开始</span>'
          : '<span class="tag-continue">延续旧序列，计数累加</span>';
        return `<tr>
          <td class="num">${idx + 1}</td>
          <td class="route-cell" title="${escapeAttr(entry.path)}">${escapeHtml(entry.path)}</td>
          <td><span class="seq-tag ${fresh ? "new" : ""}">#${entry.seq}</span></td>
          <td class="num">${fmtInt(entry.requests)}</td>
          <td class="num">${fmtInt(entry["5xx"])}</td>
          <td>${note}</td>
        </tr>`;
      })
      .join("");
  }

  // Roster textarea mirror (only when the user is not editing it)
  const input = $("roster-input");
  $("roster-count").textContent = `${s.roster_size} / ${s.max_roster_paths} 条`;
  if (!state.rosterDirty && document.activeElement !== input) {
    input.value = s.roster.map((e) => e.path).join("\n");
  }
}

async function refreshState() {
  try {
    const { data } = await api("/api/state");
    if (data && data.ok) {
      renderState(data);
      setHealth(true);
    } else {
      setHealth(false);
    }
  } catch (_) {
    setHealth(false);
  }
}

function setHealth(ok) {
  const badge = $("health-badge");
  badge.querySelector(".dot").className = `dot ${ok ? "dot-ok" : "dot-bad"}`;
  $("health-text").textContent = ok ? "服务正常" : "服务不可达";
}

/* ----------------------------- batch builder ----------------------------- */

function renderDraft() {
  const chips = $("draft-chips");
  $("draft-count").textContent = String(state.draftEvents.length);
  if (!state.draftEvents.length) {
    chips.innerHTML = '<span class="hint">尚未添加逐笔记录，也可以直接在下方粘贴 JSON 批次。</span>';
    return;
  }
  chips.innerHTML = state.draftEvents
    .map((ev, i) => `<span class="chip" title="${escapeAttr(ev.path)} ${ev.status}">
        <span>${escapeHtml(ev.path)} · ${ev.status}</span>
        <button data-remove="${i}" aria-label="删除该笔">×</button>
      </span>`)
    .join("");
}

$("build-add").addEventListener("click", () => {
  const path = $("build-path").value.trim();
  const statusRaw = $("build-status").value.trim();
  const status = Number(statusRaw);
  if (!path) { toast("请填写路径", true); return; }
  if (!Number.isInteger(status) || status < 100 || status > 599) {
    toast("状态码需为 100..599 的整数", true);
    return;
  }
  state.draftEvents.push({ path, status });
  $("build-path").value = "";
  $("build-status").value = "";
  $("build-path").focus();
  renderDraft();
});

$("build-status").addEventListener("keydown", (e) => {
  if (e.key === "Enter") $("build-add").click();
});
$("build-path").addEventListener("keydown", (e) => {
  if (e.key === "Enter") $("build-status").focus();
});

$("draft-chips").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-remove]");
  if (!btn) return;
  state.draftEvents.splice(Number(btn.dataset.remove), 1);
  renderDraft();
});

$("build-clear").addEventListener("click", () => {
  state.draftEvents = [];
  renderDraft();
});

$("build-submit").addEventListener("click", async () => {
  if (!state.draftEvents.length) { toast("构建批次为空，请先添加几笔", true); return; }
  const events = state.draftEvents.slice();
  const btn = $("build-submit");
  btn.disabled = true;
  try {
    const { status, data } = await api("/api/report", { method: "POST", body: { events } });
    if (status === 200 && data.ok) {
      showReportSuccess(data, `构建批次上报成功：${data.accepted} 笔`);
      state.draftEvents = [];
      renderDraft();
      refreshState();
    } else {
      showFeedback($("report-feedback"), "err", data.error || `上报失败 (HTTP ${status})`);
      toast("批次被拒绝", true);
    }
  } catch (err) {
    showFeedback($("report-feedback"), "err", `请求失败：${err}`);
  } finally {
    btn.disabled = false;
  }
});

function showReportSuccess(data, prefix) {
  const lines = [
    `${prefix}；按 gen ${data.roster_generation} 的同一份名单入账。`,
    "入账明细（本批增量）：",
    ...data.attribution.map(
      (a) =>
        `  · [${a.bucket === "other" ? "其他" : "明细"}] ${a.path}（seq #${a.seq}）：` +
        `+${a.requests} 请求 / +${a["5xx"]} 5xx`
    ),
    `当前全站累计：${data.site.requests} 请求，${data.site["5xx"]} 5xx。`,
  ];
  showFeedback($("report-feedback"), "ok", lines.join("\n"));
}

$("report-example").addEventListener("click", async () => {
  let paths = ["/api/orders", "/api/pay", "/api/users"];
  try {
    const { data } = await api("/api/state");
    if (data && data.roster.length) paths = data.roster.map((r) => r.path);
  } catch (_) { /* use defaults */ }
  const sample = [
    ...paths.slice(0, 2).map((p, i) => ({ path: p, status: i === 0 ? 200 : 503 })),
    { path: paths[0] || "/api/orders", status: 500 },
    { path: "/api/unknown-demo", status: 404 },
    { path: "/api/unknown-demo", status: 201 },
  ];
  $("report-json").value = JSON.stringify({ events: sample }, null, 2);
});

$("report-submit").addEventListener("click", async () => {
  const raw = $("report-json").value.trim();
  if (!raw) { toast("请先粘贴或填入 JSON 批次", true); return; }
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch (err) {
    showFeedback($("report-feedback"), "err", `JSON 解析失败：${err.message}`);
    return;
  }
  const btn = $("report-submit");
  btn.disabled = true;
  try {
    const { status, data } = await api("/api/report", { method: "POST", body: parsed });
    if (status === 200 && data.ok) {
      showReportSuccess(data, `JSON 批次上报成功：${data.accepted} 笔`);
      refreshState();
    } else {
      showFeedback($("report-feedback"), "err", data.error || `上报失败 (HTTP ${status})`);
      toast("批次被拒绝", true);
    }
  } catch (err) {
    showFeedback($("report-feedback"), "err", `请求失败：${err}`);
  } finally {
    btn.disabled = false;
  }
});

/* ----------------------------- roster panel ----------------------------- */

const rosterInput = $("roster-input");
rosterInput.addEventListener("input", () => {
  state.rosterDirty = true;
  const count = rosterInput.value.split("\n").map((l) => l.trim()).filter(Boolean).length;
  $("roster-count").textContent = `${count} / 20 条`;
  $("roster-count").style.color = count > 20 ? "var(--danger)" : "";
});
rosterInput.addEventListener("blur", () => { state.rosterDirty = false; });

$("roster-fill-current").addEventListener("click", async () => {
  await refreshState();
  state.rosterDirty = false;
});

$("roster-clear").addEventListener("click", () => {
  rosterInput.value = "";
  state.rosterDirty = true;
  $("roster-count").textContent = "0 / 20 条";
  rosterInput.focus();
});

$("roster-submit").addEventListener("click", async () => {
  const paths = rosterInput.value
    .split("\n")
    .map((line) => line.trim())
    .filter((line) => line.length > 0);
  const btn = $("roster-submit");
  btn.disabled = true;
  try {
    const { status, data } = await api("/api/roster", { method: "POST", body: { paths } });
    if (status === 200 && data.ok) {
      state.rosterDirty = false;
      rosterInput.value = paths.join("\n");
      showFeedback(
        $("roster-feedback"),
        "ok",
        `名单已整份替换为 gen ${data.roster_generation}，共 ${data.roster_size} 条。\n` +
          data.roster.map((r) => `  · ${r.path} -> route_seq #${r.seq}`).join("\n")
      );
      toast("名单已生效");
      refreshState();
    } else {
      // Atomic rejection: server kept the previous roster; mirror it back.
      const current = data.current;
      if (current) {
        rosterInput.value = current.roster.map((r) => r.path).join("\n");
        state.rosterDirty = false;
        $("roster-count").textContent = `${current.roster_size} / ${current.max_roster_paths} 条`;
        $("roster-count").style.color = "";
      }
      showFeedback($("roster-feedback"), "err", `换表被整份拒绝：\n${data.error}`);
      toast("名单超限或非法，已整份拒绝", true);
    }
  } catch (err) {
    showFeedback($("roster-feedback"), "err", `请求失败：${err}`);
  } finally {
    btn.disabled = false;
  }
});

/* ----------------------------- scrape panel ----------------------------- */

function renderScrapeState(st) {
  state.lastScrapeState = st.state;
  const dot = $("scrape-state").querySelector(".dot");
  const map = {
    running: ["dot-run", "running（循环抓取中）"],
    paused: ["dot-pause", "paused（已暂停，保留最近快照）"],
    idle: ["dot-muted", "idle（未发起）"],
  };
  const [cls, text] = map[st.state] || map.idle;
  dot.className = `dot ${cls}`;
  $("scrape-state-text").textContent = text;

  $("scrape-start").disabled = st.state === "running";
  $("scrape-pause").disabled = st.state === "idle";

  renderHistory(st.history || []);

  if (state.viewingResultId !== null) return; // a history record is being viewed
  if (st.latest) renderScrapeResult(st.latest, { live: true });
  else {
    $("scrape-meta").textContent = "尚未抓取。点击「立即抓取一次」或「发起抓取」。";
    $("scrape-routes").innerHTML = "";
    $("scrape-raw").hidden = true;
    $("scrape-toggle-raw").hidden = true;
    $("scrape-back-latest").hidden = true;
  }
}

function renderHistory(history) {
  const ul = $("scrape-history-list");
  if (!history.length) {
    ul.innerHTML = '<li class="hint">暂无记录</li>';
    return;
  }
  ul.innerHTML = history
    .slice(0, 20)
    .map((h) => {
      const time = (h.started_at || "").replace("T", " ").replace(/\..*$/, "");
      const cls = h.ok ? "ok" : "fail";
      const label = h.ok
        ? `HTTP ${h.http_status} · gen ${h.roster_generation ?? "?"} · ${h.duration_ms}ms`
        : `失败：${escapeHtml(h.error || "unknown")}`;
      return `<li>
        <button class="history-item ${state.viewingResultId === h.id ? "active" : ""}" data-result="${h.id}">
          <span class="h-id">#${h.id}</span>
          <span>${escapeHtml(time)}</span>
          <span class="h-ok ${cls}">${label}</span>
        </button>
      </li>`;
    })
    .join("");
}

function renderScrapeResult(result, options = {}) {
  const meta = $("scrape-meta");
  const p = result.parsed || {};
  if (!result.ok) {
    meta.innerHTML =
      `<strong>抓取 #${result.id} 失败</strong><br>` +
      `时间：${escapeHtml(result.started_at)}　目标：${escapeHtml(result.url)}<br>` +
      `<span style="color:var(--danger)">${escapeHtml(result.error || "未知错误")}</span>`;
    $("scrape-routes").innerHTML = "";
    $("scrape-raw").hidden = true;
    $("scrape-toggle-raw").hidden = true;
    $("scrape-back-latest").hidden = state.viewingResultId === null;
    return;
  }
  meta.innerHTML =
    `<strong>${options.live ? "最新抓取" : "历史快照"} #${result.id}</strong> · ` +
    `${escapeHtml(result.started_at)}<br>` +
    `真实 HTTP ${result.http_status} · 耗时 ${result.duration_ms} ms · ` +
    `快照 ${escapeHtml(result.snapshot_id || "?")} · 名单代次 ` +
    `<strong>${p.roster_generation ?? result.roster_generation_header ?? "?"}</strong> · ` +
    `名单 ${p.roster_size ?? "?"} 条<br>` +
    `本份快照全站：<strong>${fmtInt(p.site_requests)}</strong> 请求 / ` +
    `<strong>${fmtInt(p.site_5xx)}</strong> 5xx`;

  const routes = p.routes || [];
  if (routes.length) {
    $("scrape-routes").innerHTML =
      `<table class="snap-routes"><thead><tr>
        <th>route / seq</th><th>requests</th><th>5xx</th>
      </tr></thead><tbody>` +
      routes
        .map(
          (r) => `<tr>
            <td class="route-cell" title="${escapeAttr(r.route || "")}">
              ${escapeHtml(r.route)} <span class="seq-tag">#${r.route_seq}</span>
            </td>
            <td>${fmtInt(r.requests)}</td>
            <td>${fmtInt(r["5xx"])}</td>
          </tr>`
        )
        .join("") +
      `</tbody></table>`;
  } else {
    $("scrape-routes").innerHTML = "";
  }

  const raw = $("scrape-raw");
  raw.textContent = result.raw || "（无原始文本）";
  raw.hidden = true;
  $("scrape-toggle-raw").hidden = false;
  $("scrape-toggle-raw").textContent = "查看原始指标文本";
  $("scrape-back-latest").hidden = state.viewingResultId === null;
}

$("scrape-toggle-raw").addEventListener("click", () => {
  const raw = $("scrape-raw");
  raw.hidden = !raw.hidden;
  $("scrape-toggle-raw").textContent = raw.hidden ? "查看原始指标文本" : "收起原始指标文本";
});

$("scrape-back-latest").addEventListener("click", async () => {
  state.viewingResultId = null;
  await refreshScrapeStatus();
});

$("scrape-history-list").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-result]");
  if (!btn) return;
  const id = Number(btn.dataset.result);
  const { status, data } = await api(`/api/scrape/results/${id}`);
  if (status === 200 && data.ok) {
    state.viewingResultId = id;
    renderScrapeResult(data.result, { live: false });
    renderHistory((state.lastHistory || []));
    // refresh active highlight
    document.querySelectorAll(".history-item").forEach((el) => {
      el.classList.toggle("active", Number(el.dataset.result) === id);
    });
  } else {
    toast(data.error || "记录读取失败", true);
  }
});

async function refreshScrapeStatus() {
  try {
    const { data } = await api("/api/scrape/status");
    if (data && data.ok) {
      state.lastHistory = data.history || [];
      renderScrapeState(data);
    }
  } catch (_) { /* polling retry */ }
}

$("scrape-start").addEventListener("click", async () => {
  const interval = Number($("scrape-interval").value);
  const { status, data } = await api("/api/scrape/start", {
    method: "POST",
    body: { interval: Number.isFinite(interval) ? interval : undefined },
  });
  if (status === 200 && data.ok) {
    state.viewingResultId = null;
    showFeedback($("scrape-feedback"), "info", `已发起循环抓取，间隔 ${data.interval} 秒；可随时暂停。`);
    setTimeout(hideFeedback, 4000, $("scrape-feedback"));
    refreshScrapeStatus();
    toast("抓取已发起");
  } else {
    showFeedback($("scrape-feedback"), "err", data.error || "发起失败");
  }
});

$("scrape-pause").addEventListener("click", async () => {
  const { status, data } = await api("/api/scrape/pause", { method: "POST" });
  if (status === 200 && data.ok) {
    showFeedback($("scrape-feedback"), "info", "抓取已暂停；最近一份快照保留在下方，上报与换名单仍可继续。");
    setTimeout(hideFeedback, 4000, $("scrape-feedback"));
    refreshScrapeStatus();
    toast("抓取已暂停");
  }
});

$("scrape-once").addEventListener("click", async () => {
  const btn = $("scrape-once");
  btn.disabled = true;
  try {
    const { status, data } = await api("/api/scrape/once", { method: "POST" });
    if (status === 200 && data.ok && data.result.ok) {
      state.viewingResultId = null;
      renderScrapeResult(data.result, { live: true });
      refreshScrapeStatus();
      toast("已完成一次真实抓取");
    } else {
      const err = data?.result?.error || data.error || `HTTP ${status}`;
      showFeedback($("scrape-feedback"), "err", `抓取失败：${err}`);
    }
  } catch (err) {
    showFeedback($("scrape-feedback"), "err", `请求失败：${err}`);
  } finally {
    btn.disabled = false;
  }
});

/* ----------------------------- observation window ----------------------------- */

function fmtTime(iso) {
  return String(iso || "").replace("T", " ").replace(/\..*$/, "");
}

function renderObservationStatus(payload) {
  const active = payload && payload.active;
  const dot = $("obs-state").querySelector(".dot");
  if (active) {
    dot.className = "dot dot-run";
    $("obs-state-text").textContent =
      `active（观察中 · 第 ${active.id} 段 · 已换名单 ${active.roster_swaps} 次）`;
    $("obs-start").disabled = true;
    $("obs-end").disabled = false;
    $("obs-active-meta").hidden = false;
    $("obs-active-meta").innerHTML =
      `本段 #${active.id} 开始于 <strong>${escapeHtml(fmtTime(active.started_at))}</strong>` +
      `（gen ${active.start_generation}），当前 gen ${active.current_generation}；` +
      `重复开始已保留原起点${active.repeat_starts ? `（重复点击 ${active.repeat_starts} 次）` : ""}。<br>` +
      `起点名单：${
        active.start_roster.length
          ? active.start_roster.map((r) => `${escapeHtml(r.path)} #${r.seq}`).join("、")
          : "（空名单，所有流量计入未监看）"
      }`;
  } else {
    dot.className = "dot dot-muted";
    $("obs-state-text").textContent = "idle（未开始）";
    $("obs-start").disabled = false;
    $("obs-end").disabled = true;
    $("obs-active-meta").hidden = true;
  }
  renderObservationResult(payload && payload.last_result);
}

function renderObservationResult(result) {
  const head = $("obs-result-head");
  const body = $("obs-result-body");
  if (!result) {
    head.innerHTML =
      "尚未结束过观察区间。开始一段观察后点「结束观察并出结果」，最近一次结果会<strong>冻结保留</strong>在本页，" +
      "之后的上报与换名单都不会改写它。";
    body.innerHTML = "";
    return;
  }
  const swapText = result.roster_swaps
    ? `区间内换名单 ${result.roster_swaps} 次（gen ${result.roster_swap_generations.join(" → ")}）`
    : "区间内未换名单";
  head.innerHTML =
    `<strong>最近一次观察结果 #${result.id}（已冻结，不会被后续上报 / 换名单改写）</strong><br>` +
    `区间：${escapeHtml(fmtTime(result.started_at))} ～ ${escapeHtml(fmtTime(result.ended_at))}` +
    `（gen ${result.start_generation} → gen ${result.end_generation}）；${swapText}` +
    (result.repeat_starts ? `；重复开始 ${result.repeat_starts} 次，均保留原起点` : "") +
    (result.reconciles ? "" : '；<span style="color:var(--danger)">对账不平，请检查</span>');

  const routeRows = result.routes.length
    ? result.routes
        .map((r) => {
          const cover = r.full_window
            ? '<span class="tag-continue">全程在名单内</span>'
            : '<span class="tag-new">仅部分时段在名单内</span>';
          const segText = r.segments
            .map((s) => `#${s.seq} +${s.requests}/+${s["5xx"]}`)
            .join("，");
          return `<tr>
            <td class="route-cell" title="${escapeAttr(r.path)}">${escapeHtml(r.path)}</td>
            <td>${cover}</td>
            <td class="num">${fmtInt(r.requests)}</td>
            <td class="num">${fmtInt(r["5xx"])}</td>
            <td class="hint seg-cell">${escapeHtml(segText)}</td>
          </tr>`;
        })
        .join("")
    : '<tr><td colspan="5" class="empty">区间内没有任何路径曾在名单内</td></tr>';

  body.innerHTML = `
    <div class="obs-total-grid">
      <div class="stat-card">
        <div class="stat-label">全站请求数（区间内）</div>
        <div class="stat-value">${fmtInt(result.site.requests)}</div>
      </div>
      <div class="stat-card stat-warn">
        <div class="stat-label">全站 5xx 数（区间内）</div>
        <div class="stat-value">${fmtInt(result.site["5xx"])}</div>
      </div>
      <div class="stat-card">
        <div class="stat-label">未监看流量 <code>__other__</code> 请求</div>
        <div class="stat-value">${fmtInt(result.other.requests)}</div>
      </div>
      <div class="stat-card stat-warn">
        <div class="stat-label">未监看 5xx</div>
        <div class="stat-value">${fmtInt(result.other["5xx"])}</div>
      </div>
    </div>
    <div class="table-wrap">
      <table class="data-table" id="obs-routes-table">
        <thead>
          <tr><th>受监看路径（含零请求）</th><th>名单覆盖</th><th>请求数</th><th>5xx</th><th>名单内各段计数（route_seq 增量）</th></tr>
        </thead>
        <tbody>${routeRows}</tbody>
      </table>
    </div>
    <p class="footnote">
      路径移出再加回时，上表请求数为其<strong>各段在名单内计数之和</strong>，移出空档中的请求仍计入
      <code>__other__</code>；区间内曾在名单内、但没有请求的路径也会列出（计数为 0）。
    </p>`;
}

async function refreshObservation() {
  try {
    const { data } = await api("/api/observation/status");
    if (data && data.ok) renderObservationStatus(data);
  } catch (_) { /* polling retry */ }
}

$("obs-start").addEventListener("click", async () => {
  const btn = $("obs-start");
  btn.disabled = true;
  try {
    const { status, data } = await api("/api/observation/start", { method: "POST" });
    if (status === 200 && data.ok) {
      const repeated = data.active && data.active.repeat_starts > 0;
      showFeedback(
        $("obs-feedback"),
        "info",
        repeated
          ? `已有进行中的观察区间（#${data.active.id}），重复开始被忽略，保留原起点。`
          : `观察区间 #${data.active.id} 已开始，基线已记录；期间可正常上报、换名单、抓取 /metrics。`
      );
      setTimeout(hideFeedback, 4000, $("obs-feedback"));
      toast(repeated ? "观察已在进行，起点不变" : "观察已开始");
      refreshObservation();
    } else {
      showFeedback($("obs-feedback"), "err", data.error || `开始失败 (HTTP ${status})`);
    }
  } catch (err) {
    showFeedback($("obs-feedback"), "err", `请求失败：${err}`);
  } finally {
    btn.disabled = false;
  }
});

$("obs-end").addEventListener("click", async () => {
  const btn = $("obs-end");
  btn.disabled = true;
  try {
    const { status, data } = await api("/api/observation/end", { method: "POST" });
    if (status === 200 && data.ok) {
      renderObservationStatus(data);
      const r = data.last_result;
      showFeedback(
        $("obs-feedback"),
        "ok",
        `观察 #${r.id} 已结束并冻结：全站 ${r.site.requests} 请求 / ${r.site["5xx"]} 5xx；` +
          `受监看路径 ${r.routes.length} 条；未监看 ${r.other.requests} 请求 / ${r.other["5xx"]} 5xx。` +
          (r.reconciles ? " 对账一致（受监看 + 未监看 = 全站）。" : " 对账不平！")
      );
      toast("观察已结束，结果已冻结");
    } else {
      showFeedback($("obs-feedback"), "err", data.error || `结束失败 (HTTP ${status})`);
      refreshObservation();
    }
  } catch (err) {
    showFeedback($("obs-feedback"), "err", `请求失败：${err}`);
  } finally {
    btn.disabled = false;
  }
});

/* ----------------------------- boot & polling ----------------------------- */

$("report-json").value = JSON.stringify(
  {
    events: [
      { path: "/api/orders", status: 200 },
      { path: "/api/orders", status: 500 },
      { path: "/api/pay", status: 503 },
      { path: "/api/health", status: 200 },
    ],
  },
  null,
  2
);
renderDraft();
refreshState();
refreshScrapeStatus();
refreshObservation();
setInterval(refreshState, 2000);
setInterval(refreshScrapeStatus, 2000);
setInterval(refreshObservation, 2000);
