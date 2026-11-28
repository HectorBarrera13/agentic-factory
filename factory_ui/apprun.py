"""Vista Ejecutar: corre la app del proyecto (CLI, API, frontend...) y muestra su salida.

- Un proceso por destino: "base" = la carpeta del proyecto (la rama en la que trabaja el
  humano) o "CR-xxx" = el worktree de ese run (para ver sus cambios antes de completarlo).
- Sin shell: el comando es una lista de argumentos (`{python}` = interprete de la fabrica).
- Solo arranca con un clic humano; ningun agente usa esto.
- Salida (stdout+stderr) en un buffer circular de lineas numeradas; la UI pide `after=N`.
- Detener mata el arbol de procesos (npm -> vite, uv -> python...). Al cerrar Studio se
  detienen todos.
"""

from __future__ import annotations

import atexit
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path

from factory_app.project import Project, cmd_label, normalize_change_id, resolve_argv, split_cmd
from factory_app.roles import FactoryError

MAX_LINES = 5000
URL_RE = re.compile(r"https?://(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1?\])(?::\d+)?[^\s'\"<>]*")
BASE = "base"


def _clean_url(url: str) -> str:
    url = url.rstrip(".,;)]")
    return url.replace("0.0.0.0", "localhost").replace("[::]", "localhost")


