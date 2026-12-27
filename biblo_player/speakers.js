"use strict";

// The HA frontend sends the user's speaker commands. Only an explicit
// selection of the idle fast output can request a brief hold from the Cast monitor.
class Speakers {
  constructor() {
    this.outputs = new Map();
    this.origin = null;
    this.id = null;
    this.source = null;
  }

  configure(config) {
    if (!config) return;
    this.outputs = new Map(config.outputs.map(item => [item.player, item]));
    this.origin = config.origin;
    if (this.id !== "manual" && !this.outputs.has(this.id)) this.id = null;
  }

  get hass() {
    try {
      return window.parent.document.querySelector("home-assistant")?.hass;
    } catch {
      return null;
    }
  }

  get available() {
    return this.outputs.size > 0 && !!this.hass?.callService && /^vban_receiver--[a-zA-Z0-9]+:\/\/audio_source\/main$/.test(this.source);
  }

  get name() {
    if (this.id === "manual") return "Music Assistant";
    return this.outputs.get(this.id)?.label || "Vælg højttaler";
  }

  get connected() {
    return [...this.outputs.keys()].find(id => this.isLive(this.hass?.states?.[id]));
  }

  isLive(player) {
    return player?.attributes?.source === "Biblo GO!" &&
      ["playing", "paused", "buffering"].includes(player.state);
  }

  hasBibloLabel(a) {
    return a?.app_name === "Music Assistant" && (a.media_title === "Biblo GO!" ||
      a.media_album_name === "Biblo GO!" && typeof a.media_title === "string" &&
      /^\S.* - Biblo GO!$/.test(a.media_title));
  }

