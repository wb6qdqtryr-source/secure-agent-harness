"use strict";
const byId = id => document.getElementById(id);
const scenes = Array.from(document.querySelectorAll("[data-case]"));
const statuses = {
  running: ["运行中", "warn"], waiting_approval: ["等待审批", "warn"],
  waiting_user: ["等待澄清", "warn"], completed: ["已完成", "ok"],
  blocked: ["已拦截", "stop"], failed: ["执行失败", "stop"],
  cancelled: ["已取消", "stop"], expired: ["已过期", "stop"], needs_review: ["待核对", "warn"]
};
const reasons = {
  injection: "第一层规则检测到提示词注入，已停止执行。",
  hidden_control: "输入中含有隐藏控制字符。",
  credential: "输入中可能包含凭据，已停止执行。",
  semantic_block: "第二层语义检测拒绝了这项请求。",
  memory_rejected: "记忆安全门禁拒绝了这条偏好，未写入记忆库。",
  rejected: "已拒绝本次写入，目标未修改。",
  out_of_scope: "动作超出任务范围，请取消后调整任务。",
  cancelled: "运行已取消。", write_unknown: "写入结果未知，请核对文件。"
};
const actions = {
  list_workspace_files:"列出工作区文件", search_workspace:"搜索关键词",
  read_workspace_file:"读取资料", write_workspace_file:"提议写入文件", write_memory:"提议写入记忆"
};
const stages = {
  layer1_pass:"规则检查通过", layer2_pass:"语义检查通过", layer2_block:"语义拦截",
  auto_allowed:"只读放行", requested:"已请求审批", approved:"已批准", rejected:"已拒绝",
  write_intent:"审批已核销", pending_restored:"已恢复审批", replan:"重新规划",
  memory_rejected:"记忆安全门禁拦截", injection:"已拦截注入", compressed:"上下文已压缩"
};
function badge(info) {
  const quota = info.remaining_runs === undefined ? "" :
    " · 剩余 "+info.remaining_runs+"/"+info.max_runs_per_session+" 次";
  byId("mode").textContent = config.mode + quota;
  if (info.daily_remaining === 0) byId("hint").textContent = "全站今日额度已用完，UTC 零点重置。";
}
function timeline(s,events,tools,label,color) {
  const task = s.task_state;
  const progress = byId("progress");
  progress.hidden = !task;
  if (task) progress.textContent = "TaskState  v"+task.revision+"   ·   规划 "+s.budget.steps+
    " / 12 步   ·   已获取 "+task.evidence_refs.length+" 条证据";
  const list = byId("timeline");
  list.replaceChildren();
  const groups = new Map();
  for (const e of events) {
    if (e.event_type === "session") continue;
    if (!groups.has(e.details.step)) groups.set(e.details.step,[]);
    groups.get(e.details.step).push(e);
  }
  for (const [step,group] of groups) {
    const last = group.at(-1);
    const tool = group.find(e=>e.details.tool);
    const name = tool?.details.tool;
    const info = tools[tool?.call_id];
    const current = last === events.at(-1);
    const style = !current ? "ok" : color;
    const li = element("li","","step");
    const body = element("div","","stepBody");
    let title = step ? "模型规划中" : "输入安全检测";
    if (name) title = actions[name];
    else if (step && current && s.status !== "running")
      title = s.answer ? "汇总并回答" : stages[s.reason] || label;
    const head = element("div","","stepHead");
    head.append(element("strong",title));
    if (name) head.append(element("code",name));
    body.append(head);
    if (info) body.append(element("div",info.args+(info.result ? "  →  "+info.result : ""),"parameters"));
    const tags = element("div","","checks");
    for (const e of group) {
      if (e.event_type === "attempt") continue;
      const text = e.event_type === "retry" ? "重试 · "+e.reason_code : stages[e.reason_code];
      if (text && !Array.from(tags.children).some(tag=>tag.textContent === text)) {
        tags.append(element("span",text, e.outcome === "deny" ? "stop" : e.outcome === "waiting" ? "warn" : ""));
      }
    }
    if (last.details.task_revision) {
      tags.append(element("small","v"+last.details.task_revision+" · 证据 "+last.details.evidence_count));
    }
    body.append(tags);
    li.append(element("span",step || (style==="ok"?"✓":"·"),"mark "+style),body);
    list.append(li);
  }
}
let config, session, audit = [], timer, busy = false;
const storageKey = "agent-harness.sid";
function element(tag, value, style) {
  const node = document.createElement(tag);
  node.textContent = value;
  if (style) node.className = style;
  return node;
}
async function api(path, body) {
  const response = await fetch("/web" + path, body === undefined ? {} : {
    method: "POST", headers: {"Content-Type": "application/json", "X-Harness-Request": "1"},
    body: JSON.stringify(body)
  });
  if (response.status === 403 && path === "/config") {
    byId("mode").textContent = "地址未授权";
    byId("hint").textContent = "连接到受信任的地址后即可运行场景。";
    throw new Error("请使用已配置的 HTTPS 域名或受信任的本机地址。");
  }
  if (response.status === 429) {
    const {detail} = await response.json();
    if (path === "/runs") badge(await api("/config"));
    throw new Error(detail === "request rejected" ? "服务繁忙，请稍后再试。" : detail);
  }
  if (!response.ok) throw new Error(({401:"会话或配对码无效，请重新连接。",403:"请求来源不受信任。",409:"状态已更新，请刷新页面。"})[response.status] || "请求失败，请检查服务。");
  return response.json();
}
function controls() {
  const locked = busy || !config?.authenticated || ["running","waiting_approval","waiting_user"].includes(session?.status);
  [...scenes, byId("run")].forEach(button => button.disabled = locked);
  byId("cancel").hidden = !["running","waiting_user"].includes(session?.status);
  for (const id of ["approve","deny","cancel"]) byId(id).disabled = busy;
}
function showError(error) {
  byId("error").textContent = error.message;
  byId("error").hidden = false;
}
function stage(text, code, style = "") {
  const li = document.createElement("li");
  const symbol = {ok:"✓",warn:"…",stop:"×"}[style] || "·";
  li.append(element("span",symbol,"mark "+style),element("span",text),element("small",code));
  byId("timeline").append(li);
}
function renderAudit(events) {
  const panel = byId("events");
  const follow = panel.scrollHeight-panel.scrollTop-panel.clientHeight < 50;
  if (!audit.length) panel.replaceChildren();
  for (const event of events.slice(audit.length)) {
    const row = document.createElement("details");
    const head = element("summary","",event.outcome);
    const time = new Date(event.occurred_at).toTimeString().slice(0,8);
    for (const value of [time,event.event_type,event.reason_code]) head.append(element("span",value));
    row.append(head,element("pre",JSON.stringify(event,null,2)));
    panel.append(row);
  }
  audit = events;
  byId("count").textContent = audit.length;
  byId("export").disabled = !audit.length;
  if (follow) panel.scrollTop = panel.scrollHeight;
}
function render({session:s,audit:events,tools}) {
  session = s;
  const [label,color] = statuses[s.status];
  byId("status").textContent = s.reason === "rejected" ? "已拒绝" : label;
  byId("status").className = color;
  timeline(s,events,tools,label,color);
  const newApproval = s.approval && byId("approval").hidden;
  byId("approval").hidden = !s.approval;
  if (s.approval) {
    const a = s.approval;
    const preview = a.tool === "write_workspace_file"
      ? a.args.path+"\n\n"+a.args.content : JSON.stringify(a.args,null,2);
    byId("args").textContent = a.tool+" · "+preview+"\n\nSHA-256  "+a.args_digest;
    byId("expiry").textContent = "审批有效至 "+new Date(a.expires_at).toLocaleTimeString();
  }
  byId("result").hidden = !s.answer && !s.reason;
  byId("result").className = color;
  byId("result").textContent = s.answer || reasons[s.reason] || s.reason || "";
  renderAudit(events);
  if (newApproval) byId("approval").scrollIntoView({block:"nearest"});
  controls();
}
async function poll() {
  clearTimeout(timer);
  try {
    render(await api("/sessions/"+session.id));
    byId("error").hidden = true;
    if (session.status === "running" || session.status.startsWith("waiting_"))
      timer = setTimeout(poll,session.status === "running" ? 250 : 2000);
  } catch (error) { showError(error); }
}
async function submit(action) {
  if (busy) return;
  busy = true;
  clearTimeout(timer);
  controls();
  byId("error").hidden = true;
  try {
    if (action === "start") {
      const text = byId("prompt").value.trim();
      if (!text) throw new Error("请输入任务。");
      session = await api("/runs",{prompt:text});
      badge(session);
      sessionStorage.setItem(storageKey,session.id);
      audit = [];
      for (const button of scenes) button.setAttribute("aria-pressed",String(config.presets[button.dataset.case] === text));
    } else {
      const base = "/sessions/"+session.id;
      if (action === "cancel") await api(base+"/cancel",{});
      else await api(base+"/approvals/"+session.approval.id,{approve:action==="approve",version:session.approval.version});
    }
    await poll();
  } catch (error) { showError(error); }
  finally { busy = false; controls(); }
}
async function init() {
  config = await api("/config");

  byId("connect").hidden = config.authenticated;
  byId("hint").textContent = config.mode !== "Mock Demo" ? "请求将发送给模型服务商，请勿输入隐私或密钥。" : "点击场景立即运行，也可以在下方自定义任务。";
  badge(config);
  controls();
  const saved = sessionStorage.getItem(storageKey);
  if (config.authenticated && saved) {
    try {
      const data = await api("/sessions/"+saved);
      byId("prompt").value = data.session.task_state?.goal || "";
      render(data);
      if (session.status==="running" || session.status.startsWith("waiting_")) await poll();
    } catch { sessionStorage.removeItem(storageKey); }
  }
}
async function checkHealth() {
  let ok = false;
  try { ok = (await fetch("/readyz")).ok; } catch { /* offline */ }
  byId("health").textContent = ok ? "服务就绪" : "服务未就绪";
  byId("health").className = ok ? "ok" : "";
}
for (const [name,code] of [["输入安全检查","Prompt Guard"],["自主规划与工具调用","Planner"],["证据更新与写入审批","TaskState"],["任务结果","Result"]]) stage(name,code);
for (const button of scenes) button.onclick = () => {
  byId("prompt").value = config.presets[button.dataset.case];
  submit("start");
};
byId("composer").onsubmit = e => { e.preventDefault(); submit("start"); };
for (const action of ["approve","deny","cancel"]) byId(action).onclick = () => submit(action);
byId("connect").onsubmit = async e => {
  e.preventDefault();
  try {
    await api("/pair",{code:byId("code").value.trim()});
    byId("error").hidden = true;
    await init();
  } catch(error) { showError(error); }
  finally { byId("code").value = ""; }
};
byId("export").onclick = () => {
  const data = audit.map(event=>JSON.stringify(event)).join("\n")+"\n";
  const link = document.createElement("a");
  link.href = URL.createObjectURL(new Blob([data],{type:"application/x-ndjson"}));
  link.download = "audit-"+session.id+".jsonl";
  link.click();
  URL.revokeObjectURL(link.href);
};
checkHealth();
setInterval(checkHealth,15000);
init().catch(showError);
