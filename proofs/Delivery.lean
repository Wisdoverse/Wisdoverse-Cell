import Init

namespace Cell.Delivery

/- Model outbox commit order, the native executor ledger, and the typed handoff roster. -/

def feishuResponseSucceeded : Option Int → Option Int → Bool
  | some status, some code => decide (200 ≤ status ∧ status < 300 ∧ code = 0)
  | _, _ => false

theorem feishuResponseSuccessExact (status code : Option Int) :
    feishuResponseSucceeded status code = true ↔
      ∃ value : Int, status = some value ∧ value / 100 = 2 ∧ code = some 0 := by
  cases status <;> cases code <;> simp [feishuResponseSucceeded]
  omega

theorem feishuZeroCodeWithHttpFailure :
    feishuResponseSucceeded (some 500) (some 0) = false := rfl

inductive FailureReason where
  | publisherReturnedFalse
  | publishRaised
  deriving DecidableEq

inductive Receipt where
  | pending (attempts : Nat) (lastError : Option FailureReason)
  | published (attempts : Nat) (time : Nat)
  deriving DecidableEq

inductive ReceiptUpdate where
  | ignored
  | failure (reason : FailureReason)
  | publication (time : Nat)

/-- Model committed receipt writes for one retained outbox row. -/
def applyReceipt : Receipt → ReceiptUpdate → Receipt
  | .pending attempts _, .failure reason => .pending (attempts + 1) (some reason)
  | .pending attempts _, .publication time => .published (attempts + 1) time
  | state, _ => state

def applyReceipts : Receipt → List ReceiptUpdate → Receipt
  | state, [] => state
  | state, update :: rest => applyReceipts (applyReceipt state update) rest

def firstPublication : List ReceiptUpdate → Option Nat
  | [] => none
  | .publication time :: _ => some time
  | _ :: rest => firstPublication rest

def failuresBeforePublication : List ReceiptUpdate → Nat
  | [] => 0
  | .publication _ :: _ => 0
  | .failure _ :: rest => 1 + failuresBeforePublication rest
  | .ignored :: rest => failuresBeforePublication rest

def latestFailure : List ReceiptUpdate → Option FailureReason → Option FailureReason
  | [], old => old
  | .failure reason :: rest, _ => latestFailure rest (some reason)
  | _ :: rest, old => latestFailure rest old

theorem publishedReceiptIsStable (attempts time : Nat) (updates : List ReceiptUpdate) :
    applyReceipts (.published attempts time) updates = .published attempts time := by
  induction updates with
  | nil => rfl
  | cons update rest ih => simpa [applyReceipts, applyReceipt] using ih

/-- Only committed failures before the first publication count toward its attempts. -/
theorem receiptTraceExact (attempts : Nat) (lastError : Option FailureReason)
    (updates : List ReceiptUpdate) :
    applyReceipts (.pending attempts lastError) updates =
      match firstPublication updates with
      | none => .pending (attempts + failuresBeforePublication updates)
          (latestFailure updates lastError)
      | some time => .published (attempts + failuresBeforePublication updates + 1) time := by
  induction updates generalizing attempts lastError with
  | nil => rfl
  | cons update rest ih =>
    cases update with
    | ignored => simpa [applyReceipts, applyReceipt, firstPublication,
        failuresBeforePublication, latestFailure] using ih attempts lastError
    | failure reason => simpa [applyReceipts, applyReceipt, firstPublication,
        failuresBeforePublication, latestFailure, Nat.add_assoc] using ih (attempts + 1) (some reason)
    | publication time =>
      simpa [applyReceipts, applyReceipt, firstPublication, failuresBeforePublication] using
        publishedReceiptIsStable (attempts + 1) time rest

/-- Receipt operations can finish or cancel after a commit or without a commit. -/
inductive ReceiptCompletion where
  | returned (committed : Bool)
  | cancelled (committed : Bool)

