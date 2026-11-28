import { assetWarranty, photoURL, quoteCards, ticketFacts, uploadControls } from "./v2.js";
import { $, icon, esc, activeStates, state, time, badge, fault, empty, ticketsForUnit, getSelected, timeline, pageHeading } from "./core.js";

function devicePicker(type) {
  const devices = state.data.room_devices.filter(d => d.device_type_id === type);
  if (devices.length===1) return "";
  if (!devices.length) return "";
  return `<label>报修设备 <select id="report-device"><option value="">请选择设备</option>${devices.map(d => `<option value="${esc(d.device_id)}">${esc(d.location)} · ${esc(d.model_name)}（${esc(d.device_id)}）</option>`).join("")}<option value="未登记" data-unlisted>设备未在清单中</option></select></label>`;
}

function confirmationStrip(conversation) {
  if (!conversation) return "";
  const ticket = state.data.tickets.find(t => t.id === conversation.session.ticket_id);
  const choosingAsset = conversation.state==="CLARIFYING" &&
    conversation.session.missing_information?.join()==="device_id";
  if (choosingAsset) return `<div class="confirmation-strip">${devicePicker(conversation.session.report.device)}
    <button class="button primary compact" data-message="查看预估报价" ${state.sending ? "disabled" : ""}>查看预估报价</button></div>`;
  if (ticket?.quotes.some(q => q.status==="EVIDENCE_REVIEW")) return "";
  if (conversation.state!=="PROPOSING" || !ticket || ticket.human_control) return "";
  const buttons = [];
  if (ticket.status==="SELF_SERVICE" && !ticket.quotes.some(q => q.quote_type==="ESTIMATED" && q.status==="PENDING_CONFIRMATION")) {
    buttons.push(["查看预估报价","primary"]);
  }
  if (ticket.self_service_rule && ["SELF_SERVICE","COLLECTING","AWAITING_ESTIMATE_CONFIRMATION"].includes(ticket.status)) {
    buttons.push(["已恢复","secondary"]);
  }
  if (!buttons.length) return "";
  return `<div class="confirmation-strip">${buttons.map(([label, style]) =>
    `<button class="button ${style} compact" data-message="${label}" ${state.sending ? "disabled" : ""}>${label}</button>`).join("")}</div>`;
}

function residentQuote() {
  const ticket = state.data.tickets.find(item => item.id === state.conversation?.session.ticket_id);
  if (!ticket?.human_control && ticket?.quotes.some(q => q.status==="EVIDENCE_REVIEW")) {
    return '<p class="v2-section">正在复核补充证据，预估报价已暂停确认。</p>';
  }
  return ticket ? quoteCards(ticket, {pendingOnly: true}) : "";
}

