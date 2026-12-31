let gSlides = [];
let gSlideIdx = 0;

// -----------------------------------------------------------------
// -----------------------------------------------------------------

function f_setActiveTab(tabId) {
  document.querySelectorAll(".tab-button").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.tab === tabId);
  });
  document.querySelectorAll(".tab-content").forEach((div) => {
    div.classList.toggle("active", div.id === tabId);
  });
}

function f_esc(s) {
  return String(s === null || s === undefined ? "" : s)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");
}

// -----------------------------------------------------------------
//  Tab 1: slides
// -----------------------------------------------------------------

function f_updateSlide() {
  const img = document.getElementById("slideImage");
  const label = document.getElementById("slideLabel");

  if (!gSlides || gSlides.length === 0) {
    label.textContent = "Page 0 of 0";
    img.removeAttribute("src");
    img.alt = "No pages found";
    return;
  }
  if (gSlideIdx < 0) gSlideIdx = gSlides.length - 1;
  if (gSlideIdx >= gSlides.length) gSlideIdx = 0;

  const filename = gSlides[gSlideIdx];
  img.src = "/slides/" + encodeURIComponent(filename);
  img.alt = filename;
  label.textContent = "Page " + (gSlideIdx + 1) + " of " + gSlides.length + ".";
}

async function f_loadSlides() {
  const resp = await fetch("/api/slides");
  const data = await resp.json();
  gSlides = data.files || [];
  gSlideIdx = 0;
  f_updateSlide();
}

// -----------------------------------------------------------------
//  Rendering of recorded items (SQL, shell, waits, notes, results)
// -----------------------------------------------------------------

function f_where(it) {
  //  "ecdemo @ F1-Yuga-C3N1 (east)"
  const parts = [];
  if (it.db) parts.push(`<b>${f_esc(it.db)}</b>`);
  if (it.host) parts.push(`@ ${f_esc(it.host)}`);
  if (it.region) parts.push(`(${f_esc(it.region)})`);
  return parts.join(" ");
}

function f_renderItem(it) {
  const ms = it.ms !== undefined ? ` <span class="ms">${(it.ms / 1000).toFixed(2)} s</span>` : "";

  if (it.kind === "note") {
    return `<div class="it-note">${f_esc(it.text)}</div>`;
  }
  if (it.kind === "result") {
    return `<div class="it-result ${it.ok ? "good" : "bad"}">${it.ok ? "&#10004;" : "&#10008;"} ${f_esc(it.text)}</div>`;
  }
  if (it.kind === "wait") {
    return (
      `<div class="it-block">` +
      `<div class="it-where">waiting ${it.host ? "&middot; " + f_where(it) : ""}</div>` +
      `<pre class="it-sql">${f_esc(it.sql)}</pre>` +
      `<div class="it-result ${it.ok ? "good" : "bad"}">${it.ok ? "&#10004;" : "&#10008;"} ${f_esc(it.text)}</div>` +
      `</div>`
    );
  }
  if (it.kind === "shell") {
    return (
      `<div class="it-block">` +
      `<div class="it-where">shell &middot; ssh ${f_esc(it.host)} (${f_esc(it.region)})${ms}</div>` +
      `<pre class="it-sql shell">$ ${f_esc(it.cmd)}</pre>` +
      `<pre class="it-out ${it.ok ? "" : "err"}">${f_esc(it.output)}</pre>` +
      `</div>`
    );
  }
  if (it.kind === "sql") {
    let cls = "";
    if (!it.ok) cls = it.expected ? "expected" : "err";
    let explain = "";
    if (it.explain) {
      explain = `<div class="it-explain ${it.expected ? "expected" : "err"}">${f_esc(it.explain)}${it.expected ? " <i>(expected)</i>" : ""}</div>`;
    }
    return (
      `<div class="it-block">` +
      `<div class="it-where">${f_where(it)}${ms}</div>` +
      `<pre class="it-sql">${f_esc(it.sql)}</pre>` +
      explain +
      `<pre class="it-out ${cls}">${f_esc(it.output)}</pre>` +
      `</div>`
    );
  }
  return `<pre>${f_esc(JSON.stringify(it))}</pre>`;
}

