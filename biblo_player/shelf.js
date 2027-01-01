"use strict";

const $ = selector => document.querySelector(selector);
const speakers = new Speakers();
// The address decides the profile, also before the first reply.
speakers.profile = Number(location.pathname.split("/").at(-2));
const errors = {
  login: "Log ind for at se dine lån.",
  busy: "Et andet login er i gang. Prøv igen om lidt.",
  search: "Søgningen mislykkedes. Prøv igen.",
  library: "Kunne ikke hente dine lån. Prøv at opdatere listen.",
  unmatched: "GO! viser lån, som ikke kunne genkendes. Prøv at opdatere listen.",
  unavailable: "Kunne ikke åbne lånet. Opdatér dine lån, og prøv igen.",
  session: "GO! afventer en bekræftelse. Kontakt biblioteket, hvis problemet fortsætter.",
  refresh: "Opdatér listen, og vælg bogen igen.",
  preview: "GO! kunne ikke afspille lydprøven.",
  player: "Kunne ikke starte afspilleren. Prøv igen.",
  speaker: "Højttaleren er ikke tilgængelig. Vælg en anden.",
  volume: "Kunne ikke bekræfte lydstyrken. Tjek højttaleren, før du starter bogen.",
  pause: "Bogen er sat på pause. Højttaleren bekræftede ikke pausen.",
  resume: "Kunne ikke bekræfte afspilningen. Tjek højttaleren, før du prøver igen.",
  group: "Højttaleren er i en gruppe. Tjek Music Assistant.",
  other: "En anden højttaler bruger stadig Biblo GO! Stop den, og prøv igen.",
  restore: "Kunne ikke finde det gemte sted. Tryk på bogen igen.",
  position: "Kunne ikke flytte afspilningen. Prøv igen.",
  changed: "Afspilleren har ændret sig. Prøv igen.",
  save: "Kunne ikke gemme det nye sted. Afspilningen er sat på pause.",
  ended: "Lånet er udløbet. Lån bogen igen på GO!",
  refused: "GO! afviser at afspille her. Lyt i GO!s egen app.",
  offline: "Ingen forbindelse til Biblo GO! Prøv igen.",
};
let points = {}, books = [], results = [], nextPage = null, searchMode = false, query = "";
let libraryError = "", libraryRead = 0, fetching = false, searching = false, command = null;
let poll, searchDelay, searchController, lastState, revision = 0, notifyTimer;
let fastUntil = 0;

const compact = matchMedia("(max-width:600px)");
function layoutVolume() {
  const row = $("#volume");
  const popup = compact.matches && !$("footer").classList.contains("volume-only") && "popover" in row;
  $("#sound").hidden = !popup;
  row.toggleAttribute("popover", popup);
}
compact.addEventListener("change", layoutVolume);

const volume = new Volume(speakers, () => (!command || command.action === "seek") &&
  !lastState?.loading && !$("footer").hidden,
  level => {
    const row = $("#volume"), slider = $("#level"), output = $("#volume output");
    const disabled = level === null;
    // Keep a confirmed reading during transport commands without accepting input.
    if (disabled && (command || lastState?.loading)) level = speakers.volumeTarget?.level ?? null;
    const label = level === null ? "—" : level + " %";
    const name = speakers.id ? "Lydstyrke · " + speakers.name : "Lydstyrke";
    if (slider.disabled === disabled && output.value === label &&
        slider.valueAsNumber === (level ?? 0) && row.getAttribute("aria-label") === name) return;
    row.setAttribute("aria-label", name);
    $("#sound small").textContent = label;
    $("#sound").setAttribute("aria-label", name + ", " + label);
    slider.disabled = disabled;
    slider.value = level ?? 0;
    slider.setAttribute("aria-valuetext", level === null ? "Ikke tilgængelig" : label);
    output.value = label;
    $("#quieter").disabled = disabled || level === 0;
    $("#louder").disabled = disabled || level === 100;
  }, () => notice("Kunne ikke ændre lydstyrken. Tjek højttaleren."));
$("#quieter").onclick = () => volume.step(-1);
$("#louder").onclick = () => volume.step(1);
$("#level").oninput = event => volume.set(event.target.valueAsNumber);
// Track external changes from the HA frontend's local state, without polling HA.
setInterval(() => { if (!document.hidden) volume.refresh(); }, 400);
window.addEventListener("pagehide", () => volume.close());
window.addEventListener("blur", () => {
  if (volume.android && !window.parent.document.hasFocus()) volume.close();
});

