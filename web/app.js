// Twiggy Genie front-end. No framework, no build step.
// Security note: every server- or model-provided string goes through esc() before innerHTML,
// because restaurant data is untrusted (some of it contains prompt injections).
"use strict";

const $ = (sel, el = document) => el.querySelector(sel);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const rupees = (n) => "₹" + Number(n || 0).toLocaleString("en-IN");
const STEPS = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"];
const STEP_LABELS = ["Placed", "Accepted", "Preparing", "On the way", "Delivered"];
const DIET = { veg: "Vegetarian", eggetarian: "Eggetarian", jain: "Jain", nonveg: "Non-veg" };

const state = { me: null, meta: null, sessionId: localStorage.getItem("genie_session"), busy: false,
                tracking: null, trackingSource: null, voiceOut: false };

// ---------- API helpers ----------
async function api(path, opts = {}) {
  const res = await fetch(path, { credentials: "same-origin", ...opts,
    headers: { "Content-Type": "application/json", ...(opts.headers || {}) } });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) {
    const msg = body?.error?.message || (typeof body?.detail === "string" ? body.detail
      : Array.isArray(body?.detail) ? body.detail.map((d) => d.msg).join("; ") : `Request failed (${res.status})`);
    throw new Error(msg);
  }
  return body;
}

// Markdown-lite for Genie replies: escape first, then **bold**, bullet lists, paragraphs.
function renderMarkdown(text) {
  const blocks = esc(text).split(/\n{2,}/);
  return blocks.map((block) => {
    const lines = block.split("\n");
    if (lines.every((l) => /^\s*([-*•]|\d+\.)\s+/.test(l))) {
      return "<ul>" + lines.map((l) => `<li>${inline(l.replace(/^\s*([-*•]|\d+\.)\s+/, ""))}</li>`).join("") + "</ul>";
    }
    return `<p>${lines.map(inline).join("<br>")}</p>`;
  }).join("");
}
const inline = (s) => s.replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");

// ---------- Boot ----------
async function boot() {
  state.meta = await api("/api/meta");
  const who = await api("/api/auth/whoami");
  if (who.signed_in) await enterApp(); else showAuth();
}

function fillCitySelect(citySel, locSel, city, locality) {
  citySel.innerHTML = Object.keys(state.meta.cities).map((c) => `<option ${c === city ? "selected" : ""}>${esc(c)}</option>`).join("");
  const fillLoc = () => {
    const spots = state.meta.cities[citySel.value] || [];
    locSel.innerHTML = spots.map((l) => `<option ${l === locality ? "selected" : ""}>${esc(l)}</option>`).join("");
  };
  citySel.onchange = fillLoc;
  fillLoc();
}

function fillAllergens(fieldset, selected = []) {
  fieldset.querySelectorAll("label").forEach((l) => l.remove());
  for (const a of state.meta.allergens) {
    const label = document.createElement("label");
    label.innerHTML = `<input type="checkbox" name="allergens" value="${esc(a)}" ${selected.includes(a) ? "checked" : ""}> ${esc(a.replace("_", " "))}`;
    fieldset.appendChild(label);
  }
}

const formJSON = (form) => {
  const fd = new FormData(form);
  const out = Object.fromEntries([...fd.entries()].filter(([k]) => k !== "allergens"));
  out.allergens = fd.getAll("allergens");
  if (out.budget) out.budget = Number(out.budget);
  return out;
};

function showAuth() {
  $("#app").classList.add("hidden");
  $("#auth").classList.remove("hidden");
  fillCitySelect($("#signup-city"), $("#signup-locality"), "Bengaluru");
  fillAllergens($("#signup-allergens"));
  document.querySelectorAll(".tab").forEach((t) => t.onclick = () => {
    document.querySelectorAll(".tab").forEach((x) => x.classList.toggle("active", x === t));
    $("#login-form").classList.toggle("hidden", t.dataset.tab !== "login");
    $("#signup-form").classList.toggle("hidden", t.dataset.tab !== "signup");
    $("#auth-error").textContent = "";
  });
  document.querySelectorAll("[data-demo]").forEach((b) => b.onclick = () => {
    $("#login-form").email.value = b.dataset.demo;
    $("#login-form").password.value = "twiggy-demo-123";
  });
  $("#login-form").onsubmit = (e) => authSubmit(e, "/api/auth/login");
  $("#signup-form").onsubmit = (e) => authSubmit(e, "/api/auth/signup");
}

