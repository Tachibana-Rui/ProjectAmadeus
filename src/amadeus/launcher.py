"""Standard-library-only desktop launcher; no provider or key imports."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Callable
import urllib.request
import webbrowser

REQUIRED = ("pydantic", "fastapi", "uvicorn", "mcp", "qdrant_client", "fastembed", "httpx")


class LaunchError(RuntimeError):
    """Only safe application-authored diagnostics are shown in the GUI."""


def hidden_options() -> dict[str, Any]:
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}


def launcher_config(root: Path) -> dict[str, Any]:
    try:
        path = root / "config/settings.json"
        data = json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}
        port = int(os.environ.get("AMADEUS_PORT", data.get("port", 8765)))
        host = os.environ.get("AMADEUS_HOST", data.get("host", "127.0.0.1"))
        if host not in {"127.0.0.1", "localhost", "0.0.0.0", "::", "::1"} or not 1024 <= port <= 65535:
            raise ValueError("Desktop launcher requires a local address")
        connect_host = "::1" if host in {"::", "::1"} else "127.0.0.1"
        url = f"http://{'[' + connect_host + ']' if ':' in connect_host else connect_host}:{port}"
        runtime = Path(data.get("runtime_dir", "data/runtime"))
        return {
            "host": host,
            "connect_host": connect_host,
            "port": port,
            "url": url,
            "runtime": runtime if runtime.is_absolute() else root / runtime,
            "config_path": path,
        }
    except (ValueError, TypeError, OSError) as error:
        raise LaunchError(
            f"无法读取启动配置（{type(error).__name__}）。请检查 config/settings.json 的 host、port 和 runtime_dir。"
        ) from None


def candidates(root: Path) -> list[Path]:
    values = [root / ".venv/Scripts/python.exe", root / ".venv/bin/python"]
    current = Path(sys.executable)
    values.append(current.with_name("python.exe") if sys.platform == "win32" else current)
    for name in ("python", "python3"):
        found = shutil.which(name)
        if found:
            values.append(Path(found))
    py = shutil.which("py")
    if py:
        try:
            result = subprocess.run(
                [py, "--list-paths"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                **hidden_options(),
            )
            for line in (result.stdout + "\n" + result.stderr).splitlines():
                match = re.search(r"([A-Za-z]:[\\/].*python(?:[0-9.]*)?\.exe)\s*$", line, re.I)
                if match:
                    values.append(Path(match.group(1)))
        except (OSError, subprocess.TimeoutExpired):
            pass
    result_paths = []
    seen = set()
    for value in values:
        normalized = os.path.normcase(str(value.resolve()))
        if normalized not in seen and value.is_file():
            result_paths.append(value)
            seen.add(normalized)
    return result_paths


def probe_python(executable: Path) -> dict[str, Any]:
    code = (
        "import importlib.util,json,sys; "
        f"missing=[n for n in {REQUIRED!r} if importlib.util.find_spec(n) is None]; "
        "print(json.dumps({'version':list(sys.version_info[:2]),'missing':missing}))"
    )
    try:
        result = subprocess.run(
            [str(executable), "-c", code],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            **hidden_options(),
        )
        data = json.loads(result.stdout.strip())
        return {
            "usable": result.returncode == 0 and data["version"] >= [3, 11] and not data["missing"],
            "missing": data["missing"],
            "version": data["version"],
        }
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
        return {"usable": False, "missing": ["interpreter_probe_failed"]}


def select_python(root: Path, progress: Callable[[str], None]) -> Path:
    for executable in candidates(root):
        progress(f"检查 Python 环境：{executable}")
        if probe_python(executable)["usable"]:
            return executable
    raise LaunchError(
        "未找到安装完整依赖的 Python 3.11+。\n请在项目终端运行：\npython -m pip install -r requirements.lock\n不会自动修改系统 Python 或文件关联。"
    )


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def is_amadeus(url: str) -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with opener.open(url + "/health", timeout=0.6) as response:
            payload = json.loads(response.read(8192))
            return (
                isinstance(payload, dict)
                and payload.get("service") == "project-amadeus"
                and payload.get("status") == "alive"
            )
    except (OSError, ValueError):
        return False


def occupied(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.4):
            return True
    except OSError:
        return False


def startup_failure_reason(log_path: Path, start_offset: int) -> str:
    """Classify only this launch's bounded output; never echo untrusted log text."""
    try:
        with log_path.open("rb") as log:
            log.seek(0, os.SEEK_END)
            end = log.tell()
            if end <= start_offset:
                return ""
            log.seek(max(start_offset, end - 131072))
            recent = log.read(131072).decode("utf-8", errors="replace").lower()
    except OSError:
        return ""
    if (
        "embedding_model_missing" in recent
        or "embeddingmodelmissing" in recent
        or (
            "fastembed" in recent
            and any(message in recent for message in (
                "could not find model in cache_dir", "could not load model",
                "could not find the model tar.gz file", "local model cache is missing",
            ))
        )
    ):
        return (
            "本地检索模型缓存缺失或不完整，语料检索无法初始化。\n"
            "请在项目目录运行：python scripts/setup_retrieval.py\n"
            "默认缓存目录：models/fastembed；详情见 docs/QUICKSTART.md。"
        )
    if "modulenotfounderror:" in recent or "importerror:" in recent:
        return "Python 依赖缺失或版本不兼容。请使用项目环境安装 requirements.lock 中的依赖。"
    if "already accessed by another instance" in recent or "storage folder is already accessed" in recent:
        return "本地向量库已被另一个 Amadeus 进程占用。请关闭重复启动的实例后重试。"
    return ""


