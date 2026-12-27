import EvaPolicy

open EvaPolicy

private def decStr : Decision → String
  | .allow => "allow"
  | .deny => "deny"

private def roleStr : PrincipalRole → String
  | .owner => "owner"
  | .family => "family"
  | .externalFamily => "external_family"
  | .knownContact => "known_contact"
  | .guest => "guest"

private def resJson : ResourceKind → String
  | .publicStage => "{\"kind\":\"public_stage\",\"target_person_id\":0}"
  | .householdData => "{\"kind\":\"household_data\",\"target_person_id\":0}"
  | .smartHomeControl => "{\"kind\":\"smart_home_control\",\"target_person_id\":0}"
  | .personMemory tid => s!"\{\"kind\":\"person_memory\",\"target_person_id\":{tid}}"
  | .vaultSecret => "{\"kind\":\"vault_secret\",\"target_person_id\":0}"
  | .systemExec => "{\"kind\":\"system_exec\",\"target_person_id\":0}"
  | .sudoAction => "{\"kind\":\"sudo_action\",\"target_person_id\":0}"

private def siteStr : SecFetchSite → String
  | .empty => ""
  | .noneSite => "none"
  | .sameOrigin => "same-origin"
  | .sameSite => "same-site"
  | .crossSite => "cross-site"
  | .invalid => "invalid"

private def domainClassStr : HaDomainClass → String
  | .safeHome => "safe_home"
  | .securityCritical => "security_critical"
  | .privilegedExec => "privileged_exec"

private def boolStr (b : Bool) : String := if b then "true" else "false"

-- Compact truth table. Each bit selects one field of PreferenceEvidence,
-- starting with privateTurn in bit 0. Every mask outside allowed_masks is false.
private def preferenceVector (count : Nat) : String :=
  let allowed := (List.range 128).filter fun mask =>
    reuseAllowed ⟨mask.testBit 0, mask.testBit 1, mask.testBit 2, mask.testBit 3,
                  mask.testBit 4, mask.testBit 5, mask.testBit 6, count⟩
  s!"    \{\"accepted_count\":{count},\"allowed_masks\":{allowed}}"

