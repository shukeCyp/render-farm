"""Allowlisted local diagnostics. Never include raw CLI output, tokens or kernel URLs."""

import os
import re
import sys
import urllib.parse
import urllib.request

import certifi


def kernel_environment():
    env = os.environ.copy()
    # websocket-client relies on OpenSSL defaults even when requests uses certifi.
    env.setdefault("WEBSOCKET_CLIENT_CA_BUNDLE", env.get("SSL_CERT_FILE") or certifi.where())
    if sys.platform == "darwin" and not (env.get("https_proxy") or env.get("HTTPS_PROXY")):
        proxy = urllib.request.getproxies().get("https", "")
        if urllib.parse.urlsplit(proxy).hostname in {"localhost", "127.0.0.1", "::1"}:
            env["https_proxy"] = proxy
    return env


UPSTREAM_ERRORS = {
    "502": "网关未收到有效的上游响应",
    "503": "分配服务暂时无法处理请求",
    "504": "网关等待上游响应超时",
}


class OperationError(ValueError):
    def __init__(self, stage, detail, retry_after=None):
        self.retry_after = retry_after
        self.stage = stage
        super().__init__(detail)


def diagnose(output, fallback="操作未完成"):
    text = re.sub(r"\x1b\[[0-9;]*m", "", output or "").lower()
    status = re.search(r"\bhttp(?:/\d(?:\.\d)?)?\s*[: ]\s*(502|503|504)\b", text)
    if status:
        code = status[1]
        delay = re.search(r"retry[-_ ]after\D{0,8}(\d{1,9})", text)
        return OperationError(
            "服务暂不可用", f"HTTP {code} · {UPSTREAM_ERRORS[code]}。", int(delay[1]) if delay else None
        )
    # colab_cli.client.assign translates HTTP 412 to TooManyAssignmentsError.
    # The CLI prints a list of possible reasons, not the actual limiting resource.
    if "allocation refused (precondition failed)" in text or re.search(
        r"\bhttp(?:/\d(?:\.\d)?)?\s*[: ]\s*412\b", text
    ):
        return OperationError(
            "分配被拒",
            "HTTP 412 · Colab 拒绝分配，未区分并发上限、用量限制或临时缺卡。",
        )
    patterns = [
        (
            "权限或额度不足",
            (
                "insufficient balance",
                "quota exceeded",
                "quota exhausted",
                "permission denied",
                "http 403",
                "http 401",
            ),
            "请检查权限和余额后手动重试。",
        ),
        (
            "网络异常",
            (
                "connectionerror",
                "connection refused",
                "connection reset",
                "temporary failure in name resolution",
                "network is unreachable",
            ),
            "网络连接异常。",
        ),
        ("授权失效", ("invalid_grant", "需重新登录"), "账号授权已失效，请重新登录。"),
        (
            "分配被拒",
            ("allocation refused", "too many active sessions", "toomanyassignmentserror"),
            "Colab 拒绝分配，可能是活动会话过多、使用上限或暂时缺卡。",
        ),
        (
            "卡型被拒",
            ("backend rejected accelerator", "quota or entitlement"),
            "Colab 拒绝所选卡型，请检查账号权限与配额。",
        ),
        (
            "请求受限",
            ("http 429", "too many requests", "resource_exhausted"),
            "Colab 限制了请求，请稍后核对。",
        ),
        (
            "证书错误",
            (
                "certificate_verify_failed",
                "certificate verify failed",
                "sslcertverificationerror",
                "证书错误",
            ),
            "内核 TLS 证书校验失败，请检查系统代理和 CA 证书。",
        ),
        (
            "内核连接断开",
            ("connection is already closed", "websocketconnectionclosed", "内核连接断开"),
            "Colab 内核连接断开，请检查网络、代理和证书。",
        ),
        ("连接超时", ("timed out", "readtimeout", "连接超时"), "请求超时，请先核对云端清单，避免重复操作。"),
        (
            "会话已失效",
            ("appears to be lost", "session not found", "会话已失效"),
            "未找到可用会话，请刷新算力。",
        ),
        ("内核无回执", ("未收到 colab 任务回执",), "远端执行没有返回回执，请核对后再试。"),
        ("磁盘不足", ("no space left", "磁盘不足"), "远端磁盘空间不足。"),
        ("下载校验失败", ("sha-256 不匹配", "下载校验失败"), "Blender 安装包校验不通过，已停止安装。"),
        (
            "下载失败",
            ("http error", "urlopen error", "下载失败"),
            "无法下载 Blender 安装包，请检查远端网络。",
        ),
        (
            "依赖缺失",
            ("error while loading shared libraries", "远端依赖", "缺少系统依赖", "依赖缺失"),
            "Blender 缺少运行库，自动安装未完成。",
        ),
        ("显卡不匹配", ("nvidia-smi", "首张可见显卡", "显卡不匹配"), "未识别到指定显卡，请检查会话的 GPU。"),
        (
            "CUDA 试渲失败",
            ("cuda", "试渲回执", "blender 退出码"),
            "Blender CUDA 试渲未通过，请检查显卡驱动和运行库。",
        ),
    ]
    for stage, keys, detail in patterns:
        if any(k in text for k in keys):
            delay = re.search(r"retry[-_ ]after\D{0,8}(\d{1,9})", text)
            return OperationError(stage, stage + " · " + detail, int(delay[1]) if delay else None)
    return OperationError(fallback, fallback + "，请刷新算力并核对会话。")
