# quorum

**Issue in, pull request out, on a fixed budget. Two cheaper models review each other's work
until neither has a blocking objection, and a human decides at the start and at the end.**

[![ci](https://github.com/apkoch/quorum/actions/workflows/ci.yml/badge.svg)](https://github.com/apkoch/quorum/actions/workflows/ci.yml)

---

## The question

Frontier models are good at turning an issue into a mergeable change, but they're the expensive
way to do it. Non-frontier models with per-token pricing cost a fraction as much. I wanted to know
whether **extra review phases, and review across different models, could make up for weaker
models and less context**, and still produce a pull request worth merging.

quorum is the harness I built to find out. The models I ran it on were **GLM-5.2 and Qwen3.7-Max
on Together.ai**, picked for price-to-performance. Any OpenAI-compatible endpoint works.

## How a run goes

```mermaid
flowchart LR
    B[Backlog] -. triage .-> I[Issue] --> P
    subgraph P [Plan · own, smaller cap]
      direction TB
      D[Model A drafts] --> C{Free checks}
      C -- P1 --> D
      C -- pass --> R[Model B reviews]
      R -- P1 --> D
    end
    P --> H1{{Human: approve / revise / reject}}
    H1 --> M
    subgraph M [Implement]
      direction TB
      W[Write the change] --> T{Module tests}
      T -- fail --> W
    end
    M --> CR
    subgraph CR [Code review]
      direction TB
      V[Models review the diff] -- P1 --> F[Fix, then module tests]
      F --> V
      V -- no P1 --> S{Full suite}
      S -- fail --> F
    end
    CR --> PR[Pull request] --> H2{{Human merges, or doesn't}}
```

0. **Triage** (optional). A model scopes the open issues, and quorum picks the smallest one that
   stays inside a single module and that past runs suggest will fit the budget. Or name an issue
   yourself and skip this.
1. **Plan.** One model drafts a plan; a *different* model reviews it. They go back and forth
   until a round passes with no **P1** finding, capped at a few rounds. Findings use the
   P1/P2/P3 convention: P1 blocks, P2 should be fixed, P3 is a nit.
2. **Human plan gate.** A person sees the plan and every finding still open, and approves it,
   sends it back with notes, or rejects it. Models agreeing isn't the last word.
3. **Implement.** The implementer writes the change and its module's tests run. Failures go back
   to the model until they pass. **Nothing reaches code review before that.**
4. **Code review.** The models review the diff until a round has no P1, and then the full suite
   runs. A failure there counts as a P1. Every fix goes back through the module's tests first.
   **No pull request is opened on a red suite.**
5. **Pull request.** The description lists the plan, how many rounds each loop took, which
   findings are still open, and each phase's cost, searches and missed lookups. quorum never
   merges.

In every phase the models find the code themselves, with read-only tools (`list_files`,
`read_file`, `search`), within a cap on turns.

Try it without an API key. The model replies are scripted, but the git operations and test runs
are real:

```bash
uv sync && uv run quorum demo
```

```text
plan      alpha           → read_file(src/slugkit/slugify.py)  MISSED
plan      alpha           → read_file(slugkit/slugify.py)
plan      alpha      559 in    133 out  $0.0006
plan      round 1: 1 finding
            [P1] the plan modifies tests/test_slug.py, which does not exist (from check)
plan      alpha           → list_files(tests)
plan      alpha      595 in    134 out  $0.0007
plan      beta            → read_file(slugkit/slugify.py)
plan      round 2: 1 finding
            [P3] Say what an all-punctuation title becomes (from beta)
gate      approve
implement alpha           → read_file(slugkit/slugify.py)
implement alpha           → read_file(tests/test_slugify.py)
implement module tests (tests/test_slugify.py) passed
review    beta            → search(slugify\()
review    round 1: 1 finding
            [P1] Leading hyphens survive (from beta)
review    alpha           → read_file(slugkit/slugify.py)
review    alpha           → read_file(tests/test_slugify.py)
review    module tests (tests/test_slugify.py) passed
review    full suite passed (known-flaky reruns: tests/test_lookup.py::test_remote_lookup)
review    round 2: 1 finding
            [P3] Say what an all-punctuation title becomes (from beta)
```

(Shortened. The demo's models are called alpha and beta, and their prices are made up.)

## Design decisions

### Cost is a hard bound, and planning has its own, smaller one

A run has a total cap ($5 in my runs), and the plan phase has a lower cap of its own. A run that
fails usually fails at the plan, so the smaller cap means **a run that goes nowhere costs a
fraction of the budget** instead of all of it.

The cap is enforced *before* each call, not after. The call's worst case (a deliberately high
estimate of the input, plus the whole output allowance) has to fit in what's left, or the run
stops. A run can't overspend on one last expensive call.
([`budget.py`](src/quorum/budget.py))

### Triage picks work the approach can finish

Small changes inside one module went through; bigger ones didn't. So the cheapest place to stop
a run that won't work out is before it starts. In triage, a model reads the open issues, finds
the code each one is about, and says which files it would touch. Those files go through the same
free checks as a plan, so an issue that crosses modules is passed over, and so is one too big for
the models. Size is measured in context, not files: a change can touch several files, as long as
together they fit in a set share (half, by default) of the window of *every* model that will
work on it. The smallest window sets the limit. The implementer writes whole files back, so the
change also has to fit in one reply (`max_output_tokens`).

Then the budget. Every run logs its cost, the size of its change and how it ended, and an issue
is compared with past runs of about the same size (within a factor of two, in tokens). If their
median cost is more than what's left of the cap, the issue is skipped. A run that hit its total
cap counts as *over budget* rather than as what it had spent, because its real cost is unknown and
higher; averaging it in at the cap would make big issues look affordable. With fewer than three
similar runs there is no estimate, and the hard cap is the only guard.
([`triage.py`](src/quorum/triage.py))

### Agreement across models means "no P1"

"Agreement" needed a definition a program could check, so it's a round in which no reviewer
raises a P1. P2s and P3s don't block; they go into the pull request for the human to weigh.
The last round is never followed by a revision, because nothing would review it.
([`review.py`](src/quorum/review.py))

### Free checks before paid review

Some plan problems need no model to spot: a plan that modifies a file that doesn't exist,
changes more code than a model's context can hold, or crosses a module boundary. These checks
cost no tokens and run before any reviewer is called, so a bad plan goes straight back to its
author. ([`plan.py`](src/quorum/plan.py))

### Guidelines help, but the checks decide

Each model can have its own `guidelines`, for mistakes it keeps making: files that don't exist,
incomplete paths, changes that cross modules. They're added to its prompts in every phase. In the
original this helped somewhat, but it was far less reliable than checking. So guidelines can
save a wasted round, and the free checks still decide.

### The models search for the code themselves, on a turn budget

The hardest problem was getting the right files in front of the models without blowing the
context budget. There were two options: pass the full files in during planning and hand them on
to every later phase, or let each phase find files on the machine itself. I went with search.

Each phase gets three read-only tools, confined to the run's worktree: list a directory, read a
file, search the code. The models decide what to look at, so the reviewers can follow a change
out to its callers instead of seeing only the files the plan named. That matters most in the
review loops, which get more turns (10 against 6) because they have to look further.

The cost of search is the turns it wastes. The models often **asked for files that didn't
exist, or searched the wrong directories**, spending turns and budget. In this rewrite every lookup is
logged, a miss is counted per phase and reported in the pull request, and a miss answers with
the nearest real paths rather than a bare "not found". The plan phase also limits what a run can
take on: a plan whose files don't fit in the models' context, or that crosses modules, is refused.
([`tools.py`](src/quorum/tools.py))

### No edits to a file the model hasn't fully read

A tool result has a size limit, so a long file is read in numbered sections. The implementer
replies with whole files, which makes a partial read dangerous: whatever it didn't see, it would
delete. So quorum tracks which sections each conversation has read, and refuses an edit to an
existing file until it has read them all. ([`tools.py`](src/quorum/tools.py))

### Module tests before review, the full suite before a human

The full suite is slow, and most mistakes in a contained change show up in its own module's
tests. So those gate code review, and the full suite runs once the models agree. If it fails,
that's a P1 like any other: the fix is reviewed too, instead of slipping in after the review,
and from then on the tests that failed run with the module's. If the rounds run out with the
suite still red, the run stops without a pull request. A module with no tests listed under
`[ci.module_tests]` runs the full suite both times, so a gap in the configuration never means
fewer tests. ([`pipeline.py`](src/quorum/pipeline.py))

### Flaky tests are rerun alone, and only the known ones

The suite I worked against had a few flaky tests, and rerunning the whole suite on every flake
wasted time. So a failure is rerun only when **every** failing test is on a known-flaky list,
and then only those tests, a capped number of times each. Any other failure is real, a
collection error is real, and a flaky test that keeps failing is real.
([`ci.py`](src/quorum/ci.py))

### Two human gates

A person approves the plan before any code is written, and a person merges the pull request.
The models run the loop in between, but they don't get the last word at either end.

## What I found

- **Small, contained changes can go all the way through.** The orchestrator can plan, write
  and review a small change on its own.
- **Review is where the cheaper approach breaks down.** A thorough review needs much more
  context than writing the change did: callers, neighbouring modules, how the change ripples
  outward. The models had to search their way to that context, and wasted searches cost them
  turns and budget.
- **A frontier model with full codebase access was the better final reviewer.** It needed far
  fewer revisions, and the time from issue to pull request was much shorter.
- **For the issues I was working on, frontier models won.** Many were too large or complex for
  this approach. The conclusion was to run the pipeline (plan review, human gates, the test
  gate, code review) on frontier models instead of continuing with the orchestrator.

So the structure carried over, and the cheaper models didn't. The plan gate, the test gate, the
P1 definition of agreement and per-phase budgets are worth having whichever models run inside
them.

## Use it on a repository

```bash
uv tool install "quorum @ git+https://github.com/apkoch/quorum"
cp quorum.example.toml /path/to/repo/quorum.toml   # set model ids, prices and context sizes
export TOGETHER_API_KEY=...
quorum run --repo /path/to/repo --issue 42           # reads the issue with gh
quorum triage --repo /path/to/repo                   # ranks the open issues, runs none
quorum run --repo /path/to/repo --next               # triages, then runs the best one
quorum run --repo /path/to/repo --issue-file bug.md --dry-run
```

Each run works on its own branch in its own git worktree, so your checkout isn't touched. Every
model call, tool call, review round and test run is logged as JSON lines in `.quorum/runs/`.
quorum won't start without per-token prices and a context size for every model, because the
budget and the limit on a change's size depend on them. The test gate expects a pytest command,
since it reads failures from JUnit XML.

Triage learns from the logs in `.quorum/runs/`, so its estimates are local to your checkout. It
passes over issues that already had a run there (dry runs aside); `--issue` runs one again.
`--label` narrows the backlog, and `--next --yes` requires it: with nobody approving the plan,
only issues someone has labelled should be able to put code on your machine.

```bash
just check   # lint, tests, and the demo
```

## About this repository

I first built this orchestrator in a previous role. This repository is a clean-room rewrite from
my own design notes, and it shares no code, prompts, configuration or data with the original.
The sample library, the scripted demo and its prices are new.

## License

MIT
