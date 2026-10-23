from __future__ import annotations

import argparse
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

from local_mysql import ensure_mysql

ROOT = Path(__file__).resolve().parents[1]
FRONTEND_DIR = ROOT / "frontend"


def _check_port(port: int) -> None:
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind(("127.0.0.1", port))
        except OSError as exc:
            raise RuntimeError(f"Port {port} is already in use; stop its service or select another port.") from exc


def stop_processes(processes: list[subprocess.Popen]) -> None:
    for process in processes:
        if process.poll() is None:
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGTERM)
            else:
                process.terminate()
    for process in processes:
        try:
            process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()


def main() -> int:
    parser = argparse.ArgumentParser(description="Start Voice TA backend, frontend and local MySQL.")
    parser.add_argument("--backend-port", type=int, default=8000)
    parser.add_argument("--frontend-port", type=int, default=3000)
    parser.add_argument("--skip-install", action="store_true")
    args = parser.parse_args()
    _check_port(args.backend_port)
    _check_port(args.frontend_port)
    ensure_mysql()
    npm = shutil.which("npm") or str(Path(sys.executable).parent / "npm")
    env = os.environ.copy()
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "")
    env["NEXT_PUBLIC_API_BASE_URL"] = f"http://127.0.0.1:{args.backend_port}"
    env.setdefault("NEXT_TELEMETRY_DISABLED", "1")
    if not args.skip_install and not (FRONTEND_DIR / "node_modules").exists():
        subprocess.run([npm, "ci"], cwd=FRONTEND_DIR, env=env, check=True)
    # Uvicorn 0.30 also watches cwd even with --reload-dir. Exclude runtime
    # directories explicitly so uploaded student .py files never restart it.
    runtime_dirs = [ROOT / name for name in ("data", "frontend", "output", "tmp", "logs", "tests", "scripts", "examples", "ros_voice")]
    reload_excludes = [argument for directory in runtime_dirs
                       for argument in ("--reload-exclude", str(directory))]
    commands = [
        ([sys.executable, "-m", "uvicorn", "backend.app.main:app", "--reload",
          "--reload-dir", str(ROOT / "backend"),
          *reload_excludes,
          "--host", "127.0.0.1", "--port", str(args.backend_port)], ROOT),
        ([npm, "run", "dev", "--", "--hostname", "127.0.0.1", "--port", str(args.frontend_port)], FRONTEND_DIR),
    ]
    print(f"Backend: http://127.0.0.1:{args.backend_port}", flush=True)
    print(f"Frontend: http://localhost:{args.frontend_port}", flush=True)
    print("Ctrl+C stops backend and frontend. MySQL retains the project database.", flush=True)
    pid_path = ROOT / "logs/dev.pid"
    pid_path.parent.mkdir(exist_ok=True)
    pid_path.write_text(str(os.getpid()))
    def interrupt(_signum, _frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupt)
    processes = []
    try:
        for command, directory in commands:
            processes.append(subprocess.Popen(command, cwd=directory, env=env,
                                               start_new_session=os.name == "posix"))
        while True:
            for process in processes:
                if process.poll() is not None:
                    return process.returncode or 1
            time.sleep(1)
    except KeyboardInterrupt:
        return 0
    finally:
        stop_processes(processes)
        pid_path.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
