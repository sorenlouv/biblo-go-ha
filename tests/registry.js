// The same synthetic pair as the offline app configuration.
const {ma_origin, speakers} = require("./options.json");

function entry({entity_id}) {
  for (const {player, cast, ma_id, cast_uuid} of speakers) {
    if (entity_id === player) return {entity_id, platform:"music_assistant", unique_id:ma_id};
    if (entity_id === cast) return {entity_id, platform:"cast", unique_id:cast_uuid};
  }
}

function stream(player = speakers[0].player, session = "a".repeat(32)) {
  const {ma_id, cast_uuid} = speakers.find(s => s.player === player);
  return `${ma_origin}/source/${session}/${ma_id}/${cast_uuid}.wav`;
}

async function api(path, data) {
  return {matched:path === "../1/speaker" && speakers.some(s =>
    ["player","cast","ma_id","cast_uuid"].every(k => data[k] === s[k]))};
}

module.exports = {entry, stream, api};
