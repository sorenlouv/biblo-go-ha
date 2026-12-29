"use strict";

// Writes require an explicit action in the administrator's existing HA session.
// The setup server receives neither credentials nor the MA ingress address.
const $ = id => document.getElementById(id);
const form = document.querySelector("form");
const provider = "vban_receiver";
const mostProfiles = 10;
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));
class SetupError extends Error {}
function check(ok, text) {
  if (!ok) throw new SetupError(text);
}
function status(text, error = false) {
  $("status").textContent = text;
  $("status").classList.toggle("error", error);
}
function goHost(text) {
  const value = text.trim();
  let url;
  try { url = new URL(value.includes("://") ? value : "https://" + value); } catch {}
  check(url?.protocol === "https:" && !url.port && !url.username && !url.password &&
    /^(?:www\.)?go\.(?:[a-z0-9][a-z0-9-]{0,62}\.)+dk$/.test(url.hostname),
    "Kontrollér bibliotekets GO!-adresse. Den skal begynde med go. eller www.go. og ende på .dk.");
  return url.hostname;
}

// Read only from this origin's Supervisor ingress, using its session cookie.
async function musicAssistant(hass) {
  const unavailable = "Åbn Music Assistant i Home Assistant, og kontrollér, at appen kører.";
  const info = await hass.callWS({type:"supervisor/ingress/info", slug:"d5369777_music_assistant"})
    .catch(() => { throw new SetupError(unavailable); });
  check(info.state === "started" && /^\/api\/hassio_ingress\/[a-zA-Z0-9_=-]+\/?$/.test(info.ingress_url), unavailable);
  const url = new URL(info.ingress_url.replace(/\/$/, "") + "/ws", location.origin);
  url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
  const socket = new WebSocket(url);
  let sequence = 0, pending, flowId, completed;
  function wait(id, timeout) {
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => fail(), timeout);
      pending = {id, resolve, reject, timer};
    });
  }
  function finish(ok, result) {
    if (!pending) return;
    const call = pending;
    pending = null;
    clearTimeout(call.timer);
    if (ok) call.resolve(result);
    else call.reject(new SetupError(result));
  }
  function fail() { finish(false, unavailable); }
  socket.onerror = socket.onclose = fail;
  socket.onmessage = event => {
    let message;
    try { message = JSON.parse(event.data); } catch { fail(); return; }
    // MA removes completed flows before the next flows/get can see them.
    if (flowId && message?.event === "setup_flow_updated" && message.object_id === flowId &&
        ["finish", "abort"].includes(message.data?.type)) completed = message.data;
    if (!pending) return;
    if (!pending.id) {
      finish(true, message);
    } else if (message?.message_id === pending.id) {
      const valid = "result" in message && !message.partial;
      finish(valid, valid ? message.result : "Kontrollér administratoradgang og versionen af Music Assistant.");
    }
  };
  async function call(command, args = {}) {
    check(!pending && socket.readyState === WebSocket.OPEN, unavailable);
    if (command === "config/flows/submit") {
      // A single socket can create both receivers. Each submission owns
      // its completion event, including one that arrives before the reply.
      flowId = args.flow_id;
      completed = null;
    }
    const message_id = String(++sequence);
    socket.send(JSON.stringify({message_id, command, args}));
    const result = await wait(message_id, command === "config/flows/submit" ? 140000 : 20000);
    if (command !== "config/flows/submit" || result?.type !== "progress") return result;
    // The form was accepted. Poll only that flow, never resubmit its values.
    for (let n = 0; n < 60 && !completed; n++) {
      await sleep(1000);
      if (completed) break;
      try {
        const step = await call("config/flows/get", {flow_id:flowId});
        if (step.type !== "progress") return step;
      } catch (error) {
        if (!completed) throw error;
      }
    }
    check(completed, "Music Assistant arbejder stadig. Åbn appen igen om et øjeblik.");
    return completed;
  }
  try {
    const server = await wait(null, 15000);
    check(server?.homeassistant_addon, unavailable);
    const [, major, minor] = /^(\d+)\.(\d+)(?:\.|$)/.exec(server.server_version) || [];
    check(+major > 2 || +major === 2 && +minor >= 11,
      "Opdatér Music Assistant til version 2.11 eller nyere.");
    check((await call("auth/me")).role === "admin", "Du skal være administrator i Music Assistant.");
    return {call, close:() => socket.close()};
  } catch (error) {
    socket.close();
    throw error;
  }
}

