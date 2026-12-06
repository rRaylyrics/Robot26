"""Native Windows operator console for the laptop XR Harness."""
import argparse
import base64
import hashlib
import io
import json
import os
from pathlib import Path
from queue import Empty, Queue
import secrets
import shlex
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

from PIL import Image, ImageTk
from desktop_credentials import decrypt_key, encrypt_key
from ex001_ssh import ssh_command

CONFIG = Path(os.getenv("ROBOT26_DATA_DIR") or (Path(os.getenv("LOCALAPPDATA", str(Path.home()))) / "Robot26"))
CAMERAS = {"front": "正面相机", "left_wrist": "左腕相机", "right_wrist": "右腕相机"}
FIELDS = {
    "workspace": ("Windows 上的 xr-harness 路径", r"D:\Robot26\xr-harness"),
    "host": ("SSH 别名或 user@host", ""),
    "container": ("官方 Client 容器名", ""),
    "remote_dir": ("容器内的部署目录", "/opt/robot26"),
    "QWEN_BASE_URL": ("视觉模型 OpenAI 兼容地址", ""),
    "QWEN_VISION_MODEL": ("视觉模型 ID", ""),
    "XR_API_KEY": ("视觉模型密钥", ""),
    "XR_EX001_SDK_SERVER": ("EX001 SDK 地址", ""),
    "XR_EX001_EMBODIMENT": ("EX001 夹爪型号", "quanta_x1_pro/gripper-g"),
    "WALLX_MODEL_ADDRESS": ("赛方 Wall-X 地址", ""),
    "WALLX_API_KEY": ("赛方 Wall-X 密钥", ""),
    "XR_EX001_CLIENT_TOKEN": ("控制凭据", ""),
    "XR_EX001_MONITOR_TOKEN": ("只读监视凭据", ""),
}
API_KEYS = ("XR_API_KEY", "WALLX_API_KEY")
SECRETS = {*API_KEYS, "XR_EX001_CLIENT_TOKEN", "XR_EX001_MONITOR_TOKEN"}
DEFAULT_PRESET = "逐件建立衣物身份，按任务指定的折形和目的区分别验收。遮挡时保留未确认状态，停稳后复核。"


def request(port, path, token, payload=None, timeout=16):
    query = Request(f"http://127.0.0.1:{port}{path}", headers={
        "Authorization": "Bearer " + token, "Content-Type": "application/json",
    }, data=None if payload is None else json.dumps(payload).encode())
    try:
        with urlopen(query, timeout=timeout) as response:
            return json.load(response)
    except HTTPError as error:
        with error:
            try:
                detail = json.load(error).get("error")
            except (ValueError, AttributeError):
                detail = None
            raise RuntimeError(detail or f"HTTP {error.code}") from None


