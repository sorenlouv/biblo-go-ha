// Run node --test tests/speakers.test.js. No HA or network.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");
const {entry, stream, api} = require("./registry");

const script = fs.readFileSync(path.join(__dirname, "../biblo_player/speakers.js"), "utf8");
const id = "media_player.music_a";
const mini = "media_player.music_b";
const castAudio = "media_player.cast_a";
const castMini = "media_player.cast_b";
const options = require("./options.json");
const config = {origin:options.ma_origin, outputs:options.speakers};
const source = "vban_receiver--Example://audio_source/main";

function cast(state, room = id, session) {
  return {state, attributes:{app_name:"Music Assistant", app_id:"C35B0678",
    media_title:"Biblo GO!", media_content_id:stream(room, session)}};
}

function biblo(state) {
  return {state, attributes:{source:"Biblo GO!", media_content_id:source, group_members:[]}};
}

function mount({ state = "idle", group = [], allow = false, uri = source, globals = {} } = {}) {
  const calls = [];
  const hass = {
    callWS:entry,
    states: {[id]: {state, attributes: { group_members: group } }, [castAudio]:cast(state)},
    callService: (...args) => {
      calls.push(args);
      if (args[1] === "play_media") {
        const player = args[2].entity_id;
        hass.states[player] = biblo("playing");
        hass.states[player === mini ? castMini : castAudio] = cast("playing", player);
      }
      if (args[1] === "media_pause") {
        const receiver = args[2].entity_id;
        if (![castAudio,castMini].includes(receiver)) throw new Error("VBAN cannot pause");
        hass.states[receiver].state = "paused";
        hass.states[receiver === castMini ? mini : id].state = "paused";
      }
    },
  };
  const speakers = vm.runInNewContext(script + "\nnew Speakers()", {
    api, AbortSignal,
    setTimeout, document:{hidden:false}, window: {parent: {document: {querySelector: () => ({hass})}}, confirm: () => allow},
    ...globals,
  });
  speakers.configure({speakers:config, source:uri, profile:1});
  speakers.id = id;
  return {calls, speakers, hass};
}

