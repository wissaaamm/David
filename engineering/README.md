# Engineering sandbox

From David's root, with Docker Desktop running Linux containers and the images
installed locally, try a read-only check of the saved Laravel snapshot.

```powershell
py -B -m engineering.runner php laravel/framework 8f9cef6f7626f327433fee8ddf87f9c7f451c869 ls composer.json
```

The trusted controller selects the public GitHub repository, full commit SHA and
runtime (`cpp`, `go`, `java`, `node`, `php`, `python` or `rust`). It fetches into
a temporary bare repository in `workspace/repositories` and streams a Git archive
into the container. Export filters are disabled to preserve tracked tests and
source bytes. Git history, submodules and LFS downloads are excluded.
With a named runtime, the low-level runner prepares dependencies only when
`--deps` is supplied. Use `auto` in place of the runtime for automatic
selection. PostgreSQL always requires `--postgres`.
The host needs GitHub access and enough free disk space for the shallow fetch.

For multiple commands in one session, use the Python API from trusted code.

```python
from engineering.runner import repository_session

with repository_session(repo, sha, "php") as session:
    result = session.run_command(["php", "--version"], timeout=10)
    print(result.returncode, result.output, result.truncated)
```

Only pass the model's argument vector to `run_command`. Keep the controller,
Docker access, image tags and credentials under trusted control. Treat command
output as untrusted. The CLI returns the command exit code and combines stdout
and stderr, retaining up to 1 MiB per command.

The container runs as `10001:10001` with no host mounts or external network,
a read-only root, dropped capabilities, no privilege escalation, 2 CPUs,
2 GiB of memory and 128 processes. Writable temporary storage includes
`/workspace` (1 GiB), `/build`, `/tmp` and `/home/agent`. Commands share state
for up to five minutes total. Closing the session or timing out discards edits.
Collect any intended changes before leaving the context.

## Environment detection and preflight

Set `$repo` to a public GitHub owner/repository and `$sha` to its full
40-character commit. These commands use no model or provider login.

```powershell
$python = '.\.venv\Scripts\python.exe'
& $python -B -m engineering.preflight --repo $repo --commit $sha --detect-only
& $python -B -m engineering.preflight --repo $repo --commit $sha
```

The first command fetches the pinned tree, inspects regular root files and
prints `DETECTED` with the runtime, manifest names, package or build tools
and dependency profile. It requires GitHub access only. The second command
prepares the environment, probes it in Docker and prints `READY` or
`BLOCKED` with a reason. A blocked check exits nonzero. Use `--plan .\plan.json`
to run the targeted command from a trusted verification plan if present.

The agent and standalone verifier default to `--runtime auto --deps auto`.
David recognizes Python, PHP, Node, Go, Rust, Java and C++ projects. It uses
root manifest names first and falls back to root source extensions. Ambiguous
or unknown projects need an explicit `--runtime`. Detection selects one of
the locally installed images. It does not build new images or switch versions.
Use `--deps none` for a self-contained project or specify `pip`, `composer`
or `laravel-database`. Automatic PHP selection uses Composer when present
and the specialized profile for an unlocked laravel/framework checkout.

Before sending an engineering prompt, David runs preflight in a separate
original snapshot. Python checks installed dependencies with `pip check`,
imports a matching project module when identifiable and asks pytest to
collect tests and run up to three. PHP checks Composer autoloading when
configured and runs a discovered PHPUnit test. For Laravel the default
sample comes from DatabaseEloquentMorphTest. When PostgreSQL is requested,
the Python or PHP client must also execute a query. Python needs psycopg
or psycopg2. A trusted targeted JUnit command replaces the automatic sample
and is required for other runtimes, whose dependencies must already be
available. The test command has a 60-second limit.

A pre-existing assertion failure is recorded and can still reach the
engineering agent. Missing imports, test errors, invalid reports, empty or
entirely skipped samples and setup failures block inference unless the
bounded pytest retry below resolves a reporting mismatch. See the
`preflight` section of the agent's `result.json` for the environment and
sample counts or failure reason. The model catalog may be queried before
setup. A successful probe starts a clean agent session. Independent patch
verification uses a controller-generated plan or a trusted local JSON plan.

### Python dependency preparation