async function api(path, body, signal) {
  const timeout = AbortSignal.timeout(path.startsWith("books") ? 50000 : 70000);
  const options = {cache:"no-store", mode:"same-origin", redirect:"error",
    signal: signal ? AbortSignal.any([timeout, signal]) : timeout};
  if (body) {
    options.method = "POST";
    // Firefox otherwise sends Origin: null under our no-referrer policy.
    // Send only the site origin, never the private ingress path.
    if (path.endsWith("login")) {
      options.referrerPolicy = "strict-origin";
      if (body.action === "cancel") options.keepalive = true;
    }
    options.headers = {"Content-Type":"application/json","X-Biblo":"1"};
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  const data = await response.json();
  if (path === "status" && response.status === 410 && data.error === "retired")
    location.replace("../");
  if (!response.ok || data.error) throw new Error(data.error || "offline");
  return data;
}

function notice(message, login = false) {
  clearTimeout(notifyTimer);
  $("#notice span").textContent = message;
  $("#notice-login").hidden = !login;
  $("#notice").hidden = false;
  notifyTimer = setTimeout(() => { $("#notice").hidden = true; }, 7500);
}
function report(error) {
  if (error.message !== "cancel") notice(errors[error.message] || errors.offline, error.message === "login");
}
$("#notice-login").onclick = () => openLogin();
$("#notice-close").onclick = () => { $("#notice").hidden = true; };

// Who is signed in where. Every profile can be signed in and out from here.
const accounts = $("#accounts"), accountsStatus = $("#accounts-status");
let accountsRead = 0, loggingOut = false;
function showAccounts() {
  accountsStatus.textContent = "";
  $("#manage").hidden = !speakers.hass?.user?.is_admin;
  accounts.showModal();
  refreshAccounts();
}
async function refreshAccounts() {
  const read = ++accountsRead, rows = $("#logins").children;
  try {
    const list = (await api("../accounts")).accounts;
    if (read !== accountsRead) return;
    const focused = [...rows].findIndex(row => row.contains(document.activeElement));
    $("#logins").replaceChildren(...list.map(accountRow));
    rows[focused]?.querySelector("button").focus();
  } catch {
    if (read === accountsRead) accountsStatus.textContent = errors.offline;
  }
}
function accountRow({id, name, signedIn, account}) {
  const row = document.createElement("div"), meta = document.createElement("span");
  const title = document.createElement("strong"), user = document.createElement("span");
  const button = document.createElement("button");
  row.className = "room";
  meta.className = "meta";
  title.textContent = name;
  user.textContent = account || (signedIn ? "Logget ind" : "Ikke logget ind");
  button.textContent = signedIn ? "Log ud" : "Log ind";
  button.className = signedIn ? "sign-out" : "sign-in";
  button.setAttribute("aria-label", button.textContent + " · " + name);
  button.disabled = loggingOut;
  button.onclick = () => signedIn ? logout(id) : openLogin(id, name);
  meta.append(title, user);
  row.append(meta, button);
  return row;
}
function signedOut() {
  // Supersede any loan list already on its way to this phone.
  ++libraryRead;
  fetching = false;
  books = [];
  points = {};
  libraryError = "login";
  render();
}
async function logout(id) {
  if (loggingOut) return;
  loggingOut = true;
  const own = id === speakers.profile, before = revision;
  if (own) clearTimeout(poll);
  accountsStatus.textContent = "Logger ud…";
  for (const button of $("#logins").querySelectorAll("button")) button.disabled = true;
  const reply = await loginRequest(id, {action:"logout"}).catch(() => ({}));
  loggingOut = false;
  // Only release the speaker when the server actually closed the player.
  if (reply.stopped && !own) stopOther(id).catch(() => {});
  if (reply.stopped && own && before === revision) {
    const seq = ++revision;
    command = null;
    speakers.stop(() => seq === revision).catch(() => {});
  }
  if (own && reply.state === "signed-out") {
    signedOut();
    navigate("#laan");
  }
  const save = reply.saveError ? "Pladsen i bogen blev ikke gemt." : "";
  const failed = reply.state === "signed-out" ? "" : reply.state === "busy" ? errors.busy :
    reply.state ? "Kunne ikke logge ud. Prøv igen." : errors.offline;
  const message = [save, failed].filter(Boolean).join(" ");
  accountsStatus.textContent = message;
  if (accounts.open) refreshAccounts();
  else if (message) notice(message);
  if (own) sync();
}
async function stopOther(id) {
  const room = (await roomList()).find(({profile}) => profile === id);
  const other = new Speakers();
  other.configure(room);
  other.id = other.connected;
  await other.stop(() => true);
}
$(".account").onclick = () => showAccounts();

// One explicit submission. The ticket only identifies this user's hidden
// form. A closed or superseded dialog must never submit a late response.
const account = $("#account"), signin = $("#signin"), borrower = $("#borrower"), pin = $("#pin");
const loginButton = $("#signin [type=submit]");
if (location.protocol === "http:") {
  $("#privacy").textContent += " Med HTTP sendes de ukrypteret til Home Assistant.";
}
let attempt;
const loginRequest = (id, body) => api("../" + id + "/login", body);
function hidePin(hidden) {
  pin.type = hidden ? "password" : "text";
  $("#reveal").textContent = hidden ? "Vis" : "Skjul";
  $("#reveal").setAttribute("aria-label", hidden ? "Vis pinkode" : "Skjul pinkode");
}
function clearLogin() {
  signin.reset();
  hidePin(true);
  loginButton.disabled = true;
}
function cancelLogin(current) {
  if (!current?.ticket) return;
  const ticket = current.ticket;
  current.ticket = null;
  loginRequest(current.id, {action:"cancel", ticket}).catch(() => {});
}
function dismissLogin() {
  const previous = attempt;
  attempt = null;
  clearLogin();
  cancelLogin(previous);
}
function loginMessage(message) {
  clearLogin();
  signin.hidden = true;
  $("#branch").textContent = message;
  $("#retry-login").hidden = false;
}
function loginDone(current) {
  const own = current.id === speakers.profile;
  if (current === attempt) {
    account.close();
    if (own) navigate("#laan");
  }
  if (own) library(false, true);
  if (accounts.open) refreshAccounts();
}
async function openLogin(id = speakers.profile, name = profileName(id)) {
  const current = attempt = {id, name};
  $("#notice").hidden = true;
  clearLogin();
  $("#retry-login").hidden = true;
  signin.hidden = false;
  $("#account-title").textContent = name ? "Log ind · " + name : "Log ind";
  $("#branch").textContent = "Henter bibliotek…";
  if (!account.open) account.showModal();
  borrower.focus();
  try {
    const reply = await loginRequest(id, {action:"prepare"});
    if (reply.state === "ready") current.ticket = reply.ticket;
    if (attempt !== current || !account.open) return cancelLogin(current);
    if (reply.state === "signed-in") loginDone(current);
    else if (current.ticket) {
      $("#branch").textContent = reply.library;
      loginButton.disabled = false;
    } else loginMessage(reply.state === "busy" ? errors.busy : "Kunne ikke hente Bibliotekslogin. Prøv igen om lidt.");
  } catch {
    if (attempt === current) loginMessage(errors.offline);
  }
}
$("#retry-login").onclick = () => openLogin(attempt.id, attempt.name);
$("#library-action").onclick = () => {
  if (libraryError === "login") openLogin();
  else library(true);
};
$("#reveal").onclick = () => hidePin(pin.type !== "password");
account.onclose = () => { if (!account.open) dismissLogin(); };
window.addEventListener("pagehide", () => { dismissLogin(); account.close(); });
signin.onsubmit = async event => {
  event.preventDefault();
  const current = attempt;
  if (!current?.ticket || loginButton.disabled || !signin.reportValidity()) return;
  const ticket = current.ticket;
  current.ticket = null;
  const result = loginRequest(current.id, {action:"submit", ticket, user:borrower.value, pin:pin.value, remember:true});
  clearLogin();
  signin.hidden = true;
  $("#branch").textContent = "Logger ind…";
  const reply = await result.catch(() => ({}));
  if (reply.state === "signed-in") loginDone(current);
  else if (attempt === current) {
    loginMessage(reply.state === "expired" ? "Login er udløbet. Prøv igen." :
      "Login kunne ikke bekræftes. Tjek dine oplysninger, og prøv igen.");
  }
};

function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const use = document.createElementNS(svg.namespaceURI, "use");
  use.setAttribute("href", "#i-" + name);
  svg.append(use);
  return svg;
}

