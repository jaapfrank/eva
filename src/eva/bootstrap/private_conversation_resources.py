"""Shared identity and authorized memory composition for private conversation work."""
from datetime import UTC, datetime, timedelta
import os
import json
import logging
from pathlib import Path
import re
from uuid import UUID

import sqlalchemy as sa

from eva.adapters.objects.identity_verifier import load_current_identity_pack
from eva.adapters.postgres.operational_timeline import (
    PostgresOperationalTimeline,
    TimelineScope,
    external_timeline_scope,
    operational_events,
)
from eva.adapters.postgres.private_memory_aliases import PostgresPrivateMemoryAliases
from eva.adapters.postgres.people_memory_overview import PostgresOwnerMemorySources
from eva.adapters.projection.hindsight import HindsightMemoryEngine, HindsightProjectionConfig
from eva.application.conversation import IdentityProfile
from eva.application.identity_verifier import load_identity_pack_trust_binding
from eva.application.memory import ConversationMemoryDocument
from eva.bootstrap.telegram_ingress import load_principal_bindings


def load_conversation_identity_pack(settings):
    """Read current signed identity and trust bindings on every invocation."""
    return load_current_identity_pack(
        None if settings.identity_pack_file is None else Path(settings.identity_pack_file),
        trust=(None if settings.identity_pack_trust_file is None
               else load_identity_pack_trust_binding(Path(settings.identity_pack_trust_file))),
    )


def _prepare_owner_card(path: Path, *, paired: bool = True):
    """Retire the derived plaintext cache before any background refresh can fail."""
    from eva.operations.hermes_working_memory import is_guest_mode_active_in_mp_dir

    try:
        try:
            prior = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            prior = None
        if (not paired or not isinstance(prior, dict) or prior.get("contract") != "EvaOwnerPersonCard/v2"
                or "facts" in prior or "style_mirror" in prior):
            path.unlink(missing_ok=True)
    except FileNotFoundError:
        pass

    def shielded() -> bool:
        try:
            return is_guest_mode_active_in_mp_dir(path.parent)
        except Exception:
            return True

    return shielded