The pip profile reads static `[project].dependencies`, test, tests, testing
and dev groups in `[project.optional-dependencies]` and `[dependency-groups]`,
and simple root files named `requirements.txt`, `requirements-test.txt`,
`requirements-tests.txt`, `test-requirements.txt` or `requirements-dev.txt`.
It combines up to 256 named requirements and checks `requires-python` and
a single numeric `.python-version` against the image. It supports ordinary
version constraints, extras and markers. Local paths, URLs, editable installs,
custom indexes, build scripts and source distributions are unsupported.
David imports source from the checkout and its `src` directory. It does
not install the project itself or reproduce Poetry, uv or Pipenv lockfiles.

A separate networked resolver downloads binary wheels from PyPI. It receives
validated requirements, version constraints and manifest digests, with no
checkout, agent tools or database. The host caches opaque wheel archives
up to 96 MiB under the Git-ignored `workspace/engineering/wheels/`. Cache keys
include the manifest hashes, resolved settings and pinned image IDs. David
checks the archive digest on reuse and installs wheels offline into
`/build/packages` for each session. Unpinned versions stay cached until the
inputs change or you use `--refresh-deps` with preflight or the agent.
`--no-cache` controls verification baselines separately. When verifying an
agent run, a changed image or Python bundle blocks the comparison.

### Pytest compatibility

The pip profile reads numeric pytest `minversion` constraints in root
`pytest.ini` or the project's pytest settings in `pyproject.toml`. Native
`[tool.pytest]` settings require pytest 9 or newer. Existing project pins
still apply. The preflight report records the active pytest version.

When pytest 9 exits successfully but omits passed subtests from the XML,
David checks whether the missing case count matches the terminal summary.
If so, it tries one fresh preflight with `pytest==8.4.2` added to the
original requirements. This runs unittest subtests under their parent
test. A resolver conflict, another incomplete report or a different active
version blocks the run. Other malformed reports do not trigger a retry.
The fallback requires the pip profile and a mismatch during preflight.
It cannot switch dependencies partway through verification.

After successful preflight, David saves the wheel bundle digest under
`workspace/engineering/pytest-compat/`, keyed by repository, commit,
manifest, image IDs and the fallback version. Future runs start with that
selection and still run preflight. Use `--refresh-deps` to retry the
project defaults. Inspect `pytest_retry` and `pytest_constraint` in the
preflight details for the reason and pin.

## Engineering tools

The host opens one session for the assigned task. Expose only the five named
operations through `agent.call(name, arguments)` to a model. Keep the host Python
interpreter, session creation and output paths under controller control.

```python
from engineering.runner import agent_session

with agent_session(repo, sha, "php", profile="laravel-database") as agent:
    page = agent.call("list_files", {"prefix": "tests/Database/"})
    path = page["files"][0]
    original = agent.call("read_file", {"path": path})
    agent.call("edit_file", {"path": path, "content": original, "expected": original})
    result = agent.call("run_command", {"argv": ["php", "-l", path], "timeout": 20})
    patch = agent.call("get_diff", {})
```

File pages support `offset` and `limit`. Reads accept inclusive one-based `start`
and `end`. Edits replace the entire file or create it. Pass the full previous
text as `expected` to detect stale edits. The controller compares a pre-command
snapshot with the current tree, including changes made by commands. The CLI
option `--patch-out new.patch` saves this diff before cleanup, refusing overwrites.
Review patches before applying them. A patch does not verify the fix.

The tool supports UTF-8 text up to 256 KiB per changed file, a 1 MiB patch and
96 MiB source tar snapshots with up to 50,000 entries. Changed symlinks and
binary files fail export. Root dependency and cache paths listed in
`engineering.tools.EXCLUDED` are omitted. This is a diff filter. Commands can
still modify files in the disposable copy.

## Choose an engineering model

Run setup from David's root on a fresh checkout. Both adapters share the
Python argument validators. Only Copilot needs the SDK runtime download.

```powershell
py -B -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r engineering/requirements.txt
$python = '.\.venv\Scripts\python.exe'
```

### Antigravity (agy)

Use a signed-in Antigravity CLI on PATH. Run `agy login` if needed. The
following checks use your account catalog and send no model prompts.

```powershell
& $python -B -m engineering.agent --provider agy --list-models
& $python -B -m engineering.agent --provider agy --model gemini-4-hydrogen --effort low --check-model
& $python -B -m engineering.agent --provider agy --model gemini-4-hydrogen-high --check-model
```

