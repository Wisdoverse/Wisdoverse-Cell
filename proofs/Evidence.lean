import Init

namespace Cell.Evidence

abbrev Scope := Nat × Nat

structure Row where
  scope : Scope
  flushedHere : Bool
  committed : Nat
  created : Nat
  id : Nat
  deriving DecidableEq

def newer (a b : Row) : Prop :=
  a.created > b.created ∨ (a.created = b.created ∧ a.id > b.id)

def visible (scope : Scope) (snapshot : Nat) (r : Row) : Bool :=
  decide (r.scope = scope ∧ (r.flushedHere = true ∨ r.committed ≤ snapshot))

def page (scope : Scope) (snapshot : Nat) (rows : List Row) :=
  (rows.filter (visible scope snapshot)).take 100

theorem pageContract (s : Scope) (t : Nat) (rows : List Row)
    (ordered : rows.Pairwise newer) :
    (page s t rows).Pairwise newer ∧ (page s t rows).length ≤ 100 ∧
    ∀ r ∈ page s t rows, r ∈ rows ∧ r.scope = s ∧ (r.flushedHere = true ∨ r.committed ≤ t) := by
  refine ⟨ordered.sublist ((List.take_sublist _ _).trans List.filter_sublist),
    List.length_take_le _ _, ?_⟩
  intro r hr
  have h := List.mem_filter.mp (List.mem_of_mem_take hr)
  exact ⟨h.1, of_decide_eq_true h.2⟩

theorem ignoredRowCannotDisplace (s : Scope) (t : Nat) (r : Row)
    (before after : List Row) (excluded : r.scope ≠ s ∨ (r.flushedHere = false ∧ t < r.committed)) :
    page s t (before ++ r :: after) = page s t (before ++ after) := by
  have h : visible s t r = false := by
    simp only [visible, decide_eq_false_iff_not]
    rcases excluded with h | h
    · exact fun p => h p.1
    · simp [h.1, Nat.not_le_of_lt h.2]
  simp [page, List.filter_append, h]

theorem ownFlushedWriteIsVisible (s : Scope) (t : Nat) (r : Row)
    (own : r.flushedHere = true) (sameScope : r.scope = s) :
    page s t [r] = [r] := by simp [page, visible, own, sameScope]

-- Snapshot numbers order external commits. The cutoff applies after visibility.
theorem consistentForEveryCommit (usageRead auditRead : Nat) :
    (∀ commit : Nat, commit ≤ usageRead ↔ commit ≤ auditRead) ↔ usageRead = auditRead := by
  constructor
  · intro h
    exact Nat.le_antisymm ((h usageRead).mp (Nat.le_refl _)) ((h auditRead).mpr (Nat.le_refl _))
  · rintro rfl _
    exact Iff.rfl

theorem oldReadsCanSplitPair (s : Scope) (usage audit : Row)
    (hu : usage.scope = s) (ha : audit.scope = s)
    (externalUsage : usage.flushedHere = false) (externalAudit : audit.flushedHere = false)
    (hc : usage.committed = audit.committed) (t : Nat) (between : t < usage.committed) :
    page s t [usage] = [] ∧ page s audit.committed [audit] = [audit] ∧
    ¬ ∃ snap, page s snap [usage] = [] ∧ page s snap [audit] = [audit] := by
  simp [page, visible, hu, ha, hc, externalUsage, externalAudit, List.filter_cons]
  refine ⟨by omega, ?_⟩
  intro x hx
  simp [Nat.not_le_of_lt hx]

theorem aFullPageCanHideAnOlderRow (s : Scope) (t : Nat) (newerRows : List Row)
    (full : (newerRows.filter (visible s t)).length = 100) (older : Row) :
    page s t (newerRows ++ [older]) = page s t newerRows := by
  unfold page
  rw [List.filter_append, ← full, List.take_left, List.take_length]

-- Each review takes the first visible run in descending (start time, ID) order.
def latest (s : Scope) (t : Nat) (runs : List Row) :=
  (runs.filter (visible s t)).head?

