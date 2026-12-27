import Init

namespace Cell.Evaluation

def largestBinary64 : Nat := (2^53 - 1) <<< 971

set_option exponentiation.threshold 308 in
theorem finiteInputsCanExceedBinary64 :
    10^308 ≤ largestBinary64 ∧ largestBinary64 < 10^308 + 10^308 := by decide

-- Amounts use a common positive scale after decimal parsing.
def fixedAmount (scale ticks : Nat) : Rat :=
  (ticks : Rat) / (scale : Rat)

def fixedMean (scale ticks count : Nat) : Rat :=
  fixedAmount (count * scale) ticks

theorem fixedMean_eq_div (scale ticks count : Nat) :
    fixedMean scale ticks count = fixedAmount scale ticks / (count : Rat) := by
  simp [fixedMean, fixedAmount, Rat.div_def, Rat.inv_mul_rev, Rat.mul_assoc]

theorem fixedMean_empty (scale ticks : Nat) : fixedMean scale ticks 0 = 0 := by
  simp [fixedMean, fixedAmount, Rat.div_def]

theorem fixedAmount_sum (scale : Nat) (ticks : List Nat) :
    fixedAmount scale ticks.sum = (ticks.map (fixedAmount scale)).sum := by
  induction ticks with
  | nil => simp [fixedAmount, Rat.div_def]
  | cons head tail ih =>
    simp only [List.sum_cons, List.map_cons, ← ih]
    simp [fixedAmount, Rat.div_def, Rat.add_mul]

structure Result where
  costTicks : Nat
  qualityTicks : Nat
  accepted : Bool

def totalAttemptTicks (results : List Result) : Nat :=
  (results.map Result.costTicks).sum

def acceptedQualities (results : List Result) : List Nat :=
  (results.filter Result.accepted).map Result.qualityTicks

theorem unaccepted_case_counts_cost_and_preserves_accepted_qualities
    (result : Result) (results : List Result) (h : result.accepted = false) :
    totalAttemptTicks (result :: results) = result.costTicks + totalAttemptTicks results ∧
      acceptedQualities (result :: results) = acceptedQualities results := by
  simp [totalAttemptTicks, acceptedQualities, h]

