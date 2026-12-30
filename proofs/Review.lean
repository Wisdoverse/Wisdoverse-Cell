import Init

namespace Cell.Review

inductive Transition (State : Type) where
  | denied
  | unchanged
  | advanced (target : State) (emitsEvent : Bool)

structure Snapshot (State : Type) where
  state : State
  events : List (State × State)

-- Keep an ordered history of raised events, including any events that callers drain.
def applyTransition (before : Snapshot S) (result : Transition S) : Snapshot S :=
  match result with
  | .denied | .unchanged => before
  | .advanced target emits =>
    ⟨target, if emits then before.events ++ [(before.state, target)] else before.events⟩

def trace (decideTransition : S → C → Transition S) : Snapshot S → List C → Snapshot S
  | before, [] => before
  | before, command :: commands =>
    trace decideTransition (applyTransition before (decideTransition before.state command)) commands

theorem denialHasNoEffects (before : Snapshot S) :
    applyTransition before .denied = before := rfl

theorem unchangedHasNoEffects (before : Snapshot S) :
    applyTransition before .unchanged = before := rfl

theorem traceStays (decideTransition : S → C → Transition S) (before : Snapshot S)
    (commands : List C)
    (fixed : ∀ command, applyTransition before (decideTransition before.state command) = before) :
    trace decideTransition before commands = before := by
  induction commands with
  | nil => rfl
  | cons command commands ih => simp [trace, fixed command, ih]

def EventBudget (decideTransition : S → C → Transition S) (budget : S → Nat)
    (count : S × S → Bool) : Prop :=
  ∀ source command target emits, decideTransition source command = .advanced target emits →
    budget target + (if emits && count (source, target) then 1 else 0) ≤ budget source

theorem traceEventBudget (decideTransition : S → C → Transition S) (budget : S → Nat)
    (count : S × S → Bool) (valid : EventBudget decideTransition budget count)
    (before : Snapshot S) (commands : List C) :
    (trace decideTransition before commands).events.countP count +
      budget (trace decideTransition before commands).state ≤
    before.events.countP count + budget before.state := by
  induction commands generalizing before with
  | nil => simp [trace]
  | cons command commands ih =>
    let next := applyTransition before (decideTransition before.state command)
    have step : next.events.countP count + budget next.state ≤
        before.events.countP count + budget before.state := by
      cases h : decideTransition before.state command with
      | denied | unchanged => simp [next, applyTransition, h]
      | advanced target emits =>
        have edge := valid before.state command target emits h
        cases emits <;> simp [next, applyTransition, h] at * <;> omega
    exact Nat.le_trans (ih next) step

inductive ApprovalStatus where
  | pending | approved | rejected | expired | cancelled
  deriving DecidableEq, Repr

def approvalCanAdvance : ApprovalStatus → ApprovalStatus → Bool
  | .pending, .approved | .pending, .rejected | .pending, .expired | .pending, .cancelled => true
  | _, _ => false

def approvalDecision (current target : ApprovalStatus) : Transition ApprovalStatus :=
  if current = target then .unchanged
  else if approvalCanAdvance current target then .advanced target true else .denied

def approvalBudget : ApprovalStatus → Nat
  | .pending => 1
  | _ => 0

theorem approvalIdenticalRequestIsUnchanged (status : ApprovalStatus) :
    approvalDecision status status = .unchanged := by simp [approvalDecision]

theorem approvalTerminalTrace (status : ApprovalStatus) (events : List (ApprovalStatus × ApprovalStatus))
    (commands : List ApprovalStatus) (terminal : status ≠ .pending) :
    trace approvalDecision ⟨status, events⟩ commands = ⟨status, events⟩ := by
  apply traceStays
  intro command
  cases status <;> cases command <;> simp_all [approvalDecision, approvalCanAdvance, applyTransition]

theorem approvalRaisesAtMostOneEvent (status : ApprovalStatus) (commands : List ApprovalStatus) :
    (trace approvalDecision ⟨status, []⟩ commands).events.length ≤ 1 := by
  have valid : EventBudget approvalDecision approvalBudget (fun _ => true) := by
    intro source command target emits h
    cases source <;> cases command <;> simp [approvalDecision, approvalCanAdvance] at h <;>
      (rcases h with ⟨rfl, rfl⟩; decide)
  have bound := traceEventBudget approvalDecision approvalBudget _ valid ⟨status, []⟩ commands
  have initial : approvalBudget status ≤ 1 := by cases status <;> decide
  simp at bound
  omega