theorem latestDominates (s : Scope) (t : Nat) (runs : List Row) (winner : Row)
    (ordered : runs.Pairwise newer) (picked : latest s t runs = some winner) :
    winner ∈ runs ∧ visible s t winner = true ∧
    ∀ r ∈ runs, visible s t r = true → r ≠ winner → newer winner r := by
  have sorted := ordered.sublist (List.filter_sublist (p := visible s t))
  unfold latest at picked
  cases h : runs.filter (visible s t) with
  | nil => simp [h] at picked
  | cons first tail =>
    simp [h] at picked
    subst first
    have mem : winner ∈ runs.filter (visible s t) := by simp [h]
    obtain ⟨present, seen⟩ := List.mem_filter.mp mem
    refine ⟨present, seen, ?_⟩
    intro r hr yes different
    have found : r ∈ runs.filter (visible s t) := List.mem_filter.mpr ⟨hr, yes⟩
    rw [h] at sorted found
    exact (List.pairwise_cons.mp sorted).1 r ((List.mem_cons.mp found).resolve_left different)

theorem supersededRunCannotWin (s : Scope) (t : Nat) (runs : List Row) (prior next : Row)
    (ordered : runs.Pairwise newer) (member : next ∈ runs) (seen : visible s t next = true)
    (supersedes : newer next prior) : latest s t runs ≠ some prior := by
  intro picked
  have distinct : next ≠ prior := by
    rintro rfl
    simp [newer] at supersedes
  have conflict := (latestDominates s t runs prior ordered picked).2.2 next member seen distinct
  unfold newer at conflict supersedes
  omega

-- Each step records the effect on the receipt pointer for one work item.
-- A rollback or valid review replay retains the pointer.
inductive ReceiptStep where
  | accept (id : Nat)
  | reject
  | retain
  deriving DecidableEq

def receiptAfter : Option Nat → List ReceiptStep → Option Nat
  | initial, [] => initial
  | _, .accept id :: rest => receiptAfter (some id) rest
  | _, .reject :: rest => receiptAfter none rest
  | initial, .retain :: rest => receiptAfter initial rest

inductive CloseResult where
  | changed
  | invalid
  | ok
  deriving DecidableEq

-- The model assumes an existing scoped work item, a valid completion transition and no active lease.
-- Invalid covers accepted_artifact_required. Other evidence errors are outside the model.
-- The option in the result holds the receipt ID only when completion adds an audit.
def closeReceipt (current expected : Option Nat) (completed evidenceValid : Bool) :
    CloseResult × Bool × Option Nat :=
  if expected ≠ none ∧ expected ≠ current then (.changed, completed, none)
  else if current = none ∨ evidenceValid = false then (.invalid, completed, none)
  else (.ok, true, if completed then none else current)

private theorem receiptAfterKeepsIdAbsent (old : Nat) (initial : Option Nat)
    (suffix : List ReceiptStep) (stale : initial ≠ some old)
    (noRecommit : ReceiptStep.accept old ∉ suffix) : receiptAfter initial suffix ≠ some old := by
  induction suffix generalizing initial with
  | nil => exact stale
  | cons step rest ih =>
    have freshRest : ReceiptStep.accept old ∉ rest :=
      fun member => noRecommit (List.mem_cons_of_mem step member)
    cases step with
    | accept id =>
      have different : id ≠ old := by
        rintro rfl
        exact noRecommit List.mem_cons_self
      exact ih (some id) (by simpa using different) freshRest
    | reject => exact ih none (by simp) freshRest
    | retain => exact ih initial stale freshRest

theorem staleCloseAfterReceiptChange (old : Nat) (initial : Option Nat)
    (suffix : List ReceiptStep) (replacedOrCleared : initial ≠ some old)
    (noRecommit : ReceiptStep.accept old ∉ suffix) (completed evidenceValid : Bool) :
    closeReceipt (receiptAfter initial suffix) (some old) completed evidenceValid =
      (.changed, completed, none) := by
  have different := receiptAfterKeepsIdAbsent old initial suffix replacedOrCleared noRecommit
  simp [closeReceipt, Ne.symm different]

-- Two reviews of the same artifact can commit distinct IDs when their reasons differ.
theorem sameArtifactNeedsReviewedReceipt :
    let current := receiptAfter none [.accept 1, .accept 2]
    closeReceipt current (some 1) false true = (.changed, false, none) ∧
    closeReceipt current none false true = (.ok, true, some 2) ∧
    closeReceipt current (some 2) false true = (.ok, true, some 2) := by decide

end Cell.Evidence
