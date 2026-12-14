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
source bytes. Git history, submodules, LFS downloads and database services are
excluded. Dependency preparation is opt-in.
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

## Tests

```powershell
py -B -m unittest engineering.test_sandbox engineering.test_tools
$env:DAVID_DOCKER_TEST = '1'
py -B -m unittest engineering.test_sandbox engineering.test_tools
```

The second run includes disposable offline fixtures for all seven images.