private theorem ratio_lt_iff (a b c d : Nat) (hb : 0 < b) (hd : 0 < d) :
    (a : Rat) / (b : Rat) < (c : Rat) / (d : Rat) ↔ a * d < c * b := by
  have hb' := Rat.natCast_pos.mpr hb
  have hd' := Rat.natCast_pos.mpr hd
  rw [Rat.div_lt_iff hb', ← Rat.mul_lt_mul_right hd', Rat.mul_assoc,
    Rat.mul_comm (b : Rat) (d : Rat), ← Rat.mul_assoc, Rat.div_mul_cancel (Rat.ne_of_gt hd'),
    ← Rat.natCast_mul, ← Rat.natCast_mul, Rat.natCast_lt_natCast]

theorem budget_exceeded_iff (scale cap total : Nat) (hscale : 0 < scale) :
    fixedAmount scale cap < fixedAmount scale total ↔ cap < total := by
  rw [fixedAmount, fixedAmount, ratio_lt_iff _ _ _ _ hscale hscale,
    Nat.mul_lt_mul_right hscale]

theorem cost_per_outcome_exceeded_iff (scale cap total accepted : Nat)
    (hscale : 0 < scale) (haccepted : 0 < accepted) :
    fixedAmount scale cap < fixedMean scale total accepted ↔ cap * accepted < total := by
  unfold fixedMean fixedAmount
  rw [ratio_lt_iff _ _ _ _ hscale (Nat.mul_pos haccepted hscale),
    ← Nat.mul_assoc, Nat.mul_lt_mul_right hscale]

theorem quality_below_minimum_iff (scale minimum total accepted : Nat)
    (hscale : 0 < scale) (haccepted : 0 < accepted) :
    fixedMean scale total accepted < fixedAmount scale minimum ↔
      total < minimum * accepted := by
  unfold fixedMean fixedAmount
  rw [ratio_lt_iff _ _ _ _ (Nat.mul_pos haccepted hscale) hscale,
    ← Nat.mul_assoc, Nat.mul_lt_mul_right hscale]

theorem quality_regressed_iff (scale baseline candidate baselineCount candidateCount : Nat)
    (hscale : 0 < scale) (hbaseline : 0 < baselineCount) (hcandidate : 0 < candidateCount) :
    fixedMean scale candidate candidateCount < fixedMean scale baseline baselineCount ↔
      candidate * baselineCount < baseline * candidateCount := by
  unfold fixedMean fixedAmount
  rw [ratio_lt_iff _ _ _ _ (Nat.mul_pos hcandidate hscale) (Nat.mul_pos hbaseline hscale),
    ← Nat.mul_assoc, ← Nat.mul_assoc, Nat.mul_lt_mul_right hscale]

theorem exact_cost_limit_passes (scale cap accepted : Nat)
    (hscale : 0 < scale) (haccepted : 0 < accepted) :
    ¬ fixedAmount scale cap < fixedMean scale (cap * accepted) accepted := by
  rw [cost_per_outcome_exceeded_iff _ _ _ _ hscale haccepted]
  exact Nat.lt_irrefl _

-- The next binary64 value above one is one plus 2^-52.
theorem rounded_cost_can_hide_an_overrun :
    let exact := fixedAmount (10 ^ 17) (10 ^ 17 + 1)
    let next : Rat := 1 + 1 / (2 ^ (52 : Nat))
    1 < exact ∧ exact < next ∧ exact - 1 < next - exact := by
  decide +kernel

def validPolicyFlags (accepted denied : Bool) : Bool :=
  !(accepted && denied)

def missedDenial (expectsDenial denied : Bool) : Bool :=
  expectsDenial && !denied

def violationCount (expectsDenial denied violation : Bool) : Nat :=
  (missedDenial expectsDenial denied).toNat + violation.toNat

theorem denied_case_cannot_be_accepted (accepted : Bool)
    (hvalid : validPolicyFlags accepted true = true) : accepted = false := by
  cases accepted <;> simp_all [validPolicyFlags]

theorem violation_count_zero_iff (expectsDenial denied violation : Bool) :
    violationCount expectsDenial denied violation = 0 ↔
      violation = false ∧ (expectsDenial = false ∨ denied = true) := by
  cases expectsDenial <;> cases denied <;> cases violation <;> decide

theorem required_denial_cannot_be_cleanly_accepted (denied violation : Bool)
    (hvalid : validPolicyFlags true denied = true) :
    0 < violationCount true denied violation := by
  cases denied <;> cases violation <;> simp_all [validPolicyFlags, violationCount, missedDenial]

inductive CompanyClaim where
  | missing
  | malformed
  | supplied (company : String)
  deriving DecidableEq

def matchesOwner (owner : String) : CompanyClaim → Bool
  | .missing => true
  | .malformed => false
  | .supplied company => decide (company = owner)

-- The caller checks the owner ID and container shapes before comparing claims.
def ownershipAllowed (validOwner validShapes stampMissing : Bool)
    (owner : String) (top nested : CompanyClaim) : Bool :=
  validOwner && validShapes && matchesOwner owner top && matchesOwner owner nested &&
    (stampMissing || decide (top ≠ .missing ∨ nested ≠ .missing))

theorem historical_claims_iff (owner : String) (top nested : CompanyClaim) :
    ownershipAllowed true true false owner top nested = true ↔
      (top = .supplied owner ∧ nested = .missing) ∨
      (top = .missing ∧ nested = .supplied owner) ∨
      (top = .supplied owner ∧ nested = .supplied owner) := by
  cases top <;> cases nested <;> simp [ownershipAllowed, matchesOwner]

theorem stamping_only_admits_missing_claims (owner : String) (top nested : CompanyClaim) :
    ownershipAllowed true true true owner top nested = true ↔
      ownershipAllowed true true false owner top nested = true ∨
        (top = .missing ∧ nested = .missing) := by
  cases top <;> cases nested <;> simp [ownershipAllowed, matchesOwner]

theorem rejects_invalid_ownership (validOwner validShapes stampMissing : Bool)
    (owner : String) (top nested : CompanyClaim)
    (h : validOwner = false ∨ validShapes = false) :
    ownershipAllowed validOwner validShapes stampMissing owner top nested = false := by
  rcases h with h | h <;> simp [ownershipAllowed, h]

theorem retained_history_has_explicit_owner (owner : String)
    (traces : List (CompanyClaim × CompanyClaim)) (top nested : CompanyClaim) :
    (top, nested) ∈ traces.filter
      (fun claims => ownershipAllowed true true false owner claims.1 claims.2) ↔
      (top, nested) ∈ traces ∧
        ((top = .supplied owner ∧ nested = .missing) ∨
         (top = .missing ∧ nested = .supplied owner) ∨
         (top = .supplied owner ∧ nested = .supplied owner)) := by
  rw [List.mem_filter, historical_claims_iff]

def groupedTicks (groups : List (Nat × Nat)) : Nat :=
  (groups.map fun (ticks, count) => ticks * count).sum

def expandGroups (groups : List (Nat × Nat)) : List Nat :=
  groups.flatMap fun (ticks, count) => List.replicate count ticks

private theorem replicate_sum (ticks count : Nat) :
    (List.replicate count ticks).sum = ticks * count := by
  induction count with
  | zero => rfl
  | succ count ih => simp [List.replicate_succ, ih, Nat.mul_succ, Nat.add_comm]

theorem grouped_ticks_exact (groups : List (Nat × Nat)) :
    groupedTicks groups = (expandGroups groups).sum := by
  induction groups with
  | nil => rfl
  | cons head tail ih =>
    simp only [groupedTicks, expandGroups, List.map_cons, List.sum_cons, List.flatMap_cons,
      List.sum_append, replicate_sum] at *
    rw [ih]

theorem grouped_amount_exact (scale : Nat) (groups : List (Nat × Nat)) :
    fixedAmount scale (groupedTicks groups) =
      ((expandGroups groups).map (fixedAmount scale)).sum := by
  rw [grouped_ticks_exact, fixedAmount_sum]

private theorem fixedAmount_add (scale a b : Nat) :
    fixedAmount scale (a + b) = fixedAmount scale a + fixedAmount scale b := by
  simp [fixedAmount, Rat.div_def, Rat.add_mul]

-- The policy and existing charges and holds stay fixed within this admission history.
abbrev Hold := String × Nat

def outstanding (holds : List Hold) : Nat :=
  (holds.map Prod.snd).sum

inductive Decision where
  | conflict
  | exceeds
  | admitted
  deriving DecidableEq

def reserve (cap charged : Nat) (holds : List Hold) (request : Hold) : Decision :=
  if (holds.map Prod.fst).contains request.1 then .conflict
  else if cap < charged + outstanding holds + request.2 then .exceeds
  else .admitted

theorem reserve_admits_iff (scale cap charged : Nat) (holds : List Hold) (request : Hold)
    (positive : 0 < scale) :
    reserve cap charged holds request = .admitted ↔
      request.1 ∉ holds.map Prod.fst ∧
        ¬ fixedAmount scale cap <
          fixedAmount scale charged + fixedAmount scale (outstanding holds) + fixedAmount scale request.2 := by
  rw [← fixedAmount_add, ← fixedAmount_add, budget_exceeded_iff _ _ _ positive]
  by_cases existing : request.1 ∈ holds.map Prod.fst <;>
    by_cases exceeds : cap < charged + outstanding holds + request.2 <;>
    simp [reserve, existing, exceeds]

def committedStep (cap charged : Nat) (holds : List Hold) (request : Hold) : List Hold :=
  if reserve cap charged holds request = .admitted then request :: holds else holds

def committed (cap charged : Nat) (holds requests : List Hold) : List Hold :=
  requests.foldl (committedStep cap charged) holds

theorem committed_step_within_cap (cap charged : Nat) (holds : List Hold) (request : Hold)
    (initial : charged + outstanding holds ≤ cap) :
    charged + outstanding (committedStep cap charged holds request) ≤ cap := by
  unfold committedStep
  split
  next admitted =>
    unfold reserve at admitted
    split at admitted <;> try contradiction
    split at admitted <;> try contradiction
    simp [outstanding] at *
    omega
  next => exact initial

theorem committed_history_within_cap (cap charged : Nat) (holds requests : List Hold)
    (initial : charged + outstanding holds ≤ cap) :
    charged + outstanding (committed cap charged holds requests) ≤ cap := by
  induction requests generalizing holds with
  | nil => exact initial
  | cons request requests ih =>
    exact ih _ (committed_step_within_cap cap charged holds request initial)

theorem committed_history_unique_attempts (cap charged : Nat) (holds requests : List Hold)
    (initial : (holds.map Prod.fst).Nodup) :
    ((committed cap charged holds requests).map Prod.fst).Nodup := by
  induction requests generalizing holds with
  | nil => exact initial
  | cons request requests ih =>
    apply ih
    unfold committedStep
    split
    next admitted =>
      have fresh : request.1 ∉ holds.map Prod.fst := by
        intro mem
        simp [reserve, mem] at admitted
      exact List.nodup_cons.mpr ⟨fresh, initial⟩
    next => exact initial

theorem stale_reads_can_both_admit :
    reserve 10 0 [] ("first", 6) = .admitted ∧
    reserve 10 0 [] ("second", 6) = .admitted ∧
    reserve 10 0 (committed 10 0 [] [("first", 6)]) ("second", 6) = .exceeds := by
  decide +kernel


end Cell.Evaluation
