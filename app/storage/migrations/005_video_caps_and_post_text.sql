ALTER TABLE jobs ADD COLUMN video_cap_bytes INTEGER CHECK (video_cap_bytes > 0);

CREATE TABLE video_cap_preferences (
    owner_id INTEGER PRIMARY KEY,
    max_bytes INTEGER NOT NULL CHECK (max_bytes > 0)
);

-- Keep existing uncapped file IDs. A capped rendition must never replace an uncapped one.
CREATE TABLE media_cache_with_caps (
    platform        TEXT NOT NULL,
    post_id         TEXT NOT NULL,
    delivery_mode   TEXT NOT NULL CHECK (delivery_mode IN ('media', 'original')),
    video_cap_bytes INTEGER NOT NULL DEFAULT 0 CHECK (video_cap_bytes >= 0),
    expected_count  INTEGER,
    items_json      TEXT NOT NULL,
    post_text       TEXT,
    created_at      TEXT NOT NULL,
    expires_at      TEXT NOT NULL,
    PRIMARY KEY (platform, post_id, delivery_mode, video_cap_bytes)
);

INSERT INTO media_cache_with_caps (platform, post_id, delivery_mode, expected_count, items_json, created_at, expires_at)
SELECT platform, post_id, delivery_mode, expected_count, items_json, created_at, expires_at FROM media_cache;

DROP TABLE media_cache;
ALTER TABLE media_cache_with_caps RENAME TO media_cache;
CREATE INDEX idx_media_cache_expiry ON media_cache (expires_at);