test("no autoplay, no volume change, only selected MA player", async () => {
  const { calls, speakers } = mount();
  assert.equal(calls.length, 0);
  await speakers.connect(async () => ({ticket:"book"}));
  assert.deepEqual(JSON.parse(JSON.stringify(calls)), [["media_player", "play_media", {
    entity_id: id, media_content_type: "music", media_content_id: source,
  }]]);
});
test("rejects offline, grouped and unconfirmed busy speakers", async () => {
  for (const options of [{state: "unavailable"}, {group: [id, "other"]}, {state: "playing"}]) {
    const {calls, speakers} = mount(options);
    await assert.rejects(speakers.connect(assert.fail));
    assert.equal(calls.length, 0);
  }
});
test("only offers VBAN sources", () => {
  for (const uri of ["", "http://example.org", "spotify://track/test"]) {
    assert.equal(mount({uri}).speakers.available, false);
  }
});
test("an idle MA player cannot silently replace a playing Cast receiver", async () => {
  for (const state of ["playing","buffering"]) {
    const {calls, speakers, hass} = mount();
    hass.states[castAudio] = {state, attributes:{app_name:"Other"}};
    await assert.rejects(speakers.connect(assert.fail), /cancel/);
    assert.deepEqual(calls, []);
  }
});
test("starts over a paused speaker or an agreed replacement without asking", async () => {
  for (const [state, change, starts] of [["paused",null,true],["playing",null,true],
    ["playing",[id,"media_content_id"],false],["playing",[castAudio,"media_title"],false]]) {
    let asked = 0;
    const {calls, speakers, hass} = mount({globals:{window:{confirm:() => {asked++; return false;}}}});
    Object.defineProperty(speakers, "hass", {value:hass});
    hass.states[id] = {state, attributes:{source:"Biblo GO! 2", media_content_id:"other"}};
    hass.states[castAudio] = {state, attributes:{app_name:"Music Assistant", media_title:"Biblo GO! 2"}};
    const agreed = speakers.playing(id);
    // An answer about one story never covers the next.
    if (change) hass.states[change[0]].attributes[change[1]] = "newer";
    const start = speakers.connect(async () => ({ticket:"book"}), () => true, agreed);
    if (starts) assert.equal(await start, true);
    else await assert.rejects(start, /cancel/);
    assert.equal(asked, starts ? 0 : 1);
    assert.deepEqual(calls.map(c => c[1]), starts ? ["play_media"] : []);
  }
});
test("leaving a speaker stops only this stream and waits for both its players", async () => {
  const {speakers, hass} = mount();
  hass.states[id] = biblo("playing");
  hass.states[castAudio] = cast("playing");
  hass.states[mini] = {state:"idle", attributes:{}};
  hass.states[castMini] = {state:"idle", attributes:{}};
  const calls = [];
  hass.callService = async (...args) => {
    calls.push(args);
    hass.states[id].state = "idle";
    setTimeout(() => hass.states[castAudio].state = "off", 200);
  };
  assert.equal(await speakers.leave(mini), false);
  assert.equal(hass.states[castAudio].state, "off");
  assert.equal(speakers.id, mini);
  assert.equal(JSON.stringify(calls), JSON.stringify([["media_player", "media_stop", {entity_id:id}]]));
});
test("a pause by hand before the old speaker stops is noticed, even during its identity check", async () => {
  for (const entity of [id, castAudio]) {
    const {speakers, hass} = mount();
    hass.states[id] = biblo("playing");
    hass.states[castAudio] = cast("playing");
    hass.states[mini] = {state:"idle", attributes:{}};
    hass.states[castMini] = {state:"idle", attributes:{}};
    const verify = speakers.verifyIdentity;
    speakers.verifyIdentity = async function() {
      await verify.call(this);
      hass.states[entity].state = "paused";
    };
    hass.callService = async () => {hass.states[id].state = hass.states[castAudio].state = "idle";};
    assert.equal(await speakers.leave(mini), true);
    assert.equal(speakers.id, mini);
  }
});
test("a speaker that will not let go keeps the choice where the book is", async () => {
  let now = 0;
  const {speakers, hass} = mount({globals:{Date:{now:() => now += 1000, parse:Date.parse}}});
  hass.states[id] = biblo("playing");
  hass.states[castAudio] = cast("playing");
  hass.callService = async () => {};
  await assert.rejects(speakers.leave(mini), /other/);
  assert.equal(speakers.id, id);
});
test("a Biblo label cannot authorize a different source, app or stream owner", async () => {
  for (const change of [
    states => {states[id].attributes.media_content_id = "other";},
    states => {states[castAudio].attributes.app_name = "Other";},
    states => {states[castAudio].attributes.media_content_id = stream(mini);},
    states => {states[castAudio].state = "idle";},
  ]) {
    const {calls, speakers, hass} = mount({state:"playing", allow:true});
    hass.states[id] = biblo("playing");
    change(hass.states);
    await assert.rejects(speakers.connect(assert.fail), /changed/);
    assert.deepEqual(calls, []);
  }
});
test("reassigned entities block transport controls, including a change during prepare", async () => {
  for (const entity of [id, castAudio]) {
    const {calls, speakers, hass} = mount();
    await assert.rejects(speakers.connect(async () => {
      hass.callWS = msg => msg.entity_id === entity ? {...entry(msg), unique_id:"replacement"} : entry(msg);
    }), /changed/);
    hass.states[id] = biblo("playing");
    hass.states[castAudio] = cast("playing");
    await assert.rejects(speakers.connect(assert.fail), /changed/);
    await assert.rejects(speakers.pause(), /changed/);
    await assert.rejects(speakers.stop(), /changed/);
    assert.deepEqual(calls, []);
  }
});
test("the final check tolerates buffering and staged pauses, but never a takeover", async () => {
  for (const transition of ["buffering", "paused", "takeover"]) {
    const {speakers, hass} = mount();
    hass.callService = async () => {
      hass.states[id] = biblo("playing");
      hass.states[castAudio] = cast("playing");
      hass.callWS = msg => {
        hass.callWS = entry;
        if (transition === "takeover") hass.states[castAudio].attributes.app_name = "Other";
        else {
          hass.states[castAudio].state = transition;
          if (transition === "paused") hass.states[id].state = "paused";
          setTimeout(() => hass.states[castAudio].state = hass.states[id].state = "playing", 25);
        }
        return entry(msg);
      };
    };
    const start = speakers.connect(async () => ({ticket:"book",
      stage:transition === "paused" ? "a".repeat(24) : undefined}));
    if (transition === "takeover") await assert.rejects(start, /changed/);
    else {
      assert.equal(await start, true);
      assert.equal(hass.states[castAudio].state, "playing");
    }
  }
});

test("a missing registry entry blocks playback but an idle speaker needs no command", async () => {
  const {calls, speakers, hass} = mount();
  hass.callWS = async () => { throw {code:"not_found"}; };
  await speakers.stop();
  await speakers.pause();
  await assert.rejects(speakers.connect(assert.fail), /changed/);
  assert.deepEqual(calls, []);
});

test("pause and stop cannot follow a new session during an identity check", async () => {
  for (const action of ["pause", "stop"]) {
    const {calls, speakers, hass} = mount({state:"playing"});
    hass.states[id] = biblo("playing");
    hass.callWS = msg => {
      hass.states[castAudio].attributes.media_content_id = stream(id, "b".repeat(32));
      return entry(msg);
    };
    await assert.rejects(speakers[action](), /changed/);
    assert.deepEqual(calls, []);
  }
});

test("a matching Cast stream may rebuffer during a book switch", async () => {
  const {calls, speakers, hass} = mount({state:"buffering"});
  hass.states[id] = biblo("playing");
  assert.equal(await speakers.connect(assert.fail), false);
  assert.deepEqual(calls, []);
});

