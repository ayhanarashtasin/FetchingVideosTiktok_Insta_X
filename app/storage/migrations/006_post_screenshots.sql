-- 006_post_screenshots: Telegram file_id of the X caption image already sent for a public post, so a repeat link
-- resends it by reference instead of rendering the embed in a browser again. Holds only a Telegram file_id and how it
-- was sent (photo or document); never image bytes, URLs or post text. Expires with the media cache TTL.

CREATE TABLE post_screenshots (
    platform   TEXT NOT NULL,
    post_id    TEXT NOT NULL,
    file_id    TEXT NOT NULL CHECK (length(file_id) > 0),
    send_as    TEXT NOT NULL CHECK (send_as IN ('photo', 'document')),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    PRIMARY KEY (platform, post_id)
);
CREATE INDEX idx_post_screenshots_expiry ON post_screenshots (expires_at);
