#!/usr/bin/env bash
# Runs only inside a disposable universal runner. No repository commands in the protocol.
set -euo pipefail
export LC_ALL=C
input=${1:-/workspace}
work=${2:-/build}
mkdir "$work/tree"
cd "$work/tree"
tar --no-same-owner --no-same-permissions -xf "$input/source.tar"
mapfile -t args < "$input/plan"
runtime=${args[0]}
stage=${args[1]}
testfile=${args[2]}
seconds=${args[3]}
i=0
while read -r path digest; do
    [[ "$path" =~ ^[a-zA-Z0-9_][a-zA-Z0-9_./-]*$ && "$(realpath -m -- "$path")" == "$PWD/$path" ]]
    if [[ "$digest" == new ]]; then
        [[ ! -e "$path" && ! -L "$path" ]]
    else
        [[ -f "$path" && "$(sha256sum < "$path")" == "$digest  -" ]]
    fi
    cat "$input/edit$i" > "$path"
    ((i+=1))
done < "$input/edits"

report="$work/results"
log="$work/log"
: > "$report"
: > "$log"
run_suite() {
    java_cp="$work/classes"
    cmake_flags=()
    if [[ -f "$input/deps.tar" ]]; then
        mkdir "$work/deps"
        tar --no-same-owner --no-same-permissions -xf "$input/deps.tar" -C "$work/deps"
        case "$runtime" in
        go)
            mkdir -p "$GOMODCACHE/cache"
            mv "$work/deps/go" "$GOMODCACHE/cache/download"
            ;;
        node)
            # Do not load the project's .npmrc when preparing the offline npm cache.
            (cd "$work" && npm cache add --offline --ignore-scripts --no-audit "$work"/deps/npm/*.tgz)
            npm ci --offline --ignore-scripts --no-audit --no-fund
            ;;
        rust)
            mkdir "$work/vendor"
            for crate in "$work"/deps/rust/*.crate; do
                name=$(basename "$crate" .crate)
                mkdir "$work/vendor/$name"
                tar -xzf "$crate" --strip-components=1 --no-same-owner --no-same-permissions -C "$work/vendor/$name"
                cp --remove-destination "$work/deps/rust/$name.json" "$work/vendor/$name/.cargo-checksum.json"
            done
            mkdir -p "$CARGO_HOME"
            printf '%s\n' '[source.crates-io]' 'replace-with = "david"' '[source.david]' \
                "directory = \"$work/vendor\"" > "$CARGO_HOME/config.toml"
            ;;
        java) java_cp="$java_cp:$work/deps/java/*" ;;
        cpp)
            cmake_flags+=(-DFETCHCONTENT_FULLY_DISCONNECTED=ON)
            for src in "$work"/deps/cpp/*.tgz; do
                name=$(basename "$src" .tgz)
                mkdir "$work/deps/$name"
                tar -xzf "$src" --strip-components=1 --no-same-owner --no-same-permissions -C "$work/deps/$name"
                cmake_flags+=("-DFETCHCONTENT_SOURCE_DIR_$name=$work/deps/$name")
            done
            ;;
        esac
    fi
    case "$runtime" in
    node)
        targets=()
        if [[ "$stage" == regression ]]; then targets=("$testfile"); fi
        # JUnit alone hides module-load errors behind a generic file-level failure.
        node --test --test-reporter=junit --test-reporter-destination="$report" \
            --test-reporter=spec --test-reporter-destination=stderr "${targets[@]}"
        ;;
    go)
        export GOTOOLCHAIN=local
        targets=(./...)
        if [[ "$stage" == regression ]]; then
            targets=(-run '^TestDavidRegression$' "./$(dirname "$testfile")")
        fi
        go test -json -count=1 "${targets[@]}" > "$report"
        ;;
    rust)
        flags=(--offline --no-fail-fast)
        if [[ -f Cargo.lock ]]; then flags+=(--locked); fi
        if [[ "$stage" == regression ]]; then flags+=(--test david_regression); fi
        cargo test "${flags[@]}" -- --test-threads=1 > "$report" 2>&1
        ;;
    cpp)
        cmake -S . -B "$work/out" -G Ninja -DBUILD_TESTING=ON "${cmake_flags[@]}" || return 125
        cmake --build "$work/out" --parallel 2 || return 125
        flags=()
        if [[ "$stage" == regression ]]; then flags=(-R '(^|[./:_-])[Dd]avid_?[Rr]egression([./:_-]|$)'); fi
        ctest --test-dir "$work/out" --no-tests=error --output-junit "$report" "${flags[@]}"
        ;;
    java)
        mapfile -d '' -t sources < <(find src/main/java src/test/java -type f -name '*.java' -print0)
        javac -cp "$java_cp" -proc:none -encoding UTF-8 -d "$work/classes" "${sources[@]}" || return 125
        result=0
        for file in "${sources[@]}"; do
            [[ "$file" == src/test/java/*Test.java ]] || continue
            [[ "$stage" == full || "$file" == "$testfile" ]] || continue
            name=${file#src/test/java/}
            name=${name%.java}
            name=${name//\//.}
            [[ "$name" =~ ^[a-zA-Z_][a-zA-Z0-9_.]*$ ]] || return 125
            rc=0
            java -ea -cp "$java_cp" "$name" > "$work/java-output" 2>&1 || rc=$?
            if ((rc)); then result=1; fi
            printf '%s %s %s\n' "$name" "$rc" "$(tail -c 4096 "$work/java-output" | base64 -w0)" >> "$report"
        done
        return "$result"
        ;;
    *) return 125 ;;
    esac
}
export runtime stage testfile report work input
export -f run_suite
rc=0
timeout -k 3 "$seconds" bash -euo pipefail -c run_suite </dev/null > "$log" 2>&1 || rc=$?
[[ -f "$report" && ! -L "$report" && "$(stat -c %s "$report")" -le 4194304 ]]
printf 'DAVID_NATIVE %s ' "$rc"
base64 -w0 "$report"
printf ' '
tail -c 1600 "$log" | base64 -w0
printf '\n'
