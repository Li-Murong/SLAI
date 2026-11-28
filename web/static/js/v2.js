import { $, api, esc, eventLabel, state, time, toast } from "./core.js";

const responsibilities = {PROPERTY:"物业承担",RESIDENT:"住户承担",WARRANTY:"保修免费",UNDETERMINED:"待认定"};
const quoteStatuses = {EVIDENCE_REVIEW:"正在复核图片及费用责任，已暂停确认",PENDING_CONFIRMATION:"待确认",CONFIRMED:"已确认",DISPUTED:"有异议",SUPERSEDED:"已失效",NOT_REQUIRED:"无需付费确认"};
const labels = {visit_fee_cents:"上门费",labor_fee_cents:"人工费",parts_fee_cents:"配件费"};
const jobs = {DIAGNOSIS:"现场诊断",REPAIR:"正式维修"};
const jobStates = {QUEUED:"排队中",RUNNING:"执行中",WAITING_CONFIRMATION:"待费用确认",SUSPENDED:"已挂起"};
const incidentLabels = {ALERT:"待核实",CONFIRMED:"已确认",IN_PROGRESS:"统一检修中",DISMISSED:"已排除",RESOLVED:"服务已恢复"};
const portal = () => `/${state.user.portal}`;
const yuan = cents => "¥" + (cents / 100).toFixed(2);
const photoURL = (id,aid) => `${portal()}/api/evidence/${encodeURIComponent(id)}/${encodeURIComponent(aid)}`;

function assetWarranty(asset) {
  if (!asset?.warranty_end) return "保修信息缺失";
  const today = new Intl.DateTimeFormat("sv-SE",{timeZone:"Asia/Shanghai"}).format(new Date());
  return asset.warranty_start <= today && asset.warranty_end >= today ?
    `保修期至 ${esc(asset.warranty_end)}，以覆盖范围及排除条件为准` : "保修期限外";
}

function ticketEvidence(ticket) {
  const evidence = ticket.evidence || [];
  return evidence.length ? `<details class="v2-section"><summary>故障图片与观察（${evidence.length}）</summary><div class="photo-grid">${evidence.map(e => `
    <figure><a href="${photoURL(ticket.id,e.attachment_id)}" target="_blank" rel="noopener"><img src="${photoURL(ticket.id,e.attachment_id)}" alt="工单故障证据" loading="lazy"></a>
    <figcaption>${esc(e.analysis.description || e.analysis.observations?.join("；") || ({FAILED:"视觉识别失败",NOT_CONFIGURED:"未配置视觉模型",NO_CONSENT:"仅本地留存"})[e.analysis.status] || "图片已留存")}
    ${e.analysis.limitations ? `<small>${esc(e.analysis.limitations)}</small>` : ""}</figcaption></figure>`).join("")}</div></details>` : "";
}

function pendingResidentQuote(ticket) {
  if (ticket.human_control && !ticket.manual_dispatch) return null;
  const phase = {SELF_SERVICE: "ESTIMATED", AWAITING_ESTIMATE_CONFIRMATION: "ESTIMATED",
    AWAITING_ACTUAL_CONFIRMATION: "ACTUAL"}[ticket.status];
  return ticket.quotes?.find(quote => quote.quote_type === phase && quote.status === "PENDING_CONFIRMATION");
}

