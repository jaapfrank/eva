/-
  Eva2 Formally Verified Privacy, Mandate, Edge & Budget Policy Kernel (#14)
  Complete constructive proofs without unfinished placeholders.
  Shared canonical decision semantics across Lean 4, `eva-edge-rs` (Rust), and Eva2 Python Core.
-/

namespace EvaPolicy

inductive PrincipalRole where
  | owner
  | family
  | guest
  deriving DecidableEq, Repr

inductive ResourceKind where
  | publicStage
  | householdData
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

/-- Pure deterministic access-control evaluation across privacy shield, person boundary, and owner mandate. -/
def decideAccess (ctx : AccessContext) (res : ResourceKind) : Decision :=
  match res with
  | .publicStage => .allow
  | .householdData =>
      if ctx.guestShield then .deny
      else match ctx.role with
        | .owner | .family => .allow
        | .guest => .deny
  | .personMemory targetId =>
      if ctx.guestShield then .deny
      else match ctx.role with
        | .guest => .deny
        | .owner | .family =>
            if ctx.personId == targetId then .allow else .deny
  | .vaultSecret | .systemExec | .sudoAction =>
      if ctx.guestShield then .deny
      else match ctx.role with
        | .owner => if ctx.mandateValid then .allow else .deny
        | .family | .guest => .deny

/-- Theorem 1: Whenever the Guest Privacy Shield is active, every non-public resource is denied. -/
theorem guest_shield_blocks_sensitive
    (ctx : AccessContext) (res : ResourceKind)
    (hShield : ctx.guestShield = true)
    (hSensitive : res ≠ .publicStage) :
    decideAccess ctx res = .deny := by
  cases res with
  | publicStage => contradiction
  | householdData => simp [decideAccess, hShield]
  | personMemory _ => simp [decideAccess, hShield]
  | vaultSecret => simp [decideAccess, hShield]
  | systemExec => simp [decideAccess, hShield]
  | sudoAction => simp [decideAccess, hShield]

/-- Theorem 2: A guest principal can never read household data, personal memory, vault secrets, or run system/sudo actions. -/
theorem guest_role_never_reads_private
    (ctx : AccessContext) (res : ResourceKind)
    (hGuest : ctx.role = .guest)
    (hSensitive : res ≠ .publicStage) :
    decideAccess ctx res = .deny := by
  cases res with
  | publicStage => contradiction
  | householdData =>
      cases hS : ctx.guestShield <;> simp [decideAccess, hGuest, hS]
  | personMemory _ =>
      cases hS : ctx.guestShield <;> simp [decideAccess, hGuest, hS]
  | vaultSecret =>
      cases hS : ctx.guestShield <;> simp [decideAccess, hGuest, hS]
  | systemExec =>
      cases hS : ctx.guestShield <;> simp [decideAccess, hGuest, hS]
  | sudoAction =>
      cases hS : ctx.guestShield <;> simp [decideAccess, hGuest, hS]

/-- Theorem 3: Strict person-boundary isolation — no principal (not even owner/family) may read another person's private memory slot. -/
theorem cross_person_memory_always_denied
    (ctx : AccessContext) (targetId : Nat)
    (hDiff : ctx.personId ≠ targetId) :
    decideAccess ctx (.personMemory targetId) = .deny := by
  cases hS : ctx.guestShield with
  | true => simp [decideAccess, hS]
  | false =>
      cases hR : ctx.role with
      | guest => simp [decideAccess, hS, hR]
      | owner => simp [decideAccess, hS, hR, hDiff]
      | family => simp [decideAccess, hS, hR, hDiff]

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

end EvaPolicy
