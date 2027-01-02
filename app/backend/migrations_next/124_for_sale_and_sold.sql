-- For sale is a label on an owned film, so it stays counted. Sold keeps the date
-- and the proceeds apart from the film, which is removed
-- (App-Guidance adding-a-film-and-choosing-an-edition.md §4).
ALTER TABLE movies ADD COLUMN IF NOT EXISTS for_sale_at timestamptz;

-- No reference to the film: the record is what is left of it.
CREATE TABLE IF NOT EXISTS sold_copies (
    id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id           uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title             text NOT NULL,
    year              text,
    format            text,
    edition           text,
    barcode           text,
    purchase_date     date,
    purchase_price    numeric(10, 2),
    purchase_currency text,
    sold_on           date NOT NULL,
    proceeds          numeric(10, 2),
    proceeds_currency text,
    created_at        timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_sold_copies_user_sold ON sold_copies(user_id, sold_on DESC);
