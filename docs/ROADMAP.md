# ai-applier — Implementation Roadmap

- **Status:** Active; update after each audit or completed milestone.
- **Rule:** Do not mark a feature complete merely because its page exists.

## Status definitions

- `[x]` Implemented and verified against its acceptance criteria.
- `[~]` Partially implemented or only manually verified.
- `[ ]` Not yet verified or not implemented.
- `[!]` Blocked or needs a decision.

## Phase 0 — Baseline and project hygiene

- [x] Next.js frontend and FastAPI backend exist.
- [x] Clerk authentication integration exists; production Clerk configuration remains intentionally deferred.
- [x] SQLAlchemy models and Alembic migrations exist.
- [x] Dashboard loads jobs and the current user's applications.
- [x] Save-job and status-update workflow manually verified, including refresh persistence.
- [x] Project-owned backend tests identified and routinely executed.
- [x] Frontend TypeScript, ESLint, and production build checks established and repeatedly passed.
- [x] Git ignore rules, secret handling, and repository hygiene reviewed.
- [~] Navigation items and dashboard actions have been reviewed incrementally; complete end-to-end audit remains open.
- [~] Product and technical documentation exist; this audit is updating stale implementation descriptions.

## Phase 1 — Core data and security

- [~] Audit ownership checks across user-owned resources; cross-user tests cover resumes, profiles, answers, applications and history, executions and handoffs, campaigns, batches and item mutations, cover-letter generation and drafts, and screening/automation workflows. Review of remaining authorization edge cases is still open.
- [~] Verify unauthenticated, expired-token, and cross-user behavior; real Clerk SDK expired-token rejection and unauthenticated tests across protected application, profile, resume, answer, draft, execution, batch, campaign, screening, and all admin job routes are covered. Broader authorization edge cases are still open.
- [x] Review duplicate-application and idempotency behavior; define and test consistent duplicate policies for the audited workflows.
- [x] Add bounded pagination and predictable validation for audited list/search endpoints; cover pagination boundaries and deterministic ordering with regression tests.
- [~] Audit database constraints, migrations, indexes, idempotency, and critical transaction workflows; PostgreSQL integration tests cover application-batch locking, automation queue locking and cancellation/reconciliation, atomic application submission starts/completion/competing outcomes, manual application status updates racing with submission completion, execution deletion racing with submission-state transitions, execution review racing with deletion, handoff redemption racing with submission start, handoff issuance racing with execution deletion, preparation coordination with resume deletion, cover-letter edits, concurrent cover-letter draft updates, and candidate-answer approval changes, Himalayas batch cursor serialization, and application-campaign updates racing with concurrent edits. Migration `d44658883f0d` backfills initial status history for existing applications with known owners; ownerless legacy records remain untouched. Broader application-wide transaction review remains open.
- [x] Add backend tests for authentication, ownership, and core application workflows.
- [x] Audit all dashboard statistics against clearly defined source data.

**Exit gate:** core job/application operations pass automated tests, including negative authorization tests.

## Phase 2 — Candidate profile and documents

- [x] Define and validate the candidate profile schema.
- [x] Implement authenticated profile read/update operations and dashboard UI.
- [x] Support PDF and DOCX resume uploads with a 5 MB limit.
- [x] Store resume files privately and scope listing, parsing, download, and deletion to the owner.
- [x] Add resume file validation and ownership tests.
- [x] Extract resume text for matching and document-generation workflows.
- [x] Support resume-based candidate profile autofill.

**Exit gate:** implemented. Continue regression testing as profile and document workflows evolve.

## Phase 3 — Job ingestion and discovery

- [ ] Choose initial legitimate job sources and confirm access requirements.
- [ ] Define a normalized job schema and source attribution.
- [ ] Implement ingestion, deduplication, and failure reporting.
- [ ] Add search, filters, and pagination.
- [ ] Preserve source links and avoid presenting expired or uncertain jobs as verified active jobs.
- [ ] Add ingestion tests and a repeatable update process.

