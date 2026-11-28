"""Asistente "Abrir proyecto": propone una config a partir de lo que hay en la carpeta.

Solo sugiere; el humano revisa y guarda. Nada se escribe aqui.
"""

from __future__ import annotations

import json
import re
import subprocess
import tomllib
from pathlib import Path

from factory_app.project import ProjectConfig

TEST_DIR_CANDIDATES = ("tests", "test", "spec", "__tests__")
DOC_CANDIDATES = {
    "requirements": ("docs/REQUIREMENTS.md", "REQUIREMENTS.md", "docs/requirements.md"),
    "spec": ("docs/SPEC.md", "SPEC.md", "docs/spec.md"),
    "architecture": ("docs/ARCHITECTURE.md", "ARCHITECTURE.md", "docs/architecture.md"),
    "repo_map": ("docs/REPO_MAP.md", "REPO_MAP.md"),
}


# carpetas que nunca son "el codigo" del proyecto aunque tengan archivos del lenguaje
NOT_SOURCE_DIRS = {
    "node_modules", "dist", "build", "out", "coverage", "vendor", "docs", "scripts",
    "results", *TEST_DIR_CANDIDATES,
}
CODE_SUFFIXES = {
    "javascript": (".js", ".mjs", ".cjs", ".jsx"),
    "typescript": (".ts", ".tsx", ".mts", ".cts", ".js", ".mjs"),
}


def _code_dirs(root: Path, suffixes: tuple[str, ...]) -> list[str]:
    """Carpetas de primer nivel con codigo del lenguaje (mira hasta dos niveles)."""
    found = []
    for d in sorted(root.iterdir()):
        if not d.is_dir() or d.name.startswith(".") or d.name in NOT_SOURCE_DIRS:
            continue
        files = [*d.glob("*"), *d.glob("*/*")]
        if any(f.is_file() and f.suffix in suffixes for f in files):
            found.append(d.name)
    return found


def _first(root: Path, candidates) -> str | None:
    return next((c for c in candidates if (root / c).exists()), None)


def _python(root: Path) -> dict:
    data = {}
    pyproject = root / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError:
            data = {}
    source = []
    if (root / "src").is_dir():
        source = ["src"]
    else:
        source = sorted(
            p.name for p in root.iterdir()
            if p.is_dir() and (p / "__init__.py").is_file()
            and p.name not in {"tests", "test", "scripts"} and not p.name.startswith(".")
        )
    runner = ["uv", "run"] if (root / "uv.lock").is_file() else ["{python}", "-m"]
    commands = [{"name": "tests", "cmd": [*runner, "pytest", "-q"], "kind": "pytest"}]
    tool = data.get("tool", {}) if isinstance(data, dict) else {}
    if "ruff" in tool or (root / "ruff.toml").is_file():
        commands.append({"name": "lint", "cmd": [*runner, "ruff", "check", "."], "kind": "ruff"})
    return {
        "name": (data.get("project") or {}).get("name", "") if isinstance(data, dict) else "",
        "language": "python",
        "source": source or ["src"],
        "commands": commands,
    }


