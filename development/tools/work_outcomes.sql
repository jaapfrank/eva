-- Seven UTC days from an explicit instant. Run in a read-only transaction.
-- Count queue attempts (including resumptions), never infer delivery from progress.
-- Goal columns apply to private digital work. They are attributed to the
-- initial attempt's category, even if a later generation saved the result.
WITH RECURSIVE bounds AS (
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
      AND event_type IN ('PRIVATE_WORK_RECOVERY_STOPPED', 'WORK_FAILURE_REPORT_SAVED', 'DELEGATED_DELIVERY_CLAIMED',
        'PRIVATE_WORK_RETURN_CLAIMED', 'PRIVATE_WORK_RETURN_ACKNOWLEDGED',
        'DELEGATED_DELIVERY_ACKNOWLEDGED', 'DELEGATED_DELIVERY_AMBIGUOUS')
), attempts AS (
    SELECT w.tenant_id, w.installation_id, w.owner_principal_id, w.principal_binding_id,
           w.work_id, w.parent_task_id, w.generation, w.created_at, w.completed_at, w.state,
           w.spec_payload->>'execution_id' AS root_id,
           w.spec_payload->'source' AS source,
           (w.spec_payload->'source'->>'principal_id'=w.owner_principal_id::text
             AND w.spec_payload->'source'->>'conversation_id'='dashboard:' || w.principal_binding_id::text)
             AS dashboard_origin,
           w.spec_payload->>'source_ingress_sha256' AS ingress,
           (w.spec_payload->>'audience'='private'
             AND w.spec_payload->'source'->'audience'->>'kind'='private_person'
             AND w.spec_payload->'source'->>'principal_id'=w.spec_payload->'source'->'audience'->>'principal_id'
             AND w.spec_payload->>'owner_principal_id'=w.owner_principal_id::text
             AND w.spec_payload->>'principal_binding_id'=w.principal_binding_id::text
             AND w.spec_payload->>'work_id'=w.work_id
             AND w.spec_payload->>'generation'=w.generation::text
             AND w.spec_payload->>'parent_task_id'=w.parent_task_id
             AND w.spec_payload->>'source_ingress_sha256' ~ '^[0-9a-f]{64}$') AS bound,
           CASE w.spec_payload->>'contract'
             WHEN 'DelegatedDigitalWork/v4' THEN 'digital'
             WHEN 'DelegatedInitiativeDigitalWork/v1' THEN 'initiative'
             ELSE 'other' END AS kind,
           CASE WHEN w.completed_at IS NULL OR w.completed_at >= until_at THEN 'not_final_in_window'
                WHEN w.state IN ('succeeded','verified') AND w.result_payload IS NOT NULL
                  AND w.result_sha256 IS NOT NULL
                  AND w.result_payload->>'work_id'=w.work_id
                  AND w.result_payload->>'call_id'=w.call_id
                  AND w.result_payload->>'spec_sha256'=encode(w.spec_sha256,'hex')
                  AND w.result_payload->>'output_sha256'=encode(
                      sha256(convert_to(w.result_payload->>'output','UTF8')),'hex') THEN 'result'
                WHEN w.state = 'stopped' THEN 'stop'
                WHEN w.state IN ('failed','needs_help','ambiguous') AND w.error_code IN
                     ('incomplete_work','deadline_expired','internal_error','budget_exceeded',
                      'timed_out','provider_unavailable','provider_transient','invalid_usage','cancelled')
                  THEN w.error_code ELSE 'other' END AS category,
           (w.stop_requested_at < until_at OR EXISTS (
               SELECT FROM events s WHERE s.tenant_id=w.tenant_id AND s.installation_id=w.installation_id
                 AND s.event_type='PRIVATE_WORK_RECOVERY_STOPPED' AND s.sequence=1
                 AND starts_with(s.thread_id, 'private-work-recovery-stop:') AND s.occurred_at>=w.completed_at
                 AND s.d->>'work_id'=w.work_id AND s.d->>'spec_sha256'=encode(w.spec_sha256,'hex')
                 AND s.d->>'execution_id'=w.spec_payload->>'execution_id'
                 AND s.d->>'source_ingress_sha256'=w.spec_payload->>'source_ingress_sha256'
           )) IS TRUE AS requested_stop,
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
), lineage AS (
    SELECT * FROM attempts
    WHERE kind='digital' AND bound AND generation=1 AND work_id=root_id
    UNION ALL
    SELECT child.* FROM lineage parent JOIN attempts child
      ON (child.tenant_id, child.installation_id, child.owner_principal_id, child.principal_binding_id,
          child.root_id, child.source, child.ingress, child.parent_task_id, child.generation) =
         (parent.tenant_id, parent.installation_id, parent.owner_principal_id, parent.principal_binding_id,
          parent.root_id, parent.source, parent.ingress, parent.work_id, parent.generation+1)
     AND child.kind='digital' AND child.bound AND child.created_at >= parent.completed_at
     AND parent.state IN ('failed','ambiguous','needs_help','stopped')
), goals AS (
    SELECT tenant_id, installation_id, root_id,
           count(*) AS generations, max(generation) AS last_generation,
           bool_or(category='result') AS saved,
           bool_or(category='stop' OR requested_stop) AS had_stop,
           bool_or(offered>0) AS offered_any,
           bool_or(receipted>0) AS receipted_any,
           bool_or(category='result' AND claimed>0) AS result_claimed,
           bool_or(category='result' AND offered>0) AS result_offered,
           bool_or(category='result' AND receipted>0) AS result_receipted,
           bool_or(offered+receipted>0) AS acknowledged,
           bool_or(category='result' AND offered+receipted>0) AS result_acknowledged
    FROM lineage GROUP BY tenant_id, installation_id, root_id
)
SELECT a.kind, a.category, count(*) AS attempts, count(*) FILTER (WHERE a.resumed) AS resumed,
       count(*) FILTER (WHERE a.started) AS started, count(*) FILTER (WHERE a.usage_record) AS usage_records,
       count(*) FILTER (WHERE a.report) AS failure_reports, count(*) FILTER (WHERE a.claimed>0) AS claims,
       count(*) FILTER (WHERE a.offered>0) AS private_offers,
       count(*) FILTER (WHERE a.receipted>0) AS transport_receipts,
       count(*) FILTER (WHERE a.uncertain) AS uncertain_delivery,
       count(*) FILTER (WHERE a.offered+a.receipted>1) AS multiple_transfers,
       count(*) FILTER (WHERE a.kind='digital' AND l.work_id IS NULL) AS unlinked_attempts,
       count(*) FILTER (WHERE g.generations=g.last_generation) AS goals,
       count(*) FILTER (WHERE g.generations<>g.last_generation) AS conflicting_goals,
       count(*) FILTER (WHERE g.generations=g.last_generation AND g.had_stop) AS goals_with_stop,
       count(*) FILTER (WHERE g.generations=g.last_generation AND NOT g.had_stop
         AND a.state='failed' AND a.category<>'not_final_in_window') AS first_failed,
       count(*) FILTER (WHERE g.generations=g.last_generation AND NOT g.had_stop
         AND a.state IN ('ambiguous','needs_help') AND a.category<>'not_final_in_window') AS first_unresolved,
       count(*) FILTER (WHERE g.generations=g.last_generation AND NOT g.had_stop AND g.saved) AS goals_saved,
       count(*) FILTER (WHERE g.generations=g.last_generation AND NOT g.had_stop AND g.offered_any) AS goals_offered,
       count(*) FILTER (WHERE g.generations=g.last_generation AND NOT g.had_stop AND g.receipted_any) AS goals_receipted,
       count(*) FILTER (WHERE g.generations=g.last_generation AND NOT g.had_stop
         AND g.saved AND NOT g.result_claimed) AS saved_unclaimed,
       count(*) FILTER (WHERE g.generations=g.last_generation AND NOT g.had_stop
         AND g.result_claimed AND NOT g.result_acknowledged) AS saved_unconfirmed,
       count(*) FILTER (WHERE g.generations=g.last_generation AND NOT g.had_stop AND g.result_offered) AS saved_offered,
       count(*) FILTER (WHERE g.generations=g.last_generation AND NOT g.had_stop AND g.result_receipted) AS saved_receipted,
       count(*) FILTER (WHERE g.generations=g.last_generation AND NOT g.had_stop AND g.acknowledged) AS goals_ack,
       count(*) FILTER (WHERE g.generations=g.last_generation AND NOT g.had_stop
         AND g.result_acknowledged) AS goals_saved_ack,
       count(*) FILTER (WHERE g.generations=g.last_generation AND NOT g.had_stop
         AND g.generations>1 AND g.saved) AS saved_after_resume,
       count(*) FILTER (WHERE g.generations=g.last_generation AND NOT g.had_stop AND g.saved
         AND a.dashboard_origin) AS saved_dashboard,
       count(*) FILTER (WHERE g.generations=g.last_generation AND NOT g.had_stop AND g.saved
         AND NOT g.result_claimed AND a.dashboard_origin)
         AS saved_dashboard_unclaimed
FROM attempts a LEFT JOIN lineage l USING (tenant_id, installation_id, work_id)
LEFT JOIN goals g ON (g.tenant_id,g.installation_id,g.root_id)=(a.tenant_id,a.installation_id,a.work_id)
GROUP BY a.kind, a.category ORDER BY a.kind, a.category;
