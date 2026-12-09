# ai-applier — Architecture

- **Status:** Current-state overview based on repository inventory and manual workflow reports.
- Verify implementation details in source before making structural changes.

## 1. System overview

```text
Browser
  |
  v
Next.js frontend (frontend/)
  |-- App Router pages
  |-- Clerk authentication UI/session
  |-- Dashboard and application-tracking UI
  |
  | HTTPS/JSON requests; authenticated requests carry a Clerk bearer token
  v
FastAPI backend (backend/app/)
  |-- API routes
  |-- Authentication dependency
  |-- Pydantic schemas
  |-- SQLAlchemy models/session
  |
  v
Configured relational database
  |-- Jobs
  |-- Applications
  |-- Alembic-managed schema migrations
```

This diagram describes the known shape of the application, not a guarantee that every production environment is configured.

## 2. Frontend

Observed files:
- `frontend/app/page.tsx` — landing page.
- `frontend/app/dashboard/page.tsx` — dashboard and current job/application workflow.
- `frontend/app/sign-in/[[...sign-in]]/page.tsx` — sign-in route.
- `frontend/app/sign-up/[[...sign-up]]/page.tsx` — sign-up route.
- `frontend/components/ApplicationTracker.tsx` — application-tracking component.
- `frontend/components/BackendAuthCheck.tsx` — backend authentication diagnostic component.
- `frontend/components/Navbar.tsx` — navigation component.
- `frontend/proxy.ts` — request proxy/middleware-related configuration; inspect before changing auth routing.
- `frontend/app/globals.css` — global styling.

The dashboard currently calls the backend for jobs and applications, then joins those records in the UI. The UI should not treat client-side state as the source of truth for persisted data.

## 3. Backend

Observed files:
- `backend/app/main.py` — FastAPI application, health routes, current-user route, and application setup.
- `backend/app/api/jobs.py` — job endpoints.
- `backend/app/api/applications.py` — application endpoints.
- `backend/app/core/auth.py` — authentication logic.
- `backend/app/core/config.py` — configuration.
- `backend/app/db/session.py` and `backend/app/db/dependencies.py` — database setup and dependencies.
- `backend/app/models/` — SQLAlchemy models.
- `backend/app/schemas/` — API schemas.
- `backend/migrations/` — Alembic migrations.

The backend, not the browser, must enforce authorization and validate mutations.

### Resume parsing and job matching

The resume-to-job matching flow is implemented across these components:

- `backend/app/api/resumes.py` — authenticated resume upload, listing,
  download, deletion, and ownership checks.
- `backend/app/services/resume_text.py` — PDF/DOCX text extraction.
- `backend/app/services/structured_resume_parser.py` — deterministic
  section recognition and grouping.
- `backend/app/services/resume_job_matching.py` — text normalization,
  feature preparation, corpus term weighting, scoring, requirement
  classification, and section-level evidence.
- `backend/app/api/jobs.py` — authenticated `GET /api/jobs/matches`
  orchestration and pagination.
- `backend/app/schemas/job.py` — typed match response schemas.

The matching request selects an uploaded resume by `resume_id`. The backend
resolves it using both the resume ID and authenticated user identity, checks
the stored path, extracts its text, and prepares matching features.

The structured parser recognizes common headings for summary, skills,
experience, projects, education, certifications, contact information, and
other sections. Section features are used to explain where requirement terms
appear. This evidence is explanatory and does not change the relevance score.

The matcher compares resume text with stored job titles, descriptions, and
explicit requirements. Its component weights are 45% title overlap, 30%
description overlap, and 25% requirement overlap. Confidence adjustments
account for limited evidence. Preferred requirements are classified and
reported separately.

Job-corpus term weights are prepared independently of the selected resume.
Jobs are scored and ranked before `skip`/`limit` pagination is applied.

This baseline is deterministic; it does not require an AI provider call.
The score represents textual relevance, not hiring probability or verified
candidate proficiency. Geographic eligibility, listing status, and resume
fit remain separate dimensions.

The parser is intentionally lightweight. It groups text under recognized
headings rather than extracting a complete structured employment history.
Unknown headings and unusual document layouts can affect section evidence.

## 4. Authentication and authorization

Clerk is the configured authentication provider. Frontend requests use a session token where required. The backend exposes `/api/me` and has authentication code in `backend/app/core/auth.py`.

