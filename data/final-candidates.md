# Final candidates

1 ready out of 3 inspected issues.

## READY · laravel/framework #54401

[Type Mismatch in Polymorphic Relationships When Using PostgreSQL](https://github.com/laravel/framework/issues/54401)

Commit `8f9cef6f7626f327433fee8ddf87f9c7f451c869` · high confidence · medium fix

**Assessment**

The pinned source and unit test show the eager-loading query shape reported in the issue. A relationship-level option addresses the mixed schema described in the discussion while preserving the existing integer path. The supplied fix proposals are closed.

**Expected behavior**

On PostgreSQL, a MorphMany relationship from an integer parent key to a VARCHAR morph ID should return matching rows when the relationship is configured to use string IDs. Other morph relationships on the same parent should retain their integer behavior.

**Actual behavior**

Eager loading can emit an unquoted integer list such as owner\_id IN \(1\) against a VARCHAR column. The issue reports PostgreSQL error SQLSTATE\[42883\], and the pinned morph unit test explicitly expects this integer-list SQL for the default integer parent.

**Likely root cause**

MorphOneOrMany delegates its ID constraints to HasOneOrMany. The eager path chooses the IN method from the parent model and its local key, without considering the related foreign key type. The direct relationship path passes the parent key through to the equality predicate, and the connection binds PHP integers as PDO::PARAM\_INT.

**Proposed fix**

Add an opt-in string morph ID setting to the relationship definition and make it available before the relation constructor builds its constraints. When enabled, bind the non-null parent key as a string for direct equality queries and use parameterized whereIn with string keys for eager loading. Preserve the morph type predicate, null handling, and the existing constraint paths for unconfigured relationships.

**Regression test plan**

Add a PostgreSQL integration test with an integer-keyed parent and two MorphMany relationships on it. Give one a VARCHAR morph ID and opt it into string IDs, and give the other an integer morph ID. Seed matching rows for both and a VARCHAR row with the same ID but a different morph type. Assert that both $parent-&gt;integrations\(\)-&gt;get\(\) and ParentModel::with\(&#x27;integrations&#x27;\)-&gt;findOrFail\($id\) return exactly the matching VARCHAR row. Also assert that eager loading the integer relationship still returns its matching row and retains the integer IN path covered by the existing unit test.

**Pinned source evidence**

- [src/Illuminate/Database/Eloquent/Relations/MorphOneOrMany.php](https://github.com/laravel/framework/blob/8f9cef6f7626f327433fee8ddf87f9c7f451c869/src/Illuminate/Database/Eloquent/Relations/MorphOneOrMany.php#L47-L68) — Direct and eager loading delegate ID filtering to HasOneOrMany and add the morph type predicate.
- [src/Illuminate/Database/Eloquent/Relations/HasOneOrMany.php](https://github.com/laravel/framework/blob/8f9cef6f7626f327433fee8ddf87f9c7f451c869/src/Illuminate/Database/Eloquent/Relations/HasOneOrMany.php#L90-L114) — The direct predicate uses the parent key value, while eager loading selects the IN method using the parent model and local key before applying it to the related foreign key.
- [src/Illuminate/Database/Eloquent/Relations/Relation.php](https://github.com/laravel/framework/blob/8f9cef6f7626f327433fee8ddf87f9c7f451c869/src/Illuminate/Database/Eloquent/Relations/Relation.php#L92-L108) — The relation constructor immediately builds the base constraints, so the option must be available during construction.
- [src/Illuminate/Database/Connection.php](https://github.com/laravel/framework/blob/8f9cef6f7626f327433fee8ddf87f9c7f451c869/src/Illuminate/Database/Connection.php#L741-L780) — Binding uses PDO::PARAM\_INT for PHP integers and PDO::PARAM\_STR for strings.
- [tests/Database/DatabaseEloquentMorphTest.php](https://github.com/laravel/framework/blob/8f9cef6f7626f327433fee8ddf87f9c7f451c869/tests/Database/DatabaseEloquentMorphTest.php#L52-L75) — The existing MorphMany assertions expect an integer equality binding and a literal IN \(1, 2\) for eager constraints.
- [tests/Integration/Database/EloquentMorphManyTest.php](https://github.com/laravel/framework/blob/8f9cef6f7626f327433fee8ddf87f9c7f451c869/tests/Integration/Database/EloquentMorphManyTest.php#L15-L30) — The existing MorphMany integration fixture uses an integer morph ID column, so the regression needs a separate VARCHAR fixture.

[Reproduction evidence in the issue discussion](https://github.com/laravel/framework/issues/54401)

## NEEDS_INVESTIGATION · grafana/grafana #139794

[Service account / token creation returns an untyped HTTP 500 on unique-constraint races instead of a typed 409 Conflict](https://github.com/grafana/grafana/issues/139794)

Commit `85057527ec3fc4e29c1daa86a79b36698613361e` · medium confidence · unknown fix

**Assessment**

The lower-level user and API-key insert paths are needed to identify where to translate the named constraints. The manager already places account creation and the optional creator permission grant inside InTransaction. The supplied excerpts do not establish whether managed-role writes participate in that transaction or whether the reported collision leaves an orphaned role. The related open PR covers team names.

**Expected behavior**

A confirmed duplicate service-account name or token name returns a typed client error with messageId serviceaccounts.ErrAlreadyExists or serviceaccounts.ErrTokenAlreadyExists, regardless of whether detection happens before or during insertion. The issue requests HTTP 409. Both existing error definitions use BadRequest \(HTTP 400\).

**Actual behavior**

The issue reports that concurrent same-name creates can yield one success and one generic HTTP 500. Both handlers have a 500 fallback, and the token store translates apikey.ErrDuplicate while passing other errors through.

**Likely root cause**

The excerpts show how an untyped insert error can reach the HTTP 500 fallback. The service-account store wraps user-service errors with fmt.Errorf, and the token store passes through errors outside its recognized cases. The excerpts do not show how the underlying insert errors are classified or where the managed-role collision originates.

**Regression test plan**

For each endpoint, exercise the insert-time duplicate path with two same-name creates in one organization. Synchronize the requests so both pass any existence check before insertion. Assert one success, one typed duplicate response with the expected messageId, and exactly one persisted resource. Also check that a sequential duplicate returns the same status and messageId.

**Pinned source evidence**

- [pkg/services/serviceaccounts/models.go](https://github.com/grafana/grafana/blob/85057527ec3fc4e29c1daa86a79b36698613361e/pkg/services/serviceaccounts/models.go#L35-L46) — Both duplicate message IDs are defined as BadRequest, so reusing the existing errors alone would preserve HTTP 400.
- [pkg/services/serviceaccounts/database/store.go](https://github.com/grafana/grafana/blob/85057527ec3fc4e29c1daa86a79b36698613361e/pkg/services/serviceaccounts/database/store.go#L48-L71) — The store derives a backing login, delegates account creation to the user service, and wraps errors without classifying duplicates here.
- [pkg/services/serviceaccounts/database/token\_store.go](https://github.com/grafana/grafana/blob/85057527ec3fc4e29c1daa86a79b36698613361e/pkg/services/serviceaccounts/database/token_store.go#L44-L76) — The token store translates apikey.ErrDuplicate and passes unrecognized insertion errors through.
- [pkg/services/serviceaccounts/api/api.go](https://github.com/grafana/grafana/blob/85057527ec3fc4e29c1daa86a79b36698613361e/pkg/services/serviceaccounts/api/api.go#L85-L101) — Service-account creation sends errors to ErrOrFallback with HTTP 500 as the fallback.
- [pkg/services/serviceaccounts/api/token.go](https://github.com/grafana/grafana/blob/85057527ec3fc4e29c1daa86a79b36698613361e/pkg/services/serviceaccounts/api/token.go#L169-L190) — Token creation sends AddServiceAccountToken errors to ErrOrFallback with HTTP 500 as the fallback.
- [pkg/services/serviceaccounts/manager/service.go](https://github.com/grafana/grafana/blob/85057527ec3fc4e29c1daa86a79b36698613361e/pkg/services/serviceaccounts/manager/service.go#L175-L184) — The manager invokes the account store inside InTransaction.
- [pkg/services/serviceaccounts/manager/service.go](https://github.com/grafana/grafana/blob/85057527ec3fc4e29c1daa86a79b36698613361e/pkg/services/serviceaccounts/manager/service.go#L185-L209) — The optional creator permission grant runs in the transaction callback and returns grant errors to the transaction.

[Reproduction evidence in the issue discussion](https://github.com/grafana/grafana/issues/139794)

## NEEDS_INVESTIGATION · podman-container-tools/podman #30424

[macOS hang in machine init after upgrading to podman 6.2.1 and macOS Golden Gate 27.2.1](https://github.com/podman-container-tools/podman/issues/30424)

Commit `7750cfdcc690b9c3db7b4b903f7d8c77d7c194c6` · medium confidence · unknown fix

**Assessment**

The provider comparison points to the libkrun startup path. The excerpts show where Podman launches the provider and waits for readiness, but they omit the libkrun implementation and the report provides no startup trace identifying where execution stalls.

**Expected behavior**

On macOS arm64, \`podman machine init --now\` with the libkrun provider completes startup and makes the Podman API reachable.

**Actual behavior**

On macOS 27.2.1 with Podman 6.2.1, initialization completes, then startup hangs with high krunkit CPU usage and the Podman connection is refused. The reporter reproduced the hang with the upstream installer after uninstalling the Homebrew packages and reported that \`--provider applehv\` worked.

**Pinned source evidence**

- [pkg/machine/shim/host.go](https://github.com/podman-container-tools/podman/blob/7750cfdcc690b9c3db7b4b903f7d8c77d7c194c6/pkg/machine/shim/host.go#L710-L720) — The startup shim delegates VM launch to the selected provider and receives its readiness callback.
- [pkg/machine/shim/host.go](https://github.com/podman-container-tools/podman/blob/7750cfdcc690b9c3db7b4b903f7d8c77d7c194c6/pkg/machine/shim/host.go#L725-L752) — The shim calls the provider readiness callback before post-start networking and the separate VM readiness check. The reported output does not identify which startup step stalls.

[Reproduction evidence in the issue discussion](https://github.com/podman-container-tools/podman/issues/30424#issuecomment-7487149571)

## Repository outcomes

- [Gaurav-Gosain/tuios](https://github.com/Gaurav-Gosain/tuios) · Complete. No eligible issues among 3 recent bug-labeled issues.
- [grafana/grafana](https://github.com/grafana/grafana) · Complete. Investigated 1 of 2 eligible issues.
- [laravel/framework](https://github.com/laravel/framework) · Complete. Investigated 1 of 1 eligible issues.
- [podman-container-tools/podman](https://github.com/podman-container-tools/podman) · Complete. Investigated 1 of 1 eligible issues.
- [redis/go-redis](https://github.com/redis/go-redis) · Complete. The contribution guide contains no explicit restriction on AI-assisted contributions. The sole supplied issue, #3709, has no assignee, but a maintainer confirmed that an ongoing Pub/Sub redesign will address it and that no additional work is needed.
- [temporalio/temporal](https://github.com/temporalio/temporal) · Complete. No eligible issues among 5 recent bug-labeled issues.
