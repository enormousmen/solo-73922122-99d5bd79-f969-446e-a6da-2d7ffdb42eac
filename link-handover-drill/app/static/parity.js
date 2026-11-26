/* XOR 校验包排程演练 —— 分组编辑、排程渲染与丢包回放（纯原生 JS）。
 *
 * 数据流：
 *   表单 → POST /api/parity/schedule → 排程 + 自检
 *   排程 + 丢包参数 → POST /api/parity/replay → 收齐/恢复结果 + 事件时间线
 * 回放按虚拟时间推进：槽位网格根据各包发送/到达时刻着色，事件写入日志，
 * complete 事件落定时翻转各组卡片并显示恢复内容。
 */
"use strict";

const $ = (sel) => document.querySelector(sel);
const SLOT_COUNT = window.SLOT_COUNT;
const SLOT_MS = window.SLOT_MS;
const MAX_GROUPS = window.MAX_GROUPS;
const GROUP_COLORS = ["#38bdf8", "#f59e0b", "#a78bfa", "#34d399", "#fb7185", "#facc15"];

let schedule = null;        // 最近一次排程结果
let replay = null;          // 最近一次回放结果
let groupNum = 2;
let rafId = null;
let speed = 4;
let startWall = 0;
let startVirt = 0;
let evIndex = 0;
let doneGroups = new Set();

const ROLE_TEXT = { data: "数据包", parity: "XOR 校验包" };
const METHOD_TEXT = {
  original: "三个原包直接收齐",
  recovered: "缺失 1 个原包，XOR 恢复成功",
  failed: "丢失 ≥2 个同组包，无法恢复",
};

// ------------------------------------------------------------ 分组编辑器
function defaultGroup(idx) {
  const demos = [
    { deadline: 2000, pkts: [["L1", 2, "AAA"], ["L2", 4, "BBB"], ["L1", 5, "CCC"]] },
    { deadline: 3000, pkts: [["L2", 10, "abc"], ["L1", 12, "def"], ["L2", 13, "ghi"]] },
    { deadline: 3500, pkts: [["L1", 20, "111"], ["L2", 22, "222"], ["L1", 24, "333"]] },
  ];
  const d = demos[idx % demos.length];
  return { deadline_ms: d.deadline, packets: d.pkts.map(([link, slot, payload]) =>
    ({ link, slot, payload })) };
}

function renderEditor() {
  const box = $("#group-editor");
  box.innerHTML = "";
  for (let gi = 0; gi < groupNum; gi++) {
    const existing = box.dataset.cache ? JSON.parse(box.dataset.cache)[gi] : null;
    const g = existing || defaultGroup(gi);
    const block = document.createElement("div");
    block.className = "group-block";
    block.style.borderColor = GROUP_COLORS[gi];
    block.innerHTML = `
      <div class="group-head">
        <b style="color:${GROUP_COLORS[gi]}">第 ${gi + 1} 组</b>
        <label class="deadline">收齐截止时刻 (ms)
          <input type="number" min="0" max="20000" step="50"
                 value="${g.deadline_ms}" data-field="deadline" required>
        </label>
      </div>
      <div class="pkt-rows">
        ${g.packets.map((p, pi) => `
        <div class="pkt-row">
          <span class="pkt-tag">数据包 ${pi + 1}</span>
          <select data-field="link">
            <option value="L1" ${p.link === "L1" ? "selected" : ""}>L1</option>
            <option value="L2" ${p.link === "L2" ? "selected" : ""}>L2</option>
          </select>
          <input type="number" min="0" max="79" step="1" value="${p.slot}"
                 data-field="slot" title="发送槽 0–79">
          <input type="text" value="${escapeHtml(p.payload)}" data-field="payload"
                 maxlength="128" placeholder="样例数据（同组三个等长）">
        </div>`).join("")}
      </div>`;
    box.appendChild(block);
  }
  $("#group-count").textContent = String(groupNum);
}

function cacheEditor() {
  $("#group-editor").dataset.cache = JSON.stringify(collectGroups());
}

function collectGroups() {
  return [...document.querySelectorAll(".group-block")].map((block) => ({
    deadline_ms: Number(block.querySelector('[data-field="deadline"]').value),
    packets: [...block.querySelectorAll(".pkt-row")].map((row) => ({
      link: row.querySelector('[data-field="link"]').value,
      slot: Number(row.querySelector('[data-field="slot"]').value),
      payload: row.querySelector('[data-field="payload"]').value,
    })),
  }));
}

