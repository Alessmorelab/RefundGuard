const $ = (s) => document.querySelector(s),
  dialog = $("dialog"),
  panel = $("#panel");
const icon = (id) =>
  `<svg aria-hidden="true"><use href="/static/icons.svg?v=4#${id}"/></svg>`;
const esc = (v) =>
  String(v ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
const money = (c) =>
  "¥" +
  (c / 100).toLocaleString("zh-CN", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });
const time = (d) =>
  d ? new Date(d).toLocaleString("zh-CN", { hour12: false }) : "—";
const cats = {
  general: "普通商品",
  fresh: "生鲜商品",
  digital: "数字商品",
  custom: "定制商品",
};
const ships = {
  DELIVERED: "已签收",
  IN_TRANSIT: "运输中",
  EXCEPTION: "物流异常",
  PENDING: "待发货",
  CANCELLED: "已取消",
};
const states = {
  PENDING: "待审批",
  APPROVED: "待记账",
  REJECTED: "已拒绝",
  REFUNDED: "已退款",
  SUBMITTED: "已提交",
};
const pages = {
  agent: ["售后助手", "messages-square", ""],
  orders: ["订单查询", "package", "点击订单号查看物流详情和历次退款记录。"],
  tickets: [
    "退款审批",
    "clipboard-list",
    "先核对申请说明和政策依据，再决定是否退款。",
  ],
  policies: ["退款政策", "book-open", "查询当前生效的退款政策与例外条款"],
  audit: ["操作记录", "history", "追踪最近 500 条申请、审批与退款记录"],
};
let page,
  stats,
  sequence = 0,
  noticeTimer,
  filters = { page: 1, q: "", category: "", status: "", refund: "" },
  ticketStatus = "";
function notify(message) {
  const box = $("#toast");
  box.textContent = message;
  box.hidden = false;
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => (box.hidden = true), 3500);
}
function error(e) {
  if (dialog.open) $(".error").textContent = e.message;
  else notify(e.message);
}
async function api(path, body, token) {
  const options = body
    ? {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      }
    : {};
  if (token) options.headers.Authorization = "Bearer " + token;
  const res = await fetch("/api/v1/" + path, options).catch(() => {
    throw Error("连接中断，请检查网络后重试");
  });
  const data = await res.json().catch(() => {
    throw Error("没有收到完整回复，请重新查询进度");
  });
  if (!res.ok)
    throw Object.assign(
      new Error(
        typeof data.detail === "string"
          ? data.detail
          : res.status === 422
            ? "请检查输入的格式和长度"
            : "服务暂不可用，请刷新后确认状态",
      ),
      { status: res.status },
    );
  return data;
}
const options = (values, selected, all) =>
  `<option value="">${all}</option>` +
  Object.entries(values)
    .map(
      ([k, v]) =>
        `<option value="${k}" ${k === selected ? "selected" : ""}>${v}</option>`,
    )
    .join("");
const badge = (s, list = states) =>
  `<span class="pill ${{ PENDING: "warn", APPROVED: "blue", REJECTED: "bad", CANCELLED: "dim", EXCEPTION: "bad", IN_TRANSIT: "blue", SUBMITTED: "dim" }[s] || ""}">${list[s] || "未知"}</span>`;
const table = (headers, rows, name = "") =>
  rows.length
    ? `<div class="scroll"><table class="${name}"><thead><tr>${headers.map((v) => `<th class="${v.startsWith("-") ? "mobile-hide " : ""}${v.includes("#") ? "num" : ""}">${v.replace(/[-#]/g, "")}</th>`).join("")}</tr></thead><tbody>${rows.join("")}</tbody></table></div>`
    : `<div class="empty">${icon("inbox")} 暂无匹配记录</div>`;