**Exit gate:** the catalog can be populated and refreshed reliably, with duplicate and source behavior tested.

## Phase 4 — Matching and AI assistance

- [ ] Select the provider/model and define cost and rate limits.
- [x] Define and implement an explainable resume-to-job matching contract.
- [x] Rank stored jobs against an authenticated user's uploaded resume.
- [x] Explain matched terms, missing textual evidence, and required/preferred requirements.
- [x] Show requirement evidence by recognized resume section.
- [x] Keep resume relevance separate from geographic eligibility and listing status.
- [x] Add deterministic regression tests for matching, requirement classification, and text-noise reduction.
- [ ] Improve structured resume extraction beyond heading-based section grouping.
- [ ] Evaluate AI-assisted matching separately from the deterministic baseline.
- [ ] Generate editable, job-specific resume/cover-letter drafts.
- [ ] Add timeouts, retries where appropriate, provider error handling, and tests.
- [ ] Clearly distinguish generated suggestions from user-approved content.

**Exit gate:** deterministic matching is explainable and tested. Any future provider-backed outputs must be grounded in supplied data, reviewable, and fail safely when the provider is unavailable.

## Phase 5 — Application workflow

- [x] Implement application detail and notes editing.
- [x] Persist status transitions and application status history.
- [x] Provide execution review and explicit approval before an execution can proceed.
- [x] Keep external employer submission under direct candidate control.
- [x] Record execution outcomes and distinguish confirmed submission from uncertain or failed outcomes.
- [x] Add tests for execution ownership, lifecycle operations, and handoff-related failure cases.
- [x] Add lightweight execution list responses and an owner-protected detail endpoint.
- [x] Lazy-load and cache execution snapshots in the dashboard; manually verified after refresh.

**Exit gate:** implemented for the current human-controlled workflow. Continue testing failure and duplicate-action edge cases as the workflow evolves.

## Phase 5A — Browser-assisted ATS preparation

- [x] Add database fields and migration for extension handoff credentials.
- [x] Implement authenticated handoff issuance for owned, approved executions.
- [x] Implement short-lived, single-use redemption with expiry, replay protection, and replacement invalidation.
- [x] Add backend tests for handoff ownership, approval, expiry, and redemption behavior.
- [x] Create the Chrome Manifest V3 extension.
- [x] Implement Greenhouse page matching and supported-field population.
- [x] Require an explicit candidate action before populating fields.
- [x] Keep populated fields reviewable and editable.
- [x] Keep login, CAPTCHA, human verification, resume uploads, unsupported fields, and final submission manual.
- [x] Never automate the employer Submit action.
- [x] Keep extension form population separate from execution submission state.
- [ ] Complete a fresh end-to-end extension smoke test against a representative Greenhouse application form.
- [ ] Evaluate Lever and Ashby only after the Greenhouse workflow is fully validated.

**Exit gate:** backend handoff implementation and tests are complete. Fresh end-to-end extension validation and any additional ATS integrations remain open.

## Phase 6 — Quality and operational readiness

- [ ] Add automated frontend tests for key interactions.
- [ ] Add backend integration tests and authorization tests.
- [ ] Run the full test suite and production build.
- [ ] Audit accessibility and responsive behavior.
- [ ] Verify environment variables, CORS, HTTPS, database migrations, and secrets.
- [ ] Document logging, backups, restore procedures, and incident troubleshooting.
- [ ] Test the production deployment using a non-destructive smoke-test checklist.

**Exit gate:** the MVP completion gate in `PRD.md` is satisfied.

## Working agreement

1. Inspect before editing.
2. Prefer small, reversible changes.
3. Write acceptance criteria before implementing a feature.
4. Add tests for new behavior and regressions.
5. Run relevant checks after each change.
6. Review `git diff` before committing.
7. Do not deploy until the deployment gate is met.
8. Update this roadmap when work is verified—not merely attempted.
