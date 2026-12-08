"""Small, credential-free Python execution service for the agent framework."""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import signal
import socketserver
import subprocess
import tempfile
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any

MAX_BODY_BYTES = 680 * 1024 * 1024
MAX_CODE_BYTES = 64 * 1024
MAX_FILE_BYTES = 500 * 1024 * 1024
MAX_TOTAL_FILE_BYTES = 500 * 1024 * 1024
MAX_OUTPUT_BYTES = 64 * 1024
MAX_RUNTIME_SECONDS = 120
MAX_FILES = 12
SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


def _execute(request: dict[str, Any]) -> dict[str, Any]:
    code = request.get("code")
    files = request.get("files", {})
    if not isinstance(code, str) or not code.strip():
        return {"error": "Python code cannot be empty."}
    if len(code.encode("utf-8")) > MAX_CODE_BYTES:
        return {"error": "Python code exceeds the 64 KiB limit."}
    if not isinstance(files, dict) or len(files) > MAX_FILES:
        return {"error": f"At most {MAX_FILES} input files are supported."}

    total_bytes = 0
    with tempfile.TemporaryDirectory(prefix="agent-python-", dir="/work") as directory:
        workdir = Path(directory)
        for name, encoded in files.items():
            safe_name = SAFE_NAME.sub("_", os.path.basename(str(name)))
            safe_name = safe_name.strip("._")[:120]
            if not safe_name:
                safe_name = "attachment.bin"
            try:
                raw = base64.b64decode(encoded, validate=True)
            except (ValueError, TypeError):
                return {"error": f"Input file {safe_name!r} was not valid base64."}
            if len(raw) > MAX_FILE_BYTES:
                return {"error": f"Input file {safe_name!r} exceeds the 500 MiB limit."}
            total_bytes += len(raw)
            if total_bytes > MAX_TOTAL_FILE_BYTES:
                return {"error": "Input files exceed the 500 MiB total limit."}
            (workdir / safe_name).write_bytes(raw)

        with tempfile.TemporaryDirectory(
            prefix="agent-python-code-", dir="/tmp"
        ) as code_directory:
            code_path = Path(code_directory) / "user_code.py"
            code_path.write_text(code, encoding="utf-8")
            return _run_code(code_path, workdir, directory)


def _run_code(code_path: Path, workdir: Path, directory: str) -> dict[str, Any]:
    stdout_path, stderr_path = workdir / "stdout.txt", workdir / "stderr.txt"
    started = time.monotonic()
    timed_out = False
    try:
        with stdout_path.open("wb") as stdout, stderr_path.open("wb") as stderr:
            process = subprocess.Popen(
                [
                    "python",
                    "-I",
                    "-S",
                    str(Path(__file__).with_name("runner.py")),
                    str(code_path),
                ],
                cwd=directory,
                env={
                    "PATH": "/usr/local/bin:/usr/bin:/bin",
                    "HOME": directory,
                    "TMPDIR": directory,
                    "PYTHONIOENCODING": "utf-8",
                },
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
                close_fds=True,
                start_new_session=True,
            )
            try:
                return_code = process.wait(timeout=MAX_RUNTIME_SECONDS)
            except subprocess.TimeoutExpired:
                timed_out = True
                os.killpg(process.pid, signal.SIGKILL)
                return_code = process.wait()
    except (OSError, RuntimeError) as exc:
        return {
            "error": f"Could not start isolated Python process: {type(exc).__name__}."
        }

    stdout_data = stdout_path.read_bytes()[:MAX_OUTPUT_BYTES]
    stderr_data = stderr_path.read_bytes()[:MAX_OUTPUT_BYTES]
    return {
        "stdout": stdout_data.decode("utf-8", errors="replace"),
        "stderr": stderr_data.decode("utf-8", errors="replace"),
        "exit_code": return_code,
        "timed_out": timed_out,
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "output_truncated": stdout_path.stat().st_size > MAX_OUTPUT_BYTES
        or stderr_path.stat().st_size > MAX_OUTPUT_BYTES,
        "files": sorted(
            str(path.name)
            for path in workdir.iterdir()
            if path not in {stdout_path, stderr_path}
        ),
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "PythonWorker/1"

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/execute":
            self.send_error(404)
            return
        try:
            length = int(self.headers.get("Content-Length", "-1"))
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY_BYTES:
            self.send_error(413)
            return
        try:
            request = json.loads(self.rfile.read(length))
            result = _execute(request)
        except (json.JSONDecodeError, UnicodeDecodeError):
            result = {"error": "Request body must be valid JSON."}
        except Exception as exc:  # Keep worker alive after an isolated call failure.
            result = {"error": f"Python execution failed: {type(exc).__name__}."}
        body = json.dumps(result, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, _format: str, *_args: Any) -> None:
        return


class Server(socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 8


if __name__ == "__main__":
    work_root = Path("/work")
    work_root.mkdir(mode=0o700, exist_ok=True)
    os.chmod(work_root, 0o700)
    for entry in work_root.iterdir():
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(4, 0, 0, 0, 0) != 0:  # PR_SET_DUMPABLE
        raise OSError(ctypes.get_errno(), "prctl(PR_SET_DUMPABLE) failed")
    with Server(("127.0.0.1", 8081), Handler) as server:
        server.serve_forever()