$("#group-plus").addEventListener("click", () => {
  if (groupNum >= MAX_GROUPS) return;
  cacheEditor();
  groupNum++;
  renderEditor();
});
$("#group-minus").addEventListener("click", () => {
  if (groupNum <= 1) return;
  cacheEditor();
  groupNum--;
  renderEditor();
});

document.querySelectorAll(".preset-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    const p = window.PARITY_PRESETS[btn.dataset.preset];
    $("#delay_l1_ms").value = p.delay_l1_ms;
    $("#delay_l2_ms").value = p.delay_l2_ms;
    $("#max_burst").value = p.max_burst;
    groupNum = p.groups.length;
    $("#group-editor").dataset.cache = JSON.stringify(p.groups);
    renderEditor();
  });
});

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

// ------------------------------------------------------------ 生成排程
$("#cfg-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const errBox = $("#form-error");
  errBox.hidden = true;
  const payload = {
    delay_l1_ms: Number($("#delay_l1_ms").value),
    delay_l2_ms: Number($("#delay_l2_ms").value),
    max_burst: Number($("#max_burst").value),
    groups: collectGroups(),
  };
  $("#run-btn").disabled = true;
  try {
    const resp = await fetch("/api/parity/schedule", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await resp.json();
    if (!resp.ok) {
      errBox.textContent = data.error || "排程失败";
      errBox.hidden = false;
      return;
    }
    schedule = data;
    renderSchedule();
    $("#replay-speed").hidden = false;
  } catch (err) {
    errBox.textContent = "请求失败：" + err.message;
    errBox.hidden = false;
  } finally {
    $("#run-btn").disabled = false;
  }
});

// ------------------------------------------------------------ 排程渲染
function renderSchedule() {
  $("#schedule-card").hidden = false;
  const banner = $("#schedule-banner");
  if (schedule.feasible) {
    banner.innerHTML = `<span class="badge success">排程可行</span>
      <span class="muted">已为每组在最后数据槽之后的空槽安排 XOR 校验包，并通过全部自检</span>`;
    $("#infeasible-box").hidden = true;
    $("#schedule-body").hidden = false;
    $("#replay-card").hidden = false;
  } else {
    banner.innerHTML = `<span class="badge rollback">不可行</span>
      <span class="muted">不存在能覆盖全部允许丢包情形的排程，请调整数据槽/截止时刻/丢包长度</span>`;
    $("#infeasible-box").hidden = false;
    $("#schedule-body").hidden = true;
    $("#replay-card").hidden = true;
    $("#infeasible-reasons").innerHTML =
      schedule.reasons.map((r) => `<li>${escapeHtml(r)}</li>`).join("");
    return;
  }

  renderGrid("#slot-grid", schedule.occupied_slots, null);
  $("#grid-legend").innerHTML = schedule.groups.map((g) =>
    `<span><i class="swatch" style="background:${GROUP_COLORS[g.index]}"></i>第 ${g.index + 1} 组</span>`
  ).join("") + `<span><i class="swatch parity-sw"></i>虚线框 = XOR 校验包</span>`;

  $("#group-details").innerHTML = schedule.groups.map((g) => {
    const rows = [...g.packets, g.parity].map((p) => `
      <tr>
        <td>${p.role === "parity" ? "校验包 P" : "数据包 " + (p.index + 1)}</td>
        <td>${p.link}</td>
        <td>${p.slot}<small>（${p.send_ms}ms 发）</small></td>
        <td>${p.arrive_ms}</td>
        <td class="mono">${p.payload ? escapeHtml(p.payload) : "—"}</td>
        <td class="mono hex">${escapeHtml(p.payload_hex)}</td>
      </tr>`).join("");
    return `
    <div class="detail-block" style="border-color:${GROUP_COLORS[g.index]}">
      <h4>第 ${g.index + 1} 组 · 截止 ${g.deadline_ms}ms · 包长 ${g.payload_size} 字节
        · 最后数据槽 ${g.last_data_slot} · 最坏情形收齐 <b>${g.worst_complete_ms}ms</b>
        <span class="${g.worst_complete_ms <= g.deadline_ms ? "ok-text" : "bad-text"}">
          ${g.worst_complete_ms <= g.deadline_ms ? "（满足时限）" : "（超时）"}</span>
      </h4>
      <table class="detail-table">
        <thead><tr><th>角色</th><th>链路</th><th>槽位</th><th>到达(ms)</th><th>原文</th><th>字节(hex)</th></tr></thead>
        <tbody>${rows}</tbody>
      </table>
    </div>`;
  }).join("");

  $("#schedule-checks").innerHTML = schedule.checks.map((c) => `
    <li class="${c.ok ? "ok" : "fail"}">
      <span class="mark">${c.ok ? "✔" : "✖"}</span>${escapeHtml(c.name)}
      <span class="detail">${escapeHtml(c.detail)}</span>
    </li>`).join("");
}