function quoteCards(ticket, {pendingOnly = false, omitPending = false} = {}) {
  const estimated = ticket.quotes?.find(q => q.quote_type==="ESTIMATED");
  const actual = ticket.quotes?.find(q => q.quote_type==="ACTUAL");
  const pending = state.role === "resident" ? pendingResidentQuote(ticket) : null;
  return [estimated,actual].filter(q => q && (!pendingOnly || q === pending) && (!omitPending || q !== pending)).map(q => `<section class="v2-section quote-card"><strong>${q.purpose==="DIAGNOSIS" ? "现场诊断费" : q.quote_type==="ESTIMATED" ? "派单前预估报价" : "现场实际报价"} · ${esc(quoteStatuses[q.status])} · v${q.version}</strong>
    <p>费用归属 · <strong>${esc(responsibilities[q.payer])}</strong></p>
    ${q.responsibility_basis ? `<p>判定依据 · ${esc(q.responsibility_basis)}</p>` : ""}
    <p>模拟总价 ${yuan(q.total_amount_cents)} · 住户应付 <strong>${yuan(q.resident_payable_cents)}</strong></p>
    <small>${Object.entries(q.line_items).map(([k,v]) => `${labels[k]} ${yuan(v)}`).join(" · ")}</small>
    ${q===actual && estimated ? `<p>预估住户应付 ${yuan(estimated.resident_payable_cents)} · 实际 ${yuan(actual.resident_payable_cents)}${actual.payer!==estimated.payer ? ` · 责任调整为${esc(responsibilities[actual.payer])}` : ""}</p>` : ""}
    ${q === pending ? `<div class="v2-actions"><button class="button primary compact" data-quote="quote_confirm" data-id="${esc(ticket.id)}" data-quote-id="${esc(q.quote_id)}" ${state.sending ? "disabled" : ""}>${q.quote_type==="ESTIMATED"?"同意责任与报价并派单":"确认责任及实际报价"}</button><button class="button secondary compact" data-quote="quote_dispute" data-id="${esc(ticket.id)}" data-quote-id="${esc(q.quote_id)}" ${state.sending ? "disabled" : ""}>提出异议</button></div>` : ""}</section>`).join("");
}

function ticketFacts(ticket, {omitPendingQuote = false} = {}) {
  const incident = state.data.incidents?.find(i => i.incident_id===ticket.incident_id);
  const communications = (ticket.conversation || []).filter(msg => msg.role==="admin" || !msg.conversation_id && msg.role==="resident");
  return `<div class="v2-section"><strong>费用归属 · ${esc(responsibilities[ticket.responsibility])}</strong>
    ${ticket.asset ? `<p>${assetWarranty(ticket.asset)}</p>` : ""}
    ${ticket.assessment ? `<p>${esc(ticket.assessment.assessment_summary)}</p>` : ""}
    ${ticket.price?.suggested_parts && state.role!=="resident" ? `<p>建议携带 ${esc(ticket.price.suggested_parts)} · 模拟工时 ${ticket.price.estimated_diagnosis_minutes} / ${ticket.price.estimated_repair_minutes} 分钟</p>` : ""}
    ${ticket.human_control ? "<p>管理员已接管</p>" : ""}
    ${incident ? `<p>公共设施 · ${esc(incidentLabels[incident.status])}</p>` : ""}
    ${ticket.status==="SELF_SERVICE" ? `<p>${esc(ticket.self_service_advice)}。无反馈将在 ${time(ticket.archive_at)} 自动归档。</p>` : ""}
    ${ticket.closure_code==="SELF_SERVICE_TIMEOUT" ? "<p>无反馈自动归档，现场修复结果待确认。</p>" : ""}
    ${ticket.diagnosis ? `<p>现场诊断与维修方案 · ${esc(ticket.diagnosis.note)} · ${esc(ticket.diagnosis.plan)}</p>` : ""}
    ${communications.length ? `<details><summary>与管理员沟通</summary>${communications.map(m => `<p>${m.role==="admin"?"管理员":"住户"} · ${time(m.created_at)} · ${esc(m.content)}</p>`).join("")}</details>` : ""}
    ${state.role==="resident" && ticket.human_control ? `<button class="button secondary compact" data-v2-action="message" data-id="${esc(ticket.id)}">补充给管理员</button>` : ""}
    <button class="text-button" data-audit="${esc(ticket.id)}">查看工单记录</button></div>${quoteCards(ticket, {omitPending: omitPendingQuote})}${ticketEvidence(ticket)}`;
}

