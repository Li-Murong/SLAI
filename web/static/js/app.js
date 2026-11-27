import { originalReport, $, icon, esc, roles, state, loginURL, toast, api, fault } from "./core.js";

import { residentPage, residentAside, residentTicket } from "./resident.js";
import { technicianPage } from "./technician.js";
import { adminPage, ticketTable, exportCSV } from "./admin.js";

let fetchSequence = 0;

function shell() {
  const [label] = roles[state.role];
  $("#app").innerHTML = `<aside class="sidebar">
    <a class="brand" href="${esc(state.user.home)}"><span class="brand-symbol">${icon("wrench")}</span><span>SLAI<span class="brand-dot">.</span><small>智慧公寓服务</small></span></a>
    <div class="property"><span class="property-icon">${icon("home")}</span><div><strong>寓见 · 长租公寓</strong><small>本地演示社区</small></div><span class="tiny-dot"></span></div>
    <div class="nav-label">工作空间 / WORKSPACE</div>
    <nav aria-label="工作空间">${Object.entries(roles).filter(([key]) => key === state.user.role).map(([key, [name, glyph]]) => `<a href="${esc(state.user.home)}" class="nav-item ${key === state.role ? "current" : ""}" ${key === state.role ? 'aria-current="page"' : ""}>${icon(glyph)}<span>${name}</span>${key === state.role ? '<span class="nav-dot"></span>' : ""}</a>`).join("")}</nav>
    <div class="sidebar-note"><span class="note-spark">${icon("spark")}</span><strong>让每一处生活<br>都被好好照顾。</strong><p>从一句报修，到安心如常。</p><span>SERVICE WITH CARE ${icon("arrow")}</span></div>
    <div class="sidebar-bottom"><span class="tiny-dot"></span> ${esc(state.user.name)} · 已登录<small>SLAI MAINTENANCE · v1.0</small></div>
  </aside><div class="workspace"><header class="topbar"><div class="breadcrumb">智慧维修 <span>/</span> <strong>${label}</strong></div><div class="top-actions"><span class="connection ${state.offline ? "disconnected" : ""}"><i></i>${state.offline ? "连接中断" : "服务已连接"}</span><button class="text-button" id="logout">退出登录</button><span class="top-divider"></span><span class="avatar small">${state.role === "resident" ? "住" : state.role === "technician" ? "修" : "管"}</span></div></header>
    <main id="main" tabindex="-1">${state.role === "resident" ? residentPage() : state.role === "technician" ? technicianPage() : adminPage()}</main>
    <footer>用心响应每一份生活所需。<span>演示数据 · ETA 为派单时估计值</span></footer></div>`;
  bind();
  const messages = $(".messages"); if (messages) messages.scrollTop = messages.scrollHeight;
}

async function refresh(render = true) {
  const sequence = ++fetchSequence;
  try {
    const data = await api("/api/snapshot");
    if (sequence !== fetchSequence) return;
    const changed = JSON.stringify(data) !== JSON.stringify(state.data) || state.offline;
    if (state.user && data.user.id !== state.user.id) { location.reload(); return; }
    state.data = data; state.offline = false;
    if (render && changed && !$("#action-dialog").open) {
      if (state.role === "resident" && document.activeElement?.id === "message") {
        $(".resident-aside").outerHTML = residentAside();
        bindResidentTickets();
      } else if (!["TEXTAREA", "INPUT", "SELECT"].includes(document.activeElement?.tagName)) shell();
    }
  } catch (error) {
    state.offline = true;
    if (!state.data) $("#app").innerHTML = `<div class="boot error">无法连接工作台。<br><button class="button primary" id="reconnect">重新连接</button></div>`;
    else { const connection = $(".connection"); if (connection) {connection.classList.add("disconnected"); connection.innerHTML = "<i></i>连接中断";} }
    throw error;
  }
}

async function loadConversation() {
  state.conversation = null;
  const id = sessionStorage.getItem(`slai-chat-${state.user.id}`);
  if (id) {
    try { state.conversation = await api(`/api/conversation?id=${encodeURIComponent(id)}`); }
    catch { sessionStorage.removeItem(`slai-chat-${state.user.id}`); }
  }
}

