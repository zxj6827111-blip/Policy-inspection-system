"""Additive and idempotent. Roll back code/feature switch, retain evidence and signed decisions."""
SCHEMA = """
CREATE TABLE IF NOT EXISTS city_projects (
  id INTEGER PRIMARY KEY, city TEXT NOT NULL, version TEXT NOT NULL, purpose TEXT NOT NULL,
  body TEXT NOT NULL, digest TEXT NOT NULL UNIQUE, actor TEXT NOT NULL, created TEXT NOT NULL,
  UNIQUE(city,purpose,version)
);
CREATE TABLE IF NOT EXISTS city_batches (
  id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL REFERENCES city_projects(id),
  cutoff TEXT NOT NULL, body TEXT NOT NULL, digest TEXT NOT NULL UNIQUE,
  actor TEXT NOT NULL, created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS city_reviews (
  batch_id INTEGER PRIMARY KEY REFERENCES city_batches(id), actor TEXT NOT NULL,
  decision TEXT NOT NULL CHECK (decision IN ('accept','reject')),
  digest TEXT NOT NULL, note TEXT NOT NULL, created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS city_receipts (
  purpose TEXT NOT NULL, token TEXT NOT NULL, batch_id INTEGER NOT NULL REFERENCES city_batches(id),
  PRIMARY KEY(purpose,token)
);
CREATE TABLE IF NOT EXISTS city_watermarks (
  duty TEXT PRIMARY KEY, checked TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS city_observations (
  duty TEXT NOT NULL, batch_id INTEGER NOT NULL REFERENCES city_batches(id),
  phase TEXT NOT NULL, acquired TEXT NOT NULL, published TEXT,
  PRIMARY KEY(duty,phase,batch_id)
);
CREATE INDEX IF NOT EXISTS city_observations_clock ON city_observations(duty,phase,acquired);
CREATE TABLE IF NOT EXISTS city_cases (
  duty TEXT PRIMARY KEY, city TEXT NOT NULL, purpose TEXT NOT NULL, opened TEXT NOT NULL,
  last_seen TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('open','closed')),
  first_batch INTEGER NOT NULL REFERENCES city_batches(id),
  latest_batch INTEGER NOT NULL REFERENCES city_batches(id),
  caption TEXT NOT NULL, issuer TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS city_events (
  id INTEGER PRIMARY KEY, duty TEXT NOT NULL REFERENCES city_cases(duty),
  batch_id INTEGER NOT NULL REFERENCES city_batches(id), actor TEXT NOT NULL,
  kind TEXT NOT NULL, note TEXT NOT NULL, created TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS city_events_duty ON city_events(duty, id);
CREATE INDEX IF NOT EXISTS city_batches_project ON city_batches(project_id, id);
"""


def migrate(conn):
    for stmt in SCHEMA.split(";"):
        if stmt.strip():
            conn.execute(stmt)
    for table in ("city_batches", "city_projects", "city_events", "city_reviews", "city_receipts", "city_observations"):
        for action in ("DELETE", "UPDATE"):
            conn.execute(f"""CREATE TRIGGER IF NOT EXISTS immutable_{table}_{action}
                         BEFORE {action} ON {table} BEGIN
                         SELECT RAISE(ABORT,'immutable city evidence'); END""")