function queuePanel(person) {
  if (!person) return "";
  const pending = person.queue.filter(j => j.status==="QUEUED");
  return `<section class="panel v2-section queue-panel"><div class="panel-header"><h2>${esc(person.name)}</h2>
    <span class="subtle">模拟估算</span></div><div class="review-item"><p>技能 ${Object.keys(person.skills).map(k => esc(state.data.devices[k])).join("、")} · 待处理 ${person.pending_count} 单</p>
    <p>剩余工作量 ${person.remaining_work_minutes} 分钟 · 预计可用 ${time(person.estimated_available_at)}</p>
    ${person.queue.length ? `<div class="table-scroll"><table><thead><tr><th>任务</th><th>状态 / 顺序</th><th>预计开始</th><th>预计完成</th><th>剩余</th></tr></thead>
    <tbody>${person.queue.map(j => `<tr><td><button class="text-button" data-detail="${esc(j.ticket_id)}">${esc(j.ticket_id)}</button><small>${jobs[j.task_type]} · ${j.priority?"紧急":"普通"}</small></td>
    <td>${jobStates[j.status]}${j.status==="QUEUED" ? ` · 第 ${pending.indexOf(j)+1} 位` : ""}${j.overdue?" · 已超时":""}</td><td>${time(j.estimated_start_at)}</td><td>${time(j.estimated_finish_at)}</td><td>${j.remaining_minutes} 分钟</td></tr>`).join("")}</tbody></table></div>` : "<p>暂无任务</p>"}</div></section>`;
}

function incidentsPanel() {
  const incidents = state.data.incidents || [];
  const actions = {ALERT:[["incident_confirm","确认公共故障"],["incident_dismiss","排除并恢复普通报修"]],
    CONFIRMED:[["incident_dispatch","安排统一检修"],["incident_dismiss","排除并恢复普通报修"],["incident_resolve","标记已恢复"]],
    IN_PROGRESS:[["incident_resolve","标记已恢复"]]};
  return `<section class="panel v2-section"><div class="panel-header"><h2>群体事件</h2><span>${incidents.length}</span></div>
    ${incidents.length ? incidents.map(i => `<article class="review-item"><strong>${esc(i.incident_id)} · ${i.fault_type==="electrical_outage"?"停电":"停水"} · ${incidentLabels[i.status]}</strong><p>关联房间 ${i.reports.map(r => esc(r.unit_id)).join("、")}</p><div class="v2-actions">${(actions[i.status] || []).map(([key,label]) => `<button class="button secondary compact" data-v2-action="${key}" data-id="${esc(i.incident_id)}">${label}</button>`).join("")}</div></article>`).join("") : '<p class="review-item">暂无群体事件</p>'}</section>`;
}

function uploadControls(ticketId) {
  return `<div class="v2-upload"><label>故障图片 <input type="file" accept="image/png,image/jpeg" data-image-upload="${esc(ticketId || "")}"></label>
    ${state.role === "resident" ? '<label>现场补充说明（选填）<textarea data-photo-note maxlength="2000" placeholder="例如：什么时候发现破损，当时发生了什么？"></textarea></label>' : ""}
    ${state.data.vision_available
      ? '<label><input type="checkbox" data-vision-consent> 同意把本张图片发给 OpenAI 生成描述。请避开无关个人信息。</label>'
      : '<small>当前服务未配置视觉识别，照片会保存在本机。</small>'}
    <div class="v2-actions"><button type="button" class="button secondary compact" data-send-photo disabled>发送图片</button>
      <small>PNG 或 JPEG，最大 3 MiB</small></div>
    <p class="subtle" data-photo-status aria-live="polite"></p></div>`;
}

async function uploadPhoto(file, options) {
  if (file.size>3*1024*1024) throw new Error("图片超过 3 MiB");
  const image = await new Promise((resolve,reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(new Error("图片读取失败"));
    reader.onload = () => resolve(reader.result.split(",")[1]);
    reader.readAsDataURL(file);
  });
  return api("/api/upload",{...options,image,message_id:crypto.randomUUID().replaceAll("-","")});
}