async function sendMessage(text) {
  if (state.sending || !text.trim()) return;
  const devicePicker = $("#report-device");
  const deviceId = devicePicker?.selectedOptions[0]?.hasAttribute("data-unlisted") ? "" : devicePicker?.value || undefined;
  if (devicePicker && ["确认派单", "帮我安排维修", "帮我派单", "/dispatch", "已恢复", "确认已恢复", "/resolved"].includes(text.trim())) {
    if (!devicePicker.value) { toast("请选择报修设备，或选择设备未在清单中"); devicePicker.focus(); return; }
  }
  state.sending = true; state.draft = text; shell();
  try {
    state.conversation = await api("/api/chat", {message: text, device_id: deviceId, unit_id: state.unit, conversation_id: state.conversation?.conversation_id});
    sessionStorage.setItem(`slai-chat-${state.user.id}`, state.conversation.conversation_id);
    state.draft = "";
    await refresh(false);
  } catch (error) { toast(error.message); }
  finally { state.sending = false; shell(); $("#message")?.focus(); }
}

function newChat() {
  if (state.sending) return;
  sessionStorage.removeItem(`slai-chat-${state.user.id}`); state.conversation = null; state.draft = ""; shell(); $("#message")?.focus();
}

function openDialog(html) {
  const dialog = $("#action-dialog"); dialog.innerHTML = `<div class="dialog-content">${html}</div>`;
  dialog.setAttribute("aria-label", $("h2", dialog)?.textContent || "工单操作");
  $("[data-close]", dialog)?.addEventListener("click", () => dialog.close());
  dialog.showModal();
}

async function perform(data, button) {
  if (button) button.disabled = true;
  try {
    const result = await api("/api/action", data);
    $("#action-dialog").close();
    if (data.action === "note" || data.action === "resolve") delete state.notes[data.ticket_id];
    await refresh(false); shell();
    toast(({hold:"已挂起工单", resume:"已恢复处理", review_close:"已关单", review_dispatch:"已派单", accept:"已接单，请及时安排上门", start:"已开始维修", resolve:"维修已完成，记录已保存", return:result.status === "AWAITING_REVIEW" ? "工单已退回，已转交管理员" : "已根据退单反馈重新派单", cancel:"本次报修已结束", note:"维修记录已保存"})[data.action]);
  } catch (error) { toast(error.message); if (button) button.disabled = false; }
}

function reviewDialog(id) {
  const review = state.data.reviews.find(r => r.id === id);
  const returns = state.data.events.filter(e => review.ticket_id && e.ticket_id === review.ticket_id && ["return", "reject"].includes(e.detail.action));
  const history = returns.map(e => `<li>${esc(state.data.return_reasons[e.detail.return_reason] || "历史退单")}${e.detail.note ? " · " + esc(e.detail.note) : ""}</li>`).join("");
  openDialog(`<h2>处理人工复核</h2>${originalReport(review)}${history ? `<h3>维修工退回记录</h3><ol>${history}</ol>` : ""}<form id="review-form">
    <label for="review-unit">房间</label><select id="review-unit" ${review.unit_id ? "disabled" : ""}><option value="">请选择</option>${state.data.units.map(u => `<option value="${esc(u.id)}" ${u.id === review.unit_id ? "selected" : ""}>${esc(u.id)}</option>`).join("")}</select>
    <label for="review-device">派单专业</label><select id="review-device"><option value="">请选择</option>${Object.entries(state.data.devices).map(([id,name]) => `<option value="${esc(id)}" ${id === review.device ? "selected" : ""}>${esc(name)}</option>`).join("")}</select>
    <label for="review-assignee">维修工</label><select id="review-assignee"></select>
    <label><input id="review-urgent" type="checkbox" ${review.urgent ? "checked disabled" : ""}> 紧急派单（满负荷时可挂起一张普通工单）</label>
    <label for="review-note">处理说明</label><textarea id="review-note" required maxlength="2000"></textarea>
    <div class="dialog-actions"><button type="button" class="button secondary" data-close>返回</button><button class="button secondary" value="review_close">关单</button><button class="button primary" value="review_dispatch">派单</button></div></form>`);
  function listWorkers() {
    const unit = state.data.units.find(u => u.id === $("#review-unit").value);
    const people = state.data.technicians.filter(t => t.available && t.region === unit?.region && t.skill === $("#review-device").value);
    $("#review-assignee").innerHTML = `<option value="">按专业匹配</option>${people.map(t => `<option value="${esc(t.id)}">${esc(t.name)}</option>`).join("")}`;
  }
  $("#review-unit").onchange = listWorkers;
  $("#review-device").onchange = listWorkers;
  listWorkers();
  $("#review-form").onsubmit = event => {
    event.preventDefault();
    const action = event.submitter?.value;
    if (!action) return;
    perform({action, review_id:id, device:$("#review-device").value, unit_id:$("#review-unit").value,
             assignee:$("#review-assignee").value, urgent:$("#review-urgent").checked, note:$("#review-note").value}, event.submitter);
  };
}