function cover(book) {
  if (!book?.cover) return icon("phones");
  const image = new Image();
  image.loading = "lazy";
  image.alt = "";
  image.referrerPolicy = "no-referrer";
  image.onerror = () => image.replaceWith(icon("phones"));
  image.src = book.cover;
  return image;
}

let editingQueue = false;
const choice = $("#book-choice");
const queueIndex = id => (lastState?.queue || []).findIndex(book => book.id === id);
const cancelQueueDrag = queueControls($("#queue ol"), (id, target) => editQueue("move", id, target));

function selectLoan(book) {
  if (command || editingQueue || lastState?.loading) return;
  if (!lastState && speakers.connected) return notice("Henter afspilning… Prøv igen om lidt.");
  if (!lastState?.canQueue || lastState.book.id === book.id) return play("loan", book);
  const timeline = lastState.timelineId, index = queueIndex(book.id);
  $("#selected-title").textContent = book.title;
  const add = $("#enqueue");
  add.disabled = index >= 0;
  if (add.disabled) add.replaceChildren(icon("check"), "Allerede tilføjet til kø");
  else add.replaceChildren(icon("add"), "Føj til kø");
  add.onclick = () => {
    choice.close();
    editQueue("add", book.id);
  };
  $("#play-now").onclick = () => {
    choice.close();
    play("loan", book, {fromTimeline:timeline});
  };
  choice.showModal();
  // Never focus Play now by default when the queue action is disabled.
  if (add.disabled) choice.querySelector("form button").focus();
}

function showQueue() {
  cancelQueueDrag();
  const items = lastState?.queue || [];
  $("#show-queue small").textContent = items.length;
  $("#show-queue small").hidden = !items.length;
  if ($("#queue").hidden) return;
  const list = $("#queue ol");
  // Keep the remaining rows under the finger even at the bottom of a long queue.
  list.style.minHeight = scrollY && items.length ? list.offsetHeight + "px" : "";
  const retry = $("#retry-queue");
  retry.hidden = !lastState?.queueError || !items.length;
  if (!retry.hidden) {
    const next = books.find(book => book.id === items[0].id);
    retry.disabled = fetching || lastState.loading;
    retry.textContent = next ? "Afspil næste bog" : "Opdatér lån";
    retry.onclick = () => next ? play("loan", next, {fromTimeline:lastState.timelineId}) : library(true);
  }
  const loans = $("#mine").textContent;
  $("#queue p").textContent = lastState?.queueError ? "Den næste bog kunne ikke starte automatisk." :
    items.length ? "" : lastState?.canQueue ? "Køen er tom. Tryk på en anden bog under " + loans + ", og vælg Føj til kø." :
    "Køen er tom. Start en bog under " + loans + ", og vælg derefter en anden bog til køen.";
  const rows = items.map(({id, title}, index) => {
    const row = document.createElement("li"), name = document.createElement("strong");
    row.dataset.id = id;
    name.textContent = title;
    const handle = document.createElement("button"), remove = document.createElement("button");
    handle.append(icon("grip"));
    handle.dataset.action = "move";
    handle.title = "Træk for at flytte";
    handle.setAttribute("aria-label", "Flyt · " + title);
    handle.setAttribute("aria-description", "Plads " + (index + 1) + " af " + items.length +
      ". Brug pil op eller ned for at flytte bogen.");
    handle.disabled = items.length < 2 || lastState.loading;
    remove.append(icon("remove"));
    remove.dataset.action = "remove";
    remove.setAttribute("aria-label", "Fjern fra kø · " + title);
    remove.disabled = lastState.loading;
    remove.onclick = () => editQueue("remove", id);
    row.append(handle, cover(books.find(book => book.id === id)), name, remove);
    return row;
  });
  list.replaceChildren(...rows);
}

