"use strict";
(() => {
  const $ = (id) => document.getElementById(id);
  const all = (sel) => [...document.querySelectorAll(sel)];

  function el(tag, text, cls) {
    const n = document.createElement(tag);
    if (text !== undefined) n.textContent = text;
    if (cls) n.className = cls;
    return n;
  }

  function svgIcon(id) {
    const ns = "http://www.w3.org/2000/svg";
    const s = document.createElementNS(ns, "svg");
    const u = document.createElementNS(ns, "use");
    u.setAttribute("href", "#" + id);
    s.append(u);
    return s;
  }

  function btn(text, click, cls = "") {
    const n = el("button", text, cls);
    n.type = "button";
    n.onclick = click;
    return n;
  }

  function cell(tr, ...children) {
    const td = el("td");
    td.append(...children);
    tr.append(td);
    return td;
  }

  function gpuTag(gpu, extraCls = "") {
    const text = gpu === "LOCAL" ? "NVIDIA" : gpu;
    return el("span", text, "tag gpu-" + gpu + (extraCls ? " " + extraCls : ""));
  }

  const allGPUs = ["L4", "T4", "G4", "A100", "H100"];
  const premiumGPUs = new Set(["G4", "A100", "H100"]);
  const modeLabels = {
    fixed: "指定卡型",
    prefer_l4: "L4 优先",
    any: "L4 / T4 轮换",
    all_gpu: "自选 GPU",
  };
  const farmSessionRe = /^render-(auto|t4|l4|g4|a100|h100)-[1-5](-|$)/;

  const platformLabel = (p) => ({ linux: "Linux", macos: "macOS", windows: "Windows" }[p] || "Windows");
  const fmt = (n) => (Number.isFinite(n) ? n.toLocaleString("zh-CN", { maximumFractionDigits: 2 }) : "—");
  const clock = (t) => (t ? new Date(t * 1000).toLocaleTimeString("zh-CN", { hour12: false }) : "—");

  let state,
    api,
    pending = "",
    loading,
    offline = true,
    noticeTimer,
    lastRefresh = 0,
    edited = false,
    currentPage = "instances",
    activeFilter = "all",
    logQuery = "",
    accSig = "",
    instSig = "",
    workerSig = "",
    logSig = "",
    savingGPUs = Promise.resolve();

  const localJobs = new Map();
  let refreshing = false;
  const picked = new Set();

  // Add Compute modal state (Colab GPU + Windows Node)
  const modal = {
    tab: "colab", // "colab" | "windows"
    gpuMode: null, // "single" | "multi"
    singleGpu: "T4",
    multiGpus: null,
    multiCustomized: false,
    accounts: new Set(),
    qty: 1,
    fillMax: false,
    reuseExisting: true,
    winCred: null,
  };

  const locked = () => !!(offline || pending || state?.busy);
  const working = () => !!state?.active || localJobs.size > 0;
  const actions = () => [...(state?.operations || []), ...[...localJobs.values()].flat()];
  const creating = (alias) =>
    (state?.creating || []).includes(alias) || actions().some((r) => r.alias === alias && r.create);
  const activeAction = (r) => actions().find((a) => a.alias === r.alias && a.session === r.session);
  const conflict = (rows) => rows.some((r) => activeAction(r) || (r.create && creating(r.alias)));
  const bound = (alias, gpu) =>
    (state?.bindings || []).filter((b) => b.alias === alias && (!gpu || b.gpu === gpu));

  function notify(msg, error = false) {
    clearTimeout(noticeTimer);
    $("notice").textContent = msg;
    $("notice").classList.toggle("error", error);
    $("notice").hidden = false;
    noticeTimer = setTimeout(() => ($("notice").hidden = true), error ? 6800 : 3200);
  }

  function view(id) {
    currentPage = id;
    all("main section").forEach((n) => (n.hidden = n.id !== id));
    for (const b of all("nav [data-page]")) {
      const yes = b.dataset.page === id;
      b.classList.toggle("active", yes);
      if (yes) $("current").textContent = b.querySelector("span").textContent;
    }
    if (id === "logs") $("log-list").scrollTop = $("log-list").scrollHeight;
  }

  all("[data-page]").forEach((b) => (b.onclick = () => view(b.dataset.page)));
  $("collapse").onclick = () => {
    const folded = document.body.classList.toggle("fold");
    $("collapse").setAttribute("aria-label", folded ? "展开侧栏" : "收起侧栏");
  };
  $("connection").onclick = () => view("agent");
  $("to-instances").onclick = () => view("instances");
  $("kpi-account-card").onclick = () => view("accounts");
  $("kpi-worker-card").onclick = () => view("workers");
  $("latest").onclick = () => {
    $("log-list").scrollTop = $("log-list").scrollHeight;
  };
  $("log-filter").oninput = () => {
    logQuery = $("log-filter").value.trim().toLowerCase();
    renderLogs(true);
  };

  function ask(title, body, lines, action, danger = false, extra = []) {
    const dialog = $("confirmation");
    $("question").textContent = title;
    $("consequence").textContent = body;
    $("details").replaceChildren(...lines.map((t) => el("li", t)));
    $("details").hidden = !lines.length;
    $("extra").replaceChildren(...extra);
    $("proceed").textContent = action;
    $("proceed").disabled = false;
    $("proceed").className = danger ? "danger" : "primary";
    dialog.returnValue = "";
    return new Promise((resolve) => {
      dialog.addEventListener("close", () => resolve(dialog.returnValue === "yes"), { once: true });
      dialog.showModal();
    });
  }
  $("back").onclick = () => $("confirmation").close("no");
  $("proceed").onclick = () => $("confirmation").close("yes");

  function persistGpuChoices(choices) {
    if (!api || !choices.length) return;
    const snapshot = allGPUs.filter((g) => choices.includes(g));
    if (!snapshot.length) return;
    savingGPUs = savingGPUs
      .then(async () => {
        const saved = await api.save_gpu_choices(snapshot);
        if (!saved.ok) notify(saved.message, true);
      })
      .catch(() => {});
  }

  function initGpuSelection() {
    if (modal.gpuMode !== null || !state) return;
    const saved = allGPUs.filter((g) => (state.gpu_choices || allGPUs).includes(g));
    if (saved.length === 1) {
      modal.gpuMode = "single";
      modal.singleGpu = saved[0];
      modal.multiGpus = [...saved];
    } else if (saved.length > 1 && saved.length < allGPUs.length) {
      modal.gpuMode = "multi";
      modal.multiGpus = [...saved];
      modal.multiCustomized = true;
      modal.singleGpu = saved[0];
    } else {
      modal.gpuMode = "single";
      const eligibleAny = (gpu) => state.accounts.some((a) => a.ok && a.eligible.includes(gpu));
      modal.singleGpu = eligibleAny("T4") ? "T4" : eligibleAny("L4") ? "L4" : allGPUs.find(eligibleAny) || "T4";
      modal.multiGpus = [modal.singleGpu];
      modal.multiCustomized = false;
    }
  }

  function activeGpus() {
    initGpuSelection();
    if (modal.gpuMode === "single") return modal.singleGpu ? [modal.singleGpu] : [];
    return allGPUs.filter((g) => (modal.multiGpus || []).includes(g));
  }

  function accountCapacity(a, allowed, reuseExisting) {
    const taken = new Set(bound(a.alias).map((b) => b.session));
    const reusable = a.sessions.filter(
      (s) =>
        s.named !== false &&
        farmSessionRe.test(s.name) &&
        allowed.includes(s.gpu) &&
        !taken.has(s.name) &&
        !activeAction({ alias: a.alias, session: s.name }),
    );
    const unboundCount = a.sessions.filter((s) => !taken.has(s.name)).length;
    const usedTotal = taken.size + unboundCount;
    const freeNewSlots = Math.max(0, 5 - usedTotal);
    const reusableSlots = reuseExisting ? Math.min(reusable.length, Math.max(0, 5 - taken.size)) : 0;
    const maxAddable = Math.min(Math.max(0, 5 - taken.size), freeNewSlots + reusableSlots);
    const candidates = allowed.filter((g) => a.eligible.includes(g));
    const base = {
      takenSize: taken.size,
      unboundCount,
      usedTotal,
      freeNewSlots,
      reusable,
      reusableSlots,
      maxAddable,
      candidates,
    };

    if (a.reauth) return { ...base, canPick: false, reason: "需重新登录", tone: "err" };
    if (creating(a.alias)) return { ...base, canPick: false, reason: "正在申请中", tone: "warn" };
    if (a.ok === null) return { ...base, canPick: false, reason: "待刷新算力", tone: "warn" };
    if (!a.ok) return { ...base, canPick: false, reason: "算力查询失败", tone: "err" };
    if (!allowed.length) return { ...base, canPick: false, reason: "请先选 GPU", tone: "warn" };
    if (!candidates.length) return { ...base, canPick: false, reason: "无所选卡资格", tone: "err" };
    if (maxAddable <= 0) return { ...base, canPick: false, reason: "已满 5 / 5", tone: "warn" };
    return { ...base, canPick: true, reason: "可开 " + maxAddable + " 台", tone: "ok" };
  }

  function buildModalPlan() {
    const allowed = activeGpus();
    const rows = [];
    const perAccount = [];
    if (!state || !allowed.length) return { rows, perAccount, totalReusable: 0, totalNew: 0 };
    const batch = Date.now().toString(36);
    const prefix = allowed.length === 1 ? "render-" + allowed[0].toLowerCase() : "render-auto";

    for (const a of state.accounts) {
      if (!modal.accounts.has(a.alias)) continue;
      const cap = accountCapacity(a, allowed, modal.reuseExisting);
      if (!cap.canPick) continue;

      const targetAdd = modal.fillMax ? cap.maxAddable : Math.min(modal.qty, cap.maxAddable);
      if (targetAdd <= 0) continue;

      let remaining = targetAdd;
      let reusedCount = 0;
      let newCount = 0;

      if (modal.reuseExisting) {
        for (const item of cap.reusable) {
          if (remaining <= 0) break;
          rows.push({ alias: a.alias, session: item.name, gpu: item.gpu, create: false });
          reusedCount++;
          remaining--;
        }
      }

      const toCreate = Math.min(remaining, cap.freeNewSlots);
      const usedNames = new Set([
        ...a.sessions.map((s) => s.name),
        ...bound(a.alias).map((b) => b.session),
        ...actions()
          .filter((op) => op.alias === a.alias)
          .map((op) => op.session),
      ]);

      let slot = 1;
      for (let i = 0; i < toCreate; i++) {
        let name;
        do {
          name = prefix + "-" + slot + "-" + batch;
          slot++;
        } while (usedNames.has(name));
        usedNames.add(name);
        rows.push({
          alias: a.alias,
          session: name,
          gpu: cap.candidates[0],
          gpu_choices: [...allowed],
          create: true,
          mode: "all_gpu",
        });
        newCount++;
      }

      if (reusedCount + newCount > 0) {
        perAccount.push({
          alias: a.alias,
          reusedCount,
          newCount,
          afterBound: cap.takenSize + reusedCount + newCount,
          capped: !modal.fillMax && targetAdd < modal.qty,
          gpus: cap.candidates,
        });
      }
    }

    const totalNew = rows.filter((r) => r.create).length;
    return { rows, perAccount, totalReusable: rows.length - totalNew, totalNew };
  }

  function setModalTab(tab) {
    modal.tab = tab;
    for (const b of all("#launch-modal [data-modal-tab]")) {
      b.setAttribute("aria-selected", String(b.dataset.modalTab === tab));
    }
    $("tab-colab").hidden = tab !== "colab";
    $("tab-windows").hidden = tab !== "windows";
    renderLaunchModal();
  }

  function openLaunchModal({ tab = null, preselectAlias = null, cred = null } = {}) {
    if (!state || locked()) return;
    initGpuSelection();
    modal.qty = 1;
    modal.fillMax = false;
    modal.reuseExisting = true;
    modal.accounts.clear();
    modal.winCred = cred;

    if (tab) {
      modal.tab = tab;
    } else if (preselectAlias) {
      modal.tab = "colab";
    } else if (currentPage === "workers") {
      modal.tab = "windows";
    } else if (currentPage === "accounts") {
      modal.tab = "colab";
    } else if (!state.accounts.length) {
      modal.tab = "windows";
    }

    if (preselectAlias) {
      const target = state.accounts.find((a) => a.alias === preselectAlias);
      if (target && target.ok && target.eligible.length) {
        const cur = activeGpus();
        if (!cur.some((g) => target.eligible.includes(g))) {
          modal.gpuMode = "single";
          modal.singleGpu = target.eligible[0];
        }
      }
      modal.accounts.add(preselectAlias);
    } else {
      const allowed = activeGpus();
      const pickable = state.accounts.filter((a) => accountCapacity(a, allowed, modal.reuseExisting).canPick);
      if (pickable.length === 1) modal.accounts.add(pickable[0].alias);
    }

    if (!cred) {
      const existing = new Set((state.workers || []).map((w) => w.name));
      let nextNum = 1;
      while (existing.has("win-pc" + nextNum)) nextNum++;
      $("win-node-name").value = "win-pc" + nextNum;
    }

    setModalTab(modal.tab);
    $("launch-modal").showModal();
    $("launch-modal").focus({ preventScroll: true });
  }

  function renderWindowsTab() {
    $("win-lan-warn").hidden = !!state.running;
    $("win-start-lan-btn").disabled = locked() || working();
    const validName = /^[a-zA-Z0-9_-]{1,48}$/.test($("win-node-name").value.trim());
    $("win-create-btn").disabled = locked() || !validName;
    const c = modal.winCred;
    $("win-cred-box").hidden = !c;
    if (c) {
      $("win-cred-title").textContent = "节点「" + c.name + "」接入凭证（关闭后不再显示）";
      $("win-cred-url").textContent = c.url;
      $("win-cred-token").textContent = c.token;
      $("win-cred-ps").textContent = c.ps_command || "";
      $("win-cred-cmd").textContent = c.command;
      $("win-cred-guide").textContent = c.setup_url || c.url + "/windows";
    }
  }

  function renderLaunchModal() {
    if (!state) return;
    if (modal.tab === "windows") {
      renderWindowsTab();
      return;
    }
    initGpuSelection();
    const allowed = activeGpus();

    const unqueried = state.accounts.filter((a) => !a.reauth && a.ok !== true).length;
    const isRef = refreshing || !!state.refreshing;
    if (isRef) {
      $("launch-refresh-hint").hidden = false;
      $("launch-refresh-text").textContent = "正在刷新 Colab 账号余额与可用 GPU 资格，稍候自动更新…";
      $("launch-refresh-btn").hidden = true;
    } else if (unqueried > 0 && state.accounts.length > 0) {
      $("launch-refresh-hint").hidden = false;
      $("launch-refresh-text").textContent = unqueried + " 个账号尚未获取最新 GPU 资格，建议先刷新算力。";
      $("launch-refresh-btn").hidden = false;
      $("launch-refresh-btn").disabled = locked();
    } else {
      $("launch-refresh-hint").hidden = true;
    }

    for (const b of all("#launch-modal [data-gpu-mode]")) {
      b.setAttribute("aria-pressed", String(b.dataset.gpuMode === modal.gpuMode));
    }
    $("modal-gpu-all").hidden = modal.gpuMode !== "multi";
    $("modal-gpu-all").textContent =
      (modal.multiGpus || []).length === allGPUs.length ? "取消全选" : "全选";

    const gpuCards = allGPUs.map((gpu) => {
      const selected = allowed.includes(gpu);
      const eligibleCount = state.accounts.filter((a) => a.ok && !a.reauth && a.eligible.includes(gpu)).length;
      const anyQueried = state.accounts.some((a) => a.ok);
      const card = el(
        "button",
        undefined,
        "gpu-card" + (selected ? " selected" : "") + (anyQueried && !eligibleCount ? " unavailable" : ""),
      );
      card.type = "button";
      card.setAttribute("aria-pressed", String(selected));

      const top = el("div", undefined, "gpu-card-top");
      top.append(el("span", gpu, "gpu-name"));
      if (selected) {
        const badge = el("span", undefined, "gpu-badge-ord");
        if (modal.gpuMode === "multi") badge.textContent = String(allowed.indexOf(gpu) + 1);
        else badge.append(svgIcon("check"));
        top.append(badge);
      }

      const metaText = !state.accounts.length
        ? "暂无账号"
        : !anyQueried
          ? "待刷新资格"
          : eligibleCount
            ? eligibleCount + " 个账号可用"
            : "暂无可用账号";
      card.append(top, el("span", metaText, "gpu-meta"));

      card.onclick = () => {
        if (modal.gpuMode === "single") {
          modal.singleGpu = gpu;
          persistGpuChoices([gpu]);
        } else {
          const set = new Set(modal.multiGpus || []);
          if (set.has(gpu)) set.delete(gpu);
          else set.add(gpu);
          modal.multiGpus = allGPUs.filter((g) => set.has(g));
          modal.multiCustomized = true;
          if (modal.multiGpus.length) persistGpuChoices(modal.multiGpus);
        }
        renderLaunchModal();
      };
      return card;
    });
    $("modal-gpu-grid").replaceChildren(...gpuCards);

    const hasPremium = allowed.some((g) => premiumGPUs.has(g));
    $("modal-gpu-hint").textContent = !allowed.length
      ? "请至少选择一种 GPU 型号。"
      : modal.gpuMode === "single"
        ? "仅申请 " + allowed[0] + "，分配失败自动重试。" + (hasPremium ? "高端 GPU 的 CU 消耗可能更高。" : "")
        : "轮试顺序：" + allowed.join(" → ") + "（跳过无资格卡型，绝不回落 CPU）。";

    const caps = new Map();
    for (const a of state.accounts) {
      const cap = accountCapacity(a, allowed, modal.reuseExisting);
      caps.set(a.alias, cap);
      if ((allowed.length || a.reauth || creating(a.alias)) && !cap.canPick) {
        modal.accounts.delete(a.alias);
      }
    }

    const pickable = state.accounts.filter((a) => caps.get(a.alias).canPick);
    const selectedAccounts = pickable.filter((a) => modal.accounts.has(a.alias));

    $("modal-account-empty").hidden = !!state.accounts.length;
    $("modal-account-list").hidden = !state.accounts.length;
    $("modal-acc-summary").textContent = state.accounts.length
      ? "已选 " + selectedAccounts.length + " / " + pickable.length + " 可用"
      : "";
    $("modal-acc-all").hidden = pickable.length < 2 || selectedAccounts.length === pickable.length;
    $("modal-acc-clear").hidden = selectedAccounts.length === 0;

    $("modal-account-list").replaceChildren(
      ...state.accounts.map((a) => {
        const cap = caps.get(a.alias);
        const isPicked = modal.accounts.has(a.alias);
        const row = el("button", undefined, "acc-option" + (isPicked ? " selected" : ""));
        row.type = "button";
        row.disabled = !cap.canPick;

        const chk = el("span", undefined, "acc-check");
        chk.append(svgIcon("check"));

        const main = el("div", undefined, "acc-main");
        const titleRow = el("div", undefined, "acc-title-row");
        titleRow.append(el("span", a.alias, "acc-alias"), el("span", fmt(a.balance) + " CU", "acc-cu"));
        main.append(titleRow);

        if (a.eligible.length) {
          const gpus = el("div", undefined, "acc-gpus");
          for (const g of a.eligible) gpus.append(gpuTag(g, allowed.includes(g) ? "" : "dim"));
          main.append(gpus);
        }

        const capBox = el("div", undefined, "acc-cap " + cap.tone);
        capBox.append(el("strong", cap.reason), el("small", "已用 " + cap.usedTotal + " / 5"));

        row.append(chk, main, capBox);
        row.onclick = () => {
          if (!cap.canPick) return;
          if (modal.accounts.has(a.alias)) modal.accounts.delete(a.alias);
          else modal.accounts.add(a.alias);
          renderLaunchModal();
        };
        return row;
      }),
    );

    const maxCap = selectedAccounts.length
      ? Math.max(...selectedAccounts.map((a) => caps.get(a.alias).maxAddable))
      : 5;
    if (!modal.fillMax && selectedAccounts.length && modal.qty > maxCap) {
      modal.qty = Math.max(1, maxCap);
    }

    $("modal-count-label").textContent = selectedAccounts.length > 1 ? "3. 每账号开几台" : "3. 开几台";
    $("modal-cap-hint").textContent = selectedAccounts.length
      ? "所选账号单号最多可开 " + maxCap + " 台（每号上限 5 台）"
      : "每账号总上限 5 台";

    const displayQty = modal.fillMax ? maxCap : modal.qty;
    $("modal-qty-val").textContent = modal.fillMax ? "满" : String(displayQty);
    $("modal-qty-minus").disabled = !selectedAccounts.length || (!modal.fillMax && modal.qty <= 1);
    $("modal-qty-plus").disabled = !selectedAccounts.length || modal.fillMax || modal.qty >= maxCap;

    for (const qBtn of all("#modal-quick-counts button[data-qty]")) {
      const val = qBtn.dataset.qty;
      if (val === "max") {
        qBtn.disabled = !selectedAccounts.length || maxCap <= 0;
        qBtn.classList.toggle("active", modal.fillMax && selectedAccounts.length > 0);
      } else {
        const n = Number(val);
        qBtn.disabled = !selectedAccounts.length || n > maxCap;
        qBtn.classList.toggle("active", !modal.fillMax && modal.qty === n && selectedAccounts.length > 0);
      }
    }

    const totalReusableFound = selectedAccounts.reduce(
      (sum, a) => sum + caps.get(a.alias).reusable.length,
      0,
    );
    $("modal-reuse-wrap").hidden = totalReusableFound === 0;
    $("modal-reuse").checked = modal.reuseExisting;
    if (totalReusableFound > 0) {
      $("modal-reuse-text").textContent =
        "优先复用已有的闲置云端会话（检测到 " + totalReusableFound + " 台可复用）";
    }

    const plan = buildModalPlan();
    const count = plan.rows.length;
    $("modal-plan-badge").textContent = count + " 台";
    $("modal-plan-list").hidden = !plan.perAccount.length;
    $("modal-plan-empty").hidden = !!plan.perAccount.length;

    if (plan.perAccount.length) {
      $("modal-plan-list").replaceChildren(
        ...plan.perAccount.map((item) => {
          const li = el("li");
          const parts = [];
          if (item.newCount) parts.push("新建 " + item.newCount + " 台");
          if (item.reusedCount) parts.push("复用 " + item.reusedCount + " 台");
          const left = el(
            "span",
            item.alias + " · " + parts.join(" + ") + " (" + item.gpus.join(" / ") + ")",
          );
          const right = el(
            "small",
            "完成后 " + item.afterBound + "/5" + (item.capped ? " · 已达上限" : ""),
          );
          li.append(left, right);
          return li;
        }),
      );
    } else {
      $("modal-plan-empty").textContent = !allowed.length
        ? "请先选择至少一种 GPU 型号。"
        : !state.accounts.length
          ? "请先添加本机 Colab 账号。"
          : !pickable.length
            ? "当前没有符合条件的可用账号，请刷新算力或切换 GPU。"
            : "点击上方账号卡片即可生成开机计划。";
    }

    const hostVal = state.running ? state.host : $("host").value.trim() || state.host;
    const portVal = state.running ? state.port : Number($("port").value) || state.port;
    $("modal-plan-note").textContent =
      "开机后自动安装校验 Blender 5.2.4 并执行 CUDA 试渲，与 Windows 节点共用同一任务队列。" +
      (state.running ? "" : "将同步启动内网接口 (" + hostVal + ":" + portVal + ")。");

    $("modal-foot-info").textContent = count
      ? "新建 " + plan.totalNew + " 台" + (plan.totalReusable ? " · 复用 " + plan.totalReusable + " 台" : "")
      : "未就绪";
    $("launch-submit").disabled = locked() || !count;
    $("launch-submit-text").textContent = count
      ? (plan.totalNew ? "确认开机" : "确认接入") + " (" + count + " 台)"
      : "确认开机";
  }

  // Modal event wiring
  $("open-launch").onclick = () => openLaunchModal();
  $("empty-add-win-btn").onclick = () => openLaunchModal({ tab: "windows" });
  $("empty-add-colab-btn").onclick = () => openLaunchModal({ tab: "colab" });
  $("add-worker-btn").onclick = () => openLaunchModal({ tab: "windows" });
  $("empty-add-worker").onclick = () => openLaunchModal({ tab: "windows" });
  $("launch-close").onclick = $("launch-cancel").onclick = $("win-close-btn").onclick = () => {
    modal.winCred = null;
    $("launch-modal").close();
  };
  $("launch-modal").addEventListener("click", (e) => {
    if (e.target === $("launch-modal")) {
      modal.winCred = null;
      $("launch-modal").close();
    }
  });
  $("launch-refresh-btn").onclick = () => perform("refresh");

  for (const b of all("#launch-modal [data-modal-tab]")) {
    b.onclick = () => setModalTab(b.dataset.modalTab);
  }

  $("win-node-name").oninput = () => renderWindowsTab();
  $("win-create-btn").onclick = async () => {
    if (locked()) return;
    const name = $("win-node-name").value.trim();
    if (!/^[a-zA-Z0-9_-]{1,48}$/.test(name)) {
      return notify("节点代号限 1–48 位英文、数字、下划线或短横线。", true);
    }
    try {
      const res = await api.add_worker(name);
      notify(res.message, !res.ok);
      if (res.ok) {
        modal.winCred = res;
        await poll();
        renderWindowsTab();
      }
    } catch {
      notify("创建节点失败，请检查管理端连接。", true);
    }
  };
  $("win-copy-url").onclick = () => modal.winCred && perform("copy_text", modal.winCred.url, "主控地址");
  $("win-copy-token").onclick = () => modal.winCred && perform("copy_text", modal.winCred.token, "节点密钥");
  $("win-copy-ps").onclick = () =>
    modal.winCred && perform("copy_text", modal.winCred.ps_command, "PowerShell 一键命令");
  $("win-copy-cmd").onclick = () => modal.winCred && perform("copy_text", modal.winCred.command, "启动命令");
  $("copy-win-guide").onclick = () =>
    state &&
    perform(
      "copy_text",
      (state.url || "http://" + state.host + ":" + state.port) + "/windows",
      "Windows 配置网址",
    );
  $("win-start-lan-btn").onclick = () => attachRows([]);
  $("workers-start-lan").onclick = $("workers-start-lan-inline").onclick = () => attachRows([]);

  for (const b of all("#launch-modal [data-gpu-mode]")) {
    b.onclick = () => {
      const next = b.dataset.gpuMode;
      if (next === modal.gpuMode) return;
      modal.gpuMode = next;
      if (next === "single") {
        modal.singleGpu = (modal.multiGpus && modal.multiGpus[0]) || "T4";
        persistGpuChoices([modal.singleGpu]);
      } else {
        if (!modal.multiCustomized || !modal.multiGpus || !modal.multiGpus.length) {
          modal.multiGpus = [modal.singleGpu];
        }
        persistGpuChoices(modal.multiGpus);
      }
      renderLaunchModal();
    };
  }

  $("modal-gpu-all").onclick = () => {
    const isAll = (modal.multiGpus || []).length === allGPUs.length;
    modal.multiGpus = isAll ? [] : [...allGPUs];
    modal.multiCustomized = true;
    if (modal.multiGpus.length) persistGpuChoices(modal.multiGpus);
    renderLaunchModal();
  };

  $("modal-acc-all").onclick = () => {
    const allowed = activeGpus();
    for (const a of state.accounts) {
      if (accountCapacity(a, allowed, modal.reuseExisting).canPick) modal.accounts.add(a.alias);
    }
    renderLaunchModal();
  };

  $("modal-acc-clear").onclick = () => {
    modal.accounts.clear();
    renderLaunchModal();
  };

  $("modal-qty-minus").onclick = () => {
    if (modal.fillMax) {
      const allowed = activeGpus();
      const caps = state.accounts
        .filter((a) => modal.accounts.has(a.alias))
        .map((a) => accountCapacity(a, allowed, modal.reuseExisting).maxAddable);
      const maxCap = caps.length ? Math.max(...caps) : 5;
      modal.fillMax = false;
      modal.qty = Math.max(1, maxCap - 1);
    } else {
      modal.qty = Math.max(1, modal.qty - 1);
    }
    renderLaunchModal();
  };

  $("modal-qty-plus").onclick = () => {
    modal.fillMax = false;
    modal.qty = Math.min(5, modal.qty + 1);
    renderLaunchModal();
  };

  for (const qBtn of all("#modal-quick-counts button[data-qty]")) {
    qBtn.onclick = () => {
      if (qBtn.dataset.qty === "max") {
        modal.fillMax = true;
      } else {
        modal.fillMax = false;
        modal.qty = Number(qBtn.dataset.qty);
      }
      renderLaunchModal();
    };
  }

  $("modal-reuse").onchange = () => {
    modal.reuseExisting = $("modal-reuse").checked;
    renderLaunchModal();
  };

  $("modal-add-account-btn").onclick = () => {
    $("launch-modal").close();
    openAddAccount();
  };

  $("launch-submit").onclick = async () => {
    if (locked()) return;
    const plan = buildModalPlan();
    const rows = plan.rows;
    if (!rows.length) return;
    if (conflict(rows)) return notify("所选实例正在处理，请稍后再试。", true);

    const host = state.running ? state.host : $("host").value.trim();
    const port = state.running ? state.port : Number($("port").value);
    if (!host || !Number.isInteger(port) || port < 1024 || port > 65535) {
      $("launch-modal").close();
      view("agent");
      return notify("请先在内网与 Agent 中检查内网 IP 和端口。", true);
    }

    const allowed = activeGpus();
    if (allowed.length) persistGpuChoices(allowed);
    $("launch-modal").close();
    view("instances");
    setFilter("all");
    picked.clear();
    await perform("launch", rows, true, host, port);
  };

  // Worker management helpers
  async function rotateWorker(w) {
    if (locked()) return;
    const yes = await ask(
      "轮换节点密钥 · " + w.name,
      "轮换后旧密钥立即失效，需要在 Windows 电脑更新密钥并重启节点脚本。",
      [],
      "确认轮换",
      false,
    );
    if (!yes || locked()) return;
    try {
      const res = await api.rotate_worker(w.name);
      notify(res.message, !res.ok);
      if (res.ok) {
        await poll();
        openLaunchModal({ tab: "windows", cred: res });
      }
    } catch {
      notify("轮换密钥失败，请重试。", true);
    }
  }

  async function removeWorker(w) {
    if (locked()) return;
    const yes = await ask(
      "移除渲染节点 · " + w.name,
      "将撤销该节点的访问密钥，使其无法继续领取任务。不会删除 Windows 电脑上的本地文件。",
      [],
      "确认移除",
      true,
    );
    if (!yes || locked()) return;
    await perform("remove_worker", w.name);
  }

  function renderWorkers(force) {
    const list = state.workers || [];
    const sig = JSON.stringify([list, state.running, state.host, state.port, locked(), working()]);
    if (!force && sig === workerSig) return;
    workerSig = sig;

    const onlineCount = list.filter((w) => w.online).length;
    $("worker-count").textContent = onlineCount;
    $("workers-lan-banner").hidden = !!state.running;
    $("workers-start-lan").hidden = !!state.running;
    $("workers-start-lan").disabled = $("workers-start-lan-inline").disabled = locked() || working();
    $("add-worker-btn").disabled = locked();
    $("worker-server-url").textContent =
      (state.url || "http://" + state.host + ":" + state.port) + "/windows";

    $("workers-body").replaceChildren(
      ...list.map((w) => {
        const tr = el("tr");
        const nameBox = el("div", undefined, "acc-head");
        nameBox.append(
          el("b", w.name),
          el("span", platformLabel(w.platform), "mini-badge muted"),
        );
        cell(tr, nameBox);

        const gpuCell = cell(tr, gpuTag(w.gpu));
        if (w.label) gpuCell.append(el("small", w.label));

        const statusChip = el("span", undefined, "cloud " + (w.online ? "online" : "offline"));
        statusChip.append(el("i", undefined, "dot"), w.online ? "在线" : "离线");
        cell(tr, statusChip);

        if (w.busy) {
          cell(tr, stageBadge("渲染中"), w.job ? el("small", w.job) : "");
        } else if (w.online) {
          cell(tr, stageBadge("空闲"));
        } else {
          cell(tr, stageBadge("等待连接"));
        }

        cell(tr, el("span", clock(w.last_seen), "mono-time"));

        const ops = el("div", undefined, "ops");
        const rot = btn("轮换密钥", () => rotateWorker(w));
        rot.disabled = locked();
        const del = btn("移除", () => removeWorker(w), "flat error");
        del.disabled = locked();
        ops.append(rot, del);
        cell(tr, ops);
        return tr;
      }),
    );

    $("no-workers").hidden = !!list.length;
  }

  // Direct attach / LAN start
  async function attachRows(rows) {
    if (locked()) return;
    if (conflict(rows)) return notify("所选实例正在处理，请选择其他实例。", true);
    const host = state.running ? state.host : $("host").value.trim();
    const port = state.running ? state.port : Number($("port").value);
    if (!host || !Number.isInteger(port) || port < 1024 || port > 65535) {
      view("agent");
      return notify("请检查内网 IP 和端口。", true);
    }
    if (rows.length) {
      const yes = await ask(
        "接入已有 Colab 实例？",
        "将接入 " +
          rows.length +
          " 台已有实例，自动准备 Blender 5.2.4 并试渲。" +
          (state.running ? "" : "同时开放同网段免密接口。"),
        rows.map((r) => "接入 · " + r.alias + " / " + r.session + " · " + r.gpu),
        "确认接入",
      );
      if (!yes || locked()) return;
      if (conflict(rows)) return notify("所选实例的状态已变化，请重新选择。", true);
      view("instances");
      setFilter("all");
    }
    picked.clear();
    await perform("launch", rows, !!rows.length, host, port);
  }

  // Add Colab account flow
  async function openAddAccount() {
    if (locked()) return;
    const input = el("input");
    input.placeholder = "例如 acc4";
    input.maxLength = 32;
    input.autocomplete = "off";
    input.setAttribute("aria-label", "新账号别名");
    const dialog = ask(
      "添加 Colab 账号",
      "输入本机别名，随后在浏览器登录 Google，并将授权码粘贴到 cm 终端。完成后自动刷新。",
      [],
      "打开授权",
      false,
      [input],
    );
    input.oninput = () => {
      $("proceed").disabled = !/^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$/.test(input.value.trim());
    };
    input.oninput();
    input.focus();
    if (!(await dialog)) return;
    const alias = input.value.trim();
    if (!(await perform("add_account", alias))?.ok) return;
    const end = Date.now() + 300000;
    const check = async () => {
      if (Date.now() > end) return;
      try {
        if (!locked() && !refreshing && (await api.has_account(alias))) {
          await perform("refresh");
          return;
        }
      } catch {
        return;
      }
      setTimeout(check, 2000);
    };
    check();
  }
  $("add-account").onclick = openAddAccount;
  $("empty-add-account").onclick = openAddAccount;

  async function manageAccount(a) {
    const select = el("select");
    select.add(new Option("移出管理端，保留本机登录", "hide"));
    select.add(new Option("删除本机 cm 账号及其凭据", "delete"));
    const input = el("input");
    input.placeholder = "输入账号别名 " + a.alias + " 确认";
    input.autocomplete = "off";
    select.value = "hide";
    input.hidden = true;
    function update() {
      const del = select.value === "delete";
      input.hidden = !del;
      $("proceed").disabled = del && input.value !== a.alias;
      $("proceed").textContent = del ? "确认删除" : "移出管理端";
      $("consequence").textContent = del
        ? "删除本机登录凭据与会话文件，不注销 Google 账号。有运行中实例时无法删除。"
        : "移出后仍保留 cm 登录，可随时恢复。不会释放云端实例。";
    }
    select.onchange = input.oninput = update;
    const result = ask("管理账号 · " + a.alias, "", [], "移出管理端", true, [select, input]);
    update();
    if (await result) await perform("account_action", a.alias, select.value, input.value);
  }

  $("restore").onclick = async () => {
    const select = el("select");
    state.hidden.forEach((a) => select.add(new Option(a, a)));
    if (await ask("恢复已移出的账号", "重新在账号列表中显示该账号。", [], "恢复", false, [select])) {
      await perform("account_action", select.value, "restore", "");
    }
  };

  function renderAccounts(force) {
    const sig = JSON.stringify([
      state.accounts,
      state.bindings,
      state.hidden,
      locked(),
      working(),
      state.creating,
      actions(),
    ]);
    if (!force && sig === accSig) return;
    accSig = sig;

    const items = state.accounts;
    $("rows").replaceChildren(
      ...items.map((a) => {
        const tr = el("tr");
        const head = el("div", undefined, "acc-head");
        head.append(el("b", a.alias));
        if (creating(a.alias)) head.append(el("span", "申请中", "mini-badge warn"));
        else if (a.reauth) head.append(el("span", "需重新登录", "mini-badge err"));
        else if (a.ok === null) head.append(el("span", "未查询", "mini-badge muted"));
        else if (!a.ok) head.append(el("span", "查询失败", "mini-badge err"));
        else head.append(el("span", "正常", "mini-badge ok"));
        cell(tr, head);

        cell(
          tr,
          el("b", fmt(a.balance) + (Number.isFinite(a.balance) ? " CU" : "")),
          el("small", Number.isFinite(a.rate) ? fmt(a.rate) + " CU/h" : "—"),
        );

        if (a.eligible.length) {
          const list = el("div", undefined, "gpu-list");
          for (const g of a.eligible) list.append(gpuTag(g));
          cell(tr, list);
        } else {
          cell(
            tr,
            el(
              "small",
              a.ok === null ? "点击右上角刷新算力查询" : a.reauth ? "重新登录后查看" : "暂无可用 GPU",
            ),
          );
        }

        const live = bound(a.alias);
        const takenNames = new Set(live.map((b) => b.session));
        const unboundCount = a.sessions.filter((s) => !takenNames.has(s.name)).length;
        const slotWrap = el("div", undefined, "slot-wrap");
        const slotTop = el("div", undefined, "slot-top");
        slotTop.append(el("b", live.length + " / 5"));
        const bars = el("div", undefined, "slot-bars");
        for (let i = 0; i < 5; i++) {
          const cls = i < live.length ? "bound" : i < live.length + unboundCount ? "unbound" : "";
          bars.append(el("i", undefined, "slot-seg" + (cls ? " " + cls : "")));
        }
        slotTop.append(bars);
        const breakdown = live.length
          ? allGPUs
              .filter((g) => bound(a.alias, g).length)
              .map((g) => g + " ×" + bound(a.alias, g).length)
              .join(" · ")
          : unboundCount
            ? "云端未接入 " + unboundCount + " 台"
            : "空闲配额 5 台";
        slotWrap.append(slotTop, el("small", breakdown));
        cell(tr, slotWrap);

        const ops = el("div", undefined, "ops");
        const power = a.reauth
          ? btn("重新登录", () => perform("login", a.alias))
          : btn("开机", () => openLaunchModal({ tab: "colab", preselectAlias: a.alias }));
        power.disabled =
          locked() || creating(a.alias) || (a.reauth ? working() : live.length + unboundCount >= 5);
        if (creating(a.alias)) power.textContent = "申请中";
        const del = btn("管理", () => manageAccount(a), "flat");
        del.disabled = locked() || actions().some((r) => r.alias === a.alias) || !!live.length;
        if (live.length) del.title = "请先释放此账号的已接入实例";
        ops.append(power, del);
        cell(tr, ops);
        return tr;
      }),
    );

    $("no-accounts").hidden = !!items.length;
    $("account-count").textContent = items.length;
    $("restore").hidden = !state.hidden.length;
    $("restore").textContent = "已移出 (" + state.hidden.length + ")";
    $("restore").disabled = locked() || working();
    $("add-account").disabled = locked();
    $("account-note").textContent =
      "共 " +
      items.length +
      " 个账号 · 已接入 " +
      state.bindings.length +
      " 台 Colab · 开机后与 Windows 节点共用队列";
  }

  // Unified Instances logic (Windows workers + Colab instances)
  const instanceKey = (r) => JSON.stringify([r.alias, r.session, r.gpu]);
  const selectableInstance = (r) =>
    !r.isWorker &&
    !activeAction(r) &&
    r.named &&
    r.cloud === "online" &&
    !["渲染中", "释放中", "准备 Blender", "等待准备 Blender"].includes(r.stage);
  const identity = ({ alias, session, gpu }) => ({ alias, session, gpu });

  async function release(rows) {
    if (locked() || !rows.length) return;
    if (
      !(await ask(
        "释放所选 " + rows.length + " 台 Colab 实例？",
        "将停止所选实例的派单并结束云端会话。未保存的文件会丢失，请先保存结果。其他实例和 Windows 节点不受影响。",
        rows.map((r) => r.alias + " / " + r.session + " · " + r.gpu),
        "确认释放",
        true,
      ))
    ) {
      return;
    }
    if (locked()) return;
    if (conflict(rows)) return notify("所选实例正在处理，未释放。", true);
    picked.clear();
    await perform("release_many", rows.map(identity));
  }

  $("manual").onclick = async () => {
    const name = el("input"),
      aliases = el("select"),
      gpu = el("select");
    name.placeholder = "已有 Colab 会话名称";
    for (const a of state.accounts) aliases.add(new Option(a.alias, a.alias));
    for (const g of allGPUs) gpu.add(new Option(g, g));
    if (
      await ask("按名称接入已有 Colab 实例", "请选择 cm 账号、显卡并输入已有会话名称。", [], "下一步", false, [
        aliases,
        gpu,
        name,
      ])
    ) {
      if (!/^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/.test(name.value.trim())) {
        return notify("会话名称无效。", true);
      }
      attachRows([{ alias: aliases.value, session: name.value.trim(), gpu: gpu.value, create: false }]);
    }
  };

  async function stopRetries(row) {
    if (offline) return;
    try {
      const res = await api.stop_retries(...(row ? [row.alias, row.session] : []));
      notify(res.message, !res.ok);
      await poll();
    } catch {
      notify("停止请求未确认，请查看实例状态。", true);
    }
  }
  $("stop-retries").onclick = $("stop-retries-inline").onclick = () => stopRetries();

  function setFilter(next) {
    activeFilter = next;
    for (const b of all("#filter-pills button[data-filter]")) {
      b.setAttribute("aria-selected", String(b.dataset.filter === activeFilter));
    }
    renderInstances(true);
  }
  for (const b of all("#filter-pills button[data-filter]")) {
    b.onclick = () => setFilter(b.dataset.filter);
  }

  function countdown() {
    for (const node of all("[data-retry-time]")) {
      const left = Math.ceil((Number(node.dataset.retryTime) - performance.now()) / 1000);
      node.textContent = left > 0 ? left + " 秒后重试" : "等待核对";
    }
  }

  function stageBadge(stage) {
    let cls = "stage-pill";
    if (stage === "空闲" || stage === "已接入") cls += " idle";
    else if (stage === "渲染中" || stage === "准备 Blender" || stage === "申请中") cls += " busy";
    else if (
      stage.includes("等待") ||
      stage.includes("核对") ||
      stage.includes("排队") ||
      stage === "未接入"
    )
      cls += " warn";
    else if (stage.includes("失败") || stage.includes("暂停") || stage.includes("未确认") || stage.includes("停止"))
      cls += " err";
    return el("span", stage, cls);
  }

  function renderKPIs(winWorkers, colabItems) {
    const queues = state.queues || [];
    const winOnline = winWorkers.filter((w) => w.online).length;
    const colabOnline = colabItems.filter((r) => r.cloud === "online").length;
    const rendering =
      winWorkers.filter((w) => w.online && w.busy).length +
      colabItems.filter((r) => r.stage === "渲染中").length;
    const idleCount =
      winWorkers.filter((w) => w.online && !w.busy).length +
      colabItems.filter((r) => r.stage === "空闲").length;

    $("kpi-online").textContent = String(winOnline + colabOnline);
    $("kpi-online-sub").textContent = "Windows " + winOnline + " · Colab " + colabOnline;

    $("kpi-render").textContent = rendering ? rendering + " 渲染中" : idleCount + " 空闲";
    $("kpi-render-sub").textContent = "空闲 " + idleCount + " 台 · 渲染中 " + rendering + " 台";

    $("kpi-workers").textContent = winOnline + " / " + winWorkers.length;
    $("kpi-workers-sub").textContent = winWorkers.length
      ? winOnline
        ? "已连入局域网渲染池"
        : "等待 Windows 节点启动"
      : "点击添加 Windows 节点";

    const knownBalances = state.accounts.filter((a) => Number.isFinite(a.balance));
    const totalCU = knownBalances.reduce((s, a) => s + a.balance, 0);
    $("kpi-cu").textContent = knownBalances.length ? fmt(totalCU) + " CU" : "—";
    $("kpi-cu-sub").textContent = state.accounts.length + " 个账号 · 排队 " + queues.length;
    $("kpi-account-card").classList.toggle("highlight-amber", queues.length > 0);
  }

  function renderInstances(force) {
    const colabItems = state.instances || [];
    const winWorkers = state.workers || [];
    const retries = state.retries || [];
    const queues = state.queues || [];
    const queued = (r) => !r.isWorker && queues.find((v) => v.alias === r.alias && v.session === r.session);
    const retryFor = (r) => !r.isWorker && retries.find((v) => v.alias === r.alias && v.session === r.session);

    const sig = JSON.stringify([
      colabItems,
      winWorkers,
      activeFilter,
      locked(),
      retries,
      queues,
      actions(),
      state.accounts,
    ]);
    if (!force && instSig === sig) return;
    instSig = sig;

    renderKPIs(winWorkers, colabItems);

    const workerRows = winWorkers.map((w) => ({
      isWorker: true,
      worker: w,
      alias: platformLabel(w.platform),
      session: w.name,
      label: w.label,
      gpu: w.gpu,
      cloud: w.online ? "online" : "offline",
      stage: w.busy ? "渲染中" : w.online ? "空闲" : "等待连接",
      job: w.job,
      stamp: w.last_seen,
      bound: w.online,
      named: true,
    }));

    const combined = [...workerRows, ...colabItems];

    $("stop-retries").hidden = !queues.length;
    $("retry-banner").hidden = !queues.length;
    if (queues.length) {
      $("retry-description").textContent =
        queues.filter((v) => v.position === 1).length +
        " 个 Colab 账号正在申请，" +
        queues.filter((v) => v.position > 1).length +
        " 台排队中。关闭窗口会取消后续排队，Windows 节点与已开实例继续运行。";
    }

    const totalOnline = combined.filter((r) => r.cloud === "online").length;
    $("instance-count").textContent = totalOnline;

    const counts = {
      all: combined.length,
      windows: workerRows.length,
      colab: colabItems.length,
      online: totalOnline,
      queued: colabItems.filter((r) => queued(r)).length,
      retry: colabItems.filter((r) => retryFor(r) && !retryFor(r).paused).length,
      offline: combined.filter((r) => r.cloud === "offline").length,
    };
    for (const [k, v] of Object.entries(counts)) {
      const badge = document.querySelector('[data-count="' + k + '"]');
      if (badge) badge.textContent = String(v);
    }

    $("summary").textContent =
      combined.length +
      " 台算力 · " +
      totalOnline +
      " 在线 · " +
      combined.filter((r) => r.stage === "渲染中").length +
      " 渲染中";

    const visible = combined.filter(
      (r) =>
        activeFilter === "all" ||
        (activeFilter === "windows" && r.isWorker) ||
        (activeFilter === "colab" && !r.isWorker) ||
        (activeFilter === "online" && r.cloud === "online") ||
        (activeFilter === "offline" && r.cloud === "offline") ||
        (activeFilter === "retry" && retryFor(r) && !retryFor(r).paused) ||
        (activeFilter === "queued" && queued(r)),
    );

    const available = visible.filter(selectableInstance);
    const keys = new Set(available.map(instanceKey));
    for (const key of picked) if (!keys.has(key)) picked.delete(key);
    const selected = available.filter((r) => picked.has(instanceKey(r)));
    const readyToAttach = selected.filter((r) => !r.bound);

    const selectAll = $("select-instances");
    selectAll.checked = !!available.length && selected.length === available.length;
    selectAll.indeterminate = !!selected.length && selected.length < available.length;
    selectAll.disabled = locked() || !available.length;
    selectAll.onchange = () => {
      picked.clear();
      if (selectAll.checked) for (const r of available) picked.add(instanceKey(r));
      renderInstances(true);
    };

    $("picked-count").textContent = selected.length ? "已选 " + selected.length + " 台" : "";
    $("attach-many").disabled = locked() || !readyToAttach.length;
    $("attach-many").textContent = readyToAttach.length ? "批量接入 (" + readyToAttach.length + ")" : "批量接入";
    $("release-many").disabled = locked() || !selected.length;
    $("release-many").textContent = selected.length ? "批量释放 (" + selected.length + ")" : "批量释放";
    $("attach-many").onclick = () => attachRows(readyToAttach.map((r) => ({ ...identity(r), create: false })));
    $("release-many").onclick = () => release(selected);

    $("instances-body").replaceChildren(
      ...visible.map((r) => {
        const tr = el("tr");
        const check = el("input");
        check.type = "checkbox";
        check.className = "instance-pick";

        if (r.isWorker) {
          check.disabled = true;
          cell(tr, check);
          const nameCell = cell(tr, el("span", r.session, "session-name"));
          if (r.label) nameCell.append(el("small", r.label));
          cell(tr, el("span", r.alias, "account-pill win-pill"));
          cell(tr, gpuTag(r.gpu));
          const chip = el("span", undefined, "cloud " + r.cloud);
          chip.append(el("i", undefined, "dot"), r.cloud === "online" ? "在线" : "离线");
          cell(tr, chip);
          const st = cell(tr, stageBadge(r.stage));
          if (r.job) st.append(el("small", r.job));
          cell(tr, el("span", clock(r.stamp), "mono-time"));
          const ops = el("div", undefined, "ops");
          const rot = btn("密钥", () => rotateWorker(r.worker));
          rot.disabled = locked();
          const rm = btn("移除", () => removeWorker(r.worker), "flat error");
          rm.disabled = locked();
          ops.append(rot, rm);
          cell(tr, ops);
          return tr;
        }

        const key = instanceKey(r);
        check.checked = picked.has(key);
        check.disabled = locked() || !keys.has(key);
        check.setAttribute("aria-label", "选择 " + r.alias + " / " + r.session);
        check.onchange = () => {
          if (check.checked) picked.add(key);
          else picked.delete(key);
          renderInstances(true);
        };
        tr.classList.toggle("selected", check.checked);
        cell(tr, check);
        cell(tr, el("span", r.session, "session-name"));
        cell(tr, el("span", r.alias, "account-pill"));

        const card = cell(tr, gpuTag(r.gpu));
        const request = queued(r);
        if (request?.mode && request.mode !== "fixed") {
          const models = request.gpu_choices?.length
            ? request.gpu_choices.join(" / ")
            : modeLabels[request.mode] || "";
          if (models && models !== r.gpu) card.append(el("small", models));
        }

        const chip = el("span", undefined, "cloud " + r.cloud);
        chip.append(
          el("i", undefined, "dot"),
          { online: "在线", offline: "离线", unknown: "待核实" }[r.cloud] || "待核实",
        );
        cell(tr, chip);

        const retry = retryFor(r);
        const slot = queued(r);
        if (retry) {
          const status = el("span", r.stage, "retry-time");
          if (retry.remaining !== null) {
            status.dataset.retryTime = performance.now() + retry.remaining * 1000;
          }
          const detail = el(
            "small",
            retry.paused ? "需手动跳过" : retry.reason + " · 第 " + retry.number + " 次重试",
          );
          if (retry.detail) {
            detail.title = retry.detail;
            status.title = retry.detail;
          }
          cell(tr, status, detail);
        } else if (slot?.position > 1) {
          cell(tr, stageBadge("排队中"), el("small", "账号内第 " + slot.position + " 台"));
        } else {
          cell(tr, stageBadge(r.stage));
        }

        cell(tr, el("span", clock(r.stamp), "mono-time"));

        const ops = el("div", undefined, "ops");
        if (slot?.position === 1) {
          const skip = btn("跳过此台", () => stopRetries(r), "flat error");
          skip.title = "跳过后续重试。已发出的申请仍可能成功并计费。";
          ops.append(skip);
        } else if (slot) {
          ops.append(el("span", "等待前一台", "ops-label"));
        } else if (activeAction(r)) {
          ops.append(el("span", activeAction(r).kind === "release" ? "释放中" : "接入中", "ops-label"));
        } else if (selectableInstance(r)) {
          if (!r.bound) {
            const attach = btn("接入", () => attachRows([{ ...identity(r), create: false }]));
            attach.disabled = locked();
            ops.append(attach);
          } else {
            ops.append(el("span", "已接入", "ops-label"));
          }
          const stop = btn("释放", () => release([r]), "flat error");
          stop.disabled = locked();
          ops.append(stop);
        } else {
          ops.append(el("span", r.bound ? (r.stage === "暂停派单" ? "已暂停" : "已接入") : "—", "ops-label"));
        }
        cell(tr, ops);
        return tr;
      }),
    );

    const hasRows = visible.length > 0;
    $("no-instances").hidden = hasRows;
    if (!hasRows) {
      if (activeFilter !== "all") {
        $("empty-inst-title").textContent = "没有符合筛选条件的算力";
        $("empty-inst-desc").textContent = "可切换到「全部」查看，或点击右上角「添加」接入 Windows 节点 / Colab GPU。";
        $("empty-add-win-btn").hidden = true;
        $("empty-add-colab-btn").hidden = true;
      } else {
        $("empty-inst-title").textContent = "暂无在线的渲染算力";
        $("empty-inst-desc").textContent = "点击右上角「添加」，即可接入局域网 Windows 显卡电脑或开启 Colab GPU。";
        $("empty-add-win-btn").hidden = false;
        $("empty-add-colab-btn").hidden = false;
      }
    }

    countdown();
    $("manual").disabled = locked() || !state.accounts.length;
  }

  function renderLogs(force = false) {
    const raw = state.logs || [];
    const sig = JSON.stringify([raw, logQuery]);
    if (!force && sig === logSig) return;
    logSig = sig;
    const box = $("log-list");
    const tail = box.scrollHeight - box.clientHeight - box.scrollTop < 36;
    const filtered = logQuery ? raw.filter((line) => line.toLowerCase().includes(logQuery)) : raw;

    box.replaceChildren(
      ...filtered.map((line) => {
        const m = line.match(/^(\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}|\d{2}:\d{2}:\d{2})\s+(.*)$/);
        const cls =
          /失败|错误|断开|被拒|失效|未确认|未找到|暂停/.test(line)
            ? "is-err"
            : /重试|限流|等待|跳过|核对/.test(line)
              ? "is-warn"
              : /已准备好|已接入|通过|已释放|已启动|已恢复|已刷新|已创建/.test(line)
                ? "is-ok"
                : "";
        const row = el("div", undefined, "log-row" + (cls ? " " + cls : ""));
        if (m) row.append(el("span", m[1], "log-ts"), el("span", m[2]));
        else row.append(el("span", line));
        return row;
      }),
    );
    if (tail) box.scrollTop = box.scrollHeight;
  }

  function render(force = false) {
    if (!state) return;
    renderInstances(force);
    renderWorkers(force);
    renderAccounts(force);
    renderLogs(force);
    if ($("launch-modal").open) renderLaunchModal();

    const isRef = refreshing || !!state.refreshing;
    $("refresh").disabled = locked() || isRef;
    $("refresh").classList.toggle("spinning", isRef);
    $("refresh").querySelector("span").textContent = isRef ? "刷新中…" : "刷新算力";
    $("open-launch").disabled = locked();

    $("setup").hidden = state.running;
    $("connected").hidden = !state.running;
    $("test-lan").hidden = !state.running;
    $("test-lan").disabled = locked();
    $("power-button").textContent = state.running ? "停止内网接口" : "启动内网接口";
    $("power-button").className = state.running ? "danger" : "primary";
    $("power-button").disabled = locked() || working();

    $("status").textContent = offline ? "主机连接中断" : state.running ? "内网接口在线" : "接口未启动";
    $("connection").classList.toggle("online", !offline && state.running);
    for (const id of ["console", "copy", "copy2", "docs", "open-console-btn"]) {
      $(id).disabled = offline || !state.running;
    }

    $("instruction").textContent = state.agent;
    $("url").textContent = state.url;
    if (!edited || state.running) {
      $("host").value = state.host;
      $("port").value = state.port;
      edited = false;
    }

    const hasQueues = !!state.queues?.length;
    $("sync").classList.toggle("busy-sync", hasQueues);
    $("sync").textContent = offline
      ? "连接中断"
      : hasQueues
        ? "正在申请 " + state.queues.length + " 台"
        : lastRefresh
          ? "刷新于 " + clock(lastRefresh)
          : "";
  }

  $("host").oninput = $("port").oninput = () => {
    edited = true;
  };

  $("power-button").onclick = async () => {
    if (!state.running) return attachRows([]);
    if (
      await ask(
        "停止内网接口？",
        "正在渲染的任务可能中断，Windows 节点会暂停接单。Colab 云端实例仍会继续计费，收工请先释放。",
        [],
        "停止接口",
        true,
      )
    ) {
      await perform("shutdown");
    }
  };

  $("test-lan").onclick = () => perform("test");

  async function poll() {
    if (loading) return loading;
    loading = (async () => {
      try {
        state = await api.state();
        for (const [token, rows] of localJobs) {
          if (
            rows.some((r) =>
              state.operations?.some((op) => op.alias === r.alias && op.session === r.session),
            )
          ) {
            localJobs.delete(token);
          }
        }
        offline = false;
      } catch {
        offline = true;
      }
      render();
    })();
    try {
      await loading;
    } finally {
      loading = null;
    }
  }

  async function perform(method, ...args) {
    if (["copy_agent", "copy_text", "open_console", "open_docs"].includes(method) && !offline) {
      try {
        const result = await api[method](...args);
        notify(result.message, !result.ok);
      } catch {
        notify("请检查管理端连接。", true);
      }
      return;
    }
    if (locked()) return;
    const token = Symbol();
    const scoped = (method === "launch" || method === "release_many") && args[0].length;
    if (scoped) {
      const rows = args[0];
      if (conflict(rows)) return notify("所选实例正在处理。", true);
      localJobs.set(
        token,
        rows.map((r) => ({ ...r, kind: method === "launch" ? "launch" : "release" })),
      );
    } else if (method === "refresh") {
      if (refreshing) return;
      refreshing = true;
    } else {
      pending = method;
    }
    render();
    let result;
    try {
      result = await api[method](...args);
    } catch {
      result = { ok: false, message: "操作未确认，请先核对状态。" };
    }
    if (method === "refresh" && result.ok) lastRefresh = Date.now() / 1000;
    if (loading) await loading;
    await poll();
    if (scoped) localJobs.delete(token);
    else if (method === "refresh") refreshing = false;
    else pending = "";
    render(true);
    notify(result.message, !result.ok);
    return result;
  }

  $("refresh").onclick = () => perform("refresh");
  $("copy").onclick = $("copy2").onclick = () => perform("copy_agent");
  $("console").onclick = $("open-console-btn").onclick = () => perform("open_console");
  $("docs").onclick = () => perform("open_docs");

  async function connect() {
    if (api || typeof window.pywebview?.api?.state !== "function") return;
    api = window.pywebview.api;
    $("standalone").hidden = true;
    await poll();
    setInterval(poll, 1800);
    setInterval(countdown, 250);
    if (state?.accounts.length) perform("refresh");
    setInterval(() => {
      if (
        !locked() &&
        state?.accounts.length &&
        !$("instances").hidden &&
        !$("confirmation").open &&
        !$("launch-modal").open
      ) {
        perform("refresh");
      }
    }, 180000);
  }

  window.addEventListener("pywebviewready", connect);
  connect();
  setTimeout(() => {
    if (!api) $("standalone").hidden = false;
  }, 1400);
})();
