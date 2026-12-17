CREATE TABLE model_turns (
    turn_id INTEGER PRIMARY KEY,
    started_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    finished_at REAL
);
CREATE INDEX model_turns_started ON model_turns(started_at);

CREATE TABLE model_circuits (
    provider TEXT PRIMARY KEY,
    failures_json TEXT NOT NULL,
    open_until REAL,
    probe_until REAL
);
