"use strict";

const canvas = document.querySelector("#screen");
const context = canvas.getContext("2d");
const cover = document.querySelector("#cover");
const notice = document.querySelector("#notice");
const state = document.querySelector("#state");
const typing = document.querySelector("#typing");
const keyboard = document.querySelector("#keyboard");
const menu = document.querySelector("details");

let field = false;
let session;
let noticeTimer;

function notify(message) {
  notice.textContent = message;
  notice.hidden = false;
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => { notice.hidden = true; }, 3200);
}

function setField(active) {
  field = active;
  keyboard.setAttribute("aria-pressed", String(active));
  if (!active) typing.blur();
}

function showStatus(text, live = false) {
  state.textContent = text;
  state.classList.toggle("live", live);
}

async function request(path, signal, options) {
  const response = await fetch(path, {
    cache: "no-store", mode: "same-origin", redirect: "error", referrerPolicy: "strict-origin", ...options,
    signal: AbortSignal.any([signal, AbortSignal.timeout(10000)]),
  });
  if (!response.ok) throw new Error();
  return response;
}

// Keep at most one frame in flight. Paint a bitmap so no blob URLs or cached
// images of the library account survive navigation.
async function refresh(signal) {
  let nextStatus = 0;
  while (!signal.aborted) {
    const start = performance.now();
    const revision = session.revision;
    try {
      const response = await request("frame", signal);
      const image = await createImageBitmap(await response.blob());
      if (signal.aborted) { image.close(); return; }
      context.drawImage(image, 0, 0);
      image.close();
      cover.hidden = true;
      if (revision === session.revision) {
        setField(response.headers.get("X-Biblo-Input") === "1");
        if (field && session.focus) typing.focus({preventScroll: true});
        session.focus = false;
      }
      if (start >= nextStatus) {
        const status = await (await request("status", signal)).json();
        if (signal.aborted) return;
        if (!status.ready) showStatus("Starter…");
        else if (status.signal) showStatus("Lyd fra GO!", true);
        else if (status.playing) showStatus("Afspiller");
        else showStatus("Klar");
        nextStatus = start + 2000;
      }
    } catch {
      if (signal.aborted) return;
      clearScreen("Prøver at forbinde igen…");
      showStatus("Offline");
      nextStatus = 0;
    }
    await new Promise(resolve => setTimeout(resolve, Math.max(0, 500 - (performance.now() - start))));
  }
}

function clearScreen(message) {
  context.clearRect(0, 0, canvas.width, canvas.height);
  cover.textContent = message;
  cover.hidden = false;
  setField(false);
}

// Send keystrokes in order. Never replay a failed command or show server
// errors that might contain the contents of a field.
function send(command) {
  if (!session) return;
  const current = session;
  const signal = current.controller.signal;
  current.queue = current.queue.then(async () => {
    if (signal.aborted) return;
    const response = await request("control", signal, {
      method: "POST",
      headers: {"Content-Type": "application/json", "X-Biblo": "1"},
      body: JSON.stringify(command),
    });
    const result = await response.json();
    if (!result.ok || result.error) throw new Error();
    current.revision++;
    if (command.action === "click" || command.key === "Tab") current.focus = true;
  }).catch(() => {
    if (!signal.aborted) {
      setField(false);
      notify("Handlingen mislykkedes. Tjek siden, og prøv igen.");
    }
  });
}

document.addEventListener("click", event => {
  const button = event.target.closest("[data-action]");
  if (button) {
    setField(false);
    send({action: button.dataset.action});
  }
  if (!event.target.closest("summary")) menu.open = false;
});

// Mobile browsers may require a second, explicit gesture to show the keyboard.
keyboard.addEventListener("click", () => {
  if (field) typing.focus({preventScroll: true});
  else notify("Tryk først på et tekstfelt i GO!");
});

