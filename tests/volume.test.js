// No network or speakers. The dual input paths share the actual dispatch code.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");
const crypto = require("node:crypto");
const {entry, stream, api} = require("./registry");
const code = ["speakers", "volume"].map(file =>
  fs.readFileSync(path.join(__dirname, "../biblo_player/" + file + ".js"), "utf8")).join("\n");
const audio = "media_player.cast_a", mini = "media_player.cast_b";
const living = "media_player.music_a", room = "media_player.music_b";
const options = require("./options.json");
const config = {origin:options.ma_origin, outputs:options.speakers};
const source = "vban_receiver--Example://audio_source/main";
const tick = () => new Promise(resolve => setImmediate(resolve));

async function mount(android = true) {
  const events = [], calls = [], timers = new Map(), subscriptions = [];
  const env = {active:true, focused:true, visible:true, failed:false};
  const states = {
    [living]:{state:"playing", attributes:{source:"Biblo GO!", media_content_id:source}},
    [audio]:{state:"playing", attributes:{app_name:"Music Assistant", app_id:"C35B0678",
      media_title:"Biblo GO!", media_content_id:stream(), volume_level:0.04283, is_volume_muted:false, supported_features:4}},
  };
  const hass = {
    states, user:{id:"owner"}, callWS:async message => message.entity_id ? entry(message) : events.push(message.event_data),
    callService:async (...args) => { calls.push(JSON.parse(JSON.stringify(args))); },
    connection:{connected:true, subscribeEvents:async (fn, name) => {
      assert.equal(name, "biblo_volume_request");
      subscriptions.push(fn);
      return () => env.released = true;
    }},
  };
  const document = {hidden:false, hasFocus:() => env.focused, querySelector:() => ({hass})};
  const location = {pathname:"/app/42a19fa3_biblo_player"};
  const window = {parent:{document,location}, frameElement:{checkVisibility:() => env.visible}};
  const {v, speakers} = vm.runInNewContext(code + `
    const speakers = new Speakers();
    speakers.configure(config);
    speakers.id = "${living}";
    speakers.source = "${source}";
    const v = new Volume(speakers, () => env.active, level => env.level = level, () => env.failed = true);
    ({v, speakers})`, {
    navigator:{userAgent:android ? "Android Home Assistant/2026.12" : "Android Chrome"},
    window,document,crypto,env,config,api,AbortSignal,clearTimeout:key => timers.delete(key),
    setTimeout:fn => {timers.set(fn, fn); return fn;},
  });
  const button = (change, opts={}) => subscriptions.at(-1)({
    data:{view:opts.view ?? events.at(-1)?.view, change, level:opts.level},
    time_fired:opts.time ?? new Date().toISOString(), context:{user_id:opts.user ?? hass.user.id},
  });
  v.refresh();
  await tick();
  return {v, states, hass, speakers, env, document, location, calls, events, button, timers, subscriptions};
}

test("the sidebar, Apps and legacy ingress routes can own Android volume", async () => {
  const {v, location} = await mount();
  for (const prefix of ["/", "/app/", "/hassio/ingress/"]) {
    location.pathname = prefix + "42a19fa3_biblo_player";
    assert.ok(v.foreground());
  }
  for (const path of ["/another/42a19fa3_biblo_player", "/42a19fa3_biblo_player_other", "/lovelace"]) {
    location.pathname = path;
    assert.ok(!v.foreground());
  }
});

test("one-point steps and absolute Android volume share one verified Cast target", async () => {
  const {button,env,events,calls,v} = await mount();
  assert.equal(env.level,4);
  assert.equal(calls.length,0);
  assert.equal(events.length,1);
  assert.equal(events[0].speaker,audio);
  assert.equal(events[0].active,true);
  assert.deepEqual(Object.keys(events[0]).sort(), ["active","speaker","view"]);
  button("down"); await tick();
  v.step(1); await tick();
  button("set",{level:0.07}); await tick();
  button("up"); await tick();
  assert.deepEqual(calls, [3,4,7,8].map(n => ["media_player","volume_set",{entity_id:audio,volume_level:n/100}]));
  v.set(0); await tick(); v.step(-1);
  assert.equal(calls.length,5);
  assert.equal(env.level,0);
});

test("a reassigned receiver cannot get volume commands", async () => {
  const {v, hass, calls, env} = await mount(false);
  hass.callWS = msg => msg.entity_id === audio ? entry({entity_id:mini}) : entry(msg);
  v.step(-1); await tick();
  assert.ok(env.failed);
  assert.deepEqual(calls, []);
});