Choose either the full ID or a family plus `--effort` (alias
`--reasoning-effort`). The current Hydrogen choices are `low`, `medium`,
`high` and `xhigh`. David takes the available combinations from `agy models`
each time. Unsupported choices stop before Docker starts.

To save a choice, create the Git-ignored `engineering.local.toml` in David's
root. With this example, `--effort high` overrides only the level for one run.
Changing providers on the command line clears the other provider's defaults.

```toml
[engineering]
provider = "agy"
model = "gemini-4-hydrogen"
effort = "low"
```

David starts a temporary CLI workspace with a custom agent, session-only
permission denials and a hook. The profile and hook allow Antigravity's
`finish` only to submit one structured decision per turn. David checks the
workspace, agent, model variant, permission mode and JSON schema before
sending task data. The CLI's startup tool list includes other native tools
even with a restricted profile. A startup check cannot prove their absence.
David stops if the stream reports any other native tool call. Python validates
JSON decisions and executes only David's five operations in the sandbox.
Identical repeated decisions in one response run once. Conflicting ones
stop the session. Usage is cumulative across the conversation.

### Copilot

The adapter uses the signed-in GitHub account and the Python SDK's
version-matched runtime. Downloading it leaves the system CLI unchanged.

List the account's choices and check one without sending a prompt, fetching
a repository or starting Docker. If authentication is missing, use
`copilot login`. Use the exact ID in the first column.

```powershell
& $python -m copilot download-runtime
& $python -B -m engineering.agent --provider copilot --list-models
& $python -B -m engineering.agent --provider copilot --check-model --model auto
```

Copilot Student offers Auto only. With `auto`, GitHub picks the underlying
model. If the account offers named models, pass one of those IDs to pin
the selection. David rejects unavailable IDs and never silently switches to
Auto. A successful check confirms session setup and the tool list. It does
not test inference or guarantee remaining quota.

To save a default, create `engineering.local.toml` at the repository root.
This file is ignored by Git. A command-line `--model` overrides the saved
model for one run. Without either, the task stops before contacting Copilot.

```toml
[engineering]
provider = "copilot"
model = "auto"
```

### Run one task

The following example uses Antigravity allowance, downloads Laravel and its PHP
dependencies, and starts the offline sandbox with PostgreSQL. It sends the
task and requested tool results to the selected provider. Use only public
project data. To use Copilot, replace the first line's provider, model and
effort options with `--provider copilot --model auto`.

```powershell
& $python -B -m engineering.agent --provider agy --model gemini-4-hydrogen --effort low `
    --repo laravel/framework --commit 8f9cef6f7626f327433fee8ddf87f9c7f451c869 `
    --runtime php --deps laravel-database --postgres `
    --task "Investigate Laravel #54401. Eager loading a MorphMany with an integer parent and VARCHAR morph ID fails on PostgreSQL with 42883. Add a regression test and a focused fix preserving integer relationships."
```

The provider receives only the sandbox call function. Each adapter
limits each model attempt to 35 tool calls and 240 seconds within the sandbox
lifetime. It stops on reported usage of 150,000 input or 15,000 output tokens.
Usage events arrive after requests, so these thresholds can be exceeded.
Individual results sent to the model are clipped at 32,000 characters.

Each run writes `result.json` under `workspace/engineering/run-*/`. A completed
turn records the requested selection, model IDs reported in usage events,
token counts, tool-call count and model summary. David captures the full
`changes.patch` before cleanup when the sandbox is still accessible. An
incomplete run can leave a partial patch. Review all patches as untrusted.
The model's summary and the presence of a diff do not establish test success.

## Run the end-to-end pipeline

From David's root, use the virtual environment above. Preview the queue and
inspect previous jobs offline. Neither command writes state or calls GitHub,
Docker or a model.

```powershell
$python = '.\.venv\Scripts\python.exe'
& $python -B -m david run --dry-run --limit 5
& $python -B -m david status
```

To take one eligible issue through engineering, independent verification,
review and any permitted repairs, run

```powershell
& $python -B -m david run --limit 1
```

This live command needs GitHub access through an authenticated `gh` or
GitHub token, Git, the appropriate Docker images and both model logins.
It uses the saved `engineering.local.toml` settings. Without a config or
an explicit provider or model it selects Antigravity Hydrogen Low. Codex
reviews every verified proposal using the configured Codex model at
medium effort. To override these choices for one invocation, use

```powershell
& $python -B -m david run --provider agy --model gemini-4-hydrogen --effort low `
    --review-model $reviewModel --review-effort high --repairs 1
```

