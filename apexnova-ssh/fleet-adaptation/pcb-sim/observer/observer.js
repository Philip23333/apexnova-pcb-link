"use strict";

const byId = (id) => document.getElementById(id);
const runs = byId("runs");
const channel = byId("channel");
const notice = byId("notice");
const workspace = byId("workspace");
const preview = byId("preview");
const eventDetail = byId("event-detail");
const terminal = new Set(["SUCCEEDED", "FAILED"]);
const finishNames = { RTL: "返航", HOLD: "悬停", LAND: "原地降落" };
const statusNames = {
  QUEUED: "已入队", ACCEPTED: "已接收", TAKEOFF: "起飞", REPOSITION: "飞往目标",
  ARRIVED: "到点", FINISHING: "收尾中", SUCCEEDED: "已完成", FAILED: "失败",
};
const resultNames = {
  0: "已接受", 1: "暂拒", 2: "拒绝", 3: "不支持", 4: "失败", 5: "执行中", 6: "已取消",
};
const directions = {
  platform: ["platform", "平台 → PCB", "in"],
  report: ["platform", "PCB → 任务接口", "out"],
  flightOut: ["flight", "PCB → 飞控", "out"],
  flightIn: ["flight", "飞控 → PCB", "in"],
  payloadOut: ["payload", "PCB → 吊舱", "out"],
  payloadIn: ["payload", "吊舱 → PCB", "in"],
  internal: ["internal", "PCB 内部", "internal"],
};
const eventTypes = {
  QUEUED: ["收到任务包", "platform"],
  ACCEPTED: ["任务已接收", "report"],
  TAKEOFF: ["开始起飞", "flightOut"],
  REPOSITION: ["下发指点 192", "flightOut"],
  ACK: ["指点 ACK", "flightIn"],
  ACK_TIMEOUT: ["等待 ACK 超时", "internal"],
  ARRIVED: ["判定到点", "internal"],
  SHUTTER: ["触发快门", "payloadOut"],
  PHOTO: ["确认成片", "payloadIn"],
  MISSED: ["拍照遗漏或失败", "internal"],
  FINISHING: ["开始收尾", "flightOut"],
  FINISH_FAILED: ["收尾失败", "internal"],
  FAILURE: ["执行异常", "internal"],
  FAILED: ["任务失败", "report"],
  SUCCEEDED: ["任务完成", "report"],
};
const dateTime = new Intl.DateTimeFormat("sv-SE", {
  dateStyle: "short", timeStyle: "medium", timeZone: "Asia/Shanghai",
});
const eventTime = new Intl.DateTimeFormat("en-GB", {
  hour: "2-digit", minute: "2-digit", second: "2-digit", fractionalSecondDigits: 3,
  timeZone: "Asia/Shanghai",
});

let selected = "";
let currentRun;
let lastRunJson = "";
let activeEvent;
let timer;
let refreshing = false;

function node(tag, value, cssClass) {
  const element = document.createElement(tag);
  if (value != null) element.textContent = value;
  if (cssClass) element.className = cssClass;
  return element;
}

function number(value, digits = 2) {
  return typeof value === "number" ? value.toFixed(digits) : "—";
}

function fullTime(value) {
  return value ? dateTime.format(new Date(value)) : "—";
}

function targetLabel(record) {
  if (record.point != null) return record.point;
  if (record.distance_m != null) {
    return `${record.from_point} → ${record.to_point} · ${record.distance_m} m`;
  }
  return "";
}

function eventHint(event) {
  const position = targetLabel(event);
  const extras = [];
  if (event.attempt != null) extras.push(`第 ${event.attempt} 次`);
  if (event.result != null) extras.push(`${resultNames[event.result] ?? "状态"} (${event.result})`);
  if (event.horizontal_error_m != null) {
    extras.push(`水平 ${number(event.horizontal_error_m)} m，垂直 ${number(event.height_error_m)} m`);
  }
  if (event.pose) {
    extras.push(`${number(event.pose.yaw_deg)}° / ${number(event.pose.pitch_deg)}°`);
  }
  if (event.action) extras.push(finishNames[event.action] ?? event.action);
  if (event.reason) extras.push(event.reason);
  if (event.flight_result) extras.push(event.flight_result);
  return [position, ...extras].filter(Boolean).join(" · ") || "—";
}

