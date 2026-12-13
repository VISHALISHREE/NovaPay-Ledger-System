// Builds the two consolidated submission PDFs from the repository's own documentation.
//
//   PDF_TOOLS=<dir containing node_modules with markdown-it, puppeteer-core, mermaid, pdfjs-dist>
//   EDGE="C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe"   (any Chromium works)
//   node docs/submission/build-pdfs.mjs [AuthorName]
//
// Documentation tooling only: reads docs/*.md, README.md and the evidence map data below; writes the PDFs and
// docs/submission/evidence-map.md. It never touches application code, schemas, migrations or any database.
import fs from 'fs';
import path from 'path';
import { createRequire } from 'module';
import { execSync } from 'child_process';
import { fileURLToPath, pathToFileURL } from 'url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, '../..');
const TOOLS = process.env.PDF_TOOLS;
const EDGE = process.env.EDGE || 'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe';
if (!TOOLS) throw new Error('set PDF_TOOLS to a directory that contains node_modules');
const req = createRequire(path.join(TOOLS, 'package.json'));
const MarkdownIt = req('markdown-it');
const puppeteer = req('puppeteer-core');
const pdfjs = await import(pathToFileURL(path.join(TOOLS, 'node_modules/pdfjs-dist/legacy/build/pdf.mjs')).href);

const PROJECT = '493556C';
const AUTHOR = process.argv[2] || 'Vishalishree';
const BUILD_DATE = new Date().toISOString().slice(0, 10);
const BASE_COMMIT = execSync('git rev-parse --short HEAD', { cwd: ROOT }).toString().trim();
const MAIN_NAME = `${PROJECT}_${AUTHOR}_MainReport`;
const SUPP_NAME = `${PROJECT}_${AUTHOR}_SupportingEvidence`;

// --------------------------------------------------------------------------------------------------------------
// Sections. `file` is a repository-relative markdown path; `label` is the Day/topic heading shown in the PDF.
// `group` starts a new TOC group (and a new page); `wide` pages are landscape.
// --------------------------------------------------------------------------------------------------------------
const MAIN_SECTIONS = [
  { group: 'Day 1-15 overview', id: 'map', label: 'Days 1-15 - Deliverables and evidence map', generated: 'map', wide: true },
  { file: 'README.md', pageBreak: true, label: 'Days 1, 7, 15 - README: overview, architecture, concurrency model, API overview, setup' },
  { group: 'Compliance matrices (Parts A-F)', file: 'docs/compliance/final-matrix.md', label: 'Days 1-15 and Parts A-F - Final compliance matrix', wide: true },
  { file: 'docs/compliance/phase2-matrix.md', label: 'Parts C and D - Phase 2 matrix and verification run', wide: true },
  { group: 'Day 15 - Final documentation', file: 'docs/reviews/final-review.md', label: 'Day 15 - Final review and retrospective' },
  { file: 'docs/submission-notes.md', label: 'Day 15 - Submission notes: deliberate errors, deviations, not implemented' },
  { file: 'docs/compliance-tracker.md', label: 'Days 11-15 - Compliance tracker (scheduler, FX report, crash recovery, Parquet)' },
  { file: 'docs/coverage/README.md', label: 'Days 10, 15 - Test and coverage report (final clean-clone run of a26f29d: 983 passed, 95 %)' },
  { group: 'Phase reviews and release record', file: 'docs/reviews/phase1-checklist.md', label: 'Days 1-5 - Phase 1 self-assessment checklist' },
  { file: 'docs/reviews/phase2-review.md', label: 'Day 10 - Phase 2 review' },
  { file: 'docs/release/final-release-report.md', label: 'Day 15 - Final release verification report (historical, 2026-12-05)' },
];
const SUPP_SECTIONS = [
  { group: 'Architecture decision records', file: 'docs/architecture/ADR-001-technology-stack.md', label: 'Day 1 - ADR-001 Technology stack' },
  { file: 'docs/architecture/ADR-002-concurrency-strategy.md', label: 'Day 7 - ADR-002 Concurrency strategy and benchmarks' },
  { file: 'docs/architecture/ADR-003-data-retention-policy.md', label: 'Day 13 - ADR-003 Data retention policy' },
  { file: 'docs/architecture/ADR-004-migration-strategy.md', label: 'Day 14 - ADR-004 Migration strategy' },
  { file: 'docs/architecture/ADR-005-idempotency.md', label: 'Days 2-3 - ADR-005 Idempotency' },
  { file: 'docs/architecture/ADR-006-wallet-model-and-fee-recognition.md', label: 'Days 3, 8 - ADR-006 Wallet model and fee recognition' },
  { file: 'docs/architecture/ADR-007-unrealised-fx-account-4020.md', label: 'Day 6 - ADR-007 Unrealised FX account 4020' },
  { file: 'docs/architecture/ADR-008-transaction-lifecycle-and-entry-status.md', label: 'P1 stages - ADR-008 Lifecycle, entry status, scheduler, crash recovery' },
  { file: 'docs/architecture/ADR-009-live-ledger-partitioning.md', label: 'Day 13 - ADR-009 Partitioning the live ledger' },
  { file: 'docs/architecture/ADR-010-resilience-and-degradation.md', label: 'Day 7, 14 - ADR-010 Resilience and degradation' },
  { file: 'docs/architecture/overview.md', label: 'Day 15 - Architecture overview' },
  { file: 'docs/architecture/audit.md', label: 'Day 11 - Audit design' },
  { file: 'docs/architecture/anti-patterns.md', label: 'Day 15 - Common Mistakes Catalogue: how each anti-pattern is handled' },
  { group: 'Schema, migrations and archival', file: 'docs/schema/schema.md', label: 'Days 2-14 - Database schema (ER diagram of all 42 tables, migrations 001-036)', erSplit: true },
  { file: 'docs/migrations.md', label: 'Day 14 - Migration guide (37 migration files)' },
  { file: 'docs/archival.md', label: 'Day 13 - Archival, cold export (CSV and Parquet), restore' },
  { group: 'API, reporting and security', file: 'docs/api/endpoint-inventory.md', label: 'Days 5, 15 - API endpoint authorisation inventory' },
  { file: 'docs/api/openapi-notes.md', label: 'Day 5 - OpenAPI export notes' },
  { file: 'docs/api/audit-api.md', label: 'Day 11 - Audit API' },
  { file: 'docs/reporting.md', label: 'Day 12 - Reporting suite' },
  { file: 'docs/security.md', label: 'Day 15 - Security notes and known limits' },
  { group: 'Operations and performance', file: 'docs/performance.md', label: 'Days 7, 14 - Performance, stress and zero-downtime evidence' },
  { file: 'docs/crash-recovery-evidence.md', label: 'P1 Stage 7 - Crash-recovery evidence (real process kills)' },
  { file: 'docs/deployment.md', label: 'Day 15 - Deployment, scheduler and operations' },
  { file: 'docs/backup-recovery.md', label: 'Day 15 - Backup and recovery' },
  { group: 'Incident post-mortems', file: 'docs/incident-responses/incident-002-duplicate-processing.md', label: 'Day 2 - Incident 002: duplicate processing' },
  { file: 'docs/incident-responses/incident-004-trial-balance-discrepancy.md', label: 'Day 4 - Incident 004: trial balance discrepancy' },
  { file: 'docs/incident-responses/incident-006-stale-rate.md', label: 'Day 6 - Incident 006: stale exchange rate' },
  { file: 'docs/incident-responses/incident-008-refund-as-credit.md', label: 'Day 8 - Incident 008: refund booked as credit' },
  { file: 'docs/incident-responses/incident-010-concurrent-double-spend.md', label: 'Day 10 - Incident 010: concurrent double spend' },
  { file: 'docs/incident-responses/incident-012-missing-metadata.md', label: 'Day 12 - Incident 012: missing creator metadata' },
  { file: 'docs/incident-responses/incident-014-downtime-migration.md', label: 'Day 14 - Incident 014: downtime migration' },
  { file: 'docs/incident-responses/ledger-integrity-failure.md', label: 'Day 11 - Runbook: ledger integrity failure' },
  { file: 'docs/incident-responses/chain-gap-and-archive-failures.md', label: 'Day 13 - Runbook: chain gap and archive failures' },
  { group: 'Part C case studies', file: 'docs/case-studies/part-c-analysis.md', label: 'Part C - Case study analysis' },
  { group: 'Phase 1 records (Parts A and B)', file: 'docs/compliance/phase1-matrix.md', label: 'Parts A and B - Phase 1 compliance matrix', wide: true },
  { file: 'docs/part-b-scenarios.md', label: 'Part B - Scenarios 1-4 (settlement, remittance, loan, closure)' },
  { file: 'docs/compliance/regulatory-mapping.md', label: 'Part B - Regulatory mapping' },
];