Use `--provider copilot --model auto` for Copilot Auto. Runtime and
dependency selection default to automatic detection. Use `--runtime`,
`--deps`, `--postgres` and `--no-cache` as for a single engineering task.
These settings apply to every selected job.

David reads completed `READY` evaluations from the local SQLite database.
Interrupted or budget-paused jobs come first. Other candidates follow the
report ranking by confidence, fix size, repository and issue. Before spending
engineering quota David checks repository availability, issue status,
assignments and linked fixes on GitHub. Ineligible items are skipped without
using the job limit. A preview shows local candidates before those checks.
The pipeline uses the evaluated commit and stops at a local patch. It
never opens a PR, pushes a branch or contacts maintainers.

To screen new repositories first, add `--evaluate N`. For example,
`--evaluate 2 --limit 1` evaluates up to two unprocessed entries in
`repos.md`, then selects from all saved candidates. This consumes
evaluation quota and updates the evaluation database, processed flags and
tracked `data/final-candidates.md` report. Set `--evaluation-model` to
override the Codex model for screening. A plain run leaves evaluation
state unchanged.

For each repository the evaluator also checks the latest 20 open issues
for bug reports without a bug label. It looks for at least two signals
from symptoms, reproduction steps or expected behavior, and specific
errors. It filters out assignments, security reports and common non-bug
categories. The combined list keeps up to five distinct candidates by
recency, including results from the existing bug-label search. All still
go through discussion, linked-fix, contribution-policy and model checks.

### Limits and recovery

| Option | Default | Scope |
| --- | ---: | --- |
| `--limit` | 1 | Eligible jobs per invocation |
| `--repairs` | 2 | Additional proposals per job, shared by verification and review |
| `--max-attempts` | 3 | New engineering attempts across all jobs |
| `--max-calls` | 12 | New model sessions across screening, engineering and review |
| `--max-tokens` | 500,000 | Reported input plus output tokens across those sessions |

An engineering session can include multiple turns and tool calls. David
checks the invocation limits before each new session. A session in progress
can exceed the token threshold because providers report usage afterwards.
Missing usage blocks further spending in that invocation. The summary
reports new sessions and tokens only. Provider credits and prices vary.

One local worker holds the queue lock. Jobs and model checkpoints live in
`workspace/orchestration/state.sqlite3`. Each engineering run saves files
under `workspace/engineering/run-*/`. Keep both directories private and
use only trusted local state. Run `python -m david status` to find a job's
latest directory and outcome.

- Rerun the command to resume `PAUSED` or interrupted `RUNNING` jobs.
  Repeat `--evaluate N` to resume interrupted screening. The invocation
  budgets reset. Matching model responses are reused without another
  charge. David rebuilds the environment, verifies each saved proposal
  again and checks review evidence before accepting a decision.
- Keep the same model settings, assignment, plan and environment when
  resuming. Changed inputs to a saved engineering or review step block
  reuse. A model call interrupted before its response was saved can have
  consumed quota. Use `--retry-blocked` to explicitly allow retrying such
  calls or revisiting jobs blocked by setup errors.
- `FAILED`, `SKIPPED` and `NEEDS_HUMAN_REVIEW` jobs stay out of the queue
  for that commit. `APPROVED` suppresses repeat work on the same issue
  across commits. Approval requires matching task, repository, commit,
  patch digest, verification and independent review. Inspect the artifacts
  and recheck upstream eligibility and contribution policies before submission.

## Automatic verification plans

Use `engineering.plan` to preview a plan without opening a model session,
installing dependencies or starting Docker. It fetches the pinned Git tree.
For an evaluated issue, David reads the local evaluation database in
read-only mode and uses its recorded commit. Only completed `READY`
evaluations qualify. The Laravel example is a benchmark.

```powershell
& $python -B -m engineering.plan --repo laravel/framework --issue 54401
& $python -B -m engineering.plan --repo $repo --commit $sha --task "In src/calc.py the count returns 3 instead of 2. See tests/test_calc.py." --output .\plan.json
```