async function authSubmit(e, path) {
  e.preventDefault();
  $("#auth-error").textContent = "";
  try {
    await api(path, { method: "POST", body: JSON.stringify(formJSON(e.target)) });
    localStorage.removeItem("genie_session");
    state.sessionId = null;
    await enterApp();
  } catch (err) { $("#auth-error").textContent = err.message; }
}

async function enterApp() {
  $("#auth").classList.add("hidden");
  $("#app").classList.remove("hidden");
  state.busy = $("#send-btn").disabled = true;  // a message sent before the history is drawn would be wiped off the screen
  try {
    state.me = await api("/api/me");
    renderProfileChip();
    await loadHistory();  // before refreshOrders(), which brings the order cards in the history up to date
  } finally { state.busy = $("#send-btn").disabled = false; }
  renderSuggestions();
  await Promise.all([refreshCart(), refreshOrders()]);
}

function renderProfileChip() {
  const m = state.me;
  const allergens = m.allergens.length ? m.allergens.map((a) => a.replace("_", " ")).join(", ") + "-free" : "no allergens";
  $("#profile-chip").textContent = `${DIET[m.diet]} · ${allergens} · budget ${rupees(m.default_budget)} · ${m.default_address?.line1 || m.city}`;
}

// Not every city has every cuisine (Bengaluru has no biryani), so don't suggest food that can't be found.
const SERVED_IN = {
  desserts: ["Bengaluru", "Delhi", "Pune"],
  healthy: ["Mumbai", "Delhi", "Hyderabad", "Chennai"],
  northIndian: ["Bengaluru", "Delhi", "Pune"],
  southIndian: ["Bengaluru", "Mumbai", "Hyderabad", "Pune", "Chennai"],
};

// Bonus: suggestions change with the time of day; "your usual" comes from preference memory.
function renderSuggestions() {
  const h = new Date().getHours();
  const has = (cuisine) => SERVED_IN[cuisine].includes(state.me.city);
  const dinner = has("northIndian") ? "North Indian dinner for two"
    : state.me.diet === "jain" ? "South Indian dinner for two" : "Biryani for two";  // no biryani is Jain-friendly
  const timely = h < 11 ? ["A light breakfast under ₹200", has("southIndian") ? "Idli or dosa, fastest delivery" : "North Indian, fastest delivery"]
    : h < 16 ? ["A quick lunch under ₹300 in 30 minutes", has("healthy") ? "Something healthy and filling" : "Something light and filling"]
    : h < 22 ? ["Something spicy under ₹300 in 30 minutes", dinner]
    : [has("desserts") ? "A late-night dessert under ₹150" : "A late-night snack under ₹200", "Kuch teekha, 300 ke andar"];
  const usual = state.me.usual?.find((u) => u.still_allowed);
  const items = [...(usual ? [`My usual ${usual.dish_name} from ${usual.restaurant_name}`] : []), ...timely, "Track my order"];
  $("#suggestions").innerHTML = items.map((s) => `<button class="chip" type="button">${esc(s)}</button>`).join("");
  $("#suggestions").querySelectorAll(".chip").forEach((b) => b.onclick = () => send(b.textContent));
}

// ---------- Chat ----------
function welcome() {
  $("#messages").innerHTML = `<div class="welcome"><h1>Hi${state.me.name ? ", " + esc(state.me.name.split(" ")[0]) : ""}! I'm Genie.</h1>
    <p>Tell me what you feel like eating. I'll find it, build your cart, and show you a preview before anything is ordered.
    Your diet and allergens are always respected.</p></div>`;
}

async function loadHistory() {
  const h = await api("/api/chat/history" + (state.sessionId ? `?session_id=${encodeURIComponent(state.sessionId)}` : ""));
  state.sessionId = h.session_id;
  if (!h.messages.length) return welcome();
  $("#messages").innerHTML = "";
  for (const m of h.messages) {
    if (m.role === "user") addUser(m.text);
    else {
      const view = addBot();
      (m.trace || []).forEach((t) => traceRow(view, t, true));
      setBotText(view, m.text);
      $(".bubble", view.wrap).classList.remove("typing");
      if (m.preview) previewCard(view, m.preview, false);
      if (m.order) orderCard(view, m.order);
    }
  }
  scrollDown();
}

