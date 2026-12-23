-- Seven UTC days from an explicit instant. Run in a read-only transaction.
-- Count queue attempts (including resumptions), never infer delivery from progress.
WITH bounds AS (
    SELECT current_setting('eva.audit_start')::timestamptz AS start_at
), windowed AS (
    SELECT w.*, start_at + interval '168 hours' AS until_at
    FROM eva_core.delegated_work_runs w CROSS JOIN bounds
    WHERE w.created_at >= start_at AND w.created_at < start_at + interval '168 hours'
      AND current_setting('transaction_read_only') = 'on'
), events AS (
    SELECT tenant_id, installation_id, thread_id, sequence, operation_id, event_type,
           occurred_at, payload->'data' AS d
    FROM eva_core.operational_events CROSS JOIN bounds
    WHERE occurred_at >= start_at AND occurred_at < start_at + interval '168 hours'
      AND event_type IN ('WORK_FAILURE_REPORT_SAVED', 'DELEGATED_DELIVERY_CLAIMED',
        'PRIVATE_WORK_RETURN_CLAIMED', 'PRIVATE_WORK_RETURN_ACKNOWLEDGED',
        'DELEGATED_DELIVERY_ACKNOWLEDGED', 'DELEGATED_DELIVERY_AMBIGUOUS')
), attempts AS (
    SELECT CASE w.spec_payload->>'contract'
             WHEN 'DelegatedDigitalWork/v4' THEN 'digital'
             WHEN 'DelegatedInitiativeDigitalWork/v1' THEN 'initiative'
             ELSE 'other' END AS kind,
           CASE WHEN w.completed_at IS NULL OR w.completed_at >= until_at THEN 'not_final_in_window'
                WHEN w.state IN ('succeeded','verified') AND w.result_payload IS NOT NULL
                  AND w.result_sha256 IS NOT NULL THEN 'result'
                WHEN w.state = 'stopped' THEN 'stop'
                WHEN w.state IN ('failed','needs_help','ambiguous') AND w.error_code IN
                     ('incomplete_work','deadline_expired','internal_error','budget_exceeded',
                      'timed_out','provider_unavailable','provider_transient','invalid_usage','cancelled')
                  THEN w.error_code ELSE 'other' END AS category,
           w.generation > 1 AS resumed,
           w.call_id IS NOT NULL AND w.call_started_at < until_at AS started,
           w.completed_at < until_at AND w.usage_payload IS NOT NULL
              AND w.usage_sha256 IS NOT NULL AS usage_record,
           EXISTS (SELECT FROM events f WHERE f.tenant_id=w.tenant_id
              AND f.installation_id=w.installation_id AND f.event_type='WORK_FAILURE_REPORT_SAVED'
              AND f.d->>'work_id'=w.work_id AND f.d->>'call_id'=w.call_id
              AND f.d->>'spec_sha256'=encode(w.spec_sha256,'hex') AND f.d->>'error_code'=w.error_code
              AND f.occurred_at >= w.call_started_at AND f.occurred_at >= w.created_at) AS report,
           delivery.*
    FROM windowed w
    CROSS JOIN LATERAL (
        SELECT count(DISTINCT c.thread_id) AS claimed,
               count(DISTINCT c.thread_id) FILTER (WHERE a.event_type='PRIVATE_WORK_RETURN_ACKNOWLEDGED'
                  AND a.d->>'operation_id'=c.operation_id
                  AND a.d->>'disposition'='offered_not_proven_heard') AS offered,
               count(DISTINCT c.thread_id) FILTER (WHERE a.event_type='DELEGATED_DELIVERY_ACKNOWLEDGED'
                  AND length(btrim(a.d->>'receipt')) > 0) AS receipted,
               bool_or(a.event_type='DELEGATED_DELIVERY_AMBIGUOUS') AS uncertain
        FROM events c LEFT JOIN events a
          ON (a.tenant_id,a.installation_id,a.thread_id) =
             (c.tenant_id,c.installation_id,c.thread_id)
         AND (a.operation_id=c.operation_id OR (a.event_type='DELEGATED_DELIVERY_AMBIGUOUS'
              AND a.operation_id IS NULL AND a.sequence=c.sequence+1 AND a.d->>'error_code'='claim_expired'))
         AND a.sequence > c.sequence AND a.occurred_at >= c.occurred_at
         AND ((c.event_type='PRIVATE_WORK_RETURN_CLAIMED' AND a.event_type='PRIVATE_WORK_RETURN_ACKNOWLEDGED')
           OR (c.event_type='DELEGATED_DELIVERY_CLAIMED' AND a.event_type IN
                ('DELEGATED_DELIVERY_ACKNOWLEDGED','DELEGATED_DELIVERY_AMBIGUOUS')))
        WHERE c.tenant_id=w.tenant_id AND c.installation_id=w.installation_id
          AND c.d->>'work_id'=w.work_id AND c.d->>'operation_id'=c.operation_id
          AND c.sequence=1 AND c.occurred_at >= w.completed_at
          AND ((c.event_type='PRIVATE_WORK_RETURN_CLAIMED'
            AND c.d->'route'->>'owner'=w.owner_principal_id::text
            AND c.d->'route'->>'binding'=w.principal_binding_id::text)
           OR (c.event_type='DELEGATED_DELIVERY_CLAIMED' AND c.d->>'artifact_sha256' IS NULL
            AND c.d->>'owner_principal_id'=w.owner_principal_id::text
            AND c.d->>'principal_binding_id'=w.principal_binding_id::text))
    ) delivery
)
SELECT kind, category, count(*) AS attempts, count(*) FILTER (WHERE resumed) AS resumed,
       count(*) FILTER (WHERE started) AS started, count(*) FILTER (WHERE usage_record) AS usage_records,
       count(*) FILTER (WHERE report) AS failure_reports, count(*) FILTER (WHERE claimed>0) AS claims,
       count(*) FILTER (WHERE offered>0) AS private_offers,
       count(*) FILTER (WHERE receipted>0) AS transport_receipts,
       count(*) FILTER (WHERE uncertain) AS uncertain_delivery,
       count(*) FILTER (WHERE offered+receipted>1) AS multiple_transfers
FROM attempts GROUP BY kind, category ORDER BY kind, category;