function openModal(title, body) {
  dialog.className = "";
  dialog.innerHTML = `<div class="links"><h2 id="dialogTitle">${title}</h2><button aria-label="关闭" class="close">${icon("x")}</button></div>${body}<p role="alert" class="error"></p>`;
  $(".close").onclick = () => dialog.close();
  if (!dialog.open) dialog.showModal();
  dialog.scrollTop = 0;
}
async function busy(form, fn) {
  const buttons = form.querySelectorAll("button");
  buttons.forEach((b) => (b.disabled = true));
  try {
    await fn();
  } catch (e) {
    error(e);
  } finally {
    buttons.forEach((b) => (b.disabled = false));
  }
}
function orderForm(o, onDraft) {
  const available = o.paid - o.refunded,
    key = crypto.randomUUID();
  openModal(
    onDraft ? "填写退款信息" : "申请退款",
    `<div class="block"><div class="links"><b>${esc(o.id)}</b>${badge(o.shipment, ships)}</div><p>${cats[o.category]} · ${esc(o.user)} · ${esc(o.tracking || "暂无运单")}</p><p>签收时间　${time(o.delivered)}</p><p>可退金额　<strong>${money(available)}</strong></p></div>
 <form><label>退款金额（元）<input name="amount" type="number" required min="0.01" max="${available / 100}" step="0.01" value="${(available / 100).toFixed(2)}"></label>
 <label>问题类型<select name="issue">${["其他", "无理由", "变质", "重复扣款", "错发", "破损"].map((v) => `<option>${v}</option>`).join("")}</select></label>
 <label>申请说明<textarea name="reason" rows="4" required maxlength="500" placeholder="请描述申请退款的具体原因"></textarea></label>
 ${{ general: '<label><input type="checkbox" name="intact"> 包装完整</label>', fresh: '<label><input type="checkbox" name="photo"> 已核对签收照片</label>', digital: '<label><input type="checkbox" name="activated"> 商品已激活</label>' }[o.category] || ""}
 <small>${onDraft ? "助手会先生成草稿，由你确认后再提交。" : "提交后交由审批员审核。"}</small><div class="actions"><button class="primary">${onDraft ? "生成退款草稿" : "提交申请"} ${icon("arrow-right")}</button></div></form>`,
  );
  $("dialog form").onsubmit = (e) => {
    e.preventDefault();
    const f = e.target,
      d = new FormData(f);
    busy(f, async () => {
      const reason = d.get("reason").trim();
      if (!reason) throw Error("请填写申请说明");
      const draft = {
        order_id: o.id,
        amount_cents: Math.round(Number(d.get("amount")) * 100),
        issue: d.get("issue"),
        reason,
        intact: d.has("intact"),
        photo: d.has("photo"),
        activated: d.has("activated"),
      };
      if (onDraft) {
        dialog.close();
        return onDraft(draft);
      }
      let t;
      try {
        t = await api("tickets", { ...draft, key });
      } catch (ex) {
        if (ex.status !== 409 && ex.status !== 422) {
          const alert = f.parentElement.querySelector(".error");
          alert.innerHTML = `${esc(ex.message)}。重复提交相同内容不会创建额外申请。<button type="button" class="link">查看订单记录</button>`;
          alert.querySelector("button").onclick = () => orderDetails(o);
          return;
        }
        throw ex;
      }

      dialog.close();
      ticketStatus = "";
      targetTicket = t.id;
      location.hash = "tickets";
      notify("已提交申请，等待人工审核");
    });
  };
}
const policy = (p) =>
  `<div class="card"><small>${esc(p.code)} · v${p.version}</small><h3>${esc(p.title)}</h3><p>${esc(p.content)}</p></div>`;
