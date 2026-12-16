// Dashboard do Armário Inteligente — consome a API REST (FastAPI). Nenhum acesso direto ao banco.
const API = "";              // mesma origem do servidor
const REFRESH_MS = 2000;     // atualização do "Armário ao vivo"
const charts = {};

// ------------------------------------------------------------ textos e cores de cada tipo de evento
const EVENT_META = {
  ACCESS_GRANTED: { label: "Acesso liberado",        icon: "🔓", color: "blue"   },
  ACCESS_DENIED:  { label: "Acesso negado",          icon: "⛔", color: "red"    },
  ACCESS_EXPIRED: { label: "Liberação expirou",      icon: "⌛", color: "amber"  },
  DOOR_OPENED:    { label: "Porta aberta",           icon: "🚪", color: "gray"   },
  DOOR_CLOSED:    { label: "Porta fechada",          icon: "🔒", color: "gray"   },
  DOOR_TIMEOUT:   { label: "Porta aberta demais",    icon: "⏰", color: "red"    },
  TOOL_REMOVED:   { label: "Ferramenta retirada",    icon: "📤", color: "orange" },
  TOOL_RETURNED:  { label: "Ferramenta devolvida",   icon: "📥", color: "green"  },
  SLOT_DISABLED:  { label: "Slot desativado",        icon: "🚫", color: "amber"  },   // gerado pela API
  SLOT_ENABLED:   { label: "Slot reativado",         icon: "✅", color: "green"  },
};
const STATE_LABELS = { LOCKED: "Trancado", ACCESS_GRANTED: "Liberado", DOOR_OPEN: "Porta aberta" };
const COLOR_HEX = { blue: "#2563eb", red: "#dc2626", amber: "#ca8a04", gray: "#64748b", orange: "#ea580c", green: "#16a34a" };
const COLOR_BG = { blue: "#dbeafe", red: "#fee2e2", amber: "#fef9c3", gray: "#f1f5f9", orange: "#ffedd5", green: "#dcfce7" };

const meta = (t) => EVENT_META[t] || { label: t, icon: "•", color: "gray" };
const esc = (s) => String(s ?? "—").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmt = (iso) => (iso ? new Date(iso).toLocaleString("pt-BR") : "—");
const fmtTime = (iso) => (iso ? new Date(iso).toLocaleTimeString("pt-BR") : "—");
const badge = (t) => { const m = meta(t); return `<span class="ev-badge ev-${m.color}">${m.icon} ${m.label}</span>`; };
const toolName = (name, replaced) => name ? `${esc(name)}${replaced ? '<span class="tag-old">substituída</span>' : ""}` : "—";
function dur(min) {
  if (min == null) return "—";
  if (min < 60) return `${Math.round(min)} min`;
  const h = Math.floor(min / 60), m = Math.round(min % 60);
  return `${h} h ${String(m).padStart(2, "0")} min`;
}
// Frase legível de um evento: "Ferramenta retirada — TRENO por GABRIEL"
function sentence(e) {
  const who = e.user ? ` por <b>${esc(e.user)}</b>` : e.uid ? ` (cartão <code>${esc(e.uid)}</code>)` : "";
  const what = e.tool ? ` — <b>${esc(e.tool)}</b>` : "";
  return `${meta(e.type).label}${what}${who}`;
}

