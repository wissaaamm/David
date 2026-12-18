# Manual verification plans

David has Docker runtimes for Python, PHP, Node.js, Go, Rust, Java and C++. It generates plans automatically for Python and PHP. All seven runtimes accept local JSON plans through the engineering CLI. The dashboard currently uses automatic plans.

## Start with the project’s test suite

Read the project’s CI configuration at the commit you want to fix. Choose one new regression file, an existing focused suite and the normal full suite. Check that the full suite discovers your new test through the project’s existing conventions.

Build the matching image using the tag in [David’s image list](sandbox.py). The sandbox runs offline. Python's pip profile and PHP's Composer profiles can prepare dependencies. For the other runtimes, use a project with dependencies already available offline. Any extra runner or adapter in these examples must be trusted and available inside the image or already present in the pinned checkout.

## Create a local plan

Use one JSON object. The per-language examples below supply the test commands. Use repo-relative paths with forward slashes. Replace the example repository, SHA, files, and failure text with values from your case.

```json
{
  "repository": "owner/project",
  "commit": "0123456789abcdef0123456789abcdef01234567",
  "runtime": "go",
  "sources": ["calc/calc.go"],
  "test": "calc/david_regression_test.go",
  "expected_failure": "expected sum of 2",
  "regression": ["sh", "-ec", "test -f \"$1\"; exec gotestsum --junitfile \"$2\" -- -count=1 -run '^TestDavidRegression$' ./calc", "david", "calc/david_regression_test.go", "{junit}"],
  "targeted": ["gotestsum", "--junitfile", "{junit}", "--", "-count=1", "./calc"],
  "full": ["gotestsum", "--junitfile", "{junit}", "--", "-count=1", "./..."]
}
```

- List only existing implementation files under `sources`. The `test` path must name a new file and appear as a separate argument in `regression`.
- Each test command needs exactly one `{junit}` placeholder. David replaces it with a temporary report path. Write one UTF-8 report with test cases inside suites, stable test identities and the original assertion text in the `<failure>` element or its `message` attribute.
- Match `expected_failure` to a distinctive substring of that assertion. A missing tool, build failure or empty test report prevents verification.
- Test commands must exit 0 with passing or skipped cases and 1 when tests fail or error. If a runner uses another status for test failures, adapt that status after checking its report. Preserve setup and execution errors.
- `targeted` exercises existing tests in the affected area and is required for preflight outside Python and PHP. `full` must include the existing tests and discover the new regression after the patch. A plan without `full` can only receive a partial result.

The verifier runs the new test on the original source first, then checks the fixed source in a fresh container. It compares individual existing test results before and after the fix.

## Recipes by runtime

Replace the three command arrays and the paths in the example plan. The filenames, target names and filters below are examples. Use the same test runner and test identities in all three stages.

### Python (`python`)

