-- Failure NATURE, not action. Never sum across mode or decision_kind.
-- Entry/candidate unknown = not applicable; ONLY unknown FALLBACK rows have an
-- unrecoverable classification. Denominators include ALL candidates, including
-- those whose historical rejection classification is unknown.
WITH by_kind AS (
    SELECT tenant_id,bucket_date,kb_id,mode,decision_kind,
           sum(CASE WHEN metric_type='lookup_attempt' THEN attempt_count ELSE 0 END) AS lookup_attempts,
           sum(CASE WHEN metric_type='candidate_hit' THEN attempt_count ELSE 0 END) AS candidate_hits,
           sum(CASE WHEN metric_type='fallback' THEN attempt_count ELSE 0 END) AS fallback_attempts
    FROM cache_fallback_daily_counts
    GROUP BY tenant_id,bucket_date,kb_id,mode,decision_kind
), scopes AS (
    SELECT tenant_id,bucket_date,kb_id,mode,decision_kind,lookup_attempts,candidate_hits
    FROM by_kind WHERE decision_kind='unknown'
    UNION ALL
    SELECT tenant_id,bucket_date,kb_id,mode,'unknown',0,0 FROM by_kind b
    WHERE NOT EXISTS (SELECT 1 FROM by_kind d WHERE d.tenant_id=b.tenant_id
        AND d.bucket_date=b.bucket_date AND d.kb_id=b.kb_id AND d.mode=b.mode AND d.decision_kind='unknown')
    GROUP BY tenant_id,bucket_date,kb_id,mode,'unknown'
), kinds(decision_kind) AS (VALUES('soft'),('hard'),('unknown'))
SELECT d.tenant_id,d.bucket_date,d.kb_id,d.mode,k.decision_kind,d.lookup_attempts,d.candidate_hits,
       CASE WHEN k.decision_kind='unknown' THEN 1.0*d.candidate_hits/nullif(d.lookup_attempts,0) END AS candidate_rate,
       coalesce(b.fallback_attempts,0) AS fallback_attempts,
       CASE WHEN d.mode='observe' AND k.decision_kind='soft' THEN coalesce(b.fallback_attempts,0) END AS would_fallbacks,
       CASE WHEN d.mode='observe' AND k.decision_kind='soft'
            THEN 1.0*coalesce(b.fallback_attempts,0)/nullif(d.candidate_hits,0) END AS would_fallback_rate,
       CASE WHEN d.mode IN ('observe','enforce') AND k.decision_kind='hard' THEN coalesce(b.fallback_attempts,0) END AS hard_fallbacks,
       CASE WHEN d.mode IN ('observe','enforce') AND k.decision_kind='hard'
            THEN 1.0*coalesce(b.fallback_attempts,0)/nullif(d.candidate_hits,0) END AS hard_fallback_rate,
       CASE WHEN d.mode='enforce' AND k.decision_kind IN ('soft','hard') THEN coalesce(b.fallback_attempts,0) END AS enforced_fallbacks,
       CASE WHEN d.mode='enforce' AND k.decision_kind IN ('soft','hard')
            THEN 1.0*coalesce(b.fallback_attempts,0)/nullif(d.candidate_hits,0) END AS enforced_fallback_rate,
       CASE WHEN k.decision_kind='unknown' THEN coalesce(b.fallback_attempts,0) END AS unrecoverable_fallbacks
FROM scopes d CROSS JOIN kinds k LEFT JOIN by_kind b
ON b.tenant_id=d.tenant_id AND b.bucket_date=d.bucket_date AND b.kb_id=d.kb_id
   AND b.mode=d.mode AND b.decision_kind=k.decision_kind
ORDER BY d.tenant_id,d.bucket_date,d.kb_id,d.mode,k.decision_kind;
