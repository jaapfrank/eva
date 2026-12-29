-- Execute under eva_runtime after applying the installation scope inside BEGIN READ ONLY.
-- Inspection only. Never rewrite a journal from the result. No identifiers leave the query.
-- Missing, unsealed or corrupt connector data blocks a positive selection.
WITH scope AS (
    SELECT current_setting('eva.tenant_id')::uuid AS tenant_id,
           current_setting('eva.installation_id')::uuid AS installation_id,
           transaction_timestamp() AS at
    WHERE current_setting('transaction_read_only') = 'on'
), candidates AS MATERIALIZED (
    SELECT e.thread_id, substring(e.operation_id FROM 16) AS identity_key,
           encode(e.payload_sha256,'hex') AS digest, pg_column_size(e.payload) AS payload_bytes
    FROM eva_core.operational_events e JOIN scope s USING(tenant_id, installation_id)
    JOIN eva_core.operational_checkpoints c USING(tenant_id, installation_id, thread_id)
    WHERE c.phase = 'sensory_observed' AND c.status = 'completed' AND c.revision = 1
      AND c.deadline IS NULL AND c.retry_count = 0 AND c.last_error_fingerprint IS NULL
      AND e.sequence = 1 AND e.event_type = 'SENSORY_EVENT_OBSERVED'
      AND e.occurred_at < s.at - interval '24 hours' AND e.occurred_at = c.updated_at
      AND e.operation_id ~ '^home-assistant:[a-f0-9]{64}$'
      AND e.thread_id = 'sensory:' || e.operation_id AND e.operation_id = c.operation_id
      AND e.checkpoint_id = c.checkpoint_id
      AND e.payload->'data'->>'source_event_id' = e.operation_id
      AND e.payload->'data'->>'event_type' = 'state_changed'
      AND e.payload->'data'->>'source' IN ('home_assistant', 'home-assistant')
      AND e.payload->'data'->'payload'->>'entity_id' IS NOT NULL
      AND NOT (e.payload->'data'->'payload' ? 'camera_observation')
      AND NOT EXISTS (SELECT FROM eva_core.operational_events other
          WHERE other.tenant_id = e.tenant_id AND other.installation_id = e.installation_id
            AND other.thread_id = e.thread_id AND other.sequence > 1)
), captures AS (
    SELECT e.thread_id, count(*) FILTER (WHERE e.event_type='CONNECTOR_CAPTURE_STARTED') AS starts,
           count(*) FILTER (WHERE e.event_type='CONNECTOR_CAPTURE_SEALED') AS seals,
           max(e.payload->'data'->>'sha256') FILTER (WHERE e.event_type='CONNECTOR_CAPTURE_SEALED') AS sha,
           max((e.payload->'data'->>'length')::bigint) FILTER (WHERE e.event_type='CONNECTOR_CAPTURE_SEALED') AS size,
           string_agg(decode(e.payload->'data'->>'bytes','base64'), ''::bytea ORDER BY e.sequence)
             FILTER (WHERE e.event_type='CONNECTOR_CAPTURE_CHUNK') AS raw
    FROM eva_core.operational_events e JOIN scope USING(tenant_id, installation_id)
    WHERE starts_with(e.thread_id,'connector-result:') GROUP BY e.thread_id
), checks AS MATERIALIZED (
    SELECT raw, (starts=1 AND seals=1 AND size=octet_length(raw) AND size<=2097152
                 AND sha=encode(sha256(raw),'hex')) IS TRUE AS verified FROM captures
), documents AS (
    SELECT e.thread_id, concat_ws(' ',e.thread_id,e.checkpoint_id,e.operation_id,e.payload::text) AS body
    FROM eva_core.operational_events e JOIN scope USING(tenant_id, installation_id)
    UNION ALL
    SELECT c.thread_id, concat_ws(' ',c.thread_id,c.checkpoint_id,c.operation_id)
    FROM eva_core.operational_checkpoints c JOIN scope USING(tenant_id, installation_id)
    UNION ALL
    SELECT NULL, convert_from(raw,'UTF8') FROM checks WHERE verified
    UNION ALL
    SELECT NULL, to_jsonb(w)::text FROM eva_core.delegated_work_runs w JOIN scope USING(tenant_id, installation_id)
    UNION ALL
    SELECT NULL, i.payload::text FROM eva_core.sensor_inbox i JOIN scope USING(tenant_id, installation_id)
), mentions AS MATERIALIZED (
    SELECT d.thread_id, m.token[1] AS token FROM documents d
    CROSS JOIN LATERAL regexp_matches(d.body, '[a-f0-9]{64}', 'g') m(token)
), referenced AS MATERIALIZED (
    SELECT c.thread_id FROM candidates c JOIN mentions m ON m.token=c.identity_key
    WHERE m.thread_id IS DISTINCT FROM c.thread_id
    UNION
    SELECT c.thread_id FROM candidates c JOIN mentions m ON m.token=c.digest
    WHERE m.thread_id IS DISTINCT FROM c.thread_id
), eligible AS (
    SELECT c.* FROM candidates c
    WHERE NOT EXISTS (SELECT FROM checks WHERE NOT verified)
      AND NOT EXISTS (SELECT FROM referenced r WHERE r.thread_id=c.thread_id)
)
SELECT (SELECT count(*) FROM candidates) AS unprocessed_older_than_day,
       (SELECT count(*) FROM referenced) AS referenced_candidates,
       (SELECT count(*) FROM checks WHERE NOT verified) AS incomplete_connector_captures,
       (SELECT count(*) FROM eligible) AS unreferenced_for_review,
       (SELECT coalesce(sum(payload_bytes),0) FROM eligible) AS payload_bytes_for_review,
       (SELECT count(*) FROM eva_core.operational_checkpoints c JOIN scope USING(tenant_id,installation_id)
        WHERE starts_with(c.thread_id,'sensory:home-assistant:') AND c.phase='will_waiting_revalidation') AS waiting_for_revalidation,
       (SELECT count(*) FROM eva_core.delegated_work_runs w JOIN scope s USING(tenant_id,installation_id)
        WHERE w.retention_until <= s.at AND w.result_payload IS NOT NULL) AS expired_work_results,
       (SELECT count(*) FROM eva_core.sensor_inbox i JOIN scope USING(tenant_id,installation_id)) AS rolling_inputs
FROM scope;