async function matchesReceiver(call, instance_id, receiver) {
  // Only the reconfiguration form includes the saved transport settings.
  if (!/^vban_receiver--[a-zA-Z0-9]+$/.test(instance_id)) return false;
  const step = await call("config/providers/reconfigure", {instance_id});
  if (!step?.flow_id || step.type === "abort" || step.type === "finish") return false;
  await call("config/flows/abort", {flow_id:step.flow_id});
  return step.type === "form" && Object.entries(receiver).every(([key, value]) =>
    step.entries?.some(entry => entry.key === key && (entry.value ?? entry.default_value) === value));
}

async function createSource(call, receiver) {
  const step = await call("config/providers/setup", {provider_domain:provider});
  const fields = new Set(step.entries?.map(item => item.key));
  if (step.type !== "form" || step.step_id !== "user" || !step.flow_id ||
      !Object.keys(receiver).every(key => fields.has(key))) {
    if (step.flow_id) await call("config/flows/abort", {flow_id:step.flow_id});
    throw new SetupError("Denne version af VBAN Receiver understøttes ikke.");
  }
  const done = await call("config/flows/submit", {flow_id:step.flow_id, values:receiver});
  if (done.type === "form") await call("config/flows/abort", {flow_id:step.flow_id});
  const instance_id = done.result?.instance_id;
  check(done.type === "finish" && /^vban_receiver--[a-zA-Z0-9]+$/.test(instance_id),
    "Kunne ikke oprette lydkilden. Kontrollér UDP-port " + receiver.bind_port + " i Music Assistant.");
  return instance_id;
}

// Every profile has its own receiver, port and stream. The app's sender uses the same numbers.
async function ensureSource(call, id) {
  const name = id === 1 ? "Biblo GO!" : "Biblo GO! " + id;
  const receiver = {
    bind_ip:"127.0.0.1", bind_port:6979 + id, sender_host:"127.0.0.1",
    vban_stream_name:id === 1 ? "Biblo" : "Biblo" + id, audio_format:"S16LE", sample_rate:44100, audio_channels:2
  };
  const list = await call("config/providers", {provider_domain:provider, include_unavailable:true});
  const named = list.filter(item => item.name === name);
  check(named.length <= 1, "Flere VBAN-modtagere hedder " + name + " i Music Assistant.");
  let instance_id = named[0]?.instance_id;
  if (named.length) {
    check(await matchesReceiver(call, instance_id, receiver),
      "Kontrollér indstillingerne for " + name + " i Music Assistant. Omdøb modtageren, hvis den bruges til andet.");
  } else {
    // An interrupted install can leave the receiver created but still unnamed.
    const unnamed = list.filter(item => !item.name && item.status !== "unavailable");
    // MA replaces an open reconfiguration form, even for an inspection.
    if (unnamed.length) {
      check(window.confirm("Kontrollér unavngivne VBAN-modtagere, og omdøb en matchende modtager til »" + name + "«? " +
        "Det lukker åbne opsætninger for disse modtagere."), "Opsætningen blev afbrudt.");
    }
    for (const item of unnamed) {
      if (!await matchesReceiver(call, item.instance_id, receiver)) continue;
      check(!instance_id, "Flere VBAN-modtagere bruger " + receiver.vban_stream_name + ". Giv den ønskede navnet " + name + " i Music Assistant.");
      instance_id = item.instance_id;
    }
    instance_id ||= await createSource(call, receiver);
    await call("config/providers/save", {provider_domain:provider, instance_id,
      values:{name, allow_audio_analysis:false}});
  }
  const uri = instance_id + "://audio_source/main";
  for (let n = 0; n < 30; n++) {
    const source = await call("config/providers/get", {instance_id});
    if (source.status === "loaded" && source.name === name) {
      check(source.values?.allow_audio_analysis?.value === false,
        "Slå lydanalyse fra for " + name + " i Music Assistant.");
      const live = await call("music/live_sources");
      if (live.some(item => item.id === uri && item.name === name)) return uri;
    }
    await sleep(500);
  }
  throw new SetupError("Lydkilden " + name + " er ikke klar i Music Assistant. Prøv igen.");
}

