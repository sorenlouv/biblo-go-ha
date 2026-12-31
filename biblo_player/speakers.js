"use strict";

// The HA frontend sends the user's speaker commands. Only an explicit selection of
// the fast output, with nothing playing there, can request a brief hold from the Cast monitor.
class Speakers {
  constructor() {
    this.outputs = new Map();
    this.origin = null;
    this.id = null;
    this.source = null;
    this.sent = null;
    this.sourceName = "Biblo GO!";
  }

  configure({speakers, source, profile}) {
    this.outputs = new Map(speakers.outputs.map(item => [item.player, item]));
    this.origin = speakers.origin;
    this.profile = profile;
    this.sourceName = profile > 1 ? "Biblo GO! " + profile : "Biblo GO!";
    this.source = source;
    if (!this.outputs.has(this.id)) {
      this.id = this.outputs.size === 1 ? this.outputs.keys().next().value : null;
    }
  }

  get hass() {
    try {
      return window.parent.document.querySelector("home-assistant")?.hass;
    } catch {
      return null;
    }
  }

  get available() {
    return this.outputs.size > 0 && !!this.hass?.callService && !!this.hass.callWS && /^vban_receiver--[a-zA-Z0-9]+:\/\/audio_source\/main$/.test(this.source);
  }

  get name() {
    return this.outputs.get(this.id)?.label || "Vælg højttaler";
  }

  get connected() {
    return [...this.outputs.keys()].find(id => this.isLive(this.hass?.states?.[id]));
  }

  isLive(player) {
    return player?.attributes?.source === this.sourceName &&
      ["playing", "paused", "buffering"].includes(player.state);
  }

  hasBibloLabel(a) {
    return a?.app_name === "Music Assistant" && (a.media_title === this.sourceName ||
      a.media_album_name === this.sourceName && typeof a.media_title === "string" &&
      /^\S.* - Biblo GO!$/.test(a.media_title));
  }

  castPair(a) {
    // A label alone can veto a second room. For controls, exclude queue
    // tracks and announcements that happen to carry a book's title.
    if (!this.hasBibloLabel(a) || a.app_id !== "C35B0678" || !this.origin ||
        typeof a.media_content_id !== "string" || !a.media_content_id.startsWith(this.origin)) return null;
    const path = a.media_content_id.slice(this.origin.length);
    return /^\/source\/[a-f0-9]{32}\/([\w-]+\/[a-f0-9-]+)\.(?:wav|mp3|aac|flac(?:\/index\.m3u8)?)$/.exec(path)?.[1];
  }

  unchangedPair() {
    const snapshot = () => JSON.stringify([this.id, this.outputs.get(this.id)?.cast].map(entity => {
      const s = this.hass?.states?.[entity], a = s?.attributes;
      return [entity, s?.state, s?.last_changed, a?.media_content_id, a?.source,
        a?.app_id, a?.app_name, a?.media_title, a?.media_album_name];
    }));
    const before = snapshot();
    return () => snapshot() === before;
  }

  async verifyIdentity(current = this.unchangedPair()) {
    const {id:player, hass} = this;
    const cast = this.outputs.get(player)?.cast;
    if (!cast || !hass?.callWS || hass.connected === false || hass.connection?.connected === false)
      throw new Error("changed");
    const timeout = AbortSignal.timeout(2000);
    const [ma, receiver] = await Promise.all([player, cast].map(entity_id =>
      hass.callWS({type:"config/entity_registry/get", entity_id}))).catch(error => {
        throw new Error(error?.code === "not_found" ? "changed" : "offline");
      });
    if (ma?.entity_id !== player || ma.platform !== "music_assistant" || ma.disabled_by ||
        receiver?.entity_id !== cast || receiver.platform !== "cast" || receiver.disabled_by)
      throw new Error("changed");
    const {matched} = await api("../" + this.profile + "/speaker", {player, cast, ma_id:ma.unique_id,
      cast_uuid:receiver.unique_id}, timeout);
    if (!matched || !this.hass || !current() || this.hass.connection !== hass.connection ||
        this.hass.connected === false || hass.connection?.connected === false)
      throw new Error("changed");
    const state = this.hass.states[cast];
    const pair = this.castPair(state?.attributes);
    if (pair && this.isLive(this.hass.states[player]) && !["idle", "off"].includes(state.state) &&
        pair !== ma.unique_id + "/" + receiver.unique_id) throw new Error("changed");
  }

