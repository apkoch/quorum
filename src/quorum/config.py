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
    context_tokens: int
    guidelines: tuple[str, ...]  # added to this model's prompts, for mistakes it often makes


@dataclass(frozen=True)
class Loop:
    author: str
    reviewers: tuple[str, ...]
    max_rounds: int
    turns: int  # model calls per draft or review: each may search the code before answering


@dataclass(frozen=True)
class Triage:
    author: str
    turns: int
    limit: int  # open issues to consider
    min_runs: int  # similar past runs needed before their cost counts


@dataclass(frozen=True)
class Settings:
    models: dict[str, ModelSpec]
    total_usd: float
    plan_usd: float
    triage_usd: float
    triage: Triage
    plan: Loop
    implementer: str
    max_attempts: int
    implement_turns: int
    review: Loop  # its author is the implementer, who makes the fixes
    context_share: float  # of a model's window, for the files a change touches
    max_files: int | None
    module_depth: int
    test_dirs: tuple[str, ...]
    max_output_tokens: int
    test_command: tuple[str, ...]
    flaky: frozenset[str]
    max_reruns: int
    module_tests: dict[str, tuple[str, ...]]  # module → its tests, which gate code review
    base_branch: str


def room_for_change(settings: Settings) -> dict[str, int]:
    """How many tokens of files each model that works on an issue can hold. The rest of its
    window is for what it finds by searching, the conversation and its answer. The implementer
    also writes those files back whole, so they have to fit in one reply too."""
    loops = (settings.plan, settings.review)
    working = [name for loop in loops for name in (loop.author, *loop.reviewers)]
    room = {
        name: int(settings.models[name].context_tokens * settings.context_share)
        for name in dict.fromkeys(working)
    }
    room[settings.implementer] = min(room[settings.implementer], settings.max_output_tokens)
    return room


def resolve_command(command: list[str]) -> tuple[str, ...]:
    """ "python" means this interpreter, so the tests run in the environment quorum runs in."""
    if command and command[0] in ("python", "python3"):
        return (sys.executable, *command[1:])
    return tuple(command)


def strings(raw: object, where: str) -> tuple[str, ...]:
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise ConfigError(f"{where} must be a list of strings")
    return tuple(raw)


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
                int(m["context_tokens"]),
                strings(m.get("guidelines", []), f"[models.{name}] guidelines"),
            )
            for name, m in raw["models"].items()
        }
        for spec in models.values():
            if spec.price.input_per_mtok <= 0 or spec.price.output_per_mtok <= 0:
                raise ConfigError(
                    f"[models.{spec.name}] needs real prices; the budget depends on them"
                )
            if spec.context_tokens <= 0:
                raise ConfigError(
                    f"[models.{spec.name}] needs its real context_tokens; it limits a change's size"
                )
        budget, plan, implement, review = (
            raw["budget"],
            raw["plan"],
            raw["implement"],
            raw["review"],
        )
        scope, ci = raw.get("scope", {}), raw["ci"]
        triage = raw.get("triage", {})
        triage_author = triage.get("author", plan["author"])
        if triage_author not in models:
            raise ConfigError(
                f"[triage] names model {triage_author!r}, which is not under [models]"
            )
        settings = Settings(
            models=models,
            total_usd=float(budget["total_usd"]),
            plan_usd=float(budget["plan_usd"]),
            triage_usd=float(budget.get("triage_usd", 0.50)),
            triage=Triage(
                triage_author,
                int(triage.get("turns", 10)),
                int(triage.get("limit", 30)),
                int(triage.get("min_runs", 3)),
            ),
            plan=loop(plan, plan["author"], models, "plan", turns=6),
            implementer=implement["author"],
            max_attempts=int(implement.get("max_attempts", 3)),
            implement_turns=int(implement.get("turns", 6)),
            review=loop(review, implement["author"], models, "review", turns=10),
            context_share=float(scope.get("context_share", 0.5)),
            max_files=int(scope["max_files"]) if "max_files" in scope else None,
            module_depth=int(scope.get("module_depth", 2)),
            test_dirs=tuple(scope.get("test_dirs", ["tests"])),
            max_output_tokens=int(raw.get("max_output_tokens", 8_000)),
            test_command=resolve_command(ci["command"]),
            flaky=frozenset(ci.get("flaky", [])),
            max_reruns=int(ci.get("max_reruns", 2)),
            module_tests={
                module.strip("/"): strings(paths, f"[ci.module_tests] {module!r}")
                for module, paths in ci.get("module_tests", {}).items()
            },
            base_branch=str(raw.get("base_branch", "main")),
        )
    except KeyError as e:
        raise ConfigError(f"{path}: missing {e}") from e
    if not 0 < settings.context_share <= 1:
        raise ConfigError("[scope] context_share must be above 0, and at most 1")
    if settings.triage.min_runs < 1:
        raise ConfigError("[triage] min_runs must be at least 1")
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
