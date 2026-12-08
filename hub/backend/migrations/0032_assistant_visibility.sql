ALTER TABLE assistant_preferences ADD COLUMN visible INTEGER NOT NULL
    DEFAULT 0 CHECK (visible IN (0, 1));