theorem approvalResolutionRaisesOneEvent (target : ApprovalStatus) (resolves : target ≠ .pending) :
    trace approvalDecision ⟨.pending, []⟩ [target] = ⟨target, [(.pending, target)]⟩ := by
  cases target <;> simp_all [trace, applyTransition, approvalDecision, approvalCanAdvance]

inductive AgentRunStatus where
  | pending | running | succeeded | failed | cancelled | timedOut
  deriving DecidableEq, Repr

def agentRunCanAdvance : AgentRunStatus → AgentRunStatus → Bool
  | .pending, .running | .pending, .failed | .pending, .cancelled => true
  | .running, .succeeded | .running, .failed | .running, .cancelled | .running, .timedOut => true
  | _, _ => false

def agentRunDecision (current target : AgentRunStatus) : Transition AgentRunStatus :=
  if agentRunCanAdvance current target then .advanced target true else .denied

def agentRunBudget : AgentRunStatus → Nat
  | .pending => 2
  | .running => 1
  | _ => 0

def agentRunTerminal : AgentRunStatus → Bool
  | .pending | .running => false
  | _ => true

theorem agentRunIdenticalRequestIsDenied (status : AgentRunStatus) :
    agentRunDecision status status = .denied := by cases status <;> rfl

theorem agentRunTerminalTrace (status : AgentRunStatus) (events : List (AgentRunStatus × AgentRunStatus))
    (commands : List AgentRunStatus) (terminal : agentRunTerminal status = true) :
    trace agentRunDecision ⟨status, events⟩ commands = ⟨status, events⟩ := by
  apply traceStays
  intro command
  cases status <;> cases command <;>
    simp_all [agentRunTerminal, agentRunDecision, agentRunCanAdvance, applyTransition]

theorem agentRunRaisesAtMostTwoEvents (status : AgentRunStatus) (commands : List AgentRunStatus) :
    (trace agentRunDecision ⟨status, []⟩ commands).events.length ≤ 2 := by
  have valid : EventBudget agentRunDecision agentRunBudget (fun _ => true) := by
    intro source command target emits h
    cases source <;> cases command <;> simp [agentRunDecision, agentRunCanAdvance] at h <;>
      (rcases h with ⟨rfl, rfl⟩; decide)
  have bound := traceEventBudget agentRunDecision agentRunBudget _ valid ⟨status, []⟩ commands
  have initial : agentRunBudget status ≤ 2 := by cases status <;> decide
  simp at bound
  omega

theorem agentRunRaisesAtMostOneTerminalEvent (status : AgentRunStatus) (commands : List AgentRunStatus) :
    (trace agentRunDecision ⟨status, []⟩ commands).events.countP
      (fun event => agentRunTerminal event.2) ≤ 1 := by
  let budget := fun state => if agentRunTerminal state then 0 else 1
  have valid : EventBudget agentRunDecision budget (fun event => agentRunTerminal event.2) := by
    intro source command target emits h
    cases source <;> cases command <;> simp [agentRunDecision, agentRunCanAdvance] at h <;>
      (rcases h with ⟨rfl, rfl⟩; decide)
  have bound := traceEventBudget agentRunDecision budget _ valid ⟨status, []⟩ commands
  have initial : budget status ≤ 1 := by cases status <;> decide
  simp at bound
  omega

theorem agentRunRaisesAtMostOneStartEvent (status : AgentRunStatus) (commands : List AgentRunStatus) :
    (trace agentRunDecision ⟨status, []⟩ commands).events.countP
      (fun event => decide (event.2 = .running)) ≤ 1 := by
  let budget := fun (state : AgentRunStatus) => if state = .pending then 1 else 0
  have valid : EventBudget agentRunDecision budget (fun event => decide (event.2 = .running)) := by
    intro source command target emits h
    cases source <;> cases command <;> simp [agentRunDecision, agentRunCanAdvance] at h <;>
      (rcases h with ⟨rfl, rfl⟩; decide)
  have bound := traceEventBudget agentRunDecision budget _ valid ⟨status, []⟩ commands
  have initial : budget status ≤ 1 := by cases status <;> decide
  simp at bound
  omega

theorem agentRunCanFailBeforeStarting :
    trace agentRunDecision ⟨.pending, []⟩ [.failed] = ⟨.failed, [(.pending, .failed)]⟩ := rfl

inductive AcceptanceRunStatus where
  | requested | running | completed
  deriving DecidableEq, Repr

inductive QACommand where
  | start
  | complete (inputValid eventPrepared : Bool)
  deriving DecidableEq, Repr

