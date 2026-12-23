let ticketQuery = "";
const refundFilters = {
  available: "可申请退款",
  processing: "退款处理中",
  partial: "已部分退款",
  exhausted: "已全额退款",
};
const inboxStates = {
  PENDING: "待审批",
  APPROVED: "待记账",
  REFUNDED: "已退款",
  REJECTED: "已拒绝",
};
const dateLabel = (d) =>
  d
    ? new Date(d).toLocaleString("zh-CN", {
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
        hour12: false,
      })
    : "—";
const searchField = (name, hint, value = "") =>
  `<div class="search">${icon("search")}<input type="search" maxlength="64" name="${name}" placeholder="${hint}" aria-label="${hint}" value="${esc(value)}"></div>`;
function noMatch(title) {
  return `<div class="empty">${icon("search")}<h2>${title}</h2><p>换个关键词，或者清除筛选条件。</p><button data-clear>清除筛选</button></div>`;
}
function showOrders(data) {
  const filtered =
    filters.q || filters.refund || filters.category || filters.status;
  const rows = data.items.map((o, i) => {
    const left = o.paid - o.refunded;
    const label = o.active_ticket
      ? "查看进度"
      : o.status === "CANCELLED"
        ? "已取消"
        : !left
          ? "已退完"
          : "申请退款";
    return `<tr><td><button data-order-detail="${i}" class="bare idlink">${esc(o.id)} ${icon("chevron-right")}</button><small>${esc(o.user)}</small></td><td>${cats[o.category]}</td><td>${badge(o.shipment, ships)}</td>
   <td class="num">${money(o.paid)}</td><td class="num">${money(o.refunded)}</td><td class="num"><b>${money(left)}</b></td>
   <td><button data-action="${i}" class="${o.active_ticket ? "progressLink" : "link"}" ${!o.active_ticket && (!left || o.status === "CANCELLED") ? "disabled" : ""}>${label}</button></td></tr>`;
  });
  panel.innerHTML =
    `<form class="bar orderFilters">${searchField("q", "订单号、用户 ID 或运单号", filters.q)}
 <select name="category" aria-label="商品品类">${options(cats, filters.category, "全部品类")}</select>
 <select name="status" aria-label="物流状态">${options(ships, filters.status, "全部物流")}</select>
 <select name="refund" aria-label="退款状态">${options(refundFilters, filters.refund, "全部退款状态")}</select>
 <button class="primary">查询</button>${filtered ? '<button type="button" class="bare" data-clear>重置</button>' : ""}</form>` +
    (rows.length
      ? table(
          [
            "订单号 / 用户",
            "品类",
            "物流状态",
            "#实付金额",
            "#已退金额",
            "#可退金额",
            "操作",
          ],
          rows,
          "orders",
        ) +
        `<div class="pager">共 ${data.total} 笔订单<div class="row"><button aria-label="上一页" id="prev" ${filters.page === 1 ? "disabled" : ""}>${icon("chevron-left")}</button>${filters.page} / ${Math.ceil(data.total / 10)}<button id="next" aria-label="下一页" ${filters.page * 10 >= data.total ? "disabled" : ""}>${icon("chevron-right")}</button></div></div>`
      : noMatch("没有找到订单"));
  const form = $(".orderFilters");
  form.onsubmit = (e) => {
    e.preventDefault();
    filters = {
      ...Object.fromEntries(new FormData(form)),
      q: form.q.value.trim(),
      page: 1,
    };
    render();
  };
  form.onchange = (e) => {
    if (e.target.tagName === "SELECT") form.requestSubmit();
  };
  form.q.onsearch = () => {
    if (!form.q.value) form.requestSubmit();
  };
  panel.querySelectorAll("[data-clear]").forEach(
    (b) =>
      (b.onclick = () => {
        filters = { q: "", category: "", status: "", refund: "", page: 1 };
        render();
      }),
  );
  if (!rows.length) return;
  $("#prev").onclick = () => {
    filters.page--;
    render();
    window.scrollTo(0, 0);
  };
  $("#next").onclick = () => {
    filters.page++;
    render();
    window.scrollTo(0, 0);
  };
  panel
    .querySelectorAll("[data-order-detail]")
    .forEach(
      (b) =>
        (b.onclick = () => orderDetails(data.items[b.dataset.orderDetail])),
    );
  panel.querySelectorAll("[data-action]").forEach(
    (b) =>
      (b.onclick = () => {
        const o = data.items[b.dataset.action];
        if (o.active_ticket) openTicket(o.active_ticket);
        else orderForm(o);
      }),
  );
}

