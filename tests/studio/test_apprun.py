"""Vista Ejecutar (correr la app del proyecto) y Completar un run desde la API.

Procesos reales pero triviales (`{python} -c ...`); proyectos y repos temporales.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from factory_app.project import Project, ProjectConfig
from factory_ui.apprun import AppRunner
from factory_ui.detect import detect, run_candidates
from tests.studio.test_api import GIT, _profile, client, project_dir  # noqa: F401  (fixtures)


def _wait(fn, timeout=15.0):
    end = time.time() + timeout
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.05)
    return False


# ---------------------------------------------------------------- deteccion
def test_candidates_for_node_subfolder_fastapi_and_scripts(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\n[project.scripts]\ndemo = "demo.cli:main"\n')
    (tmp_path / "uv.lock").write_text("")
    (tmp_path / "api").mkdir()
    (tmp_path / "api" / "main.py").write_text("from fastapi import FastAPI\nserver = FastAPI()\n")
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "package.json").write_text(json.dumps(
        {"scripts": {"dev": "vite", "build": "vite build"}}))
    (tmp_path / "node_modules" / "x").mkdir(parents=True)
    (tmp_path / "node_modules" / "x" / "package.json").write_text("{}")
    found = run_candidates(tmp_path)
    cmds = [(c["command"], c["cwd"]) for c in found]
    assert (["uv", "run", "uvicorn", "api.main:server", "--reload"], "") in cmds
    assert (["npm", "run", "dev"], "web") in cmds
    assert (["uv", "run", "demo"], "") in cmds
    assert found[0]["kind"] == "web"  # lo que se quiere "ver" va primero
    assert all("node_modules" not in c["cwd"] for c in found)
    # el asistente propone el primero como comando de ejecucion
    cfg = detect(tmp_path)["config"]["run"]
    assert cfg["command"] == found[0]["command"]


def test_no_candidates_for_an_empty_folder(tmp_path):
    assert run_candidates(tmp_path) == []
    assert detect(tmp_path)["config"]["run"]["command"] == []


def test_run_config_validates_cwd_and_url():
    cfg = ProjectConfig.model_validate({"run": {"command": "npm run dev", "cwd": "ui/"}})
    assert cfg.run.command == ["npm", "run", "dev"] and cfg.run.cwd == "ui"
    for bad in ({"cwd": "../fuera"}, {"url": "ftp://x"}):
        with pytest.raises(ValueError):
            ProjectConfig.model_validate({"run": bad})


# ---------------------------------------------------------------- procesos
def _project(tmp_path: Path, command) -> Project:
    return Project(tmp_path, ProjectConfig.model_validate({"run": {"command": command}}))


def test_runner_captures_output_urls_and_exit_code(tmp_path):
    runner = AppRunner()
    p = _project(tmp_path, ["{python}", "-c",
                            "print('hola'); print('Listo en http://127.0.0.1:5173/')"])
    st = runner.start(p, "base")
    assert st["command"].startswith("python -c")
    proc = runner.get(p, "base")
    assert _wait(lambda: proc.exit_code is not None)
    out = proc.output()
    texts = [line["text"] for line in out["lines"]]
    assert "hola" in texts and any("codigo 0" in t for t in texts)
    assert out["status"]["urls"] == ["http://127.0.0.1:5173/"]
    later = proc.output(after=out["lines"][-2]["seq"])["lines"]
    assert len(later) == 1


def test_runner_feeds_stdin_and_stop_kills_the_process(tmp_path):
    runner = AppRunner()
    script = "import sys\nfor line in sys.stdin:\n    print('eco:' + line.strip(), flush=True)\n"
    p = _project(tmp_path, ["{python}", "-c", script])
    runner.start(p, "base")
    with pytest.raises(Exception, match="ya esta corriendo"):
        runner.start(p, "base")
    runner.write(p, "base", "hola")
    proc = runner.get(p, "base")
    assert _wait(lambda: any(t["text"] == "eco:hola" for t in proc.output()["lines"]))
    st = runner.stop(p, "base")
    assert st["running"] is False and st["stopped"] is True
    runner.start(p, "base")  # reiniciar tras detener
    runner.stop_all()
    assert not runner.get(p, "base").running


def test_runner_rejects_missing_command_and_unknown_worktree(tmp_path):
    runner = AppRunner()
    with pytest.raises(Exception, match="no hay comando"):
        runner.start(_project(tmp_path, []), "base")
    with pytest.raises(Exception, match="no tiene worktree"):
        runner.start(_project(tmp_path, ["x"]), "CR-404")
    with pytest.raises(Exception, match="dentro del proyecto"):
        runner.start(_project(tmp_path, ["x"]), "base", cwd="..")


# ---------------------------------------------------------------- API
def test_app_run_api_starts_streams_and_stops(client):  # noqa: F811
    cfg = client.get("/api/config").json()["config"]
    cfg["run"] = {"command": ["{python}", "-c", "import time; print('arriba', flush=True); "
                              "time.sleep(30)"]}
    assert client.put("/api/config", json=cfg).status_code == 200
    listing = client.get("/api/app-run").json()
    assert listing["items"] == [] and listing["config"]["command"][0] == "{python}"
    st = client.post("/api/app-run/start", json={"target": "base"}).json()
    assert st["running"] is True

    def has_output():
        lines = client.get("/api/app-run/base/output").json()["lines"]
        return any(line["text"] == "arriba" for line in lines)

    assert _wait(has_output)
    assert client.post("/api/app-run/base/stop").json()["running"] is False
    assert client.get("/api/app-run/nada/output").status_code == 400
    # un comando puntual (sin guardarlo) tambien se puede correr
    st = client.post("/api/app-run/start", json={
        "target": "base", "command": "{python} -c \"print(7)\""}).json()
    assert st["command"] == 'python -c print(7)'
    assert client.get("/api/app-run/candidates").status_code == 200


@pytest.mark.skipif(GIT is None, reason="git no disponible")
def test_complete_through_the_api(client, project_dir, monkeypatch):  # noqa: F811
    for kind in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{kind}_NAME", "Humano")
        monkeypatch.setenv(f"GIT_{kind}_EMAIL", "humano@local")
    pid = _profile(client)
    roles = {"requirements": "Product Owner", "plan": "Tech Lead", "review": "Human Reviewer",
             "release": "Release Manager"}
    client.post("/api/runs", json={"change_id": "CR-001"})
    for _ in range(8):
        out = client.post("/api/runs/CR-001/advance?wait=true", json={"mode": "fake"}).json()
        if out["kind"] == "done":
            break
        client.post(f"/api/runs/CR-001/gates/{out['gate']}", json={
            "decision": "APPROVED", "reason": "ok", "profile_id": pid,
            "role": roles[out["gate"]]})
    r = client.post("/api/runs/CR-001/complete", json={"profile_id": pid,
                                                        "role": "Product Owner"})
    assert r.status_code == 400  # firma un rol del gate release
    r = client.post("/api/runs/CR-001/complete", json={"profile_id": pid,
                                                        "role": "Release Manager"})
    assert r.status_code == 200, r.text
    assert r.json()["target_branch"] == "main"
    detail = client.get("/api/runs/CR-001").json()
    assert detail["state"]["status"] == "COMPLETED" and detail["worktree"] is None