def ReceiptCompletion.committed : ReceiptCompletion → Bool
  | .returned committed | .cancelled committed => committed

def ReceiptCompletion.report : ReceiptCompletion → Bool → Option Bool
  | .returned _, accepted => some accepted
  | .cancelled _, _ => none

/-- An attempt's result describes what the publisher reported. -/
inductive PublishAttempt where
  | cancelledBeforeReceipt
  | reportedFalse (receipt : ReceiptCompletion)
  | publishRaised (receipt : ReceiptCompletion)
  | reportedTrue (time : Nat) (receipt : ReceiptCompletion)

def PublishAttempt.report : PublishAttempt → Option Bool
  | .cancelledBeforeReceipt => none
  | .reportedFalse completion | .publishRaised completion => completion.report false
  | .reportedTrue _ completion => completion.report true

def PublishAttempt.receiptUpdate : PublishAttempt → ReceiptUpdate
  | .cancelledBeforeReceipt => .ignored
  | .reportedFalse completion =>
    if completion.committed then .failure .publisherReturnedFalse else .ignored
  | .publishRaised completion =>
    if completion.committed then .failure .publishRaised else .ignored
  | .reportedTrue time completion =>
    if completion.committed then .publication time else .ignored

/-- Count positive publisher replies. A broker can apply a write before its reply is lost. -/
def PublishAttempt.publisherAcknowledged : PublishAttempt → Bool
  | .reportedTrue .. => true
  | _ => false

theorem receiptFailureKeepsPublisherResult (time : Nat) :
    (PublishAttempt.reportedTrue time (.returned false)).report = some true ∧
    (PublishAttempt.reportedFalse (.returned false)).report = some false := by
  constructor <;> rfl

theorem outboxMayReceiveTwoPublisherAcknowledgments : ∃ attempts : List PublishAttempt,
    (attempts.filter PublishAttempt.publisherAcknowledged).length = 2 ∧
    applyReceipts (.pending 0 none) (attempts.map PublishAttempt.receiptUpdate) = .published 1 11 :=
  ⟨[.reportedTrue 10 (.returned false), .reportedTrue 11 (.returned true)], by decide⟩

structure Counts where
  published : Nat := 0
  failed : Nat := 0
  deriving DecidableEq

def Counts.total (counts : Counts) : Nat := counts.published + counts.failed

def Counts.record (counts : Counts) (accepted : Bool) : Counts :=
  if accepted then { counts with published := counts.published + 1 }
  else { counts with failed := counts.failed + 1 }

inductive BatchResult where
  | completed (counts : Counts)
  | cancelled (counts : Counts)
  deriving DecidableEq

def BatchResult.counts : BatchResult → Counts
  | .completed counts | .cancelled counts => counts

def BatchResult.report : BatchResult → Option Counts
  | .completed counts => some counts
  | .cancelled _ => none

def publishBatch : List PublishAttempt → Counts → BatchResult
  | [], counts => .completed counts
  | attempt :: rest, counts =>
    match attempt.report with
    | none => .cancelled counts
    | some accepted => publishBatch rest (counts.record accepted)

def completedPrefix : List PublishAttempt → List Bool
  | [] => []
  | attempt :: rest =>
    match attempt.report with
    | none => []
    | some accepted => accepted :: completedPrefix rest

/-- Pending batch counters include exactly the reported outcomes before cancellation. -/
theorem batchCountsExactly (attempts : List PublishAttempt) (initial : Counts) :
    (publishBatch attempts initial).counts =
      ⟨initial.published + ((completedPrefix attempts).filter id).length,
        initial.failed + ((completedPrefix attempts).filter (!·)).length⟩ := by
  induction attempts generalizing initial with
  | nil => cases initial <;> simp [publishBatch, BatchResult.counts, completedPrefix]
  | cons attempt rest ih =>
    cases h : attempt.report with
    | none => cases initial <;> simp [publishBatch, BatchResult.counts, completedPrefix, h]
    | some accepted =>
      cases accepted <;> simp [publishBatch, completedPrefix, h, ih, Counts.record,
        Nat.add_assoc, Nat.add_comm]