test("resuming a book on an already connected speaker doesn't recast", async () => {
  const {calls, speakers, hass} = mount({state:"playing"});
  hass.states[id] = biblo("playing");
  await speakers.connect(assert.fail);
  assert.equal(calls.length, 0);
  await speakers.stop();
  assert.equal(calls[0][1], "media_stop");
  assert.equal(calls[0][2].entity_id, id);
});
test("stale MA cannot stop a Cast announcement during a room change", async () => {
  for (const attrs of [{media_title:"Notice"}, {app_name:"Other"}, {app_id:"OTHER"},
                       {group_members:[id, mini]}]) {
    const {calls, speakers, hass} = mount({state:"playing"});
    hass.states[id] = biblo("playing");
    Object.assign(hass.states[castAudio].attributes, attrs);
    await assert.rejects(speakers.stop(), /changed/);
    assert.equal(calls.length, 0);
  }
});
test("never stop another source, never wake a second speaker", async () => {
  const {calls, speakers, hass} = mount({state:"playing", allow:true});
  hass.states[id].attributes.source = "Spotify";
  hass.states[mini] = {state:"playing", attributes:{source:"Biblo GO!"}};
  await speakers.stop();
  await assert.rejects(speakers.connect(assert.fail), /other/);
  assert.equal(calls.length, 0);
});

test("shelf pause targets only a playing, ungrouped Biblo stream", async () => {
  const { calls, speakers, hass } = mount({state:"playing"});
  const player = hass.states[id];
  await speakers.pause();
  player.attributes.source = "Biblo GO!";
  player.attributes.media_content_id = source;
  player.state = "paused";
  await speakers.pause();
  player.state = "playing";
  player.attributes.group_members = [id,mini];
  await assert.rejects(speakers.pause(), /group/);
  player.attributes.group_members = [];
  await speakers.pause();
  assert.deepEqual(JSON.parse(JSON.stringify(calls)), [["media_player", "media_pause", {entity_id:castAudio}]]);
});

test("Mini pauses through native Cast, then resumes through MA without toggling or changing volume", async () => {
  const { calls, speakers, hass } = mount();
  speakers.id = mini;
  assert.equal(speakers.name, "Speaker B");
  hass.states[mini] = biblo("playing");
  hass.states[castMini] = cast("playing", mini);
  await speakers.pause();
  await speakers.pause();
  await speakers.connect(async () => ({ticket:"book"}));
  assert.deepEqual(JSON.parse(JSON.stringify(calls)), [
    ["media_player", "media_pause", {entity_id:castMini}],
    ["media_player", "play_media", {entity_id:mini,media_content_type:"music",media_content_id:source}],
  ]);
});

test("refuse a stale, unrelated, unavailable or grouped Cast receiver", async () => {
  for (const change of [
    states => {delete states[castAudio];},
    states => {states[castAudio].state = "unavailable";},
    states => {states[castAudio].attributes.app_name = "Spotify";},
    states => {states[castAudio].attributes.media_title = "Radio";},
    states => {states[castAudio].attributes.group_members = [castAudio,castMini];},
    states => {states[id].attributes.media_content_id = "other";},
  ]) {
    const {calls, speakers, hass} = mount({state:"playing"});
    hass.states[id] = biblo("playing");
    change(hass.states);
    await assert.rejects(speakers.pause(), /pause/);
    assert.deepEqual(calls, []);
  }
});

test("surface a rejected or unconfirmed pause instead of falling back to the MA alias", async () => {
  for (const rejected of [true, false]) {
    const {calls, speakers, hass} = mount({state:"playing"});
    hass.states[id] = biblo("playing");
    hass.callService = async (domain, service, args) => {
      calls.push(args.entity_id);
      if (rejected) throw new Error("connection lost");
      hass.states[id].state = "paused";  // Cast has not confirmed
    };
    speakers.waitFor = async (state, limit, confirmed) => confirmed();
    await assert.rejects(speakers.pause(), /pause/);
    assert.deepEqual(calls, [castAudio]);
  }
});

test("detach old book before Cast resume, wait through startup and pause buffering", async () => {
  const { calls, speakers, hass } = mount({state:"paused"});
  const player = hass.states[id];
  player.attributes.source = "Biblo GO!";
  player.attributes.media_content_id = source;
  let prepared = false;
  hass.callService = async (domain, service, args) => {
    assert.equal(prepared, true);
    assert.equal(args.entity_id, service === "media_pause" ? castAudio : id);
    calls.push(service);
    player.state = hass.states[castAudio].state = "buffering";
    setTimeout(() => {
      player.state = hass.states[castAudio].state = service === "media_pause" ? "paused" : "playing";
    }, 20);
  };
  await speakers.connect(async () => { prepared = true; return {ticket:"book"}; });
  assert.equal(player.state, "playing");
  player.state = "buffering";
  await speakers.pause();
  assert.equal(player.state, "paused");
  assert.deepEqual(calls, ["play_media","media_pause"]);
});

function pausedPair(room = id) {
  const {calls, speakers, hass} = mount();
  speakers.id = room;
  const receiver = speakers.outputs.get(room).cast;
  hass.states[room] = biblo("paused");
  hass.states[receiver] = cast("paused", room);
  Object.assign(hass.states[receiver].attributes, {
    supported_features:16384, is_volume_muted:false, volume_level:0.1});
  hass.states["timer.example"] = {state:"idle"};
  return {calls, speakers, hass, receiver};
}

const named = {
  media_title:"En fortælling - Biblo GO!", media_album_name:"Biblo GO!",
  media_content_id:stream(),
};

