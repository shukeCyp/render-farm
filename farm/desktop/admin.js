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
  const fmtUptime = (sec) => {
    if (!Number.isFinite(sec) || sec <= 0) return "";
    const m = Math.floor(sec / 60);
    if (m < 60) return m + "分钟";
    const h = Math.floor(m / 60);
    if (h < 24) return h + "小时" + (m % 60 ? (m % 60) + "分" : "");
    return Math.floor(h / 24) + "天" + (h % 24) + "小时";
  };

  const actionNames = {
    pause: "暂停接单",
    resume: "恢复接单",
    cleanup: "清理本地目录",
    restart: "重启节点",
    update: "远程更新 EXE",
    stop: "停止节点",
  };

  let state = null;
  let api = null;
  let pending = "";
  let loading = false;
  let offline = true;
  let noticeTimer = null;
  let edited = false;
  let activeFilter = "all";
  let logQuery = "";
  let nodeSig = "";
  let logSig = "";
  let modalCred = null;

  const locked = () => !!(offline || pending || state?.busy);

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
  $("latest").onclick = () => {
    $("log-list").scrollTop = $("log-list").scrollHeight;
  };
  $("log-filter").oninput = () => {
    logQuery = $("log-filter").value.trim().toLowerCase();
    renderLogs(true);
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

  // Modal & global button wiring
  $("open-add").onclick = $("add-node-btn").onclick = $("empty-add-btn").onclick = () => openAddModal();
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
  $("nodes-start-lan").onclick = $("lan-banner-start").onclick = $("modal-start-lan").onclick = () => startLan();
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

  // Batch remote control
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

  // Single-node remote control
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

  function matchFilter(w) {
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
    $("kpi-jobs").textContent = (st.queued || 0) + " 排队";
    $("kpi-jobs-sub").textContent =
      "运行 " + (st.running || 0) + " · 已完成 " + (st.succeeded || 0) + " · 失败 " + (st.failed || 0);

    const usedGb = fmtGb(st.storage_used_bytes || 0);
    const limitGb = fmtGb(st.storage_max_bytes || 64 * 1024 ** 3);
    $("kpi-storage").textContent = usedGb + " / " + limitGb + " GB";

    const exe = state.exe || {};
    if (exe.available) {
      const mb = (exe.size / (1024 * 1024)).toFixed(1);
      $("kpi-exe").textContent = "已就绪 · " + mb + " MB";
      $("kpi-exe-sub").textContent = "v" + (exe.version || state.version) + " · 支持内网直下与远程更新";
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
    $("nodes-start-lan").hidden = !!state.running;

    const filtered = workers.filter(matchFilter);
    const sig = JSON.stringify([filtered, activeFilter, locked(), !!exe.available]);
    if (!force && sig === nodeSig) return;
    nodeSig = sig;

    $("no-nodes").hidden = filtered.length > 0;
    if (!filtered.length) {
      $("empty-title").textContent = workers.length ? "当前筛选下没有节点" : "还没有接入 Windows 渲染节点";
      $("empty-desc").textContent = workers.length
        ? "可切换上方状态筛选查看全部节点。"
        : "在局域网 Windows 显卡电脑浏览器打开下方下载页，下载并双击 render-node.exe 即可全自动上线。";
    }

    const body = $("nodes-body");
    body.replaceChildren(
      ...filtered.map((w) => {
        const tr = el("tr");

        // 1. Node name + IP + version + uptime
        const metaParts = [];
        if (w.ip) metaParts.push(w.ip);
        if (w.version) metaParts.push("v" + w.version);
        const up = fmtUptime(w.uptime_sec);
        if (w.online && up) metaParts.push("运行 " + up);
        cell(tr, el("b", w.name, "session-name"), el("small", metaParts.join(" · ") || "等待首次上线"));

        // 2. GPU / Blender
        const hw = el("div", undefined, "hw-cell");
        const gpuLabel = w.label || (w.gpu === "LOCAL" ? "Windows NVIDIA" : w.gpu || "NVIDIA");
        hw.append(el("span", gpuLabel, "tag gpu-LOCAL"));
        const blenderInfo = w.blender || (w.online ? "Blender 已就绪" : "—");
        cell(tr, hw, el("small", blenderInfo));

        // 3. Disk free + last cleanup
        const diskText = w.disk_free_gb > 0 ? w.disk_free_gb.toFixed(1) + " GB 剩余" : "—";
        const cleanupText = w.last_cleanup ? "清理 " + clock(w.last_cleanup) : "自动清理已启用";
        const diskCls = w.disk_free_gb > 0 && w.disk_free_gb < 15 ? "warn-text" : "";
        cell(tr, el("span", diskText, diskCls), el("small", cleanupText));

        // 4. Status + status_note + pending commands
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
          statusWrap.append(el("span", "指令下发中: " + cmds, "mini-badge warn"));
        }
        cell(tr, statusWrap, el("small", w.status_note || (w.online ? "受主控托管中" : "等待节点启动")));

        // 5. Current job + heartbeat
        const jobTxt = w.job || (w.online ? "空闲待命" : "—");
        cell(tr, el("span", jobTxt, "mono-time"), el("small", "心跳 " + clock(w.last_seen)));

        // 6. Remote control actions
        const ops = el("div", undefined, "ops");
        const offOrBusy = locked() || !w.online;
        const toggleBtn = btn(
          w.paused ? "恢复" : "暂停",
          () => controlOne(w, w.paused ? "resume" : "pause"),
          w.paused ? "primary sm" : "sm",
          w.paused ? "恢复该节点接单" : "暂停该节点接单",
        );
        toggleBtn.disabled = offOrBusy;

        const cleanBtn = btn("清理", () => controlOne(w, "cleanup"), "sm", "立即清理该电脑本地渲染临时目录");
        cleanBtn.disabled = offOrBusy;

        const restartBtn = btn("重启", () => controlOne(w, "restart"), "sm", "远程重启该节点进程");
        restartBtn.disabled = offOrBusy;

        const updateBtn = btn("更新", () => controlOne(w, "update"), "sm", "远程推送新版 render-node.exe");
        updateBtn.disabled = offOrBusy || !exe.available;

        const stopBtn = btn("停止", () => controlOne(w, "stop"), "flat error sm", "远程停止该节点");
        stopBtn.disabled = offOrBusy;

        const keyBtn = btn("密钥", () => rotateWorker(w), "flat sm", "轮换节点密钥");
        keyBtn.disabled = locked();

        const delBtn = btn("移除", () => removeWorker(w), "flat error sm", "移除该节点");
        delBtn.disabled = locked();

        ops.append(toggleBtn, cleanBtn, restartBtn, updateBtn, stopBtn, keyBtn, delBtn);
        cell(tr, ops);
        return tr;
      }),
    );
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
        else if (/停止|暂停|警告/.test(body)) cls += " is-warn";
        else if (/完成|已启动|通过|缓存|就绪|下发/.test(body)) cls += " is-ok";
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
    $("add-node-btn").disabled = busy;
    $("nodes-start-lan").disabled = busy;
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
    renderNodes();
    renderLogs();
    renderAgent();
    if ($("add-modal").open) renderAddModal();
  }

  async function poll() {
    if (!api || loading) return;
    loading = true;
    try {
      state = await api.state();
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
