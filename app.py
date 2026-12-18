"""相机资讯晨报 · 桌面小工具（双击即用）

一个大按钮：抓取 19 个相机资讯站 → 去重 → 下配图 → 存原文 → 翻中文 → 出晨报网页。
翻译走 Anthropic 兼容接口（默认连本机的本地中转，比如 cc-switch），
也可以在自己的「设置」里改成别的中转地址、模型或直接填 API Key。
"""
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import webbrowser
from datetime import datetime

# 打包成 exe 时，先把内置的配置模板复制到 exe 旁边，方便用户改
def _bootstrap():
    if not getattr(sys, "frozen", False):
        return
    base = os.path.dirname(os.path.abspath(sys.executable))
    tgt = os.path.join(base, "config.json")
    if os.path.exists(tgt):
        return
    src = os.path.join(getattr(sys, "_MEIPASS", base), "config.json")
    if os.path.exists(src):
        try:
            shutil.copyfile(src, tgt)
        except Exception:
            pass

_bootstrap()

ROOT = os.path.dirname(os.path.abspath(sys.executable)) if getattr(sys, "frozen", False) \
    else os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import tkinter as tk
from tkinter import ttk, filedialog, messagebox

from pipeline import config, run as pipeline_run

FONT = "Microsoft YaHei"
BG = "#f6f7f9"
CARD = "#ffffff"
INK = "#14171c"
INK2 = "#5b6470"
INK3 = "#8b95a3"
LINE = "#e6e9ee"
BLUE = "#1f6feb"
BLUE_SOFT = "#eaf2ff"
OK = "#1a7a35"
ERR = "#b23b3b"

TIPS = [
    "点上面的按钮就行，其余不用管。",
    "一次大概几分钟，电脑别关；中途可以看下面的进度。",
    "每次都会单独建一个「日期文件夹」，不会覆盖以前的内容。",
    "成品在桌面「相机资讯晨报」里，点「打开今天的晨报」直接看。",
]


