-- R32: postmortem graph runs are capped like issue filing (ADR-013). One fresh run per
-- attempt; a resumed checkpoint does not count. 006 and 007 are reserved for R22 and R24.
ALTER TABLE incidents ADD COLUMN IF NOT EXISTS postmortem_attempts int NOT NULL DEFAULT 0;

-- Before this column, a written postmortem meant exactly one counted call (the stats query).
UPDATE incidents SET postmortem_attempts = 1
 WHERE postmortem_attempts = 0 AND id IN (SELECT incident_id FROM postmortems);