test("ordinary browser controls work without an Android session, following external volume", async () => {
  const {v,env,states,events,calls,subscriptions} = await mount(false);
  assert.deepEqual(subscriptions,[]);
  assert.deepEqual(events,[]);
  states[audio].attributes.volume_level = 0.13;
  v.refresh();
  assert.equal(env.level,13);
  v.step(-1); await tick();
  assert.equal(calls[0][2].volume_level,0.12);
});

function idle({states, v}) {
  states[living] = {state:"idle", attributes:{source:"Biblo GO!", media_content_id:source,
    volume_level:0.22, is_volume_muted:false, group_members:[]}};
  states[audio] = {state:"off", attributes:{supported_features:152461}};
  v.refresh();
}

test("idle volume follows the selected pair, without claiming Play or Android buttons", async () => {
  const m = await mount();
  const {v,speakers,states,env,events,subscriptions,calls,button} = m;
  const first = events[0].view;
  idle(m);
  assert.equal(env.level,22);
  assert.equal(speakers.target(4),null);
  assert.equal(speakers.target(16384),null);
  assert.equal(events.at(-1).active,false);
  button("up",{view:first});
  assert.equal(calls.length,0);
  v.step(-1); await tick();
  assert.deepEqual(calls,[["media_player","volume_set",{entity_id:audio,volume_level:.21}]]);
  states[living].attributes.volume_level = .21;
  v.refresh();
  states[audio] = {state:"idle", attributes:{volume_level:0, is_volume_muted:false, supported_features:4}};
  v.refresh();
  assert.equal(env.level,0);
  v.step(1); await tick();
  assert.equal(calls[1][2].volume_level,.01);
  assert.equal(subscriptions.length,1);
  assert.equal(events.length,2);
});

test("idle volume requires a usable solo pair and never overrides active media", async () => {
  for (const change of [
    m => m.speakers.id = null, m => m.speakers.id = "manual",
    m => m.hass.connected = false, m => m.hass.connection.connected = false,
    m => delete m.states[audio], m => delete m.states[living],
    m => m.states[audio].state = "unavailable", m => m.states[living].state = "unknown",
    m => m.states[audio].attributes.supported_features = 0,
    m => m.states[living].attributes.is_volume_muted = true,
    m => m.states[audio].attributes.is_volume_muted = true,
    m => delete m.states[living].attributes.is_volume_muted,
    m => m.states[living].attributes.volume_level = null,
    m => m.states[living].attributes.volume_level = 1.1,
    m => m.states[living].attributes.group_members = [living,room],
    m => m.states[room] = {state:"idle",attributes:{group_members:[room,audio]}},
    m => m.states[room] = {state:"paused",attributes:{source:"Biblo GO!"}},
    m => m.states[living].state = "playing", m => m.states[audio].state = "buffering",
    m => m.states[audio] = {state:"paused",attributes:{app_name:"Spotify",supported_features:4,
      volume_level:.5,is_volume_muted:false}},
  ]) {
    const m = await mount(false);
    idle(m);
    assert.equal(m.env.level,22);
    change(m);
    m.v.step(1);
    m.v.refresh();
    assert.equal(m.env.level,null,change.toString());
    m.v.set(30);
    assert.equal(m.calls.length,0,change.toString());
  }
});

function duringNextSend(hass, command) {
  const send = hass.callService;
  hass.callService = (...args) => {
    hass.callService = send;
    const sent = send(...args);
    command();
    return sent;
  };
}

test("queued idle input cannot cross rooms or follow a new stream", async () => {
  for (const switchRoom of [true,false]) {
    const m = await mount();
    const {v,states,speakers,events,calls,timers} = m;
    const playing = {...states};
    idle(m);
    duringNextSend(m.hass, () => v.set(18));
    v.set(19); await tick();
    const delayed = [...timers.values()][0];
    if (switchRoom) {
      states[room] = states[living];
      states[mini] = states[audio];
      speakers.id = room;
    } else Object.assign(states,playing);
    v.refresh(); await tick();
    await delayed();
    assert.deepEqual(calls,[["media_player","volume_set",{entity_id:audio,volume_level:.19}]]);
    assert.equal(events.at(-1).active,!switchRoom);
    assert.equal(v.session.cast,switchRoom ? mini : audio);
  }
});

test("the book title changes in place without a new Android view or private event fields", async () => {
  const {v,states,button,calls,events} = await mount();
  const a = states[audio].attributes;
  a.media_content_id = stream();
  v.refresh(); await tick();
  const session = v.session;
  Object.assign(a,{media_title:"Børnebog - Biblo GO!", media_album_name:"Biblo GO!"});
  v.refresh();
  assert.equal(v.session, session);
  button("down"); await tick();
  assert.equal(calls[0][2].volume_level,0.03);
  assert.doesNotMatch(JSON.stringify(events), /Børnebog|http/);
});

