-- v10: cutover phase 1. Node-RED's verdict on each call (from the GroupMe feed), for the parity page.
ALTER TABLE calls ADD COLUMN nr_text    TEXT;   -- what Node-RED posted ("🟢 Hereford is Direct on the Call…")
ALTER TABLE calls ADD COLUMN nr_verdict TEXT;   -- direct | received | NULL (not seen)