// --------------------------------------------------------------------------------------------------------------
// Evidence map data. "pdf" = documents that are INCLUDED in the PDFs (looked up in the section lists above);
// "ref" = repository files that are only REFERENCED (code, tests, migrations, scripts, seeds, configuration,
// machine-readable reports). Every path is checked for existence at build time; a missing path aborts the build.
// --------------------------------------------------------------------------------------------------------------
const T = (f) => ['integration', 'unit', 'load'].map((d) => `tests/${d}/${f}`).find((p) => fs.existsSync(p)) || `tests/${f}`;
const S = (f) => `src/services/${f}`;
const X = (f) => `src/services/transactions/${f}`;
const EVIDENCE = [
  { day: '1', topic: 'Repository setup, Docker, Chart of Accounts',
    spec: 'Repo with README, Dockerfile, docker-compose.yml, .env.example; accounts migration; CoA seed; compose up migrates and seeds; ADR-001.',
    pdf: ['README.md', 'docs/architecture/ADR-001-technology-stack.md', 'docs/deployment.md'],
    ref: ['Dockerfile', 'docker-compose.yml', '.env.example', 'migrations/001_create_accounts.sql', 'migrations/007_add_chart_of_accounts_gaps.sql', 'seeds/financial_accounts.sql', 'seeds/reference_data.sql'],
    status: 'Done',
    note: 'Files are named differently from the spec (001_create_accounts.sql, seeds/financial_accounts.sql); layout deviation D5. A clean-clone `docker compose up` was performed on 2026-12-11/12 in an isolated Compose project (27 migrations applied, API healthy; see the Clean-clone verification section of the coverage report).' },
  { day: '2', topic: 'Ledger entry schema and hash chain',
    spec: 'ledger_entries with constraints; immutability triggers; SHA-256 chain function and tests; idempotency enforcement; incident 002.',
    pdf: ['docs/incident-responses/incident-002-duplicate-processing.md', 'docs/architecture/ADR-005-idempotency.md', 'docs/schema/schema.md'],
    ref: ['migrations/002_create_ledger_entries.sql', 'migrations/003_create_immutability_triggers.sql', 'migrations/004_add_hash_chain_order.sql', 'migrations/005_add_ledger_idempotency_key.sql', 'src/utils/hash_chain.py', T('test_hash_chain.py'), T('test_ledger_immutability_p1.py'), T('test_idempotency_p1.py')],
    status: 'Done', note: 'hash_chain.py is the equivalent of the spec\'s src/utils/hash.js. UPDATE/DELETE rejection on the hot table has a dedicated test (added in a later stage).' },
  { day: '3', topic: 'Journal entry processing engine, first handlers',
    spec: 'Journal service with balance validation and atomic persist; deposit, withdrawal, P2P and fee-deduction handlers; tests for rejecting unbalanced entries.',
    pdf: ['docs/architecture/ADR-006-wallet-model-and-fee-recognition.md', 'README.md'],
    ref: [S('ledger_service.py'), X('deposit.py'), X('withdrawal.py'), X('p2p.py'), X('campaigns.py'), T('test_post_transaction.py'), T('test_ledger_service.py'), T('test_transaction_types.py'), T('test_api_transactions.py')],
    status: 'Done', note: 'The monthly fee handler (MONTHLY_MAINTENANCE_FEE) is in campaigns.py. There is no separate validators/ folder; validation sits in request models and handlers.' },
  { day: '4', topic: 'Trial balance and balance derivation',
    spec: 'Trial balance service with correct sign handling; balance_snapshots migration; balance derivation; 100+ random transaction test; incident 004.',
    pdf: ['docs/incident-responses/incident-004-trial-balance-discrepancy.md', 'docs/reporting.md'],
    ref: [S('trial_balance_service.py'), S('balance_service.py'), 'migrations/009_create_balance_snapshots.sql', 'src/routes/reports.py', T('test_trial_balance.py')],
    status: 'Done', note: 'The random-transaction test uses 150 transactions. The snapshot migration is 009, not the spec\'s 004.' },
  { day: '5', topic: 'Transaction types 5-8, OpenAPI, audit logging',
    spec: 'Merchant QR/online, bill payment, interest accrual; OpenAPI 3.0; request logging middleware; Phase 1 checklist.',
    pdf: ['docs/api/openapi-notes.md', 'docs/api/endpoint-inventory.md', 'docs/reviews/phase1-checklist.md'],
    ref: [X('merchant.py'), X('bill.py'), X('interest.py'), 'src/middleware/audit_log.py', 'docs/api/openapi.yaml', T('test_transaction_types.py'), T('test_audit_stage6.py')],
    status: 'Done', note: 'openapi.yaml (OpenAPI 3.0.3) is referenced, not embedded in the PDFs. It is a mechanical conversion of the generated 3.1 document; Swagger UI rendering was not checked (D7).' },
  { day: '6', topic: 'Multi-currency and exchange rates',
    spec: 'exchange_rate_snapshots; rate service with validity window; FX conversion type 15; sample rates; incident 006.',
    pdf: ['docs/incident-responses/incident-006-stale-rate.md', 'docs/architecture/ADR-007-unrealised-fx-account-4020.md'],
    ref: ['migrations/011_create_fx_tables.sql', 'seeds/exchange_rates.sql', S('fx_service.py'), X('fx.py'), T('test_fx.py')],
    status: 'Done', note: 'Migration is 011 (spec: 005). Sample rates are labelled SAMPLE_SEED.' },
  { day: '7', topic: 'Concurrency control and double-spend prevention',
    spec: 'Two locking strategies; 50-withdrawal and 20-P2P load tests; ADR-002; README "Concurrency model".',
    pdf: ['docs/architecture/ADR-002-concurrency-strategy.md', 'README.md', 'docs/performance.md', 'docs/incident-responses/incident-010-concurrent-double-spend.md'],
    ref: [S('account_service.py'), S('ledger_service.py'), T('test_stress_stage8.py'), T('test_api_transactions.py'), 'docs/benchmarks/stress_report_stage8.jsonl'],
    status: 'Done', note: 'Tests: test_50_concurrent_withdrawals_exactly_20_succeed and test_20_concurrent_p2p_to_one_receiver_and_ring_without_deadlock (both in test_stress_stage8.py). The spec\'s concurrencyControl.js and tests/load/*.test.js do not exist under those names. The "Speed Demon" latency target is not met.' },
  { day: '8', topic: 'Reversals and refund engine',
    spec: 'Reversal service (type 16); partial refund with three fee policies; refund cap; double-refund race test; incident 008.',
    pdf: ['docs/incident-responses/incident-008-refund-as-credit.md'],
    ref: [S('reversal_service.py'), S('refund_service.py'), X('refunds.py'), T('test_reversal_service.py'), T('test_refunds.py'), T('test_refund_race_scratch_p1.py')],
    status: 'Done', note: 'Phase 1 added the `reversals` table (migration 029) and the Reversal Summary report (`GET /reports/reversal-summary`); refunded totals can also be derived from the immutable ledger.' },
  { day: '9', topic: 'Remaining transaction types (9-14, 18-20)',
    spec: 'All remaining handlers with validators and tests; 500-transaction random test across all 20 types.',
    pdf: [],
    ref: [X('interest.py'), X('campaigns.py'), X('loans.py'), X('chargeback.py'), X('closure.py'), T('test_type_matrix_p1.py'), T('test_random_all_types_p1.py'), T('test_transaction_types.py')],
    status: 'Done', note: 'No document in the PDFs is dedicated to this day; the evidence is code and tests. test_type_matrix_p1.py gives every one of the 20 types a happy-path, a validation and an edge-case test. Rejection logic lives in the handlers, not a validators/ folder.' },
  { day: '10', topic: 'Mid-project review and comprehensive testing',
    spec: 'Full suite and coverage report (>80%); Phase 2 review; incident 010; stress run.',
    pdf: ['docs/reviews/phase2-review.md', 'docs/coverage/README.md', 'docs/incident-responses/incident-010-concurrent-double-spend.md', 'docs/release/final-release-report.md'],
    ref: ['docs/coverage/coverage.json', 'docs/coverage/html/index.html', T('test_stress_stage8.py')],
    status: 'Done', note: 'Stage 8 measurement 2026-12-11 (`c9f9888`): 780 passed, 8 skipped, 0 failed, 97% line coverage of app/. Phase 1 run 2026-12-12 (uncommitted working tree on top of `be35092`, isolated database): 886 passed, 0 failed, 8 skipped, 95% line coverage, hash chain VERIFIED over 22,227 entries (`docs/compliance/phase1-matrix.md`). The phase 2 review and the release report quote older figures and are marked historical.' },
  { day: '11', topic: 'Audit trail verification and hash-chain integrity',
    spec: 'Chain verification service and endpoint; anomaly detection; tamper-detection test; verification CLI.',
    pdf: ['docs/architecture/audit.md', 'docs/api/audit-api.md', 'docs/incident-responses/ledger-integrity-failure.md'],
    ref: [S('audit_service.py'), S('anomaly_service.py'), 'src/routes/audit.py', 'scripts/verify_hashes.py', T('test_audit_service.py'), T('test_audit_stage6.py')],
    status: 'Done (partial heuristics)', note: 'Tamper detection reports the exact break position. Anomaly detection runs the original checks plus, since Phase 1, the large-round-amount, after-hours and unusual-account heuristics (review prompts, opt-in).' },
  { day: '12', topic: 'Reporting suite',
    spec: 'Statements with running balance, pagination and CSV; income statement; balance sheet; currency exposure; creator-metadata NOT NULL; incident 012.',
    pdf: ['docs/reporting.md', 'docs/incident-responses/incident-012-missing-metadata.md'],
    ref: [S('report_service.py'), 'src/routes/reports.py', 'src/routes/accounts.py', T('test_reports_stage7.py'), T('test_statement_paging_stage8.py'), T('test_created_by_p1.py'), 'migrations/002_create_ledger_entries.sql'],
    status: 'Done', note: 'Phase 1 added the Reversal Summary report and the external reconciliation report (the external statement is supplied by the caller; no live bank feed).' },
  { day: '13', topic: 'Partitioning, retention and archival',
    spec: 'Native range partitioning of ledger_entries; partition management and archive scripts; retention ADR; Parquet cold tier.',
    pdf: ['docs/architecture/ADR-003-data-retention-policy.md', 'docs/archival.md', 'docs/incident-responses/chain-gap-and-archive-failures.md'],
    ref: ['migrations/013_create_ledger_archive.sql', 'migrations/014_add_archive_partitions_2025_2027.sql', S('archive_service.py'), 'scripts/manage_partitions.py', 'scripts/archive_partition.py', T('test_archival_stage8.py'), T('test_archival_parquet_p1.py')],
    status: 'Done in isolation (migration 030); not applied to the live database', note: 'Migration 030 (ADR-009) converts ledger_entries to native monthly range partitioning; it was tested in isolation (populated rehearsal and rollback) and has NOT been applied to the main novapay database (still at migration 020). A verified, monthly-partitioned archive copy also exists. Cold export is gzip CSV (default) or optional Parquet on local disk; there is no S3 / Athena object store.' },
  { day: '14', topic: 'Migration strategy and zero-downtime proof',
    spec: '5+ versioned migrations; online column and index change under continuous load; incident 014; ADR-004; rollback notes.',
    pdf: ['docs/architecture/ADR-004-migration-strategy.md', 'docs/migrations.md', 'docs/incident-responses/incident-014-downtime-migration.md', 'docs/performance.md'],
    ref: ['migrations/015_add_journal_request_id.sql', 'migrations/020_index_account_statement_order.sql', 'scripts/migrate.py', 'scripts/load_during_event.py', 'docs/benchmarks/zero_downtime_demo.json', T('test_migrations_stage8.py')],
    status: 'Done with limits', note: 'All 35 migration files (001–034 plus 001a) apply cleanly in sequence on an isolated database (the earlier clean-clone run applied the 27 files that existed then). The load-during-migration run covered the index migration (020) only; adding a column (015) under load was not demonstrated. The load generator is a stdlib script, not tests/load/migration-during-load.test.js.' },
  { day: '15', topic: 'Final integration, documentation, transfer',
    spec: 'README with setup, API overview and architecture; final review; submission notes; suite with >80% coverage; clean-clone Docker run; repository transfer.',
    pdf: ['README.md', 'docs/reviews/final-review.md', 'docs/submission-notes.md', 'docs/coverage/README.md', 'docs/compliance-tracker.md', 'docs/security.md', 'docs/backup-recovery.md', 'docs/deployment.md'],
    ref: ['docker-compose.yml', '.env.example', 'docs/coverage/coverage.json', 'docs/coverage/html/index.html'],
    status: 'Done except author actions', note: 'Clean-clone run: done 2026-12-11/12 at `be35092` (780 passed, 0 failed, 8 skipped; chain VERIFIED over 21,440 entries; see the coverage report); it pre-dates Phase 1 and should be repeated after the checkpoint commit. Not yet done: the author\'s personal AI-acknowledgement declaration and the repository transfer.' },
  { day: 'P1/P2', topic: 'Post-audit remediation stages (beyond the daily list)',
    spec: 'Scheduler and jobs, FX exposure report, crash recovery, request-hash persistence, Parquet cold export.',
    pdf: ['docs/architecture/ADR-008-transaction-lifecycle-and-entry-status.md', 'docs/crash-recovery-evidence.md', 'docs/compliance-tracker.md', 'docs/deployment.md'],
    ref: [S('scheduler_service.py'), S('scheduled_jobs.py'), S('fx_revaluation_report.py'), S('transaction_executor.py'), 'scripts/scheduler.py', 'migrations/021_ledger_entries_with_status_view.sql', 'migrations/026_journal_request_hash.sql', T('test_crash_recovery_p1.py'), T('test_request_hash_recovery_p1.py'), T('test_scheduled_jobs_p1.py'), T('test_fx_report_job_p1.py')],
    status: 'Done as documented', note: 'Migrations 021-034 are applied to isolated/test databases only. The scheduler jobs are opt-in; the nightly FX revaluation posting job exists (Phase 1) but is opt-in.' },
  { day: 'Phase 1', topic: 'Parts A and B completion (2026-12-12)',
    spec: 'Specification Parts A and B mandatory items: resilience, reports, UUID v7, partitioning, remittance, settlement, closure, CI.',
    pdf: ['docs/compliance/phase1-matrix.md', 'docs/part-b-scenarios.md', 'docs/architecture/ADR-009-live-ledger-partitioning.md', 'docs/architecture/ADR-010-resilience-and-degradation.md', 'docs/compliance/regulatory-mapping.md'],
    ref: ['migrations/027_uuid_v7_defaults.sql', 'migrations/030_partition_ledger_entries.sql', 'migrations/034_contra_account_types.sql', 'src/middleware/rate_limit.py', 'src/integrations.py', 'src/services/retry_queue.py', 'src/services/reversal_report.py', 'src/services/external_reconciliation.py', 'tests/integration/test_resilience_phase1.py', 'tests/integration/test_partitioning_phase1.py', 'tests/integration/test_partb_scenarios_phase1.py', 'scripts/load_100_users.py', '.github/workflows/ci.yml'],
    status: 'Partly done: see matrix', note: '886 passed, 0 failed, 8 skipped; 95% coverage; hash chain VERIFIED over 22,227 entries; OpenAPI 3.0.3 with 58 paths. NOT met: the Speed Demon target (p99 7,108 ms at 100 users). The CI workflow is written but has never been executed. The payment gateway, bank-transfer API and FX provider are simulated. S3 / Athena is unavailable. Migrations 021-034 are not applied to the main novapay database. These PDFs have not been regenerated for Phase 1.' },
];