window.addEventListener("scroll", () => {
  if (!scrollY) $("#queue ol").style.minHeight = "";
}, {passive:true});

async function editQueue(action, id, target) {
  if (editingQueue || command) return;
  cancelQueueDrag();
  const queue = $("#queue"), index = queueIndex(id);
  const focused = queue.contains(document.activeElement);
  const keyboard = focused && document.activeElement.matches(":focus-visible");
  editingQueue = queue.disabled = true;
  const version = lastState.queueVersion, timelineId = lastState.timelineId;
  try {
    if (action === "move") {
      // Keep the dropped book in place while the server confirms the new order.
      const list = $("#queue ol"), row = list.children[index];
      if (row?.dataset.id !== id) throw new Error("changed");
      list.insertBefore(row, list.children[target + (target > index ? 1 : 0)] || null);
    }
    const result = await api("queue", {action, id, target, timelineId, version});
    if (lastState.queueVersion === version && lastState.timelineId === timelineId) {
      update({...lastState, ...result});
    } else if (action === "move") {
      showQueue();
      sync();
    }
    if (action === "add" && lastState.timelineId === timelineId &&
        lastState.queueVersion === result.queueVersion && queueIndex(id) >= 0)
      notice("Føjet til køen · Nr. " + (queueIndex(id) + 1));
  } catch (error) {
    if (action === "move") showQueue();
    report(error);
    sync();
  } finally {
    editingQueue = false;
    queue.disabled = !!(command || lastState.loading);
    if (focused && !queue.hidden && document.activeElement === document.body) {
      const rows = $("#queue ol").children;
      const row = rows[queueIndex(id)] || rows[Math.min(index, rows.length - 1)];
      const control = row?.querySelector('[data-action="' + action + '"]:enabled') ||
        row?.querySelector("button:enabled") || $("#show-queue");
      control.focus({preventScroll:true});
      if (keyboard && action === "move") row?.scrollIntoView({block:"nearest"});
    }
  }
}

// Keep the card of a book as long as the book looks the same. Its cover never loads twice.
const cards = new Map();
function cardFor(book, preview) {
  const key = (preview ? "preview " : "loan ") + book.id, seen = JSON.stringify(book);
  if (cards.get(key)?.seen !== seen) cards.set(key, {seen, card:makeCard(book, preview)});
  return cards.get(key).card;
}

function makeCard(book, preview) {
  const card = $("#card").content.firstElementChild.cloneNode(true);
  const listen = card.querySelector(".listen");
  card.dataset.id = book.id;
  card.dataset.kind = preview ? "preview" : "loan";
  card.querySelector("strong").textContent = book.title;
  card.querySelector(".author").textContent = book.author.replace(/\s*\(f\. [\d-]+\)/g, "");
  card.querySelector(".cover").prepend(cover(book));
  if (!preview) {
    const saved = document.createElement("span");
    saved.className = "saved";
    const restart = card.querySelector(".restart");
    restart.before(saved);
    restart.hidden = false;
    restart.setAttribute("aria-label", "Start forfra · " + book.title);
    restart.onclick = () => restartBook(book);
    showPoint(card);
  }
  card.querySelector(".options").hidden = !preview;
  card.querySelector("a").href = book.url;
  listen.onclick = card.querySelector(".options button").onclick = () => {
    if (card.classList.contains("current") && lastState?.finished) play("restart", lastState.book);
    else if (card.classList.contains("current") && lastState?.playing) run("pause");
    else if (preview) play("preview", book);
    else selectLoan(book);
  };
  return card;
}

function showPoint(card) {
  const saved = card.querySelector(".saved");
  if (!saved) return;
  const point = points[card.dataset.id];
  saved.hidden = !point || point.position < 1;
  saved.textContent = saved.hidden ? "" : "Fortsæt fra " + timeLabel(point.position);
}

function markPlaying() {
  for (const card of $("#cards").children) {
    const current = !!lastState?.loaded && lastState.book?.id === card.dataset.id &&
      lastState.book.sample === (card.dataset.kind === "preview");
    const pause = current && lastState.playing;
    // The local checkpoint can be ahead of the sound coming from the Nest.
    // Only offer it as a place to resume when the book isn't playing.
    const saved = card.querySelector(".saved");
    if (saved) {
      showPoint(card);
      if (pause) saved.hidden = true;
    }
    const index = saved ? queueIndex(card.dataset.id) : -1;
    const queued = card.querySelector(".queued");
    queued.hidden = index < 0;
    queued.textContent = index < 0 ? "" : "Nr. " + (index + 1);
    const replay = current && lastState.finished;
    card.classList.toggle("current", current);
    const choose = saved && !current && lastState?.canQueue;
    const action = choose ? (index < 0 ? "Vælg" : "Nr. " + (index + 1) + " i kø")
      : replay ? "Afspil igen" : pause ? "Pause" : card.dataset.kind === "preview" ? "Prøvelyt" : "Afspil";
    card.querySelector(".listen").setAttribute("aria-label", action + " · " + card.querySelector("strong").textContent);
    card.querySelector(".options button").textContent = replay ? "Afspil igen" : pause ? "Pause" : "Prøvelyt";
    card.querySelector(".badge use")
      .setAttribute("href", replay ? "#i-replay" : pause ? "#i-pause" : "#i-play");
  }
}

