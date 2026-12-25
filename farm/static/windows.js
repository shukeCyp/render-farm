"use strict";

(() => {
  const $ = (id) => document.getElementById(id);
  const origin = window.location.origin;
  let toastTimer = null;

  function toast(msg) {
    clearTimeout(toastTimer);
    $("toast").textContent = msg;
    $("toast").hidden = false;
    toastTimer = setTimeout(() => {
      $("toast").hidden = true;
    }, 2800);
  }

  function psQuote(value) {
    return "'" + String(value).replace(/'/g, "''") + "'";
  }

  function buildCommand(maskKey) {
    const key = $("node-key").value.trim();
    const device = $("gpu-device").value;
    const label = $("node-label").value.trim();
    const blender = $("blender-path").value.trim();
    const parts = [];
    if (key) {
      const shown = maskKey && key.length > 10 ? key.slice(0, 6) + "••••••••" + key.slice(-4) : key;
      parts.push("$env:FARM_KEY=" + psQuote(shown));
    }
    if (device && device !== "0") parts.push("$env:FARM_DEVICE=" + psQuote(device));
    if (label) parts.push("$env:FARM_LABEL=" + psQuote(label));
    if (blender) parts.push("$env:FARM_BLENDER=" + psQuote(blender));
    parts.push("irm " + psQuote(origin + "/windows/install.ps1") + " | iex");
    return parts.join("; ");
  }

  function renderCommand() {
    const hasKey = !!$("node-key").value.trim();
    $("show-key-wrap").hidden = !hasKey;
    const show = $("show-key").checked;
    $("node-key").type = show ? "text" : "password";
    $("ps-command").textContent = buildCommand(!show);

    const device = $("gpu-device").value;
    const batUrl = device && device !== "0" ? "/windows/setup.bat?device=" + encodeURIComponent(device) : "/windows/setup.bat";
    const batName = device && device !== "0" ? "接入渲染节点-GPU" + device + ".bat" : "接入渲染节点.bat";
    for (const id of ["download-bat", "download-bat-main"]) {
      const link = $(id);
      if (link) {
        link.href = batUrl;
        link.setAttribute("download", batName);
      }
    }
  }

  async function copyText(text, label) {
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(text);
      } else {
        const ta = document.createElement("textarea");
        ta.value = text;
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.append(ta);
        ta.select();
        document.execCommand("copy");
        ta.remove();
      }
      toast("已复制" + label);
    } catch {
      toast("自动复制受限，请手动选中复制");
    }
  }

  async function checkServer() {
    const pill = $("server-status");
    try {
      const res = await fetch("/healthz", { cache: "no-store", credentials: "omit", mode: "same-origin" });
      if (!res.ok) throw new Error("HTTP " + res.status);
      const data = await res.json();
      if (!data.ok) throw new Error("not ok");
      pill.classList.add("online");
      pill.classList.remove("offline");
      $("status-text").textContent = "主控机在线 · 下载脚本双击即可自动上线";
    } catch {
      pill.classList.add("offline");
      pill.classList.remove("online");
      $("status-text").textContent = "无法连接主控机，请确认内网接口已启动";
    }
  }

  $("base-url").textContent = origin;
  for (const id of ["node-key", "gpu-device", "node-label", "blender-path", "show-key"]) {
    $(id).addEventListener("input", renderCommand);
    $(id).addEventListener("change", renderCommand);
  }
  $("copy-url").addEventListener("click", () => copyText(origin, "主控地址"));
  $("copy-ps").addEventListener("click", () => copyText(buildCommand(false), "PowerShell 一键命令"));

  function el(tag, text, cls) {
    const n = document.createElement(tag);
    if (text !== undefined) n.textContent = text;
    if (cls) n.className = cls;
    return n;
  }

  function formatTime(ts) {
    if (!ts) return "—";
    return new Date(ts * 1000).toLocaleString("zh-CN", {
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hour12: false,
    });
  }

  function suggestFix(item) {
    const raw = (item.message + " " + item.detail + " " + item.step).toLowerCase();
    if (/403|proxy|代理|502|无法连接|timed out|无法解析/.test(raw)) {
      return "建议：关闭 Windows 代理软件（如 Clash）对局域网段的拦截，并确认主控机防火墙已放行当前端口。";
    }
    if (/nvidia-smi|驱动|cuda|optix/.test(raw)) {
      return "建议：更新 NVIDIA 显卡驱动，并在终端运行 nvidia-smi 确认显卡可正常识别。";
    }
    if (/blender|4\.2|offline-mode/.test(raw)) {
      return "建议：安装 Blender 4.2 及以上（推荐 5.2.x），或展开「高级选项」手动填入 blender.exe 路径。";
    }
    if (/uv|python|httpx|pip/.test(raw)) {
      return "建议：若 Windows 无法访问外网安装 uv，可先手动安装 Python 3.10+ 或直接下载 Releases 的 render-node.exe 独立包。";
    }
    if (/executionpolicy|无法加载文件|禁止运行脚本/.test(raw)) {
      return "建议：请使用本页最新下载的「接入渲染节点.bat」双击运行（已自带 -ExecutionPolicy Bypass）。";
    }
    if (/unexpected token|param|bom|parsererror/.test(raw)) {
      return "建议：请重新下载最新的「接入渲染节点.bat」运行（已修复 PowerShell 5.1 编码解析问题）。";
    }
    return "";
  }

  function renderReports(rows) {
    const list = $("reports-list");
    $("reports-empty").hidden = rows.length > 0;
    $("clear-reports").hidden = rows.length === 0;
    list.replaceChildren(
      ...rows.map((r) => {
        const li = el("li", undefined, "report-item" + (r.status === "ok" ? " is-ok" : ""));
        const top = el("div", undefined, "report-top");
        top.append(
          el("span", r.source === "manual" ? "手动反馈" : "脚本自动上报", "report-badge" + (r.source === "manual" ? " manual" : "")),
          el("span", r.step || "未知步骤", "report-step"),
        );
        const hostLabel = [r.hostname, r.peer].filter(Boolean).join(" · ");
        if (hostLabel) top.append(el("span", hostLabel));
        top.append(el("span", formatTime(r.ts), "report-meta"));
        li.append(top);
        li.append(el("div", r.message, "report-msg"));

        const envParts = [];
        if (r.gpu) envParts.push("GPU: " + r.gpu);
        if (r.blender) envParts.push("Blender: " + r.blender);
        if (r.device && r.device !== "0") envParts.push("设备索引: " + r.device);
        if (envParts.length) {
          const envRow = el("div", undefined, "report-env");
          for (const part of envParts) envRow.append(el("span", part));
          li.append(envRow);
        }

        const tip = suggestFix(r);
        if (tip) li.append(el("div", tip, "report-tip"));

        if (r.detail) {
          const det = el("details", undefined, "report-detail");
          det.append(el("summary", "查看完整报错输出"));
          const pre = el("pre");
          pre.append(el("code", r.detail));
          det.append(pre);
          li.append(det);
        }
        return li;
      }),
    );
  }

  async function loadReports(showToast = false) {
    try {
      const res = await fetch("/windows/reports", { cache: "no-store", credentials: "omit", mode: "same-origin" });
      if (!res.ok) return;
      const data = await res.json();
      renderReports(data.reports || []);
      if (showToast) toast("已刷新失败反馈记录");
    } catch {
      if (showToast) toast("无法读取反馈记录，请检查主控机连接");
    }
  }

  $("refresh-reports").addEventListener("click", () => loadReports(true));
  $("clear-reports").addEventListener("click", async () => {
    try {
      const res = await fetch("/windows/reports", { method: "DELETE", cache: "no-store", credentials: "omit", mode: "same-origin" });
      if (!res.ok) throw new Error("HTTP " + res.status);
      renderReports([]);
      toast("已清空失败反馈记录");
    } catch {
      toast("清空失败，请检查主控机连接");
    }
  });

  $("manual-report-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const message = $("fb-message").value.trim();
    if (!message) return toast("请填写报错内容或现象描述");
    $("fb-submit").disabled = true;
    try {
      const res = await fetch("/windows/report", {
        method: "POST",
        cache: "no-store",
        credentials: "omit",
        mode: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          hostname: $("fb-host").value.trim(),
          step: $("fb-step").value,
          status: "failed",
          message,
          device: $("gpu-device").value,
          source: "manual",
        }),
      });
      if (!res.ok) throw new Error("HTTP " + res.status);
      $("fb-message").value = "";
      toast("失败反馈已提交至主控机");
      await loadReports();
    } catch {
      toast("提交失败，请确认当前能连通主控机");
    } finally {
      $("fb-submit").disabled = false;
    }
  });

  renderCommand();
  checkServer();
  loadReports();
  setInterval(() => {
    if (!document.hidden) loadReports();
  }, 5000);
})();