test("reject malformed, stale, cross-account and cross-view commands", async () => {
  const {button,calls,v} = await mount();
  button("up",{user:"other"});
  button("up",{view:"old"});
  button("up",{time:"invalid"});
  button("down",{time:new Date(Date.now()-10000).toISOString()});
  button("play");
  for (const level of [-1,1.1,true,NaN,null,"0.5",Infinity]) button("set",{level});
  for (const level of [-1,101,0.2,"50",null,NaN]) v.set(level);
  assert.equal(calls.length,0);
});

test("once invalid, neither touch nor delayed Android commands can change volume", async () => {
  for (const invalidate of [
    m => m.env.active = false, m => m.document.hidden = true, m => m.env.visible = false,
    m => m.env.focused = false, m => m.location.pathname = "/lovelace",
    m => m.hass.connection.connected = false, m => m.speakers.id = "manual",
    m => m.speakers.id = room, m => m.states[living].attributes.group_members = [living,room],
    m => m.states[room] = {state:"idle",attributes:{group_members:[room,living]}},
    m => m.states[room] = structuredClone(m.states[living]), m => delete m.states[audio],
    m => m.states[living].attributes.media_content_id = "other", m => m.states[audio].state = "idle",
    m => m.states[audio].attributes.media_title = "Spotify", m => m.states[audio].attributes.app_id = "other",
    m => m.states[audio].attributes.media_content_id = "new", m => m.states[audio].attributes.is_volume_muted = true,
    m => m.states[audio].attributes.volume_level = null, m => m.states[audio].attributes.supported_features = 0,
  ]) {
    const m = await mount();
    invalidate(m);
    m.v.step(1);
    m.button("down");
    assert.equal(m.calls.length,0,invalidate.toString());
    m.v.refresh();
    assert.ok(m.env.released,invalidate.toString());
  }
});

test("a new Cast session gets a new view, even on the same receiver", async () => {
  const {v,states,events,button,calls} = await mount();
  const first = events[0];
  states[audio].attributes.media_content_id = stream(living, "b".repeat(32));
  v.refresh(); await tick();
  assert.equal(events[1].active,false);
  assert.notEqual(events.at(-1).view,first.view);
  button("up",{view:first.view});
  assert.equal(calls.length,0);
  states[room] = states[living]; delete states[living];
  states[mini] = states[audio]; delete states[audio];
  states[mini].attributes.media_content_id = stream(room);
  states[room].state = states[mini].state = "paused";
  v.speakers.id = room;
  v.refresh(); await tick();
  button("down"); await tick();
  assert.deepEqual(calls[0][2],{entity_id:mini,volume_level:0.03});
});

test("rapid input coalesces, drops stale work and never moves to a new stream", async () => {
  const {v,states,button,calls,timers,hass} = await mount();
  button("up"); button("up"); button("up");
  await tick();
  assert.equal(calls.length,1);
  assert.equal(timers.size,0);
  assert.equal(calls[0][2].volume_level,0.07);
  duringNextSend(hass, () => v.set(13));
  v.set(11); await tick();
  states[audio].attributes.media_content_id = "replaced";
  await [...timers.values()].at(-1)();
  assert.equal(calls.length,2);
  assert.equal(v.session,null);
});

test("failed service call discards later steps and restores actual level", async () => {
  const {v,hass,env,button,timers} = await mount();
  hass.callService = async () => {throw Error("unavailable");};
  button("up"); button("up");
  await tick();
  assert.equal(timers.size,0);
  assert.ok(env.failed);
  v.refresh();
  assert.equal(env.level,4);
});

test("foreground renewal stops on exit, and a delayed press cannot target a reopened shelf", async () => {
  const {v,events,calls,subscriptions,document} = await mount();
  const first = events[0].view;
  const old = subscriptions[0];
  v.session.next = 0;
  v.refresh();
  assert.equal(events[1].view,first);
  assert.equal(events[1].active,true);
  document.hidden = true;
  v.refresh();
  assert.equal(events[2].active,false);
  document.hidden = false;
  v.refresh(); await tick();
  assert.notEqual(events[3].view,first);
  old({data:{view:first,change:"up"},context:{user_id:"owner"},time_fired:new Date().toISOString()});
  assert.equal(calls.length,0);
});

test("if an earlier call stalls, a queued press expires", async () => {
  const {v,calls,timers,hass} = await mount();
  duringNextSend(hass, () => v.step(-1));
  v.step(-1);
  await tick();
  v.session.pending = Date.now() - 1500;
  await [...timers.values()][0]();
  assert.equal(calls.length,1);
  assert.equal(v.session,null);
});

test("a step sees an external adjustment even before the next screen refresh", async () => {
  const {v,states,calls} = await mount();
  states[audio].attributes.volume_level = 0.02;
  v.step(-1); await tick();
  assert.equal(calls[0][2].volume_level,0.01);
});