test("the selected book on either speaker retains native Play, Pause, Stop and volume", async () => {
  for (const room of [id,mini]) {
    const {calls,speakers,hass,receiver} = pausedPair(room);
    Object.assign(hass.states[receiver].attributes, named, {media_content_id:stream(room), supported_features:16388});
    assert.equal(speakers.target(4).cast, receiver);
    const original = hass.callService;
    hass.callService = async (...args) => {
      original(...args);
      if (args[1] === "media_play") hass.states[room].state = hass.states[receiver].state = "playing";
    };
    assert.equal(await speakers.connect(async active => ({native:active})), "native");
    hass.states[receiver].attributes.media_title = "Næste bog - Biblo GO!";
    await speakers.pause();
    await speakers.stop();
    assert.deepEqual(calls.map(([,service,args]) => [service,args.entity_id]),
      [["media_play",receiver],["media_pause",receiver],["media_stop",room]]);
  }
});

test("a title suffix cannot claim a different source or bypass the second-room guard", async () => {
  for (const wrong of [{media_album_name:""}, {app_id:"other"}, {media_title:" - Biblo GO!"},
                       {media_content_id:"http://192.0.2.10:8097/flow/other"}]) {
    const {calls,speakers,hass,receiver} = pausedPair();
    Object.assign(hass.states[receiver].attributes, named, wrong);
    await assert.rejects(speakers.connect(assert.fail), /changed/);
    hass.states[id].state = hass.states[receiver].state = "playing";
    await assert.rejects(speakers.pause(), /pause/);
    await assert.rejects(speakers.stop(), /changed/);
    assert.deepEqual(calls, []);
  }
  const {hass,speakers} = pausedPair();
  hass.states[castMini] = {state:"playing", attributes:{...named,app_name:"Music Assistant",app_id:"C35B0678"}};
  assert.equal(speakers.conflict(), "other");
  delete hass.states[castMini].attributes.media_content_id;
  assert.equal(speakers.conflict(), "other");
});

test("native Play targets only the bound receiver, even with transient buffering", async () => {
  for (const room of [id,mini]) {
    const {calls,speakers,hass,receiver} = pausedPair(room);
    hass.callService = async (domain, service, args) => {
      calls.push([domain,service,args.entity_id]);
      hass.states[room].state = hass.states[receiver].state = "buffering";
      setTimeout(() => hass.states[room].state = hass.states[receiver].state = "playing", 25);
    };
    assert.equal(await speakers.connect(async active => ({native:active})), "native");
    assert.deepEqual(calls, [["media_player","media_play",receiver]]);
  }
});

test("a conflicting paused pair never falls through to a fresh MA load", async () => {
  for (const change of [
    states => {states[castAudio].attributes.app_name = "Spotify";},
    states => {states[castAudio].state = "playing";},
    states => {states[castAudio].attributes.group_members = [castMini];},
    states => {states["media_player.group"] = {attributes:{group_members:[id]}};},
    states => {states[castMini] = cast("playing");},
    states => {states[id].attributes.media_content_id = "other";},
  ]) {
    const {speakers,hass,calls} = pausedPair();
    change(hass.states);
    await assert.rejects(speakers.connect(async () => { throw new Error("unexpected prepare"); }),
      /other|group|changed/);
    assert.deepEqual(calls, []);
  }
});

test("no Play or fallback after an intervention, disconnect or timer change during the check", async () => {
  for (const change of [
    (s,h) => {h.connected = false;},
    (s,h) => {h.states[castMini].last_changed = "new";},
    (s,h) => {h.states[castMini].attributes.media_content_id = "switched";},
    (s,h) => {h.states[castMini].attributes.is_volume_muted = true;},
    (s,h) => {h.states["timer.example"].state = "unavailable";},
    (s,h) => {h.states["timer.example"].last_updated = "expired";},
    (s,h) => {s.id = id;},
  ]) {
    const {speakers,hass,calls} = pausedPair(mini);
    await assert.rejects(speakers.connect(async () => {
      change(speakers,hass);
      return {native:true};
    }), /changed|cancel/);
    assert.deepEqual(calls, []);
  }
});

test("uncertain native Play never triggers a retry, recast or cleanup Stop", async () => {
  for (const problem of ["lost","stop","replacement"]) {
    const {calls,speakers,hass} = pausedPair();
    let active = true;
    hass.callService = async (domain, service) => {
      calls.push(service);
      if (problem === "lost") throw new Error("offline");
      if (problem === "stop") active = false;
      if (problem === "replacement") hass.states[castAudio].attributes.media_content_id = "new";
    };
    await assert.rejects(speakers.connect(async () => ({native:true}), () => active), /resume|cancel|changed/);
    assert.deepEqual(calls, ["media_play"]);
  }
});