function showPolicies(data) {
  panel.innerHTML = `<div class="policies"><form class="row"><select aria-label="政策品类" name="category">${options(cats, "", "全部品类")}</select><input name="question" class="ask" maxlength="300" required placeholder="例如，生鲜变质需要哪些凭证？"><button class="primary">${icon("sparkles")} 查询政策</button></form><div id="result" aria-live="polite"></div><div class="grid"></div></div>`;
  const form = $("#panel form"),
    grid = $(".grid"),
    result = $("#result");
  function list(items) {
    grid.innerHTML = items.map(policy).join("");
  }
  list(data);
  form.category.onchange = () => {
    result.textContent = "";
    list(
      data.filter(
        (p) => !form.category.value || p.category === form.category.value,
      ),
    );
  };
  form.onsubmit = (e) => {
    e.preventDefault();
    busy(form, async () => {
      const r = await api("ask", Object.fromEntries(new FormData(form)));
      result.innerHTML = `<div class="block answer"><h3>${{ local: "本地检索 · 按相关度排序", model: "模型解读 · 请核对条款", fallback: "模型不可用 · 已切换本地检索" }[r.mode]}</h3>${esc(r.answer)}</div>`;
      list(r.mode === "model" ? r.sources : []);
    });
  };
}
function showAudit(data) {
  panel.innerHTML =
    '<div class="bar"><h2>操作记录</h2><input type="search" placeholder="搜索工单号或订单号"></div><div id="records"></div>';
  const search = $("#panel input");
  search.oninput = () => {
    $("#records").innerHTML = table(
      ["时间", "工单号", "操作", "申请金额", "操作人"],
      data
        .filter((a) =>
          (a.ticket + " " + a.order)
            .toLowerCase()
            .includes(search.value.trim().toLowerCase()),
        )
        .map(
          (a) =>
            `<tr><td>${time(a.time)}</td><td><button class="link ticketJump" data-id="${esc(a.ticket)}">${esc(a.ticket)}</button><small>${esc(a.order)}</small></td><td>${badge(a.event, { ...states, APPROVED: "已批准" })}</td><td>${money(a.amount)}</td><td>${esc({ agent: "客服", system: "系统", reviewer: "审批员" }[a.actor] || a.actor)}</td></tr>`,
        ),
    );
  };
  $("#records").onclick = (e) => {
    const b = e.target.closest(".ticketJump");
    if (b) openTicket(b.dataset.id);
  };
  search.oninput();
}
async function render() {
  closeStream();
  toggleMenu(false);
  const id = ++sequence;
  page = location.hash.slice(1);
  if (!Object.hasOwn(pages, page)) page = "agent";
  document.body.dataset.page = page;
  document.title = pages[page][0] + " · RefundGuard";
  $("#crumb").textContent = page === "agent" ? pages[page][0] : "售后工作台";
  $("#traceButton").hidden = true;
  $("#refresh").hidden = page === "agent";
  $("#newThread").hidden = page !== "agent";
  $("#stats").replaceChildren();
  if (page !== "agent") refreshHistory().catch(() => {});

  $("#title").innerHTML =
    `<div><h1>${pages[page][0]}</h1><p>${pages[page][2]}</p></div>${page === "orders" ? `<a class="primary" href="#tickets">${icon("clipboard-check")} 退款审批</a>` : ""}`;
  $("nav").innerHTML = Object.entries(pages)
    .map(
      ([k, [name, img]]) =>
        `<a ${page === k ? 'aria-current="page"' : ""} class="${page === k ? "active" : ""}" href="#${k}">${icon(img)}${name}</a>`,
    )
    .join("");
  panel.innerHTML = '<div class="empty">正在读取数据…</div>';
  fetch("/health")
    .then((r) => {
      if (id === sequence) {
        $("#health").textContent = r.ok ? "在线" : "暂不可用";
        $("#health").className = r.ok ? "ok" : "";
      }
    })
    .catch(() => {
      $("#health").textContent = "服务离线";
      $("#health").className = "";
    });
  try {
    const [overview, data] = await Promise.all([
      api("overview"),
      api(
        page === "agent"
          ? "agent/threads"
          : page === "orders"
            ? "orders?" + new URLSearchParams(filters)
            : page,
      ),
    ]);
    if (id !== sequence) return;
    stats = overview;
    const s = stats.statuses;
    if (page === "tickets") {
      $("#title").insertAdjacentHTML(
        "beforeend",
        `<div class="refundTotal"><span>累计模拟退款</span><b>${money(stats.refunded)}</b></div>`,
      );
    }
    if (s.PENDING)
      $('nav a[href="#tickets"]').insertAdjacentHTML(
        "beforeend",
        `<b>${s.PENDING}</b>`,
      );
    ({
      agent: showAgent,
      orders: showOrders,
      tickets: showTickets,
      audit: showAudit,
      policies: showPolicies,
    })[page](data);
  } catch (e) {
    if (id === sequence)
      panel.innerHTML = `<div class="empty">${esc(e.message)}，请重试 <button onclick="render()">重新加载</button></div>`;
    console.error(e);
  }
}
let targetTicket = null;
function toggleMenu(open) {
  document.body.classList.toggle("menuOpen", open);
  $("#menu").setAttribute("aria-expanded", String(open));
  $("#shade").hidden = !open;
  $("main").inert = open;
  if (open) $("#closeMenu").focus();
}
$("#menu").onclick = () => toggleMenu(true);
$("#closeMenu").onclick = $("#shade").onclick = () => toggleMenu(false);
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !dialog.open) toggleMenu(false);
});
$("nav").onclick = () => toggleMenu(false);
window.matchMedia("(max-width: 900px)").onchange = () => toggleMenu(false);
window.onhashchange = () => {
  dialog.close();
  render();
};
$("#refresh").onclick = render;
render();