const keys = new Set(["Enter", "Backspace", "Tab", "ArrowLeft", "ArrowRight",
  "ArrowDown", "ArrowUp", "Escape", "Delete"]);
for (const target of [typing, canvas]) {
  target.addEventListener("keydown", event => {
    if (event.isComposing || !keys.has(event.key) || (target === canvas && event.key === "Tab")) return;
    event.preventDefault();
    send({action: "key", key: event.key});
    if (event.key === "Escape") typing.blur();
  });
}

// Android IMEs may only report deletion if a character precedes the caret.
const sentinel = "\u200b";
typing.addEventListener("focus", () => { typing.value = sentinel; });
typing.addEventListener("blur", () => { typing.value = ""; });
typing.addEventListener("input", event => {
  if (event.isComposing) return;
  const text = typing.value.replace(sentinel, "");
  typing.value = sentinel;
  if (!field) return;
  if (event.inputType === "deleteContentBackward") send({action: "key", key: "Backspace"});
  else if (event.inputType === "deleteContentForward") send({action: "key", key: "Delete"});
  else if (text && location.protocol === "https:" && window.isSecureContext) send({action: "text", text});
  else if (text) notify("Åbn Home Assistant via HTTPS for at skrive i GO!");
});

function point(event) {
  const box = canvas.getBoundingClientRect();
  return {
    x: Math.max(0, Math.min(411, Math.floor((event.clientX - box.left) * 412 / box.width))),
    y: Math.max(0, Math.min(739, Math.floor((event.clientY - box.top) * 740 / box.height))),
  };
}

let drag;
let scrollTimer;
let distance = 0;
function scroll(origin, delta) {
  distance += delta;
  if (scrollTimer) return;
  scrollTimer = setTimeout(() => {
    const dy = Math.max(-2000, Math.min(2000, Math.round(distance)));
    if (dy) send({action: "scroll", x: origin.x, y: origin.y, dy});
    distance = 0;
    scrollTimer = null;
  }, 80);
}

canvas.addEventListener("wheel", event => {
  if (event.ctrlKey || !cover.hidden) return;
  event.preventDefault();
  const unit = [1, 16, 740][event.deltaMode];
  scroll(point(event), event.deltaY * unit);
}, {passive: false});

canvas.addEventListener("pointerdown", event => {
  if (!event.isPrimary || event.button !== 0 || !cover.hidden) return;
  event.preventDefault();
  if (menu.open) { menu.open = false; return; }
  canvas.setPointerCapture(event.pointerId);
  if (!field) canvas.focus({preventScroll: true});
  const origin = point(event);
  drag = {origin, previous: origin.y, moved: false};
});
canvas.addEventListener("pointermove", event => {
  if (!event.isPrimary || !drag) return;
  const {x, y} = point(event);
  if (!drag.moved && Math.hypot(x - drag.origin.x, y - drag.origin.y) < 8) return;
  drag.moved = true;
  scroll(drag.origin, drag.previous - y);
  drag.previous = y;
});
canvas.addEventListener("pointerup", event => {
  if (!event.isPrimary || !drag) return;
  if (!drag.moved && cover.hidden) {
    if (field) typing.focus({preventScroll: true});
    send({action: "click", ...point(event)});
  }
  drag = null;
});
canvas.addEventListener("lostpointercapture", () => { drag = null; });

function stopPolling() {
  session?.controller.abort();
  session = null;
  drag = null;
  clearTimeout(scrollTimer);
  scrollTimer = null;
  distance = 0;
  clearScreen("Åbner Biblo GO!…");
  showStatus("Forbinder…");
}

function startPolling() {
  if (document.hidden || session) return;
  session = {controller: new AbortController(), queue: Promise.resolve(), revision: 0, focus: false};
  refresh(session.controller.signal);
}
document.addEventListener("visibilitychange", () => document.hidden ? stopPolling() : startPolling());
window.addEventListener("pagehide", stopPolling);
window.addEventListener("pageshow", startPolling);
startPolling();
