
SELECT NOT (
    EXISTS (SELECT FROM pg_stat_activity WHERE backend_type='client backend'
            AND pid<>pg_backend_pid() AND state IS DISTINCT FROM 'idle')
 OR EXISTS (SELECT FROM pg_locks WHERE locktype='advisory')
 OR EXISTS (SELECT FROM eva_core.ingress_requests WHERE claim_expires_at>now()
            OR (admitted_deadline>now() AND decided_at IS NULL))
 OR EXISTS (SELECT FROM eva_core.delegated_work_runs WHERE lease_expires_at>now()
            OR state NOT IN ('needs_help','succeeded','verified','failed','stopped','ambiguous'))
 OR EXISTS (SELECT FROM eva_core.operational_checkpoints WHERE status NOT IN ('completed','cancelled')
            AND phase != 'memory_storage_retained' AND (
                updated_at>now()-interval '3 minutes'
                OR (phase='scheduled' AND (status!='active' OR deadline IS NULL
                    OR deadline<=now()+interval '3 minutes'))
                OR (deadline>now() AND phase NOT IN ('memory_storage_reserved','scheduled'))
                OR phase IN ('memory_retaining','memory_dream_dispatched','memory_storage_removing')))
 OR EXISTS (SELECT FROM eva_core.conversations WHERE updated_at>now()-interval '3 minutes')
);