function renderGrid(selector, occupied, lossSpec) {
  const host = $(selector);
  host.innerHTML = "";
  const ruler = document.createElement("div");
  ruler.className = "grid-row ruler";
  ruler.innerHTML = `<div class="lane-name"></div>` +
    Array.from({ length: SLOT_COUNT }, (_, s) =>
      `<div class="cell ruler-cell">${s % 5 === 0 ? s : ""}</div>`).join("");
  host.appendChild(ruler);

  for (const link of ["L1", "L2"]) {
    const row = document.createElement("div");
    row.className = "grid-row";
    row.dataset.link = link;
    row.innerHTML = `<div class="lane-name">${link}</div>` +
      Array.from({ length: SLOT_COUNT }, (_, slot) => {
        const pkt = occupied[link][slot];
        if (!pkt) return `<div class="cell empty" data-slot="${slot}"></div>`;
        const cls = `cell g${pkt.group} ${pkt.role}`;
        const label = pkt.role === "parity" ? "P" : String(pkt.group + 1);
        return `<div class="${cls}" data-slot="${slot}" data-group="${pkt.group}"
          title="${ROLE_TEXT[pkt.role]}｜组${pkt.group + 1}｜${link} 槽${slot}｜${pkt.arrive_ms}ms 到达">
          ${label}</div>`;
      }).join("");
    host.appendChild(row);
  }
  if (lossSpec) markLoss(selector, lossSpec);
}

function markLoss(selector, lossSpec) {
  if (!lossSpec.link || !lossSpec.length) return;
  const row = document.querySelector(`${selector} .grid-row[data-link="${lossSpec.link}"]`);
  for (let s = lossSpec.start; s < lossSpec.start + lossSpec.length; s++) {
    const cell = row.querySelector(`.cell[data-slot="${s}"]`);
    if (cell) cell.classList.add("lost");
  }
}

// ------------------------------------------------------------ 回放
document.querySelectorAll("#replay-speed .speed-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("#replay-speed .speed-btn").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    speed = Number(btn.dataset.speed);
    if (replay) {
      startVirt = currentVirtual();
      startWall = performance.now();
      if (speed === 0) seekReplay(replay.max_ts);
    }
  });
});

$("#replay-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const errBox = $("#replay-error");
  errBox.hidden = true;
  const link = $("#loss_link").value;
  const loss = link
    ? { link, start: Number($("#loss_start").value), length: Number($("#loss_len").value) }
    : { link: null, start: 0, length: 0 };
  try {
    const resp = await fetch("/api/parity/replay", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ schedule, loss }),
    });
    const data = await resp.json();
    if (!resp.ok) {
      errBox.textContent = data.error || "回放失败";
      errBox.hidden = false;
      return;
    }
    replay = data;
    setupReplay();
    playReplay();
    $("#replay-replay").disabled = false;
  } catch (err) {
    errBox.textContent = "请求失败：" + err.message;
    errBox.hidden = false;
  }
});

$("#replay-replay").addEventListener("click", () => {
  if (replay) { setupReplay(); playReplay(); }
});