function addUser(text) {
  $(".welcome")?.remove();
  const div = document.createElement("div");
  div.className = "msg user";
  div.textContent = text;
  $("#messages").appendChild(div);
}

function addBot() {
  $(".welcome")?.remove();
  const wrap = document.createElement("div");
  wrap.className = "msg bot";
  wrap.innerHTML = `<details class="trace hidden"><summary></summary><ol></ol></details><div class="guards"></div>
    <div class="bubble typing"></div><div class="cards"></div><div class="meta"></div>`;
  $("#messages").appendChild(wrap);
  return { wrap, text: "", rows: {} };
}

function setBotText(view, text) {
  view.text = text;
  const bubble = $(".bubble", view.wrap);
  bubble.innerHTML = renderMarkdown(text);
  bubble.classList.toggle("hidden", !text);
}

function traceRow(view, t, done) {
  const details = $(".trace", view.wrap);
  details.classList.remove("hidden");
  let li = view.rows[t.id + t.name];
  if (!li) {
    li = document.createElement("li");
    $("ol", details).appendChild(li);
    view.rows[t.id + t.name] = li;
  }
  const args = Object.entries(t.args || {}).map(([k, v]) => `${k}=${typeof v === "string" ? v : JSON.stringify(v)}`).join(", ");
  li.className = done ? (t.ok ? "ok" : "err") : "pending";
  li.innerHTML = `<span class="tname">${esc(t.name)}</span>${t.by && t.by !== "model" ? '<span class="by-code">by code</span>' : ""}
    <span class="args">(${esc(args)})</span><span class="res">${done ? "→ " + esc(t.summary) + (t.ms != null ? ` · ${t.ms} ms` : "") : ""}</span>`;
  const n = $("ol", details).children.length;
  $("summary", details).textContent = `${n} tool call${n === 1 ? "" : "s"}`;
}

function previewCard(view, p, live = true) {
  const c = p.cart;
  const lines = c.items.map((i) => `<li><span>${i.quantity} × ${esc(i.name)} <span class="badge ${esc(i.veg_type)}">${esc(i.veg_type)}</span></span><span>${rupees(i.line_total)}</span></li>`).join("");
  const warns = (c.warnings || []).map((w) => `<p class="warn">⚠ ${esc(w)}</p>`).join("");
  const card = document.createElement("div");
  card.className = "card";
  card.innerHTML = `<h3>Order preview · ${esc(c.restaurant_name)}</h3><ul class="lines">${lines}</ul>
    <div class="total"><span>Total</span><span>${rupees(c.total)}</span></div>
    <p class="muted small">ETA ~${esc(c.eta_minutes)} min · to ${esc(c.delivery_address?.line1)}</p>${warns}
    ${p.requires_high_value_confirmation ? '<p class="warn">Above ₹2,000: you\'ll be asked to confirm twice.</p>' : ""}
    ${live ? '<div class="actions"><button class="btn primary small" data-yes>Yes, place order</button><button class="btn ghost small" data-change>Change something</button></div>' : ""}`;
  $(".cards", view.wrap).appendChild(card);
  card.querySelector("[data-yes]")?.addEventListener("click", () => send("yes"));
  card.querySelector("[data-change]")?.addEventListener("click", () => $("#input").focus());
}

function orderCard(view, o) {
  const card = document.createElement("div");
  card.className = "card";
  card.dataset.order = o.order_id;
  $(".cards", view.wrap).appendChild(card);
  paintOrder(card, o);
}