The optional output path must be new. To generate a plan and run an
engineering assignment with your saved model, choose one of these commands.
Both use model quota if planning and preflight succeed.

```powershell
& $python -B -m engineering.agent --repo $repo --issue $number
& $python -B -m engineering.agent --repo $repo --commit $sha --task $task --auto-plan
```

Use the usual runtime, dependency and PostgreSQL options. A plain
`--task` still runs without verification unless you supply `--auto-plan`
or `--verify-plan`. David runs the targeted command on the original,
saves `plan.json` before engineering, gives the agent the allowed files
and runs independent verification after the session closes.
Generated plans are bound to the repository, commit and runtime.

### Automatic regression tests

For a Python function with a known wrong return value, the evaluator can
include a structured `python_example` in its existing inspection response.
The controller checks the module against the selected source, validates
names and scalar JSON arguments, and cross-checks both return values
against the issue assessment. It writes a single plain pytest assertion
using a fixed template. Issue snippets are never executed as commands.

During an automatic issue run David executes this test alone on a fresh
original snapshot. It requires exactly one failure with the predicted
equality assertion. Passing tests, setup errors, skips and unrelated
failures stop the run before the engineer is called. See
`reproduction.patch` and `reproduction.json` for the generated test and
observed JUnit evidence. A successful probe supplies the final plan's
failure signature. The engineer starts with the test already applied and
must preserve it exactly. Verification reruns it on both snapshots.

Plan previews predict the assertion without running Docker. Older reports
and unsupported cases, including PHP and more complex Python setups, use
the existing evidence-based planner and engineer-written regression path.
An explicit `--expected-failure` on a single assignment selects that path.

### Plan selection and coverage

- David matches evaluation evidence or paths in the task against regular
  files in the pinned tree. It prefers cited tests, then matching filenames.
  A new regression goes beside the selected test. A separate module stage
  runs when the related group contains 2 to 32 files and is smaller than
  the full set. David checks source syntax as well.
- Python uses pytest. Simple GitHub Actions and GitLab CI steps can select
  the `tests` directory if it contains all recognized tests, or enable
  fixed Ruff and Black checks. PHP uses PHPUnit with the project configuration
  or the `tests` directory. David never copies shell commands from CI.
  Custom runners, matrix jobs and other runtimes need a manual plan.
- The original failure must be identifiable before the fix. David recognizes
  literal equality assertions, numeric and quoted return mismatches, specific exception
  messages and SQLSTATE codes. If ambiguous, supply a known JUnit failure
  fragment with `--expected-failure`. If scope or tests are unclear, use a
  task naming exact paths or a trusted manual plan. No fallback accepts an
  arbitrary failing test.
- A generated plan earns at most partial coverage if full discovery omits
  a selected existing test or fails to discover the new passing regression.
  A generated plan alone establishes neither reproduction nor PR eligibility.

## Automatic repairs

Engineering runs with `--issue`, `--auto-plan` or `--verify-plan` allow
**two additional engineering attempts by default**. Verification failures
and blocking review findings share this budget. Each attempt can use model
quota up to the per-attempt limits above. Set `--repairs 0` to check just
the first proposal, or `--repairs 1` to permit one correction. Plain tasks
without a plan and standalone patch verification never request repairs.

```powershell
& $python -B -m engineering.agent --repo $repo --issue $number --repairs 1
& $python -B -m engineering.agent --repo $repo --commit $sha --task $task --auto-plan --repairs 0
```

David selects the provider, model ID and reasoning level once. Provider
managed choices such as Copilot Auto may still route requests differently.
Preflight finishes before the first attempt. The controller holds the same pinned source, Docker
image IDs, dependency bundle and verification plan for the entire run.

Each repair starts a new model session and an isolated workspace. David
replays the preceding patch before the model starts. The exported diff
always covers all changes from the original. The prompt includes the
original assignment and file restrictions. Verification failures include
the failed stage and up to 2,000 characters of untrusted diagnostic output.
The model can inspect the applied changes with `get_diff`.

- A failed fix, new regression or newly failing quality check can trigger
  a repair. Once the test reproduces the expected failure, changing that
  test causes rejection.
