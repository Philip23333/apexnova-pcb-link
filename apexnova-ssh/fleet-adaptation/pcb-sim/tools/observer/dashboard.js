"use strict";

const $ = (id) => document.getElementById(id);
const terminal = new Set(["SUCCEEDED", "FAILED"]);
const statuses = {
  QUEUED: "已接包", ACCEPTED: "已就绪", TAKEOFF: "起飞", REPOSITION: "飞往航点",
  ARRIVED: "到点", FINISHING: "收尾中", SUCCEEDED: "已完成", FAILED: "失败",
};
const finishes = { LAND: "原地降落", RTL: "返航", HOLD: "悬停" };
const events = {
  QUEUED: ["收到 mission_pack", "platform", "平台 → PCB"],
  ACCEPTED: ["飞控与云台就绪", "pcb", "PCB"],
  TAKEOFF: ["下发起飞", "flight", "PCB → 飞控"],
  REPOSITION: ["下发指点 192", "flight", "PCB → 飞控"],
  ACK: ["指点应答", "flight", "飞控 → PCB"],
  ACK_TIMEOUT: ["等待应答超时", "flight", "PCB"],
  ARRIVED: ["停稳并确认到点", "flight", "PCB"],
  GIMBAL_SETPOINT: ["下发云台姿态", "gimbal", "PCB → 云台"],
  GIMBAL_STABLE: ["云台姿态稳定", "gimbal", "云台 → PCB"],
  SHUTTER_INTENT: ["计划触发快门", "gimbal", "PCB"],
  SHUTTER: ["触发快门", "gimbal", "PCB ↔ 云台"],
  PHOTO_CONFIRMED: ["相机确认原图", "gimbal", "云台 → PCB"],
  MEDIA_PENDING: ["待回传原图", "gimbal", "PCB"],
  MEDIA_FAILED: ["原图回传失败", "gimbal", "PCB"],
  PHOTO: ["原图已保存", "gimbal", "云台 → PCB"],
  MISSED: ["漏拍或拍摄失败", "gimbal", "PCB"],
  FINISHING: ["执行飞控收尾", "flight", "PCB → 飞控"],
  FINISH_FAILED: ["飞控收尾失败", "flight", "PCB"],
  FAILURE: ["执行异常", "pcb", "PCB"],
  FAILED: ["任务失败", "pcb", "PCB"],
  SUCCEEDED: ["任务完成", "pcb", "PCB"],
};
const dateTime = new Intl.DateTimeFormat("sv-SE", {
  dateStyle: "short", timeStyle: "medium", timeZone: "Asia/Shanghai",
});
const clock = new Intl.DateTimeFormat("en-GB", {
  hourCycle: "h23", hour: "2-digit", minute: "2-digit", second: "2-digit",
  fractionalSecondDigits: 3, timeZone: "Asia/Shanghai",
});
const state = {
  tab: "overview", profile: "", selected: "", generation: 0,
  run: null, trace: [], earlier: [], cursor: null, config: null, service: [], photoLimit: 12,
  board: null, boardCheckedAt: 0,
  telemetry: null, telemetryReceivedAt: 0,
  commandPending: false, motorRequest: null,
};

function node(tag, text, css) {
  const element = document.createElement(tag);
  if (text != null) element.textContent = text;
  if (css) element.className = css;
  return element;
}

function button(text, onClick, css = "event-button") {
  const element = node("button", text, css);
  element.type = "button";
  element.addEventListener("click", onClick);
  return element;
}

function format(value, formatter = dateTime) {
  const date = new Date(value);
  return value && Number.isFinite(date.getTime()) ? formatter.format(date) : "—";
}

function display(value) {
  return Number.isFinite(value) ? Number(value.toFixed(2)) : "—";
}