class Console:
    def __init__(self, root):
        self.root = root
        root.title("Robot26 · EX001 比赛操作台")
        root.geometry("1150x800")
        root.minsize(850, 650)
        self.events, self.images, self.processes = Queue(), {}, {}
        self.closing = self.connecting = self.connected = self.motion_enabled = False
        self.task_id = None
        self.frame_time = 0
        CONFIG.mkdir(exist_ok=True, parents=True)
        try:
            saved = json.loads((CONFIG / "settings.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            saved = {}
        if not isinstance(saved, dict):
            saved = {}
        if str(saved.get("workspace", "")).startswith(("/home/", "/mnt/")):
            saved.pop("workspace")
        encrypted = saved.get("encrypted_api_keys")
        self.encrypted_api_keys = encrypted if isinstance(encrypted, dict) else {}
        keys = {}
        unreadable_keys = False
        for key in API_KEYS:
            if key in self.encrypted_api_keys:
                try:
                    keys[key] = decrypt_key(self.encrypted_api_keys[key])
                except (OSError, ValueError):
                    unreadable_keys = True
        self.token = saved.get("_desktop_token") or secrets.token_hex(32)
        self.harness_token = ""
        self.fields = {key: tk.StringVar(value=keys.get(key, os.getenv(key, "")) if key in SECRETS
                       else saved.get(key, os.getenv(key, default))) for key, (_, default) in FIELDS.items()}
        for key in ("XR_EX001_CLIENT_TOKEN", "XR_EX001_MONITOR_TOKEN"):
            if not self.fields[key].get():
                self.fields[key].set(hashlib.sha256((self.token + key).encode()).hexdigest())
        self.rtc = tk.BooleanVar(value=saved.get("rtc", False))
        self.motion = tk.BooleanVar(value=False)
        self.status = tk.StringVar(value="部分已存密钥无法读取，请重新输入并保存" if unreadable_keys
                                   else "请先在连接设置启动服务")
        self.sensor = tk.StringVar(value="等待观测")
        heading = ttk.Frame(root, padding=14)
        heading.pack(fill="x")
        ttk.Label(heading, text="EX001 比赛操作台", font=("Microsoft YaHei UI", 18, "bold")).pack(side="left")
        ttk.Label(heading, textvariable=self.status).pack(side="right")
        tabs = ttk.Notebook(root)
        tabs.pack(fill="both", expand=True, padx=14, pady=(0, 14))
        self.task_page(tabs)
        self.monitor_page(tabs)
        self.settings_page(tabs)
        page = self.page(tabs, "叠衣预设")
        ttk.Label(page, text="每次启动任务时应用的动作约束与验收条件").pack(anchor="w")
        self.preset = tk.Text(page, wrap="word", font=("Microsoft YaHei UI", 11))
        self.preset.pack(expand=True, fill="both", pady=8)
        self.preset.insert("1.0", saved.get("preset", DEFAULT_PRESET))
        ttk.Button(page, text="保存预设", command=lambda: self.save(remember_keys=False)).pack(anchor="e")
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.after(100, self.drain)

    @staticmethod
    def page(tabs, title):
        page = ttk.Frame(tabs, padding=14)
        tabs.add(page, text=title)
        return page

    def task_page(self, tabs):
        page = self.page(tabs, "自主任务")
        ttk.Label(page, text="初始任务描述").pack(anchor="w")
        self.task = tk.Text(page, height=5, wrap="word", font=("Microsoft YaHei UI", 11))
        self.task.pack(fill="x", pady=7)
        row = ttk.Frame(page)
        row.pack(fill="x")
        self.start_button = ttk.Button(row, text="启动整项任务", command=self.start_task)
        self.start_button.pack(side="left")
        ttk.Button(row, text="中止任务", command=self.cancel).pack(side="left", padx=8)
        ttk.Checkbutton(row, text="启用 RTC（异步）", variable=self.rtc).pack(side="left")
        ttk.Label(page, text="System 2 计划、Client 实发参数与任务结果").pack(anchor="w", pady=(14, 4))
        panel = ttk.Frame(page)
        panel.pack(fill="both", expand=True)
        self.log = tk.Text(panel, wrap="word", state="disabled", font=("Consolas", 10))
        bar = ttk.Scrollbar(panel, command=self.log.yview)
        self.log.configure(yscrollcommand=bar.set)
        bar.pack(side="right", fill="y")
        self.log.pack(side="left", fill="both", expand=True)

    def monitor_page(self, tabs):
        page = self.page(tabs, "机器人监视")
        ttk.Label(page, textvariable=self.sensor).pack(anchor="w", pady=(0, 8))
        panel = ttk.Frame(page)
        panel.pack(fill="both", expand=True)
        self.cameras = {}
        for index, (key, title) in enumerate(CAMERAS.items()):
            box = ttk.LabelFrame(panel, text=title, padding=6)
            box.grid(row=0, column=index, sticky="nsew", padx=4)
            panel.columnconfigure(index, weight=1, uniform="cameras")
            self.cameras[key] = ttk.Label(box, text="等待画面", anchor="center")
            self.cameras[key].pack(fill="both", expand=True)
        panel.rowconfigure(0, weight=1)
        self.arms = ttk.Label(page, text="等待双臂实测读数", justify="left", wraplength=1000)
        self.arms.pack(anchor="w", pady=12)

    def settings_page(self, tabs):
        page = self.page(tabs, "连接设置")
        for row, (key, (label, _)) in enumerate(FIELDS.items()):
            ttk.Label(page, text=label).grid(row=row, column=0, sticky="w", pady=4)
            if key == "XR_EX001_EMBODIMENT":
                widget = ttk.Combobox(page, textvariable=self.fields[key], state="readonly",
                                      values=("quanta_x1_pro/gripper-g", "quanta_x1_pro/gripper-h"))
            else:
                widget = ttk.Entry(page, textvariable=self.fields[key], show="•" if key in SECRETS else "")
            widget.grid(row=row, column=1, sticky="ew", padx=15)
        page.columnconfigure(1, weight=1)
        ttk.Checkbutton(page, text="本次连接允许机器自主运动", variable=self.motion).grid(
            row=len(FIELDS), column=0, columnspan=2, sticky="w", pady=8)
        row = ttk.Frame(page)
        row.grid(row=len(FIELDS) + 1, column=0, columnspan=2, sticky="w")
        ttk.Button(row, text="保存设置", command=self.save).pack(side="left")
        ttk.Button(row, text="启动连接与 Harness", command=self.connect).pack(side="left", padx=8)
        ttk.Button(row, text="断开机器人连接", command=self.disconnect).pack(side="left")
        ttk.Label(page, text=f"配置与服务日志 · {CONFIG}").grid(
            row=len(FIELDS) + 2, column=0, columnspan=2, sticky="w", pady=8)

    def save(self, *, remember_keys=True):
        values = {key: value.get().strip() for key, value in self.fields.items() if key not in SECRETS}
        values.update(preset=self.preset.get("1.0", "end-1c"), rtc=self.rtc.get(), _desktop_token=self.token)
        try:
            encrypted = self.encrypted_api_keys
            if remember_keys:
                encrypted = {key: encrypt_key(value) for key in API_KEYS
                             if (value := self.fields[key].get().strip())}
            values["encrypted_api_keys"] = encrypted
            target = CONFIG / "settings.json"
            temporary = CONFIG / f".settings-{uuid4().hex}.tmp"
            try:
                temporary.write_text(json.dumps(values, ensure_ascii=False, indent=2), encoding="utf-8")
                temporary.replace(target)
            finally:
                temporary.unlink(missing_ok=True)
        except (OSError, ValueError):
            messagebox.showerror("保存失败", "无法加密密钥或写入设置文件。请检查 Windows 账户和配置目录。")
            return False
        self.encrypted_api_keys = encrypted
        self.status.set("已保存设置与 API Key" if remember_keys else "已保存普通设置与预设")
        return True

    def spawn(self, name, args, settings=None, keep=False, cwd=None, env=None):
        with (CONFIG / f"{name}.log").open("wb") as log:
            process = subprocess.Popen(args, stdin=subprocess.PIPE if settings is not None else subprocess.DEVNULL,
                                       stdout=log, stderr=subprocess.STDOUT,
                                       cwd=cwd, env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.processes[name] = process
        if settings is not None:
            process.stdin.write(json.dumps(settings).encode() + b"\n")
            process.stdin.flush()
            if not keep:
                process.stdin.close()
        return process

    def connect(self):
        if self.connecting or self.task_id or self.connected:
            return
        values = {key: var.get().strip() for key, var in self.fields.items()}
        motion = self.motion.get()
        required = set(FIELDS) if motion else set(FIELDS) - {"WALLX_API_KEY", "WALLX_MODEL_ADDRESS"}
        if missing := sorted(key for key in required if not values[key]):
            messagebox.showerror("缺少配置", "\n".join(missing))
            return
        if values["XR_EX001_CLIENT_TOKEN"] == values["XR_EX001_MONITOR_TOKEN"]:
            messagebox.showerror("凭据重复", "控制和监视需要不同的凭据。")
            return
        if not self.save(remember_keys=False):
            return
        self.connecting = True
        self.status.set("正在连接并准备本机 Harness…")
        threading.Thread(target=self.connect_worker, args=(values, motion), daemon=True).start()

    def connect_worker(self, values, motion):
        try:
            workspace = Path(values["workspace"]).expanduser().resolve(strict=True)
            if not (workspace / "deploy/desktop_core.py").is_file():
                raise ValueError("请选择 Windows Git 检出中的 xr-harness 目录。")
            python = shutil.which("python.exe")
            if not python:
                raise RuntimeError("请安装 Windows 版 Python 3.12+ 并加入 PATH。")
            check_python = subprocess.run(
                [python, "-c", "import sys; sys.exit(sys.version_info < (3,12))"],
                capture_output=True, timeout=10, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if check_python.returncode:
                raise RuntimeError("PATH 上的 Windows Python 需要 3.12 或更高版本。")
            self.harness_token = secrets.token_hex(32)
            values["XR_DESKTOP_TOKEN"] = self.harness_token
            env = os.environ.copy()
            portable_node = Path(sys.executable).parent / "runtime" / "node"
            if getattr(sys, "frozen", False) and (portable_node / "node.exe").is_file():
                env["PATH"] = str(portable_node) + os.pathsep + env.get("PATH", "")
            harness = self.spawn("harness", [python, "-u", "deploy/desktop_core.py"], values,
                                 keep=True, cwd=workspace, env=env)
            while not self.closing and harness.poll() is None:
                try:
                    if request(18766, "/health", self.harness_token, timeout=1).get("ready"):
                        break
                except (OSError, RuntimeError, ValueError):
                    pass
                time.sleep(0.5)
            else:
                raise RuntimeError("Windows Harness 启动失败，请检查 harness.log。")
            ssh = ssh_command(values["host"], values["container"], values["remote_dir"], 8765)[:-1]
            remote = ["docker", "exec", "-i", values["container"], "python3",
                      values["remote_dir"].rstrip("/") + "/ex001_bridge.py", "--env-stdin"]
            bridge = {key: values[key] for key in FIELDS if key.startswith(("WALLX_", "XR_EX001_"))}
            bridge["XR_EX001_ENABLE_MOTION"] = "1" if motion else "0"
            self.spawn("client", ssh + [shlex.join(remote)], bridge, keep=True)
            proxy = self.spawn("ssh", [python, "ex001_ssh.py", "laptop", "--port", "18767",
                               "--host", values["host"], "--container", values["container"],
                               "--remote-dir", values["remote_dir"]], cwd=workspace)
            token = values["XR_EX001_MONITOR_TOKEN"]
            for _ in range(18):
                if self.closing or any(p.poll() is not None for p in self.processes.values()):
                    raise RuntimeError("SSH 或容器启动退出，请检查 client.log 和 ssh.log")
                try:
                    request(18767, "/v1/status", token, timeout=2)
                    break
                except (RuntimeError, OSError):
                    time.sleep(0.5)
            else:
                raise RuntimeError("无法读取容器状态，请检查 Windows SSH 和容器桥接日志。")
            if self.closing:
                return
            threading.Thread(target=self.monitor, args=(token, proxy), daemon=True).start()
            self.events.put(("connected", motion))
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
            self.stop_links()
            self.events.put(("error", str(error)))

    def monitor(self, token, proxy):
        while not self.closing and proxy.poll() is None:
            try:
                data = request(18767, "/v1/observe", token, {}, timeout=12)["observation"]
                age = time.time() - min(data["timestamps"].values())
                if not -1 <= age <= 3:
                    raise RuntimeError("传感器时间戳超出新鲜度窗口")
                frames = {}
                for key in CAMERAS:
                    with Image.open(io.BytesIO(base64.b64decode(data["images"][key]))) as frame:
                        frame.thumbnail((350, 290))
                        frames[key] = frame.copy()
                self.events.put(("frames", (frames, data, time.monotonic() - max(0, age))))
            except (OSError, ValueError, RuntimeError, KeyError) as error:
                self.events.put(("stale", str(error)))
            time.sleep(1)

    def start_task(self):
        task = self.task.get("1.0", "end-1c").strip()
        preset = self.preset.get("1.0", "end-1c")
        if self.task_id or not self.connected or not self.motion_enabled or not task:
            messagebox.showinfo("无法启动", "需要启用自主运动的连接和一条初始任务。")
            return
        if len(task) > 3000 or len(preset) > 6000:
            messagebox.showinfo("输入过长", "任务限 3000 字符，预设限 6000 字符。")
            return
        self.task_id = str(uuid4())
        self.start_button.state(["disabled"])
        self.status.set("任务运行中")
        payload = {"task": task, "preset": preset, "rtc": self.rtc.get()}
        threading.Thread(target=self.task_worker, args=(self.task_id, payload), daemon=True).start()

    def task_worker(self, task_id, payload):
        path, cursor, missing = "/task/" + task_id, 0, 0
        try:
            pending = request(18766, path, self.harness_token, payload, timeout=8)
        except (OSError, RuntimeError) as error:
            self.events.put(("log", ("提交状态待核实", str(error))))
            pending = None
        while not self.closing:
            try:
                value = pending or request(18766, f"{path}?after={cursor}", self.harness_token, timeout=4)
                pending = None
                cursor = value["next"]
                for event in value["events"]:
                    self.events.put(("log", (event["type"], event["value"])))
                if value["done"]:
                    self.events.put(("done", "任务已结束"))
                    return
                missing = 0
            except (OSError, RuntimeError) as error:
                missing += 1
                if str(error) == "Task not found" and missing >= 3:
                    self.events.put(("done", "Harness 未接受任务"))
                    return
                if missing == 1:
                    self.events.put(("log", ("正在核实任务连接", str(error))))
            time.sleep(0.6)

    def cancel(self):
        if self.task_id:
            threading.Thread(target=self.cancel_worker, args=(self.task_id,), daemon=True).start()

    def cancel_worker(self, task_id):
        try:
            request(18766, f"/task/{task_id}/cancel", self.harness_token, {}, timeout=4)
            result = "等待 Agent 结束和 Client 停止回执"
        except (OSError, RuntimeError) as error:
            result = f"中止请求未确认 · {error}"
        self.events.put(("log", ("中止", result)))

    def drain(self):
        labels = {"plan": "System 2 计划", "step": "System 2 轮次", "dispatch": "发往容器的参数",
                  "client": "官方 Client 实发参数", "ended": "任务报告", "stop": "Client 停止回执",
                  "started": "任务开始", "message": "Agent", "error": "错误"}
        try:
            while True:
                kind, value = self.events.get_nowait()
                if kind == "frames":
                    frames, data, self.frame_time = value
                    for key, frame in frames.items():
                        self.images[key] = ImageTk.PhotoImage(frame)
                        self.cameras[key].configure(image=self.images[key], text="")
                    self.sensor.set(f"采样 {data['captured_at']}  ·  最大时差 {data['skew_s'] * 1000:.0f} ms")
                    self.arms.configure(text="\n".join(
                        f"{label}  末端 {arm['position_m']} m · 姿态 {arm['orientation_xyzw']} · "
                        f"夹爪 {arm['gripper_rad']:.4f} rad · {arm['frame_id']}"
                        for side, label in (("left", "左臂"), ("right", "右臂")) if (arm := data["arms"].get(side))))
                elif kind == "stale":
                    self.clear_frames(value)
                elif kind == "connected":
                    self.connecting, self.connected, self.motion_enabled = False, True, value
                    self.status.set("已连接 · 自主模式" if value else "已连接 · 只读")
                elif kind == "error":
                    self.connecting = self.connected = False
                    self.status.set("连接失败")
                    messagebox.showerror("连接失败", value)
                elif kind == "done":
                    self.task_id = None
                    self.start_button.state(["!disabled"])
                    self.status.set(value)
                elif kind == "log":
                    name, data = value
                    text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False, indent=2)
                    self.log.configure(state="normal")
                    self.log.insert("end", f"[{time.strftime('%H:%M:%S')}] {labels.get(name, name)}\n{text}\n\n")
                    self.log.see("end")
                    self.log.configure(state="disabled")
        except Empty:
            pass
        if self.frame_time and time.monotonic() - self.frame_time > 3:
            self.clear_frames("观测已过期")
        self.root.after(150, self.drain)

    def clear_frames(self, reason):
        self.frame_time = 0
        self.images.clear()
        self.sensor.set(reason)
        self.arms.configure(text="等待双臂实测读数")
        for widget in self.cameras.values():
            widget.configure(image="", text="等待画面")

    def stop_links(self):
        for name in ("client", "harness"):
            process = self.processes.get(name)
            if process and process.stdin and not process.stdin.closed:
                try:
                    process.stdin.close()
                except OSError:
                    pass
        proxy = self.processes.get("ssh")
        if proxy and proxy.poll() is None:
            proxy.terminate()
        harness = self.processes.get("harness")
        if harness and harness.poll() is None:
            try:
                harness.wait(timeout=30)
            except subprocess.TimeoutExpired:
                self.events.put(("log", ("Harness 收尾", "仍在退出，请检查 harness.log。")))
        self.processes.clear()

    def disconnect(self):
        if self.task_id or self.connecting:
            messagebox.showinfo("正在运行", "请等待启动结束，或先中止当前任务。")
            return
        self.stop_links()
        self.connected = self.motion_enabled = False
        self.clear_frames("已断开机器人连接")
        self.status.set("已断开")

    def close(self):
        if self.connecting:
            messagebox.showinfo("正在启动", "请等待本机 Harness 和连接启动完成。")
            return
        if self.task_id:
            self.cancel()
            messagebox.showinfo("正在收尾", "已请求中止。任务结束后可以关闭窗口。")
            return
        self.closing = True
        self.stop_links()
        self.root.destroy()


def main():
    global CONFIG
    parser = argparse.ArgumentParser()
    parser.add_argument("--smoke", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.smoke:
        CONFIG = args.smoke.with_suffix(".settings")
    root = tk.Tk()
    app = Console(root)
    if args.smoke:
        def verify():
            assert app.start_button.winfo_exists() and len(app.cameras) == 3
            fake = {key: Image.new("RGB", (80, 48), "#405c63") for key in CAMERAS}
            arm = {"position_m": [0, 0.1, 0.2], "orientation_xyzw": [0, 0, 0, 1],
                   "gripper_rad": 0.25, "frame_id": "fixture"}
            app.events.put(("frames", (fake, {"captured_at": "fixture", "skew_s": 0,
                                            "arms": {"left": arm, "right": arm}}, time.monotonic())))
            app.events.put(("log", ("client", {"instruction": "Fold the towel.", "infer-type": "async"})))
            app.drain()
            assert len(app.images) == 3 and "fixture" in app.arms.cget("text")
            assert "Fold the towel." in app.log.get("1.0", "end")
            samples = {"XR_API_KEY": "fixture-vision-key", "WALLX_API_KEY": "fixture-wallx-key"}
            for name, value in samples.items():
                app.fields[name].set(value)
            assert app.save()
            written = (CONFIG / "settings.json").read_text(encoding="utf-8")
            assert all(value not in written for value in samples.values())
            restored = Console(tk.Toplevel(root))
            assert all(restored.fields[name].get() == value for name, value in samples.items())
            restored.fields["WALLX_API_KEY"].set("")
            assert restored.save()
            remaining = json.loads((CONFIG / "settings.json").read_text(encoding="utf-8"))["encrypted_api_keys"]
            assert set(remaining) == {"XR_API_KEY"}
            args.smoke.write_text("Native GUI initialized; API keys saved, restored and cleared\n", encoding="utf-8")
            root.destroy()
        root.after(300, verify)
    root.mainloop()


if __name__ == "__main__":
    main()
