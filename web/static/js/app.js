import { bindV2, photoURL, uploadPhoto } from "./v2.js";
import { originalReport, $, icon, esc, roles, state, loginURL, toast, api, fault, time } from "./core.js";

import { residentPage, residentAside, residentQuote, residentTicket } from "./resident.js";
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
    <div class="sidebar-bottom"><span class="tiny-dot"></span> ${esc(state.user.name)} · 已登录<small>SLAI MAINTENANCE · v2.0</small></div>
  </aside><div class="workspace"><header class="topbar"><div class="breadcrumb">智慧维修 <span>/</span> <strong>${label}</strong></div><div class="top-actions"><span class="connection ${state.offline ? "disconnected" : ""}"><i></i>${state.offline ? "连接中断" : "服务已连接"}</span><button class="text-button" id="logout">退出登录</button><span class="top-divider"></span><span class="avatar small">${state.role === "resident" ? "住" : state.role === "technician" ? "修" : "管"}</span></div></header>
    <main id="main" tabindex="-1">${state.role === "resident" ? residentPage() : state.role === "technician" ? technicianPage() : adminPage()}</main>
    <footer>用心响应每一份生活所需。<span>模拟数据 · 时间为动态估算</span></footer></div>`;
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
        $(".resident-quote").innerHTML = residentQuote();
        bindResidentTickets();
        bindV2(openDialog,perform,refresh,shell);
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
  const id = localStorage.getItem(`slai-chat-${state.user.id}`);
  if (id !== "new") {
    try { state.conversation = await api(`/api/conversation?id=${encodeURIComponent(id || "")}`); }
    catch { localStorage.removeItem(`slai-chat-${state.user.id}`); }
  }
}

async function sendMessage(text) {
  if (state.sending || !text.trim()) return;
  const devicePicker = $("#report-device");
  const needsAsset = devicePicker && ["查看预估报价", "看预估报价", "确认派单", "帮我安排维修",
    "帮我派单", "/dispatch", "已恢复", "确认已恢复", "/resolved"].includes(text.trim());
  let deviceId;
  if (needsAsset) {
    if (!devicePicker.value) { toast("请选择报修设备，或选择设备未在清单中"); devicePicker.focus(); return; }
    deviceId = devicePicker.selectedOptions[0]?.hasAttribute("data-unlisted") ? "" : devicePicker.value;
  }
  const retrySlot = `slai-retry-${state.user.id}`;
  const fingerprint = JSON.stringify([state.conversation?.conversation_id || null,text,deviceId || null]);
  const pending = JSON.parse(sessionStorage.getItem(retrySlot) || "null");
  const key = pending?.fingerprint===fingerprint ? pending.key : crypto.randomUUID().replaceAll("-","");
  sessionStorage.setItem(retrySlot,JSON.stringify({fingerprint,key}));
  state.sending = true; state.draft = text; shell();
  try {
    state.conversation = await api("/api/chat", {message: text, message_id:key, device_id: deviceId, unit_id: state.unit, conversation_id: state.conversation?.conversation_id});
    localStorage.setItem(`slai-chat-${state.user.id}`, state.conversation.conversation_id);
    state.selectedTicket = state.conversation.session.ticket_id || state.selectedTicket;
    sessionStorage.removeItem(retrySlot); state.draft = "";
    await refresh(false);
  } catch (error) { toast(error.message); }
  finally { state.sending = false; shell(); $("#message")?.focus(); }
}

function newChat() {
  if (state.sending) return;
  sessionStorage.removeItem(`slai-retry-${state.user.id}`);
  localStorage.setItem(`slai-chat-${state.user.id}`,"new"); state.conversation = null; state.draft = ""; shell(); $("#message")?.focus();
}

function openDialog(html) {
  const dialog = $("#action-dialog"); if (dialog.open) dialog.close(); dialog.innerHTML = `<div class="dialog-content">${html}</div>`;
  dialog.setAttribute("aria-label", $("h2", dialog)?.textContent || "工单操作");
  $("[data-close]", dialog)?.addEventListener("click", () => dialog.close());
  dialog.showModal();
}

async function perform(data, button) {
  if (button) button.disabled = true;
  try {
    const result = await api("/api/action", data);
    $("#action-dialog").close();
    if (["note","resolve","field_feedback","diagnose"].includes(data.action)) delete state.notes[data.ticket_id];
    if (state.role === "technician" && state.workFilter !== "all") {
      const follow = {AWAITING_ADMIN_CONFIRMATION:"waiting", ON_HOLD: "suspended", RESOLVED: "history", AWAITING_ACTUAL_CONFIRMATION: "waiting"};
      if (["hold", "resume", "resolve", "diagnose", "field_feedback"].includes(data.action)) {
        state.workFilter = follow[result.status] || "active";
        state.workTicket = data.ticket_id;
      }
    }
    await refresh(false); shell();
    if (data.action === "review_receive_result") {
      reviewDialog(data.review_id);
      return;
    }
    toast(({quote_dispute:"异议已提交管理员", quote_confirm:({PENDING_ACCEPTANCE:"费用归属和报价已确认，已派单",AWAITING_REVIEW:"已确认报价，等待管理员协调"})[result.status] || "费用归属和报价已确认", hold:"已挂起工单", resume:"已恢复处理", review_close:"已关单", review_dispatch:"已派单", accept:"已接单，请及时安排上门", start:"已开始维修", field_feedback:"现场反馈已送交管理员", resolve:result.status==="AWAITING_ADMIN_CONFIRMATION"?"完工结果已送交管理员":"维修已完成，记录已保存", return:({AWAITING_REVIEW:"工单已退回，已转交管理员",RETURN_REVIEWING:"工单已退回，正在复判",
      AWAITING_ESTIMATE_CONFIRMATION:"已退回，等待住户确认预估报价",AWAITING_ACTUAL_CONFIRMATION:"已退回，等待住户确认实际报价",
      PENDING_ACCEPTANCE:"已根据退单反馈重新派单",INCIDENT_PENDING:"已退回，等待群体事件处理"})[result.status] || "退单已记录", cancel:"已保存结单记录", note:"维修记录已保存"})[data.action] || "操作已保存");
  } catch (error) { toast(error.message); if (button) button.disabled = false; }
}

const reviewPriceFields = {visit_fee_cents:"上门费", labor_fee_cents:"人工费", parts_fee_cents:"配件费"};
const toYuan = cents => (cents / 100).toFixed(2);
const toCents = value => Math.round(Number(value) * 100);

function renderReviewPriceCatalog(ticket, review) {
  const device = $("#review-device").value;
  const catalog = (state.data.repair_price_catalog || []).filter(row => !device || device === "other" || row.catalog_device === device);
  const faultLabels = new Map(state.data.fault_catalog.map(f => [f.id, f.name]));
  const focusFault = $("#review-fault").value || `${ticket?.device || review.device}_${ticket?.symptom || review.symptom}`;
  const rows = [...catalog.filter(row => row.fault_type_id === focusFault),
    ...catalog.filter(row => row.fault_type_id !== focusFault)];
  const price = value => value == null ? "待核实" : `¥${toYuan(value)}`;
  $("#review-price-catalog").innerHTML = rows.length ? `<div class="table-scroll"><table>
    <thead><tr><th scope="col">设备和故障</th><th scope="col">上门</th><th scope="col">人工</th>
      <th scope="col">配件</th><th scope="col">合计</th><th scope="col">操作</th></tr></thead>
    <tbody>${rows.map(row => {
      const fees = Object.keys(reviewPriceFields).map(key => row[key]);
      const complete = fees.every(Number.isInteger);
      return `<tr${row.fault_type_id === focusFault ? ' class="review-price-match"' : ""}>
        <th scope="row">${esc(faultLabels.get(row.fault_type_id) || row.fault_type_id)}
          ${row.model_name ? `<small>${esc(row.model_name)}</small>` : ""}</th>
        ${fees.map(value => `<td>${price(value)}</td>`).join("")}
        <td>${price(complete ? fees.reduce((a,b) => a+b,0) : null)}</td>
        <td>${complete ? `<button type="button" class="text-button" data-fill-price="${esc(row.price_id)}">填入费用</button>` : ""}</td></tr>`;
    }).join("")}</tbody></table></div>` : "<p>当前专业没有有效参考价格。</p>";
  $("#review-price-catalog").onclick = event => {
    const button = event.target.closest("[data-fill-price]");
    if (!button) return;
    const selected = rows.find(row => row.price_id === button.dataset.fillPrice);
    if (selected) {
      for (const key of Object.keys(reviewPriceFields)) $("#review-" + key).value = toYuan(selected[key]);
      $("#review-price-source").textContent = `已填入 ${faultLabels.get(selected.fault_type_id)} 的模拟参考价，可调整。`;
    }
  };
}

function reviewDialog(id) {
  const review = state.data.reviews.find(r => r.id === id);
  const context = JSON.parse(review.evidence_json || "{}");
  const ticket = state.data.tickets.find(t => t.id === review.ticket_id);
  const feedback = ticket?.status === "AWAITING_ADMIN_CONFIRMATION" ? context.technician_feedback : null;
  const diagnosis = feedback?.kind === "DIAGNOSIS" ? ticket.diagnosis : null;
  const feedbackMessage = feedback && ticket.conversation.find(m => m.message_id === feedback.message_id);
  const feedbackPanel = feedback ? `<section class="v2-section"><h3>维修人员现场反馈</h3>
    <p>${esc(ticket.technician_name || feedback.technician_id)} · ${time(feedback.reported_at || feedbackMessage?.created_at || review.updated_at)}</p>
    <p>${esc(feedback.note)}</p>
    ${diagnosis ? `<p>现场原因 · ${esc(diagnosis.cause)}</p><p>建议方案 · ${esc(diagnosis.plan)}</p>
      <p>预计维修 ${Number(diagnosis.minutes)} 分钟（模拟） · 师傅建议责任 ${esc(({PROPERTY:"物业承担",RESIDENT:"住户承担",WARRANTY:"保修",UNDETERMINED:"待核实"})[diagnosis.suggested_responsibility] || "未填写")}</p>
      <p>建议报价（模拟） · ${Object.entries(reviewPriceFields).map(([key,label]) => label+" ¥"+toYuan(diagnosis.line_items[key])).join(" · ")}</p>` : ""}
    ${(feedback.attachment_ids || []).map((aid,i) => `<a href="${photoURL(ticket.id,aid)}" target="_blank" rel="noopener">现场图片 ${i+1}</a>`).join(" ")}
    </section>` : "";
  const diagnosisFee = ticket?.quotes.find(q => q.purpose==="DIAGNOSIS" && q.status==="CONFIRMED")?.resident_payable_cents || 0;
  const canContinue = !feedback && ticket?.return_count && ticket.diagnosis &&
    ticket.quotes.some(q => q.quote_type==="ACTUAL" && ["CONFIRMED","NOT_REQUIRED"].includes(q.status));
  const returns = state.data.events.filter(e => review.ticket_id && e.ticket_id === review.ticket_id && ["return", "reject"].includes(e.detail.action));
  const history = returns.map(e => `<li>${time(e.created_at)} · ${esc(e.detail.technician_id || "")}
    · ${esc(state.data.return_reasons[e.detail.return_reason] || "历史退单")} · ${esc(e.detail.note || "")}
    ${(e.detail.attachments || []).map(a => `<a href="${photoURL(e.ticket_id,a.attachment_id)}" target="_blank" rel="noopener">查看现场图片</a>`).join(" ")}</li>`).join("");
  openDialog(`<h2>处理人工复核</h2>${feedbackPanel}<p>人工诊断默认免费。填写诊断费后需住户先确认。正式维修使用独立实际报价。</p>${originalReport(review)}${review.ticket_id ? `<div class="v2-section"><p>自动问询 ${Number(context.inquiry_count || 0)} 轮 · ${esc(review.ticket_id)}</p>
    ${context.summary ? `<p>取证摘要 · ${esc(context.summary)}</p>` : ""}
    ${context.missing_information?.length ? `<p>待核实 · ${esc(context.missing_information.join("、"))}</p>` : ""}
    <button class="text-button" data-audit="${esc(review.ticket_id)}">查看工单证据与版本</button></div>` : ""}${history ? `<h3>维修工退回记录</h3><ol>${history}</ol>` : ""}<form id="review-form">
    <label for="review-unit">房间</label><select id="review-unit" ${review.unit_id ? "disabled" : ""}><option value="">请选择</option>${state.data.units.map(u => `<option value="${esc(u.id)}" ${u.id === review.unit_id ? "selected" : ""}>${esc(u.id)}</option>`).join("")}</select>
    <label for="review-device">派单专业</label><select id="review-device"><option value="">请选择</option>${Object.entries(state.data.devices).map(([id,name]) => `<option value="${esc(id)}" ${id === review.device ? "selected" : ""}>${esc(name)}</option>`).join("")}</select>
    <label>模拟上门诊断费（元，默认免费）<input type="number" id="diagnosis-fee" min="0" max="100000" step="0.01" value="${toYuan(diagnosisFee)}"></label>
    <label for="review-assignee">维修工</label><select id="review-assignee"></select>
    <label><input id="review-urgent" type="checkbox" ${review.urgent ? "checked disabled" : ""}> 紧急优先入队</label>
    <label>更正故障<select id="review-fault"><option value="">请选择</option>${state.data.fault_catalog.map(f => `<option value="${esc(f.id)}">${esc(f.name)}</option>`).join("")}</select></label>
    <details class="v2-section review-price-reference" open>
      <summary>维修费用参考表（元）</summary>
      <p class="subtle">模拟目录价，可按上方维修专业筛选。独立上门诊断费请在上方填写。</p>
      <div id="review-price-catalog"></div>
      <p class="subtle" id="review-price-source" role="status"></p>
    </details>
    <fieldset class="review-price-inputs"><legend>维修费用（元，可选）</legend>
      <div>${Object.entries(reviewPriceFields).map(([key,label]) => `<label for="review-${key}">${label}
        <input id="review-${key}" type="number" min="0" max="100000" step="0.01"></label>`).join("")}</div>
      <p class="subtle">填好三项后选择「处理责任与报价」。三项留空时沿用当前报价流程。</p>
    </fieldset>
    <label>核实责任<select id="review-payer"><option value="">请选择</option><option value="PROPERTY">物业承担</option><option value="RESIDENT">住户承担</option><option value="WARRANTY">保修免费</option></select></label>
    ${review.urgent ? '<label><input type="checkbox" id="safety-cleared"> 已核实现场安全，确认风险已排除</label>' : ""}
    <label for="review-note">处理说明</label><textarea id="review-note" required maxlength="2000"></textarea>
    <p class="subtle">处理责任与报价时，这段说明会作为判定依据随报价向住户展示。</p>
    <div class="dialog-actions"><button type="button" class="button secondary" data-close>返回</button><button class="button secondary" value="review_close">${feedback ? "确认结果并关单" : "关单"}</button><button class="button primary" value="review_dispatch">安排诊断</button>
    ${canContinue ? '<button class="button secondary" value="review_continue_repair">沿用已确认方案并改派</button>' : ""}</div><div class="v2-actions">
    <button class="button secondary compact" value="review_message">回复住户</button><button class="button secondary compact" value="review_correct">更正故障</button>
    <button class="button secondary compact" value="review_responsibility" ${feedback && !diagnosis ? "disabled" : ""}>处理责任与报价</button>${feedback ? "" : '<button class="button secondary compact" value="review_release">交回自动流程</button>'}</div></form>`);
  function listWorkers() {
    const excluded = new Set(returns.map(e => e.detail.technician_id));
    const people = state.data.technicians.filter(t => !excluded.has(t.id) && t.skills?.[$("#review-device").value]);
    $("#review-assignee").innerHTML = `<option value="">按专业匹配</option>${people.map(t => `<option value="${esc(t.id)}">${esc(t.name)}</option>`).join("")}`;
  }
  $("#review-unit").onchange = listWorkers;
  $("#review-device").onchange = () => { listWorkers(); renderReviewPriceCatalog(ticket,review); };
  $("#review-fault").onchange = () => renderReviewPriceCatalog(ticket,review);
  listWorkers();
  renderReviewPriceCatalog(ticket,review);
  bindV2(openDialog,perform,refresh,shell);
  $("#review-form").onsubmit = event => {
    event.preventDefault();
    const action = event.submitter?.value;
    if (!action) return;
    const continueRepair = action === "review_continue_repair";
    const values = Object.keys(reviewPriceFields).map(key => [key, $("#review-" + key).value]);
    let repairLineItems;
    if (action === "review_responsibility" && values.some(([, value]) => value !== "")) {
      if (values.some(([, value]) => value === "")) { toast("请填齐上门费、人工费和配件费"); return; }
      repairLineItems = Object.fromEntries(values.map(([key,value]) => [key,toCents(value)]));
    }
    perform({
      action:continueRepair?"review_dispatch":action, continue_repair:continueRepair, review_id:id, feedback_id:feedback?.message_id,
      device:$("#review-device").value, unit_id:$("#review-unit").value, assignee:$("#review-assignee").value,
      diagnosis_fee_cents:continueRepair?0:toCents($("#diagnosis-fee").value),
      fault_type:$("#review-fault").value, responsibility:$("#review-payer").value,
      repair_line_items:repairLineItems, safety_confirmed:$("#safety-cleared")?.checked??false,
      urgent:$("#review-urgent").checked, note:$("#review-note").value
    }, event.submitter);
  };
}

function actionDialog(action, ticketId) {
  const ticket = state.data.tickets.find(t => t.id === ticketId);
  if (action === "return") {
    return returnDialog(ticket);
  }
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
  const title = {cancel:"结束本次报修", resolve:ticket.manual_dispatch && ticket.human_control ? "提交完工结果给管理员" : "确认完成维修"}[action];
  const local = new Date(Date.now() + 8 * 3600000).toISOString().slice(0, 19);
  openDialog(`<div class="dialog-heading"><h2>${title}</h2><button class="icon-button" data-close aria-label="关闭弹窗">${icon("close")}</button></div><p class="dialog-description">${action === "cancel" ? "结束后将停止本次维修安排。如再次需要服务，可以新建报修。" : "确认维修已完成，保存维修内容和实际完成时间。"}</p><form id="action-form">${action === "resolve" ? `<div class="dialog-note">${esc(state.notes[ticketId] ?? ticket.repair_content)}</div><label for="completed-at">实际完成时间（北京时间）</label><input id="completed-at" type="datetime-local" step="1" required value="${local}" max="${local}">` : `<label for="action-note">结束原因（选填）</label><textarea id="action-note" rows="4" maxlength="2000" placeholder="例如：问题已自行解决"></textarea>`}<div class="dialog-actions"><button type="button" class="button secondary" id="dialog-back">暂不操作</button><button class="button ${action === "resolve" ? "primary" : "danger"}">${title}</button></div></form>`);
  $("#dialog-back").onclick = () => $("#action-dialog").close();
  $("#action-form").onsubmit = event => {
    event.preventDefault();
    const data = {ticket_id: ticketId, action, 
      note: action === "resolve" ? (state.notes[ticketId] ?? ticket.repair_content ?? "") : $("#action-note").value};
    if (action === "resolve") {
      data.completed_at = new Date($("#completed-at").value + "+08:00").toISOString();
      data.queue_item_id = ticket.queue.queue_item_id;
    }
    perform(data, $("#action-form button[type=submit]") || $("#action-form .dialog-actions button:last-child"));
  };
}

function returnDialog(ticket) {
  const message = ticket.manual_dispatch || ticket.human_control ? "退回后由管理员重新协调。"
    : ticket.return_count ? "本次退回将直接转交管理员。" : "退回后将结合工单证据重新评估和协调。";
  openDialog(`<h2>退回工单</h2><p>${message}</p>
    <form id="return-form">
      <label for="return-reason">退回原因（必选）</label>
      <select id="return-reason" name="reason" required><option value="">请选择</option>
        ${Object.entries(state.data.return_reasons).map(([code,label]) => `<option value="${esc(code)}">${esc(label)}</option>`).join("")}
      </select>
      <label for="return-note">具体原因及现场说明（必填）</label>
      <textarea id="return-note" name="note" rows="4" maxlength="2000" required></textarea>
      <label><input name="scope_changed" type="checkbox"> 已发现维修方案或费用明细变化</label>
      <label for="return-photo">补充现场图片（可选）</label><input type="file" id="return-photo" accept="image/jpeg,image/png" multiple>
      <label><input name="consent" type="checkbox"> 同意将本次所选图片发给已配置的外部视觉模型，请避开无关个人信息。</label>
      <p class="subtle">可上传最多 10 张 PNG 或 JPEG，每张最大 3 MiB。</p>
      <div class="dialog-actions"><button type="button" class="button secondary" data-close>返回</button>
        <button class="button danger">退回工单</button></div>
    </form>`);
  const uploaded = new Map();
  $("#return-form").onsubmit = async event => {
    event.preventDefault();
    const button = event.submitter;
    const form = new FormData(event.currentTarget);
    const files = [...$("#return-photo").files];
    const note = form.get("note").trim();
    if (!note) { toast("请填写具体退单说明"); return; }
    if (files.length>10) { toast("最多上传 10 张图片"); return; }
    button.disabled = true;
    try {
      const attachmentIds = [];
      for (const file of files) {
        const key = `${file.name}:${file.size}:${file.lastModified}`;
        if (!uploaded.has(key)) {
          const image = await uploadPhoto(file,{ticket_id:ticket.id, purpose:"return", consent:form.has("consent")});
          uploaded.set(key,image.attachment_id);
        }
        attachmentIds.push(uploaded.get(key));
      }
      await perform({action:"return",ticket_id:ticket.id,queue_item_id:ticket.queue.queue_item_id,
        return_reason:form.get("reason"),note,scope_changed:form.has("scope_changed"),attachment_ids:attachmentIds},button);
    } catch (error) {
      toast(error.message); button.disabled = false;
    }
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
  document.querySelectorAll("[data-work-ticket]").forEach(button => button.onclick = () => {
    state.workTicket = button.dataset.workTicket;
    shell();
    if (matchMedia("(max-width: 760px)").matches) $("#work-detail")?.scrollIntoView({block: "start"});
  });
  $("#repair-note")?.addEventListener("input", event => state.notes[event.target.dataset.ticket] = event.target.value);
  document.querySelectorAll("[data-receive-result]").forEach(button => button.onclick = () =>
    perform({action:"review_receive_result", review_id:button.dataset.receiveResult, note:"接收历史完工结果"}, button));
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
  bindV2(openDialog,perform,refresh,shell);
}

function bindDetails() {
  document.querySelectorAll("[data-detail]").forEach(button => button.onclick = () => {
    const ticket = state.data.tickets.find(t => t.id === button.dataset.detail);
    openDialog(`<div class="dialog-heading"><div><h2>${esc(fault(ticket))}</h2><p class="mono subtle">${esc(ticket.id)}</p></div><button class="icon-button" data-close aria-label="关闭工单详情">${icon("close")}</button></div><div class="admin-ticket-detail">${residentTicket(ticket).replace(/<div class="card-bottom">[\s\S]*?<\/div>$/, "")}<div class="v2-actions">${ticket.queue ? `<button class="button secondary compact" data-v2-action="reassign" data-id="${esc(ticket.id)}">改派</button>
      ${["RUNNING","QUEUED"].includes(ticket.queue.status) ? `<button class="button secondary compact" data-v2-action="hold" data-id="${esc(ticket.id)}">确认可安全暂停</button>` : ""}
      ${ticket.status==="ON_HOLD" ? `<button class="button secondary compact" data-v2-action="resume" data-id="${esc(ticket.id)}">恢复入队</button>` : ""}` : ""}
      <button class="button secondary compact" data-v2-action="coordinate" data-id="${esc(ticket.id)}">转人工协调</button></div></div>`);
    bindV2(openDialog,perform,refresh,shell);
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
  setInterval(() => {
    const pendingPhoto = [...document.querySelectorAll("[data-image-upload]")].some(input => input.files.length);
    if (!state.sending && !document.hidden && !pendingPhoto) refresh().catch(() => {});
  }, 10000);
})();
