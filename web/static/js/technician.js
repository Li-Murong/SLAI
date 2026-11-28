import { ticketFacts, uploadControls } from "./v2.js";
import { originalReport, icon, esc, activeStates, state, time, badge, fault, empty, timeline } from "./core.js";

const groups = [
  ["running", "当前执行"], ["queued", "待执行"], ["suspended", "已挂起"],
  ["waiting", "等待确认或协调"], ["history", "已完成"],
];
const filters = [
  ["active", "待处理"], ["waiting", "等待"], ["suspended", "挂起"], ["history", "已完成"], ["all", "全部"],
];
const stage = {DIAGNOSIS: "上门诊断", REPAIR: "正式维修"};

function taskGroups(person) {
  const tickets = new Map(state.data.tickets.filter(t => t.assignee === person.id).map(t => [t.id, t]));
  const result = {running: [], queued: [], suspended: [], waiting: [], history: []};
  const groupFor = {RUNNING: "running", QUEUED: "queued", SUSPENDED: "suspended", WAITING_CONFIRMATION: "waiting"};
  for (const job of person.queue) {
    const ticket = tickets.get(job.ticket_id);
    if (!ticket) continue;
    result[groupFor[job.status]].push(ticket);
    tickets.delete(ticket.id);
  }
  for (const ticket of tickets.values()) {
    result[activeStates.includes(ticket.status) ? "waiting" : "history"].push(ticket);
  }
  return result;
}

function taskCard(ticket, selected, group, index) {
  const job = ticket.queue;
  const timing = group === "running" ? `剩余约 ${job.remaining_minutes} 分钟`
    : group === "queued" ? `预计 ${time(job.estimated_start_at, true)} 开始`
    : group === "suspended" ? `剩余约 ${job.remaining_minutes} 分钟`
    : group === "history" ? time(ticket.completed_at || ticket.closed_at || ticket.created_at, true) : "";
  const priority = ticket.urgent || job?.priority > 0;
  return `<button class="task-item ${selected ? "selected" : ""}" data-work-ticket="${esc(ticket.id)}" aria-pressed="${selected}">
    <div class="task-item-top"><strong>${icon("pin")} ${esc(ticket.unit_id)} 房</strong>${badge(ticket.status)}</div>
    <h3>${esc(fault(ticket))}</h3>
    ${ticket.original_text || ticket.detail ? `<p>${esc(ticket.original_text || ticket.detail)}</p>` : ""}
    <div class="task-card-meta">
      <span>${[group === "queued" ? `第 ${index + 1} 位` : "", stage[job?.task_type], timing].filter(Boolean).join(" · ")}</span>
      ${priority || job?.overdue ? `<span class="task-attention">${[priority ? "紧急" : "", job?.overdue ? "已超时" : ""].filter(Boolean).join(" · ")}</span>` : ""}
    </div></button>`;
}

function technicianPage() {
  const person = state.data.technicians.find(t => t.id === state.technician);
  if (!person) return empty("暂无维修人员资料", "请联系管理员核对该账号绑定的维修人员。", "wrench");
  const byGroup = taskGroups(person);
  const counts = {
    active: byGroup.running.length + byGroup.queued.length,
    waiting: byGroup.waiting.length,
    suspended: byGroup.suspended.length,
    history: byGroup.history.length,
    all: state.data.tickets.filter(t => t.assignee === person.id).length,
  };
  const visible = groups.filter(([key]) => byGroup[key].length &&
    (state.workFilter === "all" || state.workFilter === key || state.workFilter === "active" && ["running", "queued"].includes(key)));
  const work = visible.flatMap(([key]) => byGroup[key]);
  const selected = work.find(t => t.id === state.workTicket) || work[0];
  return `<header class="page-heading technician-heading"><div><h1>维修工作台</h1><p>${esc(person.name)} · ${Object.keys(person.skills).map(skill => esc(state.data.devices[skill])).join("、")}</p></div></header>
    <section class="work-summary technician-summary" aria-label="个人任务概况">
      <div class="work-number"><strong>${byGroup.running.length}</strong><span>执行中</span></div>
      <div class="work-number"><strong>${person.pending_count}</strong><span>待执行</span></div>
      <div class="work-number"><strong>${person.remaining_work_minutes}<small> 分钟</small></strong><span>剩余工作量（估算）</span></div>
      <div class="work-number"><strong>${counts.active ? time(person.estimated_available_at, true) : "现在"}</strong><span>预计可用</span></div>
    </section>
    <div class="work-layout">
      <section class="panel task-list technician-tasks"><div class="panel-header"><h2>我的工单</h2><button class="icon-button" id="refresh" aria-label="刷新任务">${icon("refresh")}</button></div>
        <div class="tabs work-tabs" role="group" aria-label="按状态筛选">${filters.map(([key, name]) => `
          <button data-work-filter="${key}" class="${state.workFilter === key ? "selected" : ""}" aria-pressed="${state.workFilter === key}">${name} <span>${counts[key]}</span></button>`).join("")}</div>
        <div class="task-items">${work.length ? visible.map(([key, name]) => `<section class="task-group"><h3>${name}</h3>
          ${byGroup[key].map((ticket, index) => taskCard(ticket, selected?.id === ticket.id, key, index)).join("")}</section>`).join("")
          : empty("此筛选下暂无工单", counts.all ? "切换筛选可查看其他工单。" : "有新工单分配给你时，会显示在这里。", "check")}</div>
      </section>
      <section class="panel task-detail" id="work-detail">${selected ? workDetail(selected, byGroup) : empty("暂无工单详情", "选择一张工单查看任务和操作。", "wrench")}</section>
    </div>`;
}