theorem batchTotalMatchesCompletedPrefix (attempts : List PublishAttempt) (initial : Counts) :
    (publishBatch attempts initial).counts.total = initial.total + (completedPrefix attempts).length := by
  have splitCount (outcomes : List Bool) :
      (outcomes.filter id).length + (outcomes.filter (!·)).length = outcomes.length := by
    induction outcomes with
    | nil => rfl
    | cons outcome rest ih => cases outcome <;> simp at * <;> omega
  rw [Counts.total, batchCountsExactly]
  simp only [Counts.total]
  have split := splitCount (completedPrefix attempts)
  omega

theorem cancellationStopsBatch (attempt : PublishAttempt) (suffix : List PublishAttempt)
    (initial : Counts) (cancelled : attempt.report = none) :
    publishBatch (attempt :: suffix) initial = .cancelled initial := by
  simp [publishBatch, cancelled]

theorem batchReturnsOnlyIfAllAttemptsReport (attempts : List PublishAttempt) (initial : Counts) :
    ((publishBatch attempts initial).report).isSome =
      attempts.all (fun attempt => attempt.report.isSome) := by
  induction attempts generalizing initial with
  | nil => rfl
  | cons attempt rest ih =>
    cases h : attempt.report with
    | none => simp [publishBatch, BatchResult.report, h]
    | some accepted => simpa [publishBatch, h] using ih (initial.record accepted)

-- One initially unused domain audit key, retained across serialized attempts.
structure AuditAttempt where
  id : Nat
  valid : Bool
  committed : Bool

def auditRows (auditFirst : Bool) : List AuditAttempt → List Nat × List Nat
  | [] => ([], [])
  | a :: rest =>
    if a.committed && (auditFirst || a.valid) then
      ([a.id], if a.valid then [a.id] else [])
    else auditRows auditFirst rest

theorem auditAndReceiptShareFirstCommit (attempts : List AuditAttempt) :
    let ids := ((attempts.find? fun a => a.committed && a.valid).map AuditAttempt.id).toList
    auditRows false attempts = (ids, ids) := by
  induction attempts with
  | nil => rfl
  | cons a rest ih =>
    cases hc : a.committed <;> cases hv : a.valid <;>
      simp [auditRows, List.find?, hc, hv, ih]

theorem earlyAuditCanPreventRetry (first retry : Nat) :
    let attempts : List AuditAttempt := [⟨first, false, true⟩, ⟨retry, true, true⟩]
    auditRows true attempts = ([first], []) ∧
      auditRows false attempts = ([retry], [retry]) := ⟨rfl, rfl⟩

inductive StageOutcome where
  | acknowledged
  | failed (committed : Bool)
  | cancelled (committed : Bool)
  deriving DecidableEq

def StageOutcome.committed : StageOutcome → Bool
  | .acknowledged => true
  | .failed committed | .cancelled committed => committed

def eagerReceiptUpdate (stage : StageOutcome) (attempt : PublishAttempt) : ReceiptUpdate :=
  match stage with
  | .acknowledged => attempt.receiptUpdate
  | .failed _ | .cancelled _ => .ignored

/-- Model staging for an event with no existing row. -/
def stagedReceipt (stage : StageOutcome) (attempt : PublishAttempt) : Option Receipt :=
  if stage.committed then some (applyReceipt (.pending 0 none) (eagerReceiptUpdate stage attempt))
  else none

theorem unacknowledgedStagingSkipsEagerReceipt (stage : StageOutcome) (attempt : PublishAttempt)
    (stopped : stage ≠ .acknowledged) :
    eagerReceiptUpdate stage attempt = .ignored := by
  cases stage <;> simp_all [eagerReceiptUpdate]