function actionDialog(action, ticketId) {
  const ticket = state.data.tickets.find(t => t.id === ticketId);
  if (action === "hold") {
    openDialog(`<h2>挂起工单</h2><form id="hold-form"><label for="hold-note">挂起原因</label><textarea id="hold-note" required maxlength="2000" placeholder="例如：等住户确认上门时间"></textarea><div class="dialog-actions"><button type="button" data-close class="button secondary">返回</button><button class="button primary">确认挂起</button></div></form>`);
    $("#hold-form").onsubmit = event => {
      event.preventDefault();
      perform({action, ticket_id:ticketId, note:$("#hold-note").value}, event.submitter);
    };
    return;
  }
  if (action === "resolve") {
    const note = state.notes[ticketId] ?? ticket.repair_content ?? "";
    if (!note.trim()) { toast("请先填写维修内容和处理结果"); $("#repair-note")?.focus(); return; }
  }
  const title = {cancel:"结束本次报修", return:"退回维修工单", resolve:"确认完成维修"}[action];
  const now = new Date(), local = new Date(+now - now.getTimezoneOffset() * 60000).toISOString().slice(0, 19);
  openDialog(`<div class="dialog-heading"><h2>${title}</h2><button class="icon-button" data-close aria-label="关闭弹窗">${icon("close")}</button></div><p class="dialog-description">${action === "cancel" ? "结束后将停止本次维修安排。如再次需要服务，可以新建报修。" : action === "return" ? (ticket.return_count ? "本次是第二次退回，将直接转交管理员。" : "智能体会结合住户原话与本次反馈，重新判断故障和派单专业。") : "确认维修已完成，保存维修内容和实际完成时间。"}</p><form id="action-form">${action === "return" ? `<label for="return-reason">退回原因（必选）</label><select id="return-reason" required><option value="">请选择原因</option>${Object.entries(state.data.return_reasons).map(([code, name]) => `<option value="${esc(code)}">${esc(name)}</option>`).join("")}</select>` : ""}${action === "resolve" ? `<div class="dialog-note">${esc(state.notes[ticketId] ?? ticket.repair_content)}</div><label for="completed-at">实际完成时间</label><input id="completed-at" type="datetime-local" step="1" required value="${local}" max="${local}">` : `<label for="action-note">${action === "return" ? "现场补充（选填）" : "结束原因（选填）"}</label><textarea id="action-note" rows="4" maxlength="2000" placeholder="${action === "return" ? "例如：需要其他专业人员处理，当前无法完成维修" : "例如：问题已自行解决"}"></textarea>`}<div class="dialog-actions"><button type="button" class="button secondary" id="dialog-back">暂不操作</button><button class="button ${action === "resolve" ? "primary" : "danger"}">${title}</button></div></form>`);
  $("#dialog-back").onclick = () => $("#action-dialog").close();
  $("#action-form").onsubmit = event => {
    event.preventDefault();
    const data = {ticket_id: ticketId, action, 
      note: action === "resolve" ? (state.notes[ticketId] ?? ticket.repair_content ?? "") : $("#action-note").value};
    if (action === "return") data.return_reason = $("#return-reason").value;
    if (action === "resolve") data.completed_at = new Date($("#completed-at").value).toISOString();
    perform(data, $("#action-form button[type=submit]") || $("#action-form .dialog-actions button:last-child"));
  };
}

