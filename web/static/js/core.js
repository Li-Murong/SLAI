"use strict";

const $ = (selector, root = document) => root.querySelector(selector);
const icons = {
  wrench: '<path d="m14 6 4-4a6 6 0 0 1-8 8L4 16a3 3 0 0 0 4 4l6-6a6 6 0 0 0 8-8l-4 4-4-4Z"/>',
  home: '<path d="m3 10 9-7 9 7v10a1 1 0 0 1-1 1h-5v-7H9v7H4a1 1 0 0 1-1-1Z"/>',
  chat: '<path d="M21 11a9 9 0 0 1-9 9H4l-3 2 2-6a9 9 0 1 1 18-5Z"/><path d="M8 10h8M8 14h5"/>',
  grid: '<rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/>',
  arrow: '<path d="M5 12h14m-5-5 5 5-5 5"/>',
  clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
  check: '<path d="m5 12 4 4L19 6"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  pin: '<path d="M20 10c0 6-8 12-8 12S4 16 4 10a8 8 0 0 1 16 0Z"/><circle cx="12" cy="10" r="2"/>',
  send: '<path d="m22 2-7 20-4-9L2 9 22 2ZM11 13 22 2"/>',
  search: '<circle cx="10" cy="10" r="6"/><path d="m15 15 6 6"/>',
  download: '<path d="M12 3v12m-4-4 4 4 4-4M4 16v5h16v-5"/>',
  refresh: '<path d="M20 7a9 9 0 1 0 1 9M20 2v6h-6"/>',
  file: '<path d="M14 2H5v20h14V7l-5-5ZM14 2v6h5M8 12h8M8 16h6"/>',
  spark: '<path d="m12 3 2.5 6.5L21 12l-6.5 2.5L12 21l-2.5-6.5L3 12l6.5-2.5L12 3Z"/>',
  close: '<path d="m6 6 12 12M6 18 18 6"/>',
};
const icon = (name, cls = "") => `<svg class="icon ${cls}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${icons[name] || icons.file}</svg>`;
const esc = value => String(value ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const activeStates = ["AWAITING_ADMIN_CONFIRMATION","RETURN_REVIEWING","COLLECTING","SELF_SERVICE","AWAITING_ESTIMATE_CONFIRMATION","AWAITING_ACTUAL_CONFIRMATION","DIAGNOSING","INCIDENT_PENDING","AWAITING_REVIEW", "UNASSIGNED", "PENDING_ACCEPTANCE", "ACCEPTED", "IN_PROGRESS", "ON_HOLD"];
const roles = {resident: ["住户报修", "chat", "RESIDENT SPACE"], technician: ["维修工作台", "wrench", "TECHNICIAN SPACE"], admin: ["运营管理", "grid", "OPERATIONS SPACE"]};
const state = {
  data: null, user: null, csrf: "", role: "resident",
  unit: "", technician: "", selectedTicket: "", workTicket: "", workFilter: "active",
  search: "", status: "all", period: "all", adminTab: "tickets", draft: "", notes: {},
  conversation: null, sending: false, refreshing: false, offline: false,
};
let toastTimer;
const portal = location.pathname.split("/")[1];
const loginURL = `/${portal}/login`;

function toast(message) {
  $("#toast").textContent = message; $("#toast").classList.add("visible");
  clearTimeout(toastTimer); toastTimer = setTimeout(() => $("#toast").classList.remove("visible"), 4500);
}

async function api(path, data) {
  const response = await fetch(`/${portal}${path}`, data ? {method: "POST", headers: {"Content-Type": "application/json", "X-CSRF-Token": state.csrf}, body: JSON.stringify(data)} : {});
  const result = await response.json();
  if (response.status === 401) { location.replace(loginURL); throw new Error("登录已失效，请重新登录"); }
  if (!response.ok) throw new Error(result.error || "操作失败，请重试");
  return result;
}

function dateValue(value) { return value ? new Date(value.includes("T") ? value : `${value.replace(" ", "T")}Z`) : null; }

function time(value, compact = false) {
  const date = dateValue(value);
  return date && !Number.isNaN(+date) ? date.toLocaleString("zh-CN", {timeZone:"Asia/Shanghai",month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", ...(compact ? {} : {year: "numeric"})}) : "—";
}

function displayStatus(status) { return status === "CANCELLED" ? "RESOLVED" : status; }

function badge(status) {
  const display = displayStatus(status);
  return `<span class="badge ${esc(display.toLowerCase())}"><i></i>${esc(state.data.statuses[display] || display)}</span>`;
}

function fault(ticket) { return `${state.data.devices[ticket.device] || ticket.device} · ${state.data.symptoms[ticket.symptom] || ticket.symptom}`; }

function empty(title, text, name = "file") { return `<div class="empty"><div class="empty-icon">${icon(name)}</div><strong>${title}</strong><p>${text}</p></div>`; }

function ticketsForUnit() { return state.data.tickets.filter(t => t.unit_id === state.unit); }

function getSelected() { const list = ticketsForUnit(); return list.find(t => t.id === state.selectedTicket) || list.find(t => activeStates.includes(t.status)) || list[0]; }

function originalReport(record) {
  const label = record.original_text ? "住户原话" : "历史报修记录";
  return `<div class="description"><h3>${label}</h3><p class="report-quote">${esc(record.original_text || record.detail || "暂无原始描述")}</p></div>`;
}

function eventLabel(event) {
  if (event.kind === "technician_feedback") return "维修人员提交现场反馈";
  if (event.detail.action === "submit_feedback") return "等待管理员复核结果";
  if (event.kind === "additional_report") return "住户补充了报修描述";
  if (event.kind === "return_review") return "退单转人工复核";
  if (event.kind === "photo_review_started") return "收到图片，已暂停原报价确认";
  if (event.kind === "quote_review_completed") return "补充证据已复核，原报价可继续确认";
  if (event.kind === "reassessed") return "智能体重新识别为 " + fault(event.detail);
  if (event.detail.action === "return" && event.detail.return_reason) return "维修工退回 · " + (state.data.return_reasons[event.detail.return_reason] || event.detail.return_reason);
  if (event.kind === "ESCALATED") return "已提交管理员复核";
  if (event.kind === "create_ticket") return "报修已登记";
  if (event.kind === "assign_ticket") return event.detail.new === "UNASSIGNED" ? "等待人工协调" : "已分配维修人员";
  return ({hold:"工单已挂起", resume:"已恢复处理", review_dispatch:"管理员已派单", review_close:"管理员已关单", accept:"维修工已接单", start:"开始维修", resolve:"维修完成", reject:"维修工退单", return:"维修工退回重派", cancel:"住户结束报修", note:"更新维修记录"})[event.detail.action] || event.kind;
}

function timeline(ticket) {
  const events = state.data.events.filter(e => e.ticket_id === ticket.id);
  return `<ol class="timeline">${events.map(e => {
    const reason = (e.detail.reason || "").replace(/，模拟 ETA (\d+) 分钟，当前负载.*$/, " · 派单时预计 $1 分钟到场");
    return `<li><i></i><div><strong>${esc(eventLabel(e))}</strong><time>${time(e.created_at, true)}</time>${reason ? `<p>${esc(reason)}</p>` : ""}${e.detail.note ? `<p>${esc(e.detail.note)}</p>` : ""}${e.detail.completed_at ? `<p>完成时间：${time(e.detail.completed_at)}</p>` : ""}</div></li>`;
  }).join("")}</ol>`;
}

function pageHeading(eyebrow, title, description, controls = "") {
  return `<div class="page-heading"><div><div class="eyebrow"><span></span>${eyebrow}</div><h1>${title}</h1><p>${description}</p></div><div class="heading-controls">${controls}</div></div>`;
}

export { originalReport, $, icon, esc, activeStates, roles, state, portal, loginURL, toast, api, dateValue, time, displayStatus, badge, fault, empty, ticketsForUnit, getSelected, eventLabel, timeline, pageHeading };
