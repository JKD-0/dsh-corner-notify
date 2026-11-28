# -*- coding: utf-8 -*-
"""DSH 副屏通知窗。

屏幕右下角一列置顶的状态点，每个正在跑的会话一个点：

    蓝色 = 正在处理
    橙色 = 等你回答 / 等你审批（会呼吸）
    绿色 = 刚做完（点一下消掉）

点从右往左排，新会话从最右边长出来，窗口整体向左扩展。
数据来自 DSH 插件写的 state.json，这里只负责画。
"""

import ctypes
import json
import math
import os
import sys
import threading
import time
import traceback
import tkinter as tk
from pathlib import Path

# ---------------------------------------------------------------- 常量

BG_KEY = "#010203"          # 透明键色：这个颜色在屏幕上完全透出
CARD_BG = "#1b1f2a"         # 提示框底色
TEXT_MAIN = "#eef2f8"
TEXT_SUB = "#98a3b8"

COLOR_RUNNING = "#4c8dff"
COLOR_WAITING = "#ffb020"
COLOR_DONE = "#34d399"
COLOR_ERROR = "#f87171"

STATUS_TEXT = {
    "running": "正在处理",
    "waiting": "等你回答",
    "done": "已完成",
    "error": "出错了",
}

ANIM_MS = 80               # 橙色呼吸的帧间隔（只有等待中的点才需要）
TOOLTIP_DELAY_MS = 350

DEBUG = bool(os.environ.get("DSH_NOTIFY_DEBUG"))


def debug(*parts):
    if not DEBUG:
        return
    try:
        log = Path(os.environ.get("DSH_HOME") or str(Path.home() / ".dsh")) / "notify_ai" / "debug.log"
        with log.open("a", encoding="utf-8") as handle:
            handle.write("%.3f %s\n" % (time.time(), " ".join(str(p) for p in parts)))
    except Exception:
        pass

PAD = 12                   # 窗口内边距（逻辑像素）
DOT_D = 16                 # 点直径
DOT_GAP = 8                # 点间距
MARGIN = 16                # 距屏幕工作区边缘


# ---------------------------------------------------------------- Win32

class RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_ulong),
        ("rcMonitor", RECT),
        ("rcWork", RECT),
        ("dwFlags", ctypes.c_ulong),
    ]


def enable_dpi_awareness():
    """先开 DPI 感知，tk 拿到和 EnumDisplayMonitors 同一套物理像素。"""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def work_areas():
    """返回 [(rcWork 元组, 是否主屏), ...]，按主屏优先。"""
    monitors = []
    user32 = ctypes.windll.user32

    def callback(hmonitor, hdc, rect, data):
        info = MONITORINFO()
        info.cbSize = ctypes.sizeof(MONITORINFO)
        if user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
            work = info.rcWork
            monitors.append(
                ((work.left, work.top, work.right, work.bottom), bool(info.dwFlags & 1))
            )
        return True

    proc = ctypes.WINFUNCTYPE(
        ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.POINTER(RECT), ctypes.c_ulong
    )
    user32.EnumDisplayMonitors(0, 0, proc(callback), 0)
    return monitors


def target_work_area():
    """副屏优先；没有副屏就用主屏。"""
    monitors = work_areas()
    if not monitors:
        return (0, 0, 1920, 1080)
    for rect, primary in monitors:
        if not primary:
            return rect
    return monitors[0][0]


def find_dsh_window():
    """按进程名找 DSH 桌面版的可见主窗口。"""
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    wanted = {"deepseek harness.exe", "deepseek-harness.exe"}
    found = []

    def callback(hwnd, data):
        if not user32.IsWindowVisible(hwnd):
            return True
        pid = ctypes.c_ulong()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        handle = kernel32.OpenProcess(0x1000, False, pid.value)  # QUERY_LIMITED_INFORMATION
        if not handle:
            return True
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = ctypes.c_ulong(1024)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                if os.path.basename(buf.value).lower() in wanted:
                    title = ctypes.create_unicode_buffer(512)
                    user32.GetWindowTextW(hwnd, title, 512)
                    if title.value.strip() and user32.GetWindow(hwnd, 4) == 0:  # GW_OWNER
                        found.append(hwnd)
        finally:
            kernel32.CloseHandle(handle)
        return True

    proc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    user32.EnumWindows(proc(callback), 0)
    return found[0] if found else None