class App:
    def __init__(self, root):
        self.root = root
        self.cfg = config.load_config()
        self.q = queue.Queue()
        self.worker = None
        self.last_path = None
        self.busy = False

        root.title("相机资讯晨报")
        root.geometry("760x660")
        root.minsize(660, 560)
        root.configure(bg=BG)

        self._build_ui()
        root.after(120, self._drain)

    # ------------------------------------------------ 界面
    def _build_ui(self):
        r = self.root

        # ---- 页头 ----
        head = tk.Frame(r, bg=BG)
        head.pack(fill="x", padx=26, pady=(24, 14))
        tk.Label(head, text="相机资讯晨报", font=(FONT, 21, "bold"), bg=BG, fg=INK).pack(anchor="w")
        tk.Label(head, text="昨天晚上到现在的相机爆料，一次收齐、翻好中文、配好图。",
                 font=(FONT, 10), bg=BG, fg=INK3).pack(anchor="w", pady=(4, 0))

        # ---- 主按钮 + 状态 ----
        main = tk.Frame(r, bg=BG)
        main.pack(fill="x", padx=26)

        self.btn_run = tk.Button(
            main, text="开始生成今天的晨报", font=(FONT, 14, "bold"),
            bg=BLUE, fg="white", activebackground="#1a5fd0", activeforeground="white",
            relief="flat", bd=0, padx=10, pady=13, cursor="hand2",
            command=self.start)
        self.btn_run.pack(fill="x")

        self.status = tk.Label(main, text="准备就绪", font=(FONT, 10), bg=BG, fg=INK2, anchor="w")
        self.status.pack(fill="x", pady=(9, 0))

        # ---- 日志框 ----
        box = tk.Frame(r, bg=BG)
        box.pack(fill="both", expand=True, padx=26, pady=(14, 6))
        wrap = tk.Frame(box, bg=CARD, highlightthickness=1, highlightbackground=LINE)
        wrap.pack(fill="both", expand=True)
        self.logbox = tk.Text(wrap, font=("Consolas", 9), bg=CARD, fg="#333",
                              relief="flat", wrap="word", height=13, padx=12, pady=10,
                              highlightthickness=0, spacing1=1, spacing3=2)
        sb = ttk.Scrollbar(wrap, command=self.logbox.yview)
        self.logbox.configure(yscrollcommand=sb.set)
        self.logbox.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.logbox.configure(state="disabled")

        # ---- 底部按钮 ----
        foot = tk.Frame(r, bg=BG)
        foot.pack(fill="x", padx=26, pady=(8, 22))
        self.btn_open = self._ghost(foot, "打开今天的晨报", self.open_last)
        self.btn_open.pack(side="left")
        self.btn_dir = self._ghost(foot, "打开成品文件夹", self.open_dir)
        self.btn_dir.pack(side="left", padx=8)
        self.btn_set = self._ghost(foot, "设置", self.open_settings)
        self.btn_set.pack(side="right")
        self.btn_open.configure(state="disabled")

        self._say("工具就绪。第一次用之前，确认翻译接口连得上（默认是本机 cc-switch，可在「设置」里改）。")

    def _ghost(self, parent, text, cmd, primary=False):
        return tk.Button(parent, text=text, font=(FONT, 10),
                         bg=(BLUE if primary else CARD), fg=("white" if primary else BLUE),
                         activebackground=("#1a5fd0" if primary else BLUE_SOFT),
                         activeforeground=("white" if primary else BLUE),
                         relief="flat", bd=0, padx=16, pady=9, cursor="hand2", command=cmd)

    # ------------------------------------------------ 日志
    def _say(self, msg):
        ts = datetime.now().strftime("%H:%M:%S")
        self.logbox.configure(state="normal")
        self.logbox.insert("end", "[%s] %s\n" % (ts, msg))
        self.logbox.see("end")
        self.logbox.configure(state="disabled")

    def _drain(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "log":
                    self._say(payload)
                elif kind == "status":
                    self.status.configure(text=payload)
                elif kind == "done":
                    self.finish(payload)
        except queue.Empty:
            pass
        self.root.after(120, self._drain)

    def _q_log(self, msg):
        self.q.put(("log", msg))

    # ------------------------------------------------ 运行
    def start(self):
        if self.busy:
            return
        self.busy = True
        self.btn_run.configure(state="disabled", text="正在生成，请稍等…", bg="#9dbdf0")
        self.btn_open.configure(state="disabled", bg=CARD, fg=BLUE)
        self.logbox.configure(state="normal")
        self.logbox.delete("1.0", "end")
        self.logbox.configure(state="disabled")
        self.status.configure(text="开始抓取…", fg=BLUE)

        date_str = datetime.now().strftime("%Y-%m-%d")
        self.cfg = config.load_config()
        self.worker = threading.Thread(
            target=self._work, args=(date_str, self.cfg), daemon=True)
        self.worker.start()

    def _work(self, date_str, cfg):
        try:
            def progress(cur, total, msg):
                self.q.put(("status", msg))

            if not self._relay_ok(cfg):
                self.q.put(("log", "提示：没连上翻译接口（默认本机 cc-switch 中转，可在「设置」里改地址）。"
                                   "中文可能会缺，先确认接口能用再跑会更完整。"))
            r = pipeline_run.run(date_str=date_str, log=self._q_log, progress=progress, cfg=cfg)
            self.q.put(("done", r))
        except Exception as e:
            self.q.put(("log", "出错了：%s" % e))
            self.q.put(("done", {"ok": False, "path": None, "date": date_str, "errors": [e]}))

    def _relay_ok(self, cfg):
        import urllib.request
        try:
            req = urllib.request.Request(
                cfg["api_base"].rstrip("/") + "/v1/messages",
                data=json.dumps({"model": cfg["api_model"], "max_tokens": 8,
                                 "messages": [{"role": "user", "content": "hi"}]}).encode(),
                headers={"content-type": "application/json",
                         "anthropic-version": "2023-06-01",
                         "x-api-key": cfg.get("api_key") or "PROXY_MANAGED"})
            urllib.request.urlopen(req, timeout=12).read()
            return True
        except Exception:
            return False

    def finish(self, r):
        self.busy = False
        self.btn_run.configure(state="normal", text="开始生成今天的晨报", bg=BLUE)
        if r.get("ok") and r.get("path"):
            self.last_path = r["path"]
            self.btn_open.configure(state="normal", bg=BLUE, fg="white",
                                    activebackground="#1a5fd0", activeforeground="white")
            self.status.configure(text="完成！点下方「打开今天的晨报」看效果。", fg=OK)
            self._say("晨报已生成：%s" % r["path"])
            self._say("共 %d 条；重点 %d、产业与新奇 %d、其他 %d。" % (
                r.get("count", 0),
                (r.get("buckets") or {}).get("重点", 0),
                (r.get("buckets") or {}).get("产业与新奇", 0),
                (r.get("buckets") or {}).get("其他", 0)))
            if r.get("errors"):
                self._say("有 %d 步出错，但其余内容已经生成。" % len(r["errors"]))
            if messagebox.askyesno("生成完成", "晨报已经做好了，现在打开看吗？"):
                self.open_last()
        else:
            self.status.configure(text="这次没成功，看下面日志。", fg="#b23b3b")
            self._say("没有生成成功。多半是网络或翻译中转的问题，可以稍后再点一次。")

    # ------------------------------------------------ 打开
    def open_last(self):
        if self.last_path and os.path.exists(self.last_path):
            webbrowser.open("file:///" + self.last_path.replace("\\", "/"))
        else:
            self.open_dir()

    def open_dir(self):
        d = self.cfg.get("output_dir") or ""
        today = os.path.join(d, datetime.now().strftime("%Y-%m-%d"))
        target = today if os.path.isdir(today) else d
        if os.path.isdir(target):
            os.startfile(target)
        else:
            messagebox.showinfo("还没生成", "今天还没有生成过，先点上面的按钮。")

    # ------------------------------------------------ 设置
    def open_settings(self):
        cfg = config.load_config()
        win = tk.Toplevel(self.root)
        win.title("设置")
        win.geometry("600x690")
        win.configure(bg=BG)
        win.transient(self.root)
        win.grab_set()

        def row(label, value):
            f = tk.Frame(win, bg=BG)
            f.pack(fill="x", padx=20, pady=7)
            tk.Label(f, text=label, font=(FONT, 10), bg=BG, width=14, anchor="w").pack(side="left")
            e = tk.Entry(f, font=(FONT, 10), relief="flat", highlightthickness=1,
                         highlightbackground="#d5d8de")
            e.insert(0, str(value))
            e.pack(side="left", fill="x", expand=True, ipady=5)
            return e

        tk.Label(win, text="设置", font=(FONT, 14, "bold"), bg=BG).pack(anchor="w", padx=20, pady=(14, 2))
        e_out = row("成品保存到", cfg["output_dir"])

        def pick():
            d = filedialog.askdirectory(initialdir=cfg["output_dir"])
            if d:
                e_out.delete(0, "end")
                e_out.insert(0, d)
        tk.Button(win, text="换个文件夹…", font=(FONT, 9), bg="#ffffff", fg=BLUE, relief="flat",
                  padx=10, pady=3, command=pick).pack(anchor="w", padx=160)

        # ---- 回看天数（漏了几天就填几天）----
        f_days = tk.Frame(win, bg=BG)
        f_days.pack(fill="x", padx=20, pady=7)
        tk.Label(f_days, text="回看多少天", font=(FONT, 10), bg=BG, width=14, anchor="w").pack(side="left")
        days_now = max(1, round(float(cfg.get("window_hours") or 48) / 24))
        e_days = tk.Entry(f_days, font=(FONT, 10), relief="flat", highlightthickness=1,
                          highlightbackground="#d5d8de", width=6)
        e_days.insert(0, str(days_now))
        e_days.pack(side="left", ipady=5)
        tk.Label(f_days, text="天", font=(FONT, 10), bg=BG).pack(side="left", padx=(4, 10))

        def preset(n):
            e_days.delete(0, "end")
            e_days.insert(0, str(n))
        for n in (1, 3, 7, 14):
            tk.Button(f_days, text="%d天" % n, font=(FONT, 9), bg="#ffffff", fg=BLUE,
                      relief="flat", padx=8, pady=2,
                      command=lambda k=n: preset(k)).pack(side="left", padx=2)

        tk.Label(win, text="电脑几天没开、怕漏内容，就把这里改大（比如 5 天没开就填 5，稍微多填一两天更保险）。"
                           "天数越大，抓的条数和翻译耗时越多。",
                 font=(FONT, 9), bg=BG, fg="#888", wraplength=540, justify="left").pack(anchor="w", padx=20)

        e_api = row("翻译中转地址", cfg["api_base"])
        e_model = row("翻译模型", cfg["api_model"])
        e_key = row("接口 Key", "留空则用默认占位 PROXY_MANAGED")
        e_key.delete(0, "end")
        if cfg.get("api_key") and cfg["api_key"] != "PROXY_MANAGED":
            e_key.insert(0, cfg["api_key"])
        e_short = row("短文上限(字)", cfg.get("short_text_chars", 1200))

        tk.Label(win, text="不超过这个字数的算「短文」：保存配图、翻成中文全文；超过的只给中文标题+摘要，配原文链接自己看。",
                 font=(FONT, 9), bg=BG, fg="#888", wraplength=540, justify="left").pack(anchor="w", padx=20)

        def save():
            try:
                cfg["output_dir"] = e_out.get().strip() or cfg["output_dir"]
                days = max(1, int(e_days.get().strip() or 2))
                days = min(days, 90)
                cfg["window_hours"] = days * 24
                cfg["api_base"] = e_api.get().strip() or cfg["api_base"]
                cfg["api_model"] = e_model.get().strip() or cfg["api_model"]
                k = e_key.get().strip()
                cfg["api_key"] = k or "PROXY_MANAGED"
                cfg["short_text_chars"] = max(300, int(e_short.get().strip() or 1200))
                config.save_config(cfg)
                self.cfg = cfg
                win.destroy()
                self._say("设置已保存：以后回看 %d 天。" % days)
            except ValueError:
                messagebox.showwarning("填错了", "回看天数、短文上限都要填数字，比如 3、1200。", parent=win)

        bar = tk.Frame(win, bg=BG)
        bar.pack(fill="x", padx=20, pady=16, side="bottom")
        tk.Button(bar, text="保存", font=(FONT, 10, "bold"), bg=BLUE, fg="white", relief="flat",
                  padx=22, pady=7, command=save).pack(side="right")
        tk.Button(bar, text="取消", font=(FONT, 10), bg="#ffffff", fg="#555", relief="flat",
                  padx=20, pady=7, command=win.destroy).pack(side="right", padx=8)


def main():
    if "--selftest" in sys.argv:
        # 打包后自检：确认 pipeline 与 lxml/tkinter 都进包了
        base = ROOT
        try:
            import tkinter                          # noqa: F401
            from pipeline import config, steps, translate, run  # noqa: F401
            from lxml import html                   # noqa: F401
            open(os.path.join(base, "selftest.txt"), "w", encoding="utf-8").write("ok " + config.TOOL_DIR)
        except Exception as e:
            open(os.path.join(base, "selftest.txt"), "w", encoding="utf-8").write("fail %r" % (e,))
        return
    root = tk.Tk()
    try:
        root.iconbitmap(default="")
    except Exception:
        pass
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
