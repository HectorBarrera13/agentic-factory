"""Completar un run: el trabajo de factory/<CR> vuelve a la rama de origen (merge --no-ff
humano y firmado), se quita el worktree y la rama; el run queda COMPLETED.

Solo FakeExecutor y repos git temporales.
"""

from __future__ import annotations

import subprocess

import pytest

from factory_app import services
from factory_app.context import project
from factory_app.roles import FactoryError
from tests.factory.test_orchestrator import (
    CR_CLEAN,
    CoderWrites,
    _git_repo,
    drive,
    sandbox,  # noqa: F401  (fixture)
    state,
)

SIGNER = "Rita (Release Manager)"


@pytest.fixture(autouse=True)
def _git_identity(monkeypatch):
    for kind in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{kind}_NAME", "Humano")
        monkeypatch.setenv(f"GIT_{kind}_EMAIL", "humano@local")


def git(*args: str, cwd=None) -> str:
    r = subprocess.run(["git", *args], cwd=cwd or project().root, capture_output=True,
                       text=True, check=False)
    return r.stdout.strip()


def _ready(sandbox, branch: str | None = None):  # noqa: F811
    run = sandbox()
    root = run.parents[1]
    _git_repo(root)
    if branch:
        git("checkout", "-q", "-b", branch)
    p = project()
    p.cr_dir.mkdir(parents=True, exist_ok=True)
    (p.cr_dir / "CR-T-demo.md").write_text("# CR-T — Demo\n\n" + CR_CLEAN, encoding="utf-8")
    st = drive(run, CoderWrites("campusflow/service.py", "VALUE = 2\n"))
    assert st["status"] == "READY FOR HUMAN MERGE"
    return run, root, p


def test_complete_merges_into_the_source_branch_and_cleans_up(sandbox):  # noqa: F811
    run, root, p = _ready(sandbox, branch="feature/x")
    st = state(run)
    assert st["source_branch"] == "feature/x"
    record = services.complete_run(p, "CR-T", SIGNER)
    assert record["target_branch"] == "feature/x" and record["branch_deleted"]
    assert record["worktree_removed"] and not p.worktree("CR-T").exists()
    # merge --no-ff: commit con dos padres en la rama de origen, con el trabajo del Coder
    assert len(git("rev-list", "--parents", "-n", "1", "HEAD").split()) == 3
    assert git("rev-parse", "HEAD") == record["merge_commit"]
    assert "Demo" in git("log", "-1", "--format=%s")
    assert (root / "campusflow" / "service.py").read_text().strip() == "VALUE = 2"
    assert git("branch", "--list", "factory/CR-T") == ""
    assert git("rev-parse", "main") != record["merge_commit"]  # main no se toca
    st = state(run)
    assert st["status"] == "COMPLETED" and st["completion"]["completed_by"] == SIGNER
    assert (run / services.COMPLETION_FILE).is_file()
    life = services.cr_lifecycle(p, "CR-T")
    assert life["archivable"] and life["deletable"]
    # el diff del run sigue visible aunque su rama ya no exista
    from factory_ui import runs as runs_mod

    files = runs_mod.diff_files(p, "CR-T")["files"]
    assert {"status": "M", "path": "campusflow/service.py"} in files
    assert runs_mod.diff_file(p, "CR-T", "campusflow/service.py")["modified"].strip() == "VALUE = 2"


def test_source_branch_without_checkout_uses_a_temporary_worktree(sandbox):  # noqa: F811
    run, root, p = _ready(sandbox, branch="feature/y")
    git("checkout", "-q", "main")  # el humano se fue a otra rama
    record = services.complete_run(p, "CR-T", SIGNER)
    assert record["target_branch"] == "feature/y"
    assert git("rev-parse", "feature/y") == record["merge_commit"]
    assert git("rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert not (p.worktrees_dir / "_complete-CR-T").exists()
    assert (root / "campusflow" / "service.py").read_text().strip() == "VALUE = 1"


def test_dirty_source_branch_blocks_and_nothing_changes(sandbox):  # noqa: F811
    run, root, p = _ready(sandbox)
    (root / "campusflow" / "service.py").write_text("VALUE = 99\n")
    head = git("rev-parse", "HEAD")
    with pytest.raises(FactoryError, match="sin commitear") as exc:
        services.complete_run(p, "CR-T", SIGNER)
    assert exc.value.code == "merge_blocked"
    assert git("rev-parse", "HEAD") == head and state(run)["status"] == "READY FOR HUMAN MERGE"
    assert p.worktree("CR-T").exists()


def test_conflict_aborts_the_merge_and_keeps_the_run(sandbox):  # noqa: F811
    run, root, p = _ready(sandbox)
    (root / "campusflow" / "service.py").write_text("VALUE = 3\n")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "cambio humano")
    head = git("rev-parse", "HEAD")
    with pytest.raises(FactoryError, match="conflictos"):
        services.complete_run(p, "CR-T", SIGNER)
    assert git("rev-parse", "HEAD") == head
    assert git("status", "--porcelain", "--untracked-files=no") == ""  # merge abortado
    assert state(run)["status"] == "READY FOR HUMAN MERGE"
    assert git("branch", "--list", "factory/CR-T") != ""


def test_only_ready_runs_and_release_roles_can_complete(sandbox):  # noqa: F811
    run, root, p = _ready(sandbox)
    with pytest.raises(FactoryError, match="Rol no autorizado"):
        services.complete_run(p, "CR-T", "Ana (Product Owner)")
    with pytest.raises(FactoryError) as busy:
        services.complete_run(p, "CR-T", SIGNER, busy=True)
    assert busy.value.code == "busy"
    services.complete_run(p, "CR-T", SIGNER)
    with pytest.raises(FactoryError) as again:
        services.complete_run(p, "CR-T", SIGNER)
    assert again.value.code == "not_ready"


def test_run_without_new_commits_completes_without_a_merge(sandbox):  # noqa: F811
    run = sandbox()
    _git_repo(run.parents[1])
    p = project()
    from tests.factory.test_orchestrator import FakeExecutor

    assert drive(run, FakeExecutor())["status"] == "READY FOR HUMAN MERGE"
    head = git("rev-parse", "HEAD")
    record = services.complete_run(p, "CR-T", SIGNER)
    assert record["merge_commit"] == "" and git("rev-parse", "HEAD") == head
    assert record["branch_deleted"] and state(run)["status"] == "COMPLETED"
    from factory_ui import runs as runs_mod

    assert runs_mod.diff_files(p, "CR-T")["files"] == []