async function api(action, query = {}, options = {}) {
  const params = new URLSearchParams({ profile: state.profile, ...query });
  const response = await fetch("/api/" + action + "?" + params, {
    signal: AbortSignal.timeout(16000), ...options,
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "HTTP " + response.status);
  return data;
}

function setError(error) {
  $("error").hidden = !error;
  $("error").textContent = error?.message || "";
  $("connection").textContent = error ? "更新失败" : "数据连接正常";
  $("connection").dataset.error = String(Boolean(error));
}

function renderBoardStatus(status) {
  state.board = status;
  const active = status.service.ActiveState === "active";
  const links = [
    ["任务 HTTP", status.api === "connected" ? "正常 · " + status.listen : "不可达", status.api === "connected"],
    ["C12 代理", status.agent, status.agent === "active"],
    ["任务 Socket", status.socket_ready ? "就绪" : "未就绪", status.socket_ready],
    ["SITL 链路", status.sitl === "reachable" ? "已连通 · " + status.sitl_port : "未连通", status.sitl === "reachable"],
  ];
  const values = [
    ["服务", status.unit + " · " + status.service.ActiveState + " / " + status.service.SubState],
    ["板端", status.host + " · PID " + (status.service.MainPID || "—")],
    ["设备 / 模式", status.device_id + " · 飞控 " + status.flight_mode + " · 云台 " + status.gimbal_mode],
    ["部署", "代码 " + (status.code_id || "—") + " · Python / pymavlink " + status.runtime],
    ...links.map(([label, value, ready]) => [label, (ready ? "✓ " : "! ") + value]),
    ...(status.logging || []).map((entry) => ["日志补传",
      entry.data.producer + " · " + entry.data.pending_batches + " 批 · " +
      (entry.data.pending_bytes / 1048576).toFixed(2) + " MiB · 上报 " + format(entry.utc_time, clock) +
      (entry.data.first_time ? " · " + format(entry.data.first_time) + " 至 " + format(entry.data.last_time) : "")]),
  ];
  $("board-state").textContent = active ? "运行中" : status.service.ActiveState || "未知";
  $("board-state").dataset.state = active ? "active" : "inactive";
  $("board-updated").textContent = "最近读取 " + format(new Date().toISOString(), clock) +
    " · 启动 " + (status.service.ExecMainStartTimestamp || "未知") +
    " · 监听 " + status.listen + " · 运行目录 " + status.runs;
  $("board-details").replaceChildren(...values.map(([label, value]) => {
    const item = node("div", null, "board-item");
    item.append(node("dt", label), node("dd", value));
    return item;
  }));
}

function renderTelemetry(payload) {
  const elapsed = (performance.now() - state.telemetryReceivedAt) / 1000;
  const snapshotFresh = elapsed <= payload.max_age_s;
  const age = (message) => Number.isFinite(message?.age_s) ? message.age_s : null;
  const fresh = (name) => {
    const message = payload.messages?.[name];
    return message?.fresh && snapshotFresh;
  };
  const connected = payload.connected && fresh('HEARTBEAT');
  const labels = {disabled: '未启用', unavailable: '无法读取', stale: '心跳过期', connected: '已连接'};
  $('flight-state').textContent = connected ? '已连接' :
    (payload.connected ? '观测快照过期' : labels[payload.state]) || '未知';
  $('flight-state').dataset.state = connected ? 'active' : 'inactive';
  $('flight-updated').textContent = '采样时间 ' + format(payload.checked_at) +
    ' · 采样时心跳年龄 ' + (age(payload.messages?.HEARTBEAT)?.toFixed(1) ?? '—') +
    ' s · 快照收到 ' + elapsed.toFixed(1) + ' s 前';
  const taskMode = {simulation: '仿真飞控', real: '真实飞控'}[payload.task_flight_mode] || '未知';
  $('flight-link').textContent = '飞控 → J14 GPIO → j14-gpio.service → PCB 调度器 → 观测页' +
    ' · 任务飞控来源 ' + taskMode + (payload.error ? ' · ' + payload.error : '');
  const values = payload.values || {};
  const value = (name, field, unit = '') => fresh(name) && Number.isFinite(values[field])
    ? display(values[field]) + unit : '—';
  let armed = '—';
  if (fresh('HEARTBEAT') && typeof values.armed === 'boolean') armed = values.armed ? '已解锁' : '未解锁';
  const fields = [
    ['解锁状态', armed],
    ['飞行模式码', value('HEARTBEAT', 'custom_mode')],
    ['横滚 / 俯仰 / 偏航', ['roll_deg', 'pitch_deg', 'yaw_deg'].map((field) => value('ATTITUDE', field, '°')).join(' / ')],
    ['相对高度', value('GLOBAL_POSITION_INT', 'relative_alt_m', ' m')],
    ['供电电压', value('SYS_STATUS', 'voltage_v', ' V')],
    ['剩余电量', fresh('SYS_STATUS') && values.battery_pct == null ? '未知' : value('SYS_STATUS', 'battery_pct', '%')],
    ['飞控类型 / 系统状态', value('HEARTBEAT', 'autopilot') + ' / ' + value('HEARTBEAT', 'system_status')],
    ['累计 CRC 拒收 / 发包', (payload.crc_rejects ?? '—') + ' / ' + (payload.tx_complete ?? '—')],
  ];
  $('flight-values').replaceChildren(...fields.map(([label, text]) => {
    const item = node('div', null, 'board-item');
    item.append(node('dt', label), node('dd', text));
    return item;
  }));
  const rows = Object.entries(payload.messages || {}).map(([name, message]) => {
    const row = node('tr');
    const data = message.data;
    const cells = [button(name, () => inspect('真实飞控 · ' + name, message)),
      node('span', data.sys + ' / ' + data.comp), node('span', age(message)?.toFixed(1) + ' s'),
      node('span', payload.rx_frames?.[name] ?? '—'),
      node('span', fresh(name) ? '新鲜' : snapshotFresh ? '已过期' : '快照过期')];
    cells.forEach((cell) => row.insertCell().append(cell));
    return row;
  });
  if (!rows.length) {
    const row = node('tr');
    const cell = node('td', '暂无真实飞控遥测');
    cell.colSpan = 5;
    row.append(cell);
    rows.push(row);
  }
  $('flight-messages').replaceChildren(...rows);
  renderCommandAvailability();
}

const commandNames = {
  'read-system-id': '读取系统编号', 'read-version': '读取飞控版本',
  'read-home': '读取 HOME 点', 'motor-test': '电机自检',
};

function motorParameters(command) {
  return command === 209 ? '0% 油门 · 1 秒' : '厂商怠速 · 1 秒';
}

function commandReadiness() {
  const payload = state.telemetry;
  const heartbeat = payload?.messages?.HEARTBEAT;
  const elapsed = (performance.now() - state.telemetryReceivedAt) / 1000;
  const connected = Boolean(payload?.connected && heartbeat?.fresh &&
    heartbeat.age_s + elapsed <= payload.max_age_s);
  const motorSafe = connected && payload.values?.armed === false;
  return {connected, motorSafe, motor: motorSafe && !state.commandPending};
}

function renderCommandAvailability() {
  const ready = commandReadiness();
  document.querySelectorAll('[data-flight-command]').forEach((item) => {
    item.disabled = !ready.connected || state.commandPending;
  });
  $('motor-test').disabled = !ready.motor;
  $('motor-test-sequence').disabled = !ready.motor;
  $('motor-number').disabled = state.commandPending;
  $('motor-command').disabled = state.commandPending;
  $('motor-availability').textContent = state.commandPending ? '指令执行中' :
    !ready.connected ? '等待新鲜飞控心跳' : state.telemetry.values?.armed !== false ? '需要飞控未解锁' : '飞控未解锁';
  $('motor-confirm-send').disabled = !ready.motor || !$('motor-confirm-ready').checked ||
    state.motorRequest?.profile !== state.profile;
  $('motor-confirm-state').textContent = ready.motor ? '执行前将再次检查飞控状态' : $('motor-availability').textContent;
}

function postFlightCommand(request) {
  return api('flight-command', {}, {
    method: 'POST', headers: {'Content-Type': 'application/json', 'X-PCB-Dashboard': state.csrf},
    body: JSON.stringify(request),
  });
}

async function sendMotorSequence() {
  if (!commandReadiness().motor) return;
  const generation = state.generation;
  const status = $('flight-command-status');
  const detail = $('flight-command-detail');
  const results = [];
  let motor = 1;
  state.commandPending = true;
  renderCommandAvailability();
  status.dataset.error = 'false';
  detail.hidden = true;
  try {
    for (; motor <= 4; motor++) {
      if (motor > 1) {
        // Let the one-second test and J14 command cooldown finish before the next request.
        await new Promise((resolve) => setTimeout(resolve, 2200));
        if (generation !== state.generation) return;
        await loadTelemetry(generation);
        if (generation !== state.generation) return;
      }
      if (!commandReadiness().motorSafe) throw new Error('需要新鲜心跳且飞控未解锁');
      status.textContent = '依次自检 · 等待电机 ' + motor + '/4 回执';
      const result = await postFlightCommand({command: 'motor-test', motor, motor_command: 209, confirmed: true});
      if (generation !== state.generation) return;
      results.push({motor, result});
      $('flight-command-result').textContent = JSON.stringify(results, null, 2);
      detail.hidden = false;
      if (result.ok !== true || result.msg !== 'COMMAND_ACK' || result.result !== 0) {
        throw new Error(result.error || ('飞控未接受指令（ACK ' + (result.result ?? '缺失') + '）'));
      }
    }
    status.textContent = '依次自检 · 电机 1–4 的指令均获飞控接受';
  } catch (error) {
    if (generation === state.generation) {
      status.textContent = '依次自检已停止 · 电机 ' + motor + ' · ' + error.message;
      status.dataset.error = 'true';
    }
  } finally {
    state.commandPending = false;
    renderCommandAvailability();
    refreshTelemetry();
  }
}

async function sendFlightCommand(request) {
  if (state.commandPending) return;
  const generation = state.generation;
  state.commandPending = true;
  renderCommandAvailability();
  $('flight-command-status').textContent = commandNames[request.command] + ' · 正在等待飞控回执';
  $('flight-command-status').dataset.error = 'false';
  $('flight-command-detail').hidden = true;
  try {
    const result = await postFlightCommand(request);
    if (generation !== state.generation) return;
    const ackResults = {0: '飞控已接受', 1: '暂时拒绝', 2: '拒绝', 3: '不支持', 4: '失败', 5: '执行中', 6: '已取消'};
    const errors = {
      'software UART timing interrupted; no retransmission': 'J14 软件串口发送时序中断，请核查回执后再操作',
      'idle-only timing rehearsal failed; no query emitted': 'J14 发送时序检查失败，本次未发出指令',
      'request and matching response not both verified': '等待飞控匹配回包超时',
      'a query is pending or just finished': '上一条指令执行中或刚结束，请稍后操作',
      'no fresh heartbeat from system 1, component 1': '缺少飞控 1/1 的新鲜心跳',
    };
    const wireConfirmed = result.wire_request_confirmed || result.tx_check?.wire_request_confirmed;
    const acceptedWithoutData = wireConfirmed && result.ack?.result === 0 && !result.ok;
    const outcome = acceptedWithoutData ? '飞控已接受，等待查询数据超时' :
      result.ok ? (result.msg === 'COMMAND_ACK' ? ackResults[result.result] : '已收到飞控回包') :
        errors[result.error] || result.error || ('飞控回执 · ' + (ackResults[result.result] || result.result));
    $('flight-command-status').textContent = commandNames[request.command] + ' · ' + outcome +
      (request.motor ? ' · 指令 ' + request.motor_command + ' · 电机 ' + request.motor +
        ' · ' + motorParameters(request.motor_command) : '') +
      (wireConfirmed ? ' · J14 发送波形已确认' : '');
    $('flight-command-status').dataset.error = String(!result.ok);
    $('flight-command-result').textContent = JSON.stringify(result, null, 2);
    $('flight-command-detail').hidden = false;
    if (request.command !== 'motor-test' && result.ok) $('flight-command-detail').open = true;
  } catch (error) {
    if (generation === state.generation) {
      $('flight-command-status').textContent = commandNames[request.command] + ' · ' + error.message;
      $('flight-command-status').dataset.error = 'true';
    }
  } finally {
    state.commandPending = false;
    renderCommandAvailability();
    refreshTelemetry();
  }
}

document.querySelectorAll('[data-flight-command]').forEach((item) => {
  item.addEventListener('click', () => sendFlightCommand({command: item.dataset.flightCommand}));
});
$('motor-number').replaceChildren(...Array.from({length: 4}, (_, index) =>
  new Option('电机 ' + (index + 1), String(index + 1))));
$('motor-command').addEventListener('change', () => {
  $('motor-parameters').textContent = '单电机 · ' + motorParameters(Number($('motor-command').value));
});
function confirmMotorTest(sequence) {
  if (!commandReadiness().motor) return;
  const motor = Number($('motor-number').value);
  const motorCommand = sequence ? 209 : Number($('motor-command').value);
  state.motorRequest = {profile: state.profile, motor, motor_command: motorCommand, sequence};
  $('motor-confirm-summary').textContent = sequence
    ? '按 1 → 2 → 3 → 4 的顺序逐个下发指令 209。每个电机 0% 油门、1 秒。遇到拒绝或超时会停止。'
    : '向 NJ535S 电机 ' + motor + ' 下发指令 ' + motorCommand + '，' + motorParameters(motorCommand) + '。';
  $('motor-confirm-ready').checked = false;
  renderCommandAvailability();
  $('motor-confirm').showModal();
}
$('motor-test').addEventListener('click', () => confirmMotorTest(false));
$('motor-test-sequence').addEventListener('click', () => confirmMotorTest(true));
$('motor-confirm-ready').addEventListener('change', renderCommandAvailability);
$('motor-confirm-cancel').addEventListener('click', () => $('motor-confirm').close());
$('motor-confirm').addEventListener('close', () => { state.motorRequest = null; });
$('motor-confirm-send').addEventListener('click', () => {
  if (!commandReadiness().motor || !$('motor-confirm-ready').checked ||
      state.motorRequest?.profile !== state.profile) return;
  const {motor, motor_command, sequence} = state.motorRequest;
  $('motor-confirm').close();
  if (sequence) sendMotorSequence();
  else sendFlightCommand({command: 'motor-test', motor, motor_command, confirmed: true});
});
for (const [id, name] of [['flight-health', 'SYS_STATUS'], ['flight-outputs', 'SERVO_OUTPUT_RAW']]) {
  $(id).addEventListener('click', async () => {
    await loadTelemetry(state.generation);
    inspect(name === 'SYS_STATUS' ? '飞控健康状态' : '电机 PWM 输出',
      state.telemetry?.messages?.[name] || {error: '尚未收到此消息'});
  });
}

async function loadTelemetry(generation) {
  let payload;
  try {
    payload = await api('telemetry');
  } catch (error) {
    payload = {state: 'unavailable', connected: false, messages: {}, error: error.message};
  }
  if (generation !== state.generation) return;
  state.telemetry = payload;
  state.telemetryReceivedAt = performance.now();
  renderTelemetry(payload);
}

function inspect(title, data, image) {
  $("inspector-title").textContent = title;
  $("inspector-json").hidden = Boolean(image);
  $("inspector-json").textContent = image ? "" : JSON.stringify(data, null, 2);
  $("inspector-image").hidden = !image;
  $("inspector-caption").textContent = image ? data : "";
  if (image) {
    $("inspector-image").src = image;
    $("inspector-image").alt = title;
  }
  $("inspector").showModal();
}

function rawPacket(record) {
  if (!record?.raw_b64) return "";
  const binary = atob(record.raw_b64);
  const bytes = Uint8Array.from(binary, (character) => character.charCodeAt(0));
  const lines = [];
  for (let offset = 0; offset < bytes.length; offset += 16) {
    const chunk = bytes.subarray(offset, offset + 16);
    const hex = Array.from(chunk, (byte) => byte.toString(16).padStart(2, "0")).join(" ");
    const ascii = Array.from(chunk, (byte) => byte >= 32 && byte <= 126 ? String.fromCharCode(byte) : ".").join("");
    lines.push(offset.toString(16).padStart(8, "0") + "  " + hex.padEnd(47, " ") + "  " + ascii);
  }
  return "原始报文 · " + bytes.length + " 字节\n" + lines.join("\n") +
    "\n\n完整记录\n" + JSON.stringify(record, null, 2);
}

function inspectLog(title, record) {
  const raw = rawPacket(record);
  inspect(title, raw ? raw : record);
  if (raw) $("inspector-json").textContent = raw;
}

function place(record) {
  return record.point ?? (record.from_point != null ? record.from_point + " → " + record.to_point : "");
}

function detail(record) {
  const angle = record.pose || record.target;
  return [
    place(record), record.attempt != null ? "第 " + record.attempt + " 次" : "",
    record.command != null ? "命令 " + record.command : "",
    record.result != null ? "应答 " + record.result + ({0: " · 接受", 1: " · 暂拒", 2: " · 拒绝",
      3: " · 不支持", 4: " · 失败", 5: " · 执行中", 6: " · 取消"}[record.result] || "") : "",
    record.horizontal_error_m != null ? "水平 " + display(record.horizontal_error_m) +
      " m / 高度 " + display(record.height_error_m) + " m" : "",
    angle ? "航向 " + display(angle.yaw_deg) + "° / 下视 " + display(angle.pitch_deg) + "°" : "",
    record.distance_m != null ? "里程 " + display(record.distance_m) + " m" : "",
    finishes[record.action] || "", record.flight_result, record.reason, record.text,
    record.http_status ? "HTTP " + record.http_status + " · " + record.status : "",
  ].filter(Boolean).join(" · ") || "—";
}

function eventRow(event) {
  const [label, group, direction] = events[event.type] || [event.type, "pcb", "PCB"];
  return { when: event.at, label, group, direction, info: detail(event), raw: event, name: event.type };
}

function protocolRow(log) {
  const source = log.source === "sitl" ? "flight" : log.source;
  const side = { flight: "飞控", gimbal: "云台", platform: "平台" }[source] || "PCB";
  const direction = { TX: "PCB → " + side, RX: side + " → PCB" }[log.direction] || "PCB";
  const name = log.kind === "TELEMETRY" ? log.data?.mavpackettype || log.kind : log.kind;
  return { when: log.utc_time, group: source, label: name, name, direction, info: detail(log.data || {}), raw: log };
}

function table(id, rows, empty) {
  const target = $(id);
  const fragment = document.createDocumentFragment();
  for (const row of rows) {
    const tr = node("tr");
    const badge = node("span", row.direction, "direction");
    badge.dataset.direction = row.direction.startsWith("PCB →") ? "out" : row.direction.includes("→") ? "in" : "local";
    for (const content of [node("time", format(row.when, clock)), badge,
      button(row.label, () => inspectLog(row.name + " · " + format(row.when), row.raw)),
      node("span", row.info)]) {
      tr.insertCell().append(content);
    }
    fragment.append(tr);
  }
  if (!rows.length) {
    const cell = node("td", empty);
    cell.colSpan = 4;
    const tr = node("tr");
    tr.append(cell);
    fragment.append(tr);
  }
  target.replaceChildren(fragment);
}

function timeline(run) {
  const rows = run.events.map(eventRow).reverse()
    .filter((row) => $("event-channel").value === "all" || row.group === $("event-channel").value);
  table("events", rows, "当前链路暂无事件");
  $("event-count").textContent = rows.length + " / " + run.events.length + " 条 · 北京时间 · 最新在上";
}

function renderChain(run) {
  const checkpoints = [
    ["接收任务包", ["QUEUED"]],
    ["启动飞控", ["ACCEPTED", "TAKEOFF"]],
    ["指点与到达", ["REPOSITION", "ACK", "ARRIVED"]],
    ["云台与拍摄", ["GIMBAL_SETPOINT", "GIMBAL_STABLE", "SHUTTER_INTENT", "SHUTTER", "PHOTO_CONFIRMED", "PHOTO"]],
    ["返航 / 收尾", ["FINISHING", "FINISH_FAILED", "SUCCEEDED", "FAILED"]],
  ];
  $("chain").replaceChildren(...checkpoints.map(([name, kinds]) => {
    const event = run.events.findLast((item) => kinds.includes(item.type));
    const item = node("li");
    item.dataset.reached = event?.type === "FAILED" || event?.type === "FINISH_FAILED" ? "failed" : String(Boolean(event));
    item.append(node("strong", name), node("small", event ?
      (events[event.type]?.[0] || event.type) + " · " + format(event.at, clock) : "暂无记录"));
    return item;
  }));
}

function renderRun(run, prior) {
  const { pack } = run;
  const arrived = new Set(run.events.filter((item) => item.type === "ARRIVED").map((item) => item.point));
  const lastPoint = run.events.findLast((item) => item.type === "REPOSITION" || item.type === "ARRIVED");
  const outcome = run.events.findLast((item) => terminal.has(item.type));
  const failure = outcome?.reason || run.events.findLast((item) => item.type === "FAILURE")?.reason;

  $("run-content").hidden = false;
  $("run-empty").hidden = true;
  $("run-status").textContent = statuses[run.status] || run.status;
  $("run-status").dataset.state = run.status;
  $("run-time").textContent = "接包 " + format(run.events[0]?.at);
  $("progress").textContent = arrived.size + " / " + pack.flight.points.length;
  $("point").textContent = lastPoint ? (events[lastPoint.type]?.[0] || lastPoint.type) + " · " + lastPoint.point : "等待航点";
  $("photos").textContent = run.photos.length + " 张";
  $("photo-detail").textContent = "漏拍 " + run.events.filter((item) => item.type === "MISSED").length +
    " · 回传失败 " + run.events.filter((item) => item.type === "MEDIA_FAILED").length;
  $("result").textContent = outcome?.flight_result || "待确认";
  $("finish").textContent = "计划 " + (finishes[pack.flight.finish] || pack.flight.finish);
  $("failure").hidden = !failure;
  $("failure").textContent = failure ? "执行异常 · " + failure : "";
  $("run-id").textContent = pack.run_id;
  $("pack").textContent = JSON.stringify(pack, null, 2);
  renderChain(run);
  timeline(run);

  const waypoints = $("waypoints");
  const previousScroll = prior?.pack.run_id === pack.run_id ? waypoints.scrollTop : 0;
  waypoints.replaceChildren(...pack.flight.points.map((point) => {
    const item = node("li");
    item.dataset.arrived = String(arrived.has(point.id));
    const actions = (pack.payload?.actions || []).filter((action) => action.at === point.id || action.to === point.id);
    item.append(node("strong", point.id + (arrived.has(point.id) ? " · 已到达" : "")),
      node("small", point.height_m + " m " + (point.height_ref === "MSL" ? "海拔" : "相对起飞点") +
        " · " + point.speed_mps + " m/s" + actions.map((action) => action.type === "SINGLE" ?
          " · 单拍 " + action.yaw_deg + "° / " + action.pitch_deg + "°" :
          " · 每 " + action.interval_m + " m 拍照").join("")));
    return item;
  }));
  waypoints.scrollTop = previousScroll;

  if (prior?.pack.run_id !== pack.run_id) state.photoLimit = 12;
  if (prior?.pack.run_id !== pack.run_id || prior?.photos.length !== run.photos.length) showPhotos(run);
}

function showPhotos(run) {
  const images = run.photos.slice(0, state.photoLimit).map((photo) => {
    const container = node("figure");
    const label = place(photo) || "成片";
    const params = new URLSearchParams({profile: state.profile, run_id: run.pack.run_id, photo_id: photo.capture_id});
    const url = "/api/photo?" + params;
    const capture = button("", () => inspect(label, detail(photo) + " · " + format(photo.captured_at), url), "photo-button");
    const thumbnail = node("img");
    thumbnail.src = url;
    thumbnail.alt = label;
    thumbnail.loading = "lazy";
    thumbnail.addEventListener("error", () => {
      capture.replaceChildren(node("span", "照片加载失败，点击重试"));
    }, {once: true});
    capture.append(thumbnail);
    const caption = node("figcaption");
    caption.append(node("strong", label), node("span", detail(photo)));
    container.append(capture, caption);
    return container;
  });
  $("gallery").replaceChildren(...(images.length ? images : [node("p", "该任务暂无成片", "notice")]));
  $("more-photos").hidden = run.photos.length <= state.photoLimit;
}

function renderLogs() {
  const source = $("log-source").value;
  const search = $("log-search").value.trim().toLowerCase();
  $("service-log").hidden = source !== "service";
  $("log-table").hidden = source === "service";
  $("older").hidden = !state.cursor || source === "service";
  if (source === "service") {
    const lines = state.service.lines || [];
    const filtered = lines.filter((line) => line.toLowerCase().includes(search));
    $("service-log").textContent = filtered.join("\n") || "暂无匹配的服务日志";
    $("log-count").textContent = filtered.length + " / " + lines.length + " 条";
    $("log-notice").textContent = state.service.source ? "来源 " + state.service.source : "该实例未提供服务日志";
    return;
  }

  const unique = new Map();
  for (const entry of [...state.earlier, ...state.trace]) {
    const key = entry.utc_time + "/" + entry.seq + "/" + entry.source;
    unique.set(key, entry);
  }
  const rows = [
    ...(state.run?.events.map(eventRow) || []),
    ...Array.from(unique.values()).filter((log) => !log.run_event_id).map(protocolRow),
  ].sort((a, b) => b.when.localeCompare(a.when));
  const filtered = rows.filter((row) => (source === "all" || source === row.group) &&
    (!search || [row.label, row.info, JSON.stringify(row.raw)].some((value) => value.toLowerCase().includes(search))));
  $("log-count").textContent = filtered.length + " / " + rows.length + " 条 · 北京时间";
  $("log-notice").textContent = state.traceAvailable
    ? "点选记录查看 JSON，采样记录含 MAVLink 消息和序号。"
    : "此运行暂无协议级采样。任务事件与服务日志仍可查阅。";
  table("log-rows", filtered, "暂无匹配的日志");
}

function setConfigStatus(message, problem = false) {
  $("config-status").textContent = message;
  $("config-status").className = problem ? "notice error" : "notice";
}

function renderConfig(config) {
  const groups = new Map();
  for (const field of config.fields) {
    if (!groups.has(field.group)) groups.set(field.group, []);
    groups.get(field.group).push(field);
  }
  $("modes").textContent = "飞控 " + config.modes.flight + " · 云台 " + config.modes.gimbal;
  $("config-fields").replaceChildren(...Array.from(groups, ([name, fields]) => {
    const section = node("details", null, "config-group");
    section.open = fields.some((field) => field.enabled);
    section.append(node("summary", name + " · " + fields.filter((field) => field.enabled).length + " 项可改"));
    const grid = node("div", null, "field-grid");
    for (const field of fields) {
      const label = node("label", field.label + (field.unit ? " · " + field.unit : ""), "field");
      const input = node("input");
      input.type = "number";
      input.name = field.key;
      input.disabled = !field.enabled;
      input.value = field.value ?? "";
      input.placeholder = field.enabled && field.optional ? "空白表示关闭" : "—";
      input.step = field.integer ? "1" : "any";
      if (field.min != null && !field.min_exclusive) input.min = field.min;
      if (field.max != null && !field.max_exclusive) input.max = field.max;
      input.required = field.enabled && !field.optional;
      label.append(input, node("span", field.key + (field.enabled ? "" : " · 当前实例未启用")));
      grid.append(label);
    }
    section.append(grid);
    return section;
  }));
  $("config-save").disabled = !config.fields.some((field) => field.enabled);
  $("config-connection").hidden = !config.connection.length;
  $("connection-fields").replaceChildren(...config.connection.map((field) => {
    const item = node("div", null, "field");
    const value = node("dd", field.value);
    value.append(node("small", field.key, "mono"));
    item.append(node("dt", field.label), value);
    return item;
  }));
}

async function loadConfig() {
  const generation = state.generation;
  try {
    const config = await api("config");
    if (generation !== state.generation) return;
    state.config = config;
    renderConfig(config);
    setConfigStatus("保存写入选中实例的配置文件。PCB 下次启动时生效。");
  } catch (error) {
    if (generation === state.generation) setConfigStatus(error.message, true);
  }
}

$("config-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const generation = state.generation;
  const changes = {};
  for (const field of state.config.fields.filter((field) => field.enabled)) {
    const input = event.currentTarget.elements.namedItem(field.key);
    const value = input.value === "" ? null : input.valueAsNumber;
    if (field.value !== value) changes[field.key] = value;
  }
  if (!Object.keys(changes).length) {
    setConfigStatus("没有数值变更。");
    return;
  }
  $("config-save").disabled = true;
  try {
    const config = await api("config", {}, {
      method: "POST", headers: {"Content-Type": "application/json", "X-PCB-Dashboard": state.csrf},
      body: JSON.stringify({revision: state.config.revision, changes}),
    });
    if (generation !== state.generation) return;
    state.config = config;
    renderConfig(config);
    setConfigStatus("已保存 " + Object.keys(changes).length + " 项。PCB 下次启动时生效。");
  } catch (error) {
    if (generation === state.generation) {
      $("config-save").disabled = false;
      setConfigStatus(error.message, true);
    }
  }
});