// Pair by physical Cast UUID only. Names, areas and list order are not identities.
function matchSpeakers(players, registry, previous) {
  const entities = registry.filter(row => !row.disabled_by && /^media_player\.[a-z0-9_]+$/.test(row.entity_id));
  function entity(platform, id) {
    const matches = entities.filter(row => row.platform === platform && row.unique_id === id);
    return matches.length === 1 ? matches[0].entity_id : null;
  }
  const result = [];
  for (const item of players) {
    const ma_id = item.player_id;
    const player = entity("music_assistant", ma_id);
    const protocols = item.protocols?.filter(protocol => protocol.domain === "chromecast");
    if (!player || !["player", "multi_channel"].includes(item.type) || item.available === false ||
        protocols?.length !== 1 || protocols[0].available === false) continue;
    const cast_uuid = protocols[0].protocol_id;
    const cast = entity("cast", cast_uuid);
    if (!cast || !/^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/.test(cast_uuid)) continue;
    const old = previous.find(row => row.ma_id === ma_id && row.cast_uuid === cast_uuid);
    const label = old?.label || item.name?.replace(/\s+/g, " ").trim().slice(0, 80) || player;
    result.push({...old, label, player, cast, ma_id, cast_uuid});
  }
  return result.filter(pair => result.filter(other => other.cast === pair.cast).length === 1);
}

async function discover(hass, call, previous) {
  const players = await call("players/all");
  const registry = await hass.callWS({type:"config/entity_registry/list"});
  const pairs = matchSpeakers(players, registry, previous);
  check(pairs.length, "Ingen fælles højttalere. Tilføj højttaleren i Music Assistant med Chromecast og i Google Cast i Home Assistant.");
  return pairs;
}

async function streamOrigin(call) {
  const url = (await call("streams/info")).base_url?.replace(/\/$/, "");
  check(/^https?:\/\/[a-z0-9][a-z0-9.-]*:[0-9]{1,5}$/.test(url),
    "Kontrollér streamserverens adresse i Music Assistant.");
  return url;
}

function render(pairs, previous) {
  $("list").replaceChildren();
  for (const pair of pairs) {
    const input = document.createElement("input");
    input.type = "checkbox";
    input.value = pair.player;
    input.checked = previous.some(old => old.ma_id === pair.ma_id && old.cast_uuid === pair.cast_uuid);
    const label = document.createElement("label");
    const duplicate = pairs.some(other => other !== pair && other.label === pair.label);
    label.append(input, duplicate ? pair.label + " (" + pair.cast + ")" : pair.label);
    $("list").append(label);
  }
  const missing = previous.filter(old =>
    !pairs.some(pair => old.ma_id === pair.ma_id && old.cast_uuid === pair.cast_uuid));
  if (missing.length) {
    const input = document.createElement("input");
    input.id = "remove";
    input.type = "checkbox";
    input.required = true;
    const label = document.createElement("label");
    label.append(input, "Fjern utilgængelige højttalere og deres indstillinger (" +
      missing.map(old => old.label).join(", ") + ")");
    $("list").append(label);
  }
}

const pending = id => "vban_receiver--Pending" + id + "://audio_source/main";

// A new profile never gets the number of one that is being removed. The app
// deletes the login and bookmarks of removed profiles when it starts, so one
// that is still running counts too.
function editProfiles(initial, running) {
  const list = $("names"), taken = new Set([...running, ...initial.map(({id}) => id)]);
  const rows = () => [...list.children].map(row => ({id:Number(row.dataset.id), name:row.firstChild.value.trim()}));
  const free = () => Array.from({length:mostProfiles}, (_, n) => n + 1).find(id => !taken.has(id));
  function refresh() {
    const current = rows();
    for (const row of list.children) row.lastChild.hidden = current.length === 1;
    $("add").hidden = !free();
    const removed = initial.filter(({id}) => !current.some(row => row.id === id)).map(({name}) => name);
    $("removed").textContent = removed.length ?
      "Når du gemmer, slettes login og bogmærker for " + removed.join(", ") + "." : "";
  }
  function add({id, name}) {
    const row = document.createElement("div"), input = document.createElement("input");
    const remove = document.createElement("button");
    row.dataset.id = id;
    input.required = true;
    input.maxLength = 24;
    input.autocomplete = "off";
    input.placeholder = "Fornavn eller kaldenavn";
    input.setAttribute("aria-label", "Profilens navn");
    input.value = name;
    remove.type = "button";
    remove.textContent = "Fjern";
    remove.setAttribute("aria-label", "Fjern " + (name || "ny profil"));
    remove.onclick = () => {
      const next = row.nextSibling || row.previousSibling;
      row.remove();
      if (!initial.some(profile => profile.id === id)) taken.delete(id);
      refresh();
      next.firstChild.focus();
    };
    row.append(input, remove);
    list.append(row);
    return input;
  }
  initial.forEach(add);
  $("add").onclick = () => {
    const id = free();
    taken.add(id);
    add({id, name:""}).focus();
    refresh();
  };
  refresh();
  return rows;
}