// Phase 3 overrides: the rows above were written in earlier phases; these replace the status/notes (and add pdf/ref lists) that changed.
const setRow = (day, patch) => Object.assign(EVIDENCE.find((r) => r.day === day), patch);
const PH3 = 'Final clean-clone run (2026-12-13, commit a26f29d): 983 passed, 0 failed, 8 skipped (991 tests), 95% line coverage of src/ (6,246 statements, 299 missed), 37 migrations, 1,000-transaction test passed (50 per type, 20 types), hash chain 8,250 entries verified and trial balance BALANCED on the scratch stress database; host pip install failed on a certificate error (PARTIAL)';
setRow('1', { note: 'Files are named differently from the spec (001_create_accounts.sql, seeds/financial_accounts.sql); layout deviation D5. Phase 3: `docker compose up --build` from a clean copy of the working tree migrated all 37 files, seeded and started healthy (health reports schema_migrations_applied 37); the earlier 2026-12-11/12 clean-clone run (27 migrations) is kept as history.' });
setRow('5', { note: 'openapi.yaml (OpenAPI 3.0.3, 69 paths) is referenced, not embedded in the PDFs. It validates with swagger-parser (0 errors) and, checked in Phase 3, renders in Swagger UI (swagger-ui-dist in headless Edge: 72 operations, 13 tags, 0 errors; docs/api/swagger-ui-render.png). Mechanical conversion of the generated 3.1 document plus hand-written transaction schemas (D7).' });
setRow('7', { ref: [...EVIDENCE.find((r) => r.day === '7').ref, 'tests/load/concurrent-withdrawal.js', 'tests/load/concurrent-p2p.js', 'tests/load/common.js', 'scripts/load_seed.py', 'docs/benchmarks/k6_phase3.json'],
  note: 'Pytest: test_50_concurrent_withdrawals_exactly_20_succeed and test_20_concurrent_p2p_to_one_receiver_and_ring_without_deadlock (test_stress_stage8.py). Phase 3 added the k6 scripts the specification names (tests/load/): 50 concurrent withdrawals gave 20 x 201, 30 x INSUFFICIENT_BALANCE, 0 other and a final balance of exactly 0; 20 concurrent P2P transfers gave 20 x 201 with both balances restored. Isolated database only.' });
