"use strict";

const telegram = window.Telegram?.WebApp;
const draft = new URLSearchParams(location.search).get("draft");
const canSubmit = Boolean(draft && telegram?.platform && telegram.platform !== "unknown");
const save = document.querySelector("#save");
const status = document.querySelector("#status");
let submitted = false;

function setupWheel(id, maximum) {
  const element = document.getElementById(id);
  const options = element.querySelector(".options");
  const items = [];
  for (let value = 0; value <= maximum; value += 1) {
    const item = document.createElement("div");
    item.className = "option";
    item.textContent = String(value).padStart(2, "0");
    item.dataset.value = value;
    options.append(item);
    items.push(item);
  }

  const rowHeight = () => items[0].offsetHeight;
  const selected = () => Math.max(0, Math.min(maximum, Math.round(element.scrollTop / rowHeight())));
  let highlighted;
  function render() {
    const value = selected();
    if (highlighted !== value) {
      items[highlighted]?.classList.remove("selected");
      items[value].classList.add("selected");
      element.setAttribute("aria-valuenow", String(value));
      highlighted = value;
    }
    return value;
  }
  function pick(value) {
    element.scrollTop = Math.max(0, Math.min(maximum, value)) * rowHeight();
    update();
  }
  element.addEventListener("scroll", update, { passive: true });
  element.addEventListener("click", (event) => {
    const item = event.target.closest(".option");
    if (item) pick(Number(item.dataset.value));
  });
  element.addEventListener("keydown", (event) => {
    const target = { ArrowUp: selected() + 1, ArrowDown: selected() - 1, Home: 0, End: maximum }[event.key];
    if (target === undefined) return;
    event.preventDefault();
    pick(target);
  });
  return render;
}

const getHours = setupWheel("hours", 23);
const getMinutes = setupWheel("minutes", 59);

function update() {
  const hours = getHours();
  const minutes = getMinutes();
  save.disabled = submitted || !canSubmit || hours + minutes === 0;
  save.textContent = hours + minutes ? `Сохранить · ${hours} ч ${minutes} мин` : "Сохранить";
}

save.addEventListener("click", () => {
  update();
  if (save.disabled) return;
  submitted = true;
  save.disabled = true;
  try {
    telegram.sendData(JSON.stringify({ draft, hours: getHours(), minutes: getMinutes() }));
  } catch {
    submitted = false;
    status.textContent = "Не удалось отправить время. Вернись в чат и попробуй ещё раз.";
    status.hidden = false;
    update();
  }
});

if (!canSubmit) {
  status.textContent = "Открой этот экран кнопкой «Часы и минуты» в чате с ботом.";
  status.hidden = false;
}
telegram?.ready();
telegram?.expand();
update();
