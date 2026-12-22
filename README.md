# David

Can a small engineering model fix a real open-source bug, prove the fix, and get it through independent review? How much of a limited Codex allowance does that take?

David is an experiment in making useful open-source contributions on a budget. Python handles repository searches, test execution and retry limits. A configurable model writes the patch. Codex investigates promising issues and reviews verified changes.

**Current milestone** · David produced a verified local patch for [python-slugify #222](https://github.com/un33k/python-slugify/issues/222) that passed independent AI review. A human decides what to submit. Opening pull requests is planned.

[How it works](#how-it-works) · [Results and cost](#results-and-cost) · [Quick start](#quick-start) · [Model selection](#model-selection) · [Engineering decisions](#engineering-decisions) · [Roadmap](#roadmap)

## How it works

```mermaid
flowchart TD
    A[GitHub contributor history] --> B[Rank active repositories]
    B --> C[Screen issues and inspect pinned source]
    C --> D[Recheck a READY issue and plan tests]
    D --> E[Run preflight and reproduce the bug]
    E --> F[Engineer proposes a patch]
    F --> G[Verify in fresh containers]
    G -->|Pass| H[Independent Codex review]
    G -->|Fix failed| I{Repair budget left?}
    H -->|Changes requested| I
    I -->|Yes| F
    I -->|No| J[Stop with evidence]
    H -->|Approve| K[Local patch for human inspection]
    K -.-> L[Planned upstream checks and draft PR]
```

1. **Find welcoming projects.** [Discovery](discovery/find_repos.py) traces contributors' recent PRs. By default, a project needs at least 10 merged PRs from five distinct human authors in 90 days. Projects with more distinct outside contributors rank higher.
2. **Choose an issue.** [Evaluation](evaluate/evaluate_repos.py) checks bug reports, including unlabeled ones, against assignments, related PRs, discussions and contribution rules. Codex inspects source at a specific commit. A `READY` finding needs evidence, a likely cause and a focused test plan. The local candidate report is a snapshot. The queue comes from SQLite.
3. **Plan and reproduce.** [David](david.py) rechecks availability. The [planner](engineering/plan.py) selects source files, relevant tests and a full suite. Preflight checks the environment before spending an engineering attempt. For supported Python examples, David can generate and prove the failing test itself.
4. **Fix and verify.** The engineer works in a disposable checkout. The [verifier](engineering/verification.py) runs the regression against the original code, checks why it failed, then applies the fix and reruns tests. It compares individual results with the original suite to catch regressions.
5. **Review and repair.** A [separate Codex session](engineering/review.py) examines the diff, source and test evidence. Blocking findings and verification failures share up to two repairs. Each revision must pass verification again. A blocked environment or an ambiguous review can stop the job early.

## Results and cost

### One real bug, two attempts

At [commit `1993bc3`](https://github.com/un33k/python-slugify/tree/1993bc32d58d5ef1d4dcd3aaf740369c9671cdb2), truncating the Tamil word `தமிழ்` could split a letter from its combining mark. With a length limit of four, the expected output was `தமி`.

Hydrogen Low's first patch passed verification. The reviewer found a second edge case. A word that fit exactly could leave an invisible joiner at the end of the slug. Hydrogen revised the fix, and Codex approved the second patch.

| Check | Original commit | Final patch |
| --- | ---: | ---: |
| New regression | 1 failed | 1 passed |
| Existing combining-mark tests | 7 passed | 7 passed |
| Full suite | 140 passed, 1 skipped | 141 passed, 1 skipped |

The focused tests are included in the full suite. The extra passing test is the new regression.

### Where the model usage went

The December 17, 2026 run recorded seven model sessions, including the repair and both reviews. The counts below come from the orchestration journal's `calls` table, grouped by phase. Cached input is included once.

| Stage | Sessions | Input tokens | Output tokens | Total |
| --- | ---: | ---: | ---: | ---: |
| Codex evaluation | 3 | 46,841 | 1,332 | 48,173 |
| Antigravity engineering | 2 | 66,827 | 9,864 | 76,691 |
| Codex review | 2 | 35,486 | 684 | 36,170 |
| **Total** | **7** | **149,154** | **11,880** | **161,034** |

```mermaid
pie showData
    title Reported tokens by stage
    "Engineering (Hydrogen Low)" : 76691
    "Evaluation (Codex)" : 48173
    "Review (Codex)" : 36170
```

**47.6% of reported tokens went to Antigravity.** Codex handled the remaining 84,343 tokens. These are provider-reported counts. Each provider has its own tokenizer, allowance and pricing. The journal covers this run's model sessions and excludes development work, manual experiments and subscription fees.

### How many patches fit in five hours?

[OpenAI's Plus usage estimates](https://developers.openai.com/codex/pricing/#included-usage) list 18–150 local messages per five hours for GPT-6.3 Astra, the model used for this review. If each of the five Codex sessions consumed one typical Astra message's allowance, that range would cover **3–30 similar jobs**. Ten would require about 50 such messages, plus 20 Antigravity sessions.

This estimates quota only. A session can cost more or less than a typical message. Elapsed time, rejected candidates, retries, weekly limits and the second provider's quota also affect throughput. We haven't measured a five-hour maximum or a PR acceptance rate.

### The ten-PR benchmark

The comparison we want is simple. Give Codex the same starting queue and ask it directly to find and prepare ten contributions.

> Find ten eligible bugs in these public repositories. Respect each project's contribution rules. For each bug, prepare a focused patch, a regression test that fails before the fix, and evidence that the existing suite still passes. Leave everything local for independent review.

What would change **if ten jobs repeated the measured workload exactly**? The second bar assigns all three stages' tokens to Codex. A direct prompt could produce a very different workload.

```text
Illustrative Codex token volume for ten jobs
David, same mix       █████████████░░░░░░░░░░░░    843,430
All stages on Codex   █████████████████████████  1,610,340
```

David would also use 766,910 Antigravity tokens in that scenario. **The direct-prompt benchmark is still unmeasured.**

To test whether David is cheaper, start both approaches from the same frozen queue in separate five-hour windows. Apply the same independent acceptance checks and count failed attempts. Record the allowance consumed on each account, total cost per approved patch, elapsed time and human review time. Track submissions and merges separately.

## Quick start

Use Python 3.11+ and Git. These PowerShell commands run from the repository root.

```powershell
py -m venv .venv
$python = '.\.venv\Scripts\python.exe'
& $python -m pip install -r engineering/requirements.txt
& $python -B -m unittest
& $python -B -m david run --dry-run
& $python -B -m david status
```

The tests use simulated model responses. Queue preview and status work offline. A fresh clone has no local evaluations or saved jobs.

### Open the dashboard

```powershell
& $python -B -m david ui
```

With the virtual environment active, use `python -m david ui`. David opens [the local dashboard](http://127.0.0.1:8765). Add `--no-browser` to launch the server without opening a tab. Keep the terminal open while David works. You can close the browser and reconnect at any time.

- **Dashboard** shows the current batch, previous batches, screening decisions, activity and patch evidence. Use the target button or settings icon to choose the number of approved patches, providers and limits. **Run** checks the environment and starts a live batch with these settings. This can consume model and GitHub quota. Approved patches stay local.
- **Repositories** lists queued repositories and contributors. Find repositories from a single GitHub username or all saved contributors. Find contributors from recent outside merges in queued projects. These searches share the batch worker. The opportunity shortlist and issue evaluations are available below the list.
- **Pull requests** shows the signed-in account's public PRs to other owners. Use **Refresh** to update the local snapshot. Search by repository, title or number and filter by status. The dashboard counts non-draft PRs opened since the selected batch started that explicitly link to its issues through GitHub closing references. The count can miss unlinked PRs. A local approval alone never counts as a submission.

On Windows, the dashboard and target CLI use the universal offline runner. Run settings default to all six language families. Choose one environment to narrow screening and preflight. READY issues must still match the pinned source and pass the current policy and competition checks. Engineering uses the evaluation model for the regression and a single focused edit, followed by independent verification and the selected reviewer. The dashboard preserves the other provider settings for the original CLI workflow. The standalone opportunity scanner also accepts source leads without issue numbers.

If every pending project needs a manual plan, choose **Find compatible repositories** on the dashboard or the Repositories page. This one-time GitHub search adds up to ten new projects with recent activity, at least ten human merges from five authors including two outside contributors, and no detected model-assistance restrictions. It also checks for an unassigned bug candidate with complete discussion history and no linked open or merged fix. A language match alone cannot establish that dependencies are available offline. Run the next batch to evaluate the new projects. Windows batches reuse incompatible language checks for up to 24 hours only for the same selection of environments. Earlier Python-only deferrals are reconsidered automatically.

**Pause** finishes the active issue. **Stop** prevents further work at the next safe checkpoint. Resume paused or interrupted batches using the batch selector. Unconfirmed calls require inspection before retry. Only one worker can run at a time.

### Live setup

Sign in to the GitHub CLI (`gh`), Codex CLI and your chosen engineering provider. Start Docker in Linux container mode. Build the image for the target project. For Python, run the following command.

```powershell
docker build -t opensource-python:3.13 -f workspace/docker/Dockerfile.python workspace/docker
```

Create `data/contributers.md` with one GitHub login per line. Keep that spelling. Discovery updates the local `repos.md` queue. Evaluation consumes Codex allowance and regenerates `data/final-candidates.md` from local history. Git ignores the queue, seed list and generated reports.

Target runs try ready issues first, then screen one queued repository at a time. A new target run can retry a job blocked during preflight once if the job has no recorded model calls. Preview these jobs offline with `python -m david run --target-patches 10 --dry-run`. They appear as `PREFLIGHT`. Blocked jobs with recorded calls still require an explicit retry. David looks for new contributors and repositories only when the queue runs out and there is still budget to evaluate more projects.

By default, David checks up to 20 repositories and 50 contributors per scan, with up to three expansion rounds. A new seed needs at least 10 distinct merged outside PRs across five or more public projects in 90 days. Newly discovered repositories get priority in the next contributor scan.

If GitHub rejects a PR search for exceeding query resources, David halves the date range and retries. It stops splitting at a single day or after 16 splits per search. An incomplete search produces a warning in the activity log. David skips that contributor or batch and keeps working on other candidates. Shared rate or access limits stop discovery for the run. Any queued issues still need to pass the usual GitHub eligibility checks.

The dashboard and CLI use the same target engine. This example **starts a live run** aiming for ten distinct approvals. Python handles orchestration. No PR is published.

```powershell
& $python -B -m david run --target-patches 10 --provider agy --model gemini-4-hydrogen --effort low
```

Use `--no-discover-repos` or `--no-discover-contributors` to disable expansion. `--max-repos` caps evaluations. Use `--dry-run` for an offline preview of existing candidates only.

### Automatic discovery on Windows

In **Run settings**, enable **Discover new repositories** to consider source findings alongside issue reports. The normal queue gets first consideration. **Only use unseen repositories** starts a fresh sample, skipping saved jobs, queued projects and previous visits. Fresh runs use GitHub search across the selected languages and work even when the queue is empty. The target for fresh runs is the value of **Repositories to evaluate**. A short sample is reported as blocked.

David checks recent external merges and the repository's license, contribution policy, test layout and competing work. The **Screening** tab shows holds and model decisions. A source finding refers to the file and symbol at a pinned commit. It may turn out to be correct behavior. The offline engineer must still reproduce an observable failure through the universal runner before editing the implementation. Approved patches stay local.

David also checks tests for missing boundary cases. For example, a test named for a trailing comma might pass a well-formed object. A name mismatch is only a lead. The investigator must show that a public call violates an established requirement.

Before automatic model review, David traces nearby argument assignments and guards in observed callers. It retains uncertain public paths and explicit reports. It checks the unmodified tests on the pinned revision through the offline runner. Python, Node and Java use the related test file. Go, Rust and CMake use the existing full test plan. Each target runs once per project scan, with a 45-second test budget (120 seconds for cold Go builds) and at most two simultaneous snapshots. Results describe baseline compatibility only. Verification still requires a reproduced failure and a clean replay.

If a helper experiment fails but investigation requests a caller-level probe, David requires a separate control and regression before editing. If the plan names an indexed caller, both generated files must contain a direct call to that same entry point. This lexical check can miss aliases and dynamic dispatch. It does not prove runtime reachability on its own.

Automatic screening compares function documentation and named README or API references with the implementation, possible callers and nearby test assertions at the same commit. It can propose a new boundary or error-handling check even without an issue. These matches are lexical. The investigator checks exceptions, caller validation and conflicting tests before spending an engineering attempt. An apparent discrepancy still needs a failing regression.

An **EXPERIMENT** starts with a quoted requirement and a direct test. David can compile simple Python empty-string examples from literals. For other supported cases the screening model may draft up to two test pairs per batch using the selected runtime's test conventions. David rechecks eligibility and the source revision before running anything. It runs a known-good control and then a separate regression through the offline runner. Only a failure with the predicted assertion and an independently confirmed cause can reach editing. The local job directory retains the pair in `experiment.json` alongside test evidence.

After the initial assessment David can make up to two follow-ups per lead. It can request a literal search of source, callers, tests or documentation at the same revision. It can also propose a controlled experiment. The controller runs a valid input first and then checks for the predicted regression failure. Only the regression enters the patch. Verification replays it and compares existing tests on both revisions before independent review.

David stops a disproved lead, defers inconclusive evidence and records unavailable dependencies as blocked. The journal preserves model responses and usage. Evidence requests share a 40,000 reported-token threshold per lead with the initial diagnosis. Before asking for another assessment David reserves three sessions and 45,000 tokens for regression, implementation and review. A controlled experiment replaces the regression drafting session.

A review batch aims for six independent findings, three reports and one experiment on recently changed code. Other eligible leads can use empty slots. Review calls share the run's ledger with engineering. Discovery normally uses up to 20% of the token target and may extend to 30% for stronger evidence. The controller reserves four calls and up to 60,000 remaining tokens for a complete attempt. Usage is checked between calls, so the final call can overshoot. An unconfirmed call blocks further spending.

For a live comparison, set one patch, 50 repositories, all six runtimes and fresh repositories. Start three batches. Include failed batches when dividing total reported tokens by distinct verified and approved patches. With zero approved patches the cost per approval is undefined. The target is two successful batches, at least one independently discovered bug and a cost below 200,000 tokens per approval.

The Windows CLI can start the same fresh sample with `python -B -m david run --target-patches 1 --fresh-repos --max-repos 50 --runtime auto --no-discover-contributors`. This consumes live provider quota and updates local discovery state.

### Try one assignment manually

The original `--limit` command caps eligible issues attempted. You can run discovery and evaluation separately.

```powershell
& $python -B -m discovery.find_repos
& $python -B -m evaluate.evaluate_repos --batch-size 1
& $python -B -m david run --dry-run --limit 1
```

If the preview shows a suitable job and its runtime is ready, the next command uses live model quota. It allows one initial engineering attempt and one repair.

```powershell
& $python -B -m david run --limit 1 --repairs 1 --provider agy --model gemini-4-hydrogen --effort low --review-model gpt-6.3-astra --review-effort medium
& $python -B -m david status
```

Inspect `changes.patch`, `verification.json` and `review.json` in the reported directory under `workspace/engineering/`. Keep local run directories private. Use public project data only. Selected source excerpts, issue text and tool output can reach the configured providers.

## Opportunity discovery

Use the standalone scanner to compare work across C/C++, Go, Java, JavaScript/TypeScript, PHP, Python and Rust. It reads the existing `repos.md` queue, including processed projects. Each scan gives priority to repositories least recently scanned. It never changes queue flags, engineering jobs or evaluation reports.

```powershell
# Offline. Print the last scan or a previous snapshot.
python -m david opportunities
python -m david opportunities --show 1 --json

# Live GitHub reads and temporary public source clones. No model calls.
python -m david opportunities --scan 10

# Optional review. Replace MODEL_ID with a supported small Codex model.
python -m david opportunities --scan 50 --model MODEL_ID --max-tokens 20000 --progress
# Refresh the same repositories as scan 5, if all are still in the queue.
python -m david opportunities --scan 50 --same-as 5 --model MODEL_ID --max-tokens 20000 --progress
python -m david opportunities --resume 2
```

Use the ID printed for your scan when resuming. By default, resume continues the review of saved leads using the original model and remaining discovery budget. Open **Discovery** in the dashboard and refresh after a scan. The shortlist shows the evidence, proposed check, score breakdown, estimated difficulty and review verdict.

### From discovery to a local patch

Opt in with `--engineer` on a new scan or a saved review. These commands consume model quota. The second example uses the saved shortlist and rechecks live evidence for each selected lead.

```powershell
python -m david opportunities --scan 50 --same-as 9 --model MODEL_ID --engineer --max-tokens 100000 --progress
python -m david opportunities --resume 10 --engineer --max-tokens 100000 --json
```

To investigate a specific observation in public source, pass a JSON object on standard input. Include `repo` (owner/name), `commit` (full SHA), `path`, `line` (one-based), `title`, `evidence` and `check` (expected behavior to verify). For example, in PowerShell

```powershell
Get-Content -Raw lead.json | python -m david opportunities --scan 1 --source-lead --model MODEL_ID --max-tokens 125000 --engineer
```

This supplies a candidate for screening. A reviewed patch stays local until published separately.

David investigates eligible `INVESTIGATE` verdicts, including leads without issue numbers. It refreshes policy, competing work and source evidence, checks the commit and asks for a root cause, observable failure and regression plan. Changed evidence requires a fresh scan. Features and unmeasured optimizations do not qualify as correctness fixes.

The Windows controller stages an inert archive under `Documents/OpenSource/repos` and invokes `Documents/OpenSource/infra/docker/run-project.ps1` with the selected environment. Dependencies must be available offline. Each verification step uses a fresh snapshot. A predicted assertion failure must reproduce before the model proposes a source edit. Independent verification reruns the regression and compares the full suite on both sides, including test identities, failures and skips. The full run must discover the regression and preserve existing coverage. A separate reviewer checks verified patches. Benchmark artifacts remain local.

| Environment | Supported automatic test layout |
| --- | --- |
| Python | pytest with existing related tests |
| Go | Root Go module with a related package test, using `go test -json` |
| Node.js / TypeScript | Node 24 built-in `node:test`, including directly executable TypeScript |
| Rust | Root Cargo library with existing integration tests in `tests/`, using offline Cargo |
| C / C++ | CMake and Ninja with CTest that automatically registers a new regression source |
| Java | Standalone JDK assertion tests with `main` in `src/test/java/**/*Test.java` and sources in `src/main/java` |

Frameworks needing other runners, generated test registration, unavailable dependencies or unsupported layouts require separate plans. The controller never installs dependencies or runs tests on the host.

### Windows dependency bundles

On Windows, automatic batches with `--deps auto` can prepare dependencies before model review. Use `--deps none` to skip registry requests during screening. The controller reads static manifests from the pinned archive. A separate non-root, read-only Python container receives a bounded JSON request on stdin with no mounts. Its HTTPS client restricts destinations to fixed public registry routes, checks TLS and public IPv4 addresses and rejects redirects except for a single signed Go proxy ZIP storage hop. This is an application-level allowlist. The existing test runner always has networking disabled.

| Runtime | Supported public inputs |
| --- | --- |
| Go | Root go.mod requirements with complete go.sum module and archive hashes. Vendored modules stay local. |
| Python | Static requirements and supported pyproject/TOX declarations, PyPI binary wheels only. Greedy resolution rejects conflicts. |
| Node | npm lock v2 or v3 with public SHA-512 tarballs. Offline npm ci disables lifecycle scripts. |
| Rust | crates.io packages with Cargo.lock checksums, prepared as a local directory source. |
| Java | Direct literal Maven or Gradle coordinates with Maven Central SHA-256 sidecars on the javac classpath. No wrapper execution or transitive Maven resolution. |
| C/C++ | CMake FetchContent archive URLs for pinned nlohmann/json 3.11.3 or 3.12.0 and GoogleTest 1.18.0. |

Only the controller writes ignored bundles under `workspace/engineering/registry`. The cache key includes the worker, revision and coordinates. David checks the SHA-256 on reuse and requires the screening digest again at reproduction and independent verification. The runner unpacks each bundle inside temporary storage. The fetcher limits requests to 160 coordinates, 32 MiB per artifact (48 MiB for Go ZIP files) and 96 MiB aggregate. Unsupported dependency graphs, absent hashes and registry errors can defer projects. A successful download alone never establishes a runnable baseline. Existing framework and test-layout requirements still apply.

See `workspace/benchmarks/scan-ID/report.json` for dispositions, evidence directories and totals. The default limits are 12 combined model sessions, 3 implementation calls and 20,000 reported tokens. Raise `--max-tokens` for larger investigations. Limits apply between calls. Resume reuses matching completed calls and stops on unknown usage. Tokens per verified patch include discovery, investigation, failed attempts and review. Cached verdicts add no new usage. With zero verified patches or missing usage the rate is unavailable. Approval is counted separately.

### How leads qualify

David screens the 30 most recently updated open issues, inspects up to six matching discussions, and checks linked fixes and 30 recently updated open or merged PRs. It defers uncertain licenses and projects whose contribution guide mentions model assistance. Review the current upstream policy and competing work before acting. These checks can miss older PRs or restrictions elsewhere.

Discovery checks maintainer duplicate declarations, similar reports inside the 30-issue sample, timeline references and PR mentions. It also searches for up to two distinctive implementation symbols per repository, with ten results per search. A single additional query checks up to 16 candidate PRs in the upstream repository, including their state, closing links and up to 50 changed paths per PR. The dashboard shows the decisions under Prior work.

Linked fixes, assignments, competing implementations, possible partial fixes and incomplete evidence keep their holds. Drafts and open PRs without activity for 90 days are never presumed abandoned. Closed unmerged attempts are historical. For independent performance and TODO leads, an older merged edit to the same function may have a different purpose. When complete file evidence and the PR description support that distinction, David displays the reference as context and preserves the cached assessment. This screening cannot establish semantic equivalence or guarantee that no other fix exists.

David skips repositories whose reported GitHub disk usage exceeds 100 MiB before fetching source. Independent discovery still samples up to 12 implementation files and their first 480 lines at a pinned commit. It looks for TODOs, repeated conditions and possible performance costs such as rebuilding strings inside loops. Pattern matches and test filenames are clues. No benchmark or test runs during discovery.

For issue reports David indexes declarations across the pinned tree, prioritizing files with issue references and interleaving related implementation and test paths. Index limits are 2,400 paths, 16 MiB of source and 400,000 lines per project. The bare clone requests blobs up to 600,000 bytes. Git batch reads disable lazy fetching. The index excludes generated, binary and ignored files. The ignored `workspace/opportunities/indexes` directory holds one replaceable declaration index per repository, keyed by commit and indexed paths. A new scan still checks GitHub and reads the pinned source.

Stack locations, matching string literals and named symbols can identify functions beyond the independent sample. Tied matches remain unresolved. The review card includes bounded source context, a confidence label and possible callers, callees and tests. These are lexical matches, so overloaded functions, nested declarations and dynamic dispatch need manual confirmation. The matching stage makes no model calls.

Issue matching looks for declarations, uses path and identifier hints, and leaves tied matches unresolved. Common names such as `Start` require a direct reference and matching component or path. For distinctive identical titles or closely matching reports with corroborating body text, David flags duplicates. A report with a linked open or merged fix takes precedence so a second report cannot bypass that hold.

David checks unassigned bug reports with failure examples first when choosing the six discussions. Before model review, a lead needs a concrete request or observable cost, a source location and a proposed check. Incomplete and held leads remain visible in the scan history.

David pools the full scan and prioritizes named implementation matches with failure or reproduction evidence, followed by reproducible-looking failures and independent correctness findings, then other bug reports. These signals do not prove a bug. Other supported leads follow. Generic calls near loops remain visible but are deferred from review. Performance leads need measurements or a specific source pattern such as repeated regex compilation or slicing before unpacking.

Within each priority tier, scores estimate evidence (25), impact (25), scope (20), demand (20) and testability (10). Equal scores rotate across repositories. Each group of ten reserves two places for independent findings within the best remaining tier. Runtime support does not affect ranking. The dashboard and JSON show ranking reasons.

### Review budget

Shortlist review runs in an isolated read-only Codex session with a short, fixed classification role. Only the role is written to the temporary model instructions file. Evidence stays in the untrusted input. Other evaluation and engineering roles are unchanged. A role change invalidates cached assessments.

The JSON field `batch_usage` lists each batch's David prompt size in UTF-8 bytes (excluding the output schema and CLI context) and available provider token counts. Earlier batches without details show `null`. The budget counts input plus output once, including any cached input and reasoning already in those totals.

Each scan shortlists up to 20 leads and allows at most two calls of ten leads each. The review sends selected public excerpts to the configured model. Each prompt is limited to 16,000 UTF-8 bytes. David defers a lead that does not fit and tries smaller ones, without trimming evidence. Unreviewed leads stay visible. Use `--progress` for counts on stderr and `--json` for detailed results including leads and repositories per batch. Reported tokens are checked between calls, so the last call can exceed the threshold. Missing usage or an interrupted call blocks further calls for that scan. An assessment can be reused when the model, prompt, verdict schema and evidence match. The latest results and earlier snapshots live in the ignored `workspace/opportunities/state.sqlite3`.

Tokens per new `INVESTIGATE` verdict measure model recommendations, not confirmed fixes. To compare ranking quality, replay the same pre-change sources and count independently useful leads in the top ten. Keep closed duplicates and rejected proposals in the sample. Check that repeat scans reuse unchanged reviews.

## Model selection

| Role | Selection | Example |
| --- | --- | --- |
| Issue evaluation | Codex via `david run --evaluate N --evaluation-model ID` or standalone `evaluate.evaluate_repos --model ID` | `gpt-6.2-sol` |
| Engineering | Antigravity via `--provider agy --model FAMILY --effort LEVEL` | `gemini-4-hydrogen` with `low`, `medium`, `high` or `xhigh` when available |
| Engineering | GitHub Copilot via `--provider copilot --model ID` | A named model from the account catalog, or `auto` if offered |
| Independent review | Codex via `--review-model ID --review-effort LEVEL` | `gpt-6.3-astra` at `medium` in the measured run |

Evaluation and review default to your configured Codex model. You can choose them independently from [available Codex models](https://developers.openai.com/codex/models/), including `gpt-6.1-terra`, `gpt-6.2-sol` and `gpt-6.3-astra` where offered. David accepts review effort values of `low`, `medium` (default), `high` and `xhigh`. Your model and plan determine which work.

The orchestrator defaults to Hydrogen Low when no engineering configuration or model selection is supplied. Check the available engineering models without sending a task.

```powershell
& $python -B -m engineering.agent --provider agy --list-models
& $python -B -m engineering.agent --provider agy --model gemini-4-hydrogen --effort low --check-model
# For Copilot, install the matching SDK runtime, then list account choices.
& $python -m copilot download-runtime
& $python -B -m engineering.agent --provider copilot --list-models
```

Save an engineering default in the Git-ignored `engineering.local.toml`. Command-line flags override it for a single run.

```toml
[engineering]
provider = "agy"
model = "gemini-4-hydrogen"
effort = "low"
```

## Engineering decisions

- **Executing unfamiliar code.** The [Docker sandbox](engineering/sandbox.py) runs as a non-root user with no network or host bind mounts, a read-only root filesystem, two CPUs, 2 GiB of memory and 128 processes. Python controls Git, credentials and Docker. The engineer gets five operations for listing, reading, editing, running commands and inspecting the diff.
- **Installing dependencies offline.** Separate networked resolvers fetch Python wheels or Composer packages without the checkout. David reads static Python dependencies from project metadata, supported requirements files and the default `[testenv]` dependencies in `tox.ini`, including one level of shared dependency lists. It never runs tox commands. The sandbox installs from the resulting bundle and loads native libraries from its disposable `/build` directory. PostgreSQL 17 is opt-in via `--postgres` and uses a private Unix socket.
- **Detecting misleading test results.** Generated pytest plans give each subtest a separate identity so that JUnit can report its outcome. For a remaining pytest 9 subtest count mismatch, [preflight](engineering/preflight.py) can retry once with pytest 8.4.2 if project constraints allow it. Incomplete evidence blocks verification.
- **Preventing repeated spend.** [SQLite checkpoints](orchestration/state.py) let interrupted runs reuse completed calls with matching inputs. By default each invocation allows three new engineering attempts and 12 model sessions. The controller checks the 500,000 reported-token threshold between calls. Override these with `--max-attempts`, `--max-calls` and `--max-tokens`. A final call can cross the threshold.

The [Dockerfiles](workspace/docker) cover Python, PHP, Node.js, Go, Rust, Java and C++. The legacy non-Windows planner covers Python and PHP. The Windows universal runner uses the six environments listed above. Target runs defer repositories whose primary language is unsupported and select issues citing implementation files in a single supported runtime. Previously evaluated mixed-language projects can use the runtime identified by the cited files. Deferred repositories remain in the queue for future support and do not consume the evaluation budget. All seven runtimes can use local plans through the engineering CLI. See [manual verification plans](engineering/manual-plans.md) for commands and reporting requirements by language. To include Docker integration tests, build all [runtime images](engineering/sandbox.py) and the [PostgreSQL image](engineering/postgres.py), then run the suite again with `$env:DAVID_DOCKER_TEST = '1'`.

## Roadmap

- Run the ten-contribution benchmark across different projects and publish anonymized usage, failures and review outcomes.
- Recheck issue availability, upstream changes and contribution policies immediately before publication. Generate a draft PR with reproduction steps and test evidence for human approval. Never auto-merge.
- Extend automatic dependency setup and test planning to the remaining five runtimes.
- Build on the existing SQLite journal to track review effort, maintainer feedback and merge rates across runs.
