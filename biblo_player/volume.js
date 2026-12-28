"use strict";

// The HA template player publishes volume intents only. The visible shelf is
// the sole writer, for both Android Media controls and its own buttons.
class Volume {
  static maxAge = 900;

  constructor(speakers, enabled, render, failed) {
    this.speakers = speakers;
    this.enabled = enabled;
    this.render = render;
    this.failed = failed;
    this.session = null;
    this.android = /Android/.test(navigator.userAgent) && /Home Assistant\//.test(navigator.userAgent);
  }

  target() {
    if (!this.enabled() || document.hidden || this.android && !this.foreground()) return null;
    return this.speakers.volumeTarget;
  }

  foreground() {
    return this.android && !document.hidden && window.parent.document.hasFocus() &&
      window.frameElement?.checkVisibility() &&
      /^\/(?:(?:app|hassio\/ingress)\/)?(?:[a-f0-9]{8}|local)_biblo_player(?:\/|$)/.test(window.parent.location.pathname);
  }

  announce(session, active) {
    const hass = this.speakers.hass;
    if (!session.view || hass?.connection !== session.connection || !session.connection.connected) return;
    session.next = Date.now() + 3500;
    hass.callWS({type:"fire_event", event_type:"biblo_volume_view",
      event_data:{view:session.view, speaker:session.cast, active}}).catch(() => {});
  }

  release(session) {
    if (!session.view) return;
    this.announce(session, false);
    session.view = null;
    if (session.unsubscribe) Promise.resolve(session.unsubscribe()).catch(() => {});
    session.unsubscribe = null;
  }

  listen(session) {
    const hass = this.speakers.hass;
    if (!session.stream || !this.android || !hass.callWS || !session.connection?.connected || !hass.user?.id) {
      this.release(session);
      return;
    }
    if (session.view) {
      if (session.unsubscribe && Date.now() >= session.next) this.announce(session, true);
      return;
    }
    if (Date.now() < session.retry) return;
    // getRandomValues is also available on local HTTP origins.
    const view = session.view = "view" + Array.from(crypto.getRandomValues(new Uint8Array(16)),
      n => n.toString(16).padStart(2, "0")).join("");
    session.connection.subscribeEvents(event => {
      if (this.session !== session || session.view !== view || event.data?.view !== view ||
          event.context?.user_id !== hass.user.id || !this.foreground() ||
          !(Math.abs(Date.now() - Date.parse(event.time_fired)) < 2500)) return;
      const {change, level} = event.data;
      if (change === "up" || change === "down") this.step(change === "up" ? 1 : -1);
      if (change === "set" && Number.isFinite(level) && level >= 0 && level <= 1)
        this.set(Math.round(level * 100));
    }, "biblo_volume_request").then(unsubscribe => {
      if (session.view !== view) return unsubscribe();
      session.unsubscribe = unsubscribe;
      this.refresh();
    }).catch(() => {
      if (session.view === view) {
        session.view = null;
        session.retry = Date.now() + 15000;
      }
    });
  }

  close() {
    if (this.session) {
      this.release(this.session);
      clearTimeout(this.session.timer);
      this.session = null;
    }
    this.render(null);
  }

  current(s, target) {
    return s && s === this.session && s.cast === target?.cast && s.stream === target.stream &&
      s.connection === this.speakers.hass.connection;
  }

  refresh() {
    const target = this.target();
    if (!target) return this.close();
    if (!this.current(this.session, target)) {
      this.close();
      this.session = {...target, connection:this.speakers.hass.connection, retry:0, next:0};
    }
    const s = this.session;
    this.syncLevel(s, target);
    this.render(s.level);
    this.listen(s);
  }

  syncLevel(s, target) {
    if (s.pending || s.sending) return;
    if (s.level === target.level) s.until = 0;
    if (!(Date.now() < s.until)) s.level = target.level;
  }

  step(delta) {
    const s = this.session;
    const target = this.target();
    if (!this.current(s, target)) return;
    this.syncLevel(s, target);
    this.set(Math.min(100, Math.max(0, s.level + delta)));
  }

  set(level) {
    const s = this.session;
    if (!Number.isInteger(level) || level < 0 || level > 100 || !this.current(s, this.target())) return;
    if (s.level === level) return;
    s.level = level;
    this.render(level);
    // Keep at most one in flight and one recent value, even on a long press.
    s.pending = Date.now();
    if (!s.sending && !s.timer) this.flush(s);
  }

  // Starting playback closes this session. Give the last slider value a
  // chance to reach HA first, within the same freshness limit as flush().
  async settle() {
    const s = this.session;
    if (!s?.pending && !s?.sending) return true;
    const until = Date.now() + Volume.maxAge;
    while (Date.now() < until && this.current(s, this.target())) {
      if (!s.pending && !s.sending) return true;
      await new Promise(resolve => setTimeout(resolve, 20));
    }
    if (s === this.session) this.close();
    return false;
  }

  async flush(s) {
    s.timer = null;
    if (!this.current(s, this.target()) || Date.now() - s.pending > Volume.maxAge) {
      if (s === this.session) this.close();
      return;
    }
    s.sending = true;
    try {
      await this.speakers.verifyIdentity();
      // Combine taps received during the lookup into the latest absolute level.
      if (!this.current(s, this.target()) || Date.now() - s.pending > Volume.maxAge) throw new Error("changed");
      s.pending = null;
      await this.speakers.hass.callService("media_player", "volume_set",
        {entity_id:s.cast, volume_level:s.level / 100});
      s.until = Date.now() + 650;  // allow a Cast state report to catch up
      if (this.session === s && s.pending) s.timer = setTimeout(() => this.flush(s), 75);
    } catch {
      if (this.session === s) {
        this.close();
        this.failed();
      }
    } finally {
      s.sending = false;
    }
  }
}