function bindResidentTickets() {
  $("#ticket-select")?.addEventListener("change", event => {state.selectedTicket = event.target.value; shell();});
  document.querySelectorAll("[data-cancel]").forEach(button => button.onclick = () => actionDialog("cancel", button.dataset.cancel));
}

function bind() {
  $("#logout")?.addEventListener("click", async () => {
    try { await api("/api/logout", {}); sessionStorage.removeItem(`slai-chat-${state.user.id}`); location.replace(loginURL); }
    catch (error) { toast(error.message); }
  });
  bindResidentTickets();
  $("#new-chat")?.addEventListener("click", newChat); $("#restart-chat")?.addEventListener("click", newChat);
  $("#message")?.addEventListener("input", event => state.draft = event.target.value);
  $("#message")?.addEventListener("keydown", event => {if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {event.preventDefault(); sendMessage(state.draft);}});
  $("#chat-form")?.addEventListener("submit", event => {event.preventDefault(); sendMessage(state.draft);});
  document.querySelectorAll("[data-message]").forEach(button => button.onclick = () => sendMessage(button.dataset.message));
  document.querySelectorAll("[data-work-filter]").forEach(button => button.onclick = () => {state.workFilter = button.dataset.workFilter; shell();});
  document.querySelectorAll("[data-work-ticket]").forEach(button => button.onclick = () => {state.workTicket = button.dataset.workTicket; shell();});
  $("#repair-note")?.addEventListener("input", event => state.notes[event.target.dataset.ticket] = event.target.value);
  document.querySelectorAll("[data-review]").forEach(button => button.onclick = () => reviewDialog(button.dataset.review));
  document.querySelectorAll("[data-action]").forEach(button => button.onclick = () => {
    const {action, id} = button.dataset;
    if (["return", "resolve", "hold"].includes(action)) actionDialog(action, id);
    else perform({ticket_id: id, action, technician_id: state.technician, note: state.notes[id] ?? state.data.tickets.find(t => t.id === id)?.repair_content ?? ""}, button);
  });
  $("#refresh")?.addEventListener("click", async event => {event.currentTarget.disabled = true; try {await refresh(false); shell(); toast("数据已更新");} catch (error) {toast(error.message); shell();}});
  document.querySelectorAll("[data-admin-tab]").forEach(button => button.onclick = () => {state.adminTab = button.dataset.adminTab; shell();});
  $("#admin-search")?.addEventListener("input", event => {state.search = event.target.value; $("#table-area").innerHTML = ticketTable(); bindDetails();});
  $("#status-filter")?.addEventListener("change", event => {state.status = event.target.value; shell();});
  $("#period-filter")?.addEventListener("change", event => {state.period = event.target.value; shell();});
  $("#export")?.addEventListener("click", exportCSV);
  bindDetails();
}

function bindDetails() {
  document.querySelectorAll("[data-detail]").forEach(button => button.onclick = () => {
    const ticket = state.data.tickets.find(t => t.id === button.dataset.detail);
    openDialog(`<div class="dialog-heading"><div><h2>${esc(fault(ticket))}</h2><p class="mono subtle">${esc(ticket.id)}</p></div><button class="icon-button" data-close aria-label="关闭工单详情">${icon("close")}</button></div><div class="admin-ticket-detail">${residentTicket(ticket).replace(/<div class="card-bottom">[\s\S]*?<\/div>$/, "")}</div>`);
  });
}

(async () => {
  try {
    const session = await api("/api/session");
    state.user = session.user; state.csrf = session.csrf; state.role = session.user.role;
    state.unit = session.user.unit_id || ""; state.technician = session.user.technician_id || "";
    await refresh(false);
    if (state.role === "resident") await loadConversation();
    shell();
  } catch { $("#reconnect")?.addEventListener("click", () => location.reload()); return; }
  setInterval(() => {if (!state.sending && !document.hidden) refresh().catch(() => {});}, 10000);
})();
