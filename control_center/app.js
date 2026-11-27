"use strict";

const $ = id => document.getElementById(id);
const api = "/api/v1";
const activePage = location.pathname === "/control/active";
const dateTime = new Intl.DateTimeFormat("ru", { timeZone: "Europe/Kyiv", day: "2-digit", month: "2-digit",
  hour: "2-digit", minute: "2-digit", second: "2-digit" });
let csrf = "", challenge = null, signedIn = false, dataRequest = 0, lastDaily = [];
let clockBase = null, lastRefresh = 0;

function node(tag, value, className) {
  const el = document.createElement(tag);
  if (value !== undefined) el.textContent = value;
  if (className) el.className = className;
  return el;
}

function seconds(value) {
  const total = Math.max(0, Math.floor(value));
  return [Math.floor(total / 3600), String(Math.floor(total / 60) % 60).padStart(2, "0"),
    String(total % 60).padStart(2, "0")].join(":");
}

function notice(id, value = "") {
  $(id).textContent = value;
  $(id).hidden = !value;
}

async function request(path, options = {}) {
  const response = await fetch(api + path, { cache: "no-store", ...options });
  const data = await response.json();
  if (!response.ok) {
    const error = new Error(data.error || "Запрос не выполнен.");
    error.status = response.status;
    throw error;
  }
  return data;
}

function post(path, headers = {}) {
  return request(path, { method: "POST", headers: { "X-WCC-Intent": "control", ...headers } });
}

function applyTheme(value) {
  document.documentElement.dataset.theme = value;
  $("theme").textContent = value === "dark" ? "☀" : "☾";
  if (lastDaily.length && signedIn && !activePage) drawDaily();
}

function signIn(message = "") {
  signedIn = false;
  csrf = "";
  challenge = null;
  clockBase = null;
  lastDaily = [];
  dataRequest++;
  for (const id of ["kpis", "category-chart", "source-chart", "employee-chart", "active-rows"]) $(id).replaceChildren();
  options("employee", [], "Все сотрудники");
  options("task", [], "Все процессы");
  $("daily-chart").getContext("2d").clearRect(0, 0, $("daily-chart").width, $("daily-chart").height);
  $("charts").hidden = true;
  $("shell").hidden = true;
  $("login").hidden = false;
  $("challenge").hidden = true;
  $("telegram-link").removeAttribute("href");
  $("login-start").disabled = false;
  notice("login-status", message);
}

function openPanel(value) {
  csrf = value;
  signedIn = true;
  challenge = null;
  $("telegram-link").removeAttribute("href");
  $("challenge").hidden = true;
  $("login").hidden = true;
  $("shell").hidden = false;
  $("overview").hidden = activePage;
  $("active").hidden = !activePage;
  $("nav-" + (activePage ? "active" : "overview")).setAttribute("aria-current", "page");
  $("breadcrumb").textContent = activePage ? "Активные работы" : "Обзор";
  $("heading").textContent = activePage ? "Активные работы" : "Обзор склада";
  $("subtitle").textContent = activePage ? "Открытые таймеры и состояние текущих работ."
    : "Дополнительные работы и перерывы за выбранный период.";
  refresh();
}

async function pollLogin(current) {
  if (challenge !== current) return;
  try {
    const result = await post("/panel/exchange", { "X-WCC-Challenge": current.challenge, "X-WCC-CSRF": current.csrf });
    if (challenge !== current) return;
    if (result.csrf) {
      openPanel(result.csrf);
      return;
    }
    setTimeout(() => pollLogin(current), 5000);
  } catch (error) {
    if (challenge !== current) return;
    if (error.status === 503) {
      notice("login-status", "Проверка доступа временно недоступна. Повторяем запрос.");
      setTimeout(() => pollLogin(current), 5000);
    } else {
      signIn(error.message);
    }
  }
}

$("login-start").addEventListener("click", async () => {
  $("login-start").disabled = true;
  notice("login-status");
  try {
    challenge = await post("/panel/login");
    $("verify-code").textContent = challenge.code;
    $("telegram-link").href = challenge.url;
    $("challenge").hidden = false;
    pollLogin(challenge);
  } catch (error) {
    signIn(error.message);
  }
});

$("logout").addEventListener("click", async () => {
  try {
    await post("/panel/logout", { "X-WCC-CSRF": csrf });
    location.replace("/control");
  } catch (error) {
    notice("data-status", error.message);
  }
});

