"""Durable local job history and model checkpoints for a single David worker."""

from contextlib import closing, contextmanager
import hashlib
import json
import sqlite3

from discovery.find_repos import exclusive_update


class BudgetStop(RuntimeError):
    """Another provider request would exceed this invocation's limits."""


@contextmanager
def state(path, *, readonly=False):
    if readonly:
        if not path.exists():
            yield None
            return
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            yield db
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    # The OS releases this on process death. Each SQLite update commits independently.
    with exclusive_update(path), closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            PRAGMA foreign_keys = ON;
            CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY, repo TEXT NOT NULL COLLATE NOCASE, issue INTEGER NOT NULL,
                sha TEXT NOT NULL, status TEXT NOT NULL, detail TEXT, directory TEXT,
                updated TEXT DEFAULT CURRENT_TIMESTAMP, UNIQUE(repo, issue, sha)
            );
            CREATE TABLE IF NOT EXISTS calls (
                id INTEGER PRIMARY KEY, job INTEGER REFERENCES jobs(id), phase TEXT NOT NULL,
                step TEXT NOT NULL, fingerprint TEXT NOT NULL, response TEXT, usage TEXT,
                started TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS checkpoint ON calls(job, phase, step);
            CREATE TABLE IF NOT EXISTS runs (
                id INTEGER PRIMARY KEY, config TEXT NOT NULL, status TEXT DEFAULT 'RUNNING',
                reason TEXT DEFAULT '', started INTEGER DEFAULT (unixepoch()), ended INTEGER,
                expansion TEXT DEFAULT '{}'
            );
            CREATE TABLE IF NOT EXISTS run_jobs (
                run INTEGER REFERENCES runs, job INTEGER REFERENCES jobs, status TEXT,
                detail TEXT, directory TEXT, PRIMARY KEY(run,job)
            );
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY, run INTEGER REFERENCES runs, job INTEGER,
                stage TEXT, message TEXT, created INTEGER DEFAULT (unixepoch())
            );
            CREATE INDEX IF NOT EXISTS timeline ON events(run,id);
            CREATE TABLE IF NOT EXISTS run_leads (
                run INTEGER REFERENCES runs, key TEXT, record TEXT NOT NULL, assessment TEXT,
                PRIMARY KEY(run,key)
            );
            CREATE TABLE IF NOT EXISTS screenings (
                run INTEGER REFERENCES runs, repo TEXT COLLATE NOCASE, done INTEGER DEFAULT 0,
                PRIMARY KEY(run,repo)
            );
        """)
        if "run_id" not in {row[1] for row in db.execute("PRAGMA table_info(calls)")}:
            db.execute("ALTER TABLE calls ADD COLUMN run_id INTEGER REFERENCES runs")
        db.execute("CREATE INDEX IF NOT EXISTS run_usage ON calls(run_id)")
        # The exclusive worker lock proves that no previous writer is still active.
        db.execute("UPDATE runs SET status='INTERRUPTED', ended=unixepoch() WHERE status='RUNNING'")
        yield db


class Journal:
    def __init__(self, db, args):
        self.db, self.args = db, args
        self.job = self.pending = None
        self.calls = self.attempts = self.tokens = 0
        self.missing_usage = False
        self.run_id = None

    def event(self, stage, message=""):
        """Target runs persist these checkpoints for the live dashboard."""

    def claim(self, repo, issue, sha):
        self.job = self.db.execute("""
            INSERT INTO jobs(repo,issue,sha,status) VALUES (?,?,?,'RUNNING')
            ON CONFLICT(repo,issue,sha) DO UPDATE SET status='RUNNING', detail=NULL,
                updated=CURRENT_TIMESTAMP RETURNING id
        """, (repo, issue, sha)).fetchone()[0]

    def artifacts(self, directory):
        self.db.execute("UPDATE jobs SET directory=?, updated=CURRENT_TIMESTAMP WHERE id=?",
                        (directory.name, self.job))

    def outcome(self, status, detail=""):
        self.db.execute("UPDATE jobs SET status=?, detail=?, updated=CURRENT_TIMESTAMP WHERE id=?",
                        (status, detail[:500], self.job))
        self.job = None

    def check(self, phase):
        if self.pending or self.missing_usage:
            raise BudgetStop("Usage unavailable for the last model call")
        if self.calls >= self.args.max_calls:
            raise BudgetStop("Model session limit reached")
        if self.tokens >= self.args.max_tokens:
            raise BudgetStop("Reported token limit reached")
        if phase == "engineering" and self.attempts >= self.args.max_attempts:
            raise BudgetStop("Engineering attempt limit reached")

    def begin(self, phase, step, inputs):
        self.event(phase, str(step) if phase != "review" else "")
        fingerprint = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
        # Screening has no job yet. Changed issue evidence starts a new evaluation.
        key = f"{step}:{fingerprint}" if phase == "evaluation" else str(step)
        row = self.db.execute("""
            SELECT fingerprint, response, usage FROM calls
            WHERE job IS ? AND phase=? AND step=? ORDER BY id DESC LIMIT 1
        """, (self.job, phase, key)).fetchone()
        if row:
            if row["fingerprint"] != fingerprint:
                raise ValueError(f"Changed inputs for saved {phase} step {step}. Check model, plan and environment")
            if row["response"] is not None:
                print(f"Reusing completed {phase} step {step}", flush=True)
                return json.loads(row["response"]), json.loads(row["usage"])
            if not self.args.retry_blocked:
                raise RuntimeError(f"Unconfirmed {phase} call. Use --retry-blocked to allow another request")
        self.check(phase)
        self.pending = self.db.execute(
            "INSERT INTO calls(job,phase,step,fingerprint,run_id) VALUES (?,?,?,?,?)",
            (self.job, phase, key, fingerprint, self.run_id)).lastrowid
        self.calls += 1
        self.attempts += int(phase == "engineering")

    def finish(self, response, usage):
        self.db.execute("UPDATE calls SET response=?,usage=? WHERE id=?",
                        (json.dumps(response), json.dumps(usage), self.pending))
        self.pending = None
        for key in ("input_tokens", "output_tokens"):
            count = (usage or {}).get(key)
            if type(count) is not int or count < 0:
                self.missing_usage = True
            else:
                self.tokens += count

    def summary(self):
        unknown = " (incomplete usage)" if self.pending or self.missing_usage else ""
        return (f"{self.attempts} engineering attempts, {self.calls} model sessions, "
                f"{self.tokens} reported tokens{unknown}")
