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
const stages = {
  started: "接收任务", layer1_pass: "第一层 · 规则检查通过", layer2_pass: "第二层 · 语义检查通过",
  planning: "模型规划", validated: "工具参数校验通过", auto_allowed: "只读操作自动放行",
  approved: "用户批准", write_intent: "消费审批并记录写入意图", succeeded: "工具执行成功",
  answered: "返回结果", pending_restored: "已恢复待审批请求", memory_rejected: "记忆安全门禁拦截"
};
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
    throw new Error("请从本机回环地址打开，或使用 Render 为 Mock Demo 分配的 HTTPS 地址。真实模型仅限本机访问。");
  }
  if (!response.ok) throw new Error(({401:"会话或配对码无效，请重新连接。",403:"请求来源不受信任。",409:"状态已更新，请刷新页面。",429:"服务繁忙，请稍后再试。"})[response.status] || "请求失败，请检查服务。");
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
function render({session:s,audit:events}) {
  session = s;
  const [label,color] = statuses[s.status];
  byId("status").textContent = s.reason === "rejected" ? "已拒绝" : label;
  byId("status").className = color;
  byId("timeline").replaceChildren();
  for (const e of events) {
    if (e.event_type === "attempt" || e.event_type === "session") continue;
    let title = stages[e.reason_code];
    if (e.event_type === "approval" && e.reason_code === "requested") title = "请求人工审批";
    if (e.reason_code === "rejected" && e.event_type === "terminal") title = "用户拒绝写入";
    if (!title && (e.event_type === "terminal" || e.event_type === "task")) title = label;
    if (title) stage(title,e.reason_code,e.outcome === "waiting" ? "warn" : e.outcome === "ok" ? "ok" : "stop");
  }
  const newApproval = s.approval && byId("approval").hidden;
  byId("approval").hidden = !s.approval;
  if (s.approval) {
    const a = s.approval;
    byId("args").textContent = a.tool+"\n"+JSON.stringify(a.args,null,2)+"\nSHA-256  "+a.args_digest;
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
  byId("mode").textContent = config.mode;
  byId("connect").hidden = config.authenticated;
  byId("hint").textContent = config.mode === "Real LLM" ? "请求将发送给模型服务商，可能产生费用。" : "点击场景立即运行，也可以在下方自定义任务。";
  byId("prompt").value = config.presets.read;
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
for (const [name,code] of [["输入安全检查","Prompt Guard"],["模型规划","Planner"],["工具与权限校验","Policy"],["任务结果","Result"]]) stage(name,code);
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