function render() {
  const list = searchMode ? results : books;
  const mine = new Set(books.map(b => b.id));
  const shown = list.map(book => cardFor(book, searchMode && !mine.has(book.id)));
  // Do not pile up covers from every search for as long as the page is open.
  if (cards.size > 200) {
    const kept = new Set(shown);
    for (const [key, {card}] of cards) if (!kept.has(card)) cards.delete(key);
  }
  const now = $("#cards").children;
  if (shown.length !== now.length || shown.some((card, index) => card !== now[index]))
    $("#cards").replaceChildren(...shown);
  markPlaying();
  showQueue();
  $("#refresh").hidden = searchMode || !$("#queue").hidden;
  $("#refresh").disabled = fetching;
  $("#refresh").classList.toggle("busy", fetching);
  $("#more").hidden = !searchMode || nextPage === null || searching;
  $("#empty").hidden = searchMode || books.length > 0 || fetching;
  $("#empty h2").textContent = libraryError === "login" ? "Log ind på biblioteket" :
    libraryError ? "Dine lån kunne ikke hentes" : "Ingen lånte lydbøger";
  $("#empty p").textContent = libraryError === "login" ? "Brug dit lånernummer, bruger-id eller CPR og din pinkode." :
    libraryError === "unmatched" ? errors.unmatched :
    libraryError ? "Prøv igen om lidt. Du kan stadig søge efter lydbøger." :
    "Når du har lånt en lydbog, kan du opdatere listen her.";
  $("#library-action").hidden = !libraryError;
  $("#library-action").textContent = libraryError === "login" ? "Log ind" : "Prøv igen";
  $("#feedback").textContent = searchMode ?
    (searching ? "Søger…" : query && !shown.length ? "Ingen lydbøger fundet." : "") :
    (fetching && !books.length ? "Henter dine lån…" : libraryError && books.length ? errors.library : "");
}

async function library(force = false, signedIn = false) {
  if (fetching && !signedIn) return;
  const read = ++libraryRead;
  fetching = true;
  render();
  try {
    const data = await api(force ? "books?refresh=1" : "books");
    if (read !== libraryRead) return;
    // Let cover taps open the output picker while the first player status is pending.
    configureShelf(data);
    books = data.books;
    points = data.points;
    libraryError = "";
    if (data.refresh) {
      render();
      const updated = await api("books?refresh=1");
      if (read !== libraryRead) return;
      books = updated.books;
      points = updated.points;
    }
  } catch (error) {
    if (read !== libraryRead) return;
    if (error.message === "login") {
      books = [];
      points = {};
    }
    libraryError = error.message;
  } finally {
    if (read === libraryRead) { fetching = false; render(); }
  }
}

function view() {
  if (choice.open) choice.close();
  const queue = location.hash === "#ko";
  searchMode = location.hash === "#soeg";
  $("#mine").setAttribute("aria-pressed", String(!queue && !searchMode));
  $("#find").setAttribute("aria-pressed", String(searchMode));
  $("#show-queue").setAttribute("aria-pressed", String(queue));
  $("#library").hidden = queue;
  $("#queue").hidden = !queue;
  $("#search").hidden = !searchMode;
  $("#notice").hidden = true;
  window.scrollTo(0, 0);
  if (searchMode) $("#query").focus();
  render();
}
function navigate(hash) {
  if ((location.hash || "#laan") === hash) return;
  // This is a tab change inside the HA panel. Back should still leave the panel.
  history.replaceState(history.state, "", hash);
  view();
}
$("#mine").onclick = () => navigate("#laan");
$("#find").onclick = $("#discover").onclick = () => navigate("#soeg");
$("#show-queue").onclick = () => navigate("#ko");
window.addEventListener("hashchange", view);
if (location.hash) view();
$("#refresh").onclick = () => library(true);

async function search(offset) {
  searchController?.abort();
  const controller = new AbortController();
  searchController = controller;
  searching = true;
  render();
  try {
    const data = await api("search", {query, offset}, controller.signal);
    if (controller.signal.aborted) return;
    results = offset ? results.concat(data.books) : data.books;
    nextPage = data.next;
  } catch {
    if (!controller.signal.aborted) notice(errors.search);
  } finally {
    if (!controller.signal.aborted) {
      searching = false;
      render();
    }
  }
}
function queueSearch(immediate) {
  clearTimeout(searchDelay);
  searchController?.abort();
  query = $("#query").value.trim();
  $("#examples").hidden = !!query;
  results = [];
  nextPage = null;
  searching = !!query;
  render();
  if (query) searchDelay = setTimeout(() => search(0), immediate ? 0 : 280);
}
$("#query").oninput = () => queueSearch(false);
$("#search form").onsubmit = event => {
  event.preventDefault();
  $("#query").blur();
  queueSearch(true);
};
$("#examples").onclick = event => {
  if (event.target.tagName !== "BUTTON") return;
  $("#query").value = event.target.textContent;
  queueSearch(true);
};
$("#more").onclick = () => search(nextPage);

async function selectOutput(id, after, linked) {
  $("#picker").close();
  const active = speakers.connected || linked;
  const moving = active && active !== id;
  // A playing book follows the choice. A paused one waits there for Play.
  const follow = moving && !after && lastState?.playing && !lastState.finished;
  let agreed, moved;
  if (moving) {
    try {
      // Leave the book alone until the new speaker can take it.
      speakers.check(id);
      agreed = speakers.playing(id);
      if (follow && !speakers.mayReplace(id)) return;
    } catch (error) {
      return report(error);
    }
    speakers.id = active;
    moved = await run("release", null, {timelineId:lastState?.timelineId, sleepUntil:lastState?.sleepUntil,
      playing:!!lastState?.playing}, {next:id});
    if (!moved) return;
  }
  speakers.id = id;
  try { localStorage.setItem("biblo-go.output", id); } catch {}
  showPlayer();
  after?.();
  if (!follow) return;
  if (lastState.handoff && !moved.paused) run("resume", null, {}, {handoff:lastState.handoff, agreed});
  else notice(errors.changed);
}

