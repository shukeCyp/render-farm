"use strict";

(() => {
  const $ = (id) => document.getElementById(id);
  const origin = window.location.origin;
  const GITHUB_EXE = "https://github.com/shukeCyp/render-farm/releases/latest/download/render-node.exe";
  let toastTimer = null;

  function toast(msg) {
    clearTimeout(toastTimer);
    $("toast").textContent = msg;
    $("toast").hidden = false;
    toastTimer = setTimeout(() => {
      $("toast").hidden = true;
    }, 2800);
  }

  function quoteArg(v) {
    return /[\s"]/.test(v) ? '"' + String(v).replace(/"/g, '\\"') + '"' : String(v);
  }

  function buildCommand(maskKey) {
    const key = $("node-key").value.trim();
    const device = $("gpu-device").value;
    const label = $("node-label").value.trim();
    const blender = $("blender-path").value.trim();
    const parts = ["render-node.exe", "--url", origin];
    if (device && device !== "0") parts.push("--device", device);
    if (label) parts.push("--label", quoteArg(label));
    if (blender) parts.push("--blender", quoteArg(blender));
    if (key) {
      const shown = maskKey && key.length > 10 ? key.slice(0, 6) + "••••••••" + key.slice(-4) : key;
      parts.push("--key", shown);
    }
    return parts.join(" ");
  }

  function renderCommand() {
    const hasKey = !!$("node-key").value.trim();
    $("show-key-wrap").hidden = !hasKey;
    const show = $("show-key").checked;
    $("node-key").type = show ? "text" : "password";
    $("exe-command").textContent = buildCommand(!show);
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

  async function checkServerAndExe() {
    const pill = $("server-status");
    try {
      const [hRes, eRes] = await Promise.all([
        fetch("/healthz", { cache: "no-store", credentials: "omit", mode: "same-origin" }),
        fetch("/windows/exe-info", { cache: "no-store", credentials: "omit", mode: "same-origin" }),
      ]);
      if (!hRes.ok) throw new Error("HTTP " + hRes.status);
      const health = await hRes.json();
      if (!health.ok) throw new Error("not ok");
      pill.classList.add("online");
      pill.classList.remove("offline");
      $("status-text").textContent = "主控机在线 · 下载 render-node.exe 双击即受控上线";

      const exe = eRes.ok ? await eRes.json() : { available: false };
      if (exe.available) {
        const mb = (exe.size / (1024 * 1024)).toFixed(1);
        $("exe-meta").textContent = "内网极速直下 · v" + (exe.version || "0.3.0") + " · " + mb + " MB";
        for (const id of ["download-exe", "download-exe-main"]) {
          $(id).href = "/windows/render-node.exe";
          $(id).setAttribute("download", "render-node.exe");
          $(id).removeAttribute("target");
        }
      } else {
        $("exe-meta").textContent = "主控机暂未缓存 EXE · 点击将从 GitHub Releases 下载";
        $("exe-hint").textContent =
          "提示：在主控端桌面软件右上角点击「拉取最新 EXE」后，局域网内子电脑即可免外网直接极速下载并支持远程更新。";
        for (const id of ["download-exe", "download-exe-main"]) {
          $(id).href = GITHUB_EXE;
          $(id).setAttribute("target", "_blank");
          $(id).setAttribute("rel", "noopener noreferrer");
          $(id).removeAttribute("download");
        }
      }
    } catch {
      pill.classList.add("offline");
      pill.classList.remove("online");
      $("status-text").textContent = "无法连接主控机，请确认内网接口已启动";
      $("exe-meta").textContent = "主控机离线";
    }
  }

  $("base-url").textContent = origin;
  for (const id of ["node-key", "gpu-device", "node-label", "blender-path", "show-key"]) {
    $(id).addEventListener("input", renderCommand);
    $(id).addEventListener("change", renderCommand);
  }
  $("copy-url").addEventListener("click", () => copyText(origin, "主控地址"));
  $("copy-cmd").addEventListener("click", () => copyText(buildCommand(false), "启动参数"));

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
      return "建议：更新 NVIDIA 显卡驱动，确保本机显卡可正常运行 CUDA / OptiX。";
    }
    if (/blender|4\.2|sha-256/.test(raw)) {
      return "建议：请检查本机网络或手工安装 Blender 5.2.4，render-node.exe 启动时会自动识别。";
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
          el("span", r.source === "manual" ? "手动反馈" : "节点自动上报", "report-badge" + (r.source === "manual" ? " manual" : "")),
          el("span", r.step || "运行阶段", "report-step"),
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
      if (showToast) toast("已刷新异常记录");
    } catch {
      if (showToast) toast("无法读取异常记录，请检查主控机连接");
    }
  }

  $("refresh-reports").addEventListener("click", () => loadReports(true));
  $("clear-reports").addEventListener("click", async () => {
    try {
      const res = await fetch("/windows/reports", { method: "DELETE", cache: "no-store", credentials: "omit", mode: "same-origin" });
      if (!res.ok) throw new Error("HTTP " + res.status);
      renderReports([]);
      toast("已清空异常记录");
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
      toast("异常反馈已提交至主控机");
      await loadReports();
    } catch {
      toast("提交失败，请确认当前能连通主控机");
    } finally {
      $("fb-submit").disabled = false;
    }
  });

  renderCommand();
  checkServerAndExe();
  loadReports();
  setInterval(() => {
    if (!document.hidden) loadReports();
  }, 5000);
})();