-- Completion updates the record after input validation and event preparation.
def qaDecision : AcceptanceRunStatus → QACommand → Transition AcceptanceRunStatus
  | .requested, .start => .advanced .running false
  | .running, .complete true true => .advanced .completed true
  | _, _ => .denied

def qaBudget : AcceptanceRunStatus → Nat
  | .requested | .running => 1
  | .completed => 0

theorem qaInvalidCompletionHasNoEffects (before : Snapshot AcceptanceRunStatus) (eventPrepared : Bool) :
    applyTransition before (qaDecision before.state (.complete false eventPrepared)) = before := by
  cases before.state <;> cases eventPrepared <;> rfl

theorem qaTerminalTrace (events : List (AcceptanceRunStatus × AcceptanceRunStatus))
    (commands : List QACommand) :
    trace qaDecision ⟨.completed, events⟩ commands = ⟨.completed, events⟩ := by
  apply traceStays
  intro command
  cases command <;> rfl

theorem qaRaisesAtMostOneCompletion (status : AcceptanceRunStatus) (commands : List QACommand) :
    (trace qaDecision ⟨status, []⟩ commands).events.length ≤ 1 := by
  have valid : EventBudget qaDecision qaBudget (fun _ => true) := by
    intro source command target emits h
    cases command with
    | start =>
      cases source <;> simp [qaDecision] at h <;> (rcases h with ⟨rfl, rfl⟩; decide)
    | complete inputValid eventPrepared =>
      cases source <;> cases inputValid <;> cases eventPrepared <;> simp [qaDecision] at h <;>
        (rcases h with ⟨rfl, rfl⟩; decide)
  have bound := traceEventBudget qaDecision qaBudget _ valid ⟨status, []⟩ commands
  have initial : qaBudget status ≤ 1 := by cases status <;> decide
  simp at bound
  omega

theorem qaValidRequestProducesOneCompletion (events : List (AcceptanceRunStatus × AcceptanceRunStatus)) :
    trace qaDecision ⟨.requested, events⟩ [.start, .complete true true] =
      ⟨.completed, events ++ [(.running, .completed)]⟩ := rfl

theorem qaFailedPreparationAllowsRetry (events : List (AcceptanceRunStatus × AcceptanceRunStatus)) :
    qaDecision .running (.complete true false) = .denied ∧
      trace qaDecision ⟨.running, events⟩ [.complete true false, .complete true true] =
        ⟨.completed, events ++ [(.running, .completed)]⟩ := ⟨rfl, rfl⟩

structure QACompletionInput where
  identityValid : Bool
  verdictValid : Bool
  durationNonnegative : Bool
  durationFinite : Bool
  totalChecks : Int
  l0FailureCount : Int
  l1WarningCount : Int

def qaCompletionValid (input : QACompletionInput) : Bool :=
  input.identityValid && input.verdictValid && input.durationNonnegative && input.durationFinite &&
    decide (0 ≤ input.totalChecks) && decide (0 ≤ input.l0FailureCount) &&
    decide (0 ≤ input.l1WarningCount) && decide (input.l0FailureCount + input.l1WarningCount ≤ input.totalChecks)

theorem qaCompletionCountsBounded (input : QACompletionInput) (eventPrepared : Bool)
    (complete : qaDecision .running (.complete (qaCompletionValid input) eventPrepared) =
      .advanced .completed true) :
    0 ≤ input.l0FailureCount ∧ 0 ≤ input.l1WarningCount ∧
      input.l0FailureCount + input.l1WarningCount ≤ input.totalChecks := by
  cases valid : qaCompletionValid input with
  | false => cases eventPrepared <;> simp [valid, qaDecision] at complete
  | true =>
    simp [qaCompletionValid] at valid
    grind

-- A text flag records whether Python strip leaves text. The object flag records nonemptiness.
inductive Reference where
  | text (nonblank : Bool)
  | other
  deriving DecidableEq, Repr

inductive EvidenceValue where
  | absent | other
  | text (nonblank : Bool)
  | object (nonempty : Bool)
  | array (entries : List Reference)
  deriving DecidableEq, Repr

inductive ExecutorStatus where
  | ok | recorded | delivered | other
  deriving DecidableEq, Repr

inductive ExecutorAdapter where
  | http | process | other
  deriving DecidableEq, Repr

structure StoredOutput where
  nonempty : Bool
  status : ExecutorStatus
  adapter : ExecutorAdapter
  costIsEstimateKeyPresent : Bool
  summary : EvidenceValue
  response : EvidenceValue
  references : EvidenceValue

def usableSummary : EvidenceValue → Bool
  | .text nonblank => nonblank
  | _ => false