class AppProcess:
    def __init__(self, target: str, argv: list[str], label: str, cwd: Path, url: str | None):
        self.target = target
        self.label = label
        self.cwd = cwd
        self.config_url = url
        self.urls: list[str] = []
        self.lines: deque[tuple[int, str]] = deque(maxlen=MAX_LINES)
        self.seq = 0
        self.started_at = time.time()
        self.ended_at: float | None = None
        self.exit_code: int | None = None
        self.stopped = False
        self._lock = threading.Lock()
        env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8",
               "FORCE_COLOR": "0", "NO_COLOR": "1"}
        kwargs: dict = {}
        if sys.platform == "win32":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        try:
            self.proc = subprocess.Popen(
                argv, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, bufsize=0, **kwargs,
            )
        except OSError as exc:
            raise FactoryError(f"no se pudo ejecutar {label!r}: {exc}") from exc
        self._append(f"$ {label}    (en {cwd})")
        threading.Thread(target=self._read, daemon=True, name=f"app-{target}").start()

    # ------------------------------------------------------------ salida
    def _append(self, text: str) -> None:
        with self._lock:
            self.seq += 1
            self.lines.append((self.seq, text))
            for m in URL_RE.finditer(text):
                url = _clean_url(m.group(0))
                if url not in self.urls:
                    self.urls.append(url)

    def _read(self) -> None:
        assert self.proc.stdout is not None
        buf = b""
        while True:
            chunk = self.proc.stdout.read1(4096) if hasattr(self.proc.stdout, "read1") \
                else self.proc.stdout.read(4096)
            if not chunk:
                break
            buf += chunk
            # \r sin \n (barras de progreso): se trata como fin de linea
            parts = re.split(rb"\r\n|\n|\r", buf)
            buf = parts.pop()
            for part in parts:
                self._append(part.decode("utf-8", errors="replace"))
        if buf:
            self._append(buf.decode("utf-8", errors="replace"))
        code = self.proc.wait()
        self.exit_code = code
        self.ended_at = time.time()
        self._append(f"[proceso terminado con codigo {code}]" if not self.stopped
                     else "[detenido]")

    # ------------------------------------------------------------ control
    @property
    def running(self) -> bool:
        return self.proc.poll() is None

    def write(self, text: str) -> None:
        if not self.running or self.proc.stdin is None:
            raise FactoryError("el proceso no esta corriendo")
        try:
            self.proc.stdin.write((text + "\n").encode("utf-8"))
            self.proc.stdin.flush()
        except OSError as exc:
            raise FactoryError(f"no se pudo escribir en la entrada: {exc}") from exc
        self._append(f"> {text}")

    def stop(self, timeout: float = 5.0) -> None:
        if not self.running:
            return
        self.stopped = True
        pid = self.proc.pid
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True,
                           check=False)
        else:
            try:
                os.killpg(pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
        try:
            self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            if sys.platform != "win32":
                try:
                    os.killpg(pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
            self.proc.kill()
            self.proc.wait(timeout=timeout)

    def status(self) -> dict:
        return {
            "target": self.target,
            "command": self.label,
            "cwd": str(self.cwd),
            "running": self.running,
            "pid": self.proc.pid,
            "exit_code": self.exit_code,
            "stopped": self.stopped,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "urls": list(self.urls) or ([self.config_url] if self.config_url else []),
            "last_seq": self.seq,
        }

    def output(self, after: int = 0) -> dict:
        with self._lock:
            lines = [{"seq": n, "text": t} for n, t in self.lines if n > after]
            first = self.lines[0][0] if self.lines else 0
        return {"lines": lines, "truncated": after < first - 1, "status": self.status()}


class AppRunner:
    def __init__(self):
        self._procs: dict[str, AppProcess] = {}
        self._guard = threading.Lock()
        self.version = 0
        atexit.register(self.stop_all)

    def _key(self, project: Project, target: str) -> str:
        return f"{project.root}::{target}"

    @staticmethod
    def target_dir(project: Project, target: str, cwd: str = "") -> Path:
        if target == BASE:
            root = project.root
        else:
            try:
                cid = normalize_change_id(target)
            except ValueError as exc:
                raise FactoryError(str(exc)) from exc
            root = project.worktree(cid)
            if not (root / ".git").exists():
                raise FactoryError(f"{cid} no tiene worktree (ya se completo o se quito)")
        folder = (root / cwd).resolve() if cwd else root
        if not folder.is_relative_to(root.resolve()):
            raise FactoryError("la carpeta de ejecucion debe estar dentro del proyecto")
        if not folder.is_dir():
            raise FactoryError(f"no existe la carpeta de ejecucion: {folder}")
        return folder

    def start(self, project: Project, target: str, command=None, cwd: str | None = None) -> dict:
        cfg = project.config.run
        cmd = split_cmd(command) if command else list(cfg.command)
        if not cmd:
            raise FactoryError("no hay comando de ejecucion: configuralo o usa Detectar")
        folder = self.target_dir(project, target, cfg.cwd if cwd is None else cwd.strip())
        key = self._key(project, target)
        with self._guard:
            old = self._procs.get(key)
            if old and old.running:
                raise FactoryError("ya esta corriendo: detenlo o reinicialo")
            proc = AppProcess(target, resolve_argv(cmd), cmd_label(cmd), folder, cfg.url)
            self._procs[key] = proc
            self.version += 1
        return proc.status()

    def get(self, project: Project, target: str) -> AppProcess:
        proc = self._procs.get(self._key(project, target))
        if proc is None:
            raise FactoryError(f"no hay ejecucion para {target}")
        return proc

    def stop(self, project: Project, target: str) -> dict:
        proc = self.get(project, target)
        proc.stop()
        self.version += 1
        return proc.status()

    def write(self, project: Project, target: str, text: str) -> dict:
        proc = self.get(project, target)
        proc.write(text)
        return proc.status()

    def statuses(self, project: Project) -> list[dict]:
        prefix = f"{project.root}::"
        return [p.status() for k, p in self._procs.items() if k.startswith(prefix)]

    def snapshot(self) -> list:
        """Firma barata para el SSE: cambia al arrancar/terminar un proceso."""
        return [self.version, *[(k, p.running) for k, p in sorted(self._procs.items())]]

    def stop_all(self) -> None:
        for proc in list(self._procs.values()):
            try:
                proc.stop(timeout=2)
            except Exception:  # noqa: BLE001 — al cerrar, mejor esfuerzo
                pass
