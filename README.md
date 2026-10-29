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
    I[Issue] --> P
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
      W[Write the change] --> T{Tests}
      T -- fail --> W
    end
    M --> CR
    subgraph CR [Code review]
      direction TB
      V[Models review the diff] -- P1 --> F[Fix, then tests again]
      F --> V
    end
    CR --> PR[Pull request] --> H2{{Human merges, or doesn't}}
```

1. **Plan.** One model drafts a plan; a *different* model reviews it. They go back and forth
   until a round passes with no **P1** finding, capped at a few rounds. Findings use the
   P1/P2/P3 convention: P1 blocks, P2 should be fixed, P3 is a nit.
2. **Human plan gate.** A person sees the plan and every finding still open, and approves it,
   sends it back with notes, or rejects it. Models agreeing isn't the last word.
3. **Implement.** The implementer writes the change and the test suite runs. Failures go back to
   the model until the suite is green. **Nothing reaches code review on a red suite.**
4. **Code review.** The models review the diff until a round has no P1. Every fix goes back
   through the tests first.
5. **Pull request.** The description lists the plan, how many rounds each loop took, which
   findings are still open, and what each phase cost. quorum never merges.

Try it without an API key. The model replies are scripted, but the git operations and test runs
are real:

```bash
uv sync && uv run quorum demo
```

```text
plan      alpha      367 in    133 out  $0.0005
plan      round 1: 1 finding
            [P1] the plan modifies slugkit/text.py, which does not exist (from check)
plan      alpha      564 in    134 out  $0.0006
plan      beta       526 in     66 out  $0.0010
plan      round 2: 1 finding
            [P3] Say what an all-punctuation title becomes (from beta)
gate      approve
implement alpha      460 in    199 out  $0.0007
implement tests passed (known-flaky reruns: tests/test_lookup.py::test_remote_lookup)
review    beta       853 in     91 out  $0.0016
review    alpha      853 in      6 out  $0.0005
review    round 1: 1 finding
            [P1] Leading hyphens survive (from beta)
review    alpha      584 in    226 out  $0.0008
review    tests passed
review    beta       900 in     66 out  $0.0015
review    alpha      900 in      6 out  $0.0006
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

### Agreement across models means "no P1"

"Agreement" needed a definition a program could check, so it's a round in which no reviewer
raises a P1. P2s and P3s don't block; they go into the pull request for the human to weigh.
The last round is never followed by a revision, because nothing would review it.
([`review.py`](src/quorum/review.py))

### Free checks before paid review

Some plan problems need no model to spot: a plan that modifies a file that doesn't exist,
touches more files than the limit, crosses a module boundary, or names more code than fits in
the context budget. These checks cost no tokens and run before any reviewer is called, so a bad
plan goes straight back to its author. ([`context.py`](src/quorum/context.py))

### The orchestrator hands over the files; the models don't go looking

This was the hardest problem. Left to find files themselves, the models often **searched for
files that didn't exist, or looked in the wrong directories**, spending turns and budget. The
review loops suffered most: they get more turns, and they need to look at how a change affects
the code around it.

The choice was between letting each phase find files on the machine, and passing the full files
in during planning and handing them on to each later phase. quorum does the second. The planner
sees the repository's file list (so it can't invent paths) and any files the issue names. Once
the plan names its files, the orchestrator reads them and gives the same bundle to every later
phase. That also limits what a plan can be: one that needs many files or crosses modules is
refused.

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
  outward. Handing over the plan's files doesn't cover that.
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
cp quorum.example.toml /path/to/repo/quorum.toml   # set model ids and prices
export TOGETHER_API_KEY=...
quorum run --repo /path/to/repo --issue 42           # reads the issue with gh
quorum run --repo /path/to/repo --issue-file bug.md --dry-run
```

Each run works on its own branch in its own git worktree, so your checkout isn't touched. Every
model call, review round and test run is logged as JSON lines in `.quorum/runs/`. quorum won't
start without per-token prices for every model, because the budget depends on them. The test
gate expects a pytest command, since it reads failures from JUnit XML.

```bash
just check   # lint, tests, and the demo
```

## About this repository

I first built this orchestrator in a previous role. This repository is a clean-room rewrite from
my own design notes, and it shares no code, prompts, configuration or data with the original.
The sample library, the scripted demo and its prices are new.

## License

MIT