setRow('10', { note: PH3 + ' (docs/coverage/README.md; the HTML and JSON exports are from the Phase 3 run and were not regenerated). The phase 2 review and the release report quote older figures and are marked historical.' });
setRow('13', { note: 'Migration 030 (ADR-009) converts ledger_entries to native monthly range partitioning, tested on a populated database with rollback; it is NOT applied to the main novapay database (still at 020). Detach is implemented and tested for COLD (7 years or older), exported months only (data kept as a table); hot and warm months are deliberately refused because detaching them would break derived balances and chain verification. Export and detach are two commands (export-cold, then manage_partitions detach). Cold export is gzip CSV or optional Parquet on local disk; there is no S3 / Athena object store.' });
setRow('14', { status: 'Done', ref: [...EVIDENCE.find((r) => r.day === '14').ref, 'migrations/035_balance_confirmations.sql', 'migrations/036_journal_source_channel.sql', 'tests/load/migration-during-load.js', 'scripts/load/run-migration-under-k6.sh', 'docs/benchmarks/zero_downtime_add_column_phase2.json', 'docs/benchmarks/k6_phase3.json'],
  note: 'All 37 migration files (001-036 plus 001a) apply cleanly in sequence on an isolated database (clean-copy run) and 035/036 were applied to a populated disposable database with the ledger hash digest unchanged, rollback and re-apply verified. Day 14 acceptance is demonstrated: migration 036 (nullable ADD COLUMN on journal_transactions) was applied under continuous load with 0 failed requests of 1,755 (Python load script) and 0 failed of 1,100 (k6 migration-during-load.js). Limits: one run each on a small database; the index migration 020 run is also kept.' });
setRow('15', { status: 'Done except author and owner actions', note: PH3 + '. A fresh git clone of a26f29d was built, migrated and tested in an isolated Compose project. Not done: the author\'s personal AI-acknowledgement declaration, the repository remote/push/transfer (no remote exists), and a GitHub Actions run of the CI workflow. Documentation commits after a26f29d change only docs/.' });
setRow('P1/P2', { note: 'Migrations 021-036 are applied to isolated/test databases only; the main novapay database is still at 020. The scheduler service is opt-in and runs four read-only jobs by default; the nightly FX revaluation posting job exists but is only enabled by explicit configuration.' });
setRow('Phase 1', { note: 'Phase 1 run: 886 passed, 0 failed, 8 skipped; 95% coverage; hash chain VERIFIED over 22,227 entries; OpenAPI 58 paths (since extended). NOT met: the optional Speed Demon target (p99 7,108 ms at 100 users). The payment gateway, bank-transfer API and FX provider are simulated. S3 / Athena is unavailable. Migrations 021-036 are not applied to the main novapay database.' });
EVIDENCE.push(
  { day: 'Phase 2', topic: 'Parts C and D completion (2026-12-12)',
    spec: 'Case-study functionality (refund breaker, FX monitor, liquidity, export, UPI reconciliation, posting standards, signed confirmations) and Part D day-by-day verification.',
    pdf: ['docs/compliance/phase2-matrix.md', 'docs/case-studies/part-c-analysis.md'],
    ref: ['migrations/035_balance_confirmations.sql', 'migrations/036_journal_source_channel.sql', S('refund_breaker.py'), S('fx_monitor.py'), S('liquidity_service.py'), S('liquidity_stress.py'), S('ledger_export.py'), S('upi_reconciliation.py'), S('posting_standards.py'), S('balance_confirmations.py'), 'scripts/ledger_export.py', 'scripts/liquidity_stress.py', T('test_part_c_case_studies_phase2.py'), T('test_part_c_monitoring_phase2.py'), T('test_part_c_export_phase2.py'), T('test_part_c_upi_reconciliation_phase2.py'), T('test_part_c_posting_standards_phase2.py'), T('test_part_c_confirmations_phase2.py')],
    status: 'Done with limits', note: 'Not built (proposals): the 10,000 withdrawals per minute throughput target (not mandatory: the PDF asks to describe the mechanisms), automatic rounding-residue posting, asymmetric signatures and external anchoring. Confirmations and exports are signed with HMAC (shared secret).' },
  { day: 'Phase 3', topic: 'Parts E and F and final verification (2026-12-12)',
    spec: 'Tools and quality (Docker, pinned runtimes, k6 load tests, linting, pre-commit, CI, coverage exports, schema diagram) and the submission package.',
    pdf: ['docs/compliance/final-matrix.md', 'docs/coverage/README.md', 'docs/performance.md'],
    ref: ['Dockerfile', 'docker-compose.yml', 'ruff.toml', '.pre-commit-config.yaml', '.github/workflows/ci.yml', 'docs/schema/schema.png', 'docs/schema/schema.mmd', 'scripts/dev/gen_schema_diagram.py', 'scripts/dev/run_unit_tests.py', 'docs/coverage/coverage.json', 'docs/coverage/html/index.html', 'docs/benchmarks/k6_phase3.json'],
    status: 'Done except external actions', note: 'Not done: GitHub Actions execution, branch protection, repository transfer (no remote; owner authorisation), Conventional Commits for the 16 older commits (history preserved), Black-style formatting.' },
);