  check(id) {
    if (!this.available || !this.outputs.has(id)) throw new Error("speaker");
    const player = this.hass.states[id];
    if (!player || ["unknown", "unavailable"].includes(player.state)) throw new Error("speaker");
    if (player.attributes.group_members?.length > 1) throw new Error("group");
    return player;
  }

  get volumeTarget() {
    return this.target(4, {idleVolume:true}); // VOLUME_SET
  }

  // Only explicit shelf volume input may use an idle pair. Native Play
  // and the playback clock need a matching Biblo stream.
  target(feature, {idleVolume = false} = {}) {
    const {id, outputs, hass, source, available} = this;
    if (!available || !outputs.has(id) || hass.connected === false ||
        hass.connection?.connected === false) return null;
    const cast = outputs.get(id).cast;
    const player = hass.states?.[id], receiver = hass.states?.[cast];
    const a = receiver?.attributes;
    if (!player?.attributes || !(a?.supported_features & feature)) return null;
    const idle = idleVolume && feature === 4 &&
      [player, receiver].every(p => ["idle", "off"].includes(p?.state));
    if (idle) {
      if (a.is_volume_muted || player.attributes.is_volume_muted) return null;
    } else if (!this.isLive(player) || player.attributes.media_content_id !== source ||
        !["playing", "paused"].includes(player.state) || receiver.state !== player.state ||
        !this.castPair(a)) return null;
    // HA hides volume and mute when Cast is off. Read the paired MA player
    // then, but always send volume_set directly to this Nest.
    const volume = receiver.state === "off" ? player.attributes : a;
    if (volume.is_volume_muted !== false || !Number.isFinite(volume.volume_level) ||
        volume.volume_level < 0 || volume.volume_level > 1 || this.conflict()) return null;
    return {cast, stream:idle ? null : a.media_content_id, level:Math.round(volume.volume_level * 100)};
  }

  conflict(id = this.id) {
    const {outputs, hass, source} = this;
    const cast = outputs.get(id).cast;
    // Include group coordinators and other active MA players. No fallback to
    // whichever room happens to be playing when a delayed command arrives.
    for (const entity in hass.states) {
      if (!entity.startsWith("media_player.")) continue;
      const state = hass.states[entity], attrs = state.attributes;
      const members = attrs.group_members || [];
      if (!Array.isArray(members) ||
          members.some(m => m !== entity && [entity, m].some(e => e === id || e === cast))) return "group";
      if (entity !== id && entity !== cast && ["playing","paused","buffering"].includes(state.state) &&
          (attrs.source === this.sourceName || attrs.media_content_id === source || this.hasBibloLabel(attrs))) return "other";
    }
    return null;
  }

  async waitFor(state, limit, confirmed, staged = () => false) {
    const until = Date.now() + limit;
    let pausedAt;
    while (Date.now() < until) {
      const current = this.check(this.id);
      if (this.isLive(current) && current.state === state && await confirmed()) return true;
      // The guard's hold has a 1.5 s budget. An intervening pause
      // shouldn't leave the shelf waiting out the entire load timeout.
      if (staged() && this.isLive(current) && current.state === "paused") {
        pausedAt ??= Date.now();
        if (Date.now() - pausedAt > 2500) return false;
      } else pausedAt = undefined;
      await new Promise(resolve => setTimeout(resolve, 120));
    }
    return false;
  }

  async resume(target, current) {
    // Delivery can be uncertain even when the service call throws. Once sent,
    // never follow PLAY with another PLAY, a LOAD or a cleanup Stop.
    try {
      await this.hass.callService("media_player", "media_play", {entity_id:target.cast});
    } catch {
      throw new Error("resume");
    }
    const until = Date.now() + 3000;
    while (Date.now() < until) {
      if (!current()) throw new Error("cancel");
      const receiver = this.hass?.states?.[target.cast];
      if (receiver?.attributes?.media_content_id !== target.stream ||
          !this.isLive(this.check(this.id))) throw new Error("changed");
      if (receiver.state === "playing" && this.target(16384)?.stream === target.stream) return;
      await new Promise(resolve => setTimeout(resolve, 70));
    }
    throw new Error("resume");
  }

  // What a start would cut off here, or null when nothing can be heard.
  playing(id) {
    const states = [id, this.outputs.get(id).cast].map(entity => this.hass?.states?.[entity]);
    if (states.some(s => !s || ["unknown", "unavailable"].includes(s.state))) throw new Error("speaker");
    if (states.every(s => ["idle", "off", "paused"].includes(s.state))) return null;
    // The next book in a queue keeps the stream but changes the title.
    return JSON.stringify(states.map(s => [s.attributes?.media_content_id, s.attributes?.media_title]));
  }