def usableResponse : EvidenceValue → Bool
  | .object nonempty => nonempty
  | _ => false

def usableReference : Reference → Bool
  | .text nonblank => nonblank
  | .other => false

def usableReferences : EvidenceValue → Bool
  | .array entries => entries.any usableReference
  | _ => false

def reviewableEvidence (output : StoredOutput) : Bool :=
  usableSummary output.summary || usableResponse output.response || usableReferences output.references

def HasReviewableEvidence (output : StoredOutput) : Prop :=
  output.summary = .text true ∨ output.response = .object true ∨
    ∃ entries, output.references = .array entries ∧ Reference.text true ∈ entries

theorem reviewableEvidenceExact (output : StoredOutput) :
    reviewableEvidence output = true ↔ HasReviewableEvidence output := by
  have summary (value) : usableSummary value = true ↔ value = .text true := by
    cases value <;> simp [usableSummary]
  have response (value) : usableResponse value = true ↔ value = .object true := by
    cases value <;> simp [usableResponse]
  have reference (value) : usableReference value = true ↔ value = .text true := by
    cases value <;> simp [usableReference]
  have references (value) : usableReferences value = true ↔
      ∃ entries, value = .array entries ∧ Reference.text true ∈ entries := by
    cases value <;> simp [usableReferences, reference]
  simp [reviewableEvidence, HasReviewableEvidence, summary, response, references, or_assoc]

def normalizedExecutor (output : StoredOutput) : Bool :=
  decide (output.status = .ok) && (decide (output.adapter = .http) || decide (output.adapter = .process)) &&
    (output.costIsEstimateKeyPresent || decide (output.references ≠ .absent))

inductive Verdict where
  | accepted | rejected | other
  deriving DecidableEq, Repr

inductive ArtifactKind where
  | runWalkthrough | other
  deriving DecidableEq, Repr

structure NativeEvidence where
  trigger : Option String
  inputPayloadHashTruthy : Bool
  outputPayloadHashTruthy : Bool

structure NativeProof where
  runId : String
  runAgent : String
  workGoal : Option String
  runGoal : Option String
  artifactGoal : Option String
  artifactKind : ArtifactKind
  creator : Option String
  artifactId : String
  linkedArtifactId : Option String
  evidence : Option NativeEvidence

def nativeProvenance (boundRunId : String) (status : ExecutorStatus) (proof : NativeProof) : Bool :=
  decide (proof.runId = boundRunId) && decide (proof.runAgent = "pjm-agent") &&
  decide (proof.runGoal = proof.workGoal) && decide (proof.artifactGoal = proof.workGoal) &&
  decide (proof.artifactKind = .runWalkthrough) && decide (proof.creator = some "pjm-agent") &&
  decide (proof.linkedArtifactId = some proof.artifactId) && decide (status = .delivered) &&
  match proof.evidence with
  | none => false
  | some evidence => decide (evidence.trigger = some "native_parent_delivery") &&
      evidence.inputPayloadHashTruthy && evidence.outputPayloadHashTruthy

structure OutcomeRequest where
  verdict : Verdict
  reasonNonblank : Bool
  workClosed : Bool
  replay : Bool
  linksMatch : Bool
  runSucceeded : Bool
  artifactHasHash : Bool
  output : Option StoredOutput
  nativeBoundRunId : Option String
  nativeProof : NativeProof

-- Absent output represents a missing or malformed final output dictionary.
def outcomeAllowed (request : OutcomeRequest) : Bool :=
  decide (request.verdict ≠ .other) && request.reasonNonblank && (!request.workClosed || request.replay) &&
    request.linksMatch && request.runSucceeded && request.artifactHasHash &&
    match request.output with
    | none => false
    | some output => output.nonempty && decide (output.status ≠ .recorded) &&
        (!(decide (request.verdict = .accepted) && normalizedExecutor output) || reviewableEvidence output) &&
        match request.nativeBoundRunId with
        | none => true
        | some bound => nativeProvenance bound output.status request.nativeProof

theorem closedOutcomeRequiresReplay (request : OutcomeRequest)
    (closed : request.workClosed = true) (allowed : outcomeAllowed request = true) :
    request.replay = true := by
  cases replay : request.replay with
  | false => simp [outcomeAllowed, closed, replay] at allowed
  | true => rfl

theorem replayRechecksOpenRequirements (request : OutcomeRequest) :
    outcomeAllowed { request with replay := true } =
      outcomeAllowed { request with workClosed := false, replay := false } := by
  simp [outcomeAllowed]

