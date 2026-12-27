import Init

namespace Cell.Heartbeat

-- Signed UTC seconds use floor division, including times before the Unix epoch.
def start (interval now : Int) : Int := now / interval * interval

theorem contains (interval now : Int) (positive : 0 < interval) :
    start interval now ≤ now ∧ now < start interval now + interval := by
  have div := Int.emod_add_mul_ediv now interval
  have rem := Int.emod_lt_of_pos now positive
  have low := Int.emod_nonneg now (by omega : interval ≠ 0)
  rw [Int.mul_comm interval] at div
  unfold start
  omega

theorem sameSlot (interval now offset : Int) (positive : 0 < interval)
    (low : 0 ≤ offset) (high : offset < interval) :
    start interval (start interval now + offset) = start interval now := by
  unfold start
  rw [Int.add_comm, Int.mul_comm (now / interval), Int.add_mul_ediv_left _ _ (by omega),
    Int.ediv_eq_zero_of_lt low high, Int.zero_add, Int.mul_comm]

def key (agent : String) (interval now : Int) := (agent, interval, start interval now)

theorem slotKeyEqIff (a b : String) (i j x y : Int) :
    key a i x = key b j y ↔ a = b ∧ i = j ∧ start i x = start j y := by
  simp [key]

theorem legacyCollision :
    (1770000000 : Int) / 300 = 1775900000 / 301 ∧
    key "ops" 300 1770000000 ≠ key "ops" 301 1775900000 := by decide

end Cell.Heartbeat