  // One answer covers what played then, not something started since.
  mayReplace(id, agreed) {
    const playing = this.playing(id);
    return !playing || playing === agreed ||
      window.confirm("Erstat afspilningen på " + this.outputs.get(id).label + "?");
  }

  // End this shelf's stream here, so that another speaker can take the book.
  // Tell whether someone paused the old speaker by hand before it stopped.
  async leave(next) {
    const {cast} = this.outputs.get(this.id);
    let paused = false;
    this.sent = null;
    if (this.connected) await this.stop(() => {
      paused = [this.id, cast].some(entity => this.hass?.states?.[entity]?.state === "paused");
      return true;
    });
    const until = Date.now() + 5000;
    while (this.conflict(next) === "other") {
      if (Date.now() >= until) throw new Error("other");
      await new Promise(resolve => setTimeout(resolve, 120));
    }
    this.id = next;
    return paused;
  }

  async connect(prepare, current = () => true, agreed) {
    // A new start replaces whatever an earlier one left outstanding.
    this.sent = null;
    const output = this.id;
    const player = this.check(output);
    const conflict = this.conflict();
    if (conflict) throw new Error(conflict);
    const cast = this.outputs.get(output).cast;
    const receiver = this.hass.states[cast];
    const idle = state => ["idle", "off"].includes(state);
    if (!receiver || ["unknown", "unavailable"].includes(receiver.state)) throw new Error("changed");
    const unchanged = this.unchangedPair();
    const {timer: timerId, fast} = this.outputs.get(output);
    const timer = () => timerId ? this.hass.states[timerId] : null;
    const sleep = timer()?.last_updated;
    await this.verifyIdentity(unchanged);
    if (!current() || this.conflict() || sleep !== timer()?.last_updated)
      throw new Error("changed");
    const live = this.isLive(player);
    const paused = live && player.state === "paused";
    if (live) {
      const sameStream = this.castPair(receiver.attributes) &&
        (paused ? receiver.state === "paused" : ["playing", "buffering"].includes(receiver.state));
      if (player.attributes.media_content_id !== this.source || !(sameStream || paused && idle(receiver.state)))
        throw new Error("changed");
      if (!paused) return false;
    } else if (!this.mayReplace(output, agreed)) throw new Error("cancel");
    const target = paused && this.target(16384); // PLAY
    const stage = !!fast && !document.hidden &&
      [player, receiver].every(({state}) => idle(state) || state === "paused");
    const start = Date.now();
    const prepared = await prepare(!!target, stage);
    const verify = () => {
      if (!current() || output !== this.id) throw new Error("cancel");
      this.check(output);
      const t = timer();
      if (this.hass.connected === false || this.hass.connection?.connected === false ||
          this.conflict() || (prepared.sleepUntil && Date.now() >= prepared.sleepUntil * 1000) ||
          sleep !== t?.last_updated ||
          (target && timerId && t?.state !== "idle" &&
            !(t?.state === "active" && Date.parse(t.attributes.finishes_at) > Date.now())))
        throw new Error("changed");
    };
    await this.verifyIdentity(unchanged);
    verify();
    if (target && this.target(16384)?.stream !== target.stream) throw new Error("changed");
    if (prepared.stage !== undefined && (!stage || document.hidden || prepared.native || prepared.reuse ||
        typeof prepared.stage !== "string" || !/^[0-9a-f]{24}$/.test(prepared.stage))) throw new Error("changed");
    if (prepared.native || prepared.reuse) {
      if (!target || document.hidden || Date.now() - start > 2000) throw new Error("changed");
      await this.resume(target, () => current() && this.id === output);
      if (prepared.reuse) await this.verifyIdentity();
      verify();
      // On a switch the previous book is detached and only the explicit
      // ticket can start the selection. We do not own a new MA connection.
      return prepared.reuse ? false : "native";
    }
    // Arm the new book only once startup transients have settled. A load over
    // a paused book has shown only when the receiver plays or buffers again.
    // MA can report sooner, and a paused, idle or closed receiver may still
    // show the old session or its end, whatever address it names. Only the
    // monitor's hold pauses a stream other than the one the load replaced.
    const replaced = prepared.stage && receiver.state === "paused" && receiver.attributes.media_content_id;
    const old = () => {
      const now = this.hass?.states?.[cast];
      return paused && !["playing", "buffering"].includes(now?.state) &&
        !(replaced && now?.state === "paused" && now.attributes.media_content_id !== replaced);
    };
    this.sent = {id:output, until:Date.now() + 15000, old};
    await this.hass.callService("media_player", "play_media", {
      entity_id: this.id, media_content_type: "music", media_content_id: this.source,
      ...(prepared.stage ? {extra:{biblo_start:prepared.stage}} : {}),
    });
    // Both players can buffer or briefly pause during the final registry check.
    const ready = async () => {
      verify();
      const active = this.hass.states[cast];
      if (active?.state !== "playing" || !this.castPair(active.attributes)) return false;
      const stream = active.attributes.media_content_id;
      await this.verifyIdentity(current);
      verify();
      const ma = this.hass.states[output], now = this.hass.states[cast];
      if (ma.state !== "playing" || now?.state !== "playing") return false;
      if (!this.isLive(ma) || ma.attributes.media_content_id !== this.source ||
          !this.castPair(now.attributes) || now.attributes.media_content_id !== stream)
        throw new Error("changed");
      return !target || !!this.target(16384);
    };
    if (!await this.waitFor("playing", 15000, ready, () => prepared.stage && !old())) {
      verify();
      if (prepared.stage) throw new Error("changed");
      if (!target) await this.stop();
      throw new Error("speaker");
    }
    this.sent = null;
    return true;
  }

