"""Choose the installed task engine before any claim or external effect."""
from functools import cache
from importlib import import_module


RECEIPT_FEATURES = {
    "CONTEXT_SELECTION_VERSION": ("receipt_slice_candidates", "rank_working_reads"),
    "RECEIPT_INDEX_VERSION": ("ReceiptIndex", "literal_view"),
    "CONTEXT_PLAN_VERSION": (
        "research_checkpoint_due", "saved_work_progress", "progress_snapshots",
        "context_selection_rows", "working_artifact_page_calls", "deferred_read_index",
    ),
    "RECEIPT_RENDER_VERSION": ("receipt_projection", "render_receipts", "referenced_calls"),
    "RECEIPT_INPUT_VERSION": ("receipt_pairs", "receipt_phase_input", "receipt_navigation"),
    "WORKING_CONTEXT_VERSION": ("retain_working_reads",),
}


@cache
def engine():
    native = import_module("eva_dialogue_rs")
    if getattr(native, "INTERFACE_VERSION", None) != 2 or getattr(native, "ACTIONS_VERSION", None) != 2 or any(
        getattr(native, feature, None) != 1 for feature in (
            "CHANNEL_VERSION", "CONSOLIDATION_VERSION", "STAGE_PROJECTION_VERSION",
            "OBSERVATION_VERSION", "WALL_PROJECTION_VERSION",
            "TASK_RUNTIME_VERSION", "SENSORY_AGE_VERSION", "SENSOR_ROUTING_VERSION", "INITIATIVE_VERSION",
            "HEARTBEAT_CONDITION_VERSION", "ROOM_SIGNAL_VERSION", "MICROPHONE_VERSION",
            "RECALL_SIZE_VERSION", "RECORDER_VERSION",
            "APPLIANCE_VERSION", "POLICY_VERSION", "SCHEDULING_VERSION", "TIMELINE_VERSION", "WORK_VERSION",
        )
    ) or not all(
        callable(getattr(native, name, None))
        for name in (
            "school_active_student", "school_grades", "school_facts", "school_command", "school_overview",
            "somtoday_origin", "somtoday_table", "somtoday_read", "somtoday_week", "somtoday_lessons",
            "somtoday_date", "somtoday_task", "somtoday_pending", "somtoday_grades",
            "validate_steps",
            "component_observe", "component_executions", "component_command", "component_usage",
            "component_budget", "component_cleanup", "component_launch", "component_settings",
            "component_check", "component_sse",
            "resident_attention", "attention_quiet_hours", "attention_route", "attention_source_watch",
            "attention_reference",
            "chain_intent_matches", "chain_capability_matches", "chain_attempt_matches", "chain_provider_valid",
            "chain_effect_matches",
            "build_program_source", "build_program_input", "parse_program_report",
            "adjustment", "component_ancestor_usage", "component_bind_release", "component_binding",
            "component_content", "component_draft", "component_execution", "component_lifecycle_origin",
            "component_path", "component_release", "component_usage_summary", "continuity_allowed",
            "continuity_content", "continuity_day", "continuity_delivered", "continuity_filter",
            "continuity_fragment", "continuity_matches", "continuity_window", "conversation_arguments",
            "conversation_artifact", "conversation_batch", "conversation_checkpoint", "conversation_choice",
            "conversation_claim", "conversation_committed", "conversation_compaction",
            "conversation_current_document", "conversation_document", "conversation_event",
            "conversation_hintable", "conversation_intent", "conversation_journal_data", "conversation_plan",
            "conversation_receipt", "conversation_recent", "conversation_record", "conversation_repeat",
            "conversation_source", "conversation_usage", "current_cue", "current_learning_chain",
            "dashboard_cloud", "dashboard_device", "dashboard_goal", "dashboard_goal_arguments",
            "dashboard_goal_payload", "dashboard_household", "dashboard_memory_change",
            "dashboard_memory_input", "dashboard_mutation", "dashboard_ndjson", "dashboard_provision_receipt",
            "dashboard_result", "dashboard_reviews", "dashboard_source_id", "dashboard_source_page",
            "dashboard_stimulus", "dashboard_subscriptions", "dashboard_wire_turn", "development_comparison",
            "development_context", "development_criteria", "development_deltas", "development_resolve",
            "development_select", "development_validate", "directory_bindings", "directory_invite",
            "directory_owner", "directory_secret", "dispatch_binding", "dispatch_claim", "dispatch_contact",
            "dispatch_contacts", "dispatch_current", "dispatch_feedback", "dispatch_inbound",
            "dispatch_message", "dispatch_payload", "dispatch_prepare", "dispatch_private", "dispatch_proof",
            "dispatch_rebound", "dispatch_receipt", "dispatch_recipient", "dispatch_redact", "dispatch_reply",
            "dispatch_restore", "dispatch_saved", "dispatch_stop", "dispatch_voice", "eligible_query",
            "fanout_index", "fanout_matches", "fanout_parse", "fanout_payload", "fanout_result",
            "fanout_validate", "feedback_history", "initiative_calendar_member", "initiative_calendar_rows",
            "initiative_escalation", "initiative_exchange", "initiative_house_due", "initiative_private_check",
            "initiative_private_evaluate", "initiative_project_choices", "initiative_projects",
            "initiative_review", "initiative_review_hint", "initiative_review_sources", "installed_source_page",
            "learning_context", "learning_entry", "learning_feedback", "learning_record", "learning_reference",
            "learning_timestamp", "local_only", "local_preference", "memory_document_fields",
            "memory_dream_count", "memory_dream_documents", "memory_dream_members", "memory_dream_operation",
            "memory_event_parts", "memory_observation_candidates", "memory_prefix", "memory_recall_select",
            "memory_source_erasure", "memory_source_scope", "outcome_evolve", "outcome_predict",
            "outcome_valid", "outcome_validate", "possible_reuse", "preference_hint", "previous_exchange",
            "reuse_allowed", "sensor_capabilities", "sensor_claim_current", "sensor_contact_authority",
            "sensor_cooldown", "sensor_decision", "sensor_entities", "sensor_failure_anchor",
            "sensor_household_event", "sensor_latest", "sensor_needs_read", "sensor_observed",
            "sensor_original_ids", "sensor_prepared", "sensor_private_contacts", "sensor_projection",
            "sensor_recovery_history", "sensor_retryable", "sensor_reusable_silence", "sensor_revalidated",
            "sensor_review_sources", "sensor_selectors", "sensor_stale", "sensor_successor", "sensor_time",
            "sensor_validate_source", "stored_pages", "stored_selections", "unavailable_preference",
            "withdrawn", "without_local_adjustments",
            "expression_once", "sensory_once", "revalidate_once",
            "cron_next", "cron_parse",
            "consolidation_strings", "consolidation_memory", "consolidation_knowledge",
            "consolidation_tasks", "consolidation_history", "consolidation_metrics",
            "stage_providers", "stage_tasks", "stage_welcomes",
            "observation_key", "observation_members", "observation_history", "wall_entities",
            "action_names", "action_available", "action_providers", "action_continuations",
            "action_step", "action_interests", "action_pending", "action_execute", "action_explicit", "action_reuse",
            "worker_release_orders", "worker_idle_delays", "related_work", "stop_related_work",
            "delivery_outcome", "checked_explanation", "step_limit_notice", "work_strategy_context",
            "completed_tool_evidence", "human_rejection", "skill_followup_allowed", "invalid_build_checks",
            "skill_instructions", "recovery_guidance",
            "background_guidance", "progress_advances", "service_fields", "receipt_failures", "only_discovery",
            "work_claim", "work_start", "work_terminal", "work_row", "work_result", "work_usage", "work_card", "work_effect",
            "spoken_numbers", "dashboard_number",
            "client_permitted", "restore_sessions", "persist_sessions", "renew_session",
            "wall_health", "asset_not_modified",
            "policy_access", "policy_budget", "policy_owner_edge", "policy_home", "policy_domain", "policy_cloud",
            "guest_turn", "private_text", "return_route", "whatsapp",
            "schedule_normalize", "schedule_window", "schedule_next", "schedule_expired", "schedule_receipt", "schedule_annotate",
            "automation_times", "automation_rows", "automation_due", "automation_update", "automation_claim", "automation_finish",
            "timeline_payload", "timeline_state", "timeline_event", "timeline_restore", "timeline_load",
            "timeline_history", "timeline_group", "timeline_verify", "timeline_rebuild", "timeline_values", "timeline_recovery", "timeline_isolation",
            "private_orientation_context",
            "work_context_metadata", "group_slot", "admitted", "continue_group", "PublicReads",
            "chain_steps", "chain_admitted", "chain_authority", "validate_memory_write", "recollect_memory",
            "person_projection", "person_context_fact_ids", "owner_card_evidence",
            "routine_decision", "fit_private_recall",
            "heartbeat_tick", "execute_trigger", "ingest_event", "room_decay", "room_ingest",
            "mail", "calendar", "state_key", "stale_batch",
            "initiative_once", "idle_capacity", "recorder_matches", "sample_decision", "publication", "speaker_fresh",
        )
    ):
        raise ImportError("Incompatible Eva background task library")
    for version, functions in RECEIPT_FEATURES.items():
        if getattr(native, version, None) != 1 or any(
            not callable(getattr(native, name, None)) for name in functions
        ):
            raise ImportError(f"Incompatible Eva receipt library: {version}")
    return native