function renderPlan(pack) {
  const plan = node("ul");
  const altitude = ({ height_m, height_ref }) => (
    `${height_m} m · ${height_ref === "MSL" ? "海拔" : "相对起飞点"}`
  );
  const entry = (title, detail) => {
    const row = node("li");
    row.append(node("strong", title), node("small", detail));
    plan.append(row);
  };
  const { flight, payload } = pack;
  entry("起飞", altitude(flight.takeoff));
  for (const point of flight.points) {
    const segment = payload.actions.find((action) => action.type === "DISTANCE" && action.to === point.id);
    if (segment) {
      const pose = segment.pose
        ? `航向 ${number(segment.pose.yaw_deg)}° · 下视 ${number(segment.pose.pitch_deg)}°`
        : `保持 ${segment.pose_from} 点姿态`;
      entry(`${segment.from} → ${segment.to} 定距拍照`, `每 ${segment.interval_m} m · ${pose}`);
    }
    entry(`${point.id} 指点`, `${altitude(point)} · ${point.speed_mps} m/s`);
    const photo = payload.actions.find((action) => action.type === "SINGLE" && action.at === point.id);
    if (photo) entry(`${point.id} 单拍`, `航向 ${photo.yaw_deg}° · 下视 ${photo.pitch_deg}°`);
  }
  byId("plan").replaceChildren(plan);
  byId("pack").textContent = JSON.stringify(pack, null, 2);
}

function renderEvents(events) {
  const fragment = document.createDocumentFragment();
  let count = 0;
  for (const event of [...events].reverse()) {
    const [label, kind] = eventTypes[event.type] ?? [event.type, "internal"];
    const [group, direction, flow] = directions[kind];
    if (channel.value !== "all" && channel.value !== group) continue;
    count++;
    const row = node("tr");
    const timestamp = node("time", eventTime.format(new Date(event.at)));
    timestamp.dateTime = event.at;
    timestamp.title = fullTime(event.at);
    const badge = node("span", direction, "direction");
    badge.dataset.direction = flow;
    const button = node("button", label, "event-button");
    button.type = "button";
    button.title = event.type;
    button.setAttribute("aria-current", String(activeEvent === event.id));
    button.addEventListener("click", () => {
      activeEvent = event.id;
      byId("events").querySelector('[aria-current="true"]')?.setAttribute("aria-current", "false");
      button.setAttribute("aria-current", "true");
      byId("event-label").textContent = `#${event.id} ${event.type} JSON`;
      byId("event-json").textContent = JSON.stringify(event, null, 2);
      eventDetail.hidden = false;
      eventDetail.open = true;
    });
    for (const item of [timestamp, badge, button, node("span", eventHint(event))]) {
      const cell = row.insertCell();
      cell.append(item);
    }
    fragment.append(row);
  }
  if (!count) {
    const row = node("tr");
    const cell = row.insertCell();
    cell.colSpan = 4;
    cell.textContent = "当前链路暂无事件";
    fragment.append(row);
  }
  byId("events").replaceChildren(fragment);
  byId("event-count").textContent = `${count} / ${events.length} 条 · UTC+8 · 最新在上`;
}

function renderPhotos(runId, photos) {
  const gallery = byId("gallery");
  const fragment = document.createDocumentFragment();
  for (const photo of photos) {
    const label = targetLabel(photo) || "成片";
    const source = `/api/runs/${runId}/photos/${photo.capture_id}`;
    const angles = `航向 ${number(photo.pose?.yaw_deg)}° · 下视 ${number(photo.pose?.pitch_deg)}°`;
    const exposure = photo.exposure_position;
    const detail = [angles, fullTime(photo.captured_at)];
    if (photo.exposure_distance_m != null) detail.push(`实拍里程 ${number(photo.exposure_distance_m)} m`);
    if (exposure) detail.push(`位置 ${number(exposure.lat, 6)}, ${number(exposure.lon, 6)} · 高 ${number(exposure.height_m)} m`);
    const figure = node("figure");
    const button = node("button", null, "photo-button");
    button.type = "button";
    button.setAttribute("aria-label", `预览 ${label}`);
    const image = node("img");
    image.alt = label;
    image.loading = "lazy";
    image.src = source;
    button.append(image);
    button.addEventListener("click", () => {
      const enlarged = byId("preview-image");
      enlarged.src = source;
      enlarged.alt = label;
      byId("preview-caption").textContent = [label, ...detail].join(" · ");
      preview.showModal();
    });
    const caption = node("figcaption");
    caption.append(node("strong", label), node("span", angles));
    if (photo.exposure_distance_m != null) caption.append(node("div", `实拍 ${number(photo.exposure_distance_m)} m`));
    figure.append(button, caption);
    fragment.append(figure);
  }
  if (!photos.length) fragment.append(node("p", "当前运行暂无成片", "notice"));
  gallery.replaceChildren(fragment);
}