function workActions(ticket, canStart) {
  const id = esc(ticket.id);
  const job = ticket.queue;
  const button = (action, label, {primary = false, v2 = false} = {}) =>
    `<button class="button ${primary ? "primary" : "secondary"}" data-${v2 ? "v2-" : ""}action="${action}" data-id="${id}">${label}</button>`;
  const actions = [];
  if (ticket.status === "PENDING_ACCEPTANCE") actions.push(button("accept", "接单", {primary: true}));
  if (ticket.status === "ACCEPTED" && canStart) {
    actions.push(button("start", job?.task_type === "DIAGNOSIS" ? "开始诊断" : "开始维修", {primary: true}));
  }
  const manual = ticket.manual_dispatch && ticket.human_control;
  if (manual && job?.task_type === "DIAGNOSIS" && ["ACCEPTED", "DIAGNOSING"].includes(ticket.status)) {
    actions.push(button("field_feedback", "提交现场反馈给管理员", {primary: true, v2: true}));
  }
  if (ticket.status === "DIAGNOSING") actions.push(button("diagnose", manual ? "提交维修方案给管理员" : "提交诊断与实际报价", {primary: true, v2: true}));
  if (ticket.status === "IN_PROGRESS") actions.push(button("resolve", manual ? "提交完工结果给管理员" : "完成维修", {primary: true}));
  if (ticket.status === "ON_HOLD") actions.push(button("resume", "恢复入队", {primary: true}));
  if (["IN_PROGRESS", "AWAITING_ACTUAL_CONFIRMATION"].includes(ticket.status)) {
    actions.push(button("diagnose", "更新方案与实际报价", {v2: true}));
  }
  if (job && job.status !== "WAITING_CONFIRMATION") actions.push(button("duration", "调整剩余工时", {v2: true}));
  if (["PENDING_ACCEPTANCE", "ACCEPTED", "DIAGNOSING", "IN_PROGRESS"].includes(ticket.status)) {
    actions.push(button("hold", "挂起工单"));
  }
  if (job && ["PENDING_ACCEPTANCE", "ACCEPTED", "DIAGNOSING", "IN_PROGRESS", "ON_HOLD", "AWAITING_ACTUAL_CONFIRMATION", "AWAITING_REVIEW"].includes(ticket.status)) {
    actions.push(button("return", "退回工单"));
  }
  return actions.length ? `<div class="work-actions">${actions.join("")}</div>` : "";
}

function workDetail(ticket, byGroup) {
  const job = ticket.queue;
  const canStart = !byGroup.running.length && byGroup.queued[0]?.id === ticket.id;
  const canEdit = ["ACCEPTED", "DIAGNOSING", "IN_PROGRESS"].includes(ticket.status);
  const note = state.notes[ticket.id] ?? ticket.repair_content ?? "";
  const taskStatus = ticket.status === "ACCEPTED" && job?.status === "QUEUED" && !canStart ? "轮到此单后可开始。"
    : job?.status === "WAITING_CONFIRMATION" ? "等待住户确认实际报价，确认后重新入队。"
    : job?.status === "SUSPENDED" ? `挂起原因 · ${ticket.hold_reason || "未记录"}` : "";
  return `<div class="panel-header"><div><h2>工单详情</h2><span class="mono subtle">${esc(ticket.id)}</span></div>${badge(ticket.status)}</div>
    <div class="detail-body">
      <div class="detail-title"><span class="device-icon">${icon("wrench")}</span><div><h2>${esc(fault(ticket))}</h2>
        <p>${esc(ticket.unit_id)} 房 · ${esc(ticket.region)}${ticket.asset_location ? ` · ${esc(ticket.asset_location)}` : ""}</p>
        ${ticket.device_id ? `<p>${esc(ticket.asset_model)} · ${esc(ticket.device_id)}</p>` : ""}</div></div>
      ${job ? `<section class="task-schedule"><div><strong>${stage[job.task_type]}</strong>${job.overdue ? '<span class="task-attention">已超时</span>' : ""}<span class="subtle">模拟估算</span></div>
        <dl><div><dt>${job.status === "RUNNING" ? "已开始" : "预计开始"}</dt><dd>${time(job.estimated_start_at, true)}</dd></div>
        <div><dt>预计完成</dt><dd>${time(job.estimated_finish_at, true)}</dd></div>
        <div><dt>剩余工时</dt><dd>${job.remaining_minutes} 分钟</dd></div></dl>
        ${taskStatus ? `<p>${esc(taskStatus)}</p>` : ""}</section>` : ""}
      ${workActions(ticket, canStart)}
      <div class="info-grid"><div><small>报修时间</small><strong>${time(ticket.created_at)}</strong></div>
        ${ticket.completed_at ? `<div><small>完成时间</small><strong>${time(ticket.completed_at)}</strong></div>` : ""}</div>
      ${originalReport(ticket)}
      <div class="record-heading"><h3>维修记录</h3></div>
      ${canEdit ? `<label class="sr-only" for="repair-note">维修内容</label><textarea id="repair-note" data-ticket="${esc(ticket.id)}" class="record-textarea" rows="4" maxlength="2000" placeholder="记录检查、维修内容与结果">${esc(note)}</textarea>
        <div class="note-save"><button class="text-button" data-action="note" data-id="${esc(ticket.id)}">保存进度记录 ${icon("check")}</button></div>`
        : `<div class="read-only-note">${esc(ticket.repair_content || (ticket.status === "PENDING_ACCEPTANCE" ? "接单后可记录维修内容。" : "暂无维修记录。"))}</div>`}
      ${ticketFacts(ticket)}${job ? uploadControls(ticket.id) : ""}
      <details class="detail-timeline"><summary>工单动态</summary>${timeline(ticket)}</details>
    </div>`;
}

export { technicianPage };
