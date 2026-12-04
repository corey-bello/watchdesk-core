-- v5: CAD numbers from the clear-times email, used to match clears to calls.
ALTER TABLE unit_clears ADD COLUMN cad TEXT;
ALTER TABLE unit_clears ADD COLUMN box TEXT;
ALTER TABLE calls ADD COLUMN cad TEXT;
CREATE INDEX idx_calls_cad ON calls(cad);