test("Speaker A tags one fresh MA load unless something plays there", async () => {
  // The monitor decides whether a paused player shows a story it can replace.
  for (const [room, ma, native, expected] of [
    [id, "idle", "off", true], [id, "off", "idle", true], [id, "paused", "paused", true],
    [id, "idle", "paused", true], [id, "paused", "off", true], [id, "idle", "playing", false],
    [id, "buffering", "idle", false], [mini, "idle", "off", false], [mini, "paused", "paused", false],
  ]) {
    const {calls, speakers, hass} = mount({allow:true});
    speakers.id = room;
    const castId = speakers.outputs.get(room).cast;
    hass.states[room] = {state:ma, attributes:{}};
    hass.states[castId] = {state:native, attributes:{}};
    hass.callService = async (domain, service, args) => {
      calls.push(service);
      assert.equal(domain, "media_player");
      assert.equal(args.entity_id, room);
      assert.equal(args.media_content_id, source);
      assert.equal(args.extra?.biblo_start, expected ? key : undefined);
      hass.states[room] = biblo("playing");
      hass.states[castId] = cast("playing", room);
    };
    assert.equal(await speakers.connect(async (resume, stage) => {
      assert.equal(resume, false);
      assert.equal(stage, expected);
      return {ticket:"book", stage:stage ? key : undefined};
    }), true);
    assert.deepEqual(calls, ["play_media"]);
  }
});

const key = "a".repeat(24);

// This shelf's own story, or another's, is paused on Speaker A. One load replaces it.
function overPaused({other, hidden = false, skew = {ms:0}} = {}) {
  class Clock extends Date { static now() { return Date.now() + skew.ms; } }
  const page = {hidden};
  const {calls, speakers, hass} = mount({globals:{Date:Clock, document:page}});
  Object.assign(hass.states, {[id]:biblo("paused"), [castAudio]:cast("paused")});
  if (other) {
    hass.states[id].attributes.source = hass.states[castAudio].attributes.media_title = "Biblo GO! 2";
  }
  hass.callService = async (domain, service, args) => {
    calls.push(args.extra ? [service, args.entity_id, args.extra.biblo_start] : [service, args.entity_id]);
  };
  const show = state => Object.assign(hass.states, {[id]:biblo(state), [castAudio]:cast(state, id, fresh)});
  const user = {action:1};
  const connect = (reply = {ticket:"book", stage:key}) => {
    const start = speakers.connect(async (paused, stage) => {
      assert.equal(stage, !page.hidden);
      return typeof reply === "function" ? reply(page) : reply;
    }, () => user.action === 1);
    start.catch(() => {});
    return start;
  };
  return {calls, speakers, hass, user, skew, show, connect};
}

test("one tagged load replaces a paused story, and the page waits through the hold", () =>
  Promise.all([false, true].map(async other => {
    const {calls, hass, skew, show, connect} = overPaused({other});
    const start = connect();
    assert.ok(await until(() => calls.length));
    // The old story can show for longer than a hold may last. That is no failed hold.
    skew.ms += 3000;
    await ticks();
    hass.states[castAudio] = cast("idle", id, fresh);
    hass.states[id] = biblo("idle");
    await ticks();
    show("playing");
    show("paused");
    skew.ms += 1000;
    await ticks();
    show("playing");
    assert.equal(await start, true);
    assert.deepEqual(calls, [["play_media", id, key]]);
  })));

test("a hold over a paused story that never ends is given up early, without another command", () =>
  Promise.all([false, true].map(async other => {
    const {calls, skew, show, connect} = overPaused({other});
    const start = connect();
    assert.ok(await until(() => calls.length));
    show("paused");
    await ticks();
    skew.ms = 2600;
    await assert.rejects(start, /changed/);
    assert.deepEqual(calls, [["play_media", id, key]]);
  })));

test("Stop during a held load over a paused story reaches the new stream at once, never the old one", () =>
  Promise.all(["paused", "playing", "buffering"].map(async held => {
    const {calls, speakers, hass, user, show, connect} = overPaused();
    const start = connect();
    assert.ok(await until(() => calls.length));
    user.action = 2;
    const wanted = () => user.action === 2;
    await speakers.stop(wanted);
    // The old story, and its end under either address, as recorded.
    for (const [ma, receiver] of [["paused", cast("paused")], ["paused", cast("idle")],
      ["paused", cast("idle", id, fresh)], ["idle", cast("idle", id, fresh)]]) {
      Object.assign(hass.states, {[id]:biblo(ma), [castAudio]:receiver});
      await ticks();
      assert.deepEqual(calls, [["play_media", id, key]]);
    }
    show(held);
    assert.ok(await until(() => calls.length > 1));
    await ticks();
    assert.deepEqual(calls, [["play_media", id, key], ["media_stop", id]]);
    assert.equal(speakers.sent, null);
    show("playing");
    await assert.rejects(start, /cancel/);
  })));

test("without a hold from the shelf, a load over a paused story is an ordinary one", async () => {
  for (const [options, reply] of [[{hidden:true}, {ticket:"book"}], [{}, {ticket:"book"}]]) {
    const {calls, show, connect} = overPaused(options);
    const start = connect(reply);
    assert.ok(await until(() => calls.length));
    show("playing");
    assert.equal(await start, true);
    assert.deepEqual(calls, [["play_media", id]]);
  }
});

