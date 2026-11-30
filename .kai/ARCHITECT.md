# Architect notes

Kept by KAI from the Architect's plans and reviews, newest last. Read these before you build: they are the direction and the decisions already made for this project. If one is out of date, say so in your reply instead of following it blindly.

## 2026-11-19 · Plan · Remove the unused fixture, verify the F11 regression, and record the fresh desktop check. Keep Phase 3 unsigned pending the web-build gate and live local-model 
Goal: Remove the unused fixture, verify the F11 regression, and record the fresh desktop check. Keep Phase 3 unsigned pending the web-build gate and live local-model run.

Files to touch:
- desktop/features/copilot/main/chat/privacy.test.js
- desktop/reports/phase-3-acceptance.md
- desktop/reports/phase-3-security-review.md

Leave alone:
- Do not change test assertions, the privacy scanner, context builder, dependencies, unrelated files, or earlier commits.
- Do not mark Phase 3 or the full ZuriCopilot plan complete.
- Do not reuse historical test counts as current results.

Done when:
- The digit-heavy-ID test has no unused conversation fixture and still passes [storedMessage] to assembleContext and assembled.messages directly to buildCloudPayload.
- A fresh main build, focused privacy test, and full desktop check each exit 0; the focused count and full check summary are recorded separately.
- The acceptance report records the actual fresh full-check exit code and final summary as a current result, separate from its historical failing run.
- Git diff and status are inspected; only the three named files are staged by explicit path, committed, and pushed. The final report gives the actual commit and status.

Before you run tests, run: cd desktop && npm run build:main

To run one test file: cd desktop && node --test {file}

## 2026-11-19 · Sent back · Remove the unused fixture, verify the F11 regression, and record the fresh desktop check. Keep Phase 3 unsigned pending the web-build gate and live local-model 
The F11 test and report wording are in place, but the required verification record is incomplete. The security review was committed in 2035a61; the claim that it remains untracked is false.
- Run the main build, focused privacy test, and full desktop check from desktop in that order. Record each actual exit code, the focused test count, and the full check's final unit and database summaries separately. Do not infer exit codes from the report's counts.
- In desktop/reports/phase-3-acceptance.md, add the fresh full check's explicit exit code beside its current summary. Keep the pre-fix failing run labeled historical.
- Inspect the scoped diff and Git status, then commit and push only the required report correction by explicit path. Report the new commit and final status accurately. Leave the unrelated working-tree changes and earlier commits untouched.

## 2026-11-19 · Architect stepped in · Fix the TimeOffPages test race and verify the root test suite. Preserve the completed F11 work and Phase 3 unsigned status.
Why: The Implementer has failed review 3 times in a row. Latest problems:  and summaries, and trace any failure through WhereWeWorkView.jsx and its request mock. The expectRequest helper already returned the call before a7c2623; do not present that formatting change as the fix. If a real code or test-fixture defect is found, make the smallest focused change without weakening assertions, rerun both chec
Goal: Fix the TimeOffPages test race and verify the root test suite. Preserve the completed F11 work and Phase 3 unsigned status.

Files to touch:
- src/components/TimeOffPages.test.jsx

Leave alone:
- Do not edit the F11 files, WhereWeWorkView.jsx, setup-tests.js, dependencies, unrelated files, or earlier commits.
- Do not change expected values, remove assertions, skip tests, or stage unrelated paths.
- Do not claim a check passed without its actual exit code and summary.

Done when:
- The test waits until Save my usual week is enabled before clicking it, then observes the PUT request.
- The focused test and root npm test each exit 0, with their test summaries reported separately.
- Git diff and status are inspected; only src/components/TimeOffPages.test.jsx is committed by explicit path and pushed if it changed.

KAI will run this before the review and the work cannot be approved while it fails: npm test

To run one test file: npx vitest run {file} --maxWorkers=2

## 2026-11-19 · Sent back · Fix the TimeOffPages test race and verify the root test suite. Preserve the completed F11 work and Phase 3 unsigned status.
The code change is correctly scoped and the root suite passes, but the required focused test exit code and summary are not verified.
- Run `npx vitest run src/components/TimeOffPages.test.jsx --maxWorkers=2` in an environment that permits Vitest to spawn. Report its actual exit code and test summary. If it passes, make no further file or commit changes.

## 2026-11-19 · Approved · Fix the TimeOffPages test race and verify the root test suite. Preserve the completed F11 work and Phase 3 unsigned status.
The test waits for the Save button to become enabled before clicking, observes the PUT request, and the scoped commit is pushed. The focused and root test results satisfy the brief.

## 2026-11-19 · Plan · Close the inherited web-build gate and verify a live local-model chat turn. Then record Phase 3 acceptance and start one small Phase 4 documents slice.
Goal: Close the inherited web-build gate and verify a live local-model chat turn. Then record Phase 3 acceptance and start one small Phase 4 documents slice.