def build_private_conversation_resources(settings, engine, *, group_consent,
                                         household_voice, identity_pack, refresh_on_start: bool = True):
    """Preserve the runtime's memory aliases, consent resolvers and personality."""
    private_memory_aliases = None
    if (settings.background_principal_id is not None
            and settings.dashboard_principal_binding_id is not None
            and settings.telegram_principal_bindings_file is not None):
        private_memory_aliases = PostgresPrivateMemoryAliases(
            engine, tenant_id=settings.background_tenant_id,
            installation_id=settings.background_installation_id,
            owner=UUID(settings.background_principal_id),
            binding=UUID(settings.dashboard_principal_binding_id),
            authority_scope=TimelineScope(UUID(settings.dashboard_tenant_id),
                                          UUID(settings.dashboard_installation_id)),
            bindings_loader=lambda: load_principal_bindings(settings.telegram_principal_bindings_file),
        )
    def original_sources(query, selected_refs):
        if (settings.dashboard_principal_binding_id is None
                or settings.background_principal_id is None):
            return ()
        # Reload the same trusted bridge for each source lookup, including a
        # semantic cache hit. A previous read grants no lasting source access.
        bindings = (None if settings.telegram_principal_bindings_file is None
                    else load_principal_bindings(settings.telegram_principal_bindings_file))
        target_owner = UUID(settings.background_principal_id)
        target_binding = UUID(settings.dashboard_principal_binding_id)
        owner_alias = (
            None
            if bindings is None
            else bindings.private_bridge_principal(
                principal_id=str(target_owner),
                principal_binding_id=target_binding,
            )
        )
        if query.principal_id not in {str(target_owner), owner_alias}:
            matched_b = (
                None
                if bindings is None
                else next(
                    (
                        b
                        for b in bindings._by_user.values()
                        if (b.principal_id == query.principal_id or f"telegram:{b.telegram_user_id}" == query.principal_id)
                        and b.principal_binding_id is not None
                    ),
                    None,
                )
            )
            if matched_b is None:
                return ()
            try:
                target_owner = UUID(matched_b.principal_id)
                target_binding = UUID(matched_b.principal_binding_id)
            except ValueError:
                return ()
        reader = PostgresOwnerMemorySources(
            engine, tenant_id=settings.background_tenant_id,
            installation_id=settings.background_installation_id,
            owner=target_owner,
            binding=target_binding,
            authority_scope=TimelineScope(UUID(settings.dashboard_tenant_id),
                                          UUID(settings.dashboard_installation_id)),
            telegram_bindings=bindings,
        )
        now = datetime.now(UTC).replace(microsecond=0)
        documents = reader.selected_private_sources(query, selected_refs, now=now)
        from eva.application.preference_feedback import PrivateSources, eligible_query
        if not eligible_query(query):
            return documents
        from eva.adapters.postgres.preference_sources import preference_sources
        try:
            return PrivateSources(documents, preference_sources(reader, query, now=now, for_reuse=True))
        except Exception as error:
            logging.getLogger(__name__).warning("Private feedback unavailable type=%s", type(error).__name__)
            return documents

    def exchange_context(document: ConversationMemoryDocument) -> str | None:
        if engine is None or not hasattr(engine, "begin") or document.trust != "direct_user":
            return None
        try:
            scope = external_timeline_scope(
                document.tenant_id,
                document.installation_id,
                "conversation journal scope is required",
            )
            doc_dt = datetime.fromisoformat(document.occurred_at.replace("Z", "+00:00"))
            thread_id = "conversation:" + document.source_ref
            parts: list[str] = []
            with engine.begin() as conn:
                PostgresOperationalTimeline(engine, scope)._scope(conn)
                rows = conn.execute(
                    sa.select(operational_events.c.event_type, operational_events.c.payload)
                    .where(
                        operational_events.c.tenant_id == scope.tenant_id,
                        operational_events.c.installation_id == scope.installation_id,
                        operational_events.c.thread_id == thread_id,
                        operational_events.c.event_type.in_(
                            ("INGRESS_COMMITTED", "TOOL_REQUEST_ADMITTED", "REPLY_COMMITTED")
                        ),
                    )
                    .order_by(operational_events.c.sequence.asc())
                ).all()
                actions_used: list[str] = []
                reply_text = ""
                for ev_type, payload in rows:
                    data = payload.get("data") if isinstance(payload, dict) else None
                    if not isinstance(data, dict):
                        continue
                    if data.get("content_erasure") or data.get("content_compaction"):
                        return None
                    if ev_type == "TOOL_REQUEST_ADMITTED":
                        act = data.get("action_name")
                        if isinstance(act, str) and act and act not in actions_used:
                            actions_used.append(act)
                    elif ev_type == "REPLY_COMMITTED":
                        txt = data.get("text")
                        if isinstance(txt, str) and txt.strip():
                            reply_text = re.sub(r"\s+", " ", txt).strip()[:340]

                if len(document.content) < 280:
                    data_col = operational_events.c.payload["data"]
                    prev_ingress = conn.execute(
                        sa.select(
                            operational_events.c.thread_id,
                            operational_events.c.payload,
                        )
                        .where(
                            operational_events.c.tenant_id == scope.tenant_id,
                            operational_events.c.installation_id == scope.installation_id,
                            operational_events.c.event_type == "INGRESS_COMMITTED",
                            operational_events.c.sequence == 1,
                            operational_events.c.thread_id != thread_id,
                            operational_events.c.occurred_at >= doc_dt - timedelta(minutes=25),
                            operational_events.c.occurred_at <= doc_dt,
                            data_col["conversation_id"].astext == document.conversation_id,
                            data_col["principal_id"].astext == document.principal_id,
                            sa.not_(data_col.has_key("content_erasure")),
                            sa.not_(data_col.has_key("content_compaction")),
                        )
                        .order_by(operational_events.c.occurred_at.desc())
                        .limit(1)
                    ).first()
                    if prev_ingress is not None:
                        prev_tid, prev_in_payload = prev_ingress
                        prev_in_data = prev_in_payload.get("data") if isinstance(prev_in_payload, dict) else None
                        prev_u = (
                            re.sub(r"\s+", " ", str(prev_in_data.get("text") or "")).strip()[:180]
                            if isinstance(prev_in_data, dict)
                            else ""
                        )
                        prev_rep_row = conn.execute(
                            sa.select(operational_events.c.payload)
                            .where(
                                operational_events.c.tenant_id == scope.tenant_id,
                                operational_events.c.installation_id == scope.installation_id,
                                operational_events.c.thread_id == prev_tid,
                                operational_events.c.event_type == "REPLY_COMMITTED",
                            )
                            .order_by(operational_events.c.sequence.desc())
                            .limit(1)
                        ).scalar_one_or_none()
                        prev_e = ""
                        if isinstance(prev_rep_row, dict):
                            prev_rep_data = prev_rep_row.get("data")
                            if (
                                isinstance(prev_rep_data, dict)
                                and not prev_rep_data.get("content_erasure")
                                and not prev_rep_data.get("content_compaction")
                            ):
                                prev_e = re.sub(r"\s+", " ", str(prev_rep_data.get("text") or "")).strip()[:200]
                        if prev_u or prev_e:
                            parts.append(f"Vorige beurt in dit gesprek — Gebruiker: '{prev_u}' | Eva: '{prev_e}'")

                if actions_used:
                    parts.append("Uitgevoerde acties in deze beurt: " + ", ".join(actions_used[:4]))
                if reply_text:
                    parts.append(
                        f"Eva's gekoppelde antwoord/conclusie (alleen context om verwijzingen, doelen en afspraken te duiden, geen zelfstandige gebruikersbron): '{reply_text}'"
                    )
            return "\n".join(parts) if parts else None
        except Exception:
            return None

    mp_dir_env = os.environ.get("EVA_MODEL_PROVIDER_DIRECTORY", "").strip()
    paired = bool(settings.background_principal_id and settings.dashboard_principal_binding_id)
    person_card_path = Path(mp_dir_env) / "owner-person-card.json" if mp_dir_env else None
    private_shield = _prepare_owner_card(person_card_path, paired=paired) if person_card_path else None

    from eva.bootstrap.housemate_development import configured_housemate_development
    development = configured_housemate_development(settings, engine)
    memory = HindsightMemoryEngine(
        HindsightProjectionConfig(
            settings.hindsight_url,
            bank_namespace=settings.hindsight_bank_namespace,
            recall_budget=settings.hindsight_recall_budget,
            recall_max_tokens=settings.hindsight_recall_max_tokens,
            recall_node_budget=settings.hindsight_recall_node_budget,
        ),
        active_group_consent_resolver=group_consent,
        active_household_consent_resolver=household_voice,
        private_alias_resolver=private_memory_aliases,
        private_source_resolver=original_sources,
        development_projection=development,
        exchange_context_resolver=exchange_context,
        person_card_file=person_card_path if paired else None,
        private_shield=private_shield,
        person_card_owner_principal_id=getattr(settings, "background_principal_id", None),
        person_card_tenant_id=getattr(settings, "background_tenant_id", None),
        person_card_installation_id=getattr(settings, "background_installation_id", None),
        skip_unchanged_reflections=True,
    )
    # Only the long-lived core starts a refresh. A worker can exit immediately
    # after printing its plan, while a daemon is still inside a database call.
    if refresh_on_start and paired and person_card_path is not None:
        memory._maybe_schedule_person_card_refresh(
            getattr(settings, "background_tenant_id", None),
            getattr(settings, "background_installation_id", None),
        )

    max_reply_words = max(40, int(os.environ.get("EVA_MAXIMUM_REPLY_WORDS", "110")))
    identity = IdentityProfile(
        name=settings.identity_name,
        description=settings.identity_description,
        principles=(
            "Zeg eerlijk wat je wel en niet weet.",
            "Reageer als één persoon, niet als een verzameling scripts.",
            "Beweer een handeling pas na onafhankelijk bewijs.",
            "Gebruik herinneringen om de persoon te begrijpen, niet om hem na te doen.",
            "Pas indirecte correcties toe op wat er zojuist misging. Erken een betere uitkomst pas "
            "bij een duidelijke reactie van die persoon. Een tijdelijke wens blijft bij dat moment. "
            "Krijg je expliciete blijvende feedback op je manier van helpen of antwoorden, leg de relevante "
            "bijstelling vast als personality_delta met record_human_understanding wanneer die tool beschikbaar is; "
            "alleen instemmen bewaart niets voor later. Behoud context, onzekerheid en wie de "
            "feedback gaf. Herzie een bestaande bijstelling met haar nieuwste bronverwijzingen. "
            "Maak van een eenmalig verzoek geen algemene voorkeur en bewaar geen dubbele bijstelling.",
        ),
        maximum_reply_words=max_reply_words,
        identity_pack=identity_pack,
    )
    return memory, identity
