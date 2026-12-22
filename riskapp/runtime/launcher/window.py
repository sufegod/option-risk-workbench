"""图形控制窗口。关闭窗口或结束此进程只会断开管理管道。"""

import ctypes
import os
import sys
import tkinter as tk
from pathlib import Path
from tkinter import messagebox

from riskapp.runtime.launcher.manager import read_commands, send
from riskapp.runtime.launcher.stack import NAMES, ROOT

TITLE = "50ETF 期权风险分析系统"
BG, INK, GREEN, MUTED, LINE = "#f2f5f2", "#183539", "#126458", "#526768", "#d8e2dd"
COLORS = {"正常": GREEN, "异常": "#b64628", "启动中": "#966015", "检查中": "#966015"}


class Launcher:
    def __init__(self, root, web_port, log_path):
        self.root, self.log_path = root, log_path
        self.url = f"http://127.0.0.1:{web_port}/"
        self.state = "starting"
        self.message = tk.StringVar(root)
        self.rows = {}
        self.minimize = None
        self.inbox = read_commands(sys.stdin.buffer)
        self._build()
        self._change("starting", "正在连接后台管理程序…", False)
        root.after(50, self._poll)

    def _build(self):
        root = self.root
        root.title(TITLE)
        root.configure(bg=BG)
        root.resizable(False, False)
        root.protocol("WM_DELETE_WINDOW", self._close_window)
        try:
            root.iconbitmap(default=str(ROOT / "launcher.ico"))
        except tk.TclError:
            pass
        font = "Microsoft YaHei UI"
        head = tk.Frame(root, bg=INK, padx="16p", pady="12p")
        head.pack(fill="x")
        tk.Label(head, text=TITLE, bg=INK, fg="white", font=(font, 15, "bold")).pack(anchor="w")
        tk.Label(head, text="本机工作台    " + self.url, bg=INK, fg="#b6ddce",
                 font=(font, 10)).pack(anchor="w", pady=("3p", 0))
        box = tk.Frame(root, bg="white", highlightthickness=1, highlightbackground=LINE,
                       padx="12p", pady="5p")
        box.pack(fill="x", padx="14p", pady=("13p", "5p"))
        box.columnconfigure(0, weight=1)
        for i, (key, label) in enumerate(NAMES.items()):
            if i:
                tk.Frame(box, height=1, bg="#ecf0ed").grid(row=i * 2 - 1, columnspan=2, sticky="ew")
            tk.Label(box, text=label, font=(font, 10), bg="white", fg=INK).grid(
                row=i * 2, column=0, sticky="w", pady="4p")
            status = tk.Label(box, font=(font, 10), bg="white")
            status.grid(row=i * 2, column=1, sticky="e")
            self.rows[key] = status

        self.note = tk.Label(root, textvariable=self.message, font=(font, 10), bg=BG, fg=MUTED,
                             width=44, wraplength="310p", justify="left", anchor="w", height=2)
        self.note.pack(padx="14p", pady="2p", fill="x")
        controls = tk.Frame(root, bg=BG)
        controls.pack(fill="x", padx="14p", pady=("4p", "13p"))

        def button(label, command, primary=False):
            item = tk.Button(controls, text=label, command=command, font=(font, 10),
                             relief="flat", borderwidth=0, cursor="hand2", padx="7p", pady="5p",
                             activebackground="#d6eae1", activeforeground=INK, disabledforeground="#93ada6",
                             bg=GREEN if primary else "white", fg="white" if primary else INK)
            item.pack(side="left", padx=(0, "4p"))
            return item

        self.enter = button("打开工作台", self.open, True)
        self.retry = button("重启服务", self.restart)
        self.leave = button("停止服务", self.stop)
        button("查看日志", self._logfile)
        button("关闭窗口", self._close_window)
        # 快捷方式可能把最小化时的窗口尺寸交给 Tk。按当前 DPI 的实际控件尺寸固定还原大小。
        root.update_idletasks()
        width, height = root.winfo_reqwidth(), root.winfo_reqheight()
        root.minsize(width, height)
        root.geometry(f"{width}x{height}")

    def _row(self, name, value):
        self.rows[name].configure(text="●  " + value, fg=COLORS.get(value, MUTED))


    def _change(self, state, text, external):
        self.state = state
        self.message.set(text)
        self.note.configure(fg="#ad4325" if state in {"error", "degraded"} else MUTED)
        owned = not external and state in {"ready", "degraded"}
        self.enter.configure(state="normal" if state in {"ready", "external"} else "disabled")
        self.retry.configure(text="重新启动" if state == "error" else "重启服务",
                             state="normal" if owned or state == "error" else "disabled")
        self.leave.configure(state="normal" if owned else "disabled")

    def _logfile(self):
        try:
            os.startfile(str(self.log_path))
        except OSError:
            self.message.set("请打开项目目录下的 var/launcher.log 查看运行记录。")

    def _request(self, action):
        try:
            send(sys.stdout.buffer, action)
        except OSError:
            # 管理程序已退出，由轮询管道的 EOF 统一关闭。
            pass

    def open(self):
        self._request("open")

    def _close_window(self):
        # 在 Tk 清理之前主动断开，用户立即再次双击时可直接打开新窗口。
        self._request("detach")
        self.root.destroy()

    def restart(self):
        self._request("restart")

    def stop(self):
        if messagebox.askyesno(TITLE, "停止服务后，网页将无法继续使用。确定停止吗？",
                               parent=self.root, default="no", icon="warning"):
            self._request("stop")

    def _show(self):
        if self.minimize is not None:
            self.root.after_cancel(self.minimize)
            self.minimize = None
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def _poll(self):
        while not self.inbox.empty():
            event = self.inbox.get_nowait()
            if event is None:
                self.root.destroy()
                return
            action, *args = event
            if action == "status":
                rows, state, text, external = args
                for key, value in rows.items():
                    self._row(key, value)
                self._change(state, text, external)
            elif action == "show":
                self._show()
            elif action == "minimize":
                self.minimize = self.root.after(
                    750, lambda: self.root.iconify() if self.state == "ready" else None)
            elif action == "confirm":
                if messagebox.askyesno(TITLE, "无法确认当前任务状态。继续操作可能中断分析，仍要继续吗？",
                                       parent=self.root, default="no", icon="warning"):
                    self._request("confirm-" + args[0])
        self.root.after(80, self._poll)


def run_window(web_port, log_path, on_window=None):
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        pass
    root = tk.Tk()
    app = Launcher(root, web_port, log_path)
    if on_window:
        on_window(app)
    root.mainloop()


if __name__ == "__main__":
    try:
        run_window(int(sys.argv[1]), Path(sys.argv[2]))
    except tk.TclError:
        ctypes.windll.user32.MessageBoxW(
            None, "无法打开管理窗口，请检查本机 Tk 组件。", TITLE, 0x10)
