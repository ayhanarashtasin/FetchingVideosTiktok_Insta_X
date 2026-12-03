ALTER TABLE jobs ADD COLUMN photo_sd INTEGER NOT NULL DEFAULT 0 CHECK (photo_sd IN (0, 1));

CREATE TABLE photo_quality_preferences (
    owner_id INTEGER PRIMARY KEY,
    photo_sd INTEGER NOT NULL CHECK (photo_sd IN (0, 1))
);
