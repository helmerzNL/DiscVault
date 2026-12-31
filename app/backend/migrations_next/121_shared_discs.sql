-- Audio tracks and discs that go to MovieVault with a shared barcode.
-- Rules: App-Guidance projects/movievault/shared-collections.md, 22 to 28.

-- What was last sent with a barcode, so that a change is sent once and nothing else twice.
ALTER TABLE movievault_shared_barcodes ADD COLUMN IF NOT EXISTS discs_hash text;

-- Whether this person declared that the films from a CLZ import are their own copies.
-- NULL: not asked yet. Until it is true such a film shares its barcode alone.
ALTER TABLE movievault_shared_barcode_consents ADD COLUMN IF NOT EXISTS own_copies boolean;