theorem normalizedAcceptanceRequiresEvidence (request : OutcomeRequest) (output : StoredOutput)
    (stored : request.output = some output) (accepted : request.verdict = .accepted)
    (normalized : normalizedExecutor output = true) (allowed : outcomeAllowed request = true) :
    HasReviewableEvidence output := by
  apply (reviewableEvidenceExact output).mp
  simp [outcomeAllowed, stored, accepted, normalized] at allowed
  grind

theorem normalizedAcceptanceWithSummary (unusedProof : NativeProof) :
    let request : OutcomeRequest := {
      verdict := .accepted
      reasonNonblank := true
      workClosed := false
      replay := false
      linksMatch := true
      runSucceeded := true
      artifactHasHash := true
      output := some ⟨true, .ok, .http, true, .text true, .absent, .absent⟩
      nativeBoundRunId := none
      nativeProof := unusedProof
    }
    outcomeAllowed request = true ∧
      outcomeAllowed { request with workClosed := true, replay := true } = true := ⟨rfl, rfl⟩

theorem emptyNormalizedAcceptanceReplayDenied (request : OutcomeRequest) (output : StoredOutput)
    (stored : request.output = some output) (normalized : normalizedExecutor output = true)
    (empty : ¬ HasReviewableEvidence output) :
    outcomeAllowed { request with verdict := .accepted, replay := true } = false := by
  have unusable : reviewableEvidence output = false := by
    cases h : reviewableEvidence output with
    | false => rfl
    | true => exact (empty ((reviewableEvidenceExact output).mp h)).elim
  simp [outcomeAllowed, stored, normalized, unusable]

theorem executorResultCanBeRejected (request : OutcomeRequest) (output : StoredOutput)
    (ready : (request.reasonNonblank && (!request.workClosed || request.replay) && request.linksMatch &&
      request.runSucceeded && request.artifactHasHash) = true)
    (stored : request.output = some output) (nonempty : output.nonempty = true)
    (normalized : normalizedExecutor output = true) (ordinary : request.nativeBoundRunId = none) :
    outcomeAllowed { request with verdict := .rejected } = true := by
  simp [normalizedExecutor] at normalized
  simp [outcomeAllowed, stored, nonempty, ordinary] at *
  grind

theorem missingOutputDenied (request : OutcomeRequest) (missing : request.output = none) :
    outcomeAllowed request = false := by simp [outcomeAllowed, missing]

theorem recordedOutputDenied (request : OutcomeRequest) (output : StoredOutput)
    (stored : request.output = some output) (recorded : output.status = .recorded) :
    outcomeAllowed request = false := by simp [outcomeAllowed, stored, recorded]

theorem nativeOutcomeRequiresOriginalProof (request : OutcomeRequest) (output : StoredOutput)
    (stored : request.output = some output) (bound : request.nativeBoundRunId = some boundRunId)
    (allowed : outcomeAllowed request = true) :
    request.nativeProof.artifactKind = .runWalkthrough ∧
      request.nativeProof.creator = some "pjm-agent" ∧
      request.nativeProof.linkedArtifactId = some request.nativeProof.artifactId := by
  simp [outcomeAllowed, stored, bound, nativeProvenance] at allowed
  grind

theorem boundNativeDeliveryAllowsAcceptanceAndReplay :
    let request : OutcomeRequest := {
      verdict := .accepted
      reasonNonblank := true
      workClosed := false
      replay := false
      linksMatch := true
      runSucceeded := true
      artifactHasHash := true
      output := some ⟨true, .delivered, .other, false, .absent, .absent, .absent⟩
      nativeBoundRunId := some "run"
      nativeProof := {
        runId := "run"
        runAgent := "pjm-agent"
        workGoal := some "goal"
        runGoal := some "goal"
        artifactGoal := some "goal"
        artifactKind := .runWalkthrough
        creator := some "pjm-agent"
        artifactId := "artifact"
        linkedArtifactId := some "artifact"
        evidence := some ⟨some "native_parent_delivery", true, true⟩
      }
    }
    outcomeAllowed request = true ∧
      outcomeAllowed { request with workClosed := true, replay := true } = true := by decide +kernel

theorem changedNativeProofReplayDenied (request : OutcomeRequest) (output : StoredOutput)
    (stored : request.output = some output) (bound : request.nativeBoundRunId = some boundRunId)
    (differentId : request.nativeProof.linkedArtifactId ≠ some request.nativeProof.artifactId) :
    outcomeAllowed { request with verdict := .accepted, replay := true } = false := by
  simp [outcomeAllowed, stored, bound, nativeProvenance, differentId]

end Cell.Review