def main : IO Unit := do
  let accessCases : List (String × AccessContext × ResourceKind) := [
    ("guest_public_stage", ⟨.guest, 99, false, false⟩, .publicStage),
    ("guest_household_denied", ⟨.guest, 99, false, false⟩, .householdData),
    ("guest_smart_home_denied", ⟨.guest, 99, false, false⟩, .smartHomeControl),
    ("known_contact_public_stage_allowed", ⟨.knownContact, 50, false, false⟩, .publicStage),
    ("known_contact_household_denied", ⟨.knownContact, 50, false, false⟩, .householdData),
    ("known_contact_own_memory_denied", ⟨.knownContact, 50, false, false⟩, .personMemory 50),
    ("known_contact_smart_home_denied", ⟨.knownContact, 50, false, false⟩, .smartHomeControl),
    ("external_family_own_memory_allowed", ⟨.externalFamily, 30, false, false⟩, .personMemory 30),
    ("external_family_other_memory_denied", ⟨.externalFamily, 30, false, false⟩, .personMemory 1),
    ("external_family_household_denied", ⟨.externalFamily, 30, false, false⟩, .householdData),
    ("external_family_smart_home_denied", ⟨.externalFamily, 30, false, false⟩, .smartHomeControl),
    ("external_family_vault_denied", ⟨.externalFamily, 30, false, true⟩, .vaultSecret),
    ("family_household_allowed", ⟨.family, 2, false, false⟩, .householdData),
    ("family_smart_home_allowed", ⟨.family, 2, false, false⟩, .smartHomeControl),
    ("family_household_shield_denied", ⟨.family, 2, true, false⟩, .householdData),
    ("owner_own_memory_allowed", ⟨.owner, 1, false, true⟩, .personMemory 1),
    ("owner_other_person_memory_denied", ⟨.owner, 1, false, true⟩, .personMemory 2),
    ("family_own_memory_allowed", ⟨.family, 2, false, false⟩, .personMemory 2),
    ("family_vault_denied", ⟨.family, 2, false, true⟩, .vaultSecret),
    ("owner_sudo_without_mandate_denied", ⟨.owner, 1, false, false⟩, .sudoAction),
    ("owner_sudo_with_mandate_allowed", ⟨.owner, 1, false, true⟩, .sudoAction),
    ("owner_sudo_under_shield_denied", ⟨.owner, 1, true, true⟩, .sudoAction),
    ("owner_system_exec_allowed", ⟨.owner, 1, false, true⟩, .systemExec)
  ]

  let mut accessJson : List String := []
  for (name, ctx, res) in accessCases do
    let d := decideAccess ctx res
    let row :=
      s!"    \{\"name\":\"{name}\",\"role\":\"{roleStr ctx.role}\",\"person_id\":{ctx.personId}," ++
      s!"\"guest_shield\":{boolStr ctx.guestShield},\"mandate_valid\":{boolStr ctx.mandateValid}," ++
      s!"\"resource\":{resJson res},\"expected\":\"{decStr d}\"}"
    accessJson := accessJson ++ [row]

  let cfg : BudgetConfig := ⟨4000, 6, 1800⟩
  let budgetCases : List (String × BudgetState × BudgetRequest) := [
    ("within_bounds_allowed", ⟨1200, 2⟩, ⟨800, 1800, false⟩),
    ("duplicate_denied", ⟨0, 0⟩, ⟨200, 3600, true⟩),
    ("token_overflow_denied", ⟨3500, 1⟩, ⟨600, 2000, false⟩),
    ("step_cap_denied", ⟨1000, 6⟩, ⟨200, 2000, false⟩),
    ("cooldown_too_short_denied", ⟨500, 1⟩, ⟨200, 900, false⟩)
  ]

  let mut budgetJson : List String := []
  for (name, st, req) in budgetCases do
    let d := decideBackgroundBudget cfg st req
    let row :=
      s!"    \{\"name\":\"{name}\",\"max_tokens\":{cfg.maxTokens},\"max_steps\":{cfg.maxSteps}," ++
      s!"\"min_cooldown_sec\":{cfg.minCooldownSec},\"tokens_spent\":{st.tokensSpent}," ++
      s!"\"steps_taken\":{st.stepsTaken},\"requested_tokens\":{req.requestedTokens}," ++
      s!"\"elapsed_cooldown_sec\":{req.elapsedCooldownSec},\"duplicate_payload\":{boolStr req.duplicatePayload}," ++
      s!"\"expected\":\"{decStr d}\"}"
    budgetJson := budgetJson ++ [row]

  let edgeCases : List (String × OwnerEdgeRequest) := [
    ("loopback_same_origin_allowed", ⟨true, true, true, true, false, false, false, false, true, false, false, .sameOrigin⟩),
    ("non_loopback_denied", ⟨false, true, true, true, false, false, false, false, true, false, false, .sameOrigin⟩),
    ("voice_post_missing_origin_denied", ⟨true, true, false, false, false, true, false, false, true, false, false, .sameOrigin⟩),
    ("voice_post_matching_origin_allowed", ⟨true, true, true, true, false, true, false, false, true, false, false, .sameOrigin⟩),
    ("embedded_iframe_cross_site_denied", ⟨true, true, false, false, false, false, false, true, true, true, false, .crossSite⟩),
    ("top_level_shell_nav_cross_site_allowed", ⟨true, true, false, false, false, false, false, false, true, true, true, .crossSite⟩)
  ]

  let mut edgeJson : List String := []
  for (name, req) in edgeCases do
    let d := decideOwnerEdge req
    let row :=
      s!"    \{\"name\":\"{name}\",\"is_loopback\":{boolStr req.isLoopback}," ++
      s!"\"valid_host_and_path\":{boolStr req.validHostAndPath},\"has_origin\":{boolStr req.hasOrigin}," ++
      s!"\"origin_matches_expected\":{boolStr req.originMatchesExpected}," ++
      s!"\"is_voice_route_invalid\":{boolStr req.isVoiceRouteInvalid}," ++
      s!"\"is_voice_post\":{boolStr req.isVoicePost}," ++
      s!"\"is_package_callback\":{boolStr req.isPackageCallback}," ++
      s!"\"is_embedded_dest\":{boolStr req.isEmbeddedDest}," ++
      s!"\"is_dashboard_path\":{boolStr req.isDashboardPath}," ++
      s!"\"is_shell_nav_path\":{boolStr req.isShellNavPath}," ++
      s!"\"is_top_level_get_doc\":{boolStr req.isTopLevelGetDoc}," ++
      s!"\"sec_fetch_site\":\"{siteStr req.secFetchSite}\"," ++
      s!"\"expected\":\"{decStr d}\"}"
    edgeJson := edgeJson ++ [row]

  let smartHomeCases : List (String × SmartHomeRequest) := [
    ("owner_safe_home_allowed", ⟨.owner, false, false, .safeHome, true⟩),
    ("family_safe_home_allowed", ⟨.family, false, false, .safeHome, true⟩),
    ("owner_security_critical_lock_denied", ⟨.owner, false, false, .securityCritical, true⟩),
    ("owner_privileged_exec_shell_denied", ⟨.owner, false, false, .privilegedExec, true⟩),
    ("owner_safe_home_under_shield_denied", ⟨.owner, true, false, .safeHome, true⟩),
    ("family_safe_home_under_guest_mode_denied", ⟨.family, false, true, .safeHome, false⟩),
    ("external_family_safe_home_denied", ⟨.externalFamily, false, false, .safeHome, false⟩),
    ("known_contact_safe_home_denied", ⟨.knownContact, false, false, .safeHome, false⟩),
    ("guest_safe_home_denied", ⟨.guest, false, false, .safeHome, false⟩)
  ]

  let mut smartHomeJson : List String := []
  for (name, req) in smartHomeCases do
    let d := decideSmartHomeAction req
    let row :=
      s!"    \{\"name\":\"{name}\",\"role\":\"{roleStr req.role}\"," ++
      s!"\"guest_shield\":{boolStr req.guestShield},\"guest_mode\":{boolStr req.guestMode}," ++
      s!"\"domain_class\":\"{domainClassStr req.domainClass}\",\"is_mutation\":{boolStr req.isMutation}," ++
      s!"\"expected\":\"{decStr d}\"}"
    smartHomeJson := smartHomeJson ++ [row]

  let failoverCases : List (String × CloudFailoverRequest) := [
    ("paid_failover_blocked_by_zero_euro_lock", ⟨false, true, true, true, false⟩),
    ("paid_failover_allowed_when_opted_in_and_cooling", ⟨true, true, true, true, false⟩),
    ("paid_failover_denied_when_primary_healthy", ⟨true, false, true, true, false⟩),
    ("paid_failover_denied_when_target_unready", ⟨true, true, true, false, true⟩),
    ("paid_failover_allowed_with_explicit_owner_override", ⟨false, false, true, true, true⟩),
    ("free_failover_allowed_when_primary_cooling", ⟨false, true, false, true, false⟩),
    ("free_failover_denied_when_primary_healthy", ⟨false, false, false, true, false⟩)
  ]

  let mut failoverJson : List String := []
  for (name, req) in failoverCases do
    let d := decideCloudFailover req
    let row :=
      s!"    \{\"name\":\"{name}\",\"auto_fallback_enabled\":{boolStr req.autoFallbackEnabled}," ++
      s!"\"primary_on_cooldown\":{boolStr req.primaryOnCooldown}," ++
      s!"\"is_target_paid_api\":{boolStr req.isTargetPaidApi}," ++
      s!"\"target_ready\":{boolStr req.targetReady}," ++
      s!"\"explicit_owner_override\":{boolStr req.explicitOwnerOverride}," ++
      s!"\"expected\":\"{decStr d}\"}"
    failoverJson := failoverJson ++ [row]

  let doc :=
    "{\n" ++
    "  \"contract\": \"EvaLeanPolicyVectors/v2\",\n" ++
    "  \"access_vectors\": [\n" ++ String.intercalate ",\n" accessJson ++ "\n  ],\n" ++
    "  \"budget_vectors\": [\n" ++ String.intercalate ",\n" budgetJson ++ "\n  ],\n" ++
    "  \"edge_vectors\": [\n" ++ String.intercalate ",\n" edgeJson ++ "\n  ],\n" ++
    "  \"smart_home_vectors\": [\n" ++ String.intercalate ",\n" smartHomeJson ++ "\n  ],\n" ++
    "  \"cloud_failover_vectors\": [\n" ++ String.intercalate ",\n" failoverJson ++ "\n  ],\n" ++
    "  \"preference_vectors\": [\n" ++
    String.intercalate ",\n" ([0, 1, 2, 3, 64].map preferenceVector) ++ "\n  ]\n" ++
    "}"
  IO.println doc