function clearTrace() {
  state.trace = [];
  state.earlier = [];
  state.cursor = null;
  state.traceAvailable = false;
  state.traceQuery = null;
}

async function loadLogs(generation) {
  const source = $("log-source").value;
  const id = state.run?.pack.run_id;
  if (source === "service") {
    const service = await api("service");
    if (generation === state.generation && $("log-source").value === source) {
      state.service = service;
      renderLogs();
    }
    return;
  }
  if (!id) {
    renderLogs();
    return;
  }
  const channel = {flight: "sitl", gimbal: "gimbal", platform: "platform", pcb: "pcb"}[source] || "all";
  const key = id + "/" + channel;
  if (state.traceQuery !== key) {
    clearTrace();
    state.traceQuery = key;
  }
  const payload = await api("trace", {run_id: id, channel});
  if (generation !== state.generation || state.traceQuery !== key || $("log-source").value !== source) return;
  state.trace = payload.records;
  state.traceAvailable = payload.available;
  if (!state.earlier.length) state.cursor = payload.before;
  renderLogs();
}

$("older").addEventListener("click", async () => {
  const generation = state.generation;
  const key = state.traceQuery;
  const [id, channel] = key.split("/");
  $("older").disabled = true;
  try {
    const value = await api("trace", {run_id: id, channel, before: state.cursor.join(",")});
    if (generation !== state.generation || key !== state.traceQuery) return;
    state.earlier.push(...value.records);
    state.cursor = value.before;
    renderLogs();
  } catch (error) {
    if (generation === state.generation) setError(error);
  } finally {
    $("older").disabled = false;
  }
});