def require_runtime() -> None:
    """Reject mixed releases before acknowledging work or a cached health probe."""
    dialogue = engine()
    text = import_module("eva_text_rs")
    versions = getattr(dialogue, "DIRECT_CYCLE_VERSION", None), getattr(text, "RENDER_PARTS_VERSION", None)
    if versions != (1, 1) or getattr(text, "SELECTION_VERSION", None) != 3 or any(
        getattr(text, key, None) != 1 for key in ("WYOMING_VERSION", "SPEECH_PCM_VERSION", "BIOMETRICS_VERSION", "FACE_VERSION", "MODEL_ADAPTER_VERSION")
    ) or any(
        not callable(getattr(text, name, None)) for name in (
            "collect_conversation_events", "collect_research_events", "inventory_projection", "presence_lookup", "presence_store", "presence_forget",
            "memory_run", "memory_recover", "memory_reflection_candidates",
            "voiceprint", "speaker_spaces", "speaker_score", "speaker_embedding", "enroll_vectors",
            "speaker_signal", "speaker_result", "speaker_profile_stats", "rank_titles", "camera_context",
            "expire_stage", "stage_cards", "stage_home", "ha_room", "ha_query", "ha_matches", "ha_calendar",
            "qr_matrix", "qr_svg",
            "contact_spoken", "contact_prompt", "contact_reference", "contact_memory", "contact_reply",
            "contact_moment", "contact_scene", "contact_cue", "contact_examples",
            "form_plain", "form_info", "form_shape", "form_plan", "form_targets", "form_fingerprint",
            "form_consent", "form_matches", "form_submission",
            "ha_entity", "ha_history_entities", "ha_binary", "ha_automation_targets", "ha_light_targets",
            "ha_all_lights", "ha_light_group", "ha_command_fields", "ha_read_args", "ha_read_state",
            "ha_read_history", "ha_partition_history", "ha_observed",
            "ha_exact_readback_path", "ha_rest_change_verified",
            "ha_inventory", "ha_inventory_query", "ha_inventory_validate", "ha_inventory_page",
            "ha_automation_summary", "ha_automation_selection", "ha_automation_results",
            "learned_terms", "learned_mentions", "learned_label", "learned_lookup", "learned_source",
            "learned_read", "learned_result", "learned_first", "learned_save", "learned_resolve",
            "VoiceInputs", "VoiceSampleGate", "form_preview", "model_catalog", "model_failed_read",
            "model_history", "model_preference", "model_tools", "site_action", "site_candidate", "site_clean",
            "site_control", "site_delivery", "site_digest", "site_header", "site_host", "site_https",
            "site_intercept", "site_mentions_url", "site_navigation", "site_next", "site_oauth", "site_payload",
            "site_permit", "site_proof", "site_receipt", "site_recheck", "site_revocation", "site_risky_target",
            "site_schedule", "site_screen", "site_stage", "site_states", "site_values", "site_wire",
            "stage_animation", "stage_authenticate", "stage_conjure", "stage_dashboard", "stage_dismiss",
            "stage_grant_edit", "stage_grants", "stage_hide_spotlight", "stage_operation",
            "stage_operation_name", "stage_pair", "stage_shopping_add", "stage_shopping_edit", "stage_spoken",
            "stage_theme", "voice_authority_token", "voice_binding_barrier", "voice_client_id", "voice_fact",
            "voice_fact_key", "voice_fact_target", "voice_followup", "voice_household", "voice_input_valid",
            "voice_kind", "voice_owner_card", "voice_policy_active", "voice_policy_devices",
            "voice_policy_member", "voice_recent", "voice_room", "voice_status", "voice_weather",
            "gateway_catalog", "gateway_field_hint", "telegram_updates", "telegram_reply_source",
            "valid_json_tree", "microphone_offer", "clean_voice_fact", "speaker_display_name",
            "snapshot_window", "face_unit", "face_packed", "face_cosine", "face_cluster", "face_correction_quality",
            "face_vector", "face_candidate", "face_quality", "face_plausible", "face_clear_match", "face_confirmed",
            "pcm_peak", "pcm_wake", "pcm_edges", "pcm_level", "pcm_floats", "pcm_cadence",
            "camera_frame", "WyomingDecoder", "pcm_normalize", "clean_spoken_dutch", "split_spoken_dutch_chunks", "direct_tools", "compact_catalog",
            "PcmPacketizer", "DisplaySpeechWindow", "clean_text_for_tts",
            "voice_request", "voice_created", "voice_completion",
            "SpeechChunks", "spoken_text", "render_parts", "literal_parts",
        )
    ):
        raise ImportError("Install the matching Eva Rust runtime before starting the service")
