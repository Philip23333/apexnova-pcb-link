const photoModes = ['KEEP', 'STOP', 'TIME', 'DISTANCE_XY', 'DISTANCE_Z', 'DISTANCE_XYZ'];
const gimbalActions = ['NONE', 'ANGLE', 'FOLLOW'];

export function translateWaypoint(item) {
  if (item.command !== 44010) return null;
  const fields = Buffer.alloc(16);
  for (let index = 0; index < 4; index++) {
    const value = item[`param${index + 1}`];
    if (!Number.isFinite(value)) throw new Error('Invalid VKFly waypoint parameter');
    fields.writeFloatLE(value, index * 4);
  }
  const hold = fields.readInt16LE(0);
  const speed = fields.readInt16LE(2);
  const action = fields[4];
  const mode = photoModes[fields[5]];
  const interval = fields.readUInt16LE(6);
  const gimbalAction = gimbalActions[fields[8]];
  const pitchDeg = fields.readInt8(9);
  const yawDeg = fields.readInt16LE(10);
  if (hold < 0 || speed > 0 || action > 1 || !mode || (fields[5] >= 2 && interval === 0) ||
      !gimbalAction || Math.abs(pitchDeg) > 90 || Math.abs(yawDeg) > 180 ||
      ![0, 2].includes(fields[12]) || fields.readUIntLE(13, 3) !== 0) {
    throw new Error('Unsupported VKFly waypoint action');
  }
  return {
    native: {...item, command:16, param1:hold, param2:0, param3:0, param4:NaN},
    camera: {action:action === 1 ? 'TAKE_PHOTO' : 'NONE', mode, interval,
      gimbal:{action:gimbalAction, pitchDeg, yawDeg:gimbalAction === 'FOLLOW' ? 0 : yawDeg}},
  };
}

export function matchesNativeWaypoint(expected, actual) {
  return actual.command === 16 && expected.seq === actual.seq && expected.x === actual.x &&
    expected.y === actual.y && Math.abs(expected.z - actual.z) < 0.05 && expected.param1 === actual.param1 &&
    (expected.frame === actual.frame || expected.frame === 6 && actual.frame === 3 ||
      expected.frame === 5 && actual.frame === 0) && expected.autocontinue === actual.autocontinue;
}