function choose(after) {
  if (!speakers.available) return notice("Ingen adgang til højttalere. Åbn Biblo GO! igen i Home Assistant.");
  showRooms(after);
}
$("#output").onclick = () => choose(null);

function timeLabel(value) {
  const seconds = Math.max(0, Math.floor(value || 0));
  const mm = n => String(n).padStart(2, "0");
  const hours = Math.floor(seconds/3600);
  return (hours ? hours + ":" + mm(Math.floor(seconds/60)%60) : Math.floor(seconds/60)) + ":" + mm(seconds%60);
}

function restartBook(book) {
  if (!book || command) return;
  const current = book.id === lastState?.book?.id && !!book.sample === lastState.book.sample;
  const saved = current ? lastState.position : points[book.id]?.position;
  if (book.sample || (current && lastState.finished) || !saved) return play("restart", book);
  const dialog = $("#confirm-restart");
  dialog.querySelector("p").textContent =
    "Du er nået til " + timeLabel(saved) + " i »" + book.title + "«. Dit gemte sted bliver erstattet.";
  dialog.returnValue = "";
  dialog.onclose = () => {
    if (dialog.returnValue === "restart") play("restart", book);
  };
  dialog.showModal();
}
$("#restart").onclick = () => restartBook(lastState?.book);

const position = $("#position");
let scrub = null;
function timelinePosition(state, phase) {
  // GO! can be several seconds ahead of the sound at the speaker. When
  // unconfirmed, use GO!'s current time. startPosition can predate a pause.
  if (state.finished) return state.duration;
  return phase === "ready" ? state.listenPosition : state.position;
}
for (const [button, seconds] of [[$("#back"), -15], [$("#forward"), 15]]) {
  let pressed;
  button.onpointerdown = () => { pressed = lastState?.timelineId; };
  button.onclick = event => {
    const {timelineId, duration} = lastState;
    if (scrub || position.disabled || (event.detail && pressed !== timelineId)) return;
    const from = timelinePosition(lastState, playbackPhase(lastState));
    const target = Math.min(duration, Math.max(0, from + seconds));
    if (target !== from) run("seek", null, {timelineId, position:target});
  };
}
function previewTime(seconds) {
  $("#clock time").textContent = timeLabel(seconds);
  position.setAttribute("aria-valuetext", timeLabel(seconds) + " af " + timeLabel(lastState.duration));
}
function showTimeline(state, busy, phase) {
  const pending = !state.duration || (command?.book &&
    (command.book.id !== state.book?.id || (command.action === "preview") !== state.book.sample));
  const disabled = !!busy || !state.timelineId || pending || state.restoreError;
  $("#restart").hidden = !pending && !!state.finished;
  $("#restart").disabled = disabled;
  // Keep the thumb under the finger across status polls. A replacement
  // recording must never receive the previous recording's pointer release.
  position.disabled = disabled || !!scrub && scrub.id !== state.timelineId;
  const from = timelinePosition(state, phase);
  $("#back").disabled = disabled || !(from > 0);
  $("#forward").disabled = disabled || !(from < state.duration);
  if (pending) {
    position.max = 1;
    position.value = 0;
    position.setAttribute("aria-valuetext", "Ikke tilgængelig");
    $("#clock time").textContent = $("#clock time:last-child").textContent = "–:––";
    return;
  }
  if (scrub) return;
  position.max = Math.ceil(state.duration);
  // Keep the slider usable during buffering. Never advance it based on the
  // upstream book while waiting for the selected receiver.
  const waiting = phase && phase !== "ready" && command?.position == null;
  if (waiting) {
    if (position.dataset.timeline !== state.timelineId) position.value = state.startPosition ?? 0;
    $("#clock time").textContent = "–:––";
    position.setAttribute("aria-valuetext", "Afventer lyd");
  } else {
    position.value = command?.position ?? (state.finished ? position.max : from);
    previewTime(command?.position ?? from);
  }
  position.dataset.timeline = state.timelineId;
  $("#clock time:last-child").textContent = timeLabel(state.duration);
}
position.onpointerdown = () => { if (!position.disabled) scrub = {id:lastState.timelineId}; };
position.oninput = () => previewTime(Math.min(position.valueAsNumber, lastState.duration));
position.onchange = () => {
  const timelineId = scrub?.id ?? lastState.timelineId;
  const target = Math.min(position.valueAsNumber, lastState.duration);
  scrub = null;
  if (position.disabled || timelineId !== lastState.timelineId) return showPlayer();
  run("seek", null, {timelineId, position:target});
};
function cancelScrub() {
  if (scrub) {
    scrub = null;
    showPlayer();
  }
}
// A tap on the existing position may not dispatch change.
window.addEventListener("pointerup", () => {
  const gesture = scrub;
  if (gesture) setTimeout(() => { if (scrub === gesture) cancelScrub(); }, 0);
});
window.addEventListener("pointercancel", cancelScrub);

