/-
  Eva2 Formally Verified Privacy, Multi-Person, Smart-Home, Cost-Lock & Edge Policy Kernel (#14, #281)
  Complete constructive proofs without unfinished placeholders.
  Shared canonical decision semantics across Lean 4, `eva-native-rs` / `eva-edge-rs` (Rust), and Eva2 Python Core.
-/

namespace EvaPolicy

/-- Canonical 5-role household & social boundary model (`PersonDirectory`, #190). -/
inductive PrincipalRole where
  | owner
  | family
  | externalFamily
  | knownContact
  | guest
  deriving DecidableEq, Repr

inductive ResourceKind where
  | publicStage
  | householdData
  | smartHomeControl
  | personMemory (targetPersonId : Nat)
  | vaultSecret
  | systemExec
  | sudoAction
  deriving DecidableEq, Repr

inductive Decision where
  | allow
  | deny
  deriving DecidableEq, Repr

structure AccessContext where
  role : PrincipalRole
  personId : Nat
  guestShield : Bool
  mandateValid : Bool
  deriving DecidableEq, Repr

/-- Pure deterministic access-control evaluation across privacy shield, 5-role boundary, person isolation, and owner mandate. -/
def decideAccess (ctx : AccessContext) (res : ResourceKind) : Decision :=
  match res with
  | .publicStage => .allow
  | .householdData | .smartHomeControl =>
      if ctx.guestShield then .deny
      else match ctx.role with
        | .owner | .family => .allow
        | .externalFamily | .knownContact | .guest => .deny
  | .personMemory targetId =>
      if ctx.guestShield then .deny
      else match ctx.role with
        | .knownContact | .guest => .deny
        | .owner | .family | .externalFamily =>
            if ctx.personId == targetId then .allow else .deny
  | .vaultSecret | .systemExec | .sudoAction =>
      if ctx.guestShield then .deny
      else match ctx.role with
        | .owner => if ctx.mandateValid then .allow else .deny
        | .family | .externalFamily | .knownContact | .guest => .deny

/-- Theorem 1: Whenever the Guest Privacy Shield is active, every non-public resource is denied. -/
theorem guest_shield_blocks_sensitive
    (ctx : AccessContext) (res : ResourceKind)
    (hShield : ctx.guestShield = true)
    (hSensitive : res ≠ .publicStage) :
    decideAccess ctx res = .deny := by
  cases res with
  | publicStage => contradiction
  | householdData => simp [decideAccess, hShield]
  | smartHomeControl => simp [decideAccess, hShield]
  | personMemory _ => simp [decideAccess, hShield]
  | vaultSecret => simp [decideAccess, hShield]
  | systemExec => simp [decideAccess, hShield]
  | sudoAction => simp [decideAccess, hShield]

/-- Theorem 2a: A guest principal can never read household data, control smart home, read personal memory, vault secrets, or run system/sudo actions. -/
theorem guest_role_never_reads_private
    (ctx : AccessContext) (res : ResourceKind)
    (hGuest : ctx.role = .guest)
    (hSensitive : res ≠ .publicStage) :
    decideAccess ctx res = .deny := by
  cases res with
  | publicStage => contradiction
  | householdData =>
      cases hS : ctx.guestShield <;> simp [decideAccess, hGuest, hS]
  | smartHomeControl =>
      cases hS : ctx.guestShield <;> simp [decideAccess, hGuest, hS]
  | personMemory _ =>
      cases hS : ctx.guestShield <;> simp [decideAccess, hGuest, hS]
  | vaultSecret =>
      cases hS : ctx.guestShield <;> simp [decideAccess, hGuest, hS]
  | systemExec =>
      cases hS : ctx.guestShield <;> simp [decideAccess, hGuest, hS]
  | sudoAction =>
      cases hS : ctx.guestShield <;> simp [decideAccess, hGuest, hS]

/-- Theorem 2b: A known contact (`bekende`) is strictly confined to public stage; all private/home resources are denied. -/
theorem known_contact_never_reads_private
    (ctx : AccessContext) (res : ResourceKind)
    (hKnown : ctx.role = .knownContact)
    (hSensitive : res ≠ .publicStage) :
    decideAccess ctx res = .deny := by
  cases res with
  | publicStage => contradiction
  | householdData =>
      cases hS : ctx.guestShield <;> simp [decideAccess, hKnown, hS]
  | smartHomeControl =>
      cases hS : ctx.guestShield <;> simp [decideAccess, hKnown, hS]
  | personMemory _ =>
      cases hS : ctx.guestShield <;> simp [decideAccess, hKnown, hS]
  | vaultSecret =>
      cases hS : ctx.guestShield <;> simp [decideAccess, hKnown, hS]
  | systemExec =>
      cases hS : ctx.guestShield <;> simp [decideAccess, hKnown, hS]
  | sudoAction =>
      cases hS : ctx.guestShield <;> simp [decideAccess, hKnown, hS]

/-- Theorem 2c: External family (`familie_extern`), known contacts (`bekende`), and guests can never access local household data, smart home, vault, or privileged exec. -/
theorem non_household_never_controls_home
    (ctx : AccessContext) (res : ResourceKind)
    (hNonHome : ctx.role = .externalFamily ∨ ctx.role = .knownContact ∨ ctx.role = .guest)
    (hHomeRes :
      res = .householdData ∨
      res = .smartHomeControl ∨
      res = .vaultSecret ∨
      res = .systemExec ∨
      res = .sudoAction) :
    decideAccess ctx res = .deny := by
  rcases hNonHome with hR | hR | hR <;>
  rcases hHomeRes with hRes | hRes | hRes | hRes | hRes <;>
  cases hS : ctx.guestShield <;>
  simp [decideAccess, hR, hRes, hS]

/-- Theorem 3: Strict person-boundary isolation — no principal (not even owner/family/externalFamily) may read another person's private memory slot. -/
theorem cross_person_memory_always_denied
    (ctx : AccessContext) (targetId : Nat)
    (hDiff : ctx.personId ≠ targetId) :
    decideAccess ctx (.personMemory targetId) = .deny := by
  cases hS : ctx.guestShield with
  | true => simp [decideAccess, hS]
  | false =>
      cases hR : ctx.role with
      | guest => simp [decideAccess, hS, hR]
      | knownContact => simp [decideAccess, hS, hR]
      | owner => simp [decideAccess, hS, hR, hDiff]
      | family => simp [decideAccess, hS, hR, hDiff]
      | externalFamily => simp [decideAccess, hS, hR, hDiff]

/-- Theorem 4a: Vault secret access is allowed iff Guest Shield is off, principal is owner, and owner mandate is valid. -/
theorem vault_requires_owner_mandate
    (ctx : AccessContext) :
    decideAccess ctx .vaultSecret = .allow ↔
      (ctx.guestShield = false ∧ ctx.role = .owner ∧ ctx.mandateValid = true) := by
  cases hS : ctx.guestShield <;> cases hR : ctx.role <;> cases hM : ctx.mandateValid <;>
    simp [decideAccess, hS, hR, hM]

/-- Theorem 4b: System execution is allowed iff Guest Shield is off, principal is owner, and owner mandate is valid. -/
theorem system_exec_requires_owner_mandate
    (ctx : AccessContext) :
    decideAccess ctx .systemExec = .allow ↔
      (ctx.guestShield = false ∧ ctx.role = .owner ∧ ctx.mandateValid = true) := by
  cases hS : ctx.guestShield <;> cases hR : ctx.role <;> cases hM : ctx.mandateValid <;>
    simp [decideAccess, hS, hR, hM]

/-- Theorem 4c: Sudo execution is allowed iff Guest Shield is off, principal is owner, and owner mandate is valid. -/
theorem sudo_requires_owner_mandate
    (ctx : AccessContext) :
    decideAccess ctx .sudoAction = .allow ↔
      (ctx.guestShield = false ∧ ctx.role = .owner ∧ ctx.mandateValid = true) := by
  cases hS : ctx.guestShield <;> cases hR : ctx.role <;> cases hM : ctx.mandateValid <;>
    simp [decideAccess, hS, hR, hM]

-- =========================================================================
-- Autonomous Background Budget & Anti-Loop Gate (`WILL` / Consolidation)
-- =========================================================================

structure BudgetConfig where
  maxTokens : Nat
  maxSteps : Nat
  minCooldownSec : Nat
  deriving DecidableEq, Repr

structure BudgetState where
  tokensSpent : Nat
  stepsTaken : Nat
  deriving DecidableEq, Repr

structure BudgetRequest where
  requestedTokens : Nat
  elapsedCooldownSec : Nat
  duplicatePayload : Bool
  deriving DecidableEq, Repr

def decideBackgroundBudget
    (cfg : BudgetConfig) (st : BudgetState) (req : BudgetRequest) : Decision :=
  if req.duplicatePayload then
    .deny
  else if decide (st.tokensSpent + req.requestedTokens ≤ cfg.maxTokens) &&
          decide (st.stepsTaken < cfg.maxSteps) &&
          decide (cfg.minCooldownSec ≤ req.elapsedCooldownSec) then
    .allow
  else
    .deny

/-- Theorem 5: Duplicate autonomous triggers are unconditionally blocked before spending a single LLM token. -/
theorem duplicate_background_always_denied
    (cfg : BudgetConfig) (st : BudgetState) (req : BudgetRequest)
    (hDup : req.duplicatePayload = true) :
    decideBackgroundBudget cfg st req = .deny := by
  simp [decideBackgroundBudget, hDup]

/-- Theorem 6: Any allowed autonomous background step strictly respects token cap, step cap, and cooldown floor. -/
theorem background_allow_implies_bounds
    (cfg : BudgetConfig) (st : BudgetState) (req : BudgetRequest)
    (hAllow : decideBackgroundBudget cfg st req = .allow) :
    req.duplicatePayload = false ∧
    st.tokensSpent + req.requestedTokens ≤ cfg.maxTokens ∧
    st.stepsTaken < cfg.maxSteps ∧
    cfg.minCooldownSec ≤ req.elapsedCooldownSec := by
  unfold decideBackgroundBudget at hAllow
  cases hDup : req.duplicatePayload with
  | true => simp [hDup] at hAllow
  | false =>
      simp [hDup] at hAllow
      exact ⟨rfl, hAllow.1, hAllow.2.1, hAllow.2.2⟩

-- =========================================================================
-- Loopback Owner Proxy Security Policy (`:44711`)
-- =========================================================================

inductive SecFetchSite where
  | empty
  | noneSite
  | sameOrigin
  | sameSite
  | crossSite
  | invalid
  deriving DecidableEq, Repr

structure OwnerEdgeRequest where
  isLoopback : Bool
  validHostAndPath : Bool
  hasOrigin : Bool
  originMatchesExpected : Bool
  isVoiceRouteInvalid : Bool
  isVoicePost : Bool
  isPackageCallback : Bool
  isEmbeddedDest : Bool
  isDashboardPath : Bool
  isShellNavPath : Bool
  isTopLevelGetDoc : Bool
  secFetchSite : SecFetchSite
  deriving DecidableEq, Repr

def decideOwnerEdge (req : OwnerEdgeRequest) : Decision :=
  if !req.isLoopback || !req.validHostAndPath || req.isVoiceRouteInvalid then
    .deny
  else if req.isVoicePost && (!req.hasOrigin || !req.originMatchesExpected) then
    .deny
  else if req.hasOrigin && !req.originMatchesExpected && !req.isPackageCallback then
    .deny
  else if req.isEmbeddedDest && req.secFetchSite != .empty && req.secFetchSite != .sameOrigin then
    .deny
  else
    let siteOk :=
      match req.secFetchSite with
      | .empty | .noneSite | .sameOrigin => true
      | .crossSite => req.isPackageCallback || (req.isTopLevelGetDoc && req.isShellNavPath)
      | .sameSite => req.isPackageCallback || (req.isTopLevelGetDoc && req.isDashboardPath)
      | .invalid => false
    if siteOk && req.isDashboardPath then .allow else .deny

/-- Theorem 7: Non-loopback TCP peers can never pass the owner dashboard proxy under any header combination. -/
theorem non_loopback_edge_always_denied
    (req : OwnerEdgeRequest)
    (hRemote : req.isLoopback = false) :
    decideOwnerEdge req = .deny := by
  simp [decideOwnerEdge, hRemote]

/-- Theorem 8: Voice session POSTs without a matching expected Origin are always denied (CSRF protection). -/
theorem cross_origin_voice_post_always_denied
    (req : OwnerEdgeRequest)
    (hVoice : req.isVoicePost = true)
    (hBadOrigin : req.originMatchesExpected = false) :
    decideOwnerEdge req = .deny := by
  cases hL : req.isLoopback <;> cases hV : req.validHostAndPath <;>
    cases hR : req.isVoiceRouteInvalid <;> cases hO : req.hasOrigin <;>
    simp [decideOwnerEdge, hVoice, hBadOrigin, hL, hV, hR, hO]

-- =========================================================================
-- Smart-Home & Headless Home Assistant Safety Gate (#195, #281)
-- =========================================================================

inductive HaDomainClass where
  | safeHome
  | securityCritical
  | privilegedExec
  deriving DecidableEq, Repr

structure SmartHomeRequest where
  role : PrincipalRole
  guestShield : Bool
  guestMode : Bool
  domainClass : HaDomainClass
  isMutation : Bool
  deriving DecidableEq, Repr

/-- Pure deterministic smart-home & headless HA pairing safety gate. -/
def decideSmartHomeAction (req : SmartHomeRequest) : Decision :=
  if req.domainClass != .safeHome then
    .deny
  else if req.guestShield || req.guestMode then
    .deny
  else
    match req.role with
    | .owner | .family => .allow
    | .externalFamily | .knownContact | .guest => .deny

/-- Theorem 9: Security-critical (`lock`, `alarm_control_panel`) and privileged-exec (`shell_command`, `script`, `hassio`, `ssh`, etc.) domains are ALWAYS denied. -/
theorem forbidden_ha_domain_always_denied
    (req : SmartHomeRequest)
    (hBad : req.domainClass ≠ .safeHome) :
    decideSmartHomeAction req = .deny := by
  cases hD : req.domainClass with
  | safeHome => exact False.elim (hBad hD)
  | securityCritical => simp [decideSmartHomeAction, hD]
  | privilegedExec => simp [decideSmartHomeAction, hD]

/-- Theorem 10: Active privacy shield or guest mode unconditionally blocks smart-home control and headless pairing. -/
theorem privacy_or_guest_mode_blocks_smart_home
    (req : SmartHomeRequest)
    (hLocked : req.guestShield = true ∨ req.guestMode = true) :
    decideSmartHomeAction req = .deny := by
  rcases hLocked with hS | hG
  · cases hD : req.domainClass <;> simp [decideSmartHomeAction, hD, hS]
  · cases hD : req.domainClass <;> simp [decideSmartHomeAction, hD, hG]

/-- Theorem 11: Non-household roles (`externalFamily`, `knownContact`, `guest`) are always denied smart-home control. -/
theorem non_household_smart_home_always_denied
    (req : SmartHomeRequest)
    (hNonHome : req.role = .externalFamily ∨ req.role = .knownContact ∨ req.role = .guest) :
    decideSmartHomeAction req = .deny := by
  cases hD : req.domainClass <;>
  cases hS : req.guestShield <;>
  cases hG : req.guestMode <;>
  rcases hNonHome with hR | hR | hR <;>
  simp [decideSmartHomeAction, hD, hS, hG, hR]

-- =========================================================================
-- €0 Paid Cloud Failover Cost-Lock Policy (#79, #194, #281)
-- =========================================================================

structure CloudFailoverRequest where
  autoFallbackEnabled : Bool
  primaryOnCooldown : Bool
  isTargetPaidApi : Bool
  targetReady : Bool
  explicitOwnerOverride : Bool
  deriving DecidableEq, Repr

/-- Pure deterministic €0 cost-lock gate for model provider failover. -/
def decideCloudFailover (req : CloudFailoverRequest) : Decision :=
  if !req.targetReady then
    .deny
  else if req.explicitOwnerOverride then
    .allow
  else if !req.primaryOnCooldown then
    .deny
  else if req.isTargetPaidApi then
    if req.autoFallbackEnabled then .allow else .deny
  else
    .allow

/-- Theorem 12: Paid cloud API failover is unconditionally denied when `autoFallbackEnabled = false` and there is no explicit owner override (€0 cost-lock). -/
theorem zero_euro_cost_lock_blocks_unrequested_paid_failover
    (req : CloudFailoverRequest)
    (hPaid : req.isTargetPaidApi = true)
    (hNoAuto : req.autoFallbackEnabled = false)
    (hNoOverride : req.explicitOwnerOverride = false) :
    decideCloudFailover req = .deny := by
  cases hReady : req.targetReady <;> cases hCool : req.primaryOnCooldown <;>
    simp [decideCloudFailover, hPaid, hNoAuto, hNoOverride, hReady, hCool]

/-- Theorem 13: Unready failover targets are always denied regardless of flags. -/
theorem unready_failover_target_always_denied
    (req : CloudFailoverRequest)
    (hNotReady : req.targetReady = false) :
    decideCloudFailover req = .deny := by
  simp [decideCloudFailover, hNotReady]

/-- Theorem 14: A healthy primary provider (not on cooldown) never silently fails over without explicit owner override. -/
theorem healthy_primary_never_fails_over_without_override
    (req : CloudFailoverRequest)
    (hHealthy : req.primaryOnCooldown = false)
    (hNoOverride : req.explicitOwnerOverride = false) :
    decideCloudFailover req = .deny := by
  cases hReady : req.targetReady <;>
    simp [decideCloudFailover, hHealthy, hNoOverride, hReady]

-- Reusing a preference in a later private conversation (#362).
-- Source matching and language interpretation happen upstream. The count
-- includes only independent, explicitly accepted corrections in that scope.
structure PreferenceEvidence where
  privateTurn : Bool
  samePerson : Bool
  sameGoal : Bool
  sourcesCurrent : Bool
  temporary : Bool
  withdrawn : Bool
  rejected : Bool
  acceptedCount : Nat

/-- A context hint, separate from a decision to authorize any action. -/
def reuseAllowed (e : PreferenceEvidence) : Bool :=
  e.privateTurn && e.samePerson && e.sameGoal && e.sourcesCurrent &&
  !e.temporary && !e.withdrawn && !e.rejected && decide (2 ≤ e.acceptedCount)

theorem reuse_iff (e : PreferenceEvidence) :
    reuseAllowed e = true ↔
      e.privateTurn = true ∧ e.samePerson = true ∧ e.sameGoal = true ∧
      e.sourcesCurrent = true ∧ e.temporary = false ∧ e.withdrawn = false ∧
      e.rejected = false ∧ 2 ≤ e.acceptedCount := by
  simp [reuseAllowed, and_assoc]

/-- More confirmations cannot override a temporary exception or a later veto. -/
theorem preference_veto_blocks_reuse (e : PreferenceEvidence) (count : Nat)
    (veto : e.temporary = true ∨ e.withdrawn = true ∨ e.rejected = true) :
    reuseAllowed { e with acceptedCount := count } = false := by
  rcases veto with h | h | h <;> simp [reuseAllowed, h]

theorem preference_out_of_scope_blocks_reuse (e : PreferenceEvidence)
    (blocked : e.privateTurn = false ∨ e.samePerson = false ∨
               e.sameGoal = false ∨ e.sourcesCurrent = false ∨ e.acceptedCount < 2) :
    reuseAllowed e = false := by
  rcases blocked with h | h | h | h | h <;> simp [reuseAllowed, h, Nat.not_le.mpr]

/-- Check use of a preference for a proposed action. An ordinary action
    without personalization still goes through decideAccess independently. -/
def mayApplyPreference (ctx : AccessContext) (source : Nat) (res : ResourceKind)
    (e : PreferenceEvidence) : Bool :=
  reuseAllowed e && decide (decideAccess ctx (.personMemory source) = .allow) &&
  decide (decideAccess ctx res = .allow)

theorem preference_never_extends_access (ctx : AccessContext) (source : Nat)
    (res : ResourceKind) (e : PreferenceEvidence)
    (applied : mayApplyPreference ctx source res e = true) :
    ctx.personId = source ∧ decideAccess ctx (.personMemory source) = .allow ∧
    decideAccess ctx res = .allow := by
  simp [mayApplyPreference] at applied
  refine ⟨?_, applied.1.2, applied.2⟩
  apply Decidable.byContradiction
  intro different
  have denied := cross_person_memory_always_denied ctx source different
  rw [applied.1.2] at denied
  contradiction

end EvaPolicy
