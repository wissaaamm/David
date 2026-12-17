"""Run the pinned PostgreSQL reproduction for laravel/framework#54401."""

import json
from datetime import datetime, timezone
from pathlib import Path

from engineering.runner import ROOT, repository_session

COMMIT = "8f9cef6f7626f327433fee8ddf87f9c7f451c869"
REPORTS = ROOT / "workspace" / "reproductions"


def reproduced(data):
    eager = data["varchar.eager"]
    return (
        all(data[case].get("ids") == [10] for case in
            ("integer.direct", "integer.eager", "varchar.direct"))
        and eager.get("state") == "42883"
        and "character varying = integer" in eager.get("error", "")
        and '"owner_id" in (1)' in eager.get("sql", "").lower()
    )


def main():
    fixture = Path(__file__).with_name("laravel_54401.php").read_bytes()
    with repository_session("laravel/framework", COMMIT, "php",
                            profile="laravel-database", postgres=True) as session:
        result = session._input(["php"], fixture)
        if result.returncode or result.truncated:
            raise RuntimeError(f"Fixture failed: {result.output[:2000]!r}")
        data = json.loads(result.output)
    confirmed = reproduced(data)
    now = datetime.now(timezone.utc)
    report = json.dumps({
        **data, "issue": "laravel/framework#54401", "commit": COMMIT,
        "recorded_at": now.isoformat(), "reproduced": confirmed,
    }, indent=2)
    REPORTS.mkdir(parents=True, exist_ok=True)
    path = REPORTS / f"laravel-54401-{now:%Y%m%dT%H%M%S%fZ}.json"
    with path.open("x", encoding="utf-8") as output:
        print(report, file=output)
    print(report)
    return 0 if confirmed else 1


if __name__ == "__main__":
    raise SystemExit(main())