test("a paused story stays where it is when its start is refused or no longer the same", async () => {
  for (const [reply, reason] of [
    [{ticket:"book", stage:"x"}, /changed/],
    [{ticket:"book", reuse:true, stage:key}, /changed/],
    [{native:true, stage:key}, /changed/],
    [page => { page.hidden = true; return {ticket:"book", stage:key}; }, /changed/],
    [() => { throw new Error("changed"); }, /changed/],
  ]) {
    const {calls, connect} = overPaused();
    await assert.rejects(connect(reply), reason);
    assert.deepEqual(calls, []);
  }
  for (const change of [
    ({hass}) => { hass.states[castAudio] = cast("playing"); },
    ({hass}) => { hass.states[castAudio] = {state:"playing", attributes:{app_name:"Music Assistant", media_title:"Notice"}}; },
    ({hass}) => { hass.states[id] = {...hass.states[id], last_changed:"later"}; },
    ({user}) => { user.action = 2; },
  ]) {
    const pending = overPaused();
    await assert.rejects(pending.connect(() => { change(pending); return {ticket:"book", stage:key}; }), /changed|cancel/);
    assert.deepEqual(pending.calls, []);
  }
});

test("reject staged load on corrupt key, busy receiver or changed selection", async () => {
  for (const problem of ["bad", "busy", "changed", "stop"]) {
    const {calls, speakers, hass} = mount();
    if (problem === "busy") hass.states[castAudio] = cast("playing");
    let active = true;
    await assert.rejects(speakers.connect(async () => {
      if (problem === "changed") hass.states[castAudio] = cast("paused");
      if (problem === "stop") active = false;
      return {stage:problem === "bad" ? "x" : "b".repeat(24)};
    }, () => active), /changed|cancel/);
    assert.deepEqual(calls, []);
  }
});

test("uncertain tagged MA load cannot trigger an extra Play, Stop or recast", async () => {
  const {calls, speakers} = mount();
  speakers.waitFor = async () => false;
  await assert.rejects(speakers.connect(async () => ({stage:"a".repeat(24)})), /changed/);
  assert.deepEqual(calls.map(c => c[1]), ["play_media"]);
});

test("an interrupted staging hold exits early without touching the paused speaker", async () => {
  const {calls, speakers, hass} = mount();
  hass.callService = async (domain, service) => {
    calls.push(service);
    hass.states[id] = biblo("paused");
  };
  const start = Date.now();
  await assert.rejects(speakers.connect(async () => ({stage:"a".repeat(24)})), /changed/);
  assert.ok(Date.now() - start < 5000);
  assert.deepEqual(calls, ["play_media"]);
});

test("an ordinary start waits out a pause of any length", async () => {
  const skew = {ms:0};
  class Clock extends Date { static now() { return Date.now() + skew.ms; } }
  const {calls, speakers, hass} = mount({globals:{Date:Clock}});
  hass.callService = async (domain, service) => {
    calls.push(service);
    hass.states[id] = biblo("paused");
    hass.states[castAudio] = cast("paused");
  };
  const start = speakers.connect(async () => ({ticket:"book"}));
  await ticks();
  skew.ms = 3000;
  await ticks();
  settled(hass);
  assert.equal(await start, true);
  assert.deepEqual(calls, ["play_media"]);
});

async function until(done, limit = 2000) {
  for (const end = Date.now() + limit; !done() && Date.now() < end;)
    await new Promise(resolve => setTimeout(resolve, 10));
  return done();
}
const ticks = () => new Promise(resolve => setTimeout(resolve, 300));

const settled = hass => {
  hass.states[id] = biblo("playing");
  hass.states[castAudio] = cast("playing");
};

// MA has accepted play_media. The receiver is still launching when Stop arrives.
// With over, the load replaces a book that has been paused for a while.
async function stopWhileConnecting({over, held, ...options} = {}, before) {
  const {calls, speakers, hass} = mount(options);
  if (over) Object.assign(hass.states, {[id]:{...biblo("paused"), last_changed:"then"}, [castAudio]:over});
  hass.callService = async (domain, service, args) => { calls.push([service, args.entity_id]); };
  const user = {action:1};
  const reply = {ticket:"book", ...(held ? {stage:key} : {})};
  const start = speakers.connect(async () => reply, () => user.action === 1);
  start.catch(() => {});
  assert.ok(await until(() => calls.length));
  before?.(hass);
  user.action = 2;
  await speakers.stop(() => user.action === 2);
  if (before === settled) return {calls, speakers, hass, user};
  await ticks();
  assert.deepEqual(calls, [["play_media", id]]);
  const appear = (state = "playing", session) => {
    hass.states[id] = biblo(state);
    hass.states[castAudio] = cast(state, id, session);
  };
  // End the superseded start's own wait, which would otherwise outlive the test.
  const finish = async () => {
    user.action = 3;
    appear();
    await assert.rejects(start);
  };
  return {calls, speakers, hass, user, appear, finish};
}

test("Stop while the speaker connects ends this shelf's stream once it appears", () =>
  Promise.all(["playing", "buffering", "paused", "unlabelled"].map(async state => {
    const {calls, hass, appear, finish} = await stopWhileConnecting();
    if (state === "unlabelled") {
      // MA can report first. Wait until Cast identifies the stream as ours.
      hass.states[id] = biblo("playing");
      hass.states[castAudio] = {state:"buffering", attributes:{app_name:"Music Assistant", app_id:"C35B0678"}};
      await ticks();
      assert.deepEqual(calls, [["play_media", id]]);
      state = "playing";
    }
    appear(state);
    assert.ok(await until(() => calls.length > 1));
    await ticks();
    assert.deepEqual(calls, [["play_media", id], ["media_stop", id]]);
    await finish();
  })));