function setupReplay() {
  cancelAnimationFrame(rafId);
  evIndex = 0;
  doneGroups = new Set();
  $("#replay-result").hidden = false;
  $("#replay-log").innerHTML = "";
  $("#replay-clock").textContent = "0";
  const loss = replay.loss;
  $("#replay-loss-label").textContent = loss.link
    ? `${loss.link} 槽 ${loss.start}–${loss.start + loss.length - 1}（${loss.length} 槽）`
    : "无丢包";

  renderGrid("#replay-grid", schedule.occupied_slots, loss);

  $("#replay-groups").innerHTML = replay.groups.map((g) => `
    <div class="replay-group" id="rg-${g.index}" style="border-color:${GROUP_COLORS[g.index]}">
      <h4>第 ${g.index + 1} 组 · 截止 ${g.deadline_ms}ms
        <span class="state-badge pending" id="rg-state-${g.index}">等待收齐…</span></h4>
      <div class="delivered-grid" id="rg-del-${g.index}"></div>
    </div>`).join("");
}

function currentVirtual() {
  if (!replay) return 0;
  if (speed === 0) return replay.max_ts;
  return Math.min(replay.max_ts,
    startVirt + (performance.now() - startWall) * speed);
}

function playReplay() {
  startWall = performance.now();
  startVirt = 0;
  if (speed === 0) { seekReplay(replay.max_ts); return; }
  const loop = () => {
    const now = currentVirtual();
    seekReplay(now);
    if (now < replay.max_ts) rafId = requestAnimationFrame(loop);
  };
  rafId = requestAnimationFrame(loop);
}

function seekReplay(nowMs) {
  while (evIndex < replay.timeline.length &&
         replay.timeline[evIndex].ts <= nowMs) {
    applyReplayEvent(replay.timeline[evIndex]);
    evIndex++;
  }
  paintReplayGrid(nowMs);
  $("#replay-clock").textContent = String(Math.round(nowMs));
}

function paintReplayGrid(nowMs) {
  document.querySelectorAll("#replay-grid .cell").forEach((cell) => {
    if (cell.classList.contains("ruler-cell")) return;
    const link = cell.parentElement.dataset.link;
    const slot = Number(cell.dataset.slot);
    const pkt = schedule.occupied_slots[link][slot];
    if (!pkt || cell.classList.contains("lost")) return;
    cell.classList.remove("inflight", "arrived");
    if (nowMs >= pkt.arrive_ms) cell.classList.add("arrived");
    else if (nowMs >= pkt.send_ms) cell.classList.add("inflight");
  });
}

function applyReplayEvent(ev) {
  if (ev.type === "complete") {
    doneGroups.add(ev.group);
    const g = replay.groups.find((x) => x.index === ev.group);
    const state = $("#rg-state-" + ev.group);
    state.className = "state-badge " + (g.on_time ? "ok" : "late");
    state.textContent = g.completed
      ? `${g.complete_ms}ms 收齐 · ${METHOD_TEXT[g.method]}`
      : "无法恢复";
    $("#rg-del-" + ev.group).innerHTML = g.delivered.map((d) => `
      <div class="deliv-card ${d.recovered ? "recovered" : ""}">
        <b>原包 ${d.index + 1}${d.recovered ? "（XOR 恢复）" : ""}</b>
        <span class="mono">${escapeHtml(d.payload_text || "")}</span>
        <span class="mono hex">${escapeHtml(d.payload_hex || "")}</span>
        <small>${d.recovered ? "恢复时刻" : "到达"} ${d.arrive_ms}ms</small>
      </div>`).join("");
  }
  logReplayRow(ev);
}

function logReplayRow(ev) {
  const log = $("#replay-log");
  const row = document.createElement("div");
  row.className = "log-row " + ev.type;
  let msg;
  if (ev.type === "arrive") {
    msg = `组${ev.group + 1} ${ROLE_TEXT[ev.role]}${ev.role === "data" ? " " + (ev.index + 1) : ""} ` +
      `经 ${ev.link} 槽 ${ev.slot} 到达`;
  } else if (ev.type === "recover") {
    msg = `组${ev.group + 1} 用 XOR 校验包恢复出原包 ${ev.index + 1}：${escapeHtml(ev.payload_hex)}`;
  } else {
    msg = `组${ev.group + 1} ${METHOD_TEXT[ev.method]}，${ev.on_time ? "未晚于" : "晚于"}截止时刻`;
  }
  row.innerHTML = `<span class="t">${ev.ts}ms</span><span>${msg}</span>`;
  log.appendChild(row);
  log.scrollTop = log.scrollHeight;
}
