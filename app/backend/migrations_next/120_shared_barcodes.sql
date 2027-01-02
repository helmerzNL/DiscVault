-- Barcodes of a collection that its owner shares with MovieVault.
-- Rules: App-Guidance projects/movievault/shared-collections.md.
--
-- A table instead of a preference: this answer is given on a screen that shows the numbers, and
-- the general preferences route would give it without them. No row: not asked yet, nothing is sent.
CREATE TABLE IF NOT EXISTS movievault_shared_barcode_consents (
    user_id uuid PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    enabled boolean NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- What MovieVault was told, so that it can be asked to forget exactly that. It does not say which
-- user shared a barcode: MovieVault knows only this installation.
CREATE TABLE IF NOT EXISTS movievault_shared_barcodes (
    barcode text PRIMARY KEY CHECK (barcode ~ '^[0-9]{8,14}$'),
    sent_at timestamptz NOT NULL DEFAULT now()
);
