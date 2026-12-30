-- Where a disc was bought, and the currency it was paid in.
--
-- `purchase_date` and `purchase_price` have been on `movies` since 002 and were
-- only ever filled by an import. This adds the two things that make them worth
-- typing by hand: the shop, and the unit of the price.
--
-- The shop is a row, not a string on the movie. The list is the user's own --
-- they type "Amazon Nederland" once and pick it afterwards -- and they have to
-- be able to rename it later ("Amazon NL") without visiting every film that
-- carries it. One row renamed is one UPDATE; a string copied onto three hundred
-- movies is three hundred, and the first one that is missed is a second shop.
--
-- `name_key` is the name folded for comparison, so "bol.com" and "Bol.com " are
-- one shop. `last_used_at` orders the picker: the shop used last is offered first.
CREATE TABLE IF NOT EXISTS purchase_places (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name         text NOT NULL,
    name_key     text NOT NULL UNIQUE,
    created_at   timestamptz NOT NULL DEFAULT now(),
    last_used_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE movies
    ADD COLUMN IF NOT EXISTS purchase_place_id uuid REFERENCES purchase_places(id) ON DELETE SET NULL;

-- Deliberately no default, for the reason 057 gives for `estimated_value_currency`:
-- a price imported without a unit stays without one.
ALTER TABLE movies
    ADD COLUMN IF NOT EXISTS purchase_price_currency text;

CREATE INDEX IF NOT EXISTS idx_movies_purchase_place ON movies(purchase_place_id)
    WHERE purchase_place_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_movies_purchase_date ON movies(purchase_date)
    WHERE purchase_date IS NOT NULL;