function residentPage() {
  const conversation = state.conversation;
  const inquiry = conversation?.state === "CLARIFYING" ? conversation.session : null;
  return `${pageHeading("A LITTLE HELP, A BETTER HOME", "让维修，少一点等待。", "说说遇到的问题，剩下的交给我们。", `<span class="select-control">${icon("pin")} ${esc(state.data.units[0]?.region || "")} · ${esc(state.unit)} 房</span>`) }
    <section class="welcome-banner"><div class="banner-icon">${icon("home")}</div><div><strong>家的小问题，我们一起解决。</strong><p>描述故障 → 核对费用归属和报价 → 同意后派单</p></div><span class="banner-tag">${icon("spark")} 智慧服务，温暖到家</span></section>
    <div class="resident-layout"><section class="panel chat-panel"><div class="panel-header"><div class="assistant-identity"><span class="assistant-avatar">${icon("spark")}</span><div><h2>小寓 · 报修助手</h2><p><i class="tiny-dot"></i>${state.data.provider === "demo" ? "离线演示模式 · 规则识别" : `${esc(state.data.provider)} 智能体已就绪`}</p></div></div><button class="text-button" id="new-chat" ${state.sending ? "disabled" : ""}>${icon("plus")} 新建报修</button></div>
    <div class="chat-body"><div class="chat-date">本次报修 · ${esc(state.unit)} 房</div><div class="messages" aria-live="polite" aria-relevant="additions"><div class="message assistant"><span class="message-avatar">${icon("spark")}</span><div><div class="bubble">你好，我是小寓，你的专属报修助手。<br>家里有什么需要帮忙的吗？告诉我<strong>故障设备和具体表现</strong>，我来协助你安排维修。</div><span class="message-meta">小寓 · 随时为你服务</span></div></div>${(conversation?.messages || []).map(m => `<div class="message ${m.role}">${m.role === "assistant" ? `<span class="message-avatar">${icon("spark")}</span>` : ""}<div><div class="bubble">${esc(m.content)}${m.attachment_id ? `<img class="chat-photo" src="${photoURL(m.ticket_id,m.attachment_id)}" alt="故障图片预览">` : ""}</div><span class="message-meta">${m.role === "assistant" ? "小寓" : "我"}</span></div></div>`).join("")}${state.sending ? '<div class="typing">小寓正在处理<span>···</span></div>' : ""}</div>
    ${!conversation ? `<div class="quick-start"><span>试着从这里开始</span><div>${[["空调不制冷", "空调不制冷，没有异响和焦味"], ["下水道堵塞", "下水道堵塞了"], ["水龙头漏水", "水龙头一直漏水"]].map(([name, text]) => `<button class="quick-chip" data-message="${esc(text)}">${name}${icon("arrow")}</button>`).join("")}</div></div>` : ""}</div>
    ${inquiry?.inquiry_count ? `<p class="inquiry-progress" role="status">排查问询 ${Number(inquiry.inquiry_count)} / ${Math.min(5, Number(inquiry.max_inquiry_rounds))}</p>` : ""}
    <div class="resident-quote">${residentQuote()}</div>
    ${confirmationStrip(conversation)}
    <form id="chat-form" class="composer"><label class="sr-only" for="message">报修描述</label><textarea id="message" rows="2" maxlength="2000" placeholder="例如：空调从昨晚开始不制冷了…" ${state.sending ? "disabled" : ""}>${esc(state.draft)}</textarea><div class="composer-bottom"><span>Enter 发送 · Shift + Enter 换行</span><button class="send-button" aria-label="发送报修描述" ${state.sending ? "disabled" : ""}>${icon("send")}</button></div></form>
    ${uploadControls(conversation?.session.ticket_id)}<div class="chat-footnote">${icon("file")} 报修信息仅用于本地演示工单处理</div></section>
    ${residentAside()}</div>`;
}

function assetRow(asset) {
  const faults = state.data.faults_by_device_type[asset.device_type_id] || [];
  return `<li><strong>${esc(asset.location)} · ${esc(asset.model_name)}</strong><small>${esc(asset.display_name)} · ${esc(asset.device_id)} · ${assetWarranty(asset)}</small>
    ${faults.length ? `<details><summary>查看故障类型</summary>${faults.map(f => esc(f.name)).join("、")}</details>` : ""}</li>`;
}