test("Stop that lands while the stream is still appearing ends it once Cast identifies it", () =>
  Promise.all([
    // MA reports the stream before Cast names it, so the guarded Stop refuses.
    hass => {
      hass.states[id] = biblo("playing");
      hass.states[castAudio] = {state:"buffering", attributes:{app_name:"Music Assistant", app_id:"C35B0678"}};
    },
    hass => {
      hass.states[id] = biblo("buffering");
      hass.states[castAudio] = {state:"unavailable", attributes:{}};
    },
  ].map(async early => {
    const {calls, appear, finish} = await stopWhileConnecting(undefined, early);
    appear();
    assert.ok(await until(() => calls.length > 1));
    await ticks();
    assert.deepEqual(calls, [["play_media", id], ["media_stop", id]]);
    await finish();
  })));

const fresh = "b".repeat(32);
const launching = {state:"idle", attributes:{app_name:"Music Assistant", app_id:"C35B0678"}};
const closed = {state:"off", attributes:{}};
const reports = (state, receiver) => hass => {
  hass.states[id] = {...biblo(state), last_changed:"now"};
  if (receiver) hass.states[castAudio] = receiver;
};

for (const [name, over, meanwhile, shows, held] of [
  ["a paused book", cast("paused")],
  ["a paused book whose receiver app has closed", closed, launching],
  // Cast can drop the old session before either player reports the new one,
  ["a paused book whose old session ends first", cast("paused"), launching],
  // and can name the new one before MA's entity follows.
  ["a paused book that Cast replaces first", cast("paused"), null,
    hass => { hass.states[castAudio] = cast("playing", id, fresh); }],
  // MA's entity can change while Cast still shows the old paused stream,
  ["a paused book that MA reports first", cast("paused"), reports("buffering")],
  // shows it ended, with or without its address, or is only launching the app.
  ["a paused book that MA reports as Cast ends the old stream", cast("paused"), reports("buffering", cast("idle"))],
  ["a paused book that MA reports as the receiver app closes", cast("paused"), reports("buffering", closed)],
  ["a paused book that MA reports paused anew", closed, reports("paused", launching)],
  ["a paused book on an idle receiver that MA reports first", cast("idle"), reports("buffering", launching)],
  // A paused session that Cast reports late is the old one.
  ["a paused book whose paused session Cast reports late", launching, cast("paused")],
  ["a paused book that Cast reports late despite a hold", cast("idle", id, fresh), cast("paused"), null, true],
  // Only a hold can pause the new one.
  ["a paused book that Cast shows paused elsewhere without a hold", cast("paused"), cast("paused", id, fresh)],
  // The new stream can start to buffer while Cast still names the old address.
  ["a paused book whose new stream buffers under the old address", cast("paused"), null,
    hass => { hass.states[castAudio] = cast("buffering"); }],
  ["an idle speaker"],
]) test("Stop during a load over " + name + " waits for the new stream and ends it once", async () => {
  const {calls, speakers, hass, appear, finish} = await stopWhileConnecting({over, held});
  if (meanwhile) {
    if (typeof meanwhile === "function") meanwhile(hass);
    else hass.states[castAudio] = meanwhile;
    await ticks();
    assert.deepEqual(calls, [["play_media", id]]);
  }
  if (shows) shows(hass);
  else appear("playing", fresh);
  assert.ok(await until(() => calls.length > 1));
  await ticks();
  assert.deepEqual(calls, [["play_media", id], ["media_stop", id]]);
  assert.equal(speakers.sent, null);
  await finish();
});

test("a load over a paused book that never shows gets the one Stop at the load timeout, if still wanted", () =>
  Promise.all([
    [() => {}, true],
    // MA reported the load, but the receiver never played it.
    [({hass}) => reports("buffering", cast("idle"))(hass), true],
    [({user}) => { user.action = 3; }],
    [({speakers}) => { speakers.id = mini; }],
    [({hass}) => {
      hass.states[castAudio] = {state:"playing", attributes:{app_name:"Music Assistant", media_title:"Notice"}};
    }],
    // A newer action during the timeout Stop's own identity check.
    [({hass, user}) => { hass.callWS = msg => { user.action = 3; return entry(msg); }; }],
  ].map(async ([change, stopped]) => {
    const skew = {ms:0};
    class Clock extends Date { static now() { return Date.now() + skew.ms; } }
    const pending = await stopWhileConnecting({over:cast("paused"), globals:{Date:Clock}});
    change(pending);
    skew.ms = 15000;
    if (stopped) assert.ok(await until(() => pending.calls.length > 1));
    await ticks();
    assert.deepEqual(pending.calls, [["play_media", id], ...(stopped ? [["media_stop", id]] : [])]);
    if (stopped) assert.equal(pending.speakers.sent, null);
    await pending.finish();
  })));

test("the cleanup Stop of a failed load over a paused book is not held back", async () => {
  const {calls, speakers, hass} = mount();
  Object.assign(hass.states, {[id]:biblo("paused"), [castAudio]:{state:"off", attributes:{}}});
  hass.callService = async (domain, service) => { calls.push(service); };
  speakers.waitFor = async () => false;
  await assert.rejects(speakers.connect(async () => ({ticket:"book"})), /speaker/);
  assert.deepEqual(calls, ["play_media", "media_stop"]);
});

