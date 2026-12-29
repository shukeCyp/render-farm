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

  function btn(text, click, cls = "", title = "") {
    const n = el("button", text, cls);
    n.type = "button";
    if (title) n.title = title;
    n.onclick = click;
    return n;
  }

  function cell(tr, ...children) {
    const td = el("td");
    td.append(...children);
    tr.append(td);
    return td;
  }

  const clock = (t) => (t ? new Date(t * 1000).toLocaleTimeString("zh-CN", { hour12: false }) : "—");
  const fmtGb = (b) => (Number.isFinite(b) ? (b / 1024 ** 3).toFixed(1) : "0.0");
  const fmtBytes = (b) => {
    if (!Number.isFinite(b) || b <= 0) return "—";
    if (b < 1024 * 1024) return Math.ceil(b / 1024) + " KB";
    if (b < 1024 ** 3) return (b / (1024 * 1024)).toFixed(1) + " MB";
    return (b / 1024 ** 3).toFixed(2) + " GB";
  };
  const fmtDur = (sec) => {
    if (!Number.isFinite(sec) || sec < 0) return "—";
    const s = Math.floor(sec);
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const r = s % 60;
    const pad = (v) => String(v).padStart(2, "0");
    if (h > 0) return h + ":" + pad(m) + ":" + pad(r);
    return pad(m) + ":" + pad(r);
  };
  const fmtUptime = (sec) => {
    if (!Number.isFinite(sec) || sec <= 0) return "";
    const m = Math.floor(sec / 60);
    if (m < 60) return m + "分钟";
    const h = Math.floor(m / 60);
    if (h < 24) return h + "小时" + (m % 60 ? (m % 60) + "分" : "");
    return Math.floor(h / 24) + "天" + (h % 24) + "小时";
  };
  const engineLabel = (e) => ({ cycles: "Cycles", eevee: "EEVEE", workbench: "Workbench" }[e] || "Cycles");
  const jobSummary = (j) => {
    const o = j.options || {};
    if (j.kind === "ffmpeg") return "FFmpeg" + (o.height ? " · " + o.height + "p" : "");
    const parts = [engineLabel(o.engine)];
    if (o.all_frames) parts.push("整镜头连渲");
    else if (o.frame_end !== undefined) parts.push("帧 " + (o.frame || 1) + "–" + o.frame_end);
    else if (o.frame !== undefined) parts.push("第 " + o.frame + " 帧");
    if (o.samples) parts.push(o.samples + "采样");
    if (o.width && o.height) parts.push(o.width + "×" + o.height);
    return parts.join(" · ");
  };

  const actionNames = {
    pause: "暂停接单",
    resume: "恢复接单",
    cleanup: "清理本地目录",
    restart: "重启节点",
    update: "远程更新 EXE",
    stop: "停止节点",
  };
  const statusLabels = {
    running: "渲染中",
    queued: "排队中",
    succeeded: "已完成",
    failed: "失败",
    cancelled: "已取消",
  };

  let state = null;
  let stateAtMs = 0;
  let api = null;
  let pending = "";
  let loading = false;
  let offline = true;
  let noticeTimer = null;
  let edited = false;
  let activeFilter = "all";
  let activeTaskFilter = "all";
  let taskQuery = "";
  let logQuery = "";
  let nodeSig = "";
  let taskSig = "";
  let liveSig = "";
  let logSig = "";
  let modalCred = null;

  const locked = () => !!(offline || pending || state?.busy);
  const driftSec = () => (stateAtMs ? Math.max(0, (Date.now() - stateAtMs) / 1000) : 0);

  function notify(msg, error = false) {
    clearTimeout(noticeTimer);
    $("notice").textContent = msg;
    $("notice").classList.toggle("error", error);
    $("notice").hidden = false;
    noticeTimer = setTimeout(() => {
      $("notice").hidden = true;
    }, error ? 6800 : 3200);
  }

  function view(id) {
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
  $("kpi-jobs-card").onclick = $("live-to-tasks").onclick = () => view("tasks");
  $("latest").onclick = () => {
    $("log-list").scrollTop = $("log-list").scrollHeight;
  };
  $("log-filter").oninput = () => {
    logQuery = $("log-filter").value.trim().toLowerCase();
    renderLogs(true);
  };
  $("task-search").oninput = () => {
    taskQuery = $("task-search").value.trim().toLowerCase();
    renderTasks(true);
  };

  function ask(title, body, lines, action, danger = false) {
    const dialog = $("confirmation");
    $("question").textContent = title;
    $("consequence").textContent = body;
    $("details").replaceChildren(...lines.map((t) => el("li", t)));
    $("details").hidden = !lines.length;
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

  async function perform(name, ...args) {
    if (!api || offline) return { ok: false };
    const exclusive = name === "start_lan" || name === "shutdown" || name === "fetch_windows_exe";
    if (exclusive && locked()) return { ok: false };
    if (exclusive) {
      pending = name;
      syncControls();
    }
    try {
      const res = await api[name](...args);
      if (res && res.message) notify(res.message, !res.ok);
      await poll();
      return res || { ok: false };
    } catch {
      notify("操作失败，请检查管理端状态。", true);
      return { ok: false };
    } finally {
      if (exclusive) {
        pending = "";
        syncControls();
      }
    }
  }

  function startLan() {
    const host = state?.running ? state.host : $("host").value.trim() || state?.host || "";
    const port = state?.running ? state.port : Number($("port").value) || state?.port || 8765;
    if (!host || !Number.isInteger(port) || port < 1024 || port > 65535) {
      view("agent");
      return notify("请先检查内网 IP 和监听端口（1024–65535）。", true);
    }
    return perform("start_lan", host, port);
  }

  // Add Node modal
  function openAddModal(cred = null) {
    if (!state) return;
    modalCred = cred;
    if (!cred) {
      const existing = new Set((state.workers || []).map((w) => w.name));
      let idx = 1;
      while (existing.has("win-pc" + idx)) idx++;
      $("win-node-name").value = "win-pc" + idx;
    }
    renderAddModal();
    $("add-modal").showModal();
    $("add-modal").focus({ preventScroll: true });
  }

  function renderAddModal() {
    if (!state) return;
    $("modal-lan-warn").hidden = !!state.running;
    $("modal-start-lan").disabled = locked();
    const setupUrl = state.setup_url || "http://" + state.host + ":" + state.port + "/windows";
    $("modal-setup-url").textContent = setupUrl;
    const validName = /^[a-zA-Z0-9_-]{1,48}$/.test($("win-node-name").value.trim());
    $("win-create-btn").disabled = locked() || !validName;
    $("win-cred-box").hidden = !modalCred;
    if (modalCred) {
      $("win-cred-title").textContent = "节点「" + modalCred.name + "」接入凭证（关闭后不再显示）";
      $("win-cred-url").textContent = modalCred.url;
      $("win-cred-token").textContent = modalCred.token;
      $("win-cred-cmd").textContent = modalCred.command;
    }
  }

  // Storage policy modal
  function openStorageModal() {
    if (!state) return;
    const pol = state.stats?.storage_policy || { auto_cleanup: true, threshold_gib: 32 };
    $("st-auto-toggle").checked = !!pol.auto_cleanup;
    $("st-threshold-input").value = String(pol.threshold_gib || 32);
    const maxGb = Math.max(4, Math.round((state.stats?.storage_max_bytes || 64 * 1024 ** 3) / 1024 ** 3));
    $("st-threshold-input").max = String(maxGb);
    renderStorageModal();
    $("storage-modal").showModal();
    $("storage-modal").focus({ preventScroll: true });
  }

  function renderStorageModal() {
    if (!state) return;
    const st = state.stats || {};
    const used = st.storage_used_bytes || 0;
    const limit = st.storage_max_bytes || 64 * 1024 ** 3;
    const pct = Math.min(100, Math.round((used / Math.max(1, limit)) * 100));
    $("st-usage-label").textContent = fmtGb(used) + " / " + fmtGb(limit) + " GB (" + pct + "%)";
    const bar = $("st-usage-bar");
    bar.style.width = pct + "%";
    bar.className = pct >= 80 ? "high" : pct >= 55 ? "mid" : "";
    const pol = st.storage_policy || {};
    $("st-last-auto").textContent = pol.last_cleanup
      ? "上次自动清理：" + clock(pol.last_cleanup) + " · 清理 " + pol.last_removed + " 项，释放 " + fmtBytes(pol.last_freed_bytes)
      : "自动清理就绪：将在超过阈值时自动淘汰最旧历史任务";
    const onlineCount = (state.workers || []).filter((w) => w.online).length;
    $("st-clean-workers").disabled = locked() || !onlineCount;
    $("st-purge-failed").disabled = locked();
    $("st-purge-all").disabled = locked();
    $("st-save-policy").disabled = locked();
  }

  // Global wiring
  $("open-add").onclick = $("empty-add-btn").onclick = () => openAddModal();
  $("add-close").onclick = $("add-done-btn").onclick = () => {
    modalCred = null;
    $("add-modal").close();
  };
  $("add-modal").addEventListener("click", (e) => {
    if (e.target === $("add-modal")) {
      modalCred = null;
      $("add-modal").close();
    }
  });
  $("open-storage-btn").onclick =
    $("kpi-storage-card").onclick =
    $("tasks-storage-cfg").onclick =
    $("agent-open-storage").onclick =
      () => openStorageModal();
  $("storage-close").onclick = $("storage-done").onclick = () => $("storage-modal").close();
  $("storage-modal").addEventListener("click", (e) => {
    if (e.target === $("storage-modal")) $("storage-modal").close();
  });
  for (const b of all(".preset-btn[data-gb]")) {
    b.onclick = () => {
      $("st-threshold-input").value = b.dataset.gb;
    };
  }
  $("st-save-policy").onclick = async () => {
    const auto = $("st-auto-toggle").checked;
    const gb = Number($("st-threshold-input").value);
    if (!Number.isFinite(gb) || gb < 1) return notify("请输入有效的清理阈值（GB）。", true);
    await perform("set_storage_policy", auto, gb);
    renderStorageModal();
  };

  async function purge(scope) {
    if (locked()) return;
    if (scope === "all_done") {
      const yes = await ask(
        "主控手动全部清理",
        "将清空主控磁盘上所有已完成、失败和已取消的任务记录及对应 .blend / .zip 文件以释放空间。正在运行和排队中的任务不会受影响。",
        [],
        "确认全部清理",
        true,
      );
      if (!yes) return;
    }
    await perform("purge_jobs", scope);
    if ($("storage-modal").open) renderStorageModal();
  }

  $("tasks-purge-failed").onclick = $("st-purge-failed").onclick = () => purge("failed");
  $("tasks-purge-all").onclick = $("st-purge-all").onclick = () => purge("all_done");
  $("st-clean-workers").onclick = () => controlAll("cleanup");
  $("sample-btn").onclick = $("tasks-sample-btn").onclick = () => perform("submit_sample");

  $("win-node-name").oninput = () => renderAddModal();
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
        modalCred = res;
        await poll();
        renderAddModal();
      }
    } catch {
      notify("签发节点密钥失败。", true);
    }
  };
  $("win-copy-url").onclick = () => modalCred && perform("copy_text", modalCred.url, "主控地址");
  $("win-copy-token").onclick = () => modalCred && perform("copy_text", modalCred.token, "节点密钥");
  $("win-copy-cmd").onclick = () => modalCred && perform("copy_text", modalCred.command, "启动命令");
  $("modal-copy-setup").onclick = $("copy-setup-url").onclick = $("empty-copy-url").onclick = () => {
    if (!state) return;
    const setupUrl = state.setup_url || "http://" + state.host + ":" + state.port + "/windows";
    perform("copy_text", setupUrl, "Windows 节点下载页网址");
  };
  $("modal-open-setup").onclick = $("open-setup-url").onclick = $("open-win-nav").onclick = $("open-win-btn").onclick = () =>
    perform("open_windows_page");
  $("console").onclick = $("open-console-btn").onclick = () => perform("open_console");
  $("docs").onclick = () => perform("open_docs");
  $("copy").onclick = $("copy2").onclick = () => perform("copy_agent");
  $("test-lan").onclick = () => perform("test");
  $("fetch-exe").onclick = $("kpi-exe-card").onclick = () => perform("fetch_windows_exe");
  $("lan-banner-start").onclick = $("modal-start-lan").onclick = () => startLan();
  $("clear-reports-btn").onclick = () => perform("clear_reports");
  $("open-reports-page").onclick = () => perform("open_windows_page");

  $("power-button").onclick = async () => {
    if (!state || locked()) return;
    if (!state.running) {
      await startLan();
      return;
    }
    const onlineCount = (state.workers || []).filter((w) => w.online).length;
    const yes = await ask(
      "停止内网主控服务",
      onlineCount
        ? "当前仍有 " + onlineCount + " 台 Windows 子电脑在线连接。停止后子电脑会自动保持等待，待重启本服务后自动重连。"
        : "停止后同网段渲染接口与节点下载页将暂停访问。",
      [],
      "停止服务",
      true,
    );
    if (yes) await perform("shutdown");
  };

  for (const tab of all("#filter-pills button[data-filter]")) {
    tab.onclick = () => {
      activeFilter = tab.dataset.filter;
      for (const b of all("#filter-pills button[data-filter]")) {
        b.setAttribute("aria-selected", String(b.dataset.filter === activeFilter));
      }
      renderNodes(true);
    };
  }
  for (const tab of all("#task-filter-pills button[data-task-filter]")) {
    tab.onclick = () => {
      activeTaskFilter = tab.dataset.taskFilter;
      for (const b of all("#task-filter-pills button[data-task-filter]")) {
        b.setAttribute("aria-selected", String(b.dataset.taskFilter === activeTaskFilter));
      }
      renderTasks(true);
    };
  }

  // Batch & single-node remote control
  async function controlAll(action, confirmMsg = "") {
    if (!state || locked()) return;
    const onlineWorkers = (state.workers || []).filter((w) => w.online);
    if (!onlineWorkers.length) return notify("当前没有在线的渲染节点。", true);
    if (confirmMsg) {
      const yes = await ask(
        "全集群指令 · " + actionNames[action],
        confirmMsg,
        onlineWorkers.map((w) => w.name + (w.ip ? " (" + w.ip + ")" : "")),
        "确认下发",
        action === "stop",
      );
      if (!yes) return;
    }
    await perform("control_all_workers", action);
  }

  $("all-resume").onclick = () => controlAll("resume");
  $("all-pause").onclick = () => controlAll("pause");
  $("all-cleanup").onclick = () => controlAll("cleanup");
  $("all-restart").onclick = () =>
    controlAll("restart", "将向全部在线子电脑下发重启指令，节点会在当前任务结束后自动重启重连。");
  $("all-update").onclick = () =>
    controlAll(
      "update",
      "将向全部在线子电脑推送主控机缓存的最新 render-node.exe，校验 SHA-256 后自动覆盖并重启上线。",
    );

  async function controlOne(w, action) {
    if (locked()) return;
    if (action === "stop" || action === "update") {
      const msg =
        action === "stop"
          ? "节点 " + w.name + " 收到指令后将退出运行（不会卸载开机自启）。确定停止吗？"
          : "将把主控机缓存的新版 render-node.exe 推送到 " + w.name + " 并自动重启上线。";
      const yes = await ask("远程指令 · " + actionNames[action], msg, [], "确认下发", action === "stop");
      if (!yes) return;
    }
    await perform("control_worker", w.name, action);
  }

  async function rotateWorker(w) {
    if (locked()) return;
    const yes = await ask(
      "轮换节点密钥 · " + w.name,
      "轮换后旧密钥失效；同局域网运行 render-node.exe 的子电脑会自动重新注册上线。",
      [],
      "确认轮换",
      false,
    );
    if (!yes) return;
    try {
      const res = await api.rotate_worker(w.name);
      notify(res.message, !res.ok);
      if (res.ok) {
        await poll();
        openAddModal(res);
      }
    } catch {
      notify("轮换密钥失败。", true);
    }
  }

  async function removeWorker(w) {
    if (locked()) return;
    const yes = await ask(
      "移除渲染节点 · " + w.name,
      "移除后撤销该节点的访问凭证，其历史记录也将从节点列表清除。",
      [],
      "确认移除",
      true,
    );
    if (!yes) return;
    await perform("remove_worker", w.name);
  }

  async function cancelJob(j) {
    if (locked()) return;
    const yes = await ask(
      "取消任务 · " + j.name,
      j.status === "running"
        ? "该任务正在节点 " + (j.worker || "GPU") + " 上渲染，取消后节点会在下一次心跳中止渲染。"
        : "确定从排队队列中取消该任务吗？",
      [],
      "确认取消",
      true,
    );
    if (!yes) return;
    await perform("cancel_job", j.id);
  }

  async function stopPartialJob(j) {
    if (locked() || j.stop_partial) return;
    const yes = await ask(
      "提前收尾并取回已渲帧 · " + j.name,
      "节点 " + (j.worker || "GPU") + " 将在当前帧完成后停止后续帧，并把已渲染完成的 PNG 打包回传供下载。",
      [],
      "确认收尾",
      false,
    );
    if (!yes) return;
    await perform("stop_partial_job", j.id);
  }

  async function retryJob(j) {
    if (locked()) return;
    await perform("retry_job", j.id);
  }

  function renderLiveBoard(force = false) {
    const jobs = (state.jobs || []).filter((j) => j.status === "running");
    const sig = JSON.stringify([jobs.map((j) => [j.id, j.worker, j.name, j.started_at]), locked()]);
    $("live-count").textContent = jobs.length + " 个任务运行中";
    $("live-dot").classList.toggle("active", jobs.length > 0);
    $("live-empty").hidden = jobs.length > 0;
    $("live-cards").hidden = jobs.length === 0;
    if (!force && sig === liveSig) {
      updateLiveTimers();
      return;
    }
    liveSig = sig;
    const d = driftSec();
    $("live-cards").replaceChildren(
      ...jobs.map((j) => {
        const card = el("div", undefined, "live-card");
        const top = el("div", undefined, "live-card-top");
        const nodeName = j.worker_label || j.worker || "GPU 节点";
        const badge = el("span", nodeName + (j.worker_ip ? " · " + j.worker_ip : ""), "tag gpu-LOCAL");
        const timer = el("strong", "已渲 " + fmtDur((j.duration_sec || 0) + d), "live-timer");
        timer.dataset.baseDur = String(j.duration_sec || 0);
        timer.dataset.prefix = "已渲 ";
        top.append(badge, timer);

        const mid = el("div", undefined, "live-card-mid");
        mid.append(el("b", j.name), el("small", jobSummary(j) + " · 输入 " + fmtBytes(j.input_bytes)));

        const foot = el("div", undefined, "live-card-foot");
        foot.append(
          el("span", "开始于 " + clock(j.started_at || j.updated_at) + " · #" + j.id.slice(0, 8), "helper"),
          btn("取消", () => cancelJob(j), "flat error sm"),
        );
        card.append(top, mid, foot);
        return card;
      }),
    );
  }

  function matchNodeFilter(w) {
    if (activeFilter === "online") return w.online;
    if (activeFilter === "busy") return w.online && w.busy;
    if (activeFilter === "paused") return w.online && w.paused;
    if (activeFilter === "offline") return !w.online;
    return true;
  }

  function renderNodes(force = false) {
    const workers = state.workers || [];
    const online = workers.filter((w) => w.online);
    const busy = online.filter((w) => w.busy);
    const paused = online.filter((w) => w.paused);
    const idle = online.filter((w) => !w.busy && !w.paused);
    const offlineRows = workers.filter((w) => !w.online);

    $("node-count").textContent = online.length + " / " + workers.length;
    $("kpi-online").textContent = online.length + " / " + workers.length;
    $("kpi-online-sub").textContent =
      "空闲 " + idle.length + " · 渲染中 " + busy.length + " · 已暂停 " + paused.length;

    const st = state.stats || {};
    const activeTasks = (st.running || 0) + (st.queued || 0);
    $("task-count").textContent = String(activeTasks);
    $("kpi-jobs").textContent = (st.running || 0) + " 渲染中";
    $("kpi-jobs-sub").textContent =
      "排队 " +
      (st.queued || 0) +
      " · 完成 " +
      (st.succeeded || 0) +
      " · 均耗时 " +
      (st.avg_duration_sec ? fmtDur(st.avg_duration_sec) : "—");

    const used = st.storage_used_bytes || 0;
    const limit = st.storage_max_bytes || 64 * 1024 ** 3;
    const pct = Math.min(100, Math.round((used / Math.max(1, limit)) * 100));
    const pol = st.storage_policy || { auto_cleanup: true, threshold_gib: 32 };
    $("kpi-storage").textContent = fmtGb(used) + " / " + fmtGb(limit) + " GB";
    const sBar = $("kpi-storage-bar");
    sBar.style.width = pct + "%";
    sBar.className = pct >= 80 ? "high" : pct >= 55 ? "mid" : "";
    $("kpi-storage-sub").textContent = pol.auto_cleanup
      ? "自动清理阈值 " + pol.threshold_gib + " GB（已开启）"
      : "按阈值自动清理已关闭";
    $("agent-storage-summary").textContent =
      "当前占用 " +
      fmtGb(used) +
      " / " +
      fmtGb(limit) +
      " GB（" +
      pct +
      "%）· " +
      (pol.auto_cleanup ? "超过 " + pol.threshold_gib + " GB 自动清理旧任务" : "自动清理已关闭");
    $("tasks-storage-note").textContent =
      "主控存储：" + fmtGb(used) + " / " + fmtGb(limit) + " GB" + (pol.auto_cleanup ? "（>" + pol.threshold_gib + " GB 自动清理）" : "");

    const exe = state.exe || {};
    if (exe.available) {
      const mb = (exe.size / (1024 * 1024)).toFixed(1);
      $("kpi-exe").textContent = "已就绪 · " + mb + " MB";
      $("kpi-exe-sub").textContent = "v" + (exe.version || state.version) + " · 内网直下与远程更新";
      $("exe-pill").textContent = "EXE 已缓存 (" + mb + " MB)";
      $("exe-pill").classList.add("ready");
    } else {
      $("kpi-exe").textContent = "未缓存";
      $("kpi-exe-sub").textContent = "点击拉取最新 render-node.exe";
      $("exe-pill").textContent = "未缓存 EXE";
      $("exe-pill").classList.remove("ready");
    }

    const counts = {
      all: workers.length,
      online: online.length,
      busy: busy.length,
      paused: paused.length,
      offline: offlineRows.length,
    };
    for (const [key, val] of Object.entries(counts)) {
      const badge = document.querySelector('#filter-pills [data-count="' + key + '"]');
      if (badge) badge.textContent = String(val);
    }

    const setupUrl = state.setup_url || "http://" + state.host + ":" + state.port + "/windows";
    $("setup-url-text").textContent = setupUrl;
    $("lan-banner").hidden = !!state.running;

    const filtered = workers.filter(matchNodeFilter);
    const sig = JSON.stringify([
      filtered.map((w) => [w.name, w.online, w.busy, w.paused, w.job, w.ip, w.disk_free_gb, w.status_note, w.pending_commands]),
      activeFilter,
      locked(),
      !!exe.available,
    ]);
    if (!force && sig === nodeSig) return;
    nodeSig = sig;

    $("no-nodes").hidden = filtered.length > 0;
    const d = driftSec();
    $("nodes-body").replaceChildren(
      ...filtered.map((w) => {
        const tr = el("tr");
        const metaParts = [];
        if (w.ip) metaParts.push(w.ip);
        if (w.version) metaParts.push("v" + w.version);
        const up = fmtUptime(w.uptime_sec);
        if (w.online && up) metaParts.push("在线 " + up);
        cell(tr, el("b", w.name, "session-name"), el("small", metaParts.join(" · ") || "等待首次上线"));

        const hw = el("div", undefined, "hw-cell");
        const gpuLabel = w.label || (w.gpu === "LOCAL" ? "Windows NVIDIA" : w.gpu || "NVIDIA");
        hw.append(el("span", gpuLabel, "tag gpu-LOCAL"));
        cell(tr, hw, el("small", w.blender || (w.online ? "Blender 已就绪" : "—")));

        const diskText = w.disk_free_gb > 0 ? w.disk_free_gb.toFixed(1) + " GB 剩余" : "—";
        const cleanupText = w.last_cleanup ? "清理 " + clock(w.last_cleanup) : "自动清理已启用";
        const diskCls = w.disk_free_gb > 0 && w.disk_free_gb < 15 ? "warn-text" : "";
        cell(tr, el("span", diskText, diskCls), el("small", cleanupText));

        let pillText = "离线";
        let pillCls = "stage-pill";
        if (w.online) {
          if (w.busy) {
            pillText = "渲染中";
            pillCls = "stage-pill busy";
          } else if (w.paused) {
            pillText = "已暂停";
            pillCls = "stage-pill warn";
          } else {
            pillText = "在线空闲";
            pillCls = "stage-pill idle";
          }
        }
        const statusWrap = el("div", undefined, "status-stack");
        statusWrap.append(el("span", pillText, pillCls));
        if (w.pending_commands && w.pending_commands.length) {
          const cmds = w.pending_commands.map((a) => actionNames[a] || a).join(" / ");
          statusWrap.append(el("span", "指令: " + cmds, "mini-badge warn"));
        }
        cell(tr, statusWrap, el("small", w.status_note || (w.online ? "受主控托管中" : "等待节点启动")));

        if (w.busy && w.job) {
          const tSpan = el("small", "已渲 " + fmtDur((w.job_elapsed_sec || 0) + d), "live-timer-inline");
          tSpan.dataset.baseDur = String(w.job_elapsed_sec || 0);
          tSpan.dataset.prefix = "已渲 ";
          cell(tr, el("b", w.job), tSpan);
        } else {
          cell(tr, el("span", w.online ? "空闲待命" : "—", "mono-time"), el("small", "心跳 " + clock(w.last_seen)));
        }

        const ops = el("div", undefined, "ops");
        const off = locked() || !w.online;
        const toggleBtn = btn(
          w.paused ? "恢复" : "暂停",
          () => controlOne(w, w.paused ? "resume" : "pause"),
          w.paused ? "primary sm" : "sm",
        );
        toggleBtn.disabled = off;
        const cleanBtn = btn("清理", () => controlOne(w, "cleanup"), "sm");
        cleanBtn.disabled = off;
        const restartBtn = btn("重启", () => controlOne(w, "restart"), "sm");
        restartBtn.disabled = off;
        const updateBtn = btn("更新", () => controlOne(w, "update"), "sm");
        updateBtn.disabled = off || !exe.available;
        const stopBtn = btn("停止", () => controlOne(w, "stop"), "flat error sm");
        stopBtn.disabled = off;
        const keyBtn = btn("密钥", () => rotateWorker(w), "flat sm");
        keyBtn.disabled = locked();
        const delBtn = btn("移除", () => removeWorker(w), "flat error sm");
        delBtn.disabled = locked();
        ops.append(toggleBtn, cleanBtn, restartBtn, updateBtn, stopBtn, keyBtn, delBtn);
        cell(tr, ops);
        return tr;
      }),
    );
  }

  function buildTaskRow(j) {
    const tr = el("tr");
    const d = driftSec();

    // 1. Name + render params + file sizes
    const sizeInfo =
      "输入 " + fmtBytes(j.input_bytes) + (j.result_bytes ? " → 输出 " + fmtBytes(j.result_bytes) : "");
    cell(tr, el("b", j.name), el("small", jobSummary(j) + " · " + sizeInfo));

    // 2. Worker node
    if (j.worker) {
      const wLabel = j.worker_label || j.worker;
      cell(tr, el("span", wLabel, "session-name"), el("small", j.worker_ip || j.worker));
    } else {
      cell(tr, el("span", j.status === "queued" ? "等待主控分配" : "—", "helper"));
    }

    // 3. Status + error
    const sCls =
      j.status === "running"
        ? "stage-pill busy"
        : j.status === "succeeded"
          ? "stage-pill idle"
          : j.status === "queued"
            ? "stage-pill warn"
            : j.status === "failed"
              ? "stage-pill err"
              : "stage-pill";
    const statusText = j.status === "running" && j.stop_partial ? "收尾中" : (statusLabels[j.status] || j.status);
    const statusChildren = [el("span", statusText, sCls)];
    if (j.error) statusChildren.push(el("small", j.error, "err-text"));
    else if (j.note) statusChildren.push(el("small", j.note));
    else if (j.attempts > 1) statusChildren.push(el("small", "第 " + j.attempts + " 次尝试"));
    cell(tr, ...statusChildren);

    // 4. Render duration + queue wait time
    if (j.status === "running") {
      const live = el("b", "已渲 " + fmtDur((j.duration_sec || 0) + d), "live-timer-inline");
      live.dataset.baseDur = String(j.duration_sec || 0);
      live.dataset.prefix = "已渲 ";
      cell(tr, live, el("small", j.wait_sec ? "排队 " + fmtDur(j.wait_sec) : "立即开始"));
    } else if (j.status === "queued") {
      const waitEl = el("span", "排队 " + fmtDur((j.wait_sec || 0) + d), "mono-time");
      waitEl.dataset.baseDur = String(j.wait_sec || 0);
      waitEl.dataset.prefix = "排队 ";
      cell(tr, waitEl, el("small", "尚未开始渲染"));
    } else {
      const durTxt = j.duration_sec > 0 ? "耗时 " + fmtDur(j.duration_sec) : "—";
      cell(tr, el("span", durTxt, "mono-time"), el("small", j.wait_sec ? "排队 " + fmtDur(j.wait_sec) : ""));
    }

    // 5. Timestamps
    const subTime = clock(j.created_at);
    const endTime = j.finished_at ? clock(j.finished_at) : j.started_at ? "始 " + clock(j.started_at) : "—";
    cell(tr, el("span", subTime, "mono-time"), el("small", endTime));

    // 6. Actions
    const ops = el("div", undefined, "ops");
    if (j.status === "running" || j.status === "queued") {
      const isSeq = j.kind === "blender" && (j.options?.all_frames || j.options?.frame_end !== undefined);
      if (j.status === "running" && isSeq) {
        const pBtn = btn(j.stop_partial ? "收尾中" : "收尾取回", () => stopPartialJob(j), "sm");
        pBtn.disabled = locked() || Boolean(j.stop_partial);
        ops.append(pBtn);
      }
      const cBtn = btn("取消", () => cancelJob(j), "flat error sm");
      cBtn.disabled = locked();
      ops.append(cBtn);
    } else if (j.status === "failed" || j.status === "cancelled") {
      const rBtn = btn("重试", () => retryJob(j), "sm", "直接使用主控已保存的 .blend 重新入队");
      rBtn.disabled = locked();
      ops.append(rBtn);
    } else {
      ops.append(el("span", "#" + j.id.slice(0, 6), "helper"));
    }
    cell(tr, ops);
    return tr;
  }

  function renderTasks(force = false) {
    const jobs = state.jobs || [];

    // Full Tasks tab
    const counts = {
      all: jobs.length,
      running: jobs.filter((j) => j.status === "running").length,
      queued: jobs.filter((j) => j.status === "queued").length,
      succeeded: jobs.filter((j) => j.status === "succeeded").length,
      failed: jobs.filter((j) => j.status === "failed").length,
      cancelled: jobs.filter((j) => j.status === "cancelled").length,
    };
    for (const [key, val] of Object.entries(counts)) {
      const badge = document.querySelector('#task-filter-pills [data-tcount="' + key + '"]');
      if (badge) badge.textContent = String(val);
    }

    const filtered = jobs.filter((j) => {
      if (activeTaskFilter !== "all" && j.status !== activeTaskFilter) return false;
      if (taskQuery) {
        const hay = (j.name + " " + (j.worker || "") + " " + (j.worker_label || "") + " " + (j.worker_ip || "")).toLowerCase();
        if (!hay.includes(taskQuery)) return false;
      }
      return true;
    });
    const sig = JSON.stringify([
      filtered.map((j) => [j.id, j.status, j.stop_partial, j.note, j.worker, j.result_bytes, j.error]),
      activeTaskFilter,
      taskQuery,
      locked(),
    ]);
    if (!force && sig === taskSig) return;
    taskSig = sig;
    $("no-tasks").hidden = filtered.length > 0;
    $("no-tasks-title").textContent = jobs.length ? "当前筛选下没有任务" : "暂无渲染任务";
    $("tasks-body").replaceChildren(...filtered.map(buildTaskRow));
  }

  function updateLiveTimers() {
    if (!state) return;
    const d = driftSec();
    for (const node of document.querySelectorAll("[data-base-dur]")) {
      const base = Number(node.dataset.baseDur || "0");
      node.textContent = (node.dataset.prefix || "") + fmtDur(base + d);
    }
  }

  function renderLogs(force = false) {
    const rawLogs = state.logs || [];
    const reports = state.windows_reports || [];
    $("report-count").hidden = !reports.length;
    $("report-count").textContent = String(reports.length);
    $("clear-reports-btn").hidden = !reports.length;
    $("reports-banner").hidden = !reports.length;
    if (reports.length) {
      const latest = reports[0];
      $("reports-banner-text").textContent =
        "收到 " +
        reports.length +
        " 条 Windows 节点异常反馈 · 最新：" +
        (latest.hostname || latest.peer || "Windows") +
        "（" +
        (latest.step || "未知阶段") +
        "）" +
        (latest.message || "");
    }

    const filtered = logQuery
      ? rawLogs.filter((line) => line.toLowerCase().includes(logQuery))
      : rawLogs;
    const sig = JSON.stringify([filtered, logQuery]);
    if (!force && sig === logSig) return;
    logSig = sig;

    const panel = $("log-list");
    const stick = panel.scrollHeight - panel.scrollTop - panel.clientHeight < 28;
    panel.replaceChildren(
      ...filtered.map((line) => {
        const idx = line.indexOf("  ");
        const ts = idx > 0 ? line.slice(0, idx) : "";
        const body = idx > 0 ? line.slice(idx + 2) : line;
        let cls = "log-row";
        if (/失败|异常|错误|无效/.test(body)) cls += " is-err";
        else if (/停止|暂停|警告|取消/.test(body)) cls += " is-warn";
        else if (/完成|已启动|通过|缓存|就绪|下发|清理|重试/.test(body)) cls += " is-ok";
        const row = el("div", undefined, cls);
        if (ts) row.append(el("span", ts, "log-ts"));
        row.append(el("span", body));
        return row;
      }),
    );
    if (stick) panel.scrollTop = panel.scrollHeight;
  }

  function renderAgent() {
    const running = !!state.running;
    $("setup").hidden = running;
    $("connected").hidden = !running;
    $("test-lan").hidden = !running;
    $("power-button").textContent = running ? "停止内网接口" : "启动内网接口";
    $("power-button").className = running ? "danger" : "primary";
    if (!edited && !running) {
      $("host").value = state.host || "";
      $("port").value = state.port || 8765;
    }
    if (running) {
      $("url").textContent = state.url;
      $("instruction").textContent = state.agent;
    }
  }

  $("host").oninput = $("port").oninput = () => {
    edited = true;
  };

  function syncControls() {
    const busy = locked();
    const onlineCount = (state?.workers || []).filter((w) => w.online).length;
    const exeReady = !!state?.exe?.available;
    const running = !!state?.running;

    $("connection").className = running ? "online" : "";
    $("status").textContent = offline ? "未连接" : running ? "内网在线" : "未启动";

    $("fetch-exe").disabled = busy;
    $("fetch-exe").classList.toggle("spinning", pending === "fetch_windows_exe");
    $("open-add").disabled = busy;
    $("sample-btn").disabled = busy || !onlineCount;
    $("tasks-sample-btn").disabled = busy || !onlineCount;
    $("open-storage-btn").disabled = busy;
    $("tasks-purge-failed").disabled = busy;
    $("tasks-purge-all").disabled = busy;
    $("lan-banner-start").disabled = busy;
    $("power-button").disabled = busy;
    $("test-lan").disabled = busy || !running;
    $("copy").disabled = busy || !running;
    $("copy2").disabled = busy || !running;
    $("console").disabled = busy || !running;
    $("open-console-btn").disabled = busy || !running;
    $("open-win-nav").disabled = busy || !running;
    $("open-win-btn").disabled = busy || !running;
    $("docs").disabled = busy || !running;
    $("clear-reports-btn").disabled = busy;

    $("all-resume").disabled = busy || !onlineCount;
    $("all-pause").disabled = busy || !onlineCount;
    $("all-cleanup").disabled = busy || !onlineCount;
    $("all-restart").disabled = busy || !onlineCount;
    $("all-update").disabled = busy || !onlineCount || !exeReady;
  }

  function render() {
    if (!state) return;
    syncControls();
    renderLiveBoard();
    renderNodes();
    renderTasks();
    renderLogs();
    renderAgent();
    if ($("add-modal").open) renderAddModal();
    if ($("storage-modal").open) renderStorageModal();
  }

  async function poll() {
    if (!api || loading) return;
    loading = true;
    try {
      state = await api.state();
      stateAtMs = Date.now();
      offline = false;
      render();
    } catch {
      offline = true;
      syncControls();
    } finally {
      loading = false;
    }
  }

  function boot() {
    if (window.pywebview?.api) {
      api = window.pywebview.api;
      $("standalone").hidden = true;
      poll();
      setInterval(poll, 2000);
      setInterval(updateLiveTimers, 1000);
    } else {
      $("standalone").hidden = false;
      $("status").textContent = "仅预览";
    }
  }

  if (window.pywebview?.api) boot();
  else {
    window.addEventListener("pywebviewready", boot, { once: true });
    setTimeout(() => {
      if (!api) $("standalone").hidden = false;
    }, 1200);
  }
})();