function residentAside() {
  const list = ticketsForUnit(), current = getSelected();
  return `<aside class="resident-aside"><section class="panel status-panel"><div class="panel-header"><h2>我的报修</h2><span class="count">${list.length}</span></div>${list.length > 1 ? `<div class="ticket-picker"><label for="ticket-select">查看工单</label><select id="ticket-select">${list.map(t => `<option value="${esc(t.id)}" ${t.id === current?.id ? "selected" : ""}>${esc(fault(t))} · ${esc(t.id.slice(-6))}</option>`).join("")}</select></div>` : ""}${current ? residentTicket(current) : empty("还没有报修工单", "告诉小寓遇到的问题，受理后即可在这里查看进度。", "wrench")}</section>
    ${state.data.reviews.length ? `<section class="panel"><div class="panel-header"><h2>人工处理</h2></div>${state.data.reviews.map(r => `<article class="review-item"><strong>${r.urgent ? "紧急 · " : ""}${esc(({PENDING:"待管理员处理", DISPATCHED:"已派单", CLOSED:"已关单",RELEASED:"已交回自动流程"})[r.status])}</strong><p>${esc(r.detail)}</p><small>${esc(r.decision_note || r.reason)} ${esc(r.ticket_id || "")}</small></article>`).join("")}</section>` : ""}
    <section class="panel"><div class="panel-header"><h2>本房设备</h2><span class="count">${state.data.room_devices.length}</span></div><ul class="asset-list">${state.data.room_devices.map(assetRow).join("") || "<li>本房尚未登记设备</li>"}</ul></section>
    <section class="care-card"><span>${icon("spark")}</span><div><h3>一点温馨提醒</h3><p>如遇燃气异味、冒烟或触电风险，请远离危险区域，在安全地点联系物业或当地应急服务。</p></div></section></aside>`;
}

function residentTicket(ticket) {
  const isActive = activeStates.includes(ticket.status);
  return `<div class="ticket-status-summary">${badge(ticket.status)}<h3>${esc(fault(ticket))}</h3><p class="mono">${esc(ticket.id)}</p>${ticket.device_id ? `<p>${esc(ticket.asset_location)} · ${esc(ticket.asset_model)} · ${esc(ticket.device_id)}</p>` : ""}<div class="ticket-location">${icon("pin")}${esc(ticket.region)} · ${esc(ticket.unit_id)} 房<span>${time(ticket.created_at, true)}</span></div></div>
    ${ticket.technician_name ? `<div class="assigned-person"><span class="avatar">${esc(ticket.technician_name.slice(-1))}</span><div><small>负责本单的维修人员</small><strong>${esc(ticket.technician_name)}</strong></div>${isActive ? `<span class="person-check">${icon("check")}</span>` : ""}</div>` : `<div class="unassigned-note">${isActive ? (({
      AWAITING_REVIEW:"工单已转交管理员核实。",
      RETURN_REVIEWING:"维修工已退回，正在重新评估。",
      AWAITING_ESTIMATE_CONFIRMATION:"请核对费用归属和预估报价，同意后安排上门诊断。",
      AWAITING_ACTUAL_CONFIRMATION:"请核对费用归属和实际报价，同意后安排维修。"
    })[ticket.status] || "正在协调可用的维修人员，派单后会更新。") : "本单未分配维修人员。"}</div>`}
    ${ticket.return_count && ["PENDING_ACCEPTANCE","ACCEPTED"].includes(ticket.status) ? '<div class="unassigned-note">已重新派单。</div>' : ""}
    ${isActive && ticket.queue?.status === "QUEUED" ? `<div class="eta"><span>${icon("clock")} 预计维修服务等待</span><strong>${ticket.wait_minutes}<small>分钟</small></strong><p>模拟估算，具体时间随队列变化</p></div>` : ""}
    ${ticket.status === "ON_HOLD" ? `<div class="unassigned-note">挂起原因：${esc(ticket.hold_reason)}</div>` : ""}<div class="progress-block"><h3>服务进度</h3>${timeline(ticket)}</div>${ticket.repair_content ? `<div class="repair-result"><h3>维修记录</h3><p>${esc(ticket.repair_content)}</p>${ticket.completed_at ? `<small>完成于 ${time(ticket.completed_at)}</small>` : ""}</div>` : ""}
    ${ticketFacts(ticket, {omitPendingQuote: state.role === "resident" && ticket.id === state.conversation?.session.ticket_id})}${isActive && ticket.status !== "AWAITING_ADMIN_CONFIRMATION" && state.role === "resident" ? `<div class="card-bottom"><button class="button secondary full" data-cancel="${esc(ticket.id)}">结束本次报修</button><p>问题已自行解决或不再需要维修时使用</p></div>` : ""}`;
}

export { residentPage, residentAside, residentQuote, residentTicket };
