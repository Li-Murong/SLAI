import { incidentsPanel, queuePanel } from "./v2.js";
import { $, icon, esc, activeStates, state, toast, dateValue, time, displayStatus, badge, fault, empty, eventLabel, pageHeading } from "./core.js";

function filteredTickets() {
  const cutoff = state.period === "all" ? 0 : Date.now() - Number(state.period) * 86400000;
  return state.data.tickets.filter(t => (state.status === "all" || displayStatus(t.status) === state.status) && +dateValue(t.created_at) >= cutoff && `${t.id} ${t.device_id || ""} ${t.unit_id} ${fault(t)} ${t.detail || ""} ${t.technician_name || ""}`.toLowerCase().includes(state.search.toLowerCase()));
}

function reviewQueue() {
  const pending = state.data.reviews.filter(r => r.status === "PENDING");
  const historical = state.data.reviews.filter(r => r.status === "DISPATCHED" && state.data.tickets.some(
    t => t.id === r.ticket_id && t.manual_dispatch && t.status === "RESOLVED" && t.completed_at && !t.closure_code
  ));
  const inField = state.data.tickets.filter(t => t.manual_dispatch && t.human_control && t.queue &&
    !pending.some(r => r.ticket_id === t.id));
  const returned = new Set(state.data.tickets.filter(t => t.return_count).map(t => t.id));
  return `<section class="panel records-panel"><div class="panel-header"><h2>人工处理中心</h2><span class="count">${pending.length + historical.length}</span></div>
    ${pending.length ? pending.map(r => `<article class="review-item"><strong>${r.urgent ? "紧急 · " : ""}${returned.has(r.ticket_id) ? "退单工单 · " : ""}${esc(r.unit_id || "房间待核对")} · ${esc(r.reason)}</strong>
    <p>${esc(r.original_text || r.detail)}</p><small>${time(r.created_at)} · ${esc(r.id)}</small>
    <button class="button secondary compact" data-review="${esc(r.id)}">处理事项</button></article>`).join("") : historical.length ? "" : '<p class="review-item">当前没有待复核事项</p>'}
    ${historical.map(r => `<article class="review-item"><strong>${esc(r.unit_id)} 房 · 历史完工结果待复核</strong>
      <p>${esc(r.ticket_id)}</p><button class="button secondary compact" data-receive-result="${esc(r.id)}">接收并复核完工结果</button></article>`).join("")}
    ${inField.length ? `<details><summary>已人工派单 · 等待师傅反馈（${inField.length}）</summary>
      ${inField.map(t => `<article class="review-item"><strong>${esc(t.unit_id)} 房 · ${esc(t.technician_name)}</strong>
        <p>${esc(t.repair_content || "尚未提交现场结果")}</p><button class="text-button" data-detail="${esc(t.id)}">查看工单</button></article>`).join("")}</details>` : ""}</section>`;
}

function adminPage() {
  const all = state.data.tickets, active = all.filter(t => activeStates.includes(t.status)), resolved = all.filter(t => t.status === "RESOLVED");
  const statuses = Object.entries(state.data.statuses).filter(([key]) => displayStatus(key) === key);
  const completed = all.filter(ticket => displayStatus(ticket.status) === "RESOLVED").length;
  const durations = resolved.filter(t => t.started_at && t.completed_at).map(t => (+dateValue(t.completed_at) - +dateValue(t.started_at)) / 60000);
  const average = durations.length ? `${Math.round(durations.reduce((a, b) => a + b, 0) / durations.length)}<small>分钟</small>` : "—";
  return `${pageHeading("EVERY RESPONSE COUNTS", "每一次响应，都有迹可循。", "从报修到完成，掌握服务全貌与每一处细节。", `<button class="button secondary" id="refresh">${icon("refresh")} 刷新数据</button>`) }
    <div class="metrics">${[["累计报修工单", all.length, "file", "全部已登记工单"], ["正在处理", active.length, "clock", "含待派单、待接单和维修中"], ["已完成工单", completed, "check", "包含维修完成与主动结单"], ["平均维修用时", average, "wrench", "按有开工及完工时间的工单计算"]].map(([label, value, glyph, note]) => `<section class="panel metric"><div><span>${label}</span><span class="metric-icon">${icon(glyph)}</span></div><strong>${value}</strong><p>${note}</p></section>`).join("")}</div>
    ${reviewQueue()}${incidentsPanel()}<section class="v2-section"><h2>维修资源总览</h2>${state.data.technicians.map(queuePanel).join("")}</section><div class="analytics-row"><section class="panel trend-panel"><div class="panel-header"><h2>报修趋势</h2><span class="subtle">近 7 天 · 新增工单</span></div>${trend()}</section><section class="panel distribution-panel"><div class="panel-header"><h2>工单状态分布</h2><span class="subtle">共 ${all.length} 单</span></div><div class="distribution">${statuses.map(([key, name]) => { const count = all.filter(t => displayStatus(t.status) === key).length; return `<div class="distribution-row"><span><i class="status-dot ${key.toLowerCase()}"></i>${name}</span><div class="distribution-track"><i class="${key.toLowerCase()}" style="width:${all.length ? count / all.length * 100 : 0}%"></i></div><strong>${count}</strong></div>`; }).join("")}</div></section></div>
    <section class="panel records-panel"><div class="panel-header"><div class="tabs admin-tabs"><button data-admin-tab="tickets" class="${state.adminTab === "tickets" ? "selected" : ""}">工单记录 <span>${all.length}</span></button><button data-admin-tab="events" class="${state.adminTab === "events" ? "selected" : ""}">操作日志 <span>${state.data.events.length}</span></button></div>${state.adminTab === "tickets" ? `<button class="button secondary compact" id="export">${icon("download")} 导出 CSV</button>` : `<span class="subtle">含安全升级与退单记录</span>`}</div>${state.adminTab === "tickets" ? `<div class="table-filters"><label class="search-box">${icon("search")}<input id="admin-search" value="${esc(state.search)}" placeholder="搜索工单号、资产编号、房号或人员" aria-label="搜索工单"></label><select id="status-filter" aria-label="工单状态"><option value="all">全部状态</option>${statuses.map(([key, name]) => `<option value="${key}" ${state.status === key ? "selected" : ""}>${name}</option>`).join("")}</select><select id="period-filter" aria-label="报修时间范围">${[["all", "全部时间"], ["7", "近 7 天"], ["30", "近 30 天"]].map(([key, name]) => `<option value="${key}" ${state.period === key ? "selected" : ""}>${name}</option>`).join("")}</select></div><div id="table-area">${ticketTable()}</div>` : eventTable()}</section>`;
}

