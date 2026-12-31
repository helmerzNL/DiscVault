-- A wish that has been ordered (App-Guidance adding-a-film-and-choosing-an-edition.md §4).
-- Ordered is a state of the wish, so it is not counted as a film until it arrives.
ALTER TABLE wishlist_items
    ADD COLUMN IF NOT EXISTS ordered_at     timestamptz,
    ADD COLUMN IF NOT EXISTS order_shop     text,
    ADD COLUMN IF NOT EXISTS order_price    numeric(10, 2),
    ADD COLUMN IF NOT EXISTS order_currency text,
    ADD COLUMN IF NOT EXISTS expected_date  date;