def activate_window(hwnd):
    if not hwnd:
        return
    user32 = ctypes.windll.user32
    VK_MENU = 0x12
    try:
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        # 前台锁定时 SetForegroundWindow 会被忽略，按一下 Alt 借用户手势。
        user32.keybd_event(VK_MENU, 0, 0, 0)
        user32.SetForegroundWindow(hwnd)
        user32.keybd_event(VK_MENU, 0, 2, 0)
    except Exception:
        pass


def process_alive(pid):
    """pid 对应的进程还在不在；0 表示没人管，当它活着。"""
    if not pid or pid <= 0:
        return True
    kernel32 = ctypes.windll.kernel32
    SYNCHRONIZE = 0x00100000
    handle = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
    if not handle:
        return False
    try:
        # WAIT_TIMEOUT（258）= 还活着；0 = 对象已 signaled，进程没了
        return kernel32.WaitForSingleObject(handle, 0) == 258
    finally:
        kernel32.CloseHandle(handle)

# ---------------------------------------------------------------- 窗口

class NotifyWindow:
    def __init__(self, state_file, state_dir, parent_pid=0):
        self.state_file = Path(state_file)
        self.state_dir = Path(state_dir)
        self.ack_file = self.state_dir / "ack.json"
        self.pid_file = self.state_dir / "window.pid"
        self.parent_pid = parent_pid
        self.dots = []
        self.acked = self.load_ack()
        self.hidden = True
        self.animating = False
        self.scale = 1.0
        self.tooltip = None
        self.tooltip_after = None
        self.hover_index = None
        self.last_geometry = None
        self.dot_items = {}
        self.dirty = True

        self.root = tk.Tk()
        self.root.withdraw()                      # 先藏起来，配好色再露脸
        self.root.title("DSH 通知")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-toolwindow", True)
        try:
            self.root.attributes("-transparentcolor", BG_KEY)
        except Exception:
            pass
        self.root.configure(bg=BG_KEY)

        self.root.report_callback_exception = self.on_callback_error
        sys.excepthook = self.on_uncaught

        self.root.update_idletasks()
        self.scale = self.root.winfo_fpixels("1i") / 96.0

        self.canvas = tk.Canvas(
            self.root, bg=BG_KEY, highlightthickness=0, bd=0, cursor="hand2"
        )
        self.canvas.pack(fill="both", expand=True)

        self.canvas.bind("<Button-1>", self.on_click)
        self.canvas.bind("<Button-3>", self.on_right_click)
        self.canvas.bind("<Motion>", self.on_motion)
        self.canvas.bind("<Leave>", self.on_leave)

        self.menu = tk.Menu(self.root, tearoff=0)
        self.menu.add_command(label="打开 DSH", command=self.focus_dsh)
        self.menu.add_separator()
        self.menu.add_command(label="清空已完成的点", command=self.clear_finished)
        self.menu.add_command(label="退出通知窗", command=self.quit)

        self.root.bind("<<StateChanged>>", self.on_state_changed)
        self.root.bind("<<ParentGone>>", self.on_parent_gone)
        self.record_pid()
        self.reload()
        self.start_watchers()

    # ------------------------------------------------------------ 缩放

    def px(self, value):
        return max(1, int(round(value * self.scale)))

    def dot_diameter(self):
        return self.px(DOT_D)

    def layout(self):
        pad = self.px(PAD)
        gap = self.px(DOT_GAP)
        size = self.dot_diameter()
        count = len(self.dots)
        width = pad * 2 + size * count + gap * max(0, count - 1)
        height = pad * 2 + size
        return pad, gap, size, width, height

    # ------------------------------------------------------------ 数据

    def record_pid(self):
        """让插件知道这个进程还活着；窗口被关掉后插件会重新拉起它。"""
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            self.pid_file.write_text(str(os.getpid()), encoding="utf-8")
        except Exception:
            pass

    def load_ack(self):
        try:
            raw = json.loads(self.ack_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {str(k): v for k, v in raw.items()}
        except Exception:
            pass
        return {}

    def save_ack(self):
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            self.ack_file.write_text(
                json.dumps(self.acked, ensure_ascii=False), encoding="utf-8"
            )
        except Exception:
            pass

    def read_state(self):
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(raw, dict):
            return None
        return raw

    def sessions_from_state(self, state):
        sessions = state.get("sessions")
        if not isinstance(sessions, list):
            return []
        kept = []
        for item in sessions:
            if not isinstance(item, dict) or "id" not in item:
                continue
            sid = str(item["id"])
            # 点过、且之后没再变化过的完成项不再显示
            if self.acked.get(sid) == item.get("since"):
                continue
            kept.append(item)
        return kept

    # ------------------------------------------------------------ 事件

    def reload(self):
        """按 state.json 刷新点集；只在文件真的变了时被调用。"""
        state = self.read_state()
        if state is None:
            return
        sessions = self.sessions_from_state(state)
        if sessions == self.dots:
            return
        self.dots = sessions
        self.dirty = True
        self.set_visible(bool(self.dots))
        self.draw()
        self.schedule_animation()

    def schedule_animation(self):
        """只有「等你回答」的橙点需要持续重画，其他状态静止不动。"""
        if self.animating or self.hidden:
            return
        if not any(dot.get("status") == "waiting" for dot in self.dots):
            return
        self.animating = True
        self.root.after(ANIM_MS, self.animate)

    def animate(self):
        self.animating = False
        if self.hidden:
            return
        self.draw()
        self.schedule_animation()

    def on_state_changed(self, event=None):
        try:
            self.reload()
        except Exception:
            self.on_callback_error(*sys.exc_info())

    def on_parent_gone(self, event=None):
        self.quit()

    def start_watchers(self):
        threading.Thread(target=self.watch_state_file, daemon=True).start()
        if self.parent_pid:
            threading.Thread(target=self.watch_parent, daemon=True).start()

    def watch_state_file(self):
        """阻塞等目录里的写入，没有轮询；state.json 一变就让主线程刷新。"""
        kernel32 = ctypes.windll.kernel32
        FILE_NOTIFY_CHANGE_LAST_WRITE = 0x10
        try:
            handle = kernel32.FindFirstChangeNotificationW(
                str(self.state_dir), False, FILE_NOTIFY_CHANGE_LAST_WRITE
            )
        except Exception:
            return
        invalid = ctypes.c_void_p(-1).value
        if not handle or handle == invalid:
            return
        try:
            while True:
                if kernel32.WaitForSingleObject(handle, 0xFFFFFFFF) != 0:
                    return
                kernel32.FindNextChangeNotification(handle)
                try:
                    self.root.event_generate("<<StateChanged>>", when="tail")
                except Exception:
                    return
        finally:
            kernel32.FindCloseChangeNotification(handle)

    def watch_parent(self):
        """父进程一退出就让主线程收摊，同样不轮询。"""
        kernel32 = ctypes.windll.kernel32
        SYNCHRONIZE = 0x00100000
        handle = kernel32.OpenProcess(SYNCHRONIZE, False, self.parent_pid)
        if not handle:
            self.notify_parent_gone()
            return
        try:
            kernel32.WaitForSingleObject(handle, 0xFFFFFFFF)
        finally:
            kernel32.CloseHandle(handle)
        self.notify_parent_gone()

    def notify_parent_gone(self):
        try:
            self.root.event_generate("<<ParentGone>>", when="tail")
        except Exception:
            pass

    # ------------------------------------------------------------ 几何

    def set_visible(self, visible):
        if visible == (not self.hidden):
            return
        if visible:
            self.hidden = False
            self.dirty = True
            self.last_geometry = None      # 强制按新点数重新定位
            self.place_window()
            self.root.deiconify()
            self.root.lift()
            self.root.attributes("-topmost", True)
        else:
            self.hidden = True
            self.hide_tooltip()
            self.root.withdraw()

    def place_window(self):
        _, _, _, width, height = self.layout()
        left, top, right, bottom = target_work_area()
        margin = self.px(MARGIN)
        x = right - width - margin
        y = bottom - height - margin
        self.root.geometry(f"{width}x{height}+{x}+{y}")

    # ------------------------------------------------------------ 绘制

    def status_color(self, item):
        status = item.get("status", "running")
        return {
            "running": COLOR_RUNNING,
            "waiting": COLOR_WAITING,
            "done": COLOR_DONE,
            "error": COLOR_ERROR,
        }.get(status, COLOR_RUNNING)

    def draw(self):
        if self.hidden:
            return
        pad, gap, size, width, height = self.layout()
        # 尺寸没变就不动 geometry，避免每帧移动窗口导致闪
        if (width, height) != self.last_geometry:
            self.last_geometry = (width, height)
            self.canvas.configure(width=width, height=height)
            self.place_window()

        if self.dirty:
            self.canvas.delete("all")
            self.dot_items.clear()
            self.dirty = False

        now = time.monotonic()
        alive = set()
        for index, item in enumerate(self.dots):
            sid = str(item.get("id"))
            alive.add(sid)
            center_x = pad + size // 2 + index * (size + gap)
            center_y = pad + size // 2
            color = self.status_color(item)
            radius = size / 2.0
            if item.get("status") == "waiting":
                # 呼吸：等用户的东西必须显眼
                pulse = 0.5 + 0.5 * (1.0 + math.sin(now * 4.0 + index))
                radius = size / 2.0 * (0.82 + 0.18 * pulse)
            if index == self.hover_index:
                radius = min(size / 2.0, radius + 1.5 * self.scale)
            bounds = (
                center_x - radius,
                center_y - radius,
                center_x + radius,
                center_y + radius,
            )
            outline = "#ffffff" if index == self.hover_index else ""
            line_width = max(1, self.px(1)) if index == self.hover_index else 0
            item_id = self.dot_items.get(sid)
            if item_id is None or not self.canvas.find_withtag(item_id):
                item_id = self.canvas.create_oval(
                    *bounds,
                    fill=color,
                    outline=outline,
                    width=line_width,
                    tags=("dot",),
                )
                self.dot_items[sid] = item_id
            else:
                self.canvas.coords(item_id, *bounds)
                self.canvas.itemconfigure(
                    item_id, fill=color, outline=outline, width=line_width
                )
        for sid in list(self.dot_items):
            if sid not in alive:
                self.canvas.delete(self.dot_items.pop(sid))

    # ------------------------------------------------------------ 交互

    def index_at(self, x, y):
        pad, gap, size, _, _ = self.layout()
        for index in range(len(self.dots)):
            center_x = pad + size // 2 + index * (size + gap)
            center_y = pad + size // 2
            # 热区比点本身大一圈，小点也好点中
            if (x - center_x) ** 2 + (y - center_y) ** 2 <= (size / 2.0 + 5) ** 2:
                return index
        return None

    def on_motion(self, event):
        index = self.index_at(event.x, event.y)
        debug("motion", event.x, event.y, "index", index, "hover", self.hover_index, "geom", self.last_geometry)
        if index != self.hover_index:
            self.hover_index = index
            self.dirty = True
            self.hide_tooltip()
            if index is not None:
                self.schedule_tooltip(index)

    def on_leave(self, event):
        self.hover_index = None
        self.dirty = True
        self.hide_tooltip()

    def schedule_tooltip(self, index):
        if self.tooltip_after is not None:
            self.root.after_cancel(self.tooltip_after)
        self.tooltip_after = self.root.after(
            TOOLTIP_DELAY_MS, lambda: self.show_tooltip(index)
        )

    def show_tooltip(self, index):
        self.tooltip_after = None
        debug("show_tooltip", index, "len", len(self.dots), "hidden", self.hidden)
        if index >= len(self.dots) or self.hidden:
            return
        item = self.dots[index]
        self.hide_tooltip()

        tip = tk.Toplevel(self.root)
        tip.overrideredirect(True)
        tip.attributes("-topmost", True)
        tip.configure(bg=CARD_BG)

        frame = tk.Frame(tip, bg=CARD_BG, padx=self.px(12), pady=self.px(8))
        frame.pack()

        title = (item.get("title") or "新对话").strip()
        if len(title) > 28:
            title = title[:28] + "…"
        if item.get("status") == "waiting" and item.get("kind") == "approval":
            status = "等你审批"
        else:
            status = STATUS_TEXT.get(item.get("status", "running"), "正在处理")
        cwd = (item.get("cwd") or "").rstrip("\\/")
        folder = os.path.basename(cwd) if cwd else ""

        tk.Label(
            frame,
            text=title,
            bg=CARD_BG,
            fg=TEXT_MAIN,
            font=("微软雅黑", -self.px(12), "bold"),
            anchor="w",
            justify="left",
        ).pack(anchor="w")
        second = status + (f" · {folder}" if folder else "")
        tk.Label(
            frame,
            text=second,
            bg=CARD_BG,
            fg=self.status_color(item),
            font=("微软雅黑", -self.px(10)),
            anchor="w",
            justify="left",
        ).pack(anchor="w", pady=(self.px(2), 0))

        tip.update_idletasks()
        _, _, _, width, height = self.layout()
        left, top, right, bottom = target_work_area()
        margin = self.px(MARGIN)
        win_x = right - width - margin
        win_y = bottom - height - margin
        pad, gap, size, _, _ = self.layout()
        dot_center = win_x + pad + size // 2 + index * (size + gap)
        tip_w = tip.winfo_reqwidth()
        tip_h = tip.winfo_reqheight()
        x = dot_center - tip_w // 2
        x = max(left + 4, min(x, right - tip_w - 4))
        y = win_y - tip_h - self.px(6)
        tip.geometry(f"{tip_w}x{tip_h}+{x}+{y}")
        tip.lift()
        self.tooltip = tip
        debug("tooltip placed", x, y, tip_w, tip_h, "mapped", tip.winfo_ismapped(), "viewable", tip.winfo_viewable())

    def hide_tooltip(self):
        if self.tooltip_after is not None:
            try:
                self.root.after_cancel(self.tooltip_after)
            except Exception:
                pass
            self.tooltip_after = None
        if self.tooltip is not None:
            try:
                self.tooltip.destroy()
            except Exception:
                pass
            self.tooltip = None

    def on_click(self, event):
        index = self.index_at(event.x, event.y)
        if index is None:
            return
        item = self.dots[index]
        sid = str(item.get("id"))
        if item.get("status") == "done":
            self.acked[sid] = item.get("since")
            self.save_ack()
            self.dots = self.dots[:index] + self.dots[index + 1:]
            self.dirty = True
            self.hide_tooltip()
            return
        self.focus_dsh()

    def on_right_click(self, event):
        try:
            self.menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.menu.grab_release()

    def focus_dsh(self):
        activate_window(find_dsh_window())

    def clear_finished(self):
        for item in list(self.dots):
            if item.get("status") == "done":
                self.acked[str(item.get("id"))] = item.get("since")
        self.save_ack()
        self.dots = [d for d in self.dots if d.get("status") != "done"]
        self.dirty = True

    def quit(self):
        self.save_ack()
        try:
            self.pid_file.unlink(missing_ok=True)
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass

    # ------------------------------------------------------------ 错误

    def on_callback_error(self, exc, val, tb):
        try:
            sys.stderr.write("回调异常: %r\n" % (val,))
            traceback.print_exception(exc, val, tb, file=sys.stderr)
        except Exception:
            pass

    def on_uncaught(self, exc, val, tb):
        self.on_callback_error(exc, val, tb)


# ---------------------------------------------------------------- 单实例

def acquire_single_instance():
    """命名互斥量：插件重复拉起来时第二份立即退出。"""
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateMutexW(None, False, "Global\\DSHNotifyAIWindow")
    if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        return False
    return True


def main():
    if os.name != "nt":
        print("这个窗口只支持 Windows。")
        return 1
    enable_dpi_awareness()
    if not acquire_single_instance():
        return 0

    if len(sys.argv) > 1 and not sys.argv[1].startswith("--"):
        state_file = sys.argv[1]
    else:
        home = os.environ.get("DSH_HOME") or str(Path.home() / ".dsh")
        state_file = str(Path(home) / "notify_ai" / "state.json")

    parent_pid = 0
    for argument in sys.argv[1:]:
        if argument.startswith("--parent-pid="):
            try:
                parent_pid = int(argument.split("=", 1)[1])
            except ValueError:
                parent_pid = 0

    window = NotifyWindow(state_file, str(Path(state_file).parent), parent_pid)
    window.root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
