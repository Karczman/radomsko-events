"""Spójność stosu: zależności, blokady i wersja Pythona muszą się zgadzać we wszystkich miejscach."""

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).parent.parent


def _pins(name: str) -> dict[str, str]:
    text = (ROOT / name).read_text("utf-8")
    return {m.group(1).lower(): m.group(2) for m in re.finditer(r"^([A-Za-z0-9_.-]+)==([^\s\\]+)", text, re.M)}


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _project() -> dict:
    return tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["project"]


def test_every_declared_dependency_is_locked():
    declared = {_norm(re.split(r"[<>=!~\[ ]", d)[0]) for d in _project()["dependencies"]}
    dev = {_norm(re.split(r"[<>=!~\[ ]", d)[0]) for d in _project()["optional-dependencies"]["dev"]}
    runtime, dev_pins = {_norm(k) for k in _pins("requirements.txt")}, {_norm(k) for k in _pins("requirements-dev.txt")}
    assert declared <= runtime, f"brak w requirements.txt: {declared - runtime} (uruchom scripts/update-locks.sh)"
    assert declared | dev <= dev_pins, f"brak w requirements-dev.txt: {(declared | dev) - dev_pins}"


def test_dev_lock_uses_exactly_the_runtime_versions():
    runtime, dev = _pins("requirements.txt"), _pins("requirements-dev.txt")
    diverged = {k: (v, dev[k]) for k, v in runtime.items() if k in dev and dev[k] != v}
    assert not diverged, f"CI testowałoby inne wersje niż produkcja: {diverged}"


def test_every_locked_package_has_hashes():
    for name in ("requirements.txt", "requirements-dev.txt", "requirements-audit.txt"):
        blocks = re.split(r"\n(?=[A-Za-z0-9_.-]+==)", (ROOT / name).read_text("utf-8"))
        for block in blocks[1:]:
            assert "--hash=sha256:" in block, f"{name}: pakiet bez sumy kontrolnej: {block.splitlines()[0]}"


def test_python_version_is_consistent_everywhere():
    assert _project()["requires-python"] == ">=3.12"
    assert tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["tool"]["ruff"]["target-version"] == "py312"
    for wf in (ROOT / ".github/workflows").glob("*.yml"):
        for version in re.findall(r'python-version:\s*"([^"]+)"', wf.read_text("utf-8")):
            assert version == "3.12", f"{wf.name}: Python {version}"
    for lock in ("requirements.txt", "requirements-dev.txt"):
        assert "--python-version 3.12" in (ROOT / lock).read_text("utf-8")[:400]


def test_ci_scans_locked_dependencies_for_known_vulnerabilities():
    """Regresja (audyt 2026-12-07): certifi z podatnością czekał miesiąc na scalenie poprawki."""
    ci = (ROOT / ".github/workflows/ci.yml").read_text("utf-8")
    assert "pip-audit --strict" in ci and "requirements-audit.txt" in ci
    assert "-r requirements.txt" in ci.split("pip-audit --strict", 1)[1].splitlines()[0]
    assert "pip-audit" in (ROOT / "scripts/requirements-audit.in").read_text("utf-8")


def test_workflows_verify_dependency_consistency():
    for name in ("ci.yml", "daily.yml", "smoke.yml"):
        assert "pip check" in (ROOT / ".github/workflows" / name).read_text("utf-8"), name


def test_daily_schedule_avoids_top_of_hour_and_is_gated():
    """GitHub opóźnia/pomija `schedule` o pełnych godzinach; zapasowe przebiegi przepuszcza tylko `gate`."""
    import yaml

    wf = yaml.safe_load((ROOT / ".github/workflows/daily.yml").read_text("utf-8"))
    crons = [c["cron"] for c in wf[True]["schedule"]]
    assert len(crons) >= 2 and all(c.split()[0] not in ("0", "*") for c in crons), crons
    jobs = wf["jobs"]
    assert jobs["build"]["needs"] == "gate" and "needs.gate.outputs.run == 'true'" in jobs["build"]["if"]
    assert "needs.gate.result != 'success'" in jobs["build"]["if"]  # fail-open
    assert jobs["deploy"]["needs"] == "build" and jobs["notify"]["needs"] == ["gate", "deploy"]
    assert "needs.deploy.result == 'success'" in jobs["notify"]["if"]
    assert jobs["notify"]["steps"][-1]["env"]["DIGEST_TODAY"] == "${{ needs.gate.outputs.day }}"
    assert jobs["gate"]["permissions"] == {"actions": "read"}


def test_build_job_does_not_keep_write_token_while_parsing_untrusted_pages():
    """Audyt N2: token z prawem zapisu był w .git/config podczas parsowania obcych danych."""
    import yaml

    wf = yaml.safe_load((ROOT / ".github/workflows/daily.yml").read_text("utf-8"))
    steps = wf["jobs"]["build"]["steps"]
    checkout = next(s for s in steps if "actions/checkout" in s.get("uses", ""))
    assert checkout["with"]["persist-credentials"] is False
    token_steps = [s.get("name") for s in steps if "github.token" in str(s.get("env", {}))]
    assert token_steps == ["Commit danych, jeśli się zmieniły"]
    build_step = next(s for s in steps if s.get("run") == "python -m core.build")
    assert "env" not in build_step


def test_dependabot_automerge_is_safe_and_limited():
    """Scalanie tylko po zielonym CI, tylko PR Dependabota, dokładnie przetestowany commit, bez kodu z PR."""
    import yaml

    text = (ROOT / ".github/workflows/dependabot-automerge.yml").read_text("utf-8")
    wf = yaml.safe_load(text)
    assert wf[True] == {"workflow_run": {"workflows": ["ci"], "types": ["completed"]}}
    assert wf["permissions"] == {}
    job = wf["jobs"]["merge"]
    for cond in ("conclusion == 'success'", "event == 'pull_request'", "actor.login == 'dependabot[bot]'"):
        assert cond in job["if"]
    assert "--match-head-commit" in text and "actions/checkout" not in text
    # Duże wersje: pomijane przy scalaniu, ale NIE przez `ignore` (blokowałby też poprawki bezpieczeństwa).
    assert "update-type: version-update:semver-major" in text
    deps = yaml.safe_load((ROOT / ".github/dependabot.yml").read_text("utf-8"))
    for update in deps["updates"]:
        assert "ignore" not in update
