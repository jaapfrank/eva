"""Read-only, aggregate metering for the live check. No household payloads leave PostgreSQL."""

# A local decision never reached a provider. Unknown providers, missing usage and
# uncertain attempts must not silently count as measured zero. Retain the known
# subtotal for partial measurements, including rejected model responses.
USAGE_SQL = """
WITH recent AS (
    SELECT event_type, payload->'data' AS d, payload->'data'->'usage' AS u
    FROM eva_core.operational_events
    WHERE event_type IN ('WILL_DECIDED', 'PROACTIVE_EXPRESSION_PREPARED',
                         'WILL_DECISION_REJECTED', 'WILL_USAGE_UNCERTAIN')
      AND occurred_at > now() - interval '1 hour'
), classified AS (
    SELECT event_type, u->>'measurement' AS measurement,
        CASE WHEN jsonb_typeof(u->'input_tokens') = 'number'
                  AND u->>'input_tokens' ~ '^[0-9]{1,18}$'
             THEN (u->>'input_tokens')::bigint END AS tokens,
        (event_type = 'WILL_DECIDED' AND d->>'disposition' = 'silence'
            AND COALESCE(jsonb_typeof(u), 'null') = 'null'
            AND (d->>'provider' IN (
                'eva:bounded-prefilter', 'eva:stale-sensory-history', 'eva:sensory-state-deduplicated',
                'eva:household-context-empty', 'eva:private-result-unavailable',
                'eva:private-context-unchanged', 'eva:background-budget', 'eva:revalidation-state-unavailable'
            ) OR starts_with(d->>'provider', 'eva:resident-attention:'))) AS local_silence
    FROM recent
)
SELECT count(*),
       COALESCE(sum(tokens) FILTER (WHERE measurement IN ('measured', 'partial')), 0),
       count(*) FILTER (WHERE local_silence IS NOT TRUE AND (
           event_type = 'WILL_USAGE_UNCERTAIN' OR measurement IS DISTINCT FROM 'measured' OR tokens IS NULL))
FROM classified
"""
