"""Native dark-mode Windows GUI for render-node.exe (built on stdlib tkinter)."""

from __future__ import annotations

import contextlib
import queue
import time

try:
    import tkinter as tk
    from tkinter import messagebox, simpledialog
except ImportError:  # Headless Linux without python3-tk
    tk = None
    messagebox = None
    simpledialog = None

BG = "#0f1117"
SURFACE = "#171a24"
SURFACE_2 = "#1f2330"
BORDER = "#2a3042"
INK = "#eef0f6"
MUTED = "#9499ad"
ACCENT = "#6669f2"
GREEN = "#3cd49b"
AMBER = "#f0b44b"
RED = "#f77c82"

STATUS_STYLES = {
    "starting": ("初始化中…", AMBER),
    "connecting": ("连接主控中…", AMBER),
    "idle": ("在线空闲", GREEN),
    "rendering": ("正在渲染", ACCENT),
    "paused": ("已暂停（主控）", AMBER),
    "reconnecting": ("断线重连中…", AMBER),
    "updating": ("正在更新重启…", ACCENT),
    "error": ("启动异常", RED),
    "stopped": ("已停止", MUTED),
}


def format_duration(sec: float) -> str:
    s = max(0, int(sec))
    h, rem = divmod(s, 3600)
    m, r = divmod(rem, 60)
    return f"{h}:{m:02d}:{r:02d}" if h else f"{m:02d}:{r:02d}"


def parse_worker_line(line: str) -> dict | None:
    """Extract structured GUI status events from worker stdout lines."""
    text = line.strip()
    if not text:
        return None
    if text.startswith("就绪 ·"):
        return {"status": "idle", "job": ""}
    if text.startswith("开始 "):
        # Format: 开始 <job_id8> · blender · LOCAL
        return {"status": "rendering", "job": text[3:].strip()}
    if text.startswith("完成 "):
        return {"status": "idle", "job": "", "completed_inc": 1}
    if "收到主控指令：pause" in text:
        return {"status": "paused", "job": ""}
    if "收到主控指令：resume" in text:
        return {"status": "idle"}
    if "收到主控指令：update" in text:
        return {"status": "updating"}
    if "调度器连接异常" in text or "等待主控机上线" in text:
        return {"status": "reconnecting"}
    if "任务传输异常" in text or "渲染节点异常退出" in text:
        return {"status": "reconnecting", "job": ""}
    return None