// --------------------------------------------------------------------------------------------------------------
// helpers
// --------------------------------------------------------------------------------------------------------------
const esc = (s) => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
const slug = (s) => s.toLowerCase().replace(/<[^>]+>/g, '').replace(/[`*_~]/g, '').replace(/[^\p{L}\p{N}\s-]/gu, '').trim().replace(/\s+/g, '-');
const read = (rel) => fs.readFileSync(path.join(ROOT, rel), 'utf8');
const wbrPath = (s) => esc(s).replace(/\//g, '/<wbr>').replace(/_/g, '_<wbr>');

const allIncluded = new Map(); // repo path -> [{pdf:'main'|'supp', id, label}]
const allSections = [];
for (const [which, list] of [['main', MAIN_SECTIONS], ['supp', SUPP_SECTIONS]]) {
  list.forEach((sec, i) => {
    sec.which = which; sec.id = sec.id || `${which}-s${String(i + 1).padStart(2, '0')}`;
    allSections.push(sec);
    if (sec.file) {
      if (!allIncluded.has(sec.file)) allIncluded.set(sec.file, []);
      allIncluded.get(sec.file).push(sec);
    }
  });
}
// sanity: every path in the map exists, every "pdf" path really is included somewhere, "ref" paths are NOT included
const problems = [];
for (const row of EVIDENCE) {
  for (const p of row.pdf) {
    if (!fs.existsSync(path.join(ROOT, p))) problems.push(`missing: ${p}`);
    if (!allIncluded.has(p)) problems.push(`claimed as included but not in either PDF: ${p} (Day ${row.day})`);
  }
  for (const p of row.ref) {
    if (!fs.existsSync(path.join(ROOT, p))) problems.push(`missing: ${p}`);
    if (allIncluded.has(p)) problems.push(`listed as reference-only but included in a PDF: ${p} (Day ${row.day})`);
  }
}
if (problems.length) { console.error(problems.join('\n')); process.exit(1); }

// --------------------------------------------------------------------------------------------------------------
// markdown -> html
// --------------------------------------------------------------------------------------------------------------
let mermaidPage;
async function initMermaid(browser) {
  mermaidPage = await browser.newPage();
  await mermaidPage.setContent('<html><body></body></html>');
  await mermaidPage.addScriptTag({ path: path.join(TOOLS, 'node_modules/mermaid/dist/mermaid.min.js') });
  await mermaidPage.evaluate(() => {
    mermaid.initialize({
      startOnLoad: false, securityLevel: 'loose', theme: 'neutral', fontFamily: 'Arial, sans-serif',
      flowchart: { htmlLabels: false, curve: 'basis' }, er: { useMaxWidth: false, fontSize: 14 },
    });
  });
}
let mermaidCount = 0;
async function renderMermaid(code) {
  const id = `mm${++mermaidCount}`;
  return mermaidPage.evaluate(async (c, i) => (await mermaid.render(i, c)).svg, code, id);
}

// Split the single large erDiagram into a few legible parts (same source text; nothing is added or removed).
function splitEr(code) {
  const lines = code.split('\n');
  const blocks = {}; const rels = [];
  for (let i = 0; i < lines.length; i++) {
    const m = lines[i].match(/^\s+(\w+) \{\s*$/);
    if (m) { const name = m[1]; const body = [lines[i]]; while (!/^\s+\}\s*$/.test(lines[++i])) body.push(lines[i]); body.push(lines[i]); blocks[name] = body.join('\n'); }
    else if (/\|\|--|}o--|o\{/.test(lines[i])) rels.push(lines[i]);
  }
  const groups = [
    ['ledger_entries (hot ledger)', ['ledger_entries']],
    ['journal_transactions', ['journal_transactions']],
    ['Chart of accounts and financial accounts', ['account_catalog', 'financial_accounts']],
    ['Chain state, gap acknowledgements and reward points', ['ledger_chain_state', 'chain_gap_acknowledgements', 'reward_points_ledger']],
    ['idempotency_keys', ['idempotency_keys']],
    ['exchange_rate_snapshots', ['exchange_rate_snapshots']],
    ['fx_conversions', ['fx_conversions']],
    ['Balance snapshots', ['balance_snapshots', 'balance_snapshot_sets', 'balance_snapshot_lines']],
    ['Archive tier: ledger_entries_archive', ['ledger_entries_archive']],
    ['Archive tier: manifests and cold exports', ['archive_manifests', 'archive_cold_exports']],
    ['Scheduled jobs: job_runs', ['job_runs']],
    ['Scheduled jobs: job_run_events', ['job_run_events']],
    ['System checks, migrations and billers', ['system_checks', 'schema_migrations', 'billers']],
    ['Reference data: campaigns and merchants', ['campaigns', 'merchants']],
    ['Transaction lifecycle and reversals (migration 029)', ['transaction_lifecycle_events', 'reversals']],
    ['Customers, remittance, closure and pending refunds (migrations 031-033)', ['customer_profiles', 'lrs_transfers', 'remittance_receipts', 'account_closures', 'pending_refunds']],
    ['Merchant settlement (migration 033)', ['settlement_runs', 'settlement_lines', 'settlement_items']],
    ['Operations and resilience (migrations 027-028)', ['ops_alerts', 'payment_retry_queue', 'dead_letter_queue', 'quarantined_entries', 'system_settings']],
    ['Live-ledger partitioning support (migration 030)', ['ledger_chain_guard', 'ledger_entries_pre_partition']],
    ['Third-party balance confirmations (migration 035)', ['balance_confirmations', 'confirmation_reviews']],
  ];
  const known = new Set(groups.flatMap((g) => g[1]));
  const unknown = Object.keys(blocks).filter((n) => !known.has(n));
  if (unknown.length) throw new Error('ER entities not assigned to a part: ' + unknown.join(', '));
  const outParts = groups.map(([title, names]) => {
    const set = new Set(names);
    const r = rels.filter((l) => names.some((n) => l.includes(` ${n} `) || l.trim().startsWith(n + ' ')));
    return { title, code: 'erDiagram\n' + names.filter((n) => blocks[n]).map((n) => blocks[n]).join('\n') + '\n' + r.join('\n') + '\n', count: names.length };
  });
  for (const l of rels) if (!outParts.some((p) => p.code.includes(l))) throw new Error('ER relationship missing from every part: ' + l.trim());
  for (const n of Object.keys(blocks)) if (outParts.filter((p) => p.code.includes(blocks[n])).length !== 1) throw new Error('ER entity not in exactly one part: ' + n);
  console.log('ER check: all ' + Object.keys(blocks).length + ' entities (exactly once, with all columns) and all ' + rels.length + ' relationships present across ' + outParts.length + ' parts');
  return outParts;
}

function makeMd(prefix, ctx) {
  const md = new MarkdownIt({ html: false, linkify: false, typographer: false });
  const defaultFence = md.renderer.rules.fence;
  md.renderer.rules.fence = (tokens, idx) => {
    const t = tokens[idx]; const lang = (t.info || '').trim().split(/\s+/)[0]; const code = t.content.replace(/\n$/, '');
    if (lang === 'mermaid') { ctx.mermaid.push(code); return `<!--MERMAID:${ctx.mermaid.length - 1}-->`; }
    const lines = code.split('\n'); const maxLen = Math.max(...lines.map((l) => l.length));
    const pt = Math.max(5.2, Math.min(8, 500 / (maxLen * 0.602)));
    const cls = lines.length <= 28 ? 'code keep' : 'code';
    return `<pre class="${cls}" style="font-size:${pt.toFixed(2)}pt"><code>${esc(code)}</code></pre>\n`;
  };
  md.renderer.rules.code_inline = (tokens, idx) => `<code>${esc(tokens[idx].content)}</code>`;
  md.renderer.rules.table_open = () => '<div class="tw"><table>\n';
  md.renderer.rules.table_close = () => '</table></div>\n';
  md.renderer.rules.heading_open = (tokens, idx) => {
    const t = tokens[idx]; const text = tokens[idx + 1].children.map((c) => c.content).join('');
    let s = slug(text); const base = `${prefix}-${s}`; let id = base; let n = 2;
    while (ctx.ids.has(id)) id = `${base}-${n++}`;
    ctx.ids.add(id); ctx.slugs[s] = ctx.slugs[s] || id;
    const lvl = Math.min(6, Number(t.tag.slice(1)) + ctx.demote);
    return `<h${lvl} id="${id}">`;
  };
  md.renderer.rules.heading_close = (tokens, idx) => `</h${Math.min(6, Number(tokens[idx].tag.slice(1)) + ctx.demote)}>\n`;
  md.renderer.rules.link_open = (tokens, idx) => {
    const href = tokens[idx].attrGet('href') || '';
    if (/^https?:/.test(href)) return `<a href="${esc(href)}">`;
    if (href.startsWith('#')) { tokens[idx].attrSet('data-anchor', href.slice(1)); return `<a data-anchor="${esc(href.slice(1))}">`; }
    return '<span class="lnk">';
  };
  md.renderer.rules.link_close = (tokens, idx) => {
    // find matching open
    let i = idx; while (i >= 0 && tokens[i].type !== 'link_open') i--;
    const href = (tokens[i].attrGet('href') || '');
    return (/^https?:/.test(href) || href.startsWith('#')) ? '</a>' : '</span>';
  };
  return md;
}

async function docToHtml(sec) {
  let text = read(sec.file);
  const ctx = { mermaid: [], ids: new Set(), slugs: {}, demote: 0 };
  // The section label replaces the document's own first H1; the original title is shown as a subtitle.
  let title = '';
  text = text.replace(/^# (.+)\r?\n/, (m, t) => { title = t.trim(); return ''; });
  const md = makeMd(sec.id, ctx);
  let html = md.render(text);
  // any further H1 inside the document becomes H2 (the label is the only H1)
  html = html.replace(/<h1 id=/g, '<h2 id=').replace(/<\/h1>/g, '</h2>');
  // heading levels: markdown "##" is rendered as h2 already (demote 0); fix any h1 produced above
  // internal anchors -> prefixed ids; unresolved anchors become plain text
  html = html.replace(/<a data-anchor="([^"]*)">([\s\S]*?)<\/a>/g, (m, a, inner) => (ctx.slugs[a] ? `<a href="#${ctx.slugs[a]}">${inner}</a>` : inner));
  // mermaid
  for (let i = 0; i < ctx.mermaid.length; i++) {
    const code = ctx.mermaid[i]; let out = '';
    if (sec.erSplit && code.trim().startsWith('erDiagram')) {
      const parts = splitEr(code);
      for (let k = 0; k < parts.length; k++) {
        const svg = await renderMermaid(parts[k].code);
        { const vb = (svg.match(/viewBox="([^"]+)"/) || [])[1]; if (vb) { const [, , W, H] = vb.split(/[ ,]+/).map(Number); const sc = Math.min(1039 / W, 590 / H, 1.6); console.log('ER part', k + 1, 'viewBox', Math.round(W), 'x', Math.round(H), '=> effective text ~', (14.5 * sc).toFixed(1), 'pt'); } }
        out += `<div class="wide"><h3 class="plain">Entity-relationship diagram, part ${k + 1} of ${parts.length}: ${esc(parts[k].title)}</h3><figure class="diagram er">${svg}</figure><p class="cap">Generated from the live schema (source: <code>docs/schema/schema.mmd</code>); the single diagram is split into ${parts.length} parts for legibility. Entities shown without columns are referenced from another part.</p></div>`;
      }
    } else {
      const tb = /^\s*flowchart LR/.test(code);
      const svg = await renderMermaid(tb ? code.replace(/^(\s*)flowchart LR/, '$1flowchart TB') : code);
      out = `<figure class="diagram flow">${svg}</figure>` + (tb ? '<p class="cap">Diagram drawn top-to-bottom in the PDF for legibility (the source uses left-to-right); nodes and edges are unchanged.</p>' : '');
    }
    html = html.replace(`<!--MERMAID:${i}-->`, out);
  }
  return { html, title };
}

// --------------------------------------------------------------------------------------------------------------
// evidence map (HTML for the PDF and Markdown for the repository)
// --------------------------------------------------------------------------------------------------------------
function pdfRefs(p, pages) {
  return allIncluded.get(p).map((sec) => {
    const pg = pages?.[sec.which]?.[sec.id];
    return { sec, pg };
  });
}
const SHORT = { main: 'Main', supp: 'Supporting' };
function mapHtml(pages) {
  const rows = EVIDENCE.map((r) => {
    const inPdf = r.pdf.length ? r.pdf.map((p) => {
      const refs = pdfRefs(p, pages);
      return `<div class="ev"><code>${wbrPath(p)}</code><br><span class="pg">${refs.map(({ sec, pg }) => (sec.which === 'main' ? `<a href="#${sec.id}">` : '<span>') + `${SHORT[sec.which]} PDF${pg ? ' p.' + pg : ''}` + (sec.which === 'main' ? '</a>' : '</span>')).join(', ')}</span></div>`;
    }).join('') : '<em>none - no document in the PDFs is dedicated to this day</em>';
    const byDir = new Map();
    for (const p of r.ref) { const d = path.posix.dirname(p); if (!byDir.has(d)) byDir.set(d, []); byDir.get(d).push(path.posix.basename(p)); }
    const ref = [...byDir].map(([d, files]) => d === '.' ? files.map((f) => `<div class="ev"><code>${esc(f)}</code></div>`).join('') : `<div class="ev"><code>${wbrPath(d)}/</code> ${files.map((f) => `<code>${wbrPath(f)}</code>`).join(', ')}</div>`).join('');
    return `<tr><td class="nw"><b>${esc(r.day)}</b></td><td>${esc(r.topic)}</td><td>${esc(r.spec)}</td><td>${inPdf}</td><td>${ref}</td><td><b>${esc(r.status)}</b><br>${esc(r.note).replace(/`([^`]+)`/g, '<code>$1</code>')}</td></tr>`;
  }).join('\n');
  return `<p>Each row maps a specification deliverable (Part E) to repository evidence. <b>Included in the PDFs</b> lists documents whose full text is in this submission (with the page where each starts). <b>Referenced only</b> lists code, tests, migrations, scripts, seeds, configuration and machine-readable reports that live in the repository but are <b>not</b> reproduced in the PDFs; they are named so a reviewer can open them. File names in the specification are JavaScript examples; this project is Python, so equivalents are named. Every path below was checked to exist when the PDFs were built.</p>
<div class="tw"><table class="map"><colgroup><col style="width:4.5%"><col style="width:10%"><col style="width:17%"><col style="width:20%"><col style="width:22%"><col style="width:26.5%"></colgroup>
<thead><tr><th>Day</th><th>Topic</th><th>Specification deliverable</th><th>Included in the PDFs</th><th>Referenced only (not in the PDFs)</th><th>Status and honest notes</th></tr></thead><tbody>${rows}</tbody></table></div>`;
}
function mapMarkdown() {
  const lines = [
    '# Days 1-15 evidence map', '',
    'Generated by `docs/submission/build-pdfs.mjs` (do not edit by hand). Each row maps a specification deliverable to repository evidence.',
    '**Included in the PDFs** = the full document text is in `493556C_*_MainReport.pdf` or `493556C_*_SupportingEvidence.pdf`.',
    '**Referenced only** = code, tests, migrations, scripts, seeds, configuration and machine-readable reports that exist in the repository but are not reproduced in the PDFs.', '',
    '| Day | Topic | Specification deliverable | Included in the PDFs | Referenced only | Status and notes |', '|---|---|---|---|---|---|',
  ];
  for (const r of EVIDENCE) {
    lines.push(`| ${r.day} | ${r.topic} | ${r.spec} | ${r.pdf.length ? r.pdf.map((p) => '`' + p + '`').join('<br>') : '_none_'} | ${r.ref.map((p) => '`' + p + '`').join('<br>')} | **${r.status}.** ${r.note} |`);
  }
  return lines.join('\n') + '\n';
}