function bindV2(openDialog,perform,refresh,render) {
  function form(title,fields,onSubmit) {
    openDialog(`<h2>${title}</h2><form id="v2-form">${fields}<div class="dialog-actions"><button type="button" class="button secondary" data-close>返回</button><button class="button primary">提交</button></div></form>`);
    $("#v2-form").onsubmit = event => {event.preventDefault(); onSubmit(new FormData(event.currentTarget),event.submitter);};
  }
  const note = '<label>说明<textarea name="note" maxlength="2000" required></textarea></label>';
  document.querySelectorAll("[data-quote]").forEach(b => b.onclick = () => {
    const ticket = state.data.tickets.find(t => t.id === b.dataset.id);
    const quote = ticket?.quotes.find(q => q.quote_id === b.dataset.quoteId);
    if (!quote) { toast("报价已变化，请刷新核对"); return; }
    const data = {action:b.dataset.quote,ticket_id:ticket.id,quote_id:quote.quote_id,
      version:quote.version,resident_payable_cents:quote.resident_payable_cents};
    const confirmed = data.action === "quote_confirm";
    form(confirmed ? "确认费用归属及报价" : "提交责任或报价异议",
      confirmed ? `<p>${esc(responsibilities[quote.payer])} · 住户应付 ${yuan(quote.resident_payable_cents)}（模拟）</p>
        ${quote.responsibility_basis ? `<p>${esc(quote.responsibility_basis)}</p>` : ""}
        ${quote.quote_type === "ESTIMATED" ? "<p>提交即同意此版本报价并授权安排上门诊断。</p>" : ""}` :
        `<p>管理员将核对本工单的费用责任及报价。</p>${note}`,
      (values,button) => perform({...data,note:values.get("note")||""},button));
  });
  document.querySelectorAll("[data-v2-action]").forEach(b => b.onclick = () => {
    const {v2Action:action,id} = b.dataset;
    const ticket = state.data.tickets.find(t => t.id===id);
    const payload = {action,...(action.startsWith("incident_") ? {incident_id:id} : {ticket_id:id})};
    const workers = ticket ? state.data.technicians.filter(p => p.skills?.[ticket.device]) : [];
    const selection = `<label>维修人员<select name="assignee"><option value="">按动态队列匹配</option>${workers.map(p => `<option value="${esc(p.id)}">${esc(p.name)}</option>`).join("")}</select></label>`;
    if (action === "field_feedback") {
      const fields = `<label>现场情况及处理结果<textarea name="note" required maxlength="2000">${esc(state.notes[ticket.id] ?? ticket.repair_content ?? "")}</textarea></label>
        <p>提交后本次诊断任务结束，管理员将结合工单内的现场图片决定下一步。</p>`;
      return form("提交现场反馈给管理员", fields, (values, button) => perform({
        ...payload, note:values.get("note"), queue_item_id:ticket.queue.queue_item_id,
      }, button));
    }
    if (action==="diagnose") {
      const faults = (state.data.fault_catalog || []).filter(f => f.device===ticket.device);
      const price = ticket.price || {};
      const fields = `<label>现场故障<select name="fault_type" required>${faults.map(f => `<option value="${esc(f.id)}" ${f.symptom===ticket.symptom?"selected":""}>${esc(f.name)}</option>`).join("")}</select></label>
        <label>现场原因<input name="cause" maxlength="2000" required></label>${note}<label>维修方案<textarea name="plan" maxlength="2000" required></textarea></label>
        <label>责任建议<select name="suggested_responsibility">${Object.entries(responsibilities).map(([k,v]) => `<option value="${k}">${v}</option>`).join("")}</select></label>
        <label>配件名称<input name="part" maxlength="100"></label><label>配件数量<input name="quantity" type="number" min="1" max="100" value="1"></label>
        ${Object.entries(labels).map(([k,v]) => `<label>${v}（模拟，整数分）<input name="${k}" type="number" value="${price[k]||0}" min="0" max="10000000" required></label>`).join("")}
        <label>预计维修分钟<input name="minutes" type="number" value="${price.estimated_repair_minutes||20}" min="1" max="1440" required></label>`;
      return form(ticket.manual_dispatch && ticket.human_control ? "提交维修方案给管理员" : "提交诊断与实际报价",fields,(values,button) => {
        const data = Object.fromEntries(values);
        perform({...payload,...data,queue_item_id:ticket.queue.queue_item_id,minutes:Number(data.minutes),parts:data.part ? [{name:data.part,quantity:Number(data.quantity)}] : [],
          line_items:Object.fromEntries(Object.keys(labels).map(k => [k,Number(data[k])]))},button);
      });
    }
    const fields = action==="duration" ? '<label>预计剩余分钟<input type="number" name="minutes" min="1" max="1440" required></label>' :
      action==="reassign" ? selection+note : action==="resume" ? "<p>恢复到可执行队列，按优先级重新排队。</p>" : note;
    form(esc(b.textContent.trim()),fields,(values,button) => perform({...payload,...Object.fromEntries(values),
      ...(values.has("minutes") ? {minutes:Number(values.get("minutes"))} : {})},button));
  });
  document.querySelectorAll("[data-image-upload]").forEach(input => {
    const controls = input.closest(".v2-upload");
    const consent = controls.querySelector("[data-vision-consent]");
    const button = controls.querySelector("[data-send-photo]");
    const status = controls.querySelector("[data-photo-status]");
    input.onchange = () => {button.disabled = !input.files.length; status.textContent = "";};
    button.onclick = async () => {
      const file = input.files[0];
      if (!file || state.sending) return;
      const resident = state.role === "resident";
      const analyze = consent?.checked === true;
      state.sending = true;
      button.disabled = input.disabled = true;
      if (consent) consent.disabled = true;
      status.textContent = analyze ? "正在生成图片描述…" : "正在保存图片…";
      try {
        const result = await uploadPhoto(file,{consent:analyze,note:controls.querySelector("[data-photo-note]")?.value.trim() || "",ticket_id:input.dataset.imageUpload||undefined,
          conversation_id:resident?state.conversation?.conversation_id:undefined});
        if (resident) {
          state.conversation = result;
          state.selectedTicket = result.session.ticket_id || state.selectedTicket;
          localStorage.setItem(`slai-chat-${state.user.id}`,result.conversation_id);
        }
        await refresh(false);
        state.sending = false;
        render();
        toast("图片已保存");
      } catch (e) {
        status.textContent = "";
        toast(e.message||"图片读取失败");
      } finally {
        state.sending = false;
        button.disabled = input.disabled = false;
        if (consent) consent.disabled = false;
      }
    };
  });
  document.querySelectorAll("[data-audit]").forEach(b => b.onclick = async () => {
    try {
      const audit = await api(`/api/audit?ticket_id=${encodeURIComponent(b.dataset.audit)}`);
      const render = (title,items,describe) => `<details class="v2-section"><summary>${title}（${items.length}）</summary>${items.map(item => `<p>${describe(item)}</p>`).join("")}</details>`;
      const auditEvent = e => {
        const d = e.detail;
        const brief = [d.note || d.reason || d.category];
        if (d.action === "return") brief.push(d.technician_id, `累计 ${d.return_count} 次`);
        if (e.kind === "reassessed") brief.push(responsibilities[d.responsibility], d.repair_plan);
        if (e.kind === "assign_ticket") brief.push(d.technician_id);
        return [time(e.created_at), eventLabel(e), ...brief].filter(Boolean).map(esc).join(" · ");
      };
      openDialog(`<h2>工单记录</h2>${audit.archive_pending?"<p>文件待同步，以下为 SQLite 记录。</p>":""}
        ${render("对话",audit.conversation,m=>`${time(m.created_at)} · ${esc(m.role)} · ${esc(m.content)}`)}
        ${render("责任评估",audit.assessments,a=>`v${a.version} · ${time(a.created_at)} · ${esc(responsibilities[a.current_responsibility])} · ${esc(a.assessment_summary)}`)}
        ${render("报价版本",audit.quotes,q=>`${esc(q.quote_type)} v${q.version} · ${esc(quoteStatuses[q.status])} · ${yuan(q.total_amount_cents)}`)}
        ${render("操作事件",audit.events,auditEvent)}
        <div class="dialog-actions"><button class="button secondary" data-close>返回</button>${state.role==="admin"?'<button class="button primary" id="export-audit">导出 JSON</button>':""}</div>`);
      $("#export-audit")?.addEventListener("click",() => {
        const url=URL.createObjectURL(new Blob([JSON.stringify(audit,null,2)],{type:"application/json"}));
        const a=document.createElement("a");a.href=url;a.download=b.dataset.audit+".json";a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);
      });
    } catch(e) {toast(e.message);}
  });
}

export {assetWarranty,bindV2,incidentsPanel,photoURL,quoteCards,queuePanel,ticketFacts,uploadControls,uploadPhoto};