function chooseTab(tab) {
  state.tab = tab;
  for (const item of document.querySelectorAll("[data-tab]")) {
    const selected = item.dataset.tab === tab;
    item.setAttribute("aria-selected", String(selected));
    $(item.dataset.tab).hidden = !selected;
    if (selected) $("title").textContent = item.textContent;
  }
  if (tab === "logs") {
    renderLogs();
    refresh();
  }
  if (tab === "settings" && state.profile && !state.config) loadConfig();
  if (tab === 'telemetry' && state.profile) refresh();
  if (tab === 'telemetry' && state.profile) refreshTelemetry();
}

let pending = false;
let timer;
async function refresh() {
  if (pending) return;
  pending = true;
  clearTimeout(timer);
  const generation = state.generation;
  try {
    if (!state.profile) {
      const result = await api("dashboard");
      state.csrf = result.csrf;
      $("profile").replaceChildren(...result.profiles.filter((profile) => profile.connected)
        .map((profile) => new Option(profile.label, profile.id)));
      state.profile = $("profile").value;
      $("profile").disabled = !state.profile;
      if (!state.profile) throw new Error("未找到可读取的 PCB 实例");
      if (state.tab === "settings") loadConfig();
    }
    if (!state.board || Date.now() - state.boardCheckedAt >= 15000) {
      const status = await api("status");
      if (generation !== state.generation) return;
      renderBoardStatus(status);
      state.boardCheckedAt = Date.now();
    }
    const list = await api("runs");
    if (generation !== state.generation) return;
    if (!list.some((run) => run.id === state.selected)) state.selected = "";
    const revision = JSON.stringify(list);
    if (revision !== state.listRevision) {
      $("runs").replaceChildren(new Option("跟随最新任务", ""), ...list.map((run) => new Option(
        format(run.started_at) + " · " + (statuses[run.status] || run.status) + " · " + run.id.slice(0, 8), run.id,
      )));
      $("runs").value = state.selected;
      $("runs").disabled = !list.length;
      state.listRevision = revision;
    }
    const picked = list.find((run) => run.id === state.selected) || list[0];
    if (picked && (state.run?.pack.run_id !== picked.id || state.runRevision !== picked.updated_at)) {
      const run = await api("run", {run_id: picked.id});
      if (generation !== state.generation) return;
      const prior = state.run;
      if (prior?.pack.run_id !== run.pack.run_id) clearTrace();
      state.run = run;
      state.runRevision = picked.updated_at;
      renderRun(run, prior);
    }
    if (!picked) {
      state.run = null;
      $("run-content").hidden = true;
      $("run-empty").hidden = false;
      $("run-empty").textContent = "此实例还没有任务运行记录";
    }
    $("detail").textContent = picked ? picked.device_id + " · 最近事件 " + format(picked.updated_at) : "";
    if (state.tab === "logs") await loadLogs(generation);
    if (generation === state.generation) setError(null);
  } catch (error) {
    if (generation === state.generation) setError(error);
  } finally {
    pending = false;
    timer = setTimeout(refresh, generation !== state.generation ? 0 : 3000);
  }
}