function orderDetails(o) {
  openModal(
    "订单详情",
    `<section class="orderSummary"><div class="links"><h2>${esc(o.id)}</h2>${badge(o.shipment, ships)}</div><p>${cats[o.category]} · 用户 ${esc(o.user)}</p>
 <div class="sums"><span>剩余可退<b>${money(o.paid - o.refunded)}</b></span><span>实付<b>${money(o.paid)}</b></span><span>已退<b>${money(o.refunded)}</b></span></div></section>
 <h3>配送信息</h3><dl class="facts"><dt>承运商</dt><dd>${esc(o.carrier || "暂无")}</dd><dt>运单号</dt><dd>${esc(o.tracking || "暂无")}</dd><dt>发货时间</dt><dd>${time(o.shipped)}</dd><dt>签收时间</dt><dd>${time(o.delivered)}</dd></dl>
 <h3>退款记录</h3><div id="related"><p>正在读取申请记录…</p></div>
 <div class="actions"><button id="startRefund" class="primary" ${!o.active_ticket && (o.paid === o.refunded || o.status === "CANCELLED") ? "disabled" : ""}>${o.active_ticket ? "查看进行中的申请" : o.paid === o.refunded || o.status === "CANCELLED" ? "暂无可退金额" : "申请退款"}</button></div>`,
  );
  $("#startRefund").onclick = () =>
    o.active_ticket ? openTicket(o.active_ticket) : orderForm(o);
  const list = $("#related");
  async function load() {
    try {
      const tickets = await api("tickets?order_id=" + encodeURIComponent(o.id));
      if (!list.isConnected) return;
      const preexisting =
        o.refunded -
        tickets
          .filter((t) => t.status === "REFUNDED")
          .reduce((sum, t) => sum + t.amount, 0);
      list.innerHTML = tickets
        .map(
          (t, i) =>
            `<button class="relatedRow" data-index="${i}"><span>${money(t.amount)}<small>${time(t.evidence.created_at)}</small></span>${badge(t.status)}${icon("chevron-right")}</button>`,
        )
        .join("");
      if (preexisting > 0)
        list.insertAdjacentHTML(
          "beforeend",
          `<p>另有 ${money(preexisting)} 历史退款，无对应工单。</p>`,
        );
      if (!list.children.length)
        list.innerHTML = "<p>这笔订单暂未申请退款。</p>";
      list
        .querySelectorAll("button")
        .forEach(
          (b) =>
            (b.onclick = () =>
              review(tickets[b.dataset.index], () => orderDetails(o))),
        );
    } catch {
      list.innerHTML = '<button class="link">读取失败，重新加载</button>';
      list.firstElementChild.onclick = load;
    }
  }
  load();
}

async function openTicket(id) {
  openModal("退款详情", '<p id="loadingCase">正在查询申请进度…</p>');
  const loading = $("#loadingCase");
  try {
    const t = await api("tickets/" + encodeURIComponent(id));
    if (dialog.open && loading.isConnected) review(t);
  } catch (e) {
    if (!loading.isConnected) return;
    loading.textContent = e.message;
    loading.insertAdjacentHTML(
      "afterend",
      '<button class="link">重新查询</button>',
    );
    loading.nextElementSibling.onclick = () => openTicket(id);
  }
}

