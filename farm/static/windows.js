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

  renderCommand();
  checkServer();
})();