function f_renderItems(items) {
  return (items || []).map(f_renderItem).join("");
}

// -----------------------------------------------------------------
//  Tab 2: stepper
// -----------------------------------------------------------------

let g_steps = [];
let g_info = {};
let g_currentStep = 0;
let g_completed = new Set();
let g_running = false;

function f_stepperRenderDots() {
  const host = document.getElementById("stepDots");
  host.innerHTML = "";
  const n = g_steps.length;
  const leftPadPct = 8;
  const rightPadPct = 80;
  const span = rightPadPct - leftPadPct;

  for (let i = 0; i < n; i++) {
    const pct = leftPadPct + i * (span / (n - 1));
    const dot = document.createElement("span");
    dot.className = "step-dot";
    dot.id = `stepDot${i}`;
    dot.style.left = `${pct}%`;
    dot.title = `Step ${i}: ${g_steps[i].title}  (click to select)`;
    dot.addEventListener("click", () => {
      if (g_running) return;
      g_currentStep = i;
      f_stepperUpdate();
    });
    host.appendChild(dot);
  }
}

function f_stepperUpdate() {
  for (let i = 0; i < g_steps.length; i++) {
    const dot = document.getElementById(`stepDot${i}`);
    if (!dot) continue;
    let cls = "dot-number future";
    if (g_completed.has(i)) cls = "dot-number done";
    if (i === g_currentStep) cls = "dot-number current";
    dot.innerHTML = `<span class="${cls}">${i}</span>`;
  }
  const s = g_steps[g_currentStep];
  document.getElementById("stepLabel").textContent = s
    ? `Next: Step ${g_currentStep} -- ${s.title}`
    : "";
  document.getElementById("stepDesc").textContent = s ? s.desc : "";
}

function f_setRunning(on, text) {
  g_running = on;
  const btn = document.getElementById("stepNext");
  btn.disabled = on;
  btn.classList.toggle("btn-disabled", on);
  document.getElementById("runState").textContent = text || "";
}

async function f_stepperNext() {
  if (g_running) return;
  const step = g_currentStep;
  const t0 = Date.now();
  //  Start each step with an empty "Step output" pane
  document.getElementById("stepOutput").innerHTML = "";
  f_setRunning(true, `Running step ${step} ...`);
  const timer = setInterval(() => {
    document.getElementById("runState").textContent =
      `Running step ${step} ... ${((Date.now() - t0) / 1000).toFixed(0)} s`;
  }, 500);

  let j = null;
  try {
    const r = await fetch("/api/step/run", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ step: step }),
    });
    j = await r.json();
  } catch (e) {
    j = { ok: false, step: step, title: "", desc: "", secs: 0,
          items: [{ kind: "result", ok: false, text: "ERROR: " + String(e) }] };
  }
  clearInterval(timer);

  const out = document.getElementById("stepOutput");
  const block = document.createElement("div");
  block.className = "step-block " + (j.ok ? "ok" : "failed");
  block.innerHTML =
    `<div class="step-block-head">Step ${j.step}: ${f_esc(j.title)} ` +
    `<span class="ms">${j.secs} s</span> ` +
    `<span class="${j.ok ? "tag-ok" : "tag-bad"}">${j.ok ? "done" : "stopped"}</span></div>` +
    `<div class="step-block-desc">${f_esc(j.desc)}</div>` +
    f_renderItems(j.items);
  out.insertBefore(block, out.firstChild);

  if (j.ok) {
    g_completed.add(step);
    g_currentStep = (step + 1) % g_steps.length;
    if (g_currentStep === 1) {
      //  Step 0 ran: a fresh iteration
      g_completed = new Set([0]);
    }
    f_setRunning(false, `Step ${step} done in ${j.secs} s.`);
  } else {
    f_setRunning(false, `Step ${step} stopped after ${j.secs} s; see the output.`);
  }
  f_stepperUpdate();
  await f_refreshPanes(document.getElementById("autoRefresh").checked);
}

