CREATE TABLE original_button_preferences (
    owner_id INTEGER PRIMARY KEY,
    enabled  INTEGER NOT NULL CHECK (enabled IN (0, 1))
);
