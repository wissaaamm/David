#!/usr/bin/env bash
# Synthetic offline fixtures for tests of the universal runner. Run only inside its container.
set -euo pipefail
runtime=$1
root=/build/fixture
mkdir -p "$root"/{source,input}
cd "$root/source"
case "$runtime" in
go)
    file=inc.go
    testfile=david_regression_test.go
    printf 'module example.org/count\n\ngo 1.22\n' > go.mod
    printf 'package count\nfunc Inc(x int) int {return x + 0}\n' > "$file"
    printf 'package count\nimport "testing"\nfunc TestExisting(t *testing.T){if Inc(1)<1 {t.Fatal("bad")}}\n' > inc_test.go
    printf 'package count\nimport "testing"\nfunc TestDavidRegression(t *testing.T){if v:=Inc(1);v!=2 {t.Fatalf("got %%d want 2",v)}}\n' > "$root/input/edit0"
    ;;
node)
    file=inc.ts
    testfile=david-regression.test.ts
    echo '{"type":"module"}' > package.json
    echo 'export const inc = (x: number) => x + 0;' > "$file"
    echo "import test from 'node:test'; import assert from 'node:assert/strict'; import {inc} from './inc.ts';" > inc.test.ts
    cp inc.test.ts "$root/input/edit0"
    echo "test('existing',()=>assert.ok(inc(1)>0));" >> inc.test.ts
    echo "test('increments',()=>assert.equal(inc(1),2,'got '+inc(1)+' want 2'));" >> "$root/input/edit0"
    ;;
rust)
    file=src/lib.rs
    testfile=tests/david_regression.rs
    mkdir src tests
    printf '[package]\nname="count"\nversion="0.1.0"\nedition="2021"\n' > Cargo.toml
    echo 'pub fn inc(x: i32) -> i32 { x + 0 }' > "$file"
    echo '#[test] fn existing() {assert!(count::inc(1)>0);}' > tests/count.rs
    echo '#[test] fn increments() {assert_eq!(count::inc(1),2,"got {} want 2",count::inc(1));}' > "$root/input/edit0"
    ;;
java)
    file=src/main/java/Count.java
    testfile=src/test/java/DavidRegressionTest.java
    mkdir -p src/{main,test}/java
    echo 'public class Count { public static int inc(int x){return x + 0;} }' > "$file"
    echo 'public class CountTest {public static void main(String[] a){assert Count.inc(1)>0;}}' > src/test/java/CountTest.java
    echo 'public class DavidRegressionTest {public static void main(String[] a){assert Count.inc(1)==2 : "got "+Count.inc(1)+" want 2";}}' > "$root/input/edit0"
    ;;
cpp)
    file=inc.hpp
    testfile=tests/david_regression.cpp
    mkdir tests
    echo 'inline int inc(int x){return x + 0;}' > "$file"
    printf '#include "../inc.hpp"\nint main(){return inc(1)<1;}\n' > tests/existing.cpp
    printf '#include "../inc.hpp"\n#include <cstdio>\nint main(){if(inc(1)==2)return 0;printf("got %%d want 2\\n",inc(1));return 1;}\n' > "$root/input/edit0"
    cat > CMakeLists.txt <<'EOF'
cmake_minimum_required(VERSION 3.16)
project(count CXX)
include(CTest)
file(GLOB tests tests/*.cpp)
foreach(path IN LISTS tests)
    get_filename_component(name "${path}" NAME_WE)
    add_executable(${name} "${path}")
    add_test(NAME ${name} COMMAND ${name})
endforeach()
EOF
    ;;
*) exit 2 ;;
esac
tar -cf "$root/input/source.tar" .
sed 's/x + 0/x + 1/' "$file" > "$root/input/edit1"
for side in before after baseline integrated; do
    work="$root/$side"
    mkdir "$work"
    stage=regression
    if [[ "$side" == baseline || "$side" == integrated ]]; then stage=full; fi
    printf '%s\n' "$runtime" "$stage" "$testfile" 75 > "$root/input/plan"
    : > "$root/input/edits"
    if [[ "$side" != baseline ]]; then echo "$testfile new" >> "$root/input/edits"; fi
    if [[ "$side" == after || "$side" == integrated ]]; then
        echo "$file $(sha256sum < "$file" | cut -c1-64)" >> "$root/input/edits"
    fi
    bash /workspace/engineering/native_check.sh "$root/input" "$work"
done