inductive PublishMode where
  | stageAcceptance
  | publisherAcceptance
  | channelPublisherAcceptance

inductive RuntimeResult where
  | returned (accepted : Bool)
  | stageError
  | cancelled
  deriving DecidableEq

def runtimePublish (mode : PublishMode) (stage : StageOutcome) (attempt : PublishAttempt) :
    RuntimeResult :=
  match stage with
  | .cancelled _ => .cancelled
  | .failed _ =>
    match mode with
    | .channelPublisherAcceptance => .returned false
    | _ => .stageError
  | .acknowledged =>
    match attempt.report, mode with
    | none, _ => .cancelled
    | some _, .stageAcceptance => .returned true
    | some accepted, _ => .returned accepted

theorem positiveRuntimeResultRequiresStageAcknowledgment (mode : PublishMode) (stage : StageOutcome)
    (attempt : PublishAttempt) (accepted : runtimePublish mode stage attempt = .returned true) :
    stage = .acknowledged := by
  cases stage <;> cases mode <;> simp_all [runtimePublish]

theorem lostStageReplyLeavesPendingReceipt (attempt : PublishAttempt) :
    stagedReceipt (.failed true) attempt = some (.pending 0 none) ∧
    runtimePublish .stageAcceptance (.failed true) attempt = .stageError ∧
    runtimePublish .channelPublisherAcceptance (.failed true) attempt = .returned false :=
  ⟨rfl, rfl, rfl⟩

theorem acknowledgedStageAndPublisherCanDisagree (attempt : PublishAttempt)
    (rejected : attempt.report = some false) :
    runtimePublish .stageAcceptance .acknowledged attempt = .returned true ∧
    runtimePublish .publisherAcceptance .acknowledged attempt = .returned false ∧
    runtimePublish .channelPublisherAcceptance .acknowledged attempt = .returned false := by
  simp [runtimePublish, rejected]

/- This model covers one run ID in its owner-local ledger. Requests pass action, input and trace checks before they enter the model. -/
/-- Company and request digest are opaque identity values. -/
structure NativeIdentity where
  company : Nat
  digest : Nat
  deriving DecidableEq

inductive NativeState where
  | running
  | uncertain
  | completed (receipt : Option Nat)
  deriving DecidableEq

structure NativeEntry where
  identity : NativeIdentity
  state : NativeState
  deriving DecidableEq

inductive NativeDecision where
  | wrongOwner
  | wrongKey
  | eligible
  | effectsUncertain
  | conflictingIntent
  | conflictingReceipt
  | replay (receipt : Nat)
  deriving DecidableEq

def nativeReplay (incoming : NativeIdentity) (entry : NativeEntry) : NativeDecision :=
  match entry.state with
  | .running | .uncertain =>
    if entry.identity = incoming then .effectsUncertain else .conflictingIntent
  | .completed receipt =>
    if entry.identity = incoming then
      match receipt with
      | none => .effectsUncertain
      | some present => .replay present
    else .conflictingReceipt

def nativeAdmission (owner runId key : Nat) (incoming : NativeIdentity)
    (entry : Option NativeEntry) : NativeDecision :=
  if incoming.company = owner then
    if key = runId then
      match entry with
      | none => .eligible
      | some present => nativeReplay incoming present
    else .wrongKey
  else .wrongOwner

theorem retainedNativeEntryIsIneligible (owner runId key : Nat) (incoming : NativeIdentity)
    (entry : NativeEntry) : nativeAdmission owner runId key incoming (some entry) ≠ .eligible := by
  by_cases hCompany : incoming.company = owner <;> by_cases hKey : key = runId <;>
    cases hState : entry.state <;> by_cases hIdentity : entry.identity = incoming <;>
    simp [nativeAdmission, nativeReplay, hCompany, hKey, hState, hIdentity]
  split <;> simp