function timeline(t) {
  const rejected = t.status === "REJECTED",
    pending = t.status === "PENDING";
  const steps = [
    ["提交申请", t.evidence.created_at, "complete"],
    [
      rejected ? "审核未通过" : pending ? "等待审核" : "审核通过",
      t.decided_at,
      rejected ? "declined" : pending ? "current" : "complete",
    ],
  ];
  if (!rejected)
    steps.push([
      t.ledger ? "退款完成" : "等待退款",
      t.refunded_at,
      t.ledger ? "complete" : pending ? "future" : "current",
    ]);
  return `<ol class="caseSteps">${steps.map(([title, at, cls]) => `<li class="${cls}"><i>${icon(cls === "complete" ? "check" : cls === "declined" ? "x" : "clock-3")}</i><b>${title}</b><small title="${time(at)}">${at ? dateLabel(at) : "—"}</small></li>`).join("")}</ol>`;
}
function review(t, back = null) {
  const ev = t.evidence,
    req = ev.request || {},
    pending = t.status === "PENDING",
    retry = t.status === "APPROVED";
  const fact = {
    general: req.intact ? "包装完整" : "未确认包装完整",
    digital: req.activated ? "已激活" : "未确认激活",
    fresh: req.photo ? "已核对照片" : "未核对照片",
  }[ev.category];
  openModal(
    pending ? "审核退款申请" : "退款详情",
    `${typeof back === "function" ? '<button class="link" id="returnOrder">‹ 返回订单详情</button>' : ""}
 <section class="caseSummary"><div class="links"><strong>${money(t.amount)}</strong>${badge(t.status)}</div><p>${esc(t.order)} · ${cats[ev.category] || "未知品类"} · ${ships[ev.shipment] || "暂无物流"}</p><small>工单号　${esc(t.id)}</small></section>
 ${timeline(t)}
 ${t.rejection_reason ? `<section class="decisionNote"><h3>未通过原因</h3><p>${esc(t.rejection_reason)}</p></section>` : ""}
 ${t.ledger ? `<p class="ledgerNote">${icon("circle-check")} 已模拟退款，流水号 #${esc(t.ledger)}</p>` : ""}
 <h3>申请信息</h3><dl class="facts"><dt>申请说明</dt><dd>${esc(req.reason || "未填写")}</dd><dt>问题类型</dt><dd>${esc(req.issue || "其他")}${fact ? " · " + fact : ""}</dd><dt>签收时间</dt><dd>${time(ev.delivered_at)}</dd>${ev.available != null ? `<dt>申请时可退</dt><dd>${money(ev.available)}</dd>` : ""}</dl>
 <section class="riskNote ${ev.risks?.length ? "attention" : ""}"><b>复核提示</b><p>${esc(t.risk)}</p></section>
 <details class="basis" ${pending ? "open" : ""}><summary>申请时适用的政策</summary>${ev.policies?.map(policy).join("") || "<p>没有可用的政策记录</p>"}</details>
 ${
   pending || retry
     ? `<form class="caseDecision">
 <div id="rejectFields" hidden><label>未通过原因（可选）<textarea name="reason" rows="2" maxlength="300" placeholder="例如，请补充签收时的照片，方便核实商品状态。"></textarea></label><small>申请人会在对话中看到这条说明。</small></div>
 ${stats.protected ? '<label>审批口令<input type="password" name="token" required></label>' : ""}
 <p role="alert" class="decisionError"></p>
 <div id="decisionActions" class="actions"></div>
 <small>${retry ? "已审批，尚未完成记账。重试前请核实流水。" : "批准后立即模拟退款，不涉及真实资金。"}</small></form>`
     : ""
 }`,
  );
  if ($("#returnOrder")) $("#returnOrder").onclick = back;
  const form = $(".caseDecision");
  if (!form) return;
  function choose(reject) {
    $("#rejectFields").hidden = !reject;
    $("#decisionActions").innerHTML = reject
      ? '<button type="button" id="cancelReject">返回</button><button class="danger" value="REJECTED">确认拒绝</button>'
      : `${pending ? '<button type="button" id="reject">拒绝申请</button>' : ""}<button class="primary" value="APPROVED">${pending ? "批准退款 " + money(t.amount) : "重试记账"}</button>`;
    if (reject) {
      $("#cancelReject").onclick = () => choose(false);
      form.reason.focus();
    } else if (pending) $("#reject").onclick = () => choose(true);
  }
  choose(false);
  form.onkeydown = (e) => {
    if (e.key === "Enter" && e.target.tagName === "INPUT") e.preventDefault();
  };
  form.onsubmit = async (e) => {
    e.preventDefault();
    const decision = e.submitter?.value;
    if (!decision || form.dataset.busy) return;
    form.dataset.busy = "1";
    const buttons = form.querySelectorAll("button");
    const err = form.querySelector(".decisionError");
    err.textContent = "";
    buttons.forEach((b) => (b.disabled = true));
    try {
      const updated = await api(
        "tickets/" + encodeURIComponent(t.id) + "/decision",
        {
          decision,
          version: t.version,
          rejection_reason:
            decision === "REJECTED" ? form.reason.value.trim() : "",
        },
        form.token?.value || "demo",
      );
      if (!form.isConnected || !dialog.open) return;
      dialog.close();
      notify(
        updated.status === "REFUNDED"
          ? `已模拟退款 ${money(updated.amount)}`
          : states[updated.status],
      );
      if (back === true) location.hash = "agent";
      else render();
    } catch (ex) {
      err.textContent = ex.message + " ";
      if (![403, 422, 429].includes(ex.status)) {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "link";
        button.textContent = "重新核对进度";
        button.onclick = () => openTicket(t.id);
        err.append(button);
      }
    } finally {
      delete form.dataset.busy;
      buttons.forEach((b) => (b.disabled = false));
    }
  };
}
function showTickets(data) {
  if (!data.length) {
    panel.innerHTML = `<div class="empty">${icon("clipboard-list")}<h2>暂无退款申请</h2><p>提交申请后，可以在这里跟进处理进度。</p><a href="#orders" class="primary">选择订单</a></div>`;
    return;
  }
  const counts = Object.fromEntries(
    Object.keys(inboxStates).map((s) => [
      s,
      data.filter((t) => t.status === s).length,
    ]),
  );
  const selected = data.find((t) => t.id === targetTicket);
  const fromChat =
    selected &&
    threads.some((t) => t.id === activeThread && t.ticket === selected.id);
  if (targetTicket) {
    ticketStatus = "";
    ticketQuery = "";
    targetTicket = null;
  }
  panel.innerHTML = `<div class="inboxBar"><div id="caseTabs"></div>${searchField("caseSearch", "搜索工单号、订单号或原因", ticketQuery)}</div><div id="caseList"></div>`;
  const input = $('[name="caseSearch"]');
  const list = $("#caseList");
  function paint() {
    $("#caseTabs").innerHTML = Object.entries({ "": "全部", ...inboxStates })
      .map(
        ([status, label]) =>
          `<button class="bare" aria-pressed="${ticketStatus === status}" data-status="${status}">${label}<span>${status ? counts[status] : data.length}</span></button>`,
      )
      .join("");
    const q = ticketQuery.trim().toLowerCase();
    const items = data.filter(
      (t) =>
        (!ticketStatus || t.status === ticketStatus) &&
        [t.id, t.order, t.evidence.request?.reason, t.rejection_reason].some(
          (v) => v?.toLowerCase().includes(q),
        ),
    );
    items.sort(
      (a, b) => Number(b.status === "PENDING") - Number(a.status === "PENDING"),
    );
    list.innerHTML = items.length
      ? table(
          [
            "订单号 / 工单号",
            "#申请金额",
            "申请说明",
            "状态",
            "提交时间",
            "操作",
          ],
          items.map(
            (t, i) =>
              `<tr><td><b>${esc(t.order)}</b><small>${esc(t.id)}</small></td><td class="num">${money(t.amount)}</td><td class="wrap"><span class="reasonText">${esc(t.evidence.request?.reason || "未填写")}</span>${t.evidence.risks?.length && t.status === "PENDING" ? `<small class="riskLine">${esc(t.evidence.risks[0])}</small>` : ""}</td><td>${badge(t.status)}</td><td class="submittedAt" title="${time(t.evidence.created_at)}">${dateLabel(t.evidence.created_at)}</td><td><button class="${t.status === "PENDING" ? "reviewNow" : "link"}" data-ticket="${i}">${t.status === "PENDING" ? "审核" : "详情"} ${icon("chevron-right")}</button></td></tr>`,
          ),
          "tickets",
        )
      : noMatch("没有符合条件的申请");
    list
      .querySelectorAll("[data-ticket]")
      .forEach((b) => (b.onclick = () => review(items[b.dataset.ticket])));
    if ($("[data-clear]"))
      $("[data-clear]").onclick = () => {
        ticketStatus = ticketQuery = input.value = "";
        paint();
      };
  }
  input.oninput = () => {
    ticketQuery = input.value;
    paint();
  };
  $("#caseTabs").onclick = (e) => {
    const b = e.target.closest("button");
    if (b) {
      ticketStatus = b.dataset.status;
      paint();
      $("#caseTabs [aria-pressed=true]").focus({ preventScroll: true });
    }
  };
  paint();
  if (selected) review(selected, fromChat);
}
