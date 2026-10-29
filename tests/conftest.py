from collections.abc import Callable
from pathlib import Path

import pytest

from quorum import config, gates
from quorum.demo import HERE, sample_repo
from quorum.llm import Scripted
from quorum.pipeline import Log, Orchestrator
from quorum.workspace import Workspace


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return sample_repo(tmp_path)


@pytest.fixture
def settings() -> config.Settings:
    return config.load(HERE / "quorum.toml")


Build = Callable[..., tuple[Orchestrator, dict[str, Scripted]]]


@pytest.fixture
def orchestrator(repo: Path, settings: config.Settings) -> Build:
    """An orchestrator on the sample repository, with scripted models and gate."""
    made: list[Workspace] = []

    def build(alpha: list[str], beta: list[str], decisions=(), **changes):
        models = {"alpha": Scripted("alpha", list(alpha)), "beta": Scripted("beta", list(beta))}
        tuned = config.Settings(**{**settings.__dict__, **changes})
        ws = Workspace.create(repo, f"quorum/test-{len(made)}", "main")
        made.append(ws)
        gate = gates.Scripted(list(decisions))
        return Orchestrator(tuned, models, ws, gate, Log(None)), models

    yield build
    for ws in made:
        ws.remove(keep_branch=False)
