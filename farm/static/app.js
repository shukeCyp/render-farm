"use strict";

(() => {
  const $ = id => document.getElementById(id);
  const statuses = {
    queued: "排队中", running: "运行中", succeeded: "已完成",
    failed: "失败", cancelled: "已取消",
  };
  const dateFormat = new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false,
  });
  const fileTypes = {
    ffmpeg: { accept: ".mp4,.mov", hint: "MP4 / MOV · 最大 32 GiB", output: "FFmpeg 转码 · 输出 H.264 MP4" },
    blender: { accept: ".blend", hint: "已打包的 .blend · 最大 32 GiB", output: "Blender · 整镜头 / 帧段单进程连渲，输出 PNG 序列 ZIP" },
  };
  const engines = { cycles: "Cycles", eevee: "EEVEE", workbench: "Workbench" };
  const MAX_JOBS = 100;
  const PAGE_SIZE = 10;
  let session = null;
  let direct = false;
  let file = null;
  let lastFetchMs = 0;
  let activeLogText = "";
  let activeLogBody = "";
  let activeLogFileName = "render-error.log";
  const kind = () => $("submit-job").elements.kind.value;

  function formatDuration(sec) {
    if (!Number.isFinite(sec) || sec < 0) return "";
    const s = Math.floor(sec);
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const r = s % 60;
    const pad = v => String(v).padStart(2, "0");
    return h > 0 ? h + ":" + pad(m) + ":" + pad(r) : pad(m) + ":" + pad(r);
  }

  function updateTickingTimers() {
    if (!lastFetchMs) return;
    const drift = Math.max(0, (Date.now() - lastFetchMs) / 1000);
    for (const el of document.querySelectorAll("[data-live-sec]")) {
      const base = Number(el.dataset.liveSec || "0");
      el.textContent = (el.dataset.livePrefix || "") + formatDuration(base + drift);
    }
  }

  function message(id, text = "") {
    $(id).textContent = text;
    $(id).hidden = !text;
  }

  function apiError(status, payload) {
    const detail = payload?.detail;
    const text = typeof detail === "string" ? detail
      : status === 422 ? "参数无效，请检查文件名和渲染设置。"
        : "请求失败（HTTP " + status + "），请稍后重试。";
    return Object.assign(new Error(text), { status });
  }

  async function request(s, path, method = "GET", download = false) {
    const cancel = new AbortController();
    const timeout = setTimeout(() => cancel.abort(), download ? 3600000 : 20000);
    const abort = () => cancel.abort();
    s.controller.signal.addEventListener("abort", abort);
    try {
      const response = await fetch(path, {
        method, cache: "no-store", credentials: "omit", redirect: "error", mode: "same-origin",
        headers: direct ? {} : { Authorization: "Bearer " + s.key }, signal: cancel.signal,
      });
      if (!response.ok) throw apiError(response.status, await response.json().catch(() => null));
      return download ? await response.blob() : await response.json();
    } catch (error) {
      if (error.status) throw error;
      throw new Error(cancel.signal.aborted ? "请求超时，请重试。" : "无法连接渲染农场，请检查网络。");
    } finally {
      clearTimeout(timeout);
      s.controller.signal.removeEventListener("abort", abort);
    }
  }

  function disconnect(reason = "") {
    if (session) {
      const s = session;
      session = null;
      s.key = "";
      clearTimeout(s.timer);
      s.controller.abort();
      s.upload?.abort();
      $("submit-job").reset();
      $("advanced").open = false;
      $("types").hidden = $("ffmpeg").disabled = false;
      configure();
    }
    $("key").value = "";
    $("key").disabled = $("connect").querySelector("button").disabled = false;
    $("disconnect").hidden = $("pool").hidden = true;
    $("connect").hidden = direct;
    $("filter").value = "all";
    $("reload").disabled = $("filter").disabled = true;
    $("settings").disabled = false;
    $("progress").hidden = true;
    $("send").disabled = true;
    $("send-label").textContent = "提交任务";
    for (const id of ["connection-error", "job-error", "action-error", "feedback", "availability"]) message(id);
    message("login-error", reason);
    closeLogModal();
    listJobs();
  }

  function showError(s, error, id) {
    if (s !== session) return;
    if (!direct && (error.status === 401 || error.status === 403 || !s.pool)) {
      disconnect(error.message);
      $("key").focus();
    } else {
      message(id, error.message);
    }
  }

  $("connect").addEventListener("submit", event => {
    event.preventDefault();
    const key = $("key").value.trim().replace(/^Bearer\s+/i, "");
    $("key").value = "";
    if (!/^[!-~]+$/.test(key)) {
      message("login-error", "请输入有效的成员密钥。");
      $("key").focus();
      return;
    }
    message("login-error", "正在连接…");
    $("key").disabled = $("connect").querySelector("button").disabled = true;
    session = { key, controller: new AbortController(), jobs: [], busy: new Set(), revision: 0, page: 1 };
    refresh();
  });
  $("disconnect").addEventListener("click", () => {
    if (session?.upload && !confirm("断开连接将中断当前上传。确定断开吗？")) return;
    disconnect();
    $("key").focus();
  });
  window.addEventListener("pagehide", () => disconnect());
  $("reload").addEventListener("click", refresh);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && session?.pool) refresh();
  });

  async function refresh() {
    const s = session;
    if (!s) return;
    clearTimeout(s.timer);
    const revision = ++s.revision;
    $("reload").disabled = true;
    try {
      const [pool, jobs] = await Promise.all([request(s, "/v1/pool"), request(s, "/v1/jobs?limit=" + MAX_JOBS)]);
      if (s !== session || revision !== s.revision) return;
      if (!s.pool) {
        $("gpu").value = pool.mode === "demo" ? "CPU" : "auto";
        $("connect").hidden = true;
        $("pool").hidden = false;
        $("disconnect").hidden = direct;
        $("filter").disabled = $("send").disabled = false;
        message("login-error");
      }
      message("connection-error");
      s.pool = pool;
      s.jobs = jobs;
      lastFetchMs = Date.now();
      showPool(pool);
      listJobs();
    } catch (error) {
      if (revision === s.revision) showError(s, error, "connection-error");
    } finally {
      if (s === session && revision === s.revision) {
        $("reload").disabled = false;
        s.timer = setTimeout(refresh, document.hidden ? 30000 : 5000);
      }
    }
  }

  function showPool({nodes, queue, mode, blender_only, running_jobs = []}) {
    const solo = mode === "mine";
    $("mode").textContent = solo ? "局域网 Windows 渲染集群" : mode === "demo" ? "本机试跑" : "团队农场";
    $("node-label").textContent = "在线节点";
    $("idle-label").textContent = "空闲节点";
    $("solo").hidden = !solo;
    $("types").hidden = $("ffmpeg").disabled = solo && blender_only === true;
    if ($("ffmpeg").disabled && kind() === "ffmpeg") {
      $("blender").checked = true;
      configure();
    }
    if (solo) {
      $("gpu").value = "auto";
      if ($("gpu-field")) $("gpu-field").hidden = true;
    } else if ($("gpu-field")) {
      $("gpu-field").hidden = false;
    }
    engineSettings();
    $("updated").textContent = "更新于 " + new Date().toLocaleTimeString("zh-CN", { hour12: false });
    $("online").textContent = nodes.length;
    $("idle").textContent = nodes.filter(node => !node.busy).length;
    $("queue").textContent = queue;
    const gpuNames = { LOCAL: "Windows NVIDIA GPU" };
    const devices = ["LOCAL", "CPU"].map(gpu => {
      const cards = nodes.filter(node => node.gpu === gpu);
      return cards.length ? (gpuNames[gpu] || gpu) + " × " + cards.length + "（空闲 " + cards.filter(n => !n.busy).length + "）" : "";
    });
    $("nodes").textContent = devices.filter(Boolean).join("　") || "暂无在线节点，已提交的任务将留在队列中。";
    const box = $("running-now");
    if (box) {
      box.hidden = !running_jobs.length;
      if (running_jobs.length) {
        box.replaceChildren(
          ...running_jobs.map(rj => {
            const chip = document.createElement("span");
            chip.className = "running-chip";
            const dot = document.createElement("i");
            dot.className = "chip-dot";
            const label = document.createElement("span");
            const eng = engines[rj.options?.engine] || "Cycles";
            label.textContent = "正在渲染 " + rj.name + "（" + eng + "）";
            const timer = document.createElement("strong");
            timer.dataset.liveSec = String(rj.elapsed_sec || 0);
            timer.dataset.livePrefix = "已渲 ";
            timer.textContent = "已渲 " + formatDuration(rj.elapsed_sec || 0);
            chip.append(dot, label, timer);
            return chip;
          })
        );
      }
    }
    availability();
  }

  function availability() {
    const gpu = $("gpu").value;
    const nodes = session?.pool?.nodes || [];
    const matches = nodes.filter(n => n.kinds.includes(kind()) && (gpu === "auto" ? n.gpu !== "CPU" : n.gpu === gpu));
    const target = gpu === "auto" ? "任意 GPU" : gpu === "LOCAL" ? "Windows GPU" : gpu;
    let note = "";
    if (session?.pool?.mode === "mine" && !matches.length) note = "暂无在线的 Windows NVIDIA 渲染节点，提交后将等待节点上线。";
    else if (session?.pool && !matches.length) note = "暂无支持此任务的 " + target + " 节点，提交后将等待节点上线。";
    else if (matches.length && matches.every(n => n.busy)) note = "符合条件的节点都在忙，提交后将排队。";
    message("availability", note);
  }

  function selectFile(next) {
    const type = fileTypes[kind()];
    file = null;
    message("job-error");
    $("file").value = "";
    if (next) {
      if (!type.accept.split(",").some(ext => next.name.toLowerCase().endsWith(ext)))
        message("job-error", "文件类型不符，请选择 " + type.accept.replace(",", " 或 ") + " 文件。");
      else if (!next.size || next.size > 32 * 1024 ** 3)
        message("job-error", "文件不能为空，最大支持 32 GiB。");
      else if ([...next.name].length > 140)
        message("job-error", "文件名最多 140 个字符，请缩短后重试。");
      else file = next;
    }
    $("drop").classList.toggle("ready", Boolean(file));
    $("file-label").textContent = file?.name || "点击选择文件，或拖入此处";
    $("file-hint").textContent = file ? fileSize(file.size) + " · 点击更换" : type.hint;
  }

  function fileSize(bytes) {
    return bytes < 1048576 ? Math.ceil(bytes / 1024) + " KiB" : (bytes / 1048576).toFixed(1) + " MiB";
  }

  function configure() {
    const scene = kind() === "blender";
    $("scene-options").hidden = $("scene-options").disabled = !scene;
    $("video-options").hidden = $("video-height").disabled = scene;
    $("file").accept = fileTypes[kind()].accept;
    $("hint").textContent = fileTypes[kind()].output;
    engineSettings();
    selectFile(null);
    availability();
  }

  function engineSettings() {
    const scene = kind() === "blender";
    const engine = $("engine").value;
    const graphics = scene && engine !== "cycles";
    const cpu = $("gpu").value === "CPU";
    const allFrames = $("frame-mode")?.value !== "range";
    if ($("frame-range-fields")) $("frame-range-fields").hidden = allFrames;
    if ($("frame-end")) $("frame-end").disabled = allFrames;
    $("frame").disabled = allFrames;
    $("gpu").querySelector('[value="CPU"]').disabled = session?.pool?.mode === "mine" || graphics;
    for (const option of $("engine").options) option.disabled = cpu && option.value !== "cycles";
    $("summary").textContent = engines[engine];
    $("denoise").disabled = $("seed").disabled = graphics;
    $("seed").parentElement.hidden = $("denoise").parentElement.hidden = graphics;
    let note = "";
    if (scene && cpu) note = "CPU 仅支持 Cycles。";
    else if (graphics) note = engines[engine] + " 需要支持图形后端的 GPU 节点。";
    if (scene && engine === "workbench") note += "采样数可选 1、5、8、11、16、32。";
    message("backend", note);
  }

  function sceneParameters(params) {
    const engine = $("engine").value;
    const width = $("width").value;
    const height = $("height").value;
    if (engine !== "cycles" && $("gpu").value === "CPU") {
      throw new Error("CPU 仅支持 Cycles，请更改引擎或选择 GPU。");
    }
    if (engine === "workbench" && ![1, 5, 8, 11, 16, 32].includes($("samples").valueAsNumber)) {
      throw new Error("Workbench 的采样数仅支持 1、5、8、11、16、32。");
    }
    if (Boolean(width) !== Boolean(height)) throw new Error("请同时填写宽度和高度，或同时留空。");
    if (width && Number(width) * Number(height) * Number($("scale").value || 100) ** 2 > 8192 ** 2 * 10000) {
      throw new Error("缩放后总像素不能超过 8192 × 8192，请减小分辨率或缩放比例。");
    }
    const camera = $("camera").value;
    if (camera.trim()) {
      if ([...camera].length > 128 || camera.includes("\0")) throw new Error("请输入 128 个字符以内的相机名称。");
      params.set("camera", camera);
    }
    params.set("engine", engine);
    if ($("frame-mode")?.value !== "range") {
      params.set("all_frames", "true");
    } else {
      const startF = $("frame").valueAsNumber;
      const endF = $("frame-end").valueAsNumber;
      if (!Number.isInteger(startF) || !Number.isInteger(endF)) throw new Error("请填写有效的起始帧和结束帧。");
      if (endF < startF) throw new Error("结束帧不能小于起始帧。");
      if (endF - startF + 1 > 5000) throw new Error("单次连渲最多支持 5000 帧。");
      params.set("frame", String(startF));
      params.set("frame_end", String(endF));
    }
    for (const id of ["samples", "width", "height", "scale", "seed", "denoise", "transparent"]) {
      const field = $(id);
      if (field.disabled || field.value === "") continue;
      params.set(id, field.type === "number" ? String(field.valueAsNumber) : field.value);
    }
  }

  $("scene-options").addEventListener("invalid", event => {
    if ($("advanced").contains(event.target)) $("advanced").open = true;
    const field = event.target;
    const title = field.labels[0].firstChild.textContent;
    message("job-error", title + "需为 " + field.min + "–" + field.max + " 之间的整数。");
  }, true);
  document.querySelectorAll('input[name="kind"]').forEach(radio => radio.addEventListener("change", configure));
  $("gpu").addEventListener("change", () => { engineSettings(); availability(); });
  $("engine").addEventListener("change", engineSettings);
  $("frame-mode")?.addEventListener("change", engineSettings);
  $("file").addEventListener("change", event => selectFile(event.target.files[0]));
  $("drop").addEventListener("dragover", event => {
    event.preventDefault();
    if (!$("settings").disabled) $("drop").classList.add("dragging");
  });
  $("drop").addEventListener("dragleave", () => $("drop").classList.remove("dragging"));
  $("drop").addEventListener("drop", event => {
    event.preventDefault();
    $("drop").classList.remove("dragging");
    if ($("settings").disabled) return;
    if (event.dataTransfer.files.length !== 1) return message("job-error", "每次请拖入一个文件。");
    selectFile(event.dataTransfer.files[0]);
  });

  function upload(s, params, source) {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      s.upload = xhr;
      xhr.open("POST", "/v1/jobs?" + params);
      if (!direct) xhr.setRequestHeader("Authorization", "Bearer " + s.key);
      xhr.setRequestHeader("Content-Type", "application/octet-stream");
      xhr.responseType = "json";
      xhr.timeout = 3600000;
      xhr.upload.onprogress = event => {
        if (session !== s || !event.lengthComputable) return;
        const percent = Math.floor(100 * event.loaded / event.total);
        $("progress").value = percent;
        $("send-label").textContent = percent < 100 ? "正在上传 " + percent + "%" : "正在提交…";
      };
      xhr.onload = () => {
        if (xhr.status >= 200 && xhr.status < 300 && xhr.response?.id) resolve(xhr.response);
        else reject(apiError(xhr.status, xhr.response));
      };
      xhr.onerror = xhr.ontimeout = xhr.onabort = () => reject(new Error("上传中断，请先刷新任务列表确认是否已提交。"));
      xhr.send(source);
    });
  }

  $("submit-job").addEventListener("submit", async event => {
    event.preventDefault();
    const s = session;
    if (!s?.pool || s.upload) return;
    if (!file) return message("job-error", "请先选择文件。");
    const params = new URLSearchParams({ kind: kind(), name: file.name });
    if (s.pool.mode !== "mine") params.set("gpu", $("gpu").value);
    if (kind() === "ffmpeg") {
      if ($("ffmpeg").disabled) return message("job-error", "当前主机仅支持 Blender 任务。");
      params.set("height", $("video-height").value);
    } else {
      try {
        sceneParameters(params);
      } catch (error) {
        $("advanced").open = true;
        return message("job-error", error.message);
      }
    }
    message("job-error");
    message("feedback");
    $("settings").disabled = $("send").disabled = true;
    $("progress").value = 0;
    $("progress").hidden = false;
    $("send-label").textContent = "正在上传…";
    try {
      const job = await upload(s, params, file);
      if (session !== s) return;
      selectFile(null);
      $("filter").value = "all";
      s.page = 1;
      s.jobs = [job, ...s.jobs.filter(item => item.id !== job.id)].slice(0, MAX_JOBS);
      listJobs();
      message("feedback", "已提交 " + job.name);
      setTimeout(() => { if (session === s && s.jobs[0]?.id === job.id) message("feedback"); }, 4500);
      refresh();
    } catch (error) {
      showError(s, error, "job-error");
    } finally {
      if (session === s) {
        s.upload = null;
        $("settings").disabled = $("send").disabled = false;
        $("progress").hidden = true;
        $("send-label").textContent = "提交任务";
      }
    }
  });

  $("filter").addEventListener("change", () => {
    if (session) session.page = 1;
    listJobs();
  });

  function pageItems(current, total) {
    if (total <= 7) return Array.from({ length: total }, (_, i) => i + 1);
    const items = [1];
    const left = Math.max(2, current - 1);
    const right = Math.min(total - 1, current + 1);
    if (left > 2) items.push("...");
    for (let p = left; p <= right; p++) items.push(p);
    if (right < total - 1) items.push("...");
    items.push(total);
    return items;
  }

  function renderPagination(page, totalPages, totalJobs) {
    const nav = $("pagination");
    if (!nav) return;
    if (totalJobs <= PAGE_SIZE) {
      nav.hidden = true;
      return;
    }
    nav.hidden = false;
    const start = (page - 1) * PAGE_SIZE + 1;
    const end = Math.min(totalJobs, page * PAGE_SIZE);
    $("page-info").textContent = "第 " + start + "–" + end + " 条 / 共 " + totalJobs + " 条（第 " + page + " / " + totalPages + " 页）";
    const controls = $("page-controls");
    const nodes = [];
    const makeBtn = (label, target, { disabled = false, active = false } = {}) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "page-btn" + (active ? " active" : "");
      b.textContent = label;
      b.disabled = disabled;
      if (active) b.setAttribute("aria-current", "page");
      b.addEventListener("click", () => {
        if (!session || target === session.page) return;
        session.page = target;
        listJobs();
      });
      return b;
    };
    nodes.push(makeBtn("上一页", Math.max(1, page - 1), { disabled: page <= 1 }));
    for (const item of pageItems(page, totalPages)) {
      if (item === "...") {
        const gap = document.createElement("span");
        gap.className = "page-ellipsis";
        gap.textContent = "…";
        nodes.push(gap);
      } else {
        nodes.push(makeBtn(String(item), item, { active: item === page }));
      }
    }
    nodes.push(makeBtn("下一页", Math.min(totalPages, page + 1), { disabled: page >= totalPages }));
    controls.replaceChildren(...nodes);
  }

  function listJobs() {
    const filter = $("filter").value;
    const all = session?.jobs || [];
    const jobs = all.filter(job => filter === "all" || job.status === filter);
    const totalPages = Math.max(1, Math.ceil(jobs.length / PAGE_SIZE));
    const page = Math.min(Math.max(1, session?.page || 1), totalPages);
    if (session) session.page = page;
    const start = (page - 1) * PAGE_SIZE;
    const visible = jobs.slice(start, start + PAGE_SIZE);
    $("retention").hidden = !session?.pool;
    $("count").textContent = jobs.length;
    $("empty").hidden = jobs.length > 0;
    $("empty-title").textContent = !session ? "连接后查看任务" : all.length ? "没有符合条件的任务" : "还没有任务";
    $("empty-note").textContent = !session ? "在这里跟踪进度，下载渲染结果。" : all.length ? "试试其他状态。" : "提交第一个任务后，进度会显示在这里。";
    const signature = JSON.stringify([page, totalPages, jobs.length, visible, [...(session?.busy || [])]]);
    if (session && session.signature === signature) return;
    if (session) session.signature = signature;
    $("jobs").replaceChildren(...visible.map(jobRow));
    renderPagination(page, totalPages, jobs.length);
  }

  function jobRow(job) {
    const row = $("job").content.firstElementChild.cloneNode(true);
    const scene = job.kind === "blender";
    const options = job.options || {};
    const rawGpu = job.assigned_gpu || (job.gpu === "auto" ? "自动匹配 GPU" : job.gpu);
    const gpu = rawGpu === "LOCAL" ? "Windows GPU" : rawGpu;
    const frameText = options.all_frames
      ? "整镜头连渲"
      : options.frame_end !== undefined
        ? "第 " + options.frame + "–" + options.frame_end + " 帧"
        : "第 " + options.frame + " 帧";
    const settings = scene ? "Blender " + (engines[options.engine] || "Cycles") + " · " + frameText + " · " + options.samples + " 采样"
      : "FFmpeg · " + (options.height ? "最高 " + options.height + "p" : "原始高度");
    const meta = [settings];
    if (scene && options.width) meta.push(options.width + " × " + options.height);
    if (scene && options.scale) meta.push(options.scale + "%");
    if (scene && options.camera) meta.push("相机 " + options.camera);
    meta.push(gpu, dateFormat.format(job.created_at * 1000));
    if (job.attempts > 1) meta.push("第 " + job.attempts + " 次尝试");
    if (job.result_bytes) meta.push(fileSize(job.result_bytes));
    if (job.status === "succeeded" || job.status === "failed") {
      if (job.duration_sec > 0) meta.push("耗时 " + formatDuration(job.duration_sec));
    }
    row.querySelector("use").setAttribute("href", scene ? "#cube" : "#video");
    row.querySelector("strong").textContent = job.name;
    const metaEl = row.querySelector(".meta");
    metaEl.textContent = meta.join(" · ");
    if (job.status === "running") {
      const live = document.createElement("span");
      live.className = "meta-live";
      live.dataset.liveSec = String(job.duration_sec || 0);
      live.dataset.livePrefix = " · 已渲 ";
      live.textContent = " · 已渲 " + formatDuration(job.duration_sec || 0);
      metaEl.append(live);
    } else if (job.status === "queued") {
      const live = document.createElement("span");
      live.className = "meta-live";
      live.dataset.liveSec = String(job.wait_sec || 0);
      live.dataset.livePrefix = " · 排队 ";
      live.textContent = " · 排队 " + formatDuration(job.wait_sec || 0);
      metaEl.append(live);
    }
    metaEl.title = "任务 ID " + job.id;
    const status = row.querySelector(".status");
    const stopping = job.status === "running" && job.stop_partial;
    status.textContent = stopping ? "收尾中" : statuses[job.status];
    status.classList.add(stopping ? "stopping" : job.status);
    if (job.note) {
      const noteEl = row.querySelector(".note");
      noteEl.textContent = job.note;
      noteEl.hidden = false;
    }
    if (job.error) {
      const reason = row.querySelector(".reason");
      reason.textContent = job.error;
      reason.hidden = false;
    }
    const isSeq = scene && (options.all_frames || options.frame_end !== undefined);
    const partialBtn = row.querySelector("button.partial");
    const canPartial = job.status === "running" && isSeq;
    partialBtn.hidden = !canPartial;
    if (canPartial) {
      partialBtn.disabled = session.busy.has(job.id) || job.stop_partial;
      partialBtn.textContent = job.stop_partial ? "收尾中…" : "停止并取回";
      partialBtn.title = job.stop_partial
        ? "已通知节点在当前帧完成后打包返回已渲染帧"
        : "提前停止后续帧渲染，并将目前已渲染完成的 PNG 打包返回下载";
      partialBtn.setAttribute("aria-label", partialBtn.textContent + " " + job.name);
      partialBtn.addEventListener("click", () => stopPartial(job));
    }
    const action = row.querySelector("button.primary-action");
    const download = job.status === "succeeded";
    const cancel = ["queued", "running"].includes(job.status);
    const viewLog = job.status === "failed";
    action.hidden = !download && !cancel && !viewLog;
    action.disabled = session.busy.has(job.id);
    action.classList.toggle("cancel", cancel);
    action.classList.toggle("log-btn", viewLog);
    action.textContent = download
      ? (action.disabled ? "下载中" : "下载")
      : cancel
        ? (action.disabled ? "取消中" : "取消")
        : "查看日志";
    action.setAttribute("aria-label", action.textContent + " " + job.name);
    action.addEventListener("click", () => {
      if (viewLog) openLog(job);
      else act(job, download);
    });
    return row;
  }

  async function stopPartial(job) {
    const s = session;
    if (!s || s.busy.has(job.id) || job.stop_partial) return;
    if (
      !confirm(
        "确定提前结束任务「" + job.name + "」并打包返回目前已渲染完成的帧吗？\n\n"
        + "节点将在当前帧完成后停止（最长等待 30 秒），并把已完成的所有 PNG 打包供下载。"
      )
    ) return;
    s.busy.add(job.id);
    message("action-error");
    listJobs();
    try {
      const updated = await request(s, "/v1/jobs/" + encodeURIComponent(job.id) + "/stop-partial", "POST");
      if (session !== s) return;
      s.jobs = s.jobs.map(item => item.id === job.id ? updated : item);
      message("feedback", "已通知节点提前收尾「" + job.name + "」，等待当前帧完成后将自动打包回传。");
      refresh();
    } catch (error) {
      showError(s, error, "action-error");
    } finally {
      s.busy.delete(job.id);
      if (session === s) listJobs();
    }
  }

  function closeLogModal() {
    const modal = $("log-modal");
    if (modal) modal.hidden = true;
    activeLogText = "";
    activeLogBody = "";
  }

  function applyLogFilter() {
    const bodyEl = $("log-body");
    if (!bodyEl) return;
    const raw = activeLogBody || "";
    const allLines = raw.split("\n");
    const query = ($("log-search")?.value || "").trim().toLowerCase();
    const onlyErr = Boolean($("log-only-errors")?.checked);
    const errRe = /(==========|错误|失败|原因|建议|退出码|最后进度|Traceback|Error|Exception|CUDA|OptiX|Out of memory|UNPACKED|Pack Resources|Warning|Failed|\[FARM\])/i;
    let lines = allLines;
    if (onlyErr) lines = lines.filter(line => errRe.test(line));
    if (query) lines = lines.filter(line => line.toLowerCase().includes(query));
    bodyEl.textContent = lines.length ? lines.join("\n") : "没有匹配当前筛选条件的日志行。";
    const statsEl = $("log-stats");
    if (statsEl) {
      statsEl.textContent = (query || onlyErr)
        ? "显示 " + lines.length + " / " + allLines.length + " 行"
        : "共 " + allLines.length + " 行";
    }
  }

  function formatTimestamp(ts) {
    if (!ts) return "—";
    return dateFormat.format(ts * 1000);
  }

  function renderLogModal(data, fallbackNote = "") {
    const options = data.options || {};
    const scene = data.kind === "blender";
    const frameText = options.all_frames
      ? "整镜头连渲"
      : options.frame_end !== undefined
        ? "第 " + options.frame + "–" + options.frame_end + " 帧"
        : options.frame !== undefined
          ? "第 " + options.frame + " 帧"
          : "—";
    const rawGpu = data.assigned_gpu || (data.gpu === "auto" ? "自动匹配 GPU" : data.gpu);
    const gpuText = rawGpu === "LOCAL" ? "Windows GPU" : (rawGpu || "—");
    const settingsText = scene
      ? "Blender " + (engines[options.engine] || "Cycles") + " · " + frameText + " · " + (options.samples || "—") + " 采样"
      : "FFmpeg · " + (options.height ? "最高 " + options.height + "p" : "原始高度");
    $("log-title").textContent = "失败任务日志 · " + data.name;
    $("log-subtitle").textContent = "任务 ID " + data.id + (data.worker ? " · 节点 " + data.worker : "");
    message("log-error", data.error || "渲染失败");
    const pairs = [
      ["执行节点", data.worker || "未记录"],
      ["计算设备", gpuText],
      ["渲染设置", settingsText],
      ["尝试次数", String(data.attempts ?? 0) + " 次"],
      ["提交时间", formatTimestamp(data.created_at)],
      ["结束时间", formatTimestamp(data.finished_at || data.updated_at)],
      ["执行耗时", data.duration_sec > 0 ? formatDuration(data.duration_sec) : "—"],
      ["输入大小", data.input_bytes ? fileSize(data.input_bytes) : "—"],
    ];
    const metaEl = $("log-meta");
    metaEl.replaceChildren(
      ...pairs.flatMap(([k, v]) => {
        const wrap = document.createElement("div");
        const dt = document.createElement("dt");
        dt.textContent = k;
        const dd = document.createElement("dd");
        dd.textContent = v;
        wrap.append(dt, dd);
        return [wrap];
      })
    );
    const rawLog = (data.log || "").trim();
    const displayLog = rawLog
      || fallbackNote
      || "暂无节点详细输出日志。\n\n说明：该任务可能由旧版节点（0.3.4 及以前）执行，或发生在日志采集功能启用之前。\n请重启主控服务并将子节点更新到最新版本后重新测试，即可自动采集完整的场景信息、GPU 显存快照、未打包资源清单与 Blender 完整报错堆栈。";
    activeLogBody = displayLog;
    activeLogFileName = (data.name || "job").replace(/\.[^.]+$/, "").replace(/[^\w\u4e00-\u9fa5.-]+/g, "_") + "-" + String(data.id || "").slice(0, 8) + ".log";
    applyLogFilter();
    activeLogText = [
      "任务: " + data.name + " (" + data.id + ")",
      "节点: " + (data.worker || "未记录") + " | 设备: " + gpuText,
      "设置: " + settingsText,
      "错误: " + (data.error || "渲染失败"),
      "--- 日志详情 ---",
      displayLog,
    ].join("\n");
  }

  async function openLog(job) {
    const s = session;
    if (!s) return;
    $("log-modal").hidden = false;
    $("log-copy").textContent = "复制日志";
    if ($("log-search")) $("log-search").value = "";
    if ($("log-only-errors")) $("log-only-errors").checked = false;
    renderLogModal(job, "正在加载详细日志…");
    try {
      const detail = await request(s, "/v1/jobs/" + encodeURIComponent(job.id) + "/log");
      if (s !== session || $("log-modal").hidden) return;
      renderLogModal(detail);
    } catch (error) {
      if (s !== session || $("log-modal").hidden) return;
      if (error.status === 404) {
        renderLogModal(
          job,
          "当前运行中的主控服务尚未重启以启用详细日志接口（重启主控服务并升级节点后，失败任务会自动采集完整的场景信息、GPU 快照与 Blender 报错堆栈）。\n\n已展示当前任务的错误摘要与基础信息。"
        );
      } else {
        renderLogModal(job, "日志加载失败：" + error.message);
      }
    }
  }

  function downloadLogText() {
    if (!activeLogText) return;
    const blob = new Blob([activeLogText], { type: "text/plain;charset=utf-8" });
    const link = document.createElement("a");
    link.download = activeLogFileName;
    link.href = URL.createObjectURL(blob);
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(link.href), 60000);
  }

  function copyLogText() {
    if (!activeLogText) return;
    const done = () => {
      $("log-copy").textContent = "已复制";
      setTimeout(() => { if ($("log-copy")) $("log-copy").textContent = "复制日志"; }, 1800);
    };
    if (navigator.clipboard?.writeText) {
      navigator.clipboard.writeText(activeLogText).then(done).catch(() => fallbackCopy(activeLogText, done));
    } else {
      fallbackCopy(activeLogText, done);
    }
  }

  function fallbackCopy(text, onDone) {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.append(ta);
    ta.select();
    try {
      document.execCommand("copy");
      onDone();
    } catch {
      $("log-copy").textContent = "复制失败";
    } finally {
      ta.remove();
    }
  }

  $("log-close")?.addEventListener("click", closeLogModal);
  $("log-backdrop")?.addEventListener("click", closeLogModal);
  $("log-copy")?.addEventListener("click", copyLogText);
  $("log-download")?.addEventListener("click", downloadLogText);
  $("log-search")?.addEventListener("input", applyLogFilter);
  $("log-only-errors")?.addEventListener("change", applyLogFilter);
  document.addEventListener("keydown", event => {
    if (event.key === "Escape" && !$("log-modal")?.hidden) closeLogModal();
  });

  async function act(job, download) {
    const s = session;
    if (!s || s.busy.has(job.id)) return;
    if (!download && !confirm("确定取消任务「" + job.name + "」吗？")) return;
    s.busy.add(job.id);
    message("action-error");
    listJobs();
    const path = "/v1/jobs/" + encodeURIComponent(job.id);
    try {
      if (download) {
        const blob = await request(s, path + "/result", "GET", true);
        if (session !== s) return;
        const link = document.createElement("a");
        const seq = job.kind === "blender" && (job.options?.all_frames || job.options?.frame_end !== undefined);
        const suffix = job.kind === "ffmpeg" ? ".mp4" : seq ? ".zip" : ".png";
        link.download = job.name.replace(/\.[^.]+$/, "") + "-" + job.id.slice(0, 8) + suffix;
        link.href = URL.createObjectURL(blob);
        document.body.append(link);
        link.click();
        link.remove();
        setTimeout(() => URL.revokeObjectURL(link.href), 60000);
      } else {
        const result = await request(s, path, "DELETE");
        if (session !== s) return;
        s.jobs = s.jobs.map(item => item.id === job.id ? result : item);
        refresh();
      }
    } catch (error) {
      showError(s, error, "action-error");
    } finally {
      s.busy.delete(job.id);
      if (session === s) listJobs();
    }
  }
  async function boot() {
    try {
      const response = await fetch("/healthz", {cache: "no-store", credentials: "omit", mode: "same-origin"});
      if (!response.ok) throw new Error("无法连接主机");
      direct = (await response.json()).lan === true;
      if (!direct) {
        $("connect").hidden = false;
        return;
      }
      $("types").hidden = $("ffmpeg").disabled = true;
      session = {key: "", controller: new AbortController(), jobs: [], busy: new Set(), revision: 0, page: 1};
      await refresh();
    } catch {
      message("connection-error", "暂时无法连接主机，正在重试…");
      setTimeout(boot, 3000);
    }
  }
  configure();
  boot();
  setInterval(updateTickingTimers, 1000);
  window.addEventListener("pageshow", event => { if (event.persisted && !session) boot(); });
})();
