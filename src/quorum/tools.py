"""The models find code themselves, with three read-only tools: list a directory, read a file,
search the code. Every call is confined to the run's worktree.

Searching is where cheaper models waste turns: they ask for files that don't exist, or look in
the wrong directory. Each turn costs tokens, and turns are capped per phase, so a miss here is
counted, and it answers with the nearest real paths instead of a bare "not found".

A long file is read in sections. The toolbox keeps track of which ones a conversation has seen,
because the implementer replaces whole files: what it never read, it would silently delete.
"""

import difflib
import subprocess
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from quorum.llm import ToolCall

MAX_OUTPUT = 6_000  # characters a tool result may hand back
SECTION = MAX_OUTPUT - 500  # of a file; the rest is room for the line that says which section


def spec(name: str, description: str, **params: str) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": {p: {"type": "string", "description": d} for p, d in params.items()},
                "required": [next(iter(params))],
            },
        },
    }


SPECS = [
    spec("list_files", "List the files under a directory.", path="Directory; '.' for the root."),
    spec(
        "read_file",
        "Read a file. A long one comes in numbered sections; the first line says how many.",
        path="File path from the repository root.",
        section="Which section of a long file to read; default 1.",
    ),
    spec(
        "search",
        "Search the code with a regular expression; returns path:line:text.",
        pattern="An extended regular expression.",
        path="Directory to search in; default the whole repository.",
    ),
]


def sections(text: str) -> list[str]:
    """The text in pieces that fit in a tool result, split between lines where possible."""
    pieces = [""]
    for line in text.splitlines(keepends=True):
        for i in range(0, len(line), SECTION):
            part = line[i : i + SECTION]
            if len(pieces[-1]) + len(part) > SECTION:
                pieces.append("")
            pieces[-1] += part
    return pieces


@dataclass
class Toolbox:
    root: Path
    calls: int = 0
    misses: int = 0  # files or directories asked for that don't exist
    missed: list[str] = field(default_factory=list)
    seen: dict[str, set[int]] = field(default_factory=dict)  # file → sections read

    def new_conversation(self) -> None:
        """A model knows only what it read in this conversation."""
        self.seen.clear()

    def fully_read(self, path: str) -> bool:
        count = len(sections((self.root / path).read_text(errors="replace")))
        return self.seen.get(path, set()) >= set(range(1, count + 1))

    def files(self) -> list[str]:
        listed = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
            cwd=self.root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        return sorted(set(listed.split()))

    def run(self, call: ToolCall) -> tuple[str, bool]:
        """The tool's output, and whether the call missed."""
        self.calls += 1
        path = str(call.arguments.get("path") or ".").strip().removeprefix("./") or "."
        if path.startswith("/") or ".." in PurePosixPath(path).parts:
            return self.miss(path, f"{path} is outside the repository.")
        if call.name == "list_files":
            out = self.list_files(path)
        elif call.name == "read_file":
            out = self.read_file(str(PurePosixPath(path)), call.arguments.get("section") or 1)
        elif call.name == "search":
            out = self.search(str(call.arguments.get("pattern", "")), path)
        else:
            return f"Unknown tool {call.name!r}. Use list_files, read_file or search.", False
        if isinstance(out, tuple):
            return out
        return (out[:MAX_OUTPUT] + "\n(truncated)" if len(out) > MAX_OUTPUT else out), False

    def miss(self, path: str, message: str) -> tuple[str, bool]:
        self.misses += 1
        self.missed.append(path)
        return message, True

    def nearest(self, path: str, candidates: list[str]) -> str:
        name = PurePosixPath(path).name
        same_name = [c for c in candidates if PurePosixPath(c).name == name]
        found = same_name[:3] or difflib.get_close_matches(path, candidates, n=3, cutoff=0.6)
        return f" Closest: {', '.join(found)}." if found else ""

    def list_files(self, path: str) -> str | tuple[str, bool]:
        files = self.files()
        if path == ".":
            return "\n".join(files)
        inside = [f for f in files if PurePosixPath(f).is_relative_to(path)]
        if not inside:
            dirs = sorted({str(PurePosixPath(f).parent) for f in files} - {"."})
            return self.miss(path, f"No directory {path}.{self.nearest(path, dirs)}")
        return "\n".join(inside)

    def read_file(self, path: str, section: object = 1) -> str | tuple[str, bool]:
        target = self.root / path
        if not target.is_file():
            return self.miss(path, f"No file {path}.{self.nearest(path, self.files())}")
        pieces = sections(target.read_text(errors="replace"))
        try:
            number = int(str(section))
        except ValueError:
            number = 0
        if not 1 <= number <= len(pieces):
            return f"No section {section} in {path}: it has sections 1 to {len(pieces)}."
        self.seen.setdefault(path, set()).add(number)
        if len(pieces) == 1:
            return pieces[0]
        return f"[section {number} of {len(pieces)}]\n{pieces[number - 1]}"

    def search(self, pattern: str, path: str) -> str | tuple[str, bool]:
        if path != "." and not (self.root / path).exists():
            return self.list_files(path)  # reports the miss, with the nearest directories
        found = subprocess.run(
            ["git", "grep", "--untracked", "-n", "-I", "-E", pattern, "--", path],
            cwd=self.root,
            capture_output=True,
            text=True,
        )
        if found.returncode > 1:
            return f"Bad pattern: {found.stderr.strip()}"
        return found.stdout or "No matches."