function paintOrder(el, o) {
  const idx = STEPS.indexOf(o.status);
  const steps = STEPS.map((s, i) => `<div class="step ${o.status === "CANCELLED" ? "" : i < idx || o.status === "DELIVERED" ? "done" : i === idx ? "now" : ""}"></div>`).join("");
  el.innerHTML = `<h3>${esc(o.restaurant_name)} · <span class="muted">${esc(o.order_id)}</span></h3>
    ${o.status === "CANCELLED" ? '<p class="cancelled">Cancelled</p>'
      : `<div class="steps">${steps}</div><div class="step-labels">${STEP_LABELS.map((l) => `<span>${l}</span>`).join("")}</div>`}
    <p class="muted small">${rupees(o.total)} · ${o.status === "DELIVERED" ? "Delivered" : o.status === "CANCELLED" ? "" : `about ${esc(o.minutes_remaining)} min left`}</p>
    ${o.can_cancel ? `<div class="actions"><button class="btn ghost small" data-cancel>Cancel order</button></div>` : ""}`;
  el.querySelector("[data-cancel]")?.addEventListener("click", async () => {
    try { const res = await api(`/api/orders/${encodeURIComponent(o.order_id)}/cancel`, { method: "POST" }); onOrder(res); }
    catch (err) { alert(err.message); }
  });
}

const scrollDown = () => { const m = $("#messages"); m.scrollTop = m.scrollHeight; };

// Parse a fetch() body as Server-Sent Events (EventSource can't POST).
async function* sse(response) {
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    let i;
    while ((i = buf.indexOf("\n\n")) >= 0) {
      const raw = buf.slice(0, i); buf = buf.slice(i + 2);
      let event = "message", data = "";
      for (const line of raw.split("\n")) {
        if (line.startsWith("event:")) event = line.slice(6).trim();
        else if (line.startsWith("data:")) data += line.slice(5).trim();
      }
      if (data) yield { event, data: JSON.parse(data) };
    }
  }
}

async function send(text) {
  text = (text || "").trim();
  if (!text || state.busy) return;
  state.busy = true;
  $("#send-btn").disabled = true;
  $("#input").value = "";
  // Every message uses up or withdraws the pending preview, so an older card's "Yes" must not confirm a newer one.
  document.querySelectorAll(".cards [data-yes]").forEach((b) => b.closest(".actions").remove());
  addUser(text);
  const view = addBot();
  scrollDown();
  try {
    const res = await fetch("/api/chat", { method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ message: text, session_id: state.sessionId }) });
    if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || `Error ${res.status}`);
    for await (const { event, data } of sse(res)) {
      if (event === "session") { state.sessionId = data.session_id; localStorage.setItem("genie_session", data.session_id); }
      else if (event === "text") setBotText(view, view.text + data.delta);
      else if (event === "tool_call") traceRow(view, data, false);
      else if (event === "tool_result") traceRow(view, data, true);
      else if (event === "guardrail") $(".guards", view.wrap).insertAdjacentHTML("beforeend", `<div class="guard">🛡 ${esc(data.message)}</div>`);
      else if (event === "cart") renderCart(data);
      else if (event === "preview") previewCard(view, data);
      else if (event === "order") { orderCard(view, data); onOrder(data); }
      else if (event === "done") {
        $(".meta", view.wrap).textContent = `${data.tool_calls} tool call${data.tool_calls === 1 ? "" : "s"} · ${(data.latency_ms / 1000).toFixed(1)} s`;
        if (state.voiceOut) speak(view.text);
      }
      scrollDown();
    }
  } catch (err) {
    setBotText(view, view.text || "Sorry: " + err.message);
  } finally {
    $(".bubble", view.wrap).classList.remove("typing");
    state.busy = false;
    $("#send-btn").disabled = false;
    $("#input").focus();
  }
}

// ---------- Cart & orders panels ----------
async function refreshCart() { renderCart(await api("/api/cart")); }