test("a late Stop that the speaker rejects is never sent again", async () => {
  const {calls, hass, appear, finish} = await stopWhileConnecting();
  hass.callService = async (domain, service, args) => {
    calls.push([service, args.entity_id]);
    throw new Error("rejected");
  };
  appear();
  assert.ok(await until(() => calls.length > 1));
  await ticks();
  await ticks();
  assert.deepEqual(calls, [["play_media", id], ["media_stop", id]]);
  await finish();
});

test("Stop on a stream that already plays is sent at once, and its failure is shown", async () => {
  for (const over of [undefined, cast("paused")]) {
    const live = await stopWhileConnecting({over}, settled);
    assert.deepEqual(live.calls, [["play_media", id], ["media_stop", id]]);
  }

  const {calls, speakers, hass} = mount();
  hass.callService = async (domain, service, args) => {
    calls.push([service, args.entity_id]);
    if (service === "media_stop") throw new Error("rejected");
  };
  speakers.connect(async () => ({ticket:"book"})).catch(() => {});
  assert.ok(await until(() => calls.length));
  settled(hass);
  await assert.rejects(speakers.stop(() => true), /rejected/);
  await ticks();
  assert.deepEqual(calls, [["play_media", id], ["media_stop", id]]);
});

test("a Stop refused as the load timeout passes is shown, not dropped", async () => {
  const skew = {ms:0};
  class Clock extends Date { static now() { return Date.now() + skew.ms; } }
  const {calls, speakers, hass} = mount({globals:{Date:Clock}});
  hass.callService = async (domain, service, args) => { calls.push([service, args.entity_id]); };
  speakers.connect(async () => ({ticket:"book"})).catch(() => {});
  assert.ok(await until(() => calls.length));
  hass.states[id] = biblo("playing");
  hass.states[castAudio] = {state:"playing", attributes:{app_name:"Music Assistant", media_title:"Notice"}};
  const entry = hass.callWS;
  hass.callWS = msg => { skew.ms = 15000; return entry(msg); };
  await assert.rejects(speakers.stop(() => true), /changed/);
  assert.deepEqual(calls, [["play_media", id]]);
});

test("a finished late Stop leaves nothing armed for a later tap", async () => {
  const {calls, speakers, hass, appear, finish} = await stopWhileConnecting();
  appear();
  assert.ok(await until(() => calls.length > 1));
  await finish();
  hass.states[id] = {state:"idle", attributes:{source:"Biblo GO!", group_members:[]}};
  hass.states[castAudio] = {state:"off", attributes:{}};
  await speakers.stop(() => true);
  // Another phone starts a book on the same speaker.
  appear();
  await ticks();
  assert.deepEqual(calls, [["play_media", id], ["media_stop", id]]);
});

test("a late Stop never reaches another source, app, room or a newer action's stream", () =>
  Promise.all([
    ({hass}) => {
      hass.states[id] = {state:"playing", attributes:{source:"Spotify", group_members:[]}};
      hass.states[castAudio] = {state:"playing", attributes:{app_name:"Spotify"}};
    },
    ({hass}) => {
      hass.states[id] = biblo("playing");
      hass.states[castAudio] = {state:"playing", attributes:{app_name:"Music Assistant", media_title:"Notice"}};
    },
    ({hass}) => {
      hass.states[id] = biblo("playing");
      hass.states[castAudio] = cast("playing", mini);
    },
    ({hass, appear}) => {
      appear();
      hass.states[mini] = biblo("playing");
    },
    ({speakers, appear}) => {
      speakers.id = mini;
      appear();
    },
    ({user, appear}) => {
      user.action = 3;
      appear();
    },
    ({hass, user, appear}) => {
      appear();
      hass.callWS = msg => { user.action = 3; return entry(msg); };
    },
  ].flatMap(change => [undefined, cast("paused")].map(async over => {
    const pending = await stopWhileConnecting({over});
    change(pending);
    await ticks();
    assert.deepEqual(pending.calls, [["play_media", id]]);
    await pending.finish();
  }))));

test("only this shelf's unconfirmed start arms a late Stop, and only within the load timeout", async () => {
  const idle = mount();
  await idle.speakers.stop(() => true);
  idle.hass.states[id] = biblo("playing");
  idle.hass.states[castAudio] = cast("playing");

  const confirmed = mount();
  assert.equal(await confirmed.speakers.connect(async () => ({ticket:"book"})), true);
  confirmed.hass.states[id] = {state:"idle", attributes:{source:"Biblo GO!", group_members:[]}};
  confirmed.hass.states[castAudio] = {state:"off", attributes:{}};
  await confirmed.speakers.stop(() => true);
  confirmed.hass.states[id] = biblo("playing");
  confirmed.hass.states[castAudio] = cast("playing");

  const skew = {ms:0};
  class Clock extends Date { static now() { return Date.now() + skew.ms; } }
  const late = await stopWhileConnecting({globals:{Date:Clock}});
  skew.ms = 15000;
  late.appear();

  await ticks();
  assert.deepEqual(idle.calls, []);
  assert.deepEqual(confirmed.calls.map(c => c[1]), ["play_media"]);
  assert.deepEqual(late.calls, [["play_media", id]]);
  await late.finish();
});