function renderRun(run) {
  const { pack, events, photos, status } = run;
  const changedRun = currentRun?.pack.run_id !== pack.run_id;
  if (changedRun) {
    preview.close();
    activeEvent = undefined;
    eventDetail.hidden = true;
    eventDetail.open = false;
    renderPlan(pack);
  }
  byId("run-status").textContent = statusNames[status] ?? status;
  byId("run-status").dataset.state = terminal.has(status) ? status : "active";
  byId("device").textContent = pack.device_id;
  byId("finish").textContent = finishNames[pack.flight.finish] ?? pack.flight.finish;
  const outcome = events.findLast((event) => terminal.has(event.type));
  byId("result").textContent = outcome?.flight_result ?? "—";
  byId("count").textContent = `${photos.length} 张`;
  byId("run-id").textContent = pack.run_id;
  byId("started-at").textContent = `${fullTime(events[0]?.at)} UTC+8`;
  if (events[0]?.at) byId("started-at").dateTime = events[0].at;
  renderEvents(events);
  if (changedRun || currentRun.photos.length !== photos.length) renderPhotos(pack.run_id, photos);
  currentRun = run;
  workspace.hidden = false;
}

async function read(path) {
  const response = await fetch(path, { signal: AbortSignal.timeout(5000) });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return response.text();
}

let lastListJson = "";
function updateRuns(list, raw) {
  if (!list.some((run) => run.id === selected)) selected = "";
  if (raw === lastListJson) return;
  lastListJson = raw;
  runs.replaceChildren(new Option("跟随最新任务", ""), ...list.map((run) => new Option(
    `${fullTime(run.started_at)} · ${finishNames[run.finish] ?? run.finish} · ${statusNames[run.status] ?? run.status} · ${run.id.slice(0, 8)}`,
    run.id,
  )));
  runs.value = selected;
  runs.disabled = !list.length;
}

async function refresh() {
  if (refreshing) return;
  refreshing = true;
  clearTimeout(timer);
  const connection = byId("connection");
  let fetchSelection;
  try {
    const listJson = await read("/api/runs");
    const list = JSON.parse(listJson);
    updateRuns(list, listJson);
    fetchSelection = selected;
    const target = selected || list[0]?.id;
    if (target) {
      const record = list.find((run) => run.id === target);
      if (target !== currentRun?.pack.run_id || !terminal.has(record.status) || currentRun.status !== record.status) {
        const raw = await read(`/api/runs/${target}`);
        if (fetchSelection !== selected) return;
        if (raw !== lastRunJson) renderRun(JSON.parse(raw));
        lastRunJson = raw;
      }
    } else {
      currentRun = undefined;
      lastRunJson = "";
      workspace.hidden = true;
    }
    notice.hidden = Boolean(target);
    notice.textContent = target ? "" : "暂无 PCB 任务运行记录";
    connection.textContent = "已连接 · 每 2 秒刷新";
    connection.dataset.error = "false";
  } catch (error) {
    notice.textContent = `读取运行记录失败（${error.message}），正在重试`;
    notice.hidden = false;
    connection.textContent = "读取失败";
    connection.dataset.error = "true";
  } finally {
    refreshing = false;
    timer = setTimeout(refresh, fetchSelection !== undefined && fetchSelection !== selected ? 0 : 2000);
  }
}

runs.addEventListener("change", () => {
  selected = runs.value;
  refresh();
});
channel.addEventListener("change", () => {
  if (!currentRun) return;
  activeEvent = undefined;
  eventDetail.hidden = true;
  renderEvents(currentRun.events);
});
refresh();