def startup_failure(log_path: Path, start_offset: int, code: int) -> LaunchError:
    reason = startup_failure_reason(log_path, start_offset)
    if reason:
        message = f"Amadeus 服务未能启动：\n{reason}\n进程已结束（退出码 {code}）。"
    else:
        message = f"Amadeus 服务在完成初始化前结束，未能就绪（退出码 {code}）。"
    return LaunchError(f"{message}\n详细日志：{log_path}")


def launch(
    root: Path, *, progress: Callable[[str], None] = lambda _: None, timeout: float = 90
) -> dict[str, Any]:
    """Start/reuse the app, checking HTTP identity and child exit, not just TCP."""
    config = launcher_config(root)
    config["runtime"].mkdir(parents=True, exist_ok=True)
    log_path = config["runtime"] / "service.log"
    progress("检查 Amadeus 服务状态…")
    if is_amadeus(config["url"]):
        return {"status": "already_running", "url": config["url"], "log": str(log_path)}
    if occupied(config["connect_host"], config["port"]):
        raise LaunchError(
            f"端口 {config['port']} 已被其他程序占用，未停止任何进程。\n请修改 config/settings.json 的 port 和 allowed_origins 后重试。"
        )
    executable = select_python(root, progress)
    environment = os.environ.copy()
    environment["AMADEUS_ROOT"] = str(root)
    environment["PYTHONPATH"] = str(root / "src") + (
        os.pathsep + environment["PYTHONPATH"] if environment.get("PYTHONPATH") else ""
    )
    environment["PYTHONIOENCODING"] = "utf-8"
    command = [str(executable), "-m", "amadeus", "--config", str(config["config_path"]), "serve"]
    progress(f"正在加载语料索引与模型，请稍候…\n使用：{executable}")
    with log_path.open("a", encoding="utf-8") as log:
        log.write(
            f"\n[launcher] {time.strftime('%Y-%m-%d %H:%M:%S')} python={executable} url={config['url']}\n"
        )
        log.flush()
        log_start = log_path.stat().st_size
        process = subprocess.Popen(
            command,
            cwd=root,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            **hidden_options(),
        )
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        code = process.poll()
        if code is not None:
            raise startup_failure(log_path, log_start, code)
        if is_amadeus(config["url"]):
            return {
                "status": "started",
                "url": config["url"],
                "pid": process.pid,
                "python": str(executable),
                "log": str(log_path),
            }
        time.sleep(0.25)
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
    reason = startup_failure_reason(log_path, log_start)
    detail = f"\n{reason}" if reason else ""
    raise LaunchError(f"启动超过 {timeout:g} 秒；已停止本次启动的子进程。{detail}\n详细日志：{log_path}")


