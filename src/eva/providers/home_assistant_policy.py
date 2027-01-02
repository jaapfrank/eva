"""Home Assistant-owned presentation and ordinary-read conversation policy.

Pure metadata does not configure a provider, grant a capability or contact HA.
"""
READ_ACTIONS = frozenset({"read_home_assistant_inventory", "read_home_assistant_state",
                          "read_home_assistant_history", "home_assistant_request"})
OPENING_ACTIONS = frozenset({"control_or_read_smart_home"})


def source_guidance(turn, offered):
    """Expose the actual read contract, leaving the choice of tool to the model."""
    if not OPENING_ACTIONS.intersection(offered):
        return ""
    from eva.application.direct_contact import current_utterance
    from eva.providers.local_fact_route import question_key

    scope = ("read_local_fact kan alleen een zelfstandige lokale vraag afhandelen."
             if question_key(current_utterance(turn.text)) else
             "read_local_fact is voor deze beurt niet beschikbaar.")
    return (f"\n{scope} Gebruik voor actuele metingen read_climate. Leid bij vervolgvragen "
            "de grootheid en locatie af uit het gesprek. Laat target leeg als de exacte naam onbekend is. "
            "Kies uit de resultaten de passende sensor en vermeld de bron. Onderscheid een eigen meting "
            "van weergegevens en een ingestelde waarde. Een oude meting is geen actuele stand.")


DIRECT_ACTIONS = OPENING_ACTIONS | {"read_home_assistant_inventory", "home_assistant_request",
                                   "set_home_assistant_light", "set_home_assistant_switch"}
TOOL_GROUPS = (
    ("eva_home", "Use Home Assistant devices, services, states, history, and automations.",
     ("home_assistant_request", "read_home_assistant_inventory", "read_home_assistant_state", "read_home_assistant_history",
      "set_home_assistant_light", "set_home_assistant_switch", "create_home_assistant_state_automation", "create_home_assistant_advanced_state_automation")),
)
SERVICE_QUERY_GUIDANCE = ("When home_assistant_request is offered, it can complete a mandatory-response "
            "service query in one tool step. Its target_query='*' resolves the single real eligible "
            "entity inside the HA module; no earlier inventory or service-schema tool call is needed. "
            "Choose this combined route directly when the requested service and fields are known, "
            "for example weather/get_forecasts with type=daily. Set target_query before body_json, "
            "omit entity_id from the body, and let the module validate live metadata and ambiguity. "
            "The module's discovery fulfills the required source discovery; do not precede it with "
            "a separate inventory merely to learn the identifier. Unknown services/fields can still "
            "be discovered through the ordinary API. This metadata grants no authority.")
LOCAL_SOURCE_GUIDANCE = 'For questions about this household or its local environment, use relevant authorized Home Assistant data before public web lookup. For a question about whether a local service is connected or usable now, read relevant current integration/data evidence before answering, including when an earlier direct onboarding attempt failed. A remembered failure or missing MCP entry is not a current observation of all access. This includes discovering existing integrations, devices and their configuration URLs when investigating how a local service is connected. For integration status use the offered home_assistant_request WebSocket API with type config_entries/get, its domain filter when known, and bounded response selection. A current relevant integration-status result is enough to answer a plain connected/status question as loaded or not loaded. Stop once the requested fact is supported; do not inventory all devices, page unrelated entities or probe a separate direct API merely to reconfirm that fact. Read operational data when the user asks for it or it is necessary for the actual requested outcome. An entity registry entry alone does not establish a currently available entity state. The inventory has no integrations section: its domain/query filters apply only to entities. Use the offered inventory/API with a focused selection; a service absent from the MCP registry may already be available through HA. Distinguish an integration being loaded, actual current readable data, and a separate direct API connection. Do not infer credentials or new permissions from a device link. Discover only the needed entity domain or inventory section, then read the requested data through the offered tools. Check freshness, location and whether the result covers the requested time; a current state does not establish a future prediction. A verified tool receipt with success=false is still a failed API request. Use public lookup when local sources cannot answer. Simple reads stay in this conversation; do not start a background task merely to read a local source.'

API_SOURCE_GUIDANCE = 'For current states of multiple discovered entities, prefer one bounded POST /api/template with body_json containing a template, instead of a separate model/tool round trip per entity. Render explicit JSON records with entity_id, state and all attributes needed for the requested action or restoration; do not serialize HA State objects directly. Template collections returned by state_attr may be sets: convert collections to lists before embedding them in JSON, including group member IDs, and materialize map/select results with |list. Use ordinary JSON scalars, lists and dictionaries only. Include every requested entity, retain unknown/unavailable states, and check completeness, pagination and truncation. A grouped read can verify each target. Make a fresh read after every mutation phase; an earlier snapshot or service acknowledgement is not post-action proof.'


DIRECT_EFFECT_GUIDANCE = ('For ordinary light/switch on or off, choose the offered '
    'set_home_assistant_light or set_home_assistant_switch directly with the requested name or exact entity ID. '
    'If a reference or routine needs missing history, retrieve it before choosing the target or state. '
    'When an authorized current source resolves or corrects that reference to an exact entity ID, '
    'pass that ID rather than the old nickname. Ask if the source does not resolve the intended action. '
    'Those tools already resolve current targets, check ambiguity and permission, execute via the module, '
    'and independently read the resulting state. Their internal discovery fulfills source discovery: '
    'do not precede them with a separate inventory, state or service lookup merely to resolve that target. '
    'A verified state proof needs no second status lookup unless new evidence contradicts it. '
    'An ambiguous name remains a clarification; do not choose another matching lamp. '
    'For a plain control command fully satisfied by this one action, set finish_without_reply=true: '
    'the household does not want a success reply. Use false if any additional action or question '
    'remains, or the user explicitly asks for confirmation. Failures and ambiguity still require a useful reply. '
    'Set reusable_command=true only when the entire current utterance independently names this target and state, '
    'unconditionally and without needing earlier conversation, remembered preferences or an inferred location. '
    'References such as "that one", confirmations, conditions, corrections and combined requests must use false. '
    'Use the general API for operations beyond these offered effects, within its existing authority.')


def conversation_instructions(turn, available_names):
    instructions = (LOCAL_SOURCE_GUIDANCE,) if READ_ACTIONS.intersection(available_names) else ()
    if {"set_home_assistant_light", "set_home_assistant_switch"}.intersection(available_names):
        instructions += (DIRECT_EFFECT_GUIDANCE,)
    if "home_assistant_request" in available_names:
        instructions += (API_SOURCE_GUIDANCE,)
    return instructions


def visible_guidance(context: tuple[str, ...], available_names: tuple[str, ...]) -> tuple[str, ...]:
    active = conversation_instructions(None, available_names)
    omitted = tuple(rule for rule in (LOCAL_SOURCE_GUIDANCE, DIRECT_EFFECT_GUIDANCE, API_SOURCE_GUIDANCE)
                    if rule not in active)
    if "home_assistant_request" not in available_names:
        omitted += (SERVICE_QUERY_GUIDANCE,)
    return tuple(line for line in context if type(line) is not str or line not in omitted)


def contact_reply_allowed(turn, receipt):
    # Dispatch/observation authority remains with the registered tool port.
    return receipt.call.name in READ_ACTIONS