function playbackPhase(state) {
  if (!state.playing || state.finished) return null;
  if (!state.output || state.output !== speakers.id) return "unknown";
  const receiver = speakers.hass?.states?.[speakers.outputs.get(state.output)?.cast];
  if (receiver?.attributes?.is_volume_muted || receiver?.attributes?.volume_level === 0) return "muted";
  if (state.playout === "waiting" || receiver?.state === "buffering") return "waiting";
  if (state.playout !== "ready" || !Number.isFinite(state.listenPosition) ||
      receiver?.state !== "playing" || !speakers.target(4)) return "unknown";
  return "ready";
}

function showPlayer() {
  const state = lastState || {};
  const busy = command || state.loading;
  const book = command?.book || state.book;
  const playing = state.playing && !["pause","stop","release"].includes(command?.action);
  const connected = speakers.connected;
  if (!busy && connected) speakers.id = connected;
  const phase = playbackPhase(state);
  document.body.classList.toggle("waiting", !busy && phase === "waiting");
  $("#queue").disabled = !!(editingQueue || busy);
  $("#output").disabled = !!busy;
  // Leaving the page would abandon a start or a move halfway.
  for (const button of $("#profiles").children) button.disabled = !!command;
  $("#output span").textContent = speakers.name;
  $("#output").classList.toggle("live", !!connected);
  const showTransport = !!(busy || state.loaded || connected || book);
  $("footer").hidden = !showTransport && !speakers.outputs.has(speakers.id);
  $("footer").classList.toggle("volume-only", !showTransport);
  layoutVolume();
  volume.refresh();
  if (!showTransport) return;
  const art = $("#art");
  if (art.dataset.id !== (book?.id || "-")) {
    art.dataset.id = book?.id || "-";
    art.replaceChildren(cover(book));
  }
  $("#now strong").textContent = book?.title || "Biblo GO!";
  const mode = command?.action === "seek" ? "Flytter…"
    : command?.action === "restart" ? "Starter forfra…"
    : command?.action === "release" ? "Skifter højttaler…"
    : busy ? (command?.action === "pause" ? "Pause…" : command?.action === "stop" ? "Stopper…" : "Åbner…")
    : state.queueError ? "Tjek køen"
    : state.finished ? "Færdig"
    : state.syncError ? "Tjek højttalerforbindelsen"
    : phase === "waiting" ? "Venter på lyd…"
    : phase === "muted" ? "Lyd slået fra"
    : phase === "unknown" ? "Lyd ikke bekræftet"
    : phase === "ready" ? "Afspiller" : state.loaded ? "På pause" : "Klar";
  const label = state.restoreError ? "Kunne ikke gendanne position" :
    state.saveError ? "Positionen blev ikke gemt" :
    (book?.sample && (!phase || phase === "ready") ? "Lydprøve · " : "") + mode;
  if ($("#playback").textContent !== label) $("#playback").textContent = label;
  $("#toggle").disabled = !!busy || !state.loaded || state.restoreError;
  $("#toggle").setAttribute("aria-label", state.finished ? "Afspil igen" : playing ? "Pause" : "Afspil");
  $("#toggle use").setAttribute("href", state.finished ? "#i-replay" : playing ? "#i-pause" : "#i-play");
  $("#stop").disabled = !!command && !["resume","loan","preview","restart","seek"].includes(command.action);
  $("#timer").disabled = !!busy || !state.loaded;
  $("#timer small").textContent = state.sleepUntil ?
    Math.max(0, Math.ceil((state.sleepUntil - Date.now()/1000)/60)) + " min" : "";
  showTimeline(state, busy, phase);
}

async function refreshPoints(timelineId) {
  // A phone can miss the entire handoff, or even several books. Read the
  // local bookmarks without opening a library page or replacing the cards.
  const shelf = books;
  try {
    const data = await api("books?points=1");
    if (books === shelf && lastState.timelineId === timelineId) {
      points = data.points;
      markPlaying();
    }
  } catch {
    // Keep the last known bookmarks until the next shelf refresh.
  }
}

function update(data) {
  // Sign-in and sign-out apply to every phone on the shared shelf.
  if (accounts.open && !loggingOut && lastState &&
      (data.signIn !== lastState.signIn || data.guest !== lastState.guest)) refreshAccounts();
  if (data.signIn && data.signIn !== lastState?.signIn) {
    // On first load, a guest status can predate our fresh loan request.
    if (data.guest) {
      if (lastState) signedOut();
    } else if (fetching || libraryError || lastState) library(false, true);
  }
  const changed = !lastState || lastState.playing !== data.playing || lastState.loaded !== data.loaded ||
    lastState.finished !== data.finished || lastState.queueVersion !== data.queueVersion ||
    lastState.canQueue !== data.canQueue || lastState.queueError !== data.queueError ||
    lastState.loading !== data.loading ||
    lastState.book?.id !== data.book?.id || lastState.book?.sample !== data.book?.sample;
  if (!command && lastState?.book && data.book && lastState.book.id !== data.book.id)
    refreshPoints(data.timelineId);
  if (data.book && !data.book.sample && data.duration && (!data.loading || data.finished)
      && !data.restoreError && !data.saveError) {
    if (data.point) points[data.book.id] = data.point;
    else if (!data.playing) delete points[data.book.id];
    if (!data.playing) {
      for (const card of $("#cards").children) if (card.dataset.id === data.book.id) showPoint(card);
    }
  }
  if (choice.open && (changed || lastState.timelineId !== data.timelineId)) choice.close();
  if (lastState?.timelineId !== data.timelineId) cancelQueueDrag();
  lastState = data;
  configureShelf(data);
  showPlayer();
  if (changed) {
    markPlaying();
    showQueue();
  }
}

