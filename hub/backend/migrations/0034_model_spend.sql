ALTER TABLE llm_route_policy ADD COLUMN daily_limit_cents INTEGER;
ALTER TABLE llm_route_policy ADD COLUMN monthly_limit_cents INTEGER;

CREATE TABLE model_requests (
    request_id INTEGER PRIMARY KEY,
    day TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    cost_nano_usd INTEGER NOT NULL CHECK (cost_nano_usd >= 0),
    input_tokens INTEGER,
    output_tokens INTEGER
);
CREATE INDEX model_requests_day ON model_requests(day);

CREATE TABLE model_limit_events (
    period TEXT PRIMARY KEY,
    occurred_at TEXT NOT NULL
);