- If the new test passes on the original from the outset, the model may
  tighten it. An unexpected original failure, skipped test or inconsistent
  reproduction stops the run.
- A repeated patch, empty or rejected patch, partial verification, blocked
  environment or provider error also stops the run. A duplicate gets a
  `DUPLICATE` record without rerunning tests. An interrupted attempt can
  have a `NOT_RUN` verdict and incomplete usage information.
- A changed, eligible patch goes through independent verification again.
  Only original suite and quality baselines can come from the cache.

Each planned run keeps the original assignment in `task.txt`, the plan in
`plan.json` and each proposal in `attempt-1/`, `attempt-2/` and so on.
Each attempt has its own
`result.json`, `verification.json` and, when export succeeded, `changes.patch`.
The root patch and verdict reflect the last attempt. Root `result.json`
includes the last model result, `verification_status`, `stop_reason`, an
`attempts` list and `total_usage` summed over reported engineering usage.
A planned run requires a `VERIFIED` verdict. Enabling `--review` also
requires approval of the final patch.

## Independent verification

For custom projects, supply a trusted local JSON plan. Python runs commands
as argument vectors in disposable offline containers. Never accept a test
plan from a checkout, patch or model. The verifier makes no model requests.
This example uses pytest on the pagination project. Replace the file names,
failure fragment and commands with those for the pinned project.

```json
{
  "sources": ["pagination.py"],
  "test": "test_regression.py",
  "expected_failure": "assert 3 == 2",
  "regression": ["python", "-m", "pytest", "-q", "test_regression.py", "--junitxml={junit}"],
  "targeted": ["python", "-m", "pytest", "-q", "test_pagination.py::test_partial_page", "--junitxml={junit}"],
  "module": ["python", "-m", "pytest", "-q", "test_pagination.py", "--junitxml={junit}"],
  "full": ["python", "-m", "pytest", "-q", "--junitxml={junit}"],
  "quality": {"syntax": ["python", "-m", "py_compile", "pagination.py", "test_pagination.py"]},
  "budgets": {"regression": 30, "targeted": 120, "module": 300, "full": 900, "quality": 120}
}
```

Add `--verify-plan .\plan.json` to an engineering task to verify its saved
patch after the model session closes. Alternatively, use a previously
exported patch without starting a model. Supply the same repository, full
commit SHA, runtime, dependency profile and database option as the task.

```powershell
& $python -B -m engineering.verify --repo $repo --commit $sha --runtime python `
    --plan .\plan.json --patch "$run\changes.patch"
```

Use exact paths to existing implementation files in `sources`. David accepts
only edits to these files and one new regression file. It rejects edits to
existing tests, additions outside the plan, deletions and mode changes. Use
a focused regression command that names the new file. Each suite command
must include one `{junit}` placeholder for an in-container JUnit XML file.
PHPUnit can use `"--log-junit", "{junit}"`. The runtime needs either Git or
patch, and the requested test and quality tools. Missing dependencies,
ambiguous test identities, invalid reports and timeouts cannot earn a pass.

| Stage | Default maximum command time | Comparison |
| --- | ---: | --- |
| Regression | 30 s | New test alone must fail for the specified reason. The same tests must pass after applying the patch. |
| Targeted | 120 s | Existing tests closest to the change, with and without the implementation fix |
| Module | 300 s | Existing component tests, with and without the implementation fix |
| Full | 900 s | Original checkout versus the complete patch including the new test |
| Quality | 120 s per command | Project-specific lint, formatting checks or static analysis by exit code |

Each budget covers the two commands together, excluding setup and cleanup.
The optional `budgets` object can lower these limits. Only verifier sessions
get additional time for setup. Targeted, module and quality checks are
optional. Select the full command that actually covers the project. David
cannot infer repository CI coverage from a command name.

David compares class and test names including parameter identifiers. It
stops on new failures, errors, skips or missing tests and records unchanged
failures separately. A missing full suite or an interrupted later stage
leaves partial coverage. Only `VERIFIED` returns exit code zero. Inspect
`verification.json` for individual outcomes, commands, time spent, omitted
stages and bounded failure excerpts. The agent's own `result.json` remains
separate. Reports and test output are untrusted evidence for review.

One verifier runs at a time per workspace. Git fetch and Composer resolution
run once per verification. Every command gets a fresh snapshot, and a fresh
database when enabled. The SQLite cache under `workspace/engineering/` stores
only completed original suite and quality results. Keys include repository,
commit, exact command, image IDs, database option, profile and dependency
archive digest. Regression and patched results always run again. Use
`--no-cache` to bypass cache reads and writes, for example on a flaky suite.

## Independent AI review

Review is opt-in and consumes Codex quota. Install and sign in to the
Codex CLI as for evaluation. Set `$run` to a trusted local David engineering
run directory. To review a previously verified patch once, run

```powershell
& $python -B -m engineering.review --run $run --effort medium
```

To review every verified proposal and repair blocking findings, add
`--review`. The engineering session and its sandbox close before each
independent Codex session starts. To choose the reviewer separately, set
`$reviewModel` to a Codex model available to your account.

```powershell
& $python -B -m engineering.agent --repo $repo --issue $number --review --repairs 1 `
    --review-model $reviewModel --review-effort high
```

