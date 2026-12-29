import Init

namespace Cell.DeliveryContext

structure Scope where
  companyId : String
  goalId : String
  workItemId : String
  deriving DecidableEq

structure GoalReply where
  companyId : String
  goalId : String

structure WorkReply where
  scope : Scope
  status : String

def eligible (status : String) : Bool :=
  ["queued", "ready", "running", "blocked", "awaiting_approval", "failed"].contains status

def resolve (goal : GoalReply) (work : WorkReply) : Option Scope :=
  if goal.companyId = work.scope.companyId ∧ goal.goalId = work.scope.goalId ∧
      eligible work.status = true then
    some work.scope
  else none

theorem resolveSomeIff (goal : GoalReply) (work : WorkReply) (requested : Scope) :
    resolve goal work = some requested ↔
      goal.companyId = requested.companyId ∧ goal.goalId = requested.goalId ∧
      work.scope.companyId = requested.companyId ∧ work.scope.goalId = requested.goalId ∧
      work.scope.workItemId = requested.workItemId ∧ eligible work.status = true := by
  constructor
  · intro accepted
    unfold resolve at accepted
    split at accepted
    next agrees =>
      have same := Option.some.inj accepted
      subst requested
      exact ⟨agrees.1, agrees.2.1, rfl, rfl, rfl, agrees.2.2⟩
    next => contradiction
  · rintro ⟨goalCompany, goalId, workCompany, workGoal, workId, status⟩
    have same : work.scope = requested := by
      cases work with
      | mk scope workStatus =>
        cases scope
        cases requested
        simp_all
    have companiesAgree := goalCompany.trans workCompany.symm
    have goalsAgree := goalId.trans workGoal.symm
    unfold resolve
    rw [ite_eq_left ⟨companiesAgree, goalsAgree, status⟩, same]

theorem acceptedScopeUnique (goal : GoalReply) (work : WorkReply) (a b : Scope)
    (first : resolve goal work = some a) (second : resolve goal work = some b) : a = b :=
  Option.some.inj (first.symm.trans second)

end Cell.DeliveryContext
