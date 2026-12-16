-- Stock of answers, NOT attempt counters. No mode/kind exists on answer_freshness;
-- never join daily counters to answers to fabricate such attribution.
-- fresh + legacy_unverified is legal and is not current-protocol verification.
SELECT tenant_id, status, seq_source, count(*) AS fresh_legacy_count
FROM answer_freshness
WHERE status='fresh' AND seq_source='legacy_unverified'
GROUP BY tenant_id,status,seq_source;