class NodeGUI:
    def __init__(
        self,
        *,
        version: str,
        initial_url: str,
        device: int,
        autostart: bool,
        on_cleanup,
        on_restart,
        on_toggle_autostart,
        on_change_url,
        on_exit,
    ):
        if tk is None:
            raise RuntimeError("当前 Python 环境缺少 tkinter 图形库")
        self.events: queue.Queue[tuple[str, object]] = queue.Queue()
        self._on_cleanup = on_cleanup
        self._on_restart = on_restart
        self._on_toggle_autostart = on_toggle_autostart
        self._on_change_url = on_change_url
        self._on_exit = on_exit

        self._status = "starting"
        self._job_text = ""
        self._job_started_at = 0.0
        self._completed = 0
        self._disk_free = 0.0
        self._current_url = initial_url
        self._closing = False

        self.root = tk.Tk()
        self.root.title(f"Blender 渲染节点 · v{version}")
        self.root.geometry("760x560")
        self.root.minsize(640, 480)
        self.root.configure(bg=BG)
        self.root.protocol("WM_DELETE_WINDOW", self._handle_close)

        self._autostart_var = tk.BooleanVar(value=autostart)
        self._build_ui(version, initial_url, device)

    def _build_ui(self, version: str, initial_url: str, device: int) -> None:
        font_base = ("Microsoft YaHei UI", 10)
        font_bold = ("Microsoft YaHei UI", 10, "bold")
        font_title = ("Microsoft YaHei UI", 13, "bold")
        font_small = ("Microsoft YaHei UI", 9)
        font_mono = ("Consolas", 9)
        font_timer = ("Consolas", 18, "bold")

        # 1. Top Header
        header = tk.Frame(self.root, bg=SURFACE, highlightthickness=1, highlightbackground=BORDER)
        header.pack(fill="x", padx=14, pady=(12, 8))
        h_inner = tk.Frame(header, bg=SURFACE)
        h_inner.pack(fill="x", padx=14, pady=10)

        left = tk.Frame(h_inner, bg=SURFACE)
        left.pack(side="left", fill="x", expand=True)
        tk.Label(left, text="Blender 局域网渲染节点", bg=SURFACE, fg=INK, font=font_title).pack(side="left")
        tk.Label(
            left,
            text=f"  v{version} · GPU {device}",
            bg=SURFACE,
            fg=MUTED,
            font=font_small,
        ).pack(side="left", pady=(3, 0))

        self._status_pill = tk.Label(
            h_inner,
            text="● 初始化中…",
            bg=SURFACE_2,
            fg=AMBER,
            font=font_bold,
            padx=12,
            pady=4,
        )
        self._status_pill.pack(side="right")

        # 2. Live Render Banner
        live = tk.Frame(self.root, bg="#151828", highlightthickness=1, highlightbackground="#3a3f6b")
        live.pack(fill="x", padx=14, pady=(0, 8))
        l_inner = tk.Frame(live, bg="#151828")
        l_inner.pack(fill="x", padx=14, pady=10)

        l_left = tk.Frame(l_inner, bg="#151828")
        l_left.pack(side="left", fill="x", expand=True)
        tk.Label(l_left, text="当前任务状态", bg="#151828", fg="#a9adff", font=font_small).pack(anchor="w")
        self._job_lbl = tk.Label(
            l_left,
            text="正在启动渲染节点，连接局域网主控机…",
            bg="#151828",
            fg=INK,
            font=font_bold,
            anchor="w",
        )
        self._job_lbl.pack(anchor="w", pady=(2, 0))

        self._timer_lbl = tk.Label(l_inner, text="--:--", bg="#151828", fg=GREEN, font=font_timer)
        self._timer_lbl.pack(side="right", padx=(10, 0))

        # 3. 2x2 Info Cards
        grid = tk.Frame(self.root, bg=BG)
        grid.pack(fill="x", padx=14, pady=(0, 8))
        grid.columnconfigure(0, weight=1, uniform="cards")
        grid.columnconfigure(1, weight=1, uniform="cards")

        self._val_url = self._make_card(grid, 0, 0, "主控地址 / 节点代号", initial_url, font_small, font_base)
        self._val_gpu = self._make_card(grid, 0, 1, "本机 NVIDIA 显卡", "检测中…", font_small, font_base)
        self._val_blender = self._make_card(grid, 1, 0, "Blender 运行环境", "检测中…", font_small, font_base)
        self._val_disk = self._make_card(grid, 1, 1, "本地磁盘 / 本次完成", "检测中…", font_small, font_base)

        # 4. Control Toolbar
        bar = tk.Frame(self.root, bg=BG)
        bar.pack(fill="x", padx=14, pady=(0, 8))

        def make_btn(parent, text, cmd, *, primary=False, side="left"):
            b = tk.Button(
                parent,
                text=text,
                command=cmd,
                bg=ACCENT if primary else SURFACE_2,
                fg="#ffffff" if primary else INK,
                activebackground="#7679ff" if primary else "#2b3144",
                activeforeground="#ffffff",
                relief="flat",
                bd=0,
                padx=12,
                pady=5,
                font=font_small,
                cursor="hand2",
            )
            b.pack(side=side, padx=(0, 6) if side == "left" else (6, 0))
            return b

        make_btn(bar, "清理本地目录", self._click_cleanup, primary=True)
        make_btn(bar, "重启节点", self._click_restart)
        make_btn(bar, "更改主控地址", self._click_change_url)

        chk = tk.Checkbutton(
            bar,
            text="开机自动启动",
            variable=self._autostart_var,
            command=self._click_autostart,
            bg=BG,
            fg=INK,
            selectcolor=SURFACE_2,
            activebackground=BG,
            activeforeground=INK,
            font=font_small,
            cursor="hand2",
        )
        chk.pack(side="left", padx=(6, 0))

        make_btn(bar, "清空日志", self._clear_logs, side="right")
        make_btn(bar, "复制日志", self._copy_logs, side="right")

        # 5. Live Log Panel
        log_frame = tk.Frame(self.root, bg="#0b0d12", highlightthickness=1, highlightbackground=BORDER)
        log_frame.pack(fill="both", expand=True, padx=14, pady=(0, 12))

        scroll = tk.Scrollbar(log_frame)
        scroll.pack(side="right", fill="y")

        self._log_box = tk.Text(
            log_frame,
            bg="#0b0d12",
            fg="#c5cadb",
            insertbackground=INK,
            relief="flat",
            font=font_mono,
            wrap="word",
            state="disabled",
            yscrollcommand=scroll.set,
            padx=10,
            pady=8,
        )
        self._log_box.pack(fill="both", expand=True)
        scroll.config(command=self._log_box.yview)

        self._log_box.tag_config("ok", foreground=GREEN)
        self._log_box.tag_config("warn", foreground=AMBER)
        self._log_box.tag_config("err", foreground=RED)
        self._log_box.tag_config("info", foreground="#c5cadb")

    def _make_card(self, parent, row, col, title, initial, f_small, f_base):
        pad_x = (0, 5) if col == 0 else (5, 0)
        pad_y = (0, 6) if row == 0 else (0, 0)
        card = tk.Frame(parent, bg=SURFACE, highlightthickness=1, highlightbackground=BORDER)
        card.grid(row=row, column=col, sticky="nsew", padx=pad_x, pady=pad_y)
        inner = tk.Frame(card, bg=SURFACE)
        inner.pack(fill="both", expand=True, padx=12, pady=8)
        tk.Label(inner, text=title, bg=SURFACE, fg=MUTED, font=f_small).pack(anchor="w")
        val = tk.Label(inner, text=initial, bg=SURFACE, fg=INK, font=f_base, anchor="w", justify="left")
        val.pack(anchor="w", pady=(2, 0))
        return val

    # Thread-safe external API
    def emit_log(self, text: str) -> None:
        self.events.put(("log", text))

    def emit_info(self, **kwargs) -> None:
        self.events.put(("info", kwargs))

    def emit_status(self, status: str, job: str | None = None) -> None:
        self.events.put(("status", (status, job)))

    def emit_exit(self, reason: str = "") -> None:
        self.events.put(("exit", reason))

    def _append_log(self, text: str) -> None:
        clean = text.rstrip()
        if not clean:
            return
        ts = time.strftime("%H:%M:%S")
        tag = "info"
        if any(k in clean for k in ("失败", "异常", "错误", "无效", "未检测到")):
            tag = "err"
        elif any(k in clean for k in ("暂停", "等待", "重连", "重启", "下载进度")):
            tag = "warn"
        elif any(k in clean for k in ("就绪", "完成", "已自动", "已清理", "已验证", "已安装", "已向主控")):
            tag = "ok"

        self._log_box.config(state="normal")
        self._log_box.insert("end", f"{ts}  {clean}\n", tag)
        # Keep log buffer bounded to 800 lines
        lines = int(self._log_box.index("end-1c").split(".")[0])
        if lines > 800:
            self._log_box.delete("1.0", f"{lines - 800}.0")
        self._log_box.see("end")
        self._log_box.config(state="disabled")

        parsed = parse_worker_line(clean)
        if parsed:
            if parsed.get("completed_inc"):
                self._completed += int(parsed["completed_inc"])
                self._refresh_disk_label()
            self._apply_status(parsed.get("status", self._status), parsed.get("job"))

    def _apply_status(self, status: str, job: str | None = None) -> None:
        self._status = status
        label, color = STATUS_STYLES.get(status, (status, MUTED))
        self._status_pill.config(text=f"● {label}", fg=color)
        if job is not None:
            self._job_text = job
            if job:
                self._job_started_at = time.monotonic()
            else:
                self._job_started_at = 0.0
        if self._job_text:
            self._job_lbl.config(text=f"正在渲染：{self._job_text}", fg=INK)
        elif status == "idle":
            self._job_lbl.config(text="当前空闲待命 · 受主控机统一调度与远程控制", fg=GREEN)
            self._timer_lbl.config(text="空闲")
        elif status == "paused":
            self._job_lbl.config(text="已按主控指令暂停接单（等待主控恢复）", fg=AMBER)
            self._timer_lbl.config(text="已暂停")
        elif status == "updating":
            self._job_lbl.config(text="正在验证并更新新版 render-node.exe，即将自动重启…", fg="#a9adff")
        elif status == "reconnecting":
            self._job_lbl.config(text="正在自动重连主控机，网络恢复后自动上线…", fg=AMBER)
            self._timer_lbl.config(text="重连中")
        elif status == "error":
            self._job_lbl.config(text="启动检查未通过，请查看下方日志详情", fg=RED)
            self._timer_lbl.config(text="异常")

    def _refresh_disk_label(self) -> None:
        disk_txt = f"{self._disk_free:.1f} GB 剩余" if self._disk_free > 0 else "—"
        self._val_disk.config(text=f"{disk_txt}  ·  已完成 {self._completed} 项")

    def _drain_events(self) -> None:
        if self._closing:
            return
        try:
            for _ in range(100):
                kind, payload = self.events.get_nowait()
                if kind == "log":
                    self._append_log(str(payload))
                elif kind == "status":
                    st, job = payload
                    self._apply_status(st, job)
                elif kind == "info" and isinstance(payload, dict):
                    if "url" in payload or "node_name" in payload:
                        if "url" in payload:
                            self._current_url = str(payload["url"])
                        node = payload.get("node_name", "")
                        txt = f"{self._current_url}\n{node}" if node else self._current_url
                        self._val_url.config(text=txt)
                    if "gpu" in payload:
                        self._val_gpu.config(text=str(payload["gpu"]) or "未检测到 NVIDIA 显卡")
                    if "blender" in payload:
                        self._val_blender.config(text=str(payload["blender"]) or "配置中…")
                    if "disk_free_gb" in payload:
                        self._disk_free = float(payload["disk_free_gb"] or 0.0)
                        self._refresh_disk_label()
                elif kind == "exit":
                    self._closing = True
                    with contextlib.suppress(tk.TclError):
                        self.root.destroy()
                    return
        except queue.Empty:
            pass
        if self._job_text and self._job_started_at > 0:
            self._timer_lbl.config(text=format_duration(time.monotonic() - self._job_started_at))
        self.root.after(200, self._drain_events)

    def _click_cleanup(self) -> None:
        self._on_cleanup()

    def _click_restart(self) -> None:
        self._on_restart()

    def _click_autostart(self) -> None:
        self._on_toggle_autostart(bool(self._autostart_var.get()))

    def _click_change_url(self) -> None:
        entered = simpledialog.askstring(
            "更改主控地址",
            "请输入新的局域网主控地址（例如 http://192.168.10.132:8765）：",
            initialvalue=self._current_url,
            parent=self.root,
        )
        if entered and entered.strip():
            self._on_change_url(entered.strip())

    def _clear_logs(self) -> None:
        self._log_box.config(state="normal")
        self._log_box.delete("1.0", "end")
        self._log_box.config(state="disabled")

    def _copy_logs(self) -> None:
        content = self._log_box.get("1.0", "end-1c")
        self.root.clipboard_clear()
        self.root.clipboard_append(content)
        self._append_log("已复制运行日志到剪贴板。")

    def _handle_close(self) -> None:
        msg = (
            "当前正在渲染任务！关闭窗口将中断本次渲染并停止节点。\n确定要退出吗？"
            if self._status == "rendering"
            else "关闭窗口将停止本机渲染节点服务（如需保持后台在线请点击最小化）。\n确定退出吗？"
        )
        if not messagebox.askyesno("退出渲染节点", msg, parent=self.root):
            return
        self._closing = True
        self._on_exit()
        with contextlib.suppress(tk.TclError):
            self.root.destroy()

    def run(self) -> None:
        self.root.after(150, self._drain_events)
        self.root.mainloop()
