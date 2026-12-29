"use strict";

// Navigation selects a profile on this phone. Each profile keeps its own
// playback and library session, even when several use the same speaker.
let profiles = [];
const profileName = id => profiles.find(profile => profile.id === id)?.name;

function configureShelf(data) {
  const first = !speakers.outputs.size;
  speakers.configure(data);
  if (first) {
    // Remember one explicit choice for this browser, shared by all profiles.
    try {
      const output = localStorage.getItem("biblo-go.output");
      if (speakers.outputs.has(output)) speakers.id = output;
    } catch {} // Storage can be disabled in an embedded browser.
  }
  showProfiles(data.profiles);
}

function showProfiles(list) {
  if (JSON.stringify(profiles) === JSON.stringify(list)) return;
  profiles = list;
  const row = $("#profiles");
  row.hidden = profiles.length < 2;
  row.replaceChildren(...profiles.map(({id, name}) => {
    const button = document.createElement("button");
    button.textContent = name;
    button.setAttribute("aria-pressed", String(id === speakers.profile));
    button.onclick = () => {
      if (id === speakers.profile || command || loggingOut || editingQueue) return;
      volume.close();
      location.replace("../" + id + "/");
    };
    return button;
  }));
  row.querySelector("[aria-pressed=true]")?.scrollIntoView({block:"nearest", inline:"center"});
}

// Only the profiles in use. Another one can stop while this phone looks on.
async function roomList(signal) {
  const {rooms} = await api("../rooms", null, signal);
  if (!rooms.some(room => room.profile === speakers.profile && room.source === speakers.source))
    throw new Error("changed");
  return rooms;
}

// Use the speaker's own transport, like a physical tap. The observer
// synchronizes the linked book even after this phone leaves. No new load,
// fallback, new selection, or implicit reconnection from the room picker.
async function roomTap(remote, room, paused, visible, unchanged) {
  const target = remote.target(paused ? 16384 : 1);
  if (!visible() || !unchanged() || !target?.stream) throw new Error("changed");
  const timeout = AbortSignal.timeout(2500);
  await remote.verifyIdentity(unchanged);
  const fresh = (await roomList(timeout)).find(({profile}) => profile === remote.profile);
  if (!visible() || !unchanged() || !fresh || fresh.loading || !fresh.timelineId ||
      fresh.timelineId !== room.timelineId || fresh.output !== remote.id || fresh.source !== remote.source ||
      fresh.held !== paused || (paused && !fresh.canResume) || fresh.sleepUntil !== room.sleepUntil ||
      fresh.sleepUntil && fresh.sleepUntil * 1000 <= Date.now() ||
      remote.hass.states[remote.id]?.state !== (paused ? "paused" : "playing") ||
      remote.target(paused ? 16384 : 1)?.stream !== target.stream) throw new Error("changed");
  if (paused) await remote.resume(target, visible);
  else await remote.pauseVerified(remote.hass.states[remote.id]);
}

// Include the timer as it appeared when the user saw Play, even if it
// finishes before the tap. A timer change must never prevent Pause.
function resumeGuard(remote, item, room) {
  if (!room.canResume) return () => false;
  const timer = () => remote.hass?.states?.[item.timer];
  const stamp = timer()?.last_updated, state = timer()?.state;
  return () => {
    if (room.sleepUntil && room.sleepUntil * 1000 <= Date.now()) return false;
    if (!item.timer) return true;
    const t = timer();
    return t?.last_updated === stamp && t?.state === state &&
      (state === "idle" || state === "active" && Date.parse(t.attributes?.finishes_at) > Date.now());
  };
}

let roomView;
async function showRooms(after) {
  const dialog = $("#picker"), list = $("#outputs");
  const token = roomView = {};
  const visible = () => dialog.open && roomView === token && !document.hidden;
  list.textContent = "Henter…";
  $("#picker h2").textContent = after ? "Afspil på" : "Vælg højttaler";
  $("#room-help").hidden = !!after;
  $("#room-help").textContent = (speakers.connected || lastState?.output) && !lastState?.finished ?
    "Din bog flytter med til den højttaler, du vælger." : "Afspilningen ændres først, når du starter en bog.";
  dialog.showModal();
  try {
    const rooms = await roomList();
    if (!visible()) return;
    list.replaceChildren();
    const current = rooms.find(({profile}) => profile === speakers.profile);
    for (const item of current.speakers.outputs) {
      // Two profiles can still report this speaker during a takeover.
      const source = speakers.hass?.states?.[item.player]?.attributes?.media_content_id;
      const matches = rooms.filter(r => r.output === item.player);
      const room = matches.find(r => r.source === source) || matches[0] || current;
      const remote = new Speakers();
      remote.configure(room);
      remote.id = item.player;
      const linked = room.output === item.player;
      const book = linked && room.book;
      const state = remote.isLive(remote.hass?.states?.[remote.id]) && remote.hass.states[remote.id].state;
      const paused = state === "paused";
      const canResume = paused && resumeGuard(remote, item, room);
      const selected = speakers.id === item.player;
      const row = document.createElement("div");
      row.className = "room";
      row.classList.toggle("selected", selected);
      const button = document.createElement("button");
      button.className = "select-room";
      button.setAttribute("aria-current", String(selected));
      const meta = document.createElement("span");
      meta.className = "meta";
      const title = document.createElement("strong");
      title.textContent = item.label;
      const detail = document.createElement("span");
      const idle = [item.player, item.cast].every(id => ["idle", "off"].includes(remote.hass?.states?.[id]?.state));
      const busy = [item.player, item.cast].some(id =>
        ["playing", "paused", "buffering"].includes(remote.hass?.states?.[id]?.state));
      const mode = room.loading && (linked || !room.output) ? "Åbner…" :
        book && paused ? (canResume() ? "På pause" : "Tjek højttaler") :
        state === "buffering" || book && room.playout === "waiting" ? "Venter på lyd…" :
        book && state === "playing" && room.playout === "ready" ? "Afspiller" :
        idle && !book ? "Ledig" : busy && !linked ? "I brug" : "Tjek højttaler";
      detail.textContent = linked && profiles.length > 1 ? profileName(room.profile) + " · " + mode : mode;
      meta.append(title, detail);
      if (book) {
        const label = document.createElement("span");
        label.textContent = book.title;
        meta.append(label);
      }
      button.append(book ? cover(book) : icon("speaker"), meta);
      if (selected) button.append(icon("check"));
      button.onclick = () => {
        if (!visible() || command || loggingOut || editingQueue) return;
        selectOutput(item.player, after, current.output);
      };
      row.append(button);
      if (book && room.timelineId && !room.loading && room.held === paused &&
          (paused ? canResume() : state === "playing") && remote.target(paused ? 16384 : 1)) {
        const pair = remote.unchangedPair();
        const unchanged = () => pair() && (!paused || canResume());
        const toggle = document.createElement("button");
        toggle.className = "room-action";
        toggle.append(icon(paused ? "play" : "pause"));
        toggle.setAttribute("aria-label", (paused ? "Afspil · " : "Pause · ") + item.label);
        toggle.onclick = async () => {
          for (const control of list.querySelectorAll("button")) control.disabled = true;
          try {
            await roomTap(remote, room, paused, visible, unchanged);
            if (visible()) { dialog.close(); sync(); }
          } catch {
            if (visible()) { dialog.close(); notice("Tjek afspilningen på " + item.label + "."); }
          }
        };
        row.append(toggle);
      }
      list.append(row);
    }
  } catch {
    if (visible()) list.textContent = "Kunne ikke hente højttalerne. Åbn appen igen.";
  }
}