theorem nativeClaimEligibilityRequiresFreshKey (owner runId key : Nat) (incoming : NativeIdentity)
    (entry : Option NativeEntry) : nativeAdmission owner runId key incoming entry = .eligible ↔
    incoming.company = owner ∧ key = runId ∧ entry = none := by
  cases entry with
  | none =>
    by_cases hCompany : incoming.company = owner <;> by_cases hKey : key = runId <;>
      simp [nativeAdmission, hCompany, hKey]
  | some present => simp [retainedNativeEntryIsIneligible]

theorem nativeReplayPreservesReceipt (identity : NativeIdentity) (runId receipt : Nat) :
    nativeAdmission identity.company runId runId identity
      (some ⟨identity, .completed (some receipt)⟩) = .replay receipt := by
  simp [nativeAdmission, nativeReplay]

theorem nativeMissingResponseBlocksReplay (identity : NativeIdentity) (runId : Nat) :
    nativeAdmission identity.company runId runId identity
      (some ⟨identity, .completed none⟩) = .effectsUncertain := by
  simp [nativeAdmission, nativeReplay]

theorem nativeUncertainReplayNeverRedispatches (identity : NativeIdentity) (runId : Nat) :
    nativeAdmission identity.company runId runId identity
      (some ⟨identity, .uncertain⟩) = .effectsUncertain := by
  simp [nativeAdmission, nativeReplay]

theorem nativeConflictNeverReplaysReceipt (owner runId : Nat) (receipt : Option Nat)
    (stored incoming : NativeIdentity) (owned : incoming.company = owner) (different : stored ≠ incoming) :
    nativeAdmission owner runId runId incoming (some ⟨stored, .completed receipt⟩) =
      .conflictingReceipt := by
  simp [nativeAdmission, nativeReplay, owned, different]

inductive Settlement where
  | uncertain
  | complete (receipt : Nat)

def Settlement.state : Settlement → NativeState
  | .uncertain => .uncertain
  | .complete receipt => .completed (some receipt)

/-- Failed writes without a commit leave the ledger unchanged. -/
inductive NativeAction where
  | commitClaim (key : Nat) (identity : NativeIdentity) (acknowledged : Bool)
  | settle (digest : Nat) (settlement : Settlement)

def nativeStep (owner runId : Nat) (entry : Option NativeEntry) :
    NativeAction → Option NativeEntry × Bool
  | .commitClaim key identity acknowledged =>
    if nativeAdmission owner runId key identity entry = .eligible then
      (some ⟨identity, .running⟩, acknowledged)
    else (entry, false)
  | .settle digest settlement =>
    (entry.map fun row =>
      if digest = row.identity.digest ∧ row.state = .running then
        { row with state := settlement.state }
      else row, false)

theorem nativeSettlementRequiresMatchingDigest (owner runId digest : Nat) (row : NativeEntry)
    (settlement : Settlement) (different : digest ≠ row.identity.digest) :
    nativeStep owner runId (some row) (.settle digest settlement) = (some row, false) := by
  simp [nativeStep, different]

theorem nativeMatchingSettlementRecords (owner runId : Nat) (identity : NativeIdentity)
    (settlement : Settlement) :
    nativeStep owner runId (some ⟨identity, .running⟩) (.settle identity.digest settlement) =
      (some ⟨identity, settlement.state⟩, false) := by
  simp [nativeStep]

theorem nativeTerminalEntryIsStable (owner runId : Nat) (row : NativeEntry) (action : NativeAction)
    (terminal : row.state ≠ .running) : nativeStep owner runId (some row) action = (some row, false) := by
  cases action with
  | commitClaim key identity acknowledged => simp [nativeStep, retainedNativeEntryIsIneligible]
  | settle digest settlement => simp [nativeStep, terminal]

