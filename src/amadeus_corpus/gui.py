"""Tkinter desktop monitor. All widget access stays on the Tk event thread."""

import json
from pathlib import Path
import queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

from .batch_review import BatchReview, safe_error
from .llm_resolver import ArkChatReviewClient, LLMConfig, DEFAULT_ARK_MODEL, DEFAULT_ARK_BASE_URL


MODE_NAMES = {
    "direct_dialogue": "直接对话", "okabe_one_sided_roleplay": "冈部单方面角色扮演／伪电话",
    "confirmed_phone_dialogue": "已确认的电话对话", "inner_monologue": "内心独白",
    "quoted_or_read_text": "引用／朗读文本", "uncertain": "无法确定",
}
PROJECT_ROOT = Path(__file__).resolve().parents[2]


class ReviewWindow:
    def __init__(self, root):
        self.root = root
        self.engine = None
        self.config = None
        self.loading = False
        self.closing = False
        self.messages = queue.Queue()
        self.root.title("Amadeus · 语料分析")
        self.root.geometry("1280x820")
        self.root.minsize(1000, 640)
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.input_path = tk.StringVar(value=str(PROJECT_ROOT / "data/corpus/segments.jsonl"))
        self.output_path = tk.StringVar(value=str(PROJECT_ROOT / "data/llm_batch"))
        self.workers = tk.StringVar(value="5")
        self.limit = tk.StringVar(value="0")
        self.follow = tk.BooleanVar(value=True)
        self.status = tk.StringVar(value="正在加载语料…")
        self.notice = tk.StringVar(value="就绪后点击“开始分析”，才会上传段落并产生 API 费用。")
        self.model = tk.StringVar(value=DEFAULT_ARK_MODEL)
        self._build()
        self.root.after(100, self.poll)
        self.load()

    def _build(self):
        outer = ttk.Frame(self.root, padding=12)
        outer.pack(fill="both", expand=True)
        ttk.Label(outer, text="Amadeus · 说话人分析", font=("Microsoft YaHei UI", 17, "bold")).pack(anchor="w")
        ttk.Label(outer, textvariable=self.model).pack(anchor="w", pady=(0, 8))
        config = ttk.LabelFrame(outer, text="任务设置", padding=8)
        config.pack(fill="x")
        config.columnconfigure(1, weight=1)
        self.settings = []
        for row, (label, variable, directory) in enumerate([
            ("语料 JSONL", self.input_path, False), ("结果目录", self.output_path, True)
        ]):
            ttk.Label(config, text=label).grid(row=row, column=0, sticky="w", padx=(0, 8))
            entry = ttk.Entry(config, textvariable=variable)
            entry.grid(row=row, column=1, sticky="ew", pady=3)
            button = ttk.Button(config, text="浏览…", command=lambda v=variable,d=directory: self.browse(v, d))
            button.grid(row=row, column=2, padx=6)
            self.settings.extend([entry, button])
        self.load_button = ttk.Button(config, text="加载语料／读取进度", command=self.load)
        self.load_button.grid(row=0, column=3, rowspan=2, padx=8)
        self.settings.append(self.load_button)
        controls = ttk.Frame(outer, padding=(0, 10))
        controls.pack(fill="x")
        ttk.Label(controls, text="并发线程").pack(side="left")
        ttk.Spinbox(controls, from_=1, to=32, width=4, textvariable=self.workers).pack(side="left", padx=(5, 15))
        ttk.Label(controls, text="本轮最多段数（0=全部剩余）").pack(side="left")
        ttk.Entry(controls, width=7, textvariable=self.limit).pack(side="left", padx=5)
        self.start_button = ttk.Button(controls, text="开始分析", command=self.start, state="disabled")
        self.start_button.pack(side="left", padx=5)
        self.pause_button = ttk.Button(controls, text="暂停", command=self.pause, state="disabled")
        self.pause_button.pack(side="left", padx=5)
        self.resume_button = ttk.Button(controls, text="继续", command=self.start, state="disabled")
        self.resume_button.pack(side="left", padx=5)
        self.retry_button = ttk.Button(controls, text="重试失败项", command=lambda: self.start(True), state="disabled")
        self.retry_button.pack(side="left", padx=5)
        ttk.Button(controls, text="导出结果", command=self.export).pack(side="left", padx=5)
        ttk.Checkbutton(controls, text="跟随最新结果", variable=self.follow).pack(side="right")
        ttk.Label(outer, textvariable=self.status).pack(anchor="w", pady=3)
        self.progress = ttk.Progressbar(outer, mode="determinate")
        self.progress.pack(fill="x", pady=3)
        ttk.Label(outer, textvariable=self.notice, wraplength=1150).pack(anchor="w", pady=(3, 8))
        panes = ttk.Panedwindow(outer, orient="horizontal")
        panes.pack(fill="both", expand=True)
        left = ttk.Frame(panes)
        panes.add(left, weight=2)
        self.table = ttk.Treeview(left, columns=("line", "status", "speaker", "text"), show="headings", selectmode="browse")
        for name, title, width in [("line", "原文行", 65), ("status", "状态", 90), ("speaker", "说话人", 105), ("text", "目标段落", 250)]:
            self.table.heading(name, text=title)
            self.table.column(name, width=width, minwidth=50, stretch=name=="text")
        scroll = ttk.Scrollbar(left, command=self.table.yview)
        self.table.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.table.pack(fill="both", expand=True)
        self.table.tag_configure("running", foreground="#1265ad")
        self.table.tag_configure("failed", foreground="#b32727")
        self.table.tag_configure("completed", foreground="#237342")
        self.table.bind("<<TreeviewSelect>>", self.show_selected)
        notebook = ttk.Notebook(panes)
        panes.add(notebook, weight=3)
        self.details = {}
        for key, label in [("readable", "段落与分析结果"), ("context", "前 10 段上下文"), ("raw", "模型原始返回")]:
            box = ScrolledText(notebook, wrap="word", font=("Microsoft YaHei UI", 11), padx=12, pady=12, state="disabled")
            notebook.add(box, text=label)
            self.details[key] = box

    def browse(self, variable, directory):
        path = filedialog.askdirectory() if directory else filedialog.askopenfilename(filetypes=[("语料 JSONL", "*.jsonl"), ("所有文件", "*.*")])
        if path:
            variable.set(path)

    def load(self):
        if self.loading or self.engine and self.engine.thread and self.engine.thread.is_alive():
            return
        self.loading = True
        for widget in self.settings:
            widget.configure(state="disabled")
        for button in (self.start_button, self.resume_button, self.retry_button):
            button.configure(state="disabled")
        self.status.set("正在读取语料和检查点…")
        source, output = self.input_path.get(), self.output_path.get()
        # Snapshot model settings; key is only needed when Start is clicked.
        import os
        model = os.environ.get("ARK_MODEL", DEFAULT_ARK_MODEL).strip()
        endpoint = os.environ.get("ARK_BASE_URL", DEFAULT_ARK_BASE_URL).strip().rstrip("/")
        self.model.set(model)
        def work():
            try:
                engine = BatchReview(source, output, model, endpoint, self.make_client)
                self.messages.put(("loaded", engine))
            except Exception as exc:
                self.messages.put(("load_error", safe_error(exc)))
        threading.Thread(target=work, daemon=True).start()

    def make_client(self):
        return ArkChatReviewClient(self.config)

    def start(self, retry_failed=False):
        if not self.engine or self.closing:
            return
        try:
            workers, limit = int(self.workers.get()), int(self.limit.get())
            if not 1 <= workers <= 32 or limit < 0:
                raise ValueError("并发线程应为 1–32，本轮段数应不小于 0。")
            if self.config is None:
                # Launcher uses the project root; explicit file fallback also works for console entry.
                import os
                key = os.environ.get("ARK_API_KEY", "").strip()
                path = Path(os.environ.get("ARK_API_KEY_FILE", str(PROJECT_ROOT / "api/apikey")))
                if not key and path.is_file():
                    key = path.read_text(encoding="utf-8-sig").strip()
                if not key:
                    raise ValueError("找不到凭据，请检查项目的 api/apikey 文件。")
                self.config = LLMConfig(api_key=key, model=self.engine.model,
                    base_url=self.engine.endpoint, timeout_seconds=45, max_retries=3)
            self.engine.resume(workers, limit, retry_failed)
            self.notice.set(f"已启动 {workers} 路并发。暂停后在途任务（含其重试）会完成并保存；线程数可在暂停后调整。")
            self.start_button.configure(state="disabled")
            self.resume_button.configure(state="disabled")
            self.retry_button.configure(state="disabled")
            self.pause_button.configure(state="normal")
            for widget in self.settings:
                widget.configure(state="disabled")
        except Exception as exc:
            messagebox.showerror("无法开始", safe_error(exc))

    def pause(self):
        self.engine.pause()
        self.notice.set("已停止派发新任务；正在等待在途任务完成并保存。可点击继续恢复。")

    def export(self):
        if not self.engine:
            return
        path = filedialog.asksaveasfilename(title="导出已完成的说话人归因", defaultextension=".jsonl",
                                           initialfile="llm_speaker_overrides.jsonl",
                                           filetypes=[("JSONL", "*.jsonl")])
        if not path:
            return
        with self.engine.condition:
            records = [r for r in self.engine.results.values() if r["status"] == "completed"]
        try:
            # Export a snapshot, including readable text. Checkpoints remain the source of truth.
            import os
            import tempfile
            target = Path(path)
            fd, temporary = tempfile.mkstemp(prefix=".export-", dir=target.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as out:
                    for record in sorted(records, key=lambda r: r["source_line"]):
                        for override in record["segment_overrides"]:
                            out.write(json.dumps(override, ensure_ascii=False) + "\n")
                    out.flush()
                    os.fsync(out.fileno())
                os.replace(temporary, target)
            finally:
                if Path(temporary).exists():
                    Path(temporary).unlink()
            self.notice.set(f"已导出 {len(records)} 个完成段落的结果：{path}")
        except Exception as exc:
            messagebox.showerror("导出失败", safe_error(exc))

    def set_text(self, key, text):
        widget = self.details[key]
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.insert("1.0", text)
        widget.configure(state="disabled")

    def show_selected(self, event=None):
        selection = self.table.selection()
        if not selection or not self.engine:
            return
        pid = selection[0]
        paragraph = self.engine.paragraphs[self.engine.targets[pid]]
        with self.engine.condition:
            result = self.engine.results.get(pid)
            active = pid in self.engine.active
        text = f"原文第 {paragraph.source_line} 行\n\n{paragraph.text}\n\n"
        if result and result["status"] == "completed":
            assignment = result["result"]["assignments"][0]
            usage = result.get("raw_response", {}).get("usage", {})
            text += (f"说话人：{result['speaker_name']}\n"
                     f"模型自报置信度：{assignment['confidence']:.0%}\n"
                     f"对话类型：{MODE_NAMES.get(assignment['dialogue_mode'], assignment['dialogue_mode'])}\n\n"
                     f"判断理由：{assignment['reason']}\n\n"
                     f"本段耗时：{result['elapsed_seconds']:.1f} 秒\n"
                     f"Token 用量：{json.dumps(usage, ensure_ascii=False)}")
            self.set_text("raw", json.dumps(result["raw_response"], ensure_ascii=False, indent=2))
        elif active:
            text += "正在请求 LLM，等待完整响应…"
            self.set_text("raw", "等待模型返回…")
        elif result:
            text += "分析失败：" + result["error"]
            self.set_text("raw", result["error"])
        else:
            text += "等待分析。"
            self.set_text("raw", "尚未请求模型。")
        self.set_text("readable", text)
        context = json.loads(self.engine.prompt(pid))["ordered_context"]
        self.set_text("context", "\n\n".join(
            f"{'【目标段落】' if p['is_target'] else '【上文】'} 第 {p['source_line']} 行\n{p['text']}" for p in context))

    def update_row(self, pid, status, name=""):
        self.table.set(pid, "status", status)
        self.table.set(pid, "speaker", name)
        tag = "running" if status == "分析中" else "failed" if status == "失败" else "completed"
        self.table.item(pid, tags=(tag,))
        if self.follow.get():
            self.table.selection_set(pid)
            self.table.see(pid)
        if self.table.selection() == (pid,):
            self.show_selected()

    def poll(self):
        try:
            while True:
                kind, payload = self.messages.get_nowait()
                self.loading = False
                if kind == "load_error":
                    self.status.set("加载失败：" + payload)
                    for widget in self.settings:
                        widget.configure(state="normal")
                else:
                    self.engine = payload
                    self.config = None
                    self.table.delete(*self.table.get_children())
                    for pid, i in self.engine.targets.items():
                        p = self.engine.paragraphs[i]
                        r = self.engine.results.get(pid, {})
                        state = {"completed": "已完成", "failed": "失败"}.get(r.get("status"), "等待")
                        self.table.insert("", "end", iid=pid, values=(p.source_line, state, r.get("speaker_name", ""), p.text[:100]))
                    if self.engine.targets:
                        self.table.selection_set(next(iter(self.engine.targets)))
                        self.show_selected()
                    self.notice.set("已加载待分类段落。点击开始将按所选并发数上传；已保存的结果会自动跳过。")
                    self.start_button.configure(state="normal")
                    for widget in self.settings:
                        widget.configure(state="normal")
        except queue.Empty:
            pass
        if self.engine:
            for _ in range(100):
                try:
                    kind, payload = self.engine.events.get_nowait()
                except queue.Empty:
                    break
                if kind == "started":
                    self.update_row(payload, "分析中")
                elif kind == "result":
                    self.update_row(payload["paragraph_id"], "已完成" if payload["status"] == "completed" else "失败", payload.get("speaker_name", ""))
                elif kind in ("idle", "fatal"):
                    self.notice.set(payload)
                elif kind == "closed" and not self.closing:
                    self.notice.set("后台任务已关闭。重新加载语料可读取已保存进度。")
                    for widget in self.settings:
                        widget.configure(state="normal")
            s = self.engine.snapshot()
            phase = "分析中" if s["enabled"] else "暂停中，等待在途请求" if s["active"] else "已暂停／就绪"
            self.status.set(f"{phase}  |  总段数 {s['total']}  ·  已完成 {s['completed']}  ·  仍不确定 {s['unknown']}  ·  失败 {s['failed']}  ·  在途 {s['active']}")
            self.progress.configure(maximum=max(1, s["total"]), value=s["completed"])
            if self.engine.thread and not s["enabled"] and not self.closing:
                self.pause_button.configure(state="disabled")
                self.resume_button.configure(state="disabled" if s["stopping"] else "normal")
                self.retry_button.configure(state="normal" if s["failed"] and not s["stopping"] else "disabled")
        if self.closing and not self.loading and (not self.engine or not self.engine.thread or not self.engine.thread.is_alive()):
            self.root.destroy()
            return
        self.root.after(100, self.poll)

    def close(self):
        self.closing = True
        if self.engine:
            self.engine.close()
        for button in (self.start_button, self.pause_button, self.resume_button, self.retry_button):
            button.configure(state="disabled")
        self.notice.set("正在保存并关闭；已发出的请求完成后窗口会自动关闭。")


def main():
    root = tk.Tk()
    ReviewWindow(root)
    root.mainloop()


if __name__ == "__main__":
    main()
