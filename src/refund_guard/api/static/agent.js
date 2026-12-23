let feed = null,
  activeThread = sessionStorage.getItem("rg-thread"),
  agentVersion = 0;
function closeStream() {
  agentVersion++;
  feed?.close();
  feed = null;
}
const agentPhase = {
  running: "正在处理",
  chat: "对话中",
  confirm: "待确认",
  cancelled: "已取消",
  review: "待审批",
  done: "已结束",
};
const labels = {
  synthesize: "引用政策作答",
  evidence: "返回原文",
  get_order: "订单核验",
  get_shipment: "物流查询",
  search_policy: "检索退款政策",
  assess_risk: "评估风险",
  get_ticket: "查询工单",
  order_agent: "订单助手",
  progress_agent: "进度助手",
  policy_agent: "政策助手",
};
const agentModel = {
  openai: "OpenAI",
  mlx: "Qwen3 · 本机",
  deepseek: "DeepSeek",
  qwen: "通义千问",
  compatible: "自定义模型",
  rules: "规则模式",
};
function drawTrace(events) {
  const tools = events.filter((e) => e.kind === "tool.finished");
  const decisions = events.filter((e) => e.kind === "model.choice");
  const tokens = decisions
    .filter((e) => e.data.tokens != null)
    .map((e) => e.data.tokens);
  const runs = events.filter((e) => e.kind.startsWith("run."));
  const route = events.findLast((e) => e.kind === "agent.route");
  const policies = tools.findLast((e) => e.data.name === "search_policy")?.data;
  const recent = events.findLast((e) => e.kind === "user.message")?.seq || 0;
  const details = events.filter(
    (e) =>
      e.seq >= recent &&
      ["model.choice", "tool.finished", "agent.route"].includes(e.kind),
  );
  $("#trace").innerHTML =
    `<h3>执行记录</h3><div class="traceNumbers"><span><b>${tools.length}</b>工具调用</span><span><b>${tokens.length ? tokens.reduce((s, t) => s + t, 0) : "—"}</b>Tokens</span><span><b>${runs.length ? (runs.at(-1).data.ms / 1000).toFixed(1) + "s" : "—"}</b>上轮耗时</span></div>
 <small>本轮路径 ${route ? " · " + labels[route.data.agent] : ""}</small>
 ${details.length ? details.map(({ kind, data: d }) => (kind === "tool.finished" ? `<details><summary>${icon("circle-check")} ${labels[d.name]} · ${d.ms} ms</summary><pre>${esc(JSON.stringify(d.result, null, 2))}</pre></details>` : kind === "model.choice" ? `<p class="choice">${icon("sparkles")} ${d.role}选择 · ${esc(labels[d.action] || d.action)}${d.fallback ? "（模型不可用，已按规则选择）" : ""}</p>` : `<p class="choice">实际路由 · ${labels[d.agent]}</p>`)).join("") : "<p>发送消息后可查看工具选择、耗时和返回的依据。</p>"}
 <hr><h3>最近检索的政策</h3>${policies ? `<p>${esc(policies.retrieval)}</p>${policies.result.map(policy).join("") || "未找到相关条款"}` : "<p>查询政策或申请退款时显示原文及版本。</p>"}`;
}
let threads = [],
  assistantInfo,
  historyVersion = 0;