// -----------------------------------------------------------------
//  Tab 2: panes, one per datacenter
// -----------------------------------------------------------------

const g_paneIds = {};   // dc -> element id

function f_paneSkeleton(elId, dc, hosts) {
  const el = document.getElementById(elId);
  g_paneIds[dc] = elId;
  el.innerHTML =
    `<div class="pane-head">` +
    `  <span class="pane-dc">${f_esc(dc)}</span>` +
    `  <span class="pane-hosts">${f_esc((hosts || []).join(", "))}</span>` +
    `  <span class="badge" data-role="badge">...</span>` +
    `</div>` +
    `<div class="pane-db" data-role="db">database: ...</div>` +
    `<div class="pane-row">` +
    `  <input data-col="0" placeholder="col1 (key)" />` +
    `  <input data-col="1" placeholder="col2" />` +
    `  <input data-col="2" placeholder="col3" />` +
    `  <input data-col="3" placeholder="col4" />` +
    `</div>` +
    `<div class="pane-row">` +
    `  <button class="btn-pane" data-act="query">Query t1</button>` +
    `  <button class="btn-pane" data-act="insert">Insert row into t1</button>` +
    `  <button class="btn-pane light" data-act="clear">Clear</button>` +
    `</div>` +
    `<div class="pane-row">` +
    `  <textarea data-role="sql" rows="2" placeholder="Any SQL against this datacenter's database, e.g. UPDATE t1 SET col2 = 'x' WHERE col1 = 'row-01';"></textarea>` +
    `  <button class="btn-pane" data-act="sql">Run SQL</button>` +
    `</div>` +
    `<div class="pane-out" data-role="out"></div>`;

  el.querySelectorAll("button[data-act]").forEach((b) => {
    b.addEventListener("click", () => f_paneAction(dc, b.dataset.act));
  });
}

function f_paneHeader(dc, p) {
  const el = document.getElementById(g_paneIds[dc]);
  if (!el) return;
  const badge = el.querySelector('[data-role="badge"]');
  const dbl = el.querySelector('[data-role="db"]');

  let cls = "badge none";
  let txt = "no demo database";
  if (p && p.db) {
    if (!p.reachable) {
      cls = "badge down";
      txt = "UNAVAILABLE (nodes down)";
    } else if (p.role === "primary" && p.db === g_info.db) {
      cls = "badge rw";
      txt = "PRIMARY -- read-write";
    } else if (p.role === "secondary") {
      cls = "badge ro";
      txt = "SECONDARY -- read-only copy";
    } else {
      cls = "badge rw";
      txt = String(p.role || "").toUpperCase();
    }
  } else if (p && !p.reachable) {
    cls = "badge down";
    txt = "UNAVAILABLE (nodes down)";
  }
  badge.className = cls;
  badge.textContent = txt;

  if (p && p.db) {
    let extra = "";
    if (p.role === "secondary" && p.lag_ms !== null && p.lag_ms !== undefined) {
      extra = ` &middot; copy of <b>${f_esc(p.partner)}</b>, lag ${p.lag_ms} ms (${f_esc(p.state)})`;
    }
    dbl.innerHTML = `database: <b>${f_esc(p.db)}</b> on ${f_esc(p.host)}${extra}`;
  } else {
    dbl.innerHTML = `database: <i>none</i> -- run step 0`;
  }
}

