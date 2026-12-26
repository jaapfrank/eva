-- Initial private digital attempts only. Count goals, never pairs of calls.
-- A different accepted tool is not by itself evidence that it rescued a goal.
WITH bounds AS (
    SELECT current_setting('eva.audit_start')::timestamptz AS start_at
), roots AS (
    SELECT w.tenant_id, w.installation_id, w.work_id, w.call_started_at, w.completed_at,
           w.spec_payload->'source' AS source,
           'background-work:' || encode(sha256(convert_to(w.work_id,'UTF8')),'hex') AS namespace,
           w.state IN ('succeeded','verified') AND w.result_sha256 IS NOT NULL
             AND w.result_payload->>'work_id'=w.work_id AND w.result_payload->>'call_id'=w.call_id
             AND w.result_payload->>'spec_sha256'=encode(w.spec_sha256,'hex')
             AND w.result_payload->>'output_sha256'=encode(
                 sha256(convert_to(w.result_payload->>'output','UTF8')),'hex') AS saved
    FROM eva_core.delegated_work_runs w CROSS JOIN bounds
    WHERE current_setting('transaction_read_only')='on'
      AND w.created_at>=start_at AND w.completed_at<start_at+interval '168 hours'
      AND w.call_started_at>=w.created_at AND w.call_started_at<=w.completed_at
      AND w.generation=1 AND w.spec_payload->>'contract'='DelegatedDigitalWork/v4'
      AND w.spec_payload->>'execution_id'=w.work_id AND w.spec_payload->>'work_id'=w.work_id
      AND w.spec_payload->>'audience'='private'
      AND w.spec_payload->'source'->'audience'->>'kind'='private_person'
      AND w.spec_payload->'source'->'audience'->>'principal_id'=w.spec_payload->'source'->>'principal_id'
      AND w.spec_payload->>'owner_principal_id'=w.owner_principal_id::text
      AND w.spec_payload->>'principal_binding_id'=w.principal_binding_id::text
      AND w.state<>'stopped' AND (w.stop_requested_at IS NULL OR w.stop_requested_at>=start_at+interval '168 hours')
      AND NOT EXISTS (SELECT FROM eva_core.operational_events s
          WHERE s.tenant_id=w.tenant_id AND s.installation_id=w.installation_id
            AND s.event_type='PRIVATE_WORK_RECOVERY_STOPPED' AND s.sequence=1
            AND starts_with(s.thread_id, 'private-work-recovery-stop:')
            AND s.occurred_at>=w.completed_at AND s.occurred_at<start_at+interval '168 hours'
            AND s.payload->'data'->>'work_id'=w.work_id
            AND s.payload->'data'->>'execution_id'=w.work_id
            AND s.payload->'data'->>'spec_sha256'=encode(w.spec_sha256,'hex')
            AND s.payload->'data'->>'source_ingress_sha256'=w.spec_payload->>'source_ingress_sha256')
), sources AS (
    SELECT r.*, f.tenant_id AS chat_tenant, f.installation_id AS chat_installation,
           count(*) OVER (PARTITION BY r.tenant_id,r.installation_id,r.work_id) AS source_count
    FROM roots r JOIN jsonb_to_recordset(%s::jsonb)
      AS k(tenant text, installation text, chat_tenant uuid, chat_installation uuid)
      ON k.tenant=r.source->>'tenant_id' AND k.installation=r.source->>'installation_id'
    JOIN eva_core.operational_events f
      ON (f.tenant_id,f.installation_id)=(k.chat_tenant,k.chat_installation)
     AND f.thread_id='conversation:'||(r.source->>'message_id') AND f.sequence=1
     AND f.event_type='INGRESS_COMMITTED' AND f.payload->'data'->>'kind'='conversation_ingress'
     AND f.payload->'data'->>'message_id'=r.source->>'message_id'
     AND f.payload->'data'->>'conversation_id'=r.source->>'conversation_id'
     AND f.payload->'data'->>'principal_id'=r.source->>'principal_id'
), admissions AS (
    SELECT r.tenant_id, r.installation_id, r.work_id, r.call_started_at, r.completed_at,
           a.tenant_id AS chat_tenant, a.installation_id AS chat_installation,
           a.thread_id, a.operation_id, a.payload->'data' AS d
    FROM sources r JOIN eva_core.operational_events a
      ON a.event_type='TOOL_REQUEST_ADMITTED' AND a.sequence=1
     AND r.source_count=1 AND (r.chat_tenant,r.chat_installation)=(a.tenant_id,a.installation_id)
     AND a.thread_id='tool:'||a.operation_id
     AND a.payload->'data'->>'execution_namespace'=r.namespace
     AND a.payload->'data'->>'source_message_id'=r.source->>'message_id'
     AND a.payload->'data'->>'conversation_id'=r.source->>'conversation_id'
     AND a.payload->'data'->>'principal_id'=r.source->>'principal_id'
    -- The admission timestamp belongs to the original question. Date the call
    -- using its preparation and dispatch, which use the actual worker clock.
    WHERE a.payload->'data'->>'action_name' IN ('home_assistant_request',
          'read_home_assistant_inventory','research_current_options','use_connector_tool')
), steps AS (
    SELECT a.*, p.occurred_at AS prepared, x.occurred_at AS terminal_at,
           x.event_type AS outcome,
           CASE WHEN a.d->>'action_name'='use_connector_tool'
                THEN 'connector:'||nullif(a.d->'action_arguments'->>'tool_id','')
                ELSE a.d->>'action_name' END AS route,
           x.event_type='TOOL_EXECUTED' AND x.payload->'data'->'dispatch'->'accepted'='true'::jsonb AS executed,
           v.event_type='STATE_VERIFIED' AND v.payload->'data'->'proof'->'expected'=a.d->'request_expected_proof'
             AND v.payload->'data'->'proof'->'observed'=a.d->'request_expected_proof' AS verified
    FROM admissions a JOIN eva_core.operational_events p
      ON (p.tenant_id,p.installation_id,p.thread_id,p.operation_id) =
         (a.chat_tenant,a.chat_installation,a.thread_id,a.operation_id)
     AND p.sequence=2 AND p.event_type='TOOL_PREPARED'
     AND p.occurred_at BETWEEN a.call_started_at AND a.completed_at
     AND p.payload->'data'->>'tool_name'=a.d->>'request_tool_name'
     AND p.payload->'data'->'expected_proof'=a.d->'request_expected_proof'
     AND p.payload->'data'->'arguments'=a.d->'request_arguments'
    LEFT JOIN eva_core.operational_events x
      ON (x.tenant_id,x.installation_id,x.thread_id,x.operation_id) =
         (p.tenant_id,p.installation_id,p.thread_id,p.operation_id)
     AND x.sequence=3 AND x.occurred_at BETWEEN p.occurred_at AND a.completed_at
    LEFT JOIN eva_core.operational_events v
      ON (v.tenant_id,v.installation_id,v.thread_id,v.operation_id) =
         (x.tenant_id,x.installation_id,x.thread_id,x.operation_id)
     AND v.sequence=4 AND v.occurred_at BETWEEN x.occurred_at AND a.completed_at
), per_goal AS (
    SELECT r.tenant_id, r.installation_id, r.work_id, r.saved,
           count(DISTINCT a.thread_id) AS steps,
           bool_or(a.outcome='TOOL_REJECTED') AS rejected,
           bool_or(a.outcome='RECOVERY_FAILED') AS uncertain,
           bool_or(b.executed) AS different_executed,
           bool_or(b.executed AND b.verified AND b.d->'request_expected_proof'=a.d->'request_expected_proof'
             AND jsonb_typeof(a.d->'request_expected_proof')='object'
             AND a.d->'request_expected_proof'<>'{}'::jsonb) AS same_proof
    FROM roots r LEFT JOIN steps a USING (tenant_id,installation_id,work_id)
    LEFT JOIN steps b
      ON (b.tenant_id,b.installation_id,b.work_id,b.chat_tenant,b.chat_installation)=
         (a.tenant_id,a.installation_id,a.work_id,a.chat_tenant,a.chat_installation)
     AND a.outcome IN ('TOOL_REJECTED','RECOVERY_FAILED') AND b.prepared>a.terminal_at
     AND a.route<>b.route AND a.thread_id<>b.thread_id
    GROUP BY r.tenant_id,r.installation_id,r.work_id,r.saved
)
SELECT count(*) AS started_and_closed, count(*) FILTER (WHERE steps>0) AS with_evidence,
       count(*) FILTER (WHERE rejected) AS rejected, count(*) FILTER (WHERE uncertain) AS uncertain,
       count(*) FILTER (WHERE different_executed) AS later_other_tool,
       count(*) FILTER (WHERE same_proof) AS other_tool_same_check,
       count(*) FILTER (WHERE same_proof AND saved) AS saved_after_same_check
FROM per_goal;