theorem nativeStepRetainsEntry (owner runId : Nat) (row : NativeEntry) (action : NativeAction) :
    (nativeStep owner runId (some row) action).1.isSome = true ∧
    (nativeStep owner runId (some row) action).2 = false := by
  cases action with
  | commitClaim key identity acknowledged => simp [nativeStep, retainedNativeEntryIsIneligible]
  | settle digest settlement => simp [nativeStep]

theorem nativeStoredIdentityIsStable (owner runId : Nat) (row : NativeEntry) (action : NativeAction) :
    (nativeStep owner runId (some row) action).1.map NativeEntry.identity = some row.identity := by
  cases action with
  | commitClaim key identity acknowledged => simp [nativeStep, retainedNativeEntryIsIneligible]
  | settle digest settlement => simp [nativeStep, apply_ite]

theorem nativeStepAcquisitionCreatesEntry (owner runId : Nat) (entry : Option NativeEntry)
    (action : NativeAction) (acquired : (nativeStep owner runId entry action).2 = true) :
    (nativeStep owner runId entry action).1.isSome = true := by
  cases action with
  | commitClaim key identity acknowledged =>
    by_cases h : nativeAdmission owner runId key identity entry = .eligible <;>
      simp [nativeStep, h] at acquired ⊢
  | settle digest settlement => simp [nativeStep] at acquired

/-- Count acknowledged dispatch permissions along a trace. -/
def nativeAcquisitions (owner runId : Nat) (entry : Option NativeEntry) : List NativeAction → Nat
  | [] => 0
  | action :: rest =>
    let (next, acquired) := nativeStep owner runId entry action
    (if acquired then 1 else 0) + nativeAcquisitions owner runId next rest

theorem nativeTraceRetainedNeverAcquires (owner runId : Nat) (entry : Option NativeEntry)
    (actions : List NativeAction) (retained : entry.isSome = true) :
    nativeAcquisitions owner runId entry actions = 0 := by
  induction actions generalizing entry with
  | nil => rfl
  | cons action rest ih =>
    cases entry with
    | none => simp at retained
    | some row =>
      have h := nativeStepRetainsEntry owner runId row action
      cases step : nativeStep owner runId (some row) action with
      | mk next acquired =>
        simp [step] at h
        simp [nativeAcquisitions, step, h.2, ih next h.1]

theorem nativeTraceAcquiresAtMostOnce (owner runId : Nat) (entry : Option NativeEntry)
    (actions : List NativeAction) : nativeAcquisitions owner runId entry actions ≤ 1 := by
  induction actions generalizing entry with
  | nil => simp [nativeAcquisitions]
  | cons action rest ih =>
    cases step : nativeStep owner runId entry action with
    | mk next acquired =>
      cases acquired with
      | false => simpa [nativeAcquisitions, step] using ih next
      | true =>
        have retained : next.isSome = true := by
          have h := nativeStepAcquisitionCreatesEntry owner runId entry action (by simp [step])
          simpa [step] using h
        simp [nativeAcquisitions, step, nativeTraceRetainedNeverAcquires owner runId next rest retained]

theorem nativeAcknowledgedFreshClaimAcquiresExactlyOnce (identity : NativeIdentity) (runId : Nat)
    (later : List NativeAction) :
    nativeAcquisitions identity.company runId none (.commitClaim runId identity true :: later) = 1 := by
  simp [nativeAcquisitions, nativeStep, nativeAdmission, nativeTraceRetainedNeverAcquires]

theorem nativeUnacknowledgedClaimBlocksDispatch (identity : NativeIdentity) (runId : Nat)
    (later : List NativeAction) :
    nativeAcquisitions identity.company runId none (.commitClaim runId identity false :: later) = 0 := by
  simp [nativeAcquisitions, nativeStep, nativeAdmission, nativeTraceRetainedNeverAcquires]

