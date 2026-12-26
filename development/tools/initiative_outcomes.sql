-- Run in BEGIN READ ONLY with SET LOCAL eva.audit_start = '2026-12-11 23:00Z'.
-- Seven days of recorded evidence. A review is a separate origin, not one
-- new decision per raw sensor reading. Never print ids, reasons or prompts.
-- A channel receipt establishes at least one attempt. A reservation alone
-- cannot tell whether the adapter reached the transport. Keep that unknown.
WITH bounds AS (
    SELECT current_setting('eva.audit_start')::timestamptz AS since
), events AS (
    SELECT tenant_id, installation_id, thread_id, operation_id, sequence, event_type AS kind,
           occurred_at, payload->'data' AS d
    FROM eva_core.operational_events CROSS JOIN bounds
    WHERE current_setting('transaction_read_only') = 'on'
      AND occurred_at >= since AND occurred_at < since + interval '168 hours'
      AND starts_with(thread_id, 'sensory:')
), steps AS (
    SELECT *, d->'usage' AS u,
           (operation_id IS NOT NULL AND jsonb_typeof(d->'source_event_id') = 'string'
            AND length(d->>'source_event_id') > 0
            AND thread_id = 'sensory:' || (d->>'source_event_id')) IS TRUE AS linked,
           (kind = 'WILL_DECIDED' AND d->>'disposition' = 'silence'
            AND (COALESCE(jsonb_typeof(d->'usage'), 'null') = 'null'
                OR (d->>'provider' = 'eva:private-context-unchanged'
                    AND d->'usage' @> '{"measurement":"measured","model_attempts":0,
                                       "input_tokens":0,"output_tokens":0,"tool_calls":0}'))
            AND (d->>'provider' IN (
                'eva:bounded-prefilter', 'eva:stale-sensory-history', 'eva:sensory-state-deduplicated',
                'eva:household-context-empty', 'eva:private-result-unavailable',
                'eva:private-context-unchanged', 'eva:background-budget', 'eva:revalidation-state-unavailable'
            ) OR starts_with(d->>'provider', 'eva:resident-attention:'))) IS TRUE AS local_only,
           first_value(d->'payload'->'household_binding') OVER path AS original_binding,
           lag(d->'household_binding', 2) OVER path AS prepared_binding,
           lag(kind) OVER path AS previous, lag(sequence) OVER path AS prior_sequence,
           lag(occurred_at) OVER path AS prior_time
    FROM events
    WINDOW path AS (PARTITION BY tenant_id, installation_id, thread_id, operation_id ORDER BY sequence)
), classified AS (
    SELECT *, kind IN ('WILL_DECIDED','WILL_DECISION_REJECTED','WILL_USAGE_UNCERTAIN',
                       'PROACTIVE_EXPRESSION_PREPARED') AND NOT local_only AS metered,
           CASE WHEN u->>'measurement' IN ('measured','partial')
                     AND jsonb_typeof(u->'input_tokens') = 'number'
                     AND u->>'input_tokens' ~ '^[0-9]{1,18}$'
                THEN (u->>'input_tokens')::bigint END AS tokens,
           CASE WHEN u->>'measurement' IN ('measured','partial')
                     AND jsonb_typeof(u->'output_tokens') = 'number'
                     AND u->>'output_tokens' ~ '^[0-9]{1,18}$'
                THEN (u->>'output_tokens')::bigint END AS output_tokens,
           previous = 'WILL_MODEL_STARTED' AND prior_sequence = sequence - 1 AS after_model,
           count(*) FILTER (WHERE kind IN ('PROACTIVE_EXPRESSION_DELIVERED','PROACTIVE_EXPRESSION_OFFERED')) OVER (
               PARTITION BY tenant_id, installation_id,
                   COALESCE(d->>'provider_message_id', thread_id)
           ) AS receipt_copies
    FROM steps
), paths AS (
    SELECT tenant_id, installation_id, thread_id, operation_id,
           max(CASE WHEN d->>'source' IN ('home_assistant','initiative-review','household-initiative')
                    THEN d->>'source' ELSE 'other' END)
               FILTER (WHERE kind = 'SENSORY_EVENT_OBSERVED' AND sequence = 1 AND linked) AS route,
           count(*) FILTER (WHERE kind = 'SENSORY_EVENT_OBSERVED') AS origins,
           bool_and((prior_time IS NULL OR prior_time <= occurred_at)
                    AND (NOT metered AND kind NOT IN ('WILL_MODEL_STARTED','WILL_DECIDED',
                         'PROACTIVE_EXPRESSION_CLAIMED','PROACTIVE_EXPRESSION_DELIVERED',
                         'PROACTIVE_EXPRESSION_OFFERED') OR linked)) AS consistent,
           count(*) FILTER (WHERE kind = 'WILL_MODEL_STARTED') AS starts,
           count(*) FILTER (WHERE after_model AND linked AND (local_only OR
               (kind IN ('WILL_DISPATCH_DEFERRED','WILL_PREPARATION_FAILED',
                         'WILL_ATTENTION_CANCELLED','WILL_OBSERVATION_EXPIRED')
                AND d->'provider_dispatched' = 'false'::jsonb))) AS not_dispatched,
           count(*) FILTER (WHERE metered) AS results,
           count(*) FILTER (WHERE local_only) AS local_count,
           bool_or(kind = 'WILL_DECIDED' AND after_model AND NOT local_only AND d->>'disposition' = 'silence') AS silence,
           bool_or(kind = 'WILL_DECISION_REJECTED') AS rejected,
           bool_or(kind = 'WILL_USAGE_UNCERTAIN') AS uncertain,
           max(sequence) FILTER (WHERE kind = 'PROACTIVE_EXPRESSION_PREPARED'
               AND after_model AND d->>'disposition' = 'respond') AS prepared,
           max(sequence) FILTER (WHERE kind = 'PROACTIVE_EXPRESSION_CLAIMED') AS claimed,
           count(*) FILTER (WHERE kind = 'PROACTIVE_EXPRESSION_CLAIMED') AS reservations,
           max(sequence) FILTER (WHERE kind = 'PROACTIVE_EXPRESSION_DELIVERED'
               AND d->>'channel' = 'telegram' AND receipt_copies = 1
               AND d->>'provider_message_id' ~ '^telegram:[1-9][0-9]{0,15}:[1-9][0-9]*$') AS delivered,
           max(sequence) FILTER (WHERE kind = 'PROACTIVE_EXPRESSION_OFFERED'
               AND d->>'channel' = 'home_assistant' AND d->>'disposition' = 'offered' AND receipt_copies = 1
               AND d->>'provider_message_id' ~ '^ha-offered:[0-9a-f]{64}$'
               AND d->'household_binding' = original_binding AND prepared_binding = original_binding
               AND original_binding->>'policy_sha256' ~ '^[0-9a-f]{64}$'
               AND original_binding->>'device_id' ~ '^[0-9a-f]{32}$') AS offered,
           max(sequence) FILTER (WHERE linked AND kind = 'PROACTIVE_EXPRESSION_EXPIRED'
               AND d->'provider_dispatched' = 'false'::jsonb AND NOT d ? 'provider_message_id') AS expired,
           max(sequence) FILTER (WHERE linked AND kind = 'PROACTIVE_EXPRESSION_INTERRUPTED'
               AND d->>'channel' = 'home_assistant' AND d->>'disposition' = 'interrupted'
               AND d->'provider_message_id' = 'null'::jsonb
               AND d->'household_binding' = original_binding AND prepared_binding = original_binding
               AND original_binding->>'policy_sha256' ~ '^[0-9a-f]{64}$'
               AND original_binding->>'device_id' ~ '^[0-9a-f]{32}$') AS interrupted,
           max(sequence) AS last_step,
           bool_or(kind IN ('SENSORY_EVENT_HOUSEHOLD_GROUPED','SENSORY_EVENT_HOUSEHOLD_ROUTED')) AS grouped,
           bool_or(kind = 'WILL_REVIEW_ABANDONED') AS abandoned,
           sum(output_tokens) FILTER (WHERE metered) AS known_output,
           sum(tokens) FILTER (WHERE metered) AS known_input,
           count(*) FILTER (WHERE metered AND (kind = 'WILL_USAGE_UNCERTAIN'
               OR u->>'measurement' IS DISTINCT FROM 'measured' OR tokens IS NULL OR output_tokens IS NULL)) AS gaps
    FROM classified
    GROUP BY tenant_id, installation_id, thread_id, operation_id
), outcomes AS (
    SELECT *, CASE
        WHEN route IS NULL OR NOT consistent OR origins <> 1 THEN 'unlinked'
        WHEN last_step = 1 THEN 'observed_only'
        WHEN starts = not_dispatched AND results = 0 AND local_count = 1
             AND reservations = 0 THEN 'local'
        WHEN starts = not_dispatched AND starts > 0 AND results = 0 THEN 'before_dispatch'
        WHEN starts = 0 AND results = 0 AND grouped THEN 'grouped_or_routed'
        WHEN starts - not_dispatched <> 1 OR results <> 1 OR local_count <> 0 THEN 'unresolved'
        WHEN uncertain AND abandoned THEN 'abandoned_unknown'
        WHEN uncertain THEN 'usage_uncertain'
        WHEN rejected THEN 'rejected'
        WHEN silence AND reservations = 0 THEN 'model_silence'
        WHEN prepared + 1 = claimed AND reservations = 1 AND claimed + 1 = last_step
             AND route = 'initiative-review' AND delivered = last_step THEN 'telegram_receipt'
        WHEN prepared + 1 = claimed AND reservations = 1 AND claimed + 1 = last_step
             AND route = 'household-initiative' AND offered = last_step THEN 'speaker_offer'
        WHEN prepared + 1 = claimed AND reservations = 1 AND claimed + 1 = last_step
             AND ((route = 'initiative-review' AND expired = last_step)
                 OR (route = 'household-initiative' AND interrupted = last_step)) THEN 'send_prevented'
        WHEN prepared IS NOT NULL THEN 'no_confirmed_delivery'
        ELSE 'unresolved' END AS outcome
    FROM paths
    WHERE origins > 0 OR starts > 0 OR results > 0 OR reservations > 0
       OR delivered IS NOT NULL OR offered IS NOT NULL OR local_count > 0
)
SELECT COALESCE(route, 'unlinked') AS route, outcome, count(*) AS paths,
       sum(origins) AS observations, sum(starts) AS model_reservations,
       sum(not_dispatched) AS local_reservations,
       sum(reservations) AS send_reservations, sum(known_input) AS known_input,
       sum(gaps + greatest(starts - not_dispatched - results, 0)) AS unknown_usage,
       sum(known_output) AS known_output,
       count(*) FILTER (WHERE outcome IN ('telegram_receipt','speaker_offer')) AS proven_attempts,
       sum(CASE WHEN outcome IN ('telegram_receipt','speaker_offer','send_prevented')
                THEN 0 ELSE reservations END) AS unproven_attempts
FROM outcomes GROUP BY 1, 2 ORDER BY 1, 2;
