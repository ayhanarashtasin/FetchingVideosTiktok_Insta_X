-- Existing choices apply to X, the only platform that offered this button.
ALTER TABLE original_button_preferences RENAME TO original_button_preferences_x;

CREATE TABLE original_button_preferences (
    owner_id INTEGER NOT NULL,
    platform TEXT NOT NULL CHECK (platform IN ('instagram', 'tiktok', 'x')),
    enabled  INTEGER NOT NULL CHECK (enabled IN (0, 1)),
    PRIMARY KEY (owner_id, platform)
);

INSERT INTO original_button_preferences (owner_id, platform, enabled)
SELECT owner_id, 'x', enabled FROM original_button_preferences_x;

DROP TABLE original_button_preferences_x;