def error_message(error: Exception) -> str:
    return (
        str(error)
        if isinstance(error, LaunchError)
        else f"启动遇到 {type(error).__name__}。请检查项目权限与 data/runtime/service.log。"
    )


def desktop(root: Path) -> None:
    import tkinter as tk
    from tkinter import ttk

    window = tk.Tk()
    window.title("Amadeus · 启动工作台")
    window.geometry("700x390")
    window.minsize(660, 340)
    status = tk.StringVar(value="正在准备启动…")
    url = tk.StringVar()
    ttk.Label(window, text="AMADEUS", font=("Segoe UI", 20)).pack(anchor="w", padx=24, pady=(20, 8))
    ttk.Label(window, textvariable=status, wraplength=650).pack(fill="x", padx=24, pady=8)
    ttk.Entry(window, textvariable=url, state="readonly").pack(fill="x", padx=24, pady=10)
    bar = ttk.Progressbar(window, mode="indeterminate")
    bar.pack(fill="x", padx=24, pady=8)
    bar.start()
    buttons = ttk.Frame(window)
    buttons.pack(fill="x", padx=24, pady=8)

    def open_browser() -> None:
        try:
            if not webbrowser.open(url.get()):
                status.set("服务已就绪，但无法自动打开浏览器。请复制下方网址手动访问。")
        except Exception:
            status.set("服务已就绪，浏览器未能打开。请复制下方网址手动访问。")

    open_button = ttk.Button(buttons, text="打开工作台", command=open_browser, state="disabled")
    open_button.pack(side="left")
    ttk.Button(buttons, text="关闭启动窗口", command=window.destroy).pack(side="right")
    updates: queue.Queue[tuple[str, Any]] = queue.Queue()

    def worker() -> None:
        try:
            result = launch(root, progress=lambda value: updates.put(("progress", value)))
            updates.put(("done", result))
        except Exception as error:
            updates.put(("error", error_message(error)))

    def poll() -> None:
        try:
            while True:
                kind, value = updates.get_nowait()
                if kind == "progress":
                    status.set(value)
                elif kind == "error":
                    bar.stop()
                    status.set(value)
                else:
                    bar.stop()
                    url.set(value["url"])
                    status.set("服务已就绪。关闭此启动窗口不会停止服务；可在工作台设置中停止服务。")
                    open_button.configure(state="normal")
                    open_browser()
        except queue.Empty:
            pass
        window.after(100, poll)

    threading.Thread(target=worker, daemon=False).start()
    window.after(100, poll)
    window.mainloop()


def main(root: Path | None = None) -> None:
    root = root or Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description="Amadeus desktop bootstrap")
    parser.add_argument("--headless", action="store_true")
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    if args.headless:
        try:
            result = launch(root, progress=lambda value: print(value, flush=True))
            print(json.dumps(result, ensure_ascii=False), flush=True)
            if not args.no_browser and not webbrowser.open(result["url"]):
                print("请手动访问：" + result["url"], flush=True)
        except Exception as error:
            print(error_message(error), file=sys.stderr)
            raise SystemExit(1) from None
    else:
        try:
            desktop(root)
        except Exception as error:
            if sys.platform == "win32":
                import ctypes

                ctypes.windll.user32.MessageBoxW(None, error_message(error), "Amadeus 启动失败", 0x10)
            else:
                raise


if __name__ == "__main__":
    main()