async function modelSettings() {
  const info = await api("settings/model");
  const names = {
    deepseek: "DeepSeek",
    qwen: "通义千问 · 阿里云百炼",
    openai: "OpenAI",
    compatible: "兼容接口",
    mlx: "Qwen3 · 本机",
    rules: "本地规则",
  };
  const providers = [...Object.keys(info.providers), "mlx", "rules"];
  const selected = info.providers[info.active] ? info.active : "deepseek";
  openModal(
    "API 设置",
    `<div class="block">当前服务　<strong>${esc(names[info.active] || info.active)}</strong><p>设置用于本机工作台的智能客服和政策助手。切换后从下一次请求生效。</p></div>
 <form id="modelSettings" autocomplete="off">
 <label>模型服务<select name="provider">${providers.map((p) => `<option value="${p}" ${p === selected ? "selected" : ""}>${names[p]}</option>`).join("")}</select></label>
 <div id="cloudFields">
 <label>模型名称<input name="model" maxlength="128" spellcheck="false" /></label>
 <label>服务地址<input name="url" type="url" spellcheck="false" /></label>
 <small id="workspaceHint" hidden>使用百炼控制台中与密钥地域对应的兼容模式地址，结尾为 /compatible-mode/v1。</small>
 <label>API Key<input name="key" type="password" autocomplete="new-password" maxlength="512" spellcheck="false"/></label>
 <small>密钥以明文保存在本机 .env，页面不会回显。云端会收到提问和相关工具结果。测试只发送一条工具调用样例，可能产生少量费用。</small>
 </div>
 <p id="testStatus" role="status"></p>
 <div class="actions"><button id="testKey" type="button">测试连接</button><button class="primary" type="submit">保存并启用</button></div>
 </form>`,
  );
  const f = $("#modelSettings"),
    status = $("#testStatus"),
    test = $("#testKey");
  const fields = f.elements;
  const reset = () => {
    status.textContent = "";
    $(".error").textContent = "";
  };
  function refreshFields() {
    reset();
    const name = fields.provider.value,
      config = info.providers[name];
    $("#cloudFields").hidden = test.hidden = !config;
    test.style.display = config ? "" : "none";
    fields.key.value = "";
    fields.url.value = config?.url || "";
    fields.url.readOnly = name !== "qwen";
    $("#workspaceHint").hidden = name !== "qwen";
    fields.model.value = config?.model || "";
    fields.key.placeholder = config?.configured
      ? "已配置，留空保留原密钥"
      : "粘贴服务商提供的 API Key";
    fields.key.required = !!config && !config.configured;
    fields.model.required = !!config;
    fields.url.required = !!config;
  }
  f.oninput = reset;
  fields.provider.onchange = refreshFields;
  refreshFields();
  dialog.addEventListener(
    "close",
    () => {
      fields.key.value = "";
      if (location.hash === "#settings")
        history.replaceState(null, "", "#agent");
    },
    { once: true },
  );
  async function action(kind) {
    if (!f.reportValidity()) return;
    reset();
    const body = { action: kind, ...Object.fromEntries(new FormData(f)) };
    status.textContent =
      kind === "test" ? "正在验证模型的工具调用能力…" : "正在保存…";
    const controls = [...fields];
    controls.forEach((x) => (x.disabled = true));
    try {
      await api("settings/model", body);
      if (!f.isConnected || !dialog.open) return;
      if (kind === "test") {
        status.textContent =
          "连接成功，模型支持工具调用。点击保存并启用后生效。";
        return;
      }
      dialog.close();
      notify("已启用 " + names[body.provider]);
      render();
    } catch (e) {
      status.textContent = "";
      if (f.isConnected && dialog.open) error(e);
    } finally {
      controls.forEach((x) => (x.disabled = false));
    }
  }
  test.onclick = () => action("test");
  f.onsubmit = (e) => {
    e.preventDefault();
    action("save");
  };
}
$("#settings").onclick = () => {
  toggleMenu(false);
  modelSettings().catch(error);
};
if (location.hash === "#settings") modelSettings().catch(error);
window.addEventListener("hashchange", () => {
  if (location.hash === "#settings") modelSettings().catch(error);
});