The standalone command accepts `--model` and `--effort`. Both commands
default to the model in the local Codex configuration and medium effort.
Supported effort settings are `low`, `medium`, `high` and `xhigh` subject
to model support. The provider and model used to write the patch are
independent of this choice.

David checks the final patch hash, pinned environment, plan, original
regression failure, patched results and full-suite coverage before review.
Review needs the engineering run's `result.json`, `task.txt`, `plan.json`,
`changes.patch` and `verification.json`. It trusts David's local records.
Do not supply run directories downloaded from third parties. Runs created
before assignment saving need their original task restored in `task.txt`.

David reads the pinned Git tree, fetching it again only for standalone
review. It sends the assignment, full patch, test counts, original source
or excerpts, and relevant test and contribution guidance when available.
Use public data only. The original model's summary
and raw logs are excluded. The reviewer has a temporary read-only session
with shell tools, hooks, apps, plugins, multi-agent work and web search
disabled. The timeout is 240 seconds. Patches over 48,000 bytes or evidence
over 110,000 serialized bytes require manual review.

David validates the decision, findings and diff locations, then checks the
run evidence again. The separate `review.json` records the decision, patch
and context hashes, reviewer settings, reported token usage and assessments
of correctness, scope, tests and project conventions. A line number of 0
indicates a file-wide finding. An existing review blocks repeat spending.

| Decision | Meaning |
| --- | --- |
| `APPROVE` | Stop successfully. Advisory findings may remain. |
| `REQUEST_CHANGES` | Repair blocking defects if scope and budget allow. |
| `NEEDS_HUMAN_REVIEW` | Stop for human judgment without another model attempt. |

Use `engineering.agent --review` to act on review feedback. Standalone
review never starts the engineer. With the default budget, a run can use up to
three engineering attempts and three Codex reviews. Use `--review --repairs 0`
for at most one of each.

The engineer receives up to six blocking findings as untrusted JSON with
file, line, problem and recommendation. Each problem and recommendation
is clipped to 400 characters. The proven regression stays locked. If all
blocking findings concern that test, David stops with `review_test_locked`.
If a repair fails verification, the next eligible retry keeps the earlier
findings alongside the failure details. Each changed proposal must pass
verification before a new reviewer sees it. The reviewer receives no
earlier decisions or feedback.

Each reviewed attempt retains its own `review.json`. The run directory
only gets a copy for the final attempt. Check `result.json` for per-attempt
`review_decision` and `review_usage`, plus `total_review_usage` across
completed reviews. A pending request at the budget limit stops with
`repair_limit`. A reviewer error stops with `review_blocked` and preserves
the verification evidence for a later standalone review.

With review enabled, only approval returns exit code zero. A missing or
invalid response cannot approve a patch. Review leaves the patch and test
verdict intact. It never publishes, opens a PR or authorizes submission.

## Small Python benchmark

Run one live Hydrogen Low attempt on a deliberately broken paginator. This
uses Antigravity quota and the local Python Docker image. It does not fetch
a repository or publish anything.

```powershell
.\.venv\Scripts\python.exe -B -m engineering.benchmark_python
```

The command prints a new directory under `workspace/engineering/`. The
model's actions, test output and usage are in `result.json`. Its status
describes the attempt before verification. See `verification.json` for the
independent verdict. This fixture uses the same staged verifier with five
existing tests, one new regression and 42 independent boundary checks.