Files to touch:
- desktop/scripts/verify-web-unchanged.test.mjs
- desktop/scripts/verify-web-unchanged.mjs
- desktop/reports/phase-1-acceptance.md
- desktop/reports/phase-2-acceptance.md
- desktop/reports/phase-3-acceptance.md
- desktop/reports/phase-4-acceptance.md

Leave alone:
- Do not change the F11 implementation, unrelated web files, dependencies, or earlier commits.
- Do not install or download a local model without approval.
- Do not mark any gate passed from historical output; stop before Phase 4 if either gate remains open.
- Stage only files changed for this task by explicit path.

Done when:
- The proof tests show that the exact approved access change is allowed while unrelated web changes and other Copilot content still fail.
- A fresh web proof, root npm test, Django test suite, and desktop check have recorded exit codes and summaries.
- A real local-model turn through the shipped chat path streams a reply and records the model as local, with evidence in the Phase 3 report.
- Phase 1 through Phase 3 reports agree on the verified gate results; Phase 4 is marked started only after Phase 3 is accepted.

Before you run tests, run: cd desktop && npm run build:main

To run one test file: cd desktop && node --test {file}

## 2026-11-19 · Plan · Repair the unchanged-web proof and correct the Phase 1 through Phase 3 reports using fresh, verified results. Keep Phase 3 unsigned and do not start Phase 4 unl
Goal: Repair the unchanged-web proof and correct the Phase 1 through Phase 3 reports using fresh, verified results. Keep Phase 3 unsigned and do not start Phase 4 unless the web proof and a real local-model turn both pass.

Files to touch:
- desktop/scripts/verify-web-unchanged.test.mjs
- desktop/scripts/verify-web-unchanged.mjs
- desktop/reports/phase-1-acceptance.md
- desktop/reports/phase-2-acceptance.md
- desktop/reports/phase-3-acceptance.md

Leave alone:
- Do not edit the F11 implementation, unrelated web files, dependencies, earlier commits, or KAI notes.
- Do not install or download a local model without approval.
- Do not treat the recorded deepseek-flash cloud turn as a local turn, or a timeout as exit 0.
- Do not mark any phase accepted while a required gate fails. Stage only task files by explicit path.

Done when:
- node --check passes for both verifier files, and the focused verifier test exits 0.
- Tests prove that only the exact approved access change is allowed; an extra change in an allowed file, another protected file, and other Copilot text in the same built line all fail.
- A fresh web proof records its actual exit code and final result. Any remaining p1, p3, p4, b2, d1, or m5 failure remains open in the reports.
- Phase 1 through Phase 3 reports agree on the gate status. Each newly cited root, Django, and desktop run has its actual exit code and final summary.
- Phase 3 records a real streamed local-model turn with stored cloud=false, or explicitly says the local gate is pending. Phase 4 remains unstarted until all gates pass.

Before you run tests, run: cd desktop &&

## 2026-11-19 · Re-planned · Repair the unchanged-web proof and correct the Phase 1 through Phase 3 reports using fresh, verified results. Keep Phase 3 unsigned and do not start Phase 4 unl
The Implementer is repeating tests that do not exercise the allowance and has changed the verifier during a test-only step. The focused test fails, the web proof is still unsafe, and the reports contradict the observed gate status.

## 2026-11-19 · Plan · Finish the unchanged-web proof and record its real result. Keep Phase 3 unsigned and Phase 4 unstarted until that proof and a streamed local-model turn with sto
Goal: Finish the unchanged-web proof and record its real result. Keep Phase 3 unsigned and Phase 4 unstarted until that proof and a streamed local-model turn with stored cloud=false both pass.

Files to touch:
- desktop/scripts/verify-web-unchanged.test.mjs
- desktop/scripts/verify-web-unchanged.mjs
- desktop/reports/phase-1-acceptance.md
- desktop/reports/phase-2-acceptance.md
- desktop/reports/phase-3-acceptance.md

Leave alone:
- Do not edit F11, unrelated web files, dependencies, or KAI notes.
- Do not install or download a local model without approval.
- Do not treat the deepseek-flash cloud turn as local or a failed command as passed.
- Stage only task files by explicit path.

Done when:
- The verifier tests directly accept each exact approved patch and reject an extra edit in an approved file, another protected file, and other Copilot text on the same built line as the approved token.
- Both verifier files pass node --check and the focused test exits 0.
- The reports give the fresh web-proof command, actual exit code, and final result, and agree on whether the gate is open.
- Phase 3 shows a streamed shipped-path local turn with stored cloud=false, or explicitly keeps the local gate pending and Phase 3 unsigned.

KAI will run this before the review and the work cannot be approved while it fails: npm run check

Before you run tests, run: cd desktop && npm run build:main

To run one test file: cd desktop && node --test {file}
