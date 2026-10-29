"""quorum.toml → Settings. See quorum.example.toml for every key."""

import os
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

from quorum.budget import Price
from quorum.llm import Model, OpenAICompatible


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class ModelSpec:
    name: str
    id: str
    base_url: str
    api_key_env: str
    price: Price


@dataclass(frozen=True)
class Loop:
    author: str
    reviewers: tuple[str, ...]
    max_rounds: int
    turns: int  # model calls per draft or review: each may search the code before answering


@dataclass(frozen=True)
class Settings:
    models: dict[str, ModelSpec]
    total_usd: float
    plan_usd: float
    plan: Loop
    implementer: str
    max_attempts: int
    implement_turns: int
    review: Loop  # its author is the implementer, who makes the fixes
    max_files: int
    module_depth: int
    test_dirs: tuple[str, ...]
    max_output_tokens: int
    test_command: tuple[str, ...]
    flaky: frozenset[str]
    max_reruns: int
    base_branch: str


def resolve_command(command: list[str]) -> tuple[str, ...]:
    """ "python" means this interpreter, so the tests run in the environment quorum runs in."""
    if command and command[0] in ("python", "python3"):
        return (sys.executable, *command[1:])
    return tuple(command)


def loop(raw: dict, author: str, models: dict[str, ModelSpec], where: str, turns: int) -> Loop:
    reviewers = tuple(raw["reviewers"])
    for name in (author, *reviewers):
        if name not in models:
            raise ConfigError(f"[{where}] names model {name!r}, which is not under [models]")
    if not reviewers or set(reviewers) == {author}:
        raise ConfigError(f"[{where}] needs a reviewer that is a different model from the author")
    return Loop(author, reviewers, int(raw.get("max_rounds", 3)), int(raw.get("turns", turns)))


def load(path: Path) -> Settings:
    try:
        raw = tomllib.loads(path.read_text())
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ConfigError(f"{path}: {e}") from e
    try:
        models = {
            name: ModelSpec(
                name,
                str(m.get("id", "")),
                str(m.get("base_url", "")),
                str(m.get("api_key_env", "")),
                Price(float(m["input_per_mtok"]), float(m["output_per_mtok"])),
            )
            for name, m in raw["models"].items()
        }
        for spec in models.values():
            if spec.price.input_per_mtok <= 0 or spec.price.output_per_mtok <= 0:
                raise ConfigError(
                    f"[models.{spec.name}] needs real prices; the budget depends on them"
                )
        budget, plan, implement, review = (
            raw["budget"],
            raw["plan"],
            raw["implement"],
            raw["review"],
        )
        scope, ci = raw.get("scope", {}), raw["ci"]
        settings = Settings(
            models=models,
            total_usd=float(budget["total_usd"]),
            plan_usd=float(budget["plan_usd"]),
            plan=loop(plan, plan["author"], models, "plan", turns=6),
            implementer=implement["author"],
            max_attempts=int(implement.get("max_attempts", 3)),
            implement_turns=int(implement.get("turns", 6)),
            review=loop(review, implement["author"], models, "review", turns=10),
            max_files=int(scope.get("max_files", 4)),
            module_depth=int(scope.get("module_depth", 2)),
            test_dirs=tuple(scope.get("test_dirs", ["tests"])),
            max_output_tokens=int(raw.get("max_output_tokens", 8_000)),
            test_command=resolve_command(ci["command"]),
            flaky=frozenset(ci.get("flaky", [])),
            max_reruns=int(ci.get("max_reruns", 2)),
            base_branch=str(raw.get("base_branch", "main")),
        )
    except KeyError as e:
        raise ConfigError(f"{path}: missing {e}") from e
    if settings.plan_usd > settings.total_usd:
        raise ConfigError("[budget] plan_usd can't be more than total_usd")
    return settings


def connect(settings: Settings) -> dict[str, Model]:
    """Real clients for every configured model."""
    clients: dict[str, Model] = {}
    for spec in settings.models.values():
        if not spec.id or not spec.base_url:
            raise ConfigError(f"[models.{spec.name}] needs an id and a base_url")
        key = os.environ.get(spec.api_key_env, "")
        if not key:
            raise ConfigError(f"[models.{spec.name}]: set {spec.api_key_env} in the environment")
        clients[spec.name] = OpenAICompatible(spec.name, spec.id, spec.base_url, key)
    return clients