  async pause() {
    if (!this.id) return;
    const player = this.check(this.id);
    if (!this.isLive(player) || player.state === "paused") return;
    await this.verifyIdentity();
    return this.pauseVerified(player);
  }

  async pauseVerified(player) {
    // MA's VBAN source rejects media_pause. Only pause the corresponding
    // Cast receiver if both entities still identify this Biblo stream.
    const castId = this.outputs.get(this.id).cast;
    const receiver = () => {
      const cast = this.hass?.states?.[castId];
      if (!this.castPair(cast?.attributes) ||
          cast.attributes.group_members?.length > 1) return null;
      return cast.state;
    };
    if (this.conflict() || player.attributes.media_content_id !== this.source ||
        !["playing", "buffering", "paused"].includes(receiver())) throw new Error("pause");
    if (receiver() !== "paused") {
      try {
        await this.hass.callService("media_player", "media_pause", {entity_id: castId});
      } catch {
        throw new Error("pause");
      }
    }
    if (!await this.waitFor("paused", 3500, () => receiver() === "paused")) throw new Error("pause");
  }

  // A Stop tap can precede the speaker's report of a load this shelf sent, or
  // land while its players still disagree. End that stream once it is ours
  // alone, unless the user acts again first. Never repeat a sent Stop.
  async stopLate({id, until, old}, current) {
    const wanted = () => current() && id === this.id;
    while (wanted() && Date.now() < until) {
      const attempt = {};
      try {
        if (await this.halt(current, attempt)) return;
      } catch {
        if (attempt.sent) return;
      }
      await new Promise(resolve => setTimeout(resolve, 120));
    }
    // The load never showed. The one Stop ends the paused session it was sent over.
    if (wanted() && old?.()) await this.halt(current).catch(() => {});
  }

  async stop(current) {
    if (!this.id) return;
    const pending = current && this.sent?.id === this.id && Date.now() < this.sent.until && this.sent;
    const attempt = {};
    try {
      if (await this.halt(current, attempt) || !pending) return;
    } catch (error) {
      if (!pending || attempt.sent || Date.now() >= pending.until) throw error;
    }
    this.stopLate(pending, current).catch(() => {});
  }

  async halt(current, attempt = {}) {
    const player = this.check(this.id);
    if (!this.isLive(player)) return false;
    // Stop now would end only the session our outstanding load replaces, and
    // that load would still start. The watch sends it once the new stream shows.
    if (current && this.sent?.id === this.id && Date.now() < this.sent.until && this.sent.old?.()) return false;
    await this.verifyIdentity();
    // MA can still say Biblo while Cast is playing a household announcement.
    // Stop GO! locally, but never send Stop into a receiver takeover.
    const receiver = this.hass.states[this.outputs.get(this.id).cast];
    const a = receiver?.attributes;
    if (player.attributes.media_content_id !== this.source || !receiver ||
        ["unknown", "unavailable"].includes(receiver.state) || this.conflict() ||
        (["playing", "paused", "buffering"].includes(receiver.state) &&
          !this.castPair(a))) throw new Error("changed");
    if (current && !current()) return false;
    attempt.sent = true;
    // One Stop answers the outstanding start. A later tap is a new decision.
    if (this.sent?.id === this.id) this.sent = null;
    await this.hass.callService("media_player", "media_stop", {entity_id: this.id});
    return true;
  }
}