// --------------------------------------------------------------------------------------------------------------
// page template
// --------------------------------------------------------------------------------------------------------------
const CSS = `
@page { size: A4; margin: 18mm 14mm 16mm 14mm; }
@page wide { size: A4 landscape; margin: 19mm 11mm 17mm 11mm; }
html { font-family: "Segoe UI", Arial, sans-serif; font-size: 9.5pt; line-height: 1.34; color: #111; }
body { margin: 0; }
h1, h2, h3, h4, h5, h6 { break-after: avoid; page-break-after: avoid; line-height: 1.2; }
h1 { font-size: 16.5pt; margin: 20pt 0 6pt; padding-bottom: 3pt; border-bottom: 2px solid #1d3557; color: #1d3557; }
h1.grp { page-break-before: always; break-before: page; margin-top: 0; }
.toc .g + a { break-before: avoid; }
h1.first { page-break-before: auto; break-before: auto; margin-top: 0; }
h2 { font-size: 12.8pt; margin: 12pt 0 4pt; color: #1d3557; }
h3 { font-size: 10.8pt; margin: 10pt 0 3pt; } h4, h5, h6 { font-size: 9.8pt; margin: 8pt 0 2pt; }
h3.plain { margin-top: 0; }
p { margin: 3.5pt 0 5pt; orphans: 3; widows: 3; }
p:has(+ .tw), p:has(+ pre), p:has(+ ul), p:has(+ ol), p:has(+ figure) { break-after: avoid; }
ul, ol { margin: 3pt 0 6pt; padding-left: 18pt; } li { margin: 1.5pt 0; orphans: 2; widows: 2; }
a { color: #0b4f9c; text-decoration: none; }
code { font-family: Consolas, "Courier New", monospace; font-size: 0.88em; background: #f1f3f5; padding: 0 2pt; overflow-wrap: break-word; }
pre.code { background: #f6f7f8; border: 1px solid #cfd4d9; padding: 5pt 6pt; margin: 5pt 0; white-space: pre; overflow: hidden; line-height: 1.25; }
pre.code code { background: none; padding: 0; font-size: inherit; overflow-wrap: normal; }
pre.keep { break-inside: avoid; }
blockquote { border-left: 3px solid #8a94a0; margin: 6pt 0; padding: 1pt 0 1pt 9pt; color: #2b3138; background: #f7f8f9; }
.tw { margin: 5pt 0 8pt; }
table { border-collapse: collapse; width: 100%; font-size: 8.3pt; line-height: 1.28; }
th, td { border: 1px solid #9aa3ad; padding: 2.5pt 4pt; vertical-align: top; text-align: left; overflow-wrap: anywhere; }
th { background: #e6ebf1; } thead { display: table-header-group; } tr { break-inside: avoid; }
td.nw, th.nw { white-space: nowrap; }
table.map { font-size: 7.2pt; table-layout: fixed; } table.map td { overflow-wrap: break-word; } table.map td code { font-size: 0.92em; background: none; padding: 0; }
.ev { margin: 0 0 3pt; } .pg { color: #444; font-size: 0.92em; }
figure.diagram { margin: 8pt 0; text-align: center; break-inside: avoid; }
figure.diagram svg { max-width: 100%; height: auto; }
figure.flow svg { max-height: 205mm; width: auto; }
.wide { page: wide; break-before: page; break-after: page; }
.wide figure.diagram svg { max-height: 156mm; max-width: 100%; width: auto; min-width: 60%; }
.wide .tw { margin-top: 2pt; }
.cap { font-size: 8pt; color: #444; margin-top: 2pt; }
.src, .src + p { break-after: avoid; }
.src { font-size: 8.2pt; color: #4a5560; margin: 0 0 6pt; }
.lnk { color: #111; }
.cover { text-align: center; padding-top: 70mm; break-after: page; }
.cover h1 { border: none; font-size: 27pt; color: #1d3557; line-height: 1.15; margin: 0 0 14pt; }
.cover p { font-size: 11pt; margin: 6pt 24mm; }
.cover .small { font-size: 9pt; color: #333; }
.toc { break-after: page; }
.toc h1 { margin-top: 0; }
.toc .g { font-weight: 700; margin: 9pt 0 2pt; color: #1d3557; break-after: avoid; }
.toc a { display: flex; align-items: baseline; color: #111; margin: 1.2pt 0; }
.toc a .t { flex: 0 1 auto; }
.toc a .d { flex: 1 1 auto; border-bottom: 1px dotted #777; margin: 0 4pt; transform: translateY(-2pt); }
.toc a .n { flex: 0 0 auto; min-width: 16pt; text-align: right; }
.note { font-size: 8.4pt; color: #333; }
`;

