"use strict";

// An account owns a browser and audio source. Navigation, never a global
// "selected account" on HA, determines which shelf this phone controls.
function configureShelf(data) {
  const previous = speakers.listener;
  speakers.configure(data);
  if (previous && !speakers.listener) {
    // Another administrator returned to one account and restarted the app.
    location.replace("./");
    return;
  }
  const admin = speakers.hass?.user?.is_admin;
  updateAddAccount();
  if (!speakers.listener) return;
  if (location.hash.startsWith("#rum-")) {
    const index = Number(location.hash.slice(5));
    const selected = data.speakers.outputs[index];
    if (selected && !speakers.connected) speakers.id = selected.player;
    history.replaceState(history.state, "", "#laan");
  }
  const name = speakers.listener;
  $("#mine").classList.add("named");
  const mine = /[sxz]$/i.test(name) ? name + "’ lån" : name + "s lån";
  if ($("#mine").textContent !== mine) $("#mine").textContent = mine;
  if (previous !== name) $("#account-title").textContent = "Bibliotekslogin · " + name;
  $(".account").setAttribute("aria-label", "Bibliotekskonti");
  if (!$("#output .down")) {
    const down = icon("down");
    down.classList.add("down");
    $("#output").append(down);
  }
  $("#manage").hidden = !admin;
  $("#manage").href = speakers.second ? "../profiles" : "profiles";
}

function otherShelf(second) {
  return speakers.second === second ? "./" : second ? "second/" : "../";
}

async function roomList(signal) {
  const {rooms} = await api((speakers.second ? "../" : "") + "rooms", null, signal);
  if (rooms.length !== 2 || rooms[Number(speakers.second)].source !== speakers.source)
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
  const fresh = (await roomList(timeout))[Number(remote.second)];
  if (!visible() || !unchanged() || fresh.loading || !fresh.timelineId ||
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
async function showRooms(accounts) {
  const dialog = accounts ? $("#accounts") : $("#picker");
  const list = accounts ? $("#listeners") : $("#outputs");
  const token = roomView = {};
  const visible = () => dialog.open && roomView === token && !document.hidden;
  list.classList.add("rooms");
  list.textContent = "Henter…";
  if (!accounts) {
    $("#picker h2").textContent = "Højttalere";
    $("#room-help").hidden = false;
  }
  dialog.showModal();
  try {
    const rooms = await roomList();
    if (!visible()) return;
    list.replaceChildren();
    for (const room of rooms) {
      const current = room.speakers.second === speakers.second;
      const outputs = room.speakers.outputs;
      for (const item of outputs) {
        const remote = new Speakers();
        remote.configure(room);
        remote.base = otherShelf(remote.second);
        remote.id = item.player;
        const linked = room.output === item.player;
        const book = linked && room.book;
        const state = remote.isLive(remote.hass?.states?.[remote.id]) && remote.hass.states[remote.id].state;
        const paused = state === "paused";
        const canResume = paused && resumeGuard(remote, item, room);
        const selected = current && (accounts || speakers.id === item.player);
        const row = document.createElement("div");
        row.className = "room";
        row.classList.toggle("selected", selected);
        const button = document.createElement("button");
        button.className = "select-room";
        button.setAttribute("aria-current", String(selected));
        const meta = document.createElement("span");
        meta.className = "meta";
        const title = document.createElement("strong");
        title.textContent = accounts ? remote.listener : item.label;
        const detail = document.createElement("span");
        const idle = [item.player, item.cast].every(id => ["idle", "off"].includes(remote.hass?.states?.[id]?.state));
        const mode = room.loading && (linked || !room.output) ? "Åbner…" :
          book && paused ? (canResume() ? "På pause" : "Tjek højttaler") :
          state === "buffering" || book && room.playout === "waiting" ? "Venter på lyd…" :
          book && state === "playing" && room.playout === "ready" ? "Afspiller" :
          idle && !book ? "Ledig" : "Tjek højttaler";
        detail.textContent = accounts ? outputs.map(o => o.label).join(", ") : remote.listener + " · " + mode;
        meta.append(title, detail);
        if (!accounts && book) {
          const label = document.createElement("span");
          label.textContent = book.title;
          meta.append(label);
        }
        button.append(accounts ? icon("login") : book ? cover(book) : icon("speaker"), meta);
        if (accounts && current) button.append(icon("check"));
        button.onclick = () => {
          if (!visible() || command || loggingOut || editingQueue) return;
          dialog.close();
          if (!current) {
            volume.close();
            const hash = accounts ? "#konto" : outputs.length > 1 ? "#rum-" + outputs.indexOf(item) : "";
            location.replace(remote.base + hash);
          } else if (accounts) accountLogin();
          else if ((speakers.connected || room.output) && (speakers.connected || room.output) !== remote.id)
            notice(errors.other);
          else {
            speakers.id = remote.id;
            showPlayer();
          }
        };
        row.append(button);
        if (!accounts && book && room.timelineId && !room.loading && room.held === paused &&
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
        if (accounts) break;
      }
    }
  } catch {
    if (visible()) list.textContent = "Kunne ikke hente højttalerne. Åbn appen igen.";
  }
}