function gotoThread(id) {
  toggleMenu(false);
  dialog.close();
  activeThread = id;
  if (id) sessionStorage.setItem("rg-thread", id);
  else sessionStorage.removeItem("rg-thread");
  if (page !== "agent") location.hash = "agent";
  else loadThread(id).catch(error);
}
function threadLinks(list) {
  return list
    .map(
      (t) =>
        `<button data-thread="${esc(t.id)}" class="bare thread ${t.id === activeThread && page === "agent" ? "selected" : ""}">${icon("message-square")}<span>${esc(t.title)}</span>${["confirm", "review"].includes(t.phase) ? `<small>${agentPhase[t.phase]}</small>` : ""}</button>`,
    )
    .join("");
}
function paintHistory() {
  $("#sessions").innerHTML =
    threadLinks(threads.slice(0, 12)) ||
    "<p>开始对话后，可在这里继续处理。</p>";
}
async function refreshHistory() {
  const n = ++historyVersion;
  const info = await api("agent/threads");
  if (n === historyVersion) {
    threads = info.threads;
    paintHistory();
  }
}
function historyDialog() {
  toggleMenu(false);
  openModal(
    "历史对话",
    '<label><input type="search" placeholder="搜索对话或工单号" aria-label="搜索对话"></label><div id="allThreads"></div>',
  );
  const input = $("dialog input");
  input.oninput = () => {
    const list = threads.filter((t) =>
      (t.title + " " + (t.ticket || ""))
        .toLowerCase()
        .includes(input.value.toLowerCase().trim()),
    );
    $("#allThreads").innerHTML = threadLinks(list) || "<p>没有匹配的对话</p>";
  };
  input.oninput();
  input.focus();
}
document.addEventListener("click", (e) => {
  const b = e.target.closest("[data-thread]");
  if (b) gotoThread(b.dataset.thread);
});
function showAgent(info) {
  historyVersion++;
  assistantInfo = info;
  threads = info.threads;
  if (!threads.some((t) => t.id === activeThread)) activeThread = null;
  $("#newThread").onclick = () => gotoThread(null);
  loadThread(activeThread).catch(error);
}
function welcome() {
  return `<div class="greeting">
 <img class="mascot" src="/static/assistant.svg" alt="">
 <h1>你好，今天需要什么帮助？</h1>
 <p>我可以帮你查订单、办退款，也可以解答售后问题。</p>
 <div class="quick">
 ${[
   ["refund", "rotate-ccw", "申请退款", "选择订单，填写退款信息"],
   ["track", "truck", "查询物流", "查看配送进度与可退金额"],
   ["policy", "book-open", "了解退款政策", "查询期限和凭证要求"],
 ]
   .map(
     ([id, ico, title, sub]) =>
       `<button data-quick="${id}" class="task"><i>${icon(ico)}</i><span><b>${title}</b><small>${sub}</small></span>${icon("arrow-up-right")}</button>`,
   )
   .join("")}
 </div></div>`;
}
function orderPicker(mode, select) {
  openModal(
    mode === "refund" ? "选择要退款的订单" : "选择订单",
    `<form class="pickerSearch"><div class="search">${icon("search")}<input type="search" placeholder="输入订单号或用户 ID" aria-label="搜索订单"></div><button>查询</button></form><div id="pickList"></div>`,
  );
  const list = $("#pickList"),
    input = $(".pickerSearch input");
  let p = 1,
    q = "",
    version = 0;
  async function load() {
    const ver = ++version;
    list.innerHTML = "<p>正在查询订单…</p>";
    try {
      const data = await api("orders?" + new URLSearchParams({ page: p, q }));
      if (ver !== version || !list.isConnected) return;
      list.innerHTML =
        data.items
          .map((o, i) => {
            const amount = o.paid - o.refunded,
              blocked =
                mode === "refund" &&
                !o.active_ticket &&
                (o.status === "CANCELLED" || !amount);
            return `<button class="pickOrder" data-order="${i}" ${blocked ? "disabled" : ""}><i>${icon("package")}</i><span><b>${esc(o.id)}</b><small>${cats[o.category]} · ${ships[o.shipment] || "暂无物流"} · ${esc(o.user)}</small></span><strong>${mode === "refund" && o.active_ticket ? "查看进度" : blocked ? "不可退款" : "可退 " + money(amount)}</strong>${icon("chevron-right")}</button>`;
          })
          .join("") || '<div class="empty">没找到订单，请核对订单号。</div>';
      list.insertAdjacentHTML(
        "beforeend",
        `<div class="pager"><button id="back" ${p === 1 ? "disabled" : ""}>上一页</button>第 ${p} / ${Math.max(1, Math.ceil(data.total / 10))} 页<button id="more" ${p * 10 >= data.total ? "disabled" : ""}>下一页</button></div>`,
      );
      list.querySelectorAll("[data-order]").forEach(
        (b) =>
          (b.onclick = () => {
            const o = data.items[b.dataset.order];
            dialog.close();
            if (mode === "refund" && o.active_ticket)
              openTicket(o.active_ticket);
            else select(o);
          }),
      );
      $("#back").onclick = () => {
        p--;
        load();
      };
      $("#more").onclick = () => {
        p++;
        load();
      };
      dialog.scrollTop = 0;
    } catch (e) {
      list.textContent = e.message;
    }
  }
  $(".pickerSearch").onsubmit = (e) => {
    e.preventDefault();
    q = input.value.trim();
    p = 1;
    load();
  };
  input.onsearch = () => input.form.requestSubmit();
  input.focus();
  load();
}
function renderDraft(t) {
  const d = t.draft,
    a = d.application,
    fact = {
      general: a.intact ? "包装完整" : "未确认包装完整",
      fresh: a.photo ? "已核验照片" : "未核验照片",
      digital: a.activated ? "已激活" : "未激活",
      custom: a.issue,
    }[d.category];
  return `<section class="draft"><div class="links"><h3>请确认退款申请</h3><span class="pill warn">尚未提交</span></div>
 <div class="sums"><span>申请退款<b>${money(a.amount_cents)}</b></span><span>退款后可退余额<b>${money(d.available - a.amount_cents)}</b></span></div>
 <p>${esc(d.order_id)} · ${cats[d.category]} · ${ships[d.shipment] || "物流未知"} · ${esc(fact)}</p><p>申请说明　${esc(a.reason)}</p>
 <details><summary>审批提示与政策依据</summary><p>${esc(d.risks.join("，") || "常规复核")}</p>${d.policies.map(policy).join("")}</details>
 <div class="actions"><button id="discard">取消申请</button><button id="change">修改金额</button><button id="submitDraft" class="primary">提交审核</button></div></section>`;
}
async function loadThread(id) {
  closeStream();
  const epoch = agentVersion;
  paintHistory();
  $("#traceButton").hidden = true;
  panel.innerHTML = '<div class="empty">正在打开对话…</div>';
  let t;
  try {
    t = id
      ? await api("agent/threads/" + id)
      : { revision: 0, phase: "chat", events: [] };
  } catch (ex) {
    if (epoch !== agentVersion) return;
    panel.innerHTML = `<div class="empty">${icon("messages-square")}<h2>无法打开这段对话</h2><p>${esc(ex.message)}</p><button id="reloadThread">重新加载</button></div>`;
    $("#reloadThread").onclick = () => gotoThread(id);
    return;
  }
  if (epoch !== agentVersion) return;
  if (id) {
    threads = [t, ...threads.filter((v) => v.id !== id)].sort((a, b) =>
      b.updated.localeCompare(a.updated),
    );
    paintHistory();
  }
  const events = t.events,
    newChat = !events.length;
  panel.innerHTML = `<div class="talk ${newChat ? "welcome" : "conversation"}"><div id="messages" aria-live="polite"></div><div id="composer"></div></div>`;
  const log = $("#messages"),
    box = $("#composer");
  $("#traceButton").hidden = newChat;
  $("#traceButton").onclick = () => {
    openModal(
      "对话详情",
      `<p>${esc(agentModel[assistantInfo.provider] || assistantInfo.provider)} · ${assistantInfo.semantic ? "语义检索与重排" : "本地检索"}</p><div id="trace"></div>`,
    );
    drawTrace(events);
  };
  function draw() {
    const atBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 100;
    let partial = "",
      working = "";
    const turns = events
      .map(({ kind, data: d }) => {
        if (kind === "user.message") {
          partial = "";
          return `<div class="mine bubble">${esc(d.text)}</div>`;
        }
        if (kind.startsWith("run.")) {
          partial = "";
          working = "";
          return `<div class="bot"><img src="/static/logo.svg" alt="助手"><div class="bubble ${kind === "run.failed" ? "error" : ""}">${esc(d.reply)}</div></div>`;
        }
        if (kind === "answer.delta")
          partial = partial.slice(0, d.offset) + d.text;
        if (kind === "tool.started") working = labels[d.name];
        if (kind === "tool.finished") working = "整理结果";
        return "";
      })
      .join("");
    log.innerHTML = turns || welcome();
    if (t.phase === "running")
      log.insertAdjacentHTML(
        "beforeend",
        `<div class="bubble working">${esc(partial || working || "正在处理")} …</div>`,
      );
    if (t.phase === "confirm" && t.draft) {
      log.insertAdjacentHTML("beforeend", renderDraft(t));
      $("#discard").onclick = () => send("cancel");
      $("#submitDraft").onclick = () => send("submit");
      $("#change").onclick = () => {
        openModal(
          "修改退款金额",
          `<form><label>金额（元）<input name="amount" type="number" min=".01" max="${t.draft.available / 100}" step=".01" required value="${t.draft.application.amount_cents / 100}"></label><p>本单可退 ${money(t.draft.available)}</p><div class="actions"><button class="primary">更新草稿</button></div></form>`,
        );
        const f = $("dialog form");
        f.amount.focus();
        f.amount.select();
        f.onsubmit = (e) => {
          e.preventDefault();
          dialog.close();
          send(null, "改成 " + f.amount.value + " 元");
        };
      };
    }
    if (t.ticket) {
      log.insertAdjacentHTML(
        "beforeend",
        `<div class="block links"><span>工单 ${esc(t.ticket)}</span><button class="link" id="toTicket">查看工单 ${icon("arrow-right")}</button></div>`,
      );
      $("#toTicket").onclick = () => {
        targetTicket = t.ticket;
        ticketStatus = "";
        ticketQuery = "";
        location.hash = "tickets";
      };
    }
    if ($("#trace")) drawTrace(events);
    if (atBottom && !newChat) log.scrollTop = log.scrollHeight;
  }
  function alertAction(message, label, action) {
    const node = document.createElement("div");
    node.className = "retryBar";
    node.setAttribute("role", "alert");
    node.innerHTML = `<span>${esc(message)}</span><button class="link" type="button">${esc(label)}</button>`;
    node.querySelector("button").onclick = action;
    box.querySelector(".retryBar")?.remove();
    box.prepend(node);
  }
  async function send(choice, text, draft, messageId = crypto.randomUUID()) {
    if (t.phase === "running" || epoch !== agentVersion) return;
    box.querySelector(".retryBar")?.remove();
    const old = t.phase;
    t.phase = "running";
    const buttons = panel.querySelectorAll("button");
    buttons.forEach((b) => (b.disabled = true));
    try {
      if (!id) {
        const created = await api("agent/threads", {});
        if (epoch !== agentVersion) return;
        activeThread = id = created.id;
        sessionStorage.setItem("rg-thread", id);
      }
      const data = {
        expected_revision: t.revision,
        client_message_id: messageId,
      };
      if (choice)
        Object.assign(data, {
          choice,
          digest: t.digest,
          interrupt_id: t.interrupt_id,
        });
      else if (draft) data.draft = draft;
      else data.text = text;
      await api(
        "agent/threads/" + id + (choice ? "/confirm" : "/messages"),
        data,
      );
      if (epoch === agentVersion) await loadThread(id);
    } catch (ex) {
      buttons.forEach((b) => (b.disabled = false));
      t.phase = old;
      if (epoch !== agentVersion) return;
      if (ex.status === 409) {
        alertAction("这段对话已有更新，请先核对最新进度。", "查看进度", () =>
          gotoThread(id),
        );
      } else {
        alertAction(ex.message, "重新发送", () =>
          send(choice, text, draft, messageId),
        );
      }
    }
  }
  box.innerHTML = ["chat", "confirm"].includes(t.phase)
    ? `<form class="compose"><textarea id="question" required maxlength="500" rows="2" aria-label="消息" placeholder="${t.phase === "confirm" ? "告诉我想修改的内容…" : "描述你的问题，或从下方选择订单…"}"></textarea>
 <div class="links"><div class="row"><button id="pick" type="button">${icon("package")}选择订单</button><select id="preference" aria-label="回复偏好"><option value="简洁">简洁回复</option><option value="详细">详细回复</option></select></div><button class="primary" aria-label="发送消息" title="发送消息（Enter）" id="send">${icon("arrow-up")}</button></div></form><small>此处为模拟售后服务，提交申请后需人工审核。</small>`
    : `<div class="links"><small>${t.phase === "review" ? "已提交审核，处理结果会自动更新。" : agentPhase[t.phase]}</small>${t.phase === "running" ? "" : '<button class="link" id="again">开始新对话</button>'}</div>`;
  if ($("#again")) $("#again").onclick = () => gotoThread(null);
  const q = $("#question");
  if (q) {
    $("#preference").value = assistantInfo.style;
    $("#preference").onchange = async (e) => {
      try {
        assistantInfo.style = (
          await api("agent/preferences", { style: e.target.value })
        ).style;
        notify("已保存回复偏好");
      } catch (ex) {
        error(ex);
      }
    };
    q.onkeydown = (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        q.form.requestSubmit();
      }
    };
    q.form.onsubmit = (e) => {
      e.preventDefault();
      if (q.value.trim()) send(null, q.value.trim());
      else q.focus();
    };
    $("#pick").onclick = () =>
      orderPicker("pick", (o) => {
        q.value =
          (o.id + " " + q.value.replace(/ORD-\d+/gi, "").trim()).trimEnd() +
          " ";
        q.focus();
      });
  }
  draw();
  log.querySelectorAll("[data-quick]").forEach(
    (b) =>
      (b.onclick = () => {
        const mode = b.dataset.quick;
        if (mode === "policy") {
          openModal(
            "想了解哪类商品？",
            `<p>选择一个问题，助手会查找对应的退款规定。</p>${["普通商品签收后多久可以退？", "生鲜变质需要什么凭证？", "数字商品激活后能退吗？", "定制商品错发可以退款吗？"].map((text) => `<button class="policyOption">${text}${icon("arrow-up-right")}</button>`).join("")}`,
          );
          dialog.querySelectorAll(".policyOption").forEach(
            (el) =>
              (el.onclick = () => {
                dialog.close();
                send(null, el.textContent.trim());
              }),
          );
        } else
          orderPicker(mode, (o) => {
            if (mode === "refund")
              orderForm(o, (draft) => send(null, null, draft));
            else send(null, "查询 " + o.id + " 的物流和可退金额");
          });
      }),
  );
  if (!id || !["running", "review"].includes(t.phase)) return;
  feed = new EventSource(
    `/api/v1/agent/threads/${id}/events?after=${events.at(-1)?.seq || 0}`,
  );
  feed.onerror = () => {
    if (epoch !== agentVersion) return;
    alertAction("连接中断，正在尝试恢复。", "刷新进度", () => gotoThread(id));
  };
  feed.onopen = () => {
    if (epoch === agentVersion) box.querySelector(".retryBar")?.remove();
  };
  feed.onmessage = (e) => {
    if (epoch !== agentVersion) return;
    const item = JSON.parse(e.data);
    if (item.seq <= (events.at(-1)?.seq || 0)) return;
    events.push(item);
    if (item.kind.startsWith("run.")) {
      loadThread(id).catch(error);
      return;
    }
    draw();
  };
}
document.addEventListener(
  "DOMContentLoaded",
  () => ($("#history").onclick = historyDialog),
);