function renderCart(c) {
  const el = $("#cart");
  if (!c.items.length) {
    el.innerHTML = '<p class="muted small">Empty. Ask Genie for something tasty.</p>';
    $("#cart-meta").textContent = "";
    return;
  }
  $("#cart-meta").textContent = `${c.restaurant_name} · ETA ~${c.eta_minutes} min`;
  el.innerHTML = c.items.map((i) => `<div class="cart-line"><div><div class="nm">${esc(i.name)}</div>
      <div class="sub"><span class="badge ${esc(i.veg_type)}">${esc(i.veg_type)}</span> spice ${esc(i.spice_level)}/5 · ${rupees(i.unit_price)}</div></div>
      <div class="qty"><button data-dish="${esc(i.dish_id)}" data-q="${i.quantity - 1}" aria-label="Fewer">−</button>${i.quantity}
      <button data-dish="${esc(i.dish_id)}" data-q="${i.quantity + 1}" aria-label="More">+</button></div></div>`).join("")
    + `<div class="cart-total"><span>Total</span><span>${rupees(c.total)}</span></div>`
    + (c.warnings.length ? `<ul class="warnings">${c.warnings.map((w) => `<li>${esc(w)}</li>`).join("")}</ul>` : "")
    + '<p class="muted small">Ask Genie to “place it” and you’ll get a preview to confirm.</p>';
  el.querySelectorAll("[data-dish]").forEach((b) => b.onclick = async () => {
    try { renderCart(await api(`/api/cart/items/${encodeURIComponent(b.dataset.dish)}`, { method: "PATCH", body: JSON.stringify({ quantity: Number(b.dataset.q) }) })); }
    catch (err) { alert(err.message); }
  });
}

async function refreshOrders() {
  const { orders } = await api("/api/orders");
  $("#orders").innerHTML = orders.length ? orders.slice(0, 6).map((o) => `<div class="order-row"><span>${esc(o.restaurant_name)}<br>
      <span class="muted small">${esc(o.items.map((i) => `${i.quantity}× ${i.name}`).join(", "))}</span></span>
      <span><span class="status ${esc(o.status)}">${esc(o.status.replaceAll("_", " "))}</span><br><span class="small">${rupees(o.total)}</span></span></div>`).join("")
    : '<p class="muted small">No orders yet.</p>';
  // Order cards in the chat are snapshots from when the order was placed: show the current status instead.
  for (const o of orders) {
    document.querySelectorAll(`.cards [data-order="${CSS.escape(o.order_id)}"]`).forEach((c) => paintOrder(c, o));
  }
  const active = orders.find((o) => !["DELIVERED", "CANCELLED"].includes(o.status));
  if (active) onOrder(active);
}

// G3: live tracking pushed over SSE, mirrored into the chat as status lines.
function onOrder(o) {
  const panel = $("#tracking");
  panel.innerHTML = '<div class="card" style="margin:0"></div>';
  paintOrder($(".card", panel), o);
  $("#track-meta").textContent = o.order_id;
  document.querySelectorAll(`.cards [data-order="${CSS.escape(o.order_id)}"]`).forEach((c) => paintOrder(c, o));
  if (["DELIVERED", "CANCELLED"].includes(o.status)) { stopTracking(); refreshOrders(); return; }
  if (state.tracking === o.order_id) return;
  stopTracking();
  state.tracking = o.order_id;
  let last = o.status;
  const src = new EventSource(`/api/orders/${encodeURIComponent(o.order_id)}/events`);
  state.trackingSource = src;
  src.addEventListener("order", (ev) => {
    const upd = JSON.parse(ev.data);
    if (upd.status !== last) {
      last = upd.status;
      const line = document.createElement("div");
      line.className = "system-line";
      line.textContent = `${upd.order_id}: ${STEP_LABELS[STEPS.indexOf(upd.status)] || upd.status}`;
      $("#messages").appendChild(line);
      scrollDown();
    }
    onOrder(upd);
  });
  src.onerror = () => { /* the browser reconnects automatically */ };
}

function stopTracking() {
  state.trackingSource?.close();
  state.trackingSource = null;
  state.tracking = null;
}

// ---------- Profile & MCP dialogs ----------
function openProfile() {
  const f = $("#profile-form"), m = state.me;
  const line1 = m.default_address?.line1 || "";
  const loc = (state.meta.cities[m.city] || []).find((l) => line1 === l || line1.endsWith(", " + l));
  // line1 is "<address line>, <area>" (or just the area): pre-fill the free-text part so saving keeps it.
  const street = loc ? line1.slice(0, Math.max(0, line1.length - loc.length - 2)) : "";
  f.name.value = m.name; f.budget.value = m.default_budget; f.diet.value = m.diet; f.address_line.value = street;
  fillCitySelect($("#profile-city"), $("#profile-locality"), m.city, loc);
  fillAllergens($("#profile-allergens"), m.allergens);
  $("#profile-error").textContent = "";
  $("#profile-dialog").showModal();
}