function coverHtml(kind) {
  const title = kind === 'main' ? 'NovaPay Ledger System<br>Main Report' : 'NovaPay Ledger System<br>Supporting Evidence';
  const sub = kind === 'main' ? 'Double-entry accounting ledger - consolidated Days 1-15 submission' : 'Architecture decisions, schema, migrations, API, operations, incident post-mortems and case studies';
  return `<section class="cover"><h1>${title}</h1><p><b>${sub}</b></p>
<p>Project code <b>${PROJECT}</b> &middot; Author: ${esc(AUTHOR)}</p>
<p>Specification: Ledger System - Double-Entry Accounting (${PROJECT}), Part F consolidated submission</p>
<p>Built ${BUILD_DATE} from the repository at base commit <code>${BASE_COMMIT}</code>, with the documentation corrections that follow it. The commit that adds this file to the repository is shown by <code>git log -- docs/submission</code>.</p>
<p class="small">Every section is labelled by day and topic. Historical figures are marked as such; no result in this document is invented. Companion file: ${kind === 'main' ? SUPP_NAME : MAIN_NAME}.pdf.</p>
<p class="small">The author's personal AI-acknowledgement declaration (docs/submission-notes.md, section E) is intentionally <b>not</b> signed or ticked in this document; it is the author's own responsibility.</p></section>`;
}

function tocHtml(sections, pages, kind) {
  let out = `<section class="toc"><h1>Table of contents</h1>`;
  for (const s of sections) {
    if (s.group) out += `<div class="g">${esc(s.group)}</div>`;
    const pg = pages?.[kind]?.[s.id];
    out += `<a href="#${s.id}"><span class="t">${esc(s.label)}</span><span class="d"></span><span class="n">${pg ?? ''}</span></a>`;
  }
  out += `<p class="note">Page numbers are physical page numbers of this PDF. Entries are clickable links and the PDF also has a bookmark outline. ${kind === 'main' ? 'The evidence map lists which documents are in this PDF, which are in the Supporting Evidence PDF, and which files are only referenced.' : ''}</p></section>`;
  return out;
}

async function buildHtml(kind, sections, pages, docCache) {
  let body = coverHtml(kind) + tocHtml(sections, pages, kind);
  let first = true;
  for (const s of sections) {
    const cls = s.pageBreak ? 'grp' : '';
    first = false;
    let inner = '';
    let srcLine = '';
    if (s.generated === 'map') {
      inner = mapHtml(pages);
    } else {
      if (!docCache[s.file]) docCache[s.file] = await docToHtml(s);
      const d = docCache[s.file];
      srcLine = `<p class="src">Source: <code>${esc(s.file)}</code>${d.title ? ` &middot; document title: ${esc(d.title)}` : ''}</p>`;
      inner = d.html;
    }
    const wrapStart = s.wide ? '<div class="wide">' : '';
    const wrapEnd = s.wide ? '</div>' : '';
    body += `${wrapStart}<h1 id="${s.id}" class="${cls}">${esc(s.label)}</h1>${srcLine}${inner}${wrapEnd}`;
  }
  return `<!doctype html><html lang="en"><head><meta charset="utf-8"><title>${esc(kind === 'main' ? MAIN_NAME : SUPP_NAME)}</title><style>${CSS}</style></head><body>${body}</body></html>`;
}

