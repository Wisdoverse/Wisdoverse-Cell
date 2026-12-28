# Fixed operator outcomes, 2026-12-27

All three cases passed locally with synthetic data, PostgreSQL and an authenticated Control Plane API.
Scripted reviewers made explicit decisions. No business owner or paid provider participated.
One attempt means one execution of the work. Review requests, reads and replays are counted separately.

## Software delivery

The [native browser case](../../frontend/e2e/native-requirement-intake-real-api.spec.ts) submitted “Export reviewed evidence for the selected work.”
The [fixture](../../scripts/native_intake_browser_fixture.py) used `DeliveryFixtureLLM`, local Git branches and synthetic OpenProject, Forge and GitLab services.

- **Expected** one approved plan for parent 902, two completed children and independently identifiable QA results for their exact heads.
- **Observed** one intake run, one delivery run and one handoff. Children 8814 and 8832 had distinct tasks, workflows and QA runs.
  Both passed Python L0 checks with report and manifest digests.
- **Verdict** the synthetic delivery reviewer approved the plan and accepted the delivery artifact.
  Closure used the returned acceptance ID. Reload preserved the artifact hash. Replaying completion returned the same terminal record.

Child costs were unknown. Forge source provenance remained unverified.

## Operating report

The [first-success command](../runbooks/product-governance.md#synthetic-operating-report) used the [fixed sample](../../scripts/fixtures/operating_report.json) without a language model.
The expected 2026-Q3 sample and the generated report agreed on all five values.

| Revenue | Expenses | Net operating income | Open items | At risk |
| ---: | ---: | ---: | ---: | ---: |
| $125,000 | $83,000 | $42,000 | 7 | 2 |

Four CLI processes shared one checkpoint for a new company.
The initial process produced one report. Restart without a review reason made eight reads and no writes.
The scripted reviewer then accepted the artifact and closed the work in two writes.
The final resume made nine reads and no writes.
PostgreSQL retained one run, one zero-cost usage record, one matching review and one completed work item.

The report ran again on December 28 with the same sample and a fresh company.
The values, review, read counts and persisted outcome matched. Timings varied on the shared host.

| Local run | Company and work setup | Output and usage retrieval | Execution start through acceptance |
|---|---:|---:|---:|
| December 27 | 0.799 s | 0.596 s | 1.393 s |
| December 28 | 2.782 s | 3.644 s | 8.259 s |

These intervals overlap. The last includes the scripted restart and decision.
They exclude installation and do not estimate human review time.

## Failure recovery

The [operator browser case](../../frontend/e2e/control-plane-real-api.spec.ts) used two separately approved local process attempts without a language model.

- **Expected** no acceptance for diagnostic output, no closure after rejection and one outcome after explicit acceptance.
- **Observed** the first process failed. The reassigned retry succeeded. A $0.10 estimated charge and $0.02 measured charge totaled $0.12.
- **Verdict** the operator rejected the retry artifact. Premature closure returned HTTP 409.
  The same operator accepted that artifact under a new review ID. Closure used that ID.
  The workbench showed one accepted work item out of one attempted and one successful run out of two.

A separate local experiment combined the [HTTP worker fixture](../../tests/integration/test_recurring_worker_runtime.py) with Chromium.
A receiver recorded one effect and withheld its reply. The scheduler blocked another attempt.
After an API restart, the operator inspected the same run and confirmed reconciliation.
One $0.10 ceiling charge and one recovery audit remained. Repeated recovery returned HTTP 409.
This experiment adds no business acceptance and runs outside the two browser cases.

## Configuration and reproduction

Use the `Real PostgreSQL operator browser acceptance` step in the [CI workflow](../../.github/workflows/ci.yml) for the browser cases.
Use the same checkpoint for all four report invocations.
Provide the same review reason on the third and fourth invocations.

The table identifies the seven committed inputs. Use the commit that added this page for the fixed outcomes row.
Find it with `git log -1 --diff-filter=A --format=%H -- docs/evidence/fixed-outcomes-2026-12-27.md`.
The checksums below the command describe earlier local runs outside the published history.
Their browser inputs changed across #620, #627, #639 and #643.

| Stage | SHA-256 of the seven checksum lines |
|---|---|
| Fixed outcomes | `ed526201747664d3bdf6a2bbe3f390962918c70d254fab7e21d5054e1887c9bf` |

Check the fixture and test revision from the repository root with GNU utilities.

```sh
sha256sum scripts/first_success.py scripts/fixtures/operating_report.json \
  scripts/roadmap_acceptance_server.py scripts/native_intake_browser_fixture.py \
  tests/helpers/native_delivery_browser_provider.py \
  frontend/e2e/control-plane-real-api.spec.ts \
  frontend/e2e/native-requirement-intake-real-api.spec.ts | sha256sum
```

The recorded digest was `086cb0e05d9b5ef089193e92ce3a6a514f85cf9c10f50d3f7962c3bcc681f207`.
It identifies these seven inputs only. Each case describes one observed workflow.
Live provider charges, target recovery and business approval remain open.