async function saveProfile(e) {
  if (e.submitter?.value !== "save") return;
  e.preventDefault();
  try {
    state.me = await api("/api/me", { method: "PATCH", body: JSON.stringify(formJSON(e.target)) });
    renderProfileChip();
    renderSuggestions();
    await refreshCart();
    $("#profile-dialog").close();
  } catch (err) { $("#profile-error").textContent = err.message; }
}

async function makeToken() {
  const { token, mcp_url } = await api("/api/me/mcp-token", { method: "POST", body: JSON.stringify({ label: "web" }) });
  $("#token-out").classList.remove("hidden");
  $("#token-value").textContent = token;
  const snippets = {
    "Claude Code": `claude mcp add --transport http twiggy ${mcp_url} --header "Authorization: Bearer ${token}"`,
    "Cursor (.cursor/mcp.json)": JSON.stringify({ mcpServers: { twiggy: { url: mcp_url, headers: { Authorization: `Bearer ${token}` } } } }, null, 2),
    "Claude Desktop (claude_desktop_config.json, via mcp-remote)": JSON.stringify({ mcpServers: { twiggy: { command: "npx",
      args: ["-y", "mcp-remote", mcp_url, "--header", "Authorization:${TWIGGY_AUTH}"], env: { TWIGGY_AUTH: `Bearer ${token}` } } } }, null, 2),
    "MCP Inspector": `npx @modelcontextprotocol/inspector\n# Transport: Streamable HTTP · URL: ${mcp_url}\n# Authentication: Bearer token = ${token}`,
  };
  $("#snippets").innerHTML = Object.entries(snippets).map(([k, v]) => `<h3>${esc(k)}</h3><pre class="code">${esc(v)}</pre>`).join("");
}

// ---------- Voice (bonus): Web Speech API, speech in and out ----------
function setupVoice() {
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  const mic = $("#mic-btn");
  if (!SR) { mic.title = "Voice input isn't supported in this browser (try Chrome)"; mic.disabled = true; }
  else {
    const rec = new SR();
    rec.lang = "en-IN"; rec.interimResults = true; rec.maxAlternatives = 1;
    let listening = false;
    rec.onresult = (ev) => {
      const r = ev.results[ev.results.length - 1];
      $("#input").value = r[0].transcript;
      if (r.isFinal) send(r[0].transcript);
    };
    rec.onend = () => { listening = false; mic.classList.remove("on"); };
    mic.onclick = () => { if (listening) rec.stop(); else { listening = true; mic.classList.add("on"); rec.start(); } };
  }
  const out = $("#voice-out-btn");
  if (!("speechSynthesis" in window)) { out.disabled = true; return; }
  out.onclick = () => { state.voiceOut = !state.voiceOut; out.classList.toggle("on", state.voiceOut); out.setAttribute("aria-pressed", state.voiceOut); };
}

function speak(text) {
  const clean = text.replace(/\*\*/g, "").replace(/₹/g, "rupees ").slice(0, 600);
  const u = new SpeechSynthesisUtterance(clean);
  u.lang = "en-IN";
  speechSynthesis.cancel();
  speechSynthesis.speak(u);
}

// ---------- Wire up ----------
document.addEventListener("DOMContentLoaded", () => {
  $("#composer").onsubmit = (e) => { e.preventDefault(); send($("#input").value); };
  $("#profile-chip").onclick = openProfile;
  $("#profile-form").onsubmit = saveProfile;
  $("#connect-btn").onclick = () => { $("#token-out").classList.add("hidden"); $("#connect-dialog").showModal(); };
  $("#connect-close").onclick = () => $("#connect-dialog").close();
  $("#make-token").onclick = () => makeToken().catch((err) => alert(err.message));
  $("#new-chat-btn").onclick = () => { state.sessionId = null; localStorage.removeItem("genie_session"); welcome(); };
  $("#logout-btn").onclick = async () => { stopTracking(); await api("/api/auth/logout", { method: "POST" }); localStorage.removeItem("genie_session"); location.reload(); };
  setupVoice();
  boot().catch((err) => { document.body.insertAdjacentHTML("afterbegin", `<p class="error">${esc(err.message)}</p>`); });
});