Rules:
- Never trust a user ID supplied only by the browser for ownership.
- Derive the acting user from a verified token on the backend.
- Check ownership for every read or mutation of user-owned resources.
- Do not expose secret keys in frontend variables. Only intentionally public values may use the `NEXT_PUBLIC_` prefix.
- Treat frontend hiding/disabling as a UX feature, not a security boundary.
- Verify auth behavior with tests, including attempts to access another user's record.

## 5. Data model

Implemented model modules include:
- `job.py`, `application.py`, and `application_status_history.py`
- `candidate_profile.py` and `resume.py`
- `candidate_answer.py` and `cover_letter_draft.py`
- `application_execution.py`, `application_batch.py`, and `application_campaign.py`
- `automation_run.py`, `automation_task.py`, and `automation_screening_result.py`
- `himalayas_ingestion_state.py` and `job_matching_corpus_state.py`

These modules live under `backend/app/models/`. Alembic migration history is under `backend/migrations/versions/`; inspect the models and migrations for canonical field definitions and relationships.

The application workflow includes user-owned application records, notes, and status history. Candidate profiles and private resume documents are implemented, as are execution snapshots, campaigns, batches, and screening records. API response schemas intentionally limit sensitive fields in list responses.

## 6. API communication

- Use JSON for structured requests and responses.
- Use bearer authentication for protected endpoints.
- Handle non-2xx responses without assuming a successful mutation.
- Return clear, stable error messages and appropriate HTTP status codes.
- Avoid duplicate fetches and prevent stale requests from overwriting newer state.
- Document canonical request/response contracts in `API.md` and the source schemas.

## 7. Database and migrations

Alembic migration files exist under `backend/migrations/versions/`.

Rules:
- Schema changes require a migration.
- Do not manually alter a production schema without a migration plan.
- Review generated migrations before applying them.
- Test migrations against a disposable/test database.
- Document backup and restore procedures before production use.

## 8. Implemented service boundaries and future work

The codebase already separates several responsibilities:
- Job ingestion and source-specific state.
- Candidate profile and private resume storage.
- Resume parsing, matching, and match explanations.
- Cover-letter generation and reusable candidate answers.
- Application tracking, campaigns, batches, and execution lifecycle.
- Browser-assisted preparation through a separate extension client.

Continue to keep these boundaries explicit. Add further abstractions when a
concrete feature requires them; do not assume a proposed service exists without
checking the implementation.

## 9. Browser-assisted ATS extension (implemented: Greenhouse)

The Chrome Manifest V3 extension is a separate backend client. Its current
files are located directly under `extension/`:
- `manifest.json`: extension configuration and scoped permissions.
- `background.js`: service-worker coordination and backend handoff.
- `content.js`: supported Greenhouse page detection and form interaction.
- `popup.html`, `popup.js`, and `popup.css`: extension popup interface.
- `tests/`: extension behavior tests.

Content scripts are scoped to the supported Greenhouse board hosts. Lever and
Ashby integrations remain future work pending Greenhouse validation.

### Secure handoff

1. The candidate signs in to the dashboard using Clerk.
2. The dashboard requests a handoff for an approved execution.
3. The backend verifies authentication, execution ownership, and approval.
4. The backend issues a random, short-lived, single-use opaque credential.
5. Only the credential hash is stored by the backend.
6. The extension background service worker redeems the credential.
7. The backend atomically consumes it and returns the minimum required
   application snapshot.
8. Sensitive data remains in memory and is not persisted in extension storage.

The initial expiry target is five minutes. Issuing a replacement credential
invalidates any previous unredeemed credential for that execution.

### Security boundaries

- Never expose the Clerk secret key to the extension.
- Do not broaden Clerk authorized parties or backend CORS for arbitrary
  extension origins.
- Never send the handoff credential to content scripts.
- Enforce expiry, single-use redemption, execution scope, and replay protection.
- Never log credentials, resume contents, or full application snapshots.
- Restrict extension host permissions to supported sites and required
  dashboard/backend communication.
- Keep login, CAPTCHA, human verification, and final submission under
  candidate control.

### Execution lifecycle boundary

ATS detection, navigation, and form population do not start a submission.
The existing `start` operation is reserved for a genuine submission attempt.
Record completion only after a confirmed outcome. Flag uncertain outcomes for
human attention rather than blindly retrying.

## 10. Source of truth

When documentation and code disagree:
1. Inspect the code and tests.
2. Determine intended behavior from `PRD.md` and `DECISIONS.md`.
3. Fix the discrepancy deliberately.
4. Update documentation and tests in the same change.