function bars(id, values, format) {
  const max = Math.max(1, ...values.map(row => row[1]));
  $(id).replaceChildren();
  if (!values.length || !values.some(row => row[1] > 0)) {
    $(id).append(node("p", "За период нет данных.", "chart-empty"));
    return;
  }
  for (const [name, value] of values) {
    const entry = node("div"), label = node("div", undefined, "bar-label"), meter = node("meter");
    label.append(node("span", name), node("strong", format(value)));
    meter.min = 0;
    meter.max = max;
    meter.value = value;
    meter.setAttribute("aria-label", `${name}: ${format(value)}`);
    entry.append(label, meter);
    $(id).append(entry);
  }
}

function drawDaily() {
  const canvas = $("daily-chart");
  const lines = lastDaily;
  const hasData = lines.some(row => row[1] > 0);
  canvas.hidden = !hasData;
  $("daily-empty").hidden = hasData;
  if (!hasData) return;
  const width = canvas.clientWidth, height = canvas.clientHeight, dpr = window.devicePixelRatio || 1;
  if (!width || !height) return;
  canvas.width = width * dpr;
  canvas.height = height * dpr;
  const context = canvas.getContext("2d");
  context.scale(dpr, dpr);
  const palette = getComputedStyle(document.documentElement);
  const left = 34, right = width - 10, top = 12, bottom = height - 26;
  const peak = Math.max(3600, Math.ceil(Math.max(...lines.map(row => row[1])) / 3600) * 3600);
  const x = i => lines.length === 1 ? (left + right) / 2 : left + (right - left) * i / (lines.length - 1);
  const y = number => bottom - (bottom - top) * number / peak;
  context.font = "11px system-ui";
  context.fillStyle = palette.getPropertyValue("--sub");
  context.strokeStyle = palette.getPropertyValue("--line");
  for (const fraction of [0, .5, 1]) {
    const h = y(peak * fraction);
    context.beginPath(); context.moveTo(left, h); context.lineTo(right, h); context.stroke();
    context.fillText(`${peak * fraction / 3600}ч`, 0, h + 3);
  }
  const labels = new Set([0, Math.floor((lines.length - 1) / 2), lines.length - 1]);
  for (const i of labels) {
    const day = lines[i][0];
    context.fillText(`${day.slice(8)}.${day.slice(5, 7)}`, Math.min(Math.max(0, x(i) - 12), width - 32), height - 5);
  }
  context.beginPath();
  lines.forEach(([, duration], i) => i === 0 ? context.moveTo(x(i), y(duration)) : context.lineTo(x(i), y(duration)));
  context.strokeStyle = palette.getPropertyValue("--accent");
  context.lineWidth = 2;
  context.stroke();
  if (lines.length <= 31) {
    context.fillStyle = palette.getPropertyValue("--accent");
    for (const [i, [, duration]] of lines.entries()) {
      context.beginPath(); context.arc(x(i), y(duration), 3, 0, 2 * Math.PI); context.fill();
    }
  }
  canvas.setAttribute("aria-label", "Дополнительные работы по дням. " +
    lines.filter(row => row[1]).map(([day, duration]) => day + " " + seconds(duration)).join(", "));
}

function renderDashboard(data) {
  const metrics = [
    ["Активные сотрудники в справочнике", data.registered], ["Сотрудники с работами", data.withWork],
    ["Активные таймеры сейчас", data.active], ["Дополнительные работы", seconds(data.workSeconds), true],
    ["Короткие обеды", seconds(data.lunchSeconds)], ["Ручные записи", data.manual],
    ["Записи по таймеру", data.timer], ["Требуют проверки", data.review],
  ];
  $("kpis").replaceChildren(...metrics.map(([name, value, emphasize]) => {
    const tile = node("div", undefined, "metric" + (emphasize ? " emphasis" : ""));
    tile.append(node("span", name), node("strong", value));
    return tile;
  }));
  $("range-label").textContent = data.from === data.to ? data.from : `${data.from} — ${data.to}`;
  $("legacy").textContent = `История «Лист1» · ${data.legacyCount} отдельных записей. На этом экране итоги рассчитаны по WorkLogs.`;
  bars("category-chart", data.categories, seconds);
  bars("employee-chart", data.employees, seconds);
  bars("source-chart", data.sources.map(([label, value]) => [label === "MANUAL" ? "Ручной ввод" : "Таймер", value]), String);
  $("charts").hidden = false;
  lastDaily = data.days;
  drawDaily();
}

