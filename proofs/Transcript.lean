import Init

namespace Cell.Transcript

structure Message where
  bytes : Nat
  orphan : Bool
  deriving DecidableEq

-- Each message width includes its JSON encoding. Brackets and separators are two bytes each.
def size : List Message → Nat
  | [] => 2
  | [m] => m.bytes + 2
  | m :: n :: tail => m.bytes + 2 + size (n :: tail)

def fast (limit : Nat) : Nat → List Message → List Message
  | remaining, m :: n :: tail =>
    if remaining ≤ limit then m :: n :: tail
    else fast limit (remaining - (m.bytes + 2)) (n :: tail)
  | _, xs => xs

def rescan (limit : Nat) : List Message → List Message
  | m :: n :: tail =>
    if size (m :: n :: tail) ≤ limit then m :: n :: tail else rescan limit (n :: tail)
  | xs => xs

theorem decrementMatchesEveryRescan (limit : Nat) (xs : List Message) :
    fast limit (size xs) xs = rescan limit xs := by
  induction xs with
  | nil => rfl
  | cons m tail ih =>
    cases tail with
    | nil => rfl
    | cons n rest =>
      rw [fast, rescan, size, Nat.add_sub_cancel_left, ih]

theorem rescanSuffix (limit : Nat) (xs : List Message) :
    rescan limit xs <:+ xs ∧
    ((rescan limit xs).length ≤ 1 ∨ size (rescan limit xs) ≤ limit) := by
  induction xs with
  | nil => simp [rescan]
  | cons m tail ih =>
    cases tail with
    | nil => simp [rescan]
    | cons n rest =>
      rw [rescan]
      split
      · exact ⟨List.suffix_refl _, Or.inr (by assumption)⟩
      · exact ⟨ih.1.trans (List.suffix_cons _ _), ih.2⟩

def clean (xs : List Message) := xs.dropWhile Message.orphan

theorem cleanProperties (xs : List Message) :
    clean xs <:+ xs ∧ size (clean xs) ≤ size xs ∧
    ∀ m rest, clean xs = m :: rest → m.orphan = false := by
  refine ⟨List.dropWhile_suffix _, ?_⟩
  induction xs with
  | nil => simp [clean]
  | cons m tail ih =>
    unfold clean at *
    rw [List.dropWhile_cons]
    split
    · have h : size tail ≤ size (m :: tail) := by
        cases tail <;> simp [size]
      exact ⟨Nat.le_trans ih.1 h, ih.2⟩
    · simp_all

theorem byteTrim (limit : Nat) (xs : List Message) :
    let ys := clean (fast limit (size xs) xs)
    ys <:+ xs ∧ (ys.length ≤ 1 ∨ size ys ≤ limit) := by
  rw [decrementMatchesEveryRescan]
  have h := rescanSuffix limit xs
  have c := cleanProperties (rescan limit xs)
  exact ⟨c.1.trans h.1, h.2.imp (Nat.le_trans c.1.length_le ·) (Nat.le_trans c.2.1 ·)⟩

theorem messageTrim (limit : Nat) (xs : List Message) :
    let ys := clean (xs.drop (xs.length - limit))
    ys <:+ xs ∧ ys.length ≤ limit := by
  have h := (cleanProperties (xs.drop (xs.length - limit))).1
  refine ⟨h.trans (List.drop_suffix _ _), Nat.le_trans h.length_le ?_⟩
  rw [List.length_drop]
  omega

theorem oversizedSingletonIsKept :
    let xs := [Message.mk 9 false]
    size (clean (fast 5 (size xs) xs)) > 5 := by decide

end Cell.Transcript