async function postLayout(page, kind) {
  const ragged = await page.evaluate(() => {
    const bad = [];
    for (const tbl of document.querySelectorAll('table:not(.map)')) {
      const head = tbl.tHead ? tbl.tHead.rows[0].cells.length : 0;
      for (const r of tbl.rows) if (head && r.cells.length !== head) { bad.push(r.textContent.trim().slice(0, 80)); break; }
    }
    return bad;
  });
  for (const b of ragged) console.warn(`WARNING (${kind}): table row with a different number of cells than its header: ${b}`);
  await page.evaluate(() => {
    for (const tbl of document.querySelectorAll('table:not(.map)')) {
      const rows = [...tbl.rows]; if (!rows.length) continue;
      const ncol = Math.max(...rows.map((r) => r.cells.length));
      const twPt = tbl.closest('.wide') ? 720 : 514;          // printable table width in pt (landscape / portrait)
      const fontPt = 8.3;
      const cols = [];
      for (let c = 0; c < ncol; c++) {
        const lens = rows.map((r) => (r.cells[c] && r.cells[c].colSpan === 1 ? r.cells[c].textContent.trim().length : 0)).filter((n) => n > 0);
        const max = lens.length ? Math.max(...lens) : 0;
        const avg = lens.length ? lens.reduce((a, b) => a + b, 0) / lens.length : 0;
        cols.push({ max, avg, nowrap: max > 0 && max <= 16 });
      }
      // let long code tokens wrap at separators, not inside words
      for (const code of tbl.querySelectorAll('td code, th code')) {
        if (code.children.length === 0 && code.textContent.length > 12) {
          const t = code.textContent;
          code.innerHTML = t.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/([\/_.\-:,{}()=|])/g, '$1<wbr>');
        }
      }
      // plain-text identifiers (e.g. migration file names): allow a break after an underscore, never inside a word
      for (const cell of tbl.querySelectorAll('td, th')) {
        const walker = document.createTreeWalker(cell, NodeFilter.SHOW_TEXT); const nodes = [];
        while (walker.nextNode()) nodes.push(walker.currentNode);
        for (const n of nodes) {
          if (n.parentElement && n.parentElement.closest('code')) continue;
          if (!/\S*_\S*/.test(n.nodeValue) || !/\S{13,}/.test(n.nodeValue)) continue;
          const sp = document.createElement('span');
          sp.innerHTML = n.nodeValue.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/(\S{13,})/g, (w) => w.replace(/_/g, '_<wbr>'));
          n.replaceWith(sp);
        }
      }
      let fixedPct = 0;
      for (const col of cols) if (col.nowrap) { col.pct = Math.min(22, ((col.max * 0.58 + 1.6) * fontPt) / twPt * 100); fixedPct += col.pct; }
      const flex = cols.filter((c) => !c.nowrap);
      const sumW = flex.reduce((a, c) => a + Math.min(150, Math.max(12, c.avg)), 0) || 1;
      for (const col of flex) col.pct = (100 - fixedPct) * Math.min(150, Math.max(12, col.avg)) / sumW;
      // never narrower than the longest unbreakable word of the column (so no word is split mid-word)
      cols.forEach((col, c) => {
        let w = 0;
        for (const r of rows) {
          const cell = r.cells[c]; if (!cell || cell.colSpan !== 1) continue;
          for (const tok of cell.innerText.split(/[\s]+/)) for (const seg of tok.split(/[\/_.\-:,{}()=|]/)) w = Math.max(w, seg.length + 1);
        }
        col.minPct = ((w * 0.6 + 1.6) * fontPt) / twPt * 100;
      });
      for (let iter = 0; iter < 6; iter++) {
        let deficit = 0; const donors = [];
        for (const col of flex) { if (col.pct < col.minPct) { deficit += col.minPct - col.pct; col.pct = col.minPct; } else donors.push(col); }
        if (deficit <= 0.01) break;
        const room = donors.reduce((a, c) => a + Math.max(0, c.pct - c.minPct), 0) || 1;
        for (const c of donors) c.pct -= deficit * Math.max(0, c.pct - c.minPct) / room;
      }
      const cg = document.createElement('colgroup');
      for (const col of cols) { const e = document.createElement('col'); e.style.width = col.pct.toFixed(2) + '%'; cg.appendChild(e); }
      tbl.insertBefore(cg, tbl.firstChild);
      tbl.style.tableLayout = 'fixed';
      cols.forEach((col, c) => { if (col.nowrap) for (const r of rows) if (r.cells[c]) r.cells[c].classList.add('nw'); });
    }
  });
}

const headerTpl = (name) => `<div style="font-family:Arial,sans-serif;font-size:7.5px;color:#444;width:100%;padding:0 14mm;display:flex;justify-content:space-between;border-bottom:0.5px solid #bbb;padding-bottom:2px;"><span>NovaPay Ledger System - ${name}</span><span>${PROJECT} &middot; ${esc(AUTHOR)}</span></div>`;
const footerTpl = (file) => `<div style="font-family:Arial,sans-serif;font-size:7.5px;color:#444;width:100%;padding:0 14mm;display:flex;justify-content:space-between;"><span>${file}</span><span>Page <span class="pageNumber"></span> of <span class="totalPages"></span></span></div>`;

async function renderPdf(browser, html, outPath, kind) {
  const page = await browser.newPage();
  const tmp = path.join(HERE, `.tmp-${kind}.html`);
  fs.writeFileSync(tmp, html, 'utf8');
  await page.goto(pathToFileURL(tmp).href, { waitUntil: 'load' });
  await postLayout(page, kind);
  await page.pdf({ path: outPath, preferCSSPageSize: true, printBackground: true, displayHeaderFooter: true, outline: true, tagged: true,
    headerTemplate: headerTpl(kind === 'main' ? 'Main Report' : 'Supporting Evidence'), footerTemplate: footerTpl(kind === 'main' ? MAIN_NAME : SUPP_NAME) });
  await page.close(); fs.unlinkSync(tmp);
}

// find the page on which each section heading lands, through the PDF's named destinations
async function locate(pdfPath, sections) {
  const data = new Uint8Array(fs.readFileSync(pdfPath));
  const doc = await pdfjs.getDocument({ data, useSystemFonts: true }).promise;
  const dests = await doc.getDestinations();
  const out = {};
  for (const s of sections) {
    const d = dests[s.id];
    if (d) out[s.id] = (await doc.getPageIndex(d[0])) + 1;
  }
  return { pages: out, numPages: doc.numPages };
}

const browser = await puppeteer.launch({ executablePath: EDGE, headless: true, args: ['--no-sandbox', '--disable-gpu'] });
await initMermaid(browser);
const docCache = {};
const pages = { main: {}, supp: {} };
const outDir = HERE;
const mainPath = path.join(outDir, `${MAIN_NAME}.pdf`); const suppPath = path.join(outDir, `${SUPP_NAME}.pdf`);
let counts = {};
for (let pass = 1; pass <= 5; pass++) {
  const before = JSON.stringify(pages);
  await renderPdf(browser, await buildHtml('supp', SUPP_SECTIONS, pages, docCache), suppPath, 'supp');
  const s = await locate(suppPath, SUPP_SECTIONS); pages.supp = s.pages; counts.supp = s.numPages;
  await renderPdf(browser, await buildHtml('main', MAIN_SECTIONS, pages, docCache), mainPath, 'main');
  const m = await locate(mainPath, MAIN_SECTIONS); pages.main = m.pages; counts.main = m.numPages;
  console.log(`pass ${pass}: main ${counts.main} pages, supporting ${counts.supp} pages`);
  if (JSON.stringify(pages) === before) break;
  if (pass === 5) throw new Error('page numbers did not stabilise');
}
await browser.close();
fs.writeFileSync(path.join(outDir, 'evidence-map.md'), mapMarkdown(), 'utf8');
fs.writeFileSync(path.join(TOOLS, 'page-index.json'), JSON.stringify({ built: BUILD_DATE, baseCommit: BASE_COMMIT, pages, counts }, null, 1));
console.log('done', counts);