Replay the saved patch without model usage by setting `$run` to the directory
printed above. Replay writes the verification report to standard output.

```powershell
.\.venv\Scripts\python.exe -B -m engineering.benchmark_python --verify "$run\changes.patch"
```

## PHP dependency preparation

```powershell
py -B -m engineering.runner --deps laravel-database php laravel/framework 8f9cef6f7626f327433fee8ddf87f9c7f451c869 php vendor/bin/phpunit --no-configuration tests/Database/DatabaseEloquentMorphTest.php
```

- `--deps composer` requests runtime and development requirements. A checked-in
  lock is used when present. The resolver supports default Packagist projects
  with GitHub zip distributions pinned to commits. Custom repositories and
  unsupported distributions fail preparation.
- `--deps laravel-database` targets the unlocked framework repository. It uses
  the pinned Laravel version and selects PHPUnit, Mockery, Testbench Core,
  Faker and Symfony Cache alongside the runtime packages. It does not install
  the entire development suite, which also requires GMP.

Before opening the offline session, an independent networked PHP container
receives filtered Composer metadata and a lock if present. It has Docker bridge
networking, no checkout or host mounts, and no agent commands. Composer scripts,
plugins and source fallback are disabled. Downloaded packages are untrusted.
Only the vendor archive (up to 96 MiB compressed) transfers to the offline
container, where Composer generates the autoloader. Use the PHP interpreter
for vendor scripts on the temporary filesystem. Unlocked dependencies are
resolved afresh each run and may change. No package cache is persisted.

## Disposable PostgreSQL 17

Add `--postgres` before the runtime, or pass `postgres=True` to
`repository_session` or `agent_session`. The runtime needs a PostgreSQL client
driver. The PHP image includes both PDO PostgreSQL and pgsql.

```powershell
docker build -t opensource-postgres:17 -f workspace/docker/Dockerfile.postgres workspace/docker
py -B -m engineering.runner --postgres php laravel/framework 8f9cef6f7626f327433fee8ddf87f9c7f451c869 php -r "echo pg_version(pg_connect('application_name=check'))['server'];"
```

Each session gets a fresh database named `david` owned by the non-superuser
role `david`. The controller waits for a successful query before starting the
client. Both containers stay offline. The client mounts a private Unix socket
directory read-only at `/var/run/postgresql`. The server accepts only the test
role and database on this socket. No TCP port is opened.

The controller sets `PGHOST`, `PGPORT`, `PGDATABASE`, `PGUSER` and the matching
Laravel `DB_*` variables with an empty password. The dependency resolver has
no access to the database. Commands in the same session share data. Database
files live in a 512 MiB tmpfs. On context exit, the controller removes the
client, database container and socket volume in that order.

### Laravel framework issue 54401

Run the pinned baseline with GitHub and Composer access on the host and
resolver, respectively. This uses the PHP and PostgreSQL images.

```powershell
py -B -m engineering.reproduce_laravel_54401
```

Exit code 0 means the original failure was reproduced. Eager loading a VARCHAR
morph ID must generate an integer `IN (1)` and PostgreSQL error `42883`.
Direct VARCHAR loading and both integer cases must each return only row 10.
The fixture includes rows for a different parent and a different morph type.

Each completed run prints JSON and saves a timestamped copy in
`workspace/reproductions/` with the commit, versions, SQL, bindings and results.
A changed outcome records `"reproduced": false` and exits 1. Setup or fixture
errors also exit nonzero and do not produce a completed report.

## Tests

Use the virtual environment above for adapter coverage. The tests use
simulated model responses and require no Copilot credits.

```powershell
$python = '.\.venv\Scripts\python.exe'
$tests = 'discovery.test_contributor_resume', 'evaluate.test_evaluate_repos', 'engineering.test_sandbox', 'engineering.test_tools', 'engineering.test_postgres', 'engineering.test_agent', 'engineering.test_verification', 'engineering.test_environment', 'engineering.test_plan', 'engineering.test_repair', 'engineering.test_review', 'orchestration.test_pipeline'
& $python -B -m unittest @tests
$env:DAVID_DOCKER_TEST = '1'
& $python -B -m unittest @tests
```

The second run includes offline fixtures for all seven runtimes and PostgreSQL.
The Laravel reproduction is separate because it downloads dependencies.