async function validateOptions(options, message) {
  const valid = await fetch("validate", {method:"POST",
    headers:{"Content-Type":"application/json"}, body:JSON.stringify(options)});
  check(valid.ok && (await valid.json()).valid, message);
}

// One profile named after the user. Version 1 kept up to two names in their own settings.
// Supervisor still returns those here, although they are gone from the schema.
function firstProfiles({first_name, second_name}, user) {
  const own = user.replace(/\s+/g, " ").trim().slice(0, 24).trim();
  return [{id:1, name:first_name || own}, ...second_name ? [{id:2, name:second_name}] : []];
}

async function setup() {
  const hass = window.parent.document.querySelector("home-assistant")?.hass;
  const denied = "Åbn appen som administrator i Home Assistant.";
  check(hass?.user?.is_admin && hass.user.id, denied);
  const user = await (await fetch("identity")).json();
  check(user.id === hass.user.id && user.username, denied);
  const slug = window.parent.location.pathname.match(/^\/(?:app\/)?((?:[a-f0-9]{8}|local)_biblo_player)(?:\/|$)/)?.[1];
  check(slug, denied);
  const supervisor = (action, data) => hass.callWS({
    type:"supervisor/api", endpoint:"/addons/" + slug + "/" + action,
    method:action === "info" ? "get" : "post", data, timeout:60
  });
  const root = user.profiles ? new URL("./", location.href).pathname : location.pathname;
  const current = async () => {
    const info = await supervisor("info");
    check(info.slug === slug && info.ingress_url && info.ingress_url.replace(/\/$/, "") ===
      root.replace(/\/$/, "") && info.options, denied);
    return info.options;
  };
  const initial = await current();
  const previous = initial.speakers || [];
  const users = initial.users?.length ? initial.users : [user.username];
  check(users.includes(user.username), denied);
  const unchanged = async () => check(hass.user.id === user.id &&
    JSON.stringify(await current()) === JSON.stringify(initial),
    "Indstillingerne er ændret. Åbn appen igen.");

  async function checkIdle() {
    if (!user.profiles) return;
    const result = await fetch("idle", {cache:"no-store"});
    const idle = result.ok && (await result.json()).idle;
    check(idle && hass.connected !== false && hass.connection?.connected !== false &&
      previous.every(s => [s.player, s.cast].every(id => ["idle", "off"].includes(hass.states?.[id]?.state))),
      "Stop først afspilningen på alle valgte højttalere. Tjek, at de er tilgængelige.");
  }

  async function apply(prepare) {
    if ($("choices").disabled) return;
    $("choices").disabled = $("cancel").disabled = $("retry").disabled = true;
    let saved = false;
    try {
      status("Kontrollerer indstillinger…");
      await unchanged();
      await checkIdle();
      const options = await prepare();
      await unchanged();
      await checkIdle();
      await supervisor("options", {options});
      saved = true;
      status("Genstarter Biblo GO!…");
      await checkIdle();
      await supervisor("restart", {});
      // The restarted player may still be starting Firefox.
      for (let attempt = 0; attempt < 45; attempt++) {
        await sleep(2000);
        const ready = await fetch("accounts", {cache:"no-store"}).catch(() => null);
        if (!ready?.ok || !ready.headers.get("content-type")?.includes("application/json")) continue;
        const names = list => JSON.stringify(list?.map(({id, name}) => [id, name]));
        if (names((await ready.json()).accounts) !== names(options.profiles)) continue;
        // Sign a new profile in next. Its shelf offers that.
        const added = user.profiles && options.profiles.find(({id}) => !initial.profiles.some(old => old.id === id));
        location.replace(added ? added.id + "/" : "./");
        return;
      }
      status("Åbn Biblo GO! igen, når appen er startet.");
    } catch (error) {
      status(saved ? "Indstillingerne er gemt. Genstart Biblo GO! under Apps." :
        error instanceof SetupError ? error.message : "Kunne ikke gemme indstillingerne. Åbn appen igen.", true);
      $("choices").disabled = $("cancel").disabled = $("retry").disabled = saved;
    }
  }

  if (user.profiles) {
    check(!initial.setup && previous.length && initial.profiles?.length, "Vælg først en højttaler i appens opsætning.");
    $("profiles").hidden = false;
    $("installation").disabled = $("installation").hidden = true;
    $("heading").textContent = "Profiler";
    const rows = editProfiles(initial.profiles, user.profiles);
    $("back").hidden = false;
    status("");
    form.hidden = false;
    form.onsubmit = event => {
      event.preventDefault();
      if (!form.reportValidity()) return;
      apply(async () => {
        const profiles = rows().map(row => ({...row,
          source:initial.profiles.find(({id}) => id === row.id)?.source || pending(row.id)}));
        const options = {...initial, profiles};
        const missing = profiles.filter(({id, source}) => source === pending(id));
        await validateOptions(options, "Profilerne skal have forskellige navne.");
        if (missing.length) {
          const session = await musicAssistant(hass);
          try {
            const pairs = await discover(hass, session.call, previous);
            check(previous.every(old => pairs.some(p => p.player === old.player && p.cast === old.cast &&
              p.ma_id === old.ma_id && p.cast_uuid === old.cast_uuid)),
              "Højttalerne er ændret. Tjek først appens opsætning.");
            status("Klargør lydkilden i Music Assistant…");
            for (const profile of missing) profile.source = await ensureSource(session.call, profile.id);
            await validateOptions(options, "Tjek lydkilderne i Music Assistant.");
          } finally { session.close(); }
        }
        return options;
      });
    };
    return;
  }
  $("profiles").disabled = true;
  let pairs, ma;
  try {
    ma = await musicAssistant(hass);
    pairs = await discover(hass, ma.call, previous);
    await streamOrigin(ma.call);
  } finally {
    ma?.close();
    if (initial.setup && initial.users?.length && previous.length && initial.profiles?.length && initial.ma_origin && initial.go_host) {
      $("cancel").hidden = false;
      $("cancel").onclick = () => apply(() => ({...initial, setup:false}));
    }
  }
  $("library").value = initial.go_host || "";
  render(pairs, previous);
  $("details").textContent = "Adgang gives til " + users.join(", ") + ".";
  form.hidden = false;
  status("");

  form.onsubmit = event => {
    event.preventDefault();
    if (!form.reportValidity()) return;
    const selections = [...document.querySelectorAll("#list input:checked")].map(input => input.value);
    const speakers = pairs.filter(pair => selections.includes(pair.player));
    apply(async () => {
      const go_host = goHost($("library").value);
      check(speakers.length, "Vælg mindst én højttaler.");
      const session = await musicAssistant(hass);
      try {
        const {call} = session;
        const checkSpeakers = async () => {
          const fresh = await discover(hass, call, previous);
          check(speakers.every(pair => fresh.some(match => match.player === pair.player &&
            match.cast === pair.cast && match.ma_id === pair.ma_id && match.cast_uuid === pair.cast_uuid)),
            "Højttalerne er ændret. Åbn appen igen.");
        };
        await checkSpeakers();
        const ma_origin = await streamOrigin(call);
        const profiles = (initial.profiles?.length ? initial.profiles : firstProfiles(initial, hass.user.name || user.username))
          .map(({id, name}) => ({id, name, source:pending(id)}));
        const options = {users, go_host, speakers, ma_origin, profiles, setup:false};
        // Check the complete configuration before creating anything.
        await validateOptions(options, "Kontrollér GO!-adressen og højttalerne.");
        status("Klargør lydkilden i Music Assistant…");
        for (const profile of profiles) profile.source = await ensureSource(call, profile.id);
        await validateOptions(options, "Kontrollér lydkilderne i Music Assistant.");
        await checkSpeakers();
        return options;
      } finally { session.close(); }
    });
  };
}

$("retry").onclick = () => location.reload();
setup().catch(error => {
  status(error instanceof SetupError ? error.message : "Åbn Biblo GO! igen fra Home Assistant.", true);
  $("retry").hidden = false;
});
