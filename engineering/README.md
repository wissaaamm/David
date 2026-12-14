# Engineering sandbox

From David's root, with Docker Desktop running Linux containers and the images
installed locally, try a read-only check of the saved Laravel snapshot.

```powershell
py -B -m engineering.runner php laravel/framework 8f9cef6f7626f327433fee8ddf87f9c7f451c869 ls composer.json
```

The trusted controller selects the public GitHub repository, full commit SHA and
runtime (`cpp`, `go`, `java`, `node`, `php`, `python` or `rust`). It fetches into
a temporary bare repository in `workspace/repositories` and streams a Git archive
into the container. Git archive honors export attributes and excludes Git history.
Submodules, LFS downloads, dependencies and database services are not provisioned.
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

## Tests

```powershell
py -B -m unittest engineering.test_sandbox
$env:DAVID_DOCKER_TEST = '1'
py -B -m unittest engineering.test_sandbox
```

The second run includes disposable offline fixtures for all seven images.