document.querySelectorAll("[data-tab]").forEach((item) => item.addEventListener("click", () => chooseTab(item.dataset.tab)));
$("profile").addEventListener("change", () => {
  state.profile = $("profile").value;
  state.selected = "";
  state.run = null;
  state.config = null;
  state.service = [];
  state.board = null;
  state.boardCheckedAt = 0;
  state.telemetry = null;
  $('motor-confirm').close();
  $('flight-command-status').textContent = '选择指令后显示回执';
  $('flight-command-detail').hidden = true;
  renderCommandAvailability();
  $('flight-values').replaceChildren();
  $('flight-messages').replaceChildren();
  $('flight-state').textContent = '读取中';
  $('flight-state').dataset.state = 'inactive';
  state.listRevision = null;
  state.generation++;
  clearTrace();
  $("config-fields").replaceChildren();
  $("config-connection").hidden = true;
  $("config-save").disabled = true;
  $("config-status").textContent = "正在读取参数";
  $("run-content").hidden = true;
  $("run-empty").textContent = "正在读取任务记录";
  $("run-empty").hidden = false;
  if (state.tab === "settings") loadConfig();
  refresh();
});
$("runs").addEventListener("change", () => {
  state.selected = $("runs").value;
  state.generation++;
  refresh();
});
$("event-channel").addEventListener("change", () => state.run && timeline(state.run));
$("log-source").addEventListener("change", () => {
  clearTrace();
  renderLogs();
  refresh();
});
$("log-search").addEventListener("input", renderLogs);
$("config-refresh").addEventListener("click", loadConfig);
$("more-photos").addEventListener("click", () => {
  state.photoLimit += 12;
  showPhotos(state.run);
});
$("inspector-close").addEventListener("click", () => $("inspector").close());
let telemetryPending = false;
async function refreshTelemetry() {
  if (telemetryPending || state.tab !== 'telemetry' || !state.profile) return;
  telemetryPending = true;
  try {
    await loadTelemetry(state.generation);
  } finally {
    telemetryPending = false;
  }
}
setInterval(refreshTelemetry, 1000);
setInterval(() => {
  if (state.tab === 'telemetry' && state.telemetry) renderTelemetry(state.telemetry);
}, 1000);
refresh();