async function sync() {
  clearTimeout(poll);
  const seq = revision;
  if (document.hidden || command) return;
  try {
    const state = await api("status");
    if (seq === revision && !(state.timelineId === lastState?.timelineId &&
        state.queueVersion < lastState?.queueVersion)) update(state);
    return state;
  } catch {
    if (seq === revision) $("#now span").textContent = "Forbinder…";
  } finally {
    if (seq === revision && !document.hidden) {
      const starting = lastState?.playout === "waiting" && performance.now() < fastUntil;
      poll = setTimeout(sync, starting ? 300 : lastState?.playing || lastState?.loading ? 1200 : 4000);
    }
  }
}

function play(action, book, options) {
  if (command) return;
  const start = () => run(action, book, options);
  if (!speakers.id) choose(start);
  else start();
}

async function run(action, book, options = {}, {next, handoff, agreed} = {}) {
  if (command && action !== "stop") return;
  cancelQueueDrag();
  const seq = ++revision;
  clearTimeout(poll);
  $("#notice").hidden = true;
  let connected = false, ticket;
  const output = speakers.id;
  const starting = ["loan","preview","resume","restart"].includes(action);
  try {
    if (starting && !await volume.settle()) throw new Error("volume");
    if (seq !== revision || output !== speakers.id) return;
    command = {action, book, ...options};
    showPlayer();
    if (starting) {
      const current = () => seq === revision && speakers.id === output;
      if (!lastState && speakers.connected === output) {
        const opening = await initialStatus;
        if (!current()) return;
        if (!opening || speakers.connected !== output) throw new Error("changed");
        update(opening);
      }
      const timeline = lastState?.timelineId;
      const same = lastState?.loaded && !lastState.playing && !lastState.finished && timeline &&
        (action === "resume" || (["loan","preview"].includes(action) &&
          book?.id === lastState.book?.id && lastState.book?.sample === (action === "preview")));
      const result = await speakers.connect(async (paused, stage) => {
        const pausedId = paused && !lastState?.playing &&
          (same || ["loan","preview"].includes(action)) ? timeline : undefined;
        const reply = await api("play", {action:"prepare", output, intent:action, id:book?.id, sample:!!book?.sample,
          pausedId, stage:stage || undefined, sleepUntil:lastState?.sleepUntil, fromTimeline:options.fromTimeline, handoff});
        if (!current()) throw new Error("cancel");
        if ((reply.native ? !same || !pausedId : !reply.ticket) || (reply.reuse && !pausedId))
          throw new Error("changed");
        ticket = reply.ticket;
        return reply;
      }, current, agreed);
      if (!current()) return;
      // Another phone already started this source there. Leave that listen alone.
      if (handoff && !ticket) throw new Error("changed");
      if (result === "native") {
        // The player resumes GO! on the speaker report, even if the phone leaves.
        // With a busy Firefox it may take 4 s to press Play, and GO! 2.5 s to react.
        const limit = new AbortController();
        setTimeout(() => limit.abort(new Error("resume")), 7000);
        while (current()) {
          const state = await api("status", null, limit.signal);
          if (!current()) return;
          if (state.timelineId !== timeline) throw new Error("changed");
          if (state.playing) return update(state);
          await new Promise(resolve => setTimeout(resolve, 100));
        }
        return;
      }
      connected = result;
    }
    const audio = api("play", {action, id:book?.id, sample:!!book?.sample, ...options, output, ticket});
    // Stop the live stream even if GO! is still loading a book.
    const [result] = await Promise.all([audio, action === "stop" ? speakers.stop(() => seq === revision) : null]);
    if (seq !== revision) return;
    update(result);
    if (action === "pause") await speakers.pause();
    if (action === "release") return {paused:await speakers.leave(next)};
    if (action === "timer") notice(options.minutes ? "Sovetimer · " + options.minutes + " minutter" : "Sovetimer slået fra");
    return true;
  } catch (error) {
    if (seq !== revision) return;
    if (connected && error.message !== "changed" && output === speakers.id) await speakers.stop().catch(() => {});
    report(error);
  } finally {
    if (seq === revision) {
      command = null;
      showPlayer();
      if (starting) fastUntil = performance.now() + 4000;
      poll = setTimeout(sync, starting ? 300 : 500);
    }
  }
}

$("#toggle").onclick = () => {
  if (lastState?.finished && lastState.book) play("restart", lastState.book);
  else if (lastState?.playing) run("pause");
  else play("resume");
};
$("#stop").onclick = () => run("stop");
$("#timer").onclick = () => $("#sleep").showModal();
$("#sleep").onclick = event => {
  if (event.target.matches("button[value]")) {
    $("#sleep").close();
    run("timer", null, {minutes:Number(event.target.value)});
  }
};
document.addEventListener("visibilitychange", () => {
  cancelScrub();
  clearTimeout(poll);
  volume.refresh();
  if (!document.hidden) sync();
});
window.addEventListener("pageshow", event => {
  if (event.persisted) { sync(); library(true); }
});
// The page brings what the server already knew, so the first view waits for nothing.
const known = JSON.parse($("#known").textContent);
if (known.shelf) {
  configureShelf(known.shelf);
  ({books, points} = known.shelf);
  render();
}
if (known.status) update(known.status);
// The other profiles are within reach while this one starts, or if it cannot.
if (!profiles.length) showProfiles((known.accounts || []).map(({id, name}) => ({id, name})));
const initialStatus = sync();
if (!known.shelf || known.shelf.refresh) library(!!known.shelf);