function trend() {
  const days = Array.from({length: 7}, (_, i) => {const date = new Date(); date.setDate(date.getDate() - 6 + i); return date;});
  const counts = days.map(date => state.data.tickets.filter(t => dateValue(t.created_at)?.toDateString() === date.toDateString()).length);
  const max = Math.max(1, ...counts);
  return `<div class="bar-chart" role="img" aria-label="近七天报修数：${days.map((d, i) => `${d.getMonth() + 1}月${d.getDate()}日${counts[i]}单`).join("，")}">${days.map((date, i) => `<div class="bar-column"><span>${counts[i]}</span><div class="bar-track"><i style="height:${counts[i] / max * 100}%" class="${i === 6 ? "today" : ""}"></i></div><small>${date.getMonth() + 1}/${date.getDate()}${i === 6 ? " 今天" : ""}</small></div>`).join("")}</div>`;
}

function ticketTable() {
  const list = filteredTickets();
  return `<div class="table-scroll"><table><thead><tr><th>工单 / 故障</th><th>报修房号</th><th>维修人员</th><th>工单状态</th><th>报修时间</th><th>结单时间</th><th>操作</th></tr></thead><tbody>${list.map(t => `<tr><td><strong>${esc(fault(t))}</strong><small class="mono">${esc(t.id)}</small></td><td>${esc(t.region)} · ${esc(t.unit_id)}</td><td>${esc(t.technician_name || "待分配")}</td><td>${badge(t.status)}</td><td>${time(t.created_at, true)}</td><td>${time(t.completed_at || t.closed_at, true)}</td><td><button class="text-button" data-detail="${esc(t.id)}">详情 ${icon("arrow")}</button></td></tr>`).join("")}</tbody></table></div>${list.length ? "" : empty("没有符合条件的工单", "尝试调整筛选条件，或前往住户端发起报修。", "search")}<div class="table-bottom">共 ${list.length} 条记录<span>数据来自本地 SQLite · 每 10 秒同步</span></div>`;
}

function eventTable() {
  return `<div class="table-scroll"><table><thead><tr><th>操作时间</th><th>操作事项</th><th>关联工单 / 会话</th><th>记录详情</th></tr></thead><tbody>${[...state.data.events].reverse().map(e => `<tr><td>${time(e.created_at)}</td><td><strong>${esc(eventLabel(e))}</strong></td><td class="mono">${esc(e.ticket_id || e.request_id)}</td><td class="event-detail">${esc(e.detail.note || e.detail.reason || (e.detail.rule ? `风险规则 ${e.detail.rule} · 房号 ${e.detail.unit_id || "未提供"}` : `${state.data.statuses[e.detail.old] || ""} → ${state.data.statuses[e.detail.new || e.detail.status] || "已记录"}`))}${e.detail.completed_at ? `<small>完成于 ${time(e.detail.completed_at)}</small>` : ""}</td></tr>`).join("")}</tbody></table></div>${state.data.events.length ? "" : empty("还没有操作记录", "报修、派单和维修操作都会自动记录。")}`;
}

function exportCSV() {
  const list = filteredTickets();
  const rows = [["工单编号", "房号", "资产编号", "故障", "用户描述", "状态", "维修人员", "报修时间", "开工时间", "完成时间", "结束时间", "维修记录"], ...list.map(t => [t.id, t.unit_id, t.device_id, fault(t), t.detail, state.data.statuses[displayStatus(t.status)], t.technician_name, time(t.created_at), time(t.started_at), time(t.completed_at), time(t.closed_at), t.repair_content])];
  const csv = rows.map(row => row.map(value => { let text = String(value ?? ""); if (/^[=+\-@\t\r\n]/.test(text.trimStart())) text = "'" + text; return `"${text.replace(/"/g, '""')}"`; }).join(",")).join("\r\n");
  const url = URL.createObjectURL(new Blob(["\uFEFF", csv], {type:"text/csv;charset=utf-8"}));
  const link = document.createElement("a"); link.href = url; link.download = "SLAI-工单记录.csv"; link.click(); setTimeout(() => URL.revokeObjectURL(url), 1000);
  toast(`已导出 ${list.length} 条筛选记录`);
}

export { filteredTickets, adminPage, trend, ticketTable, eventTable, exportCSV };