def _node(root: Path) -> dict:
    try:
        pkg = json.loads((root / "package.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        pkg = {}
    scripts = pkg.get("scripts", {}) if isinstance(pkg, dict) else {}
    deps = {**pkg.get("dependencies", {}), **pkg.get("devDependencies", {})} if pkg else {}
    language = "typescript" if (root / "tsconfig.json").is_file() or "typescript" in deps \
        else "javascript"
    commands = []
    if "test" in scripts:
        kind = "jest" if "jest" in deps or "jest" in str(scripts.get("test")) else "exit_code"
        commands.append({"name": "tests", "cmd": ["npm", "test"], "kind": kind})
    if "lint" in scripts:
        commands.append({"name": "lint", "cmd": ["npm", "run", "lint"], "kind": "lint"})
    if "build" in scripts:
        commands.append({"name": "build", "cmd": ["npm", "run", "build"], "kind": "exit_code"})
    if (root / "src").is_dir():
        source = ["src"]
    elif (root / "app").is_dir():
        source = ["app"]
    else:
        # p. ej. un proyecto vanilla con js/ y css/: antes se proponia "src", que no existia
        source = _code_dirs(root, CODE_SUFFIXES[language]) or ["src"]
    return {
        "name": pkg.get("name", "") if isinstance(pkg, dict) else "",
        "language": language,
        "source": source,
        "commands": commands,
    }


# ---------------------------------------------------------------- ejecutar la app
WEB_HINT = re.compile(r"\b(vite|next|nuxt|astro|webpack|react-scripts|serve|http-server)\b")
SKIP_SCAN = {*NOT_SOURCE_DIRS, ".venv", "venv", "env", "__pycache__", "site-packages"}


def _node_candidates(root: Path, folder: Path) -> list[dict]:
    try:
        pkg = json.loads((folder / "package.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    scripts = pkg.get("scripts", {}) if isinstance(pkg, dict) else {}
    cwd = "" if folder == root else folder.relative_to(root).as_posix()
    where = f" ({cwd}/)" if cwd else ""
    out = []
    for name, cmd in (("dev", ["npm", "run", "dev"]), ("start", ["npm", "start"]),
                      ("serve", ["npm", "run", "serve"]), ("preview", ["npm", "run", "preview"])):
        if name in scripts:
            kind = "web" if WEB_HINT.search(str(scripts[name])) else "app"
            out.append({"label": f"npm {name}{where}", "command": cmd, "cwd": cwd, "kind": kind,
                        "detail": str(scripts[name])})
    return out


def _py_files(root: Path) -> list[Path]:
    """.py del proyecto hasta dos niveles (sin venvs, tests ni dependencias)."""
    found = []
    for path in [*root.glob("*.py"), *root.glob("*/*.py"), *root.glob("*/*/*.py")]:
        rel = path.relative_to(root).parts
        if any(part.startswith(".") or part in SKIP_SCAN for part in rel[:-1]):
            continue
        found.append(path)
    return sorted(found)[:400]


def _module(root: Path, path: Path) -> str:
    rel = path.relative_to(root)
    parts = list(rel.with_suffix("").parts)
    if parts and parts[0] == "src":
        parts = parts[1:]
    return ".".join(parts)


def _python_candidates(root: Path) -> list[dict]:
    runner = ["uv", "run"] if (root / "uv.lock").is_file() else ["{python}", "-m"]
    py = ["uv", "run", "python"] if runner[0] == "uv" else ["{python}"]
    out: list[dict] = []
    try:
        data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        data = {}
    scripts = ((data.get("project") or {}).get("scripts") or {}) if isinstance(data, dict) else {}
    for name in scripts:
        cmd = ["uv", "run", name] if runner[0] == "uv" else [name]
        out.append({"label": f"script {name}", "command": cmd, "cwd": "", "kind": "app",
                    "detail": str(scripts[name])})
    if (root / "manage.py").is_file():
        out.append({"label": "Django runserver", "command": [*py, "manage.py", "runserver"],
                    "cwd": "", "kind": "web", "detail": "manage.py"})
    for path in _py_files(root):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        mod = _module(root, path)
        m = re.search(r"^(\w+)\s*=\s*FastAPI\(", text, re.M)
        if m:
            out.append({"label": f"FastAPI {mod}", "kind": "web", "cwd": "", "detail": path.name,
                        "command": [*runner, "uvicorn", f"{mod}:{m.group(1)}", "--reload"]})
            continue
        m = re.search(r"^(\w+)\s*=\s*Flask\(", text, re.M)
        if m:
            out.append({"label": f"Flask {mod}", "kind": "web", "cwd": "", "detail": path.name,
                        "command": [*runner, "flask", "--app", f"{mod}:{m.group(1)}", "run"]})
    for init in sorted(root.glob("*/__main__.py")) + sorted(root.glob("src/*/__main__.py")):
        pkg = init.parent.name
        if pkg in SKIP_SCAN or pkg.startswith("."):
            continue
        out.append({"label": f"python -m {pkg}", "command": [*py, "-m", pkg], "cwd": "",
                    "kind": "app", "detail": "__main__.py"})
    for name in ("main.py", "app.py", "manage.py", "run.py", "cli.py"):
        if name != "manage.py" and (root / name).is_file():
            out.append({"label": f"python {name}", "command": [*py, name], "cwd": "",
                        "kind": "app", "detail": name})
    return out


def run_candidates(root: Path) -> list[dict]:
    """Comandos plausibles para ejecutar la app, el mas probable primero. Solo sugiere."""
    root = Path(root).resolve()
    out: list[dict] = []
    if (root / "package.json").is_file():
        out += _node_candidates(root, root)
    python = (root / "pyproject.toml").is_file() or (root / "requirements.txt").is_file()
    if python or list(root.glob("*.py")):
        out += _python_candidates(root)
    # frontends en subcarpeta (p. ej. ui/ o web/ junto a un backend)
    for sub in sorted(root.iterdir()):
        hidden = sub.name.startswith(".") or sub.name in SKIP_SCAN
        if sub.is_dir() and not hidden and (sub / "package.json").is_file():
            out += _node_candidates(root, sub)
    # un servidor web primero (es lo que mas se quiere "ver"); sin duplicados
    seen, unique = set(), []
    for c in sorted(out, key=lambda c: c["kind"] != "web"):
        key = (tuple(c["command"]), c["cwd"])
        if key not in seen:
            seen.add(key)
            unique.append(c)
    return unique


def current_branch(root: Path) -> str | None:
    """Rama actual del repo (None en detached HEAD, sin git o si git falla)."""
    try:
        out = subprocess.run(
            ["git", "branch", "--show-current"], cwd=root, capture_output=True, text=True,
            timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    branch = out.stdout.strip()
    return branch if out.returncode == 0 and branch else None


def detect(root: Path) -> dict:
    """{"config": ProjectConfig sugerida (dict), "notes": [...]} para revisar en el asistente."""
    root = Path(root).resolve()
    if not root.is_dir():
        raise FileNotFoundError(str(root))
    notes: list[str] = []
    if (root / "pyproject.toml").is_file() or (root / "requirements.txt").is_file():
        found = _python(root)
        notes.append("Proyecto Python detectado (pyproject/requirements).")
    elif (root / "package.json").is_file():
        found = _node(root)
        notes.append(f"Proyecto {found['language']} detectado (package.json).")
    else:
        found = {"name": "", "language": "other", "source": ["src"], "commands": []}
        notes.append("No se detecto el lenguaje: revisa areas y comandos.")
    if not found["commands"]:
        notes.append("Sin comandos de verificacion: la verificacion fallara hasta configurarlos.")
    base_branch = "main"
    if not (root / ".git").exists():
        notes.append("La carpeta no es un repo git: sin git no hay rama ni worktree por run.")
    elif branch := current_branch(root):
        base_branch = branch
        if branch != "main":
            notes.append(f"Rama base: {branch} (la rama actual); cambiala en Git si no es esa.")
    missing = [s for s in found["source"] if not (root / s).exists()]
    if missing:
        notes.append(
            "No se encontro la carpeta de codigo " + ", ".join(missing)
            + ": indica en Rutas y codigo donde esta el codigo; sin eso los agentes no pueden"
            " leerlo ni cambiarlo."
        )
    tests = _first(root, TEST_DIR_CANDIDATES) or "tests"
    docs = {key: _first(root, cands) for key, cands in DOC_CANDIDATES.items()}
    if not docs["requirements"]:
        notes.append("Sin documento de requisitos: el contexto de los agentes sera solo el CR.")
    runs = run_candidates(root)
    if runs:
        notes.append(f"Comando para ejecutar la app: {' '.join(runs[0]['command'])} "
                     "(cambialo en Ejecutar si no es ese).")
    config = ProjectConfig.model_validate(
        {
            "name": found["name"] or root.name,
            "run": {"command": runs[0]["command"], "cwd": runs[0]["cwd"]} if runs else {},
            "code": {"source": found["source"], "tests": tests, "language": found["language"]},
            "docs": docs,
            "verify": {"commands": found["commands"]},
            "git": {"base_branch": base_branch},
        }
    )
    return {"config": config.model_dump(), "notes": notes,
            "has_config": (root / ".factory" / "config.toml").is_file()}