async function get(path) {
  const r = await fetch(API + path);
  if (!r.ok) throw new Error(`${path}: HTTP ${r.status}`);
  return r.json();
}
async function send(method, path, body) {
  const r = await fetch(API + path, { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  if (!r.ok) {
    const e = await r.json().catch(() => ({}));
    throw new Error(typeof e.detail === "string" ? e.detail : e.detail ? JSON.stringify(e.detail) : `HTTP ${r.status}`);
  }
  return r.json();
}

// ------------------------------------------------------------ relógio
function tickClock() { document.getElementById("clock").textContent = new Date().toLocaleString("pt-BR"); }

// ------------------------------------------------------------ ARMÁRIO AO VIVO
let lastEventId = null;   // maior id de evento já mostrado (para avisar só os novos)

async function loadStatus() {
  const [data, events] = await Promise.all([get("/api/status"), get("/api/events?limit=15")]);
  const d = data.device;

  // pílula do cabeçalho
  const pill = document.getElementById("device-pill");
  pill.className = "pill " + (d.online ? "pill-on" : "pill-off");
  document.getElementById("device-pill-text").textContent = d.online ? "ESP32 online" : "ESP32 offline";

  // alarme = porta aberta e o último evento de porta foi DOOR_TIMEOUT
  const lastDoorEv = events.find((e) => ["DOOR_OPENED", "DOOR_CLOSED", "DOOR_TIMEOUT"].includes(e.type));
  const alarm = d.online && d.state === "DOOR_OPEN" && lastDoorEv?.type === "DOOR_TIMEOUT";

  // máquina de estados
  const fsm = document.getElementById("fsm");
  fsm.classList.toggle("offline", !d.online);
  fsm.querySelectorAll(".fsm-step").forEach((el) => {
    const on = d.online && el.dataset.state === d.state;
    el.classList.toggle("active", on);
    el.classList.toggle("alarm", on && alarm);
  });

  // porta
  const cab = document.getElementById("cabinet");
  const doorOpen = d.online && d.door_open;
  cab.classList.toggle("open", !!doorOpen);
  cab.classList.toggle("unlocked", d.state === "ACCESS_GRANTED");
  document.getElementById("door-lock").textContent = d.state === "ACCESS_GRANTED" ? "🔓" : "🔒";
  document.getElementById("door-label").textContent =
    !d.online ? "Sem conexão" : d.state === "ACCESS_GRANTED" ? "Liberada — pode abrir" : "Fechada e trancada";

  // posições
  document.getElementById("slots").innerHTML = data.tools.map((t) => {
    const borrowed = t.status === "RETIRADA";
    const waiting = t.status === "AGUARDANDO";   // nunca foi guardada no armário
    const s = t.sensor;   // 1 presente, 0 ausente, -1 não conectado, null sem leitura (offline)
    // Divergência: porta fechada e o sensor diz o contrário do que está registrado
    const off = t.slot_enabled === false;   // slot desativado no dashboard
    const mismatch = !off && !waiting && d.online && !d.door_open && (s === 1 || s === 0) && ((s === 1) === borrowed);
    const cls = off ? "disabled" : waiting ? "waiting" : mismatch ? "warn" : borrowed ? "out" : "ok";
    const sensorTxt = off ? "desativado" : s === 1 ? "presente" : s === 0 ? "ausente" : s === -1 ? "não conectado" : "sem leitura";
    const dotCls = s === 1 ? "on" : s === 0 ? "off" : "";
    return `<div class="slot ${cls} ${s === -1 ? "nosensor" : ""}">
      <div class="sensor"><i class="${dotCls}"></i>${sensorTxt}</div>
      <div>
        <div class="slot-pos">Posição ${t.position}</div>
        <div class="slot-name">${esc(t.name)}</div>
      </div>
      <div>
        <div class="slot-status">${off ? "🚫 Slot desativado" : waiting ? "Aguardando 1ª guarda" : mismatch ? "⚠ Sensor diverge do registro" : borrowed ? "Retirada" : "Disponível"}</div>
        ${off && t.slot_reason ? `<div class="slot-who">motivo: ${esc(t.slot_reason)}</div>` : ""}
        ${borrowed ? `<div class="slot-who">com ${esc(t.borrower)} · desde ${fmtTime(t.since)}</div>` : ""}
      </div>
      ${t.needs_maintenance ? '<div class="maint">MANUTENÇÃO</div>' : ""}
    </div>`;
  }).join("");

  // linha do dispositivo
  document.getElementById("device-info").innerHTML = d.last_seen
    ? `${d.online ? "" : '<span class="text-danger"><b>Sem heartbeat há mais de 45 s</b> — último estado recebido:</span>'}<span>Estado: <b>${esc(STATE_LABELS[d.state] || d.state)}</b></span>
       <span>Porta: <b>${d.door_open ? "aberta" : "fechada"}</b></span>
       <span>Último contato: <b>${fmtTime(d.last_seen)}</b></span>
       <span>Eventos na fila do ESP32: <b>${esc(d.pending_events)}</b></span>
       <span>Wi-Fi: <b>${esc(d.rssi)} dBm</b></span>`
    : "Nenhum heartbeat recebido do ESP32 ainda.";

  // feed de eventos + avisos dos novos
  const isFirst = lastEventId === null;
  const maxId = events.reduce((m, e) => Math.max(m, e.id), 0);
  document.getElementById("recent-events").innerHTML = events.map((e) => {
    const m = meta(e.type);
    const fresh = !isFirst && e.id > lastEventId;
    return `<li class="${fresh ? "fresh" : ""}">
      <div class="ev-ico" style="background:${COLOR_BG[m.color]}">${m.icon}</div>
      <div class="ev-text"><div>${sentence(e)}</div><div class="ev-when">${fmt(e.occurred_at)}${e.session_id ? ` · sessão ${e.session_id}` : ""}</div></div>
    </li>`;
  }).join("") || '<li class="text-muted">Sem eventos</li>';
  if (!isFirst) events.filter((e) => e.id > lastEventId).reverse().slice(-4).forEach(toast);
  if (maxId) lastEventId = Math.max(lastEventId ?? 0, maxId);
}

function toast(e) {
  const m = meta(e.type);
  const el = document.createElement("div");
  el.className = "ev-toast";
  el.style.borderLeftColor = COLOR_HEX[m.color];
  el.innerHTML = `<span style="font-size:1.3rem">${m.icon}</span><div>${sentence(e)}</div>`;
  document.getElementById("toasts").appendChild(el);
  setTimeout(() => { el.classList.add("hide"); setTimeout(() => el.remove(), 400); }, 5000);
}

// contador de ocorrências de hoje na aba
async function loadOccCount() {
  const rows = await get("/api/occurrences?limit=200");
  const today = new Date().toDateString();
  const n = rows.filter((e) => new Date(e.occurred_at).toDateString() === today).length;
  const el = document.getElementById("occ-count");
  el.textContent = n;
  el.classList.toggle("d-none", n === 0);
}

// ------------------------------------------------------------ HISTÓRICO
async function fillFilters() {
  const [users, tools] = await Promise.all([get("/api/users"), get("/api/tools?all=true")]);
  const keep = (id) => document.getElementById(id).value;
  const fu = keep("f-user"), ft = keep("f-tool"), fy = keep("f-type");
  document.getElementById("f-user").innerHTML = '<option value="">Todos os usuários</option>' +
    users.map((u) => `<option value="${u.id}">${esc(u.name)}</option>`).join("");
  document.getElementById("f-tool").innerHTML = '<option value="">Todas as ferramentas</option>' +
    tools.map((t) => `<option value="${t.id}">${esc(t.name)}${t.active ? ` (pos. ${t.position})` : " (substituída)"}</option>`).join("");
  document.getElementById("f-type").innerHTML = '<option value="">Todos os eventos</option>' +
    Object.entries(EVENT_META).map(([k, m]) => `<option value="${k}">${m.icon} ${m.label}</option>`).join("");
  document.getElementById("f-user").value = fu;
  document.getElementById("f-tool").value = ft;
  document.getElementById("f-type").value = fy;
}

async function loadHistory() {
  const u = document.getElementById("f-user").value, t = document.getElementById("f-tool").value, ty = document.getElementById("f-type").value;
  const qs = new URLSearchParams();
  if (u) qs.set("user_id", u);
  if (t) qs.set("tool_id", t);
  const qe = new URLSearchParams(qs);
  if (ty) qe.set("type", ty);
  const [loans, events] = await Promise.all([get("/api/loans?" + qs), get("/api/events?" + qe)]);
  document.getElementById("loans-table").innerHTML = loans.map((l) =>
    `<tr><td>${toolName(l.tool, l.tool_replaced)}</td><td>${esc(l.borrower)}</td><td>${fmt(l.borrowed_at)}</td>
     <td>${l.open ? '<span class="ev-badge ev-orange">em aberto</span>' : esc(l.returner)}</td>
     <td>${fmt(l.returned_at)}</td><td>${dur(l.minutes)}</td></tr>`
  ).join("") || '<tr><td colspan="6" class="text-muted">Sem empréstimos</td></tr>';
  document.getElementById("events-table").innerHTML = events.map((e) =>
    `<tr><td>${fmt(e.occurred_at)}</td><td>${badge(e.type)}</td><td>${esc(e.user)}</td><td>${e.uid ? `<code>${esc(e.uid)}</code>` : "—"}</td>
     <td>${toolName(e.tool, e.tool_replaced)}</td><td>${esc(e.session_id)}</td></tr>`
  ).join("") || '<tr><td colspan="6" class="text-muted">Sem eventos</td></tr>';
}

// ------------------------------------------------------------ INDICADORES
function chart(id, type, labels, values, title, color = "#2563eb") {
  if (charts[id]) charts[id].destroy();
  charts[id] = new Chart(document.getElementById(id), {
    type,
    data: { labels, datasets: [{ label: title, data: values, backgroundColor: color + "cc", borderColor: color, borderWidth: 2, borderRadius: 6, tension: .3, fill: type === "line", pointRadius: 4 }] },
    options: {
      plugins: { legend: { display: false } },
      scales: { y: { beginAtZero: true, ticks: { precision: 0 }, grid: { color: "#eef2f7" } }, x: { grid: { display: false } } },
    },
  });
}

async function loadMetrics() {
  const m = await get("/api/metrics");
  const k = m.totals;
  const kpi = (v, l, accent = "") => `<div class="col-6 col-md-4 col-xl-2"><div class="kpi-card ${accent}"><div class="kpi-label">${l}</div><div class="kpi-value">${v ?? "—"}</div></div></div>`;
  document.getElementById("kpis").innerHTML =
    kpi(k.loans, "Empréstimos", "accent-blue") + kpi(k.open_loans, "Em aberto", "accent-orange") +
    kpi(k.avg_minutes != null ? dur(k.avg_minutes) : null, "Duração média") + kpi(k.sessions, "Sessões") +
    kpi(k.access_denied, "Acessos negados", "accent-red") + kpi(k.door_timeouts, "Porta aberta demais", "accent-red");
  chart("ch-tool", "bar", Object.keys(m.loans_per_tool), Object.values(m.loans_per_tool), "Empréstimos", "#2563eb");
  chart("ch-user", "bar", Object.keys(m.loans_per_user), Object.values(m.loans_per_user), "Empréstimos", "#0d9488");
  chart("ch-minutes", "bar", Object.keys(m.minutes_out_per_tool), Object.values(m.minutes_out_per_tool), "Minutos", "#ea580c");
  chart("ch-days", "line", Object.keys(m.loans_last_7_days).map((d) => d.slice(8, 10) + "/" + d.slice(5, 7)), Object.values(m.loans_last_7_days), "Empréstimos", "#1e3a5f");
  document.getElementById("prolonged-th").textContent = `(abertos há mais de ${dur(m.prolonged_threshold_minutes)})`;
  document.getElementById("prolonged-table").innerHTML = m.prolonged_loans.map((l) =>
    `<tr><td>${esc(l.tool)}</td><td>${esc(l.borrower)}</td><td>${fmt(l.borrowed_at)}</td><td>${dur(l.minutes)}</td></tr>`
  ).join("") || '<tr><td colspan="4" class="text-muted">Nenhum</td></tr>';
}

// ------------------------------------------------------------ MANUTENÇÃO
let maintCache = [];
async function loadMaintenance() {
  maintCache = await get("/api/maintenance");
  const bar = (val, max, label) => {
    if (max == null) return `<div class="bar-label"><span>${label}</span><span>${val} (sem limite)</span></div>`;
    const pct = Math.min(100, Math.round((val / max) * 100));
    const cls = pct >= 100 ? "bg-danger" : pct >= 75 ? "bg-warning" : "bg-success";
    return `<div class="bar-label"><span>${label}</span><span>${val} / ${max}</span></div>
            <div class="progress"><div class="progress-bar ${cls}" style="width:${pct}%"></div></div>`;
  };
  document.getElementById("maint-cards").innerHTML = maintCache.map((r) => `<div class="col-md-6 col-xl-3">
    <div class="maint-card ${r.needs_maintenance ? "need" : ""}">
      <div class="d-flex justify-content-between align-items-start">
        <div><div class="small text-muted">Posição ${r.position}</div><div class="fw-bold">${esc(r.tool)}</div></div>
        ${r.needs_maintenance ? '<span class="ev-badge ev-red">Manutenção necessária</span>' : '<span class="ev-badge ev-green">OK</span>'}
      </div>
      ${r.reason ? `<div class="small text-danger mt-1">${esc(r.reason)}</div>` : ""}
      ${bar(r.loans_in_cycle, r.max_loans, "Empréstimos no ciclo")}
      ${bar(Math.round(r.minutes_in_cycle), r.max_minutes_out, "Minutos fora no ciclo")}
      <div class="small text-muted mt-2">Ciclo desde: ${r.cycle_start ? fmt(r.cycle_start) : "início"}</div>
      <button class="btn btn-sm btn-outline-primary mt-2 w-100" onclick="confirmMaintenance(${r.tool_id})">Confirmar manutenção</button>
    </div></div>`).join("");
}

function confirmMaintenance(toolId) {
  const r = maintCache.find((x) => x.tool_id === toolId);
  openModal(`Confirmar manutenção — ${esc(r.tool)}`, `
    <p class="small text-muted">Inicia um novo ciclo de contagem a partir de agora. O histórico anterior é mantido.</p>
    <label class="form-label small">Responsável</label><input id="m-admin" class="form-control mb-2">
    <label class="form-label small">Observações (opcional)</label><textarea id="m-notes" class="form-control" rows="2"></textarea>`,
    async () => {
      await send("POST", `/api/maintenance/${toolId}`, {
        admin_name: document.getElementById("m-admin").value || null,
        notes: document.getElementById("m-notes").value || null,
      });
      loadMaintenance();
    });
}

// ------------------------------------------------------------ OCORRÊNCIAS
async function loadOccurrences() {
  const rows = await get("/api/occurrences");
  document.getElementById("occ-table").innerHTML = rows.map((e) =>
    `<tr><td>${fmt(e.occurred_at)}</td><td>${badge(e.type)}</td><td>${e.uid ? `<code>${esc(e.uid)}</code>` : "—"}</td>
     <td>${e.user ? esc(e.user) : e.type === "ACCESS_DENIED" ? '<span class="text-muted">não cadastrado</span>' : "—"}</td><td>${esc(e.session_id)}</td></tr>`
  ).join("") || '<tr><td colspan="5" class="text-muted">Nenhuma ocorrência</td></tr>';
}

// ------------------------------------------------------------ CADASTROS: usuários
let usersCache = [];
async function loadAdmin() {
  usersCache = await get("/api/users");
  document.getElementById("users-table").innerHTML = usersCache.map((u) => `<tr>
    <td>${esc(u.name)}</td><td><code>${esc(u.uid)}</code></td>
    <td><div class="form-check form-switch m-0"><input class="form-check-input" type="checkbox" ${u.authorized ? "checked" : ""} onchange="toggleAuth(${u.id}, this.checked)">
        <span class="small ${u.authorized ? "text-success" : "text-muted"}">${u.authorized ? "liberado" : "bloqueado"}</span></div></td>
    <td class="text-end"><button class="btn btn-sm btn-link" onclick="editUser(${u.id})">editar</button></td>
  </tr>`).join("") || '<tr><td colspan="4" class="text-muted">Nenhum usuário</td></tr>';
  loadUnknown();
  loadToolsAdmin();
}

// cartões negados que ainda não têm cadastro
async function loadUnknown() {
  const { cards } = await get("/api/unknown-cards");
  document.getElementById("unknown-box").innerHTML = cards.length ? `<div class="unknown">
    <h4>Cartões que tentaram abrir e não estão cadastrados</h4>
    ${cards.slice(0, 5).map((c) => `<div class="unknown-item">
      <code>${esc(c.uid)}</code><span class="text-muted">${c.attempts} tentativa(s) · última ${fmt(c.last_seen)}</span>
      <button class="btn btn-sm btn-outline-primary ms-auto" onclick="useUid('${esc(c.uid)}')">Cadastrar</button>
    </div>`).join("")}</div>` : "";
}

function useUid(uid) {
  clearUserForm();
  const inp = document.getElementById("u-uid");
  inp.value = uid;
  inp.classList.remove("input-flash"); void inp.offsetWidth; inp.classList.add("input-flash");
  document.getElementById("u-name").focus();
}

// Modo cadastro: espera um cartão novo ser negado no leitor a partir de agora
let enrollTimer = null;
async function startEnroll() {
  const { server_time } = await get("/api/unknown-cards");   // marco de tempo do servidor
  const started = Date.now();
  document.getElementById("enroll-idle").classList.add("d-none");
  document.getElementById("enroll-wait").classList.remove("d-none");
  document.getElementById("enroll-box").classList.remove("found");
  enrollTimer = setInterval(async () => {
    const left = 60 - Math.round((Date.now() - started) / 1000);
    document.getElementById("enroll-timer").textContent = `(${left} s)`;
    if (left <= 0) return stopEnroll();
    const { cards } = await get("/api/unknown-cards?since=" + encodeURIComponent(server_time));
    if (cards.length) {
      stopEnroll();
      document.getElementById("enroll-box").classList.add("found");
      useUid(cards[0].uid);
    }
  }, 1500);
}
function stopEnroll() {
  clearInterval(enrollTimer);
  document.getElementById("enroll-idle").classList.remove("d-none");
  document.getElementById("enroll-wait").classList.add("d-none");
}

function editUser(id) {
  const u = usersCache.find((x) => x.id === id);
  document.getElementById("u-id").value = u.id;
  document.getElementById("u-name").value = u.name;
  document.getElementById("u-uid").value = u.uid;
  document.getElementById("u-auth").checked = u.authorized;
  document.getElementById("u-save").textContent = "Salvar alterações";
  document.getElementById("u-name").focus();
}
function clearUserForm() {
  ["u-id", "u-name", "u-uid"].forEach((i) => (document.getElementById(i).value = ""));
  document.getElementById("u-auth").checked = true;
  document.getElementById("u-save").textContent = "Salvar usuário";
  document.getElementById("enroll-box").classList.remove("found");
}
async function saveUser(ev) {
  ev.preventDefault();
  const id = document.getElementById("u-id").value;
  const body = {
    name: document.getElementById("u-name").value,
    uid: document.getElementById("u-uid").value,
    authorized: document.getElementById("u-auth").checked,
  };
  try {
    await send(id ? "PUT" : "POST", id ? `/api/users/${id}` : "/api/users", body);
    clearUserForm();
    loadAdmin();
  } catch (e) { alert("Erro: " + e.message); }
}
async function toggleAuth(id, authorized) {
  const u = usersCache.find((x) => x.id === id);
  try {
    await send("PUT", `/api/users/${id}`, { name: u.name, uid: u.uid, authorized, is_admin: u.is_admin });
  } catch (e) { alert("Erro: " + e.message); }
  loadAdmin();
}

// ------------------------------------------------------------ CADASTROS: ferramentas
let toolsCache = [];
let slotsCache = {};
async function loadToolsAdmin() {
  const [all, slots] = await Promise.all([get("/api/tools?all=true"), get("/api/slots")]);
  slotsCache = Object.fromEntries(slots.map((s) => [s.position, s]));
  toolsCache = all.filter((t) => t.active);
  const old = all.filter((t) => !t.active);
  document.getElementById("tools-table").innerHTML = toolsCache.map((t) => `<tr>
    <td class="fw-bold">${t.position}</td>
    <td><input class="form-control form-control-sm" id="t-name-${t.id}" value="${esc(t.name)}"></td>
    <td><input type="number" min="1" class="form-control form-control-sm" style="width:80px" id="t-ml-${t.id}" value="${t.max_loans ?? ""}" placeholder="—"></td>
    <td><input type="number" min="1" class="form-control form-control-sm" style="width:80px" id="t-mm-${t.id}" value="${t.max_minutes_out ?? ""}" placeholder="—"></td>
    <td>${slotSwitch(t.position)}</td>
    <td class="text-end text-nowrap">
      <button class="btn btn-sm btn-primary" onclick="saveTool(${t.id})">Salvar</button>
      <button class="btn btn-sm btn-outline-secondary" onclick="replaceTool(${t.id})">Trocar</button>
    </td></tr>`).join("");
  document.getElementById("old-tools").innerHTML = old.length ? `<h3 class="mt-3">Ferramentas substituídas</h3>
    <table class="table table-sm app-table"><thead><tr><th>Nome</th><th>Saiu do armário em</th></tr></thead><tbody>
    ${old.map((t) => `<tr><td>${esc(t.name)}</td><td>${fmt(t.replaced_at)}</td></tr>`).join("")}</tbody></table>
    <div class="small text-muted">O histórico delas continua no Histórico e nos Indicadores.</div>` : "";
}
// liga/desliga do slot: desativado = o ESP32 não lê a posição nem gera eventos dela
function slotSwitch(pos) {
  const s = slotsCache[pos] || { enabled: true };
  return `<div class="form-check form-switch m-0" title="${s.enabled ? "Slot ativo" : esc(s.reason || "Desativado")}">
    <input class="form-check-input" type="checkbox" ${s.enabled ? "checked" : ""} onchange="toggleSlot(${pos}, this)">
    <span class="small ${s.enabled ? "text-success" : "text-muted"}">${s.enabled ? "ativo" : "desativado"}</span></div>`;
}
function toggleSlot(pos, input) {
  const enable = input.checked;
  input.checked = !enable;   // só muda de verdade depois de confirmar no modal
  openModal(`${enable ? "Reativar" : "Desativar"} slot ${pos}`, `
    <p class="small">${enable
      ? "O ESP32 volta a ler o sensor desta posição e a registrar retiradas e devoluções."
      : "O ESP32 para de ler o sensor desta posição: ela não gera retiradas nem devoluções. Use quando o sensor estiver com defeito ou a posição em manutenção."}
      <br>O armário recebe a mudança em até 15 s.</p>
    ${enable ? "" : '<label class="form-label small">Motivo</label><input id="s-reason" class="form-control mb-2" placeholder="ex.: sensor queimado">'}
    <label class="form-label small">Responsável</label><input id="s-admin" class="form-control">`,
    async () => {
      await send("PATCH", `/api/slots/${pos}`, {
        enabled: enable,
        reason: enable ? null : document.getElementById("s-reason").value || null,
        admin_name: document.getElementById("s-admin").value || null,
      });
      loadToolsAdmin();
      safe(loadStatus)();
    });
}
const num = (v) => (v === "" ? null : Number(v));
async function saveTool(id) {
  const t = toolsCache.find((x) => x.id === id);
  try {
    await send("PUT", `/api/tools/${id}`, {
      name: document.getElementById(`t-name-${id}`).value, position: t.position,
      max_loans: num(document.getElementById(`t-ml-${id}`).value),
      max_minutes_out: num(document.getElementById(`t-mm-${id}`).value),
      active: true,
    });
    loadToolsAdmin();
  } catch (e) { alert("Erro: " + e.message); }
}
function replaceTool(id) {
  const t = toolsCache.find((x) => x.id === id);
  openModal(`Trocar ferramenta da posição ${t.position}`, `
    <p class="small">Sai: <b>${esc(t.name)}</b> — continua no histórico com o nome dela.<br>Entra uma ferramenta nova, com histórico e contagem de manutenção zerados.</p>
    <label class="form-label small">Nome da nova ferramenta</label><input id="r-name" class="form-control mb-2" required>
    <div class="row g-2">
      <div class="col"><label class="form-label small">Máx. empréstimos</label><input id="r-ml" type="number" min="1" class="form-control" value="${t.max_loans ?? ""}"></div>
      <div class="col"><label class="form-label small">Máx. minutos fora</label><input id="r-mm" type="number" min="1" class="form-control" value="${t.max_minutes_out ?? ""}"></div>
    </div>`,
    async () => {
      await send("POST", `/api/tools/${id}/replace`, {
        name: document.getElementById("r-name").value,
        max_loans: num(document.getElementById("r-ml").value),
        max_minutes_out: num(document.getElementById("r-mm").value),
      });
      loadToolsAdmin();
    });
}

// ------------------------------------------------------------ modal genérico
let modal, modalAction;
function openModal(title, html, action) {
  modal ??= new bootstrap.Modal(document.getElementById("app-modal"));
  document.getElementById("modal-title").innerHTML = title;
  document.getElementById("modal-body").innerHTML = html;
  modalAction = action;
  modal.show();
}
document.getElementById("modal-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  try { await modalAction(); modal.hide(); } catch (e) { alert("Erro: " + e.message); }
});

// ------------------------------------------------------------ inicialização
const TAB_LOADERS = {
  "#tab-history": async () => { await fillFilters(); loadHistory(); },
  "#tab-metrics": loadMetrics,
  "#tab-maint": loadMaintenance,
  "#tab-occ": loadOccurrences,
  "#tab-admin": loadAdmin,
};
document.querySelectorAll('button[data-bs-toggle="tab"]').forEach((btn) =>
  btn.addEventListener("shown.bs.tab", (e) => TAB_LOADERS[e.target.dataset.bsTarget]?.())
);

const safe = (fn) => () => fn().catch((e) => console.error(e));
tickClock(); setInterval(tickClock, 1000);
safe(loadStatus)(); setInterval(safe(loadStatus), REFRESH_MS);
safe(loadOccCount)(); setInterval(safe(loadOccCount), 10000);