async function f_paneAction(dc, act, quiet) {
  const el = document.getElementById(g_paneIds[dc]);
  const out = el.querySelector('[data-role="out"]');
  if (act === "clear") {
    out.innerHTML = "";
    return;
  }
  const body = { dc: dc, action: act };
  if (act === "insert") {
    const vals = [];
    el.querySelectorAll("input[data-col]").forEach((inp) => vals.push(inp.value));
    //  Fill blanks with useful defaults
    const now = new Date().toTimeString().slice(0, 8);
    if (!vals[0]) vals[0] = "pane-" + now.replace(/:/g, "");
    if (!vals[1]) vals[1] = "typed in the pane";
    if (!vals[2]) vals[2] = "written in " + dc;
    if (!vals[3]) vals[3] = now;
    body.values = vals;
  }
  if (act === "sql") {
    body.sql = el.querySelector('[data-role="sql"]').value;
  }

  //  Start each action with an empty pane output
  out.innerHTML = "";
  const wait = document.createElement("div");
  wait.className = "it-note";
  wait.textContent = "running ...";
  out.appendChild(wait);

  try {
    const r = await fetch("/api/pane", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const j = await r.json();
    f_paneHeader(dc, j.pane);
    const div = document.createElement("div");
    div.className = "pane-entry";
    div.innerHTML =
      `<div class="pane-time">${new Date().toTimeString().slice(0, 8)}</div>` +
      f_renderItems(j.items);
    out.replaceChild(div, wait);
    if (act === "insert") {
      el.querySelectorAll("input[data-col]").forEach((inp) => (inp.value = ""));
    }
  } catch (e) {
    wait.textContent = "ERROR: " + String(e);
  }
}

async function f_refreshPanes(alsoQuery) {
  try {
    const r = await fetch("/api/topology");
    const j = await r.json();
    for (const dc of Object.keys(j.panes || {})) {
      f_paneHeader(dc, j.panes[dc]);
    }
    if (alsoQuery) {
      await Promise.all(
        Object.keys(j.panes || {})
          .filter((dc) => j.panes[dc].db)
          .map((dc) => f_paneAction(dc, "query")),
      );
    }
  } catch (e) {
    /* ignore */
  }
}

// -----------------------------------------------------------------
//  Tab 3: status
// -----------------------------------------------------------------

let g_tab3Timer = null;
let g_tab3Busy = false;

async function f_tab3Run(auto) {
  if (g_tab3Busy) return;
  g_tab3Busy = true;
  const box = document.getElementById("tab3Output");
  //  Only clear on a manual refresh; the 3 second auto refresh would flicker
  if (!auto) box.innerHTML = "";
  try {
    const r = await fetch("/api/status", { method: "POST" });
    const j = await r.json();
    box.innerHTML =
      `<div class="pane-time">${new Date().toTimeString().slice(0, 8)}</div>` +
      f_renderItems(j.items);
  } catch (e) {
    box.textContent = "ERROR: " + String(e);
  }
  g_tab3Busy = false;
}

// -----------------------------------------------------------------
// -----------------------------------------------------------------

async function f_init() {
  document.querySelectorAll(".tab-button").forEach((btn) => {
    btn.addEventListener("click", () => f_setActiveTab(btn.dataset.tab));
  });
  document.getElementById("btnSlideUp").addEventListener("click", () => {
    gSlideIdx -= 1;
    f_updateSlide();
  });
  document.getElementById("btnSlideDown").addEventListener("click", () => {
    gSlideIdx += 1;
    f_updateSlide();
  });
  f_loadSlides();

  const r = await fetch("/api/steps");
  g_info = await r.json();
  g_steps = g_info.steps || [];

  f_paneSkeleton("pane1", g_info.dc1, g_info.hosts[g_info.dc1.slice(3)]);
  f_paneSkeleton("pane2", g_info.dc2, g_info.hosts[g_info.dc2.slice(3)]);

  f_stepperRenderDots();
  f_stepperUpdate();

  document.getElementById("stepNext").addEventListener("click", f_stepperNext);
  document.getElementById("clearOutput").addEventListener("click", () => {
    document.getElementById("stepOutput").innerHTML = "";
  });

  document.getElementById("tab3Execute").addEventListener("click", () => f_tab3Run(false));
  document.getElementById("tab3Auto").addEventListener("change", (ev) => {
    if (g_tab3Timer) clearInterval(g_tab3Timer);
    g_tab3Timer = ev.target.checked ? setInterval(() => f_tab3Run(true), 3000) : null;
    if (ev.target.checked) f_tab3Run();
  });

  f_refreshPanes(true);
}

document.addEventListener("DOMContentLoaded", f_init);