function options(id, rows, placeholder) {
  const field = $(id), value = field.value;
  field.replaceChildren(new Option(placeholder, ""), ...rows.map(([key, label]) => new Option(label, key)));
  if (rows.some(([key]) => key === value)) field.value = value;
}

function updateClocks() {
  if (!clockBase || !signedIn) return;
  const now = clockBase.remote + (clockBase.ticking ? performance.now() - clockBase.local : 0);
  document.querySelectorAll(".elapsed").forEach(cell => {
    cell.textContent = seconds((now - Number(cell.dataset.start)) / 1000);
  });
}

function renderActive(data) {
  options("employee", data.employees, "Все сотрудники");
  options("task", data.tasks, "Все процессы");
  $("active-count").textContent = data.rows.length;
  $("active-empty").hidden = data.rows.length > 0;
  const columns = ["Сотрудник", "Процесс", "Начало", "Длительность", "Статус"];
  const rows = data.rows.map(item => {
    const tr = node("tr");
    const state = item.status === "SYNC_PENDING" ? "Ожидает синхронизации" :
      item.flags.map(flag => flag === "long" ? "Длительная" : "После смены").join(" · ") || "Активна";
    const start = new Date(item.startedAt);
    const values = [item.employee, item.task, dateTime.format(start), "", ""];
    values.forEach((value, i) => {
      const td = node("td", value);
      td.dataset.label = columns[i];
      if (i === 3 && item.status !== "SYNC_PENDING") {
        td.className = "elapsed";
        td.dataset.start = start.getTime();
      } else if (i === 3) td.textContent = "—";
      if (i === 4) td.append(node("span", state, "pill" + (state === "Активна" ? "" : " warn")));
      tr.append(td);
    });
    return tr;
  });
  $("active-rows").replaceChildren(...rows);
  clockBase = { remote: Date.parse(data.serverTime), local: performance.now(), ticking: !data.stale };
  updateClocks();
}

async function refresh() {
  if (!signedIn) return;
  const current = ++dataRequest;
  lastRefresh = Date.now();
  const query = new URLSearchParams();
  if (activePage) {
    query.set("employee", $("employee").value);
    query.set("task", $("task").value);
  } else {
    query.set("period", $("period").value);
    if ($("period").value === "custom") {
      query.set("from", $("date-from").value);
      query.set("to", $("date-to").value);
    }
  }
  try {
    const data = await request((activePage ? "/active-sessions?" : "/dashboard?") + query);
    if (current !== dataRequest) return;
    (activePage ? renderActive : renderDashboard)(data);
    $("freshness").textContent = "Данные на " + dateTime.format(new Date(data.updatedAt));
    notice("data-status", data.stale ? "Данные устарели. Не удалось обновить Google Sheets." : "");
  } catch (error) {
    if (current !== dataRequest) return;
    if (error.status === 401 || error.status === 403) signIn(error.message);
    else {
      if (clockBase?.ticking) {
        clockBase.remote += performance.now() - clockBase.local;
        clockBase.ticking = false;
      }
      notice("data-status", error.message + " Показанные ранее данные не обновлены.");
    }
  }
}

$("period").addEventListener("change", () => {
  $("date-range").hidden = $("period").value !== "custom";
  if ($("date-range").hidden) refresh();
});
$("period-form").addEventListener("submit", event => { event.preventDefault(); refresh(); });
for (const id of ["employee", "task"]) $(id).addEventListener("change", refresh);
$("refresh").addEventListener("click", refresh);
$("theme").addEventListener("click", () => {
  const value = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  applyTheme(value);
  try { localStorage.setItem("warehouse-theme", value); } catch { /* Theme is optional. */ }
});
try { applyTheme(localStorage.getItem("warehouse-theme") === "light" ? "light" : "dark"); } catch { applyTheme("dark"); }
if (activePage) {
  setInterval(() => { if (!document.hidden) updateClocks(); }, 1000);
  setInterval(() => { if (!document.hidden && Date.now() - lastRefresh >= 44000) refresh(); }, 45000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden && Date.now() - lastRefresh >= 45000) refresh(); });
} else {
  window.addEventListener("resize", () => { if (signedIn && lastDaily.length) drawDaily(); });
}
request("/panel/session").then(data => openPanel(data.csrf)).catch(error => signIn(error.status === 401 ? "" : error.message));