/-- Compare retries after response loss and row loss between two ledger trace segments. -/
theorem nativeRowLossAllowsSecondAcquisition (identity : NativeIdentity) (runId receipt : Nat) :
    let claim := NativeAction.commitClaim runId identity true
    let settle := NativeAction.settle identity.digest (.complete receipt)
    let claimed := (nativeStep identity.company runId none claim).1
    let terminal := (nativeStep identity.company runId claimed settle).1
    let withoutResponse := terminal.map fun row => { row with state := .completed none }
    let prefixCount := nativeAcquisitions identity.company runId none [claim, settle]
    terminal = some ⟨identity, .completed (some receipt)⟩ ∧
      prefixCount + nativeAcquisitions identity.company runId withoutResponse [claim] = 1 ∧
      prefixCount + nativeAcquisitions identity.company runId none [claim] = 2 := by
  simp [nativeStep, nativeAdmission, nativeAcquisitions, Settlement.state, nativeReplay]

def validWorkPackage (id : Nat) : Prop := 0 < id ∧ id ≤ 2147483647

instance (id : Nat) : Decidable (validWorkPackage id) := by
  unfold validWorkPackage
  infer_instance

def checkChildren (seen : List Nat) : List Nat → Bool
  | [] => true
  | child :: rest =>
    decide (validWorkPackage child ∧ child ∉ seen) && checkChildren (child :: seen) rest

theorem checkedChildrenAreDistinct (seen children : List Nat)
    (valid : checkChildren seen children = true) :
    children.Nodup ∧ ∀ child ∈ children, validWorkPackage child ∧ child ∉ seen := by
  induction children generalizing seen with
  | nil => simp
  | cons child rest ih =>
    simp only [checkChildren, Bool.and_eq_true, decide_eq_true_eq] at valid
    obtain ⟨⟨range, new⟩, restValid⟩ := valid
    obtain ⟨nodup, all⟩ := ih (child :: seen) restValid
    refine ⟨List.nodup_cons.mpr ⟨?_, nodup⟩, ?_⟩
    · intro duplicate
      exact (all child duplicate).2 (by simp)
    · intro id member
      rcases List.mem_cons.mp member with rfl | inRest
      · exact ⟨range, new⟩
      · exact ⟨(all id inRest).1, fun h => (all id inRest).2 (by simp [h])⟩

/-- Check the typed roster and envelope before sanitization and per-child authorization. -/
def checkNativeHandoffEnvelope (sourcePjm schemaV1 enabled matchingContext : Bool)
    (parent : Nat) (children : List Nat) : Bool :=
  sourcePjm && schemaV1 && enabled && matchingContext &&
    decide (validWorkPackage parent ∧ 1 ≤ children.length ∧ children.length ≤ 100) &&
    checkChildren [parent] children

theorem checkedNativeHandoffEnvelopeHasBoundedDistinctRoster
    (sourcePjm schemaV1 enabled matchingContext : Bool)
    (parent : Nat) (children : List Nat)
    (accepted : checkNativeHandoffEnvelope sourcePjm schemaV1 enabled matchingContext parent children = true) :
    sourcePjm = true ∧ schemaV1 = true ∧ enabled = true ∧ matchingContext = true ∧
    validWorkPackage parent ∧ 1 ≤ children.length ∧ children.length ≤ 100 ∧
    (parent :: children).Nodup ∧ ∀ child ∈ children, validWorkPackage child := by
  simp only [checkNativeHandoffEnvelope, Bool.and_eq_true, decide_eq_true_eq] at accepted
  obtain ⟨⟨⟨⟨⟨source, schema⟩, config⟩, context⟩, bounds⟩, checked⟩ := accepted
  obtain ⟨nodup, all⟩ := checkedChildrenAreDistinct [parent] children checked
  refine ⟨source, schema, config, context, bounds.1, bounds.2.1, bounds.2.2,
    List.nodup_cons.mpr ⟨?_, nodup⟩, ?_⟩
  · intro member
    exact (all parent member).2 (by simp)
  · exact fun child member => (all child member).1

end Cell.Delivery
