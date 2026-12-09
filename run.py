#!/usr/bin/env python3
"""Start Semantic Pipeline Studio with one command.

    python run.py          Build the frontend when needed, then serve the UI and
                           API together on http://localhost:8000
    python run.py --dev    Hot-reloading backend (port 8000) and Vite dev server
                           (port 5173) side by side; Ctrl+C stops both.

Fuseki is an external service and still has to be started separately. The EYE
reasoner is installed automatically (npm package eyereasoner) unless native EYE
is available.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
FRONTEND = ROOT / "frontend"
DIST_INDEX = FRONTEND / "dist" / "index.html"
REASONING = ROOT / "reasoning"


BACKEND_MODULES = ("fastapi", "uvicorn", "multipart", "rdflib", "pyshacl", "openpyxl", "requests")


def check_backend_dependencies() -> None:
    missing = [name for name in BACKEND_MODULES if importlib.util.find_spec(name) is None]
    if missing:
        sys.exit(
            f"Missing Python packages for {sys.executable}: {', '.join(missing)}\n"
            "Create and activate a virtual environment, then install the requirements:\n"
            "  python3 -m venv .venv\n"
            "  source .venv/bin/activate        (Windows: .\\.venv\\Scripts\\Activate.ps1)\n"
            "  python -m pip install -r requirements.txt"
        )


def npm() -> str:
    executable = shutil.which("npm")  # resolves npm.cmd on Windows
    if not executable:
        sys.exit("npm was not found on PATH. Install Node.js to build the frontend.")
    return executable


def ensure_frontend_dependencies() -> None:
    if not (FRONTEND / "node_modules").is_dir():
        print("Installing frontend dependencies...")
        subprocess.run([npm(), "install"], cwd=FRONTEND, check=True)


def ensure_reasoner() -> None:
    """Install the WebAssembly build of EYE unless native EYE is configured or on PATH."""
    if os.getenv("EYE_COMMAND") or shutil.which("eye"):
        return
    wanted = json.loads((REASONING / "package.json").read_text(encoding="utf-8"))["dependencies"]["eyereasoner"]
    installed = REASONING / "node_modules" / "eyereasoner" / "package.json"
    if installed.is_file() and json.loads(installed.read_text(encoding="utf-8")).get("version") == wanted:
        return
    executable = shutil.which("npm")
    if not executable:
        print("EYE reasoning is unavailable: install Node.js for the bundled reasoner, or install native EYE.")
        return
    print("Installing the EYE reasoner (npm package eyereasoner)...")
    command = "ci" if (REASONING / "package-lock.json").is_file() else "install"
    if subprocess.run([executable, command, "--no-audit", "--no-fund"], cwd=REASONING).returncode != 0:
        print("The EYE reasoner could not be installed. The Reasoning workspace stays unavailable.")


def frontend_is_stale() -> bool:
    if not DIST_INDEX.is_file():
        return True
    built_at = DIST_INDEX.stat().st_mtime
    sources = [
        FRONTEND / "index.html",
        FRONTEND / "vite.config.js",
        FRONTEND / "package.json",
        *(FRONTEND / "src").rglob("*"),
    ]
    plugin_ui = os.getenv("STUDIO_PLUGIN_UI")
    if plugin_ui:
        sources.extend(Path(plugin_ui).resolve().parent.rglob("*"))
    return any(path.is_file() and path.stat().st_mtime > built_at for path in sources)


def build_frontend(force: bool) -> None:
    if not force and not frontend_is_stale():
        print("Frontend build is up to date.")
        return
    ensure_frontend_dependencies()
    print("Building frontend...")
    subprocess.run([npm(), "run", "build"], cwd=FRONTEND, check=True)


def uvicorn_command(host: str, port: int, reload: bool) -> list[str]:
    command = [
        sys.executable, "-m", "uvicorn", "pipeline.playground_server:app",
        "--host", host, "--port", str(port),
    ]
    return command + ["--reload"] if reload else command


def _use_child_sessions() -> bool:
    return os.name == "posix" and os.getpid() != os.getpgrp()


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _stop_processes(processes: list[subprocess.Popen], use_pgid: bool, timeout: float = 5.0) -> None:
    for process in processes:
        if use_pgid:
            if process.poll() is None or _group_alive(process.pid):
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        elif process.poll() is None:
            process.terminate()

    deadline = time.monotonic() + timeout
    for process in processes:
        while process.poll() is None or (use_pgid and _group_alive(process.pid)):
            if time.monotonic() >= deadline:
                break
            try:
                time.sleep(0.1)
            except KeyboardInterrupt:
                deadline = 0.0
                break

    for process in processes:
        still_alive = process.poll() is None or (use_pgid and _group_alive(process.pid))
        if still_alive:
            if use_pgid:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                process.kill()
        try:
            process.wait(timeout=2)
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            pass


def run_together(commands: list[tuple[list[str], Path]]) -> int:
    """Run processes side by side; stop all of them when one exits or on Ctrl+C."""
    use_pgid = _use_child_sessions()
    processes = [
        subprocess.Popen(command, cwd=cwd, start_new_session=use_pgid)
        for command, cwd in commands
    ]
    try:
        while all(process.poll() is None for process in processes):
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        _stop_processes(processes, use_pgid)
    return max((process.returncode or 0) for process in processes)


def _install_signal_handlers() -> dict[int, object]:
    previous: dict[int, object] = {}

    def handle_signal(signum: int, _frame) -> None:
        raise SystemExit(128 + signum)

    for name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            previous[sig] = signal.getsignal(sig)
            signal.signal(sig, handle_signal)
        except (OSError, ValueError):
            pass
    return previous


def _restore_signal_handlers(previous: dict[int, object]) -> None:
    for sig, handler in previous.items():
        try:
            signal.signal(sig, handler)
        except (OSError, ValueError):
            pass


def main() -> int:
    parser = argparse.ArgumentParser(description="Start Semantic Pipeline Studio.")
    parser.add_argument("--dev", action="store_true", help="run backend and Vite dev server with hot reload")
    parser.add_argument("--rebuild", action="store_true", help="force a fresh frontend build")
    parser.add_argument("--host", default="127.0.0.1", help="backend host (use 0.0.0.0 to expose on the network)")
    parser.add_argument("--port", type=int, default=8000, help="backend port")
    arguments = parser.parse_args()
    check_backend_dependencies()
    ensure_reasoner()

    previous_handlers = _install_signal_handlers()
    try:
        if arguments.dev:
            ensure_frontend_dependencies()
            proxy_host = "127.0.0.1" if arguments.host in {"0.0.0.0", "::"} else arguments.host
            os.environ["PIPELINE_API_URL"] = f"http://{proxy_host}:{arguments.port}"  # read by vite.config.js
            print(f"Backend: http://{arguments.host}:{arguments.port}   Frontend: http://localhost:5173")
            return run_together([
                (uvicorn_command(arguments.host, arguments.port, reload=True), ROOT),
                ([npm(), "run", "dev"], FRONTEND),
            ])

        build_frontend(force=arguments.rebuild)
        print(f"Semantic Pipeline Studio: http://{arguments.host}:{arguments.port}")
        use_pgid = _use_child_sessions()
        proc = subprocess.Popen(
            uvicorn_command(arguments.host, arguments.port, reload=False),
            cwd=ROOT,
            start_new_session=use_pgid,
        )
        try:
            return proc.wait()
        finally:
            _stop_processes([proc], use_pgid)
    except KeyboardInterrupt:
        return 0
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 1
    finally:
        _restore_signal_handlers(previous_handlers)


if __name__ == "__main__":
    sys.exit(main())