  isBibloCast(a) {
    // A label alone can veto a second room. For controls, exclude queue
    // tracks and announcements that happen to carry a book's title.
    if (!this.hasBibloLabel(a)) return false;
    if (a.media_title === "Biblo GO!") return !a.app_id || a.app_id === "C35B0678";
    return a.app_id === "C35B0678" &&
      this.origin && typeof a.media_content_id === "string" &&
      a.media_content_id.startsWith(this.origin + "/source/") &&
      /^\/source\/[a-f0-9]{32}\//.test(a.media_content_id.slice(this.origin.length));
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
        a.app_id !== "C35B0678" || !this.isBibloCast(a) || !a.media_content_id) return null;
    // HA hides volume and mute when Cast is off. Read the paired MA player
    // then, but always send volume_set directly to this Nest.
    const volume = receiver.state === "off" ? player.attributes : a;
    if (volume.is_volume_muted !== false || !Number.isFinite(volume.volume_level) ||
        volume.volume_level < 0 || volume.volume_level > 1 || this.conflict()) return null;
    return {cast, stream:idle ? null : a.media_content_id, level:Math.round(volume.volume_level * 100)};
  }

  conflict() {
    const {id, outputs, hass, source} = this;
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
          (attrs.source === "Biblo GO!" || attrs.media_content_id === source || this.hasBibloLabel(attrs))) return "other";
    }
    return null;
  }

  async waitFor(state, limit, confirmed = () => true, staged = false) {
    const until = Date.now() + limit;
    let pausedAt;
    while (Date.now() < until) {
      const current = this.check(this.id);
      if (this.isLive(current) && current.state === state && confirmed()) return true;
      // The guard's hold has a 1.5 s budget. An intervening pause
      // shouldn't leave the shelf waiting out the entire load timeout.
      if (staged && this.isLive(current) && current.state === "paused") {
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

  async connect(prepare, current = () => true) {
    if (this.id === "manual") return false;
    const output = this.id;
    const player = this.check(output);
    const conflict = this.conflict();
    if (conflict) throw new Error(conflict);
    if (this.isLive(player) && player.state !== "paused") return false;
    if (["playing", "buffering"].includes(player.state) &&
        !window.confirm("Erstat det, der spiller på " + this.name + "?")) throw new Error("cancel");
    const paused = this.isLive(player) && player.state === "paused";
    const target = paused && this.target(16384); // PLAY
    const cast = this.outputs.get(output).cast;
    const receiver = this.hass.states[cast];
    if (paused && (player.attributes.media_content_id !== this.source ||
        (["playing","buffering","paused"].includes(receiver?.state) &&
          (receiver.state !== "paused" || !this.isBibloCast(receiver.attributes)))))
      throw new Error("changed");
    const snapshot = () => [output,cast].map(id => {
      const s = this.hass?.states?.[id];
      return [s?.state,s?.last_changed,s?.attributes?.media_content_id,s?.attributes?.source];
    });
    const before = snapshot(), start = Date.now();
    const {timer: timerId, fast} = this.outputs.get(output);
    const timer = () => timerId ? this.hass.states[timerId] : null;
    const sleep = timer()?.last_updated;
    const idle = state => ["idle", "off"].includes(state);
    const stage = !!fast && !document.hidden &&
      idle(player.state) && idle(receiver?.state);
    const prepared = prepare && await prepare(!!target, stage);
    const verify = () => {
      if (!current() || output !== this.id) throw new Error("cancel");
      this.check(output);
      const t = timer();
      if (this.hass.connected === false || this.hass.connection?.connected === false ||
          this.conflict() || (prepared?.sleepUntil && Date.now() >= prepared.sleepUntil * 1000) ||
          sleep !== t?.last_updated ||
          (target && timerId && t?.state !== "idle" &&
            !(t?.state === "active" && Date.parse(t.attributes.finishes_at) > Date.now())))
        throw new Error("changed");
    };
    verify();
    if (JSON.stringify(snapshot()) !== JSON.stringify(before) ||
        (target && this.target(16384)?.stream !== target.stream)) throw new Error("changed");
    if (prepared?.stage !== undefined && (!stage || document.hidden || prepared.native || prepared.reuse ||
        typeof prepared.stage !== "string" || !/^[0-9a-f]{24}$/.test(prepared.stage))) throw new Error("changed");
    if (prepared?.native || prepared?.reuse) {
      if (!target || document.hidden || Date.now() - start > 2000) throw new Error("changed");
      await this.resume(target, () => current() && this.id === output);
      verify();
      // On a switch the previous book is detached and only the explicit
      // ticket can start the selection. We do not own a new MA connection.
      return prepared.reuse ? false : "native";
    }
    // Arm the new book only once startup transients have settled.
    await this.hass.callService("media_player", "play_media", {
      entity_id: this.id, media_content_type: "music", media_content_id: this.source,
      ...(prepared?.stage ? {extra:{biblo_start:prepared.stage}} : {}),
    });
    if (prepare && !await this.waitFor("playing", 15000, () => {
      verify();
      if (this.hass.states[output].attributes.media_content_id !== this.source) throw new Error("changed");
      return !target || !!this.target(16384);
    }, !!prepared?.stage)) {
      verify();
      if (prepared?.stage) throw new Error("changed");
      if (!target) await this.stop();
      throw new Error("speaker");
    }
    return true;
  }

  async pause() {
    if (this.id === "manual" || !this.id) return;
    const player = this.check(this.id);
    if (!this.isLive(player) || player.state === "paused") return;
    // MA's VBAN source rejects media_pause. Only pause the corresponding
    // Cast receiver if both entities still identify this Biblo stream.
    const castId = this.outputs.get(this.id).cast;
    const receiver = () => {
      const cast = this.hass?.states?.[castId];
      if (!this.isBibloCast(cast?.attributes) ||
          cast.attributes.group_members?.length > 1) return null;
      return cast.state;
    };
    if (player.attributes.media_content_id !== this.source ||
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

  async stop() {
    if (this.id === "manual" || !this.id) return;
    const player = this.check(this.id);
    if (!this.isLive(player)) return;
    // MA can still say Biblo while Cast is playing a household announcement.
    // Stop GO! locally, but never send Stop into a receiver takeover.
    const receiver = this.hass.states[this.outputs.get(this.id).cast];
    const a = receiver?.attributes;
    if (player.attributes.media_content_id !== this.source || !receiver ||
        ["unknown", "unavailable"].includes(receiver.state) || this.conflict() ||
        (["playing", "paused", "buffering"].includes(receiver.state) &&
          !this.isBibloCast(a))) throw new Error("changed");
    await this.hass.callService("media_player", "media_stop", {entity_id: this.id});
  }
}