Use pytest and name the regression so that pytest discovers it. Set `sources` to the existing Python files and `test` to `tests/test_david_regression.py`. [pytest XML output](https://docs.pytest.org/en/stable/how-to/output.html#creating-junitxml-format-files)

```json
{
  "regression": ["python", "-m", "pytest", "-q", "tests/test_david_regression.py", "--junitxml={junit}"],
  "targeted": ["python", "-m", "pytest", "-q", "tests/test_calc.py", "--junitxml={junit}"],
  "full": ["python", "-m", "pytest", "-q", "--junitxml={junit}"]
}
```

### PHP (`php`)

For a Composer project with PHPUnit, use its normal test configuration and a new `tests/DavidRegressionTest.php` file. [PHPUnit command options](https://docs.phpunit.de/en/12.5/textui.html)

```json
{
  "regression": ["php", "vendor/bin/phpunit", "--log-junit", "{junit}", "tests/DavidRegressionTest.php"],
  "targeted": ["php", "vendor/bin/phpunit", "--log-junit", "{junit}", "tests/CalcTest.php"],
  "full": ["php", "vendor/bin/phpunit", "--log-junit", "{junit}"]
}
```

### Node.js (`node`)

For a repository that uses Vitest, use its installed binary and normal discovery. This example assumes Vitest and its dependencies are available in the container. Check the report structure with David before using a different reporter. Some reporters place individual cases directly under `<testsuites>` and need a converter that wraps them in a `<testsuite>`. [Vitest JUnit reporter](https://vitest.dev/guide/reporters.html#junit-reporter)

```json
{
  "regression": ["node_modules/.bin/vitest", "run", "--reporter=junit", "--outputFile={junit}", "test/david-regression.test.js"],
  "targeted": ["node_modules/.bin/vitest", "run", "--reporter=junit", "--outputFile={junit}", "test/calc.test.js"],
  "full": ["node_modules/.bin/vitest", "run", "--reporter=junit", "--outputFile={junit}"]
}
```

### Go (`go`)

Use the full JSON example above. It assumes a module with a `calc` package and `gotestsum` on the image’s PATH. The regression command checks that the named file exists and then runs the new test by name within the package. Using the package in all three stages keeps JUnit test identities consistent. Keep dependencies available offline, for example through a checked-in `vendor/` directory. [gotestsum JUnit reporting](https://github.com/gotestyourself/gotestsum#readme)

### Rust (`rust`)

Use a Cargo integration test such as `tests/david_regression.rs`. This example assumes Cargo Nextest is installed and the repository has a `david` profile with JUnit output enabled at `target/nextest/david/junit.xml`. Adjust the report path for the project's actual target directory and profile. Confirm the expected assertion appears inside the report’s failure element. [Nextest JUnit configuration](https://nexte.st/docs/machine-readable/junit/)

```json
{
  "regression": ["sh", "-ec", "test -f \"$1\"; status=0; cargo nextest run --offline --no-fail-fast --profile david --test david_regression || status=$?; cp target/nextest/david/junit.xml \"$2\"; if [ \"$status\" -eq 100 ]; then status=1; fi; exit \"$status\"", "david", "tests/david_regression.rs", "{junit}"],
  "targeted": ["sh", "-ec", "status=0; cargo nextest run --offline --no-fail-fast --profile david --test calc || status=$?; cp target/nextest/david/junit.xml \"$1\"; if [ \"$status\" -eq 100 ]; then status=1; fi; exit \"$status\"", "david", "{junit}"],
  "full": ["sh", "-ec", "status=0; cargo nextest run --offline --no-fail-fast --profile david || status=$?; cp target/nextest/david/junit.xml \"$1\"; if [ \"$status\" -eq 100 ]; then status=1; fi; exit \"$status\"", "david", "{junit}"]
}
```

The wrapper maps Nextest’s test-failure status (100) to 1 after copying the report. Ensure the full runner also covers any required suites it does not discover, such as doctests. [Nextest exit codes](https://nexte.st/rustdoc/src/nextest_metadata/exit_codes.rs)

### Java (`java`)

For Maven with Surefire, use a new automatically discovered test such as `src/test/java/example/DavidRegressionTest.java`. Maven, the test dependencies and the report adapter must be available offline. Surefire writes one XML file per test class. For the example below, provide a trusted adapter at `/opt/david/maven-junit` that takes the report path first and passes the remaining arguments to `mvn -o test`. It collects fresh `TEST-*.xml` files from the run, combines their `<testsuite>` elements into one `<testsuites>` document, and reports missing suites and build failures as execution errors. A project with multiple modules must include reports from all selected modules. [Surefire test selection](https://maven.apache.org/surefire/maven-surefire-plugin/examples/single-test.html) · [Surefire XML reports](https://maven.apache.org/surefire/maven-surefire-plugin/)

```json
{
  "regression": ["sh", "-ec", "test -f \"$1\"; exec /opt/david/maven-junit \"$2\" -Dtest=DavidRegressionTest", "david", "src/test/java/example/DavidRegressionTest.java", "{junit}"],
  "targeted": ["/opt/david/maven-junit", "{junit}", "-Dtest=CalcTest"],
  "full": ["/opt/david/maven-junit", "{junit}"]
}
```

### C++ (`cpp`)

For a CMake project whose `calc_tests` binary uses GoogleTest and automatically includes the new `tests/david_regression.cpp` file, build outside the source tree. Match the target, binary path and filters to the project. This single-binary example assumes `calc_tests` contains the full suite. For multiple test binaries, collect and combine their reports or use the project’s existing CTest setup and adapt its report and exit status as needed. [GoogleTest XML reporting](https://google.github.io/googletest/advanced.html#generating-an-xml-report) · [CTest JUnit output](https://cmake.org/cmake/help/v3.28/manual/ctest.1.html#cmdoption-ctest-output-junit)

```json
{
  "regression": ["sh", "-ec", "test -f \"$1\"; cmake -S . -B /build && cmake --build /build --target calc_tests && exec /build/calc_tests --gtest_filter='DavidRegression.*' --gtest_output=xml:\"$2\"", "david", "tests/david_regression.cpp", "{junit}"],
  "targeted": ["sh", "-ec", "cmake -S . -B /build && cmake --build /build --target calc_tests && exec /build/calc_tests --gtest_filter='CalcTest.*' --gtest_output=xml:\"$1\"", "david", "{junit}"],
  "full": ["sh", "-ec", "cmake -S . -B /build && cmake --build /build --target calc_tests && exec /build/calc_tests --gtest_output=xml:\"$1\"", "david", "{junit}"]
}
```

## Preflight and run

Set `$repo`, `$sha` and `$runtime` to the pinned values in your plan. This PowerShell command runs the existing targeted tests without calling a model. Use the same dependency settings in preflight and engineering, such as `--deps composer` for PHP or `--deps none` for a self-contained project.

```powershell
$python = '.\.venv\Scripts\python.exe'
& $python -B -m engineering.preflight --repo $repo --commit $sha --runtime $runtime --plan .\workspace\manual-plan.json
```

When preflight reports `READY`, the following command uses live model quota. Pick an available reviewer model or use your Codex configuration.

```powershell
$task = 'Fix the observed incorrect result and add the regression test specified in the plan.'
& $python -B -m engineering.agent --repo $repo --commit $sha --runtime $runtime `
    --task $task --verify-plan .\workspace\manual-plan.json `
    --provider agy --model gemini-4-hydrogen --effort low --review
```

To check a patch you already have, use `engineering.verify --plan ... --patch ...` with the same repository, commit, runtime and dependencies. David saves verification details under `workspace/engineering/`.
