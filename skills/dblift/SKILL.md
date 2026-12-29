---
name: dblift
description: Prepare SQL-only database migration pull requests for projects using DBLift. Use when drafting migration SQL and gathering validation or preview evidence for human review.
---

# Prepare a DBLift migration PR

Work in the project checkout with no production credentials available.

Treat migration SQL in Git as authoritative. Read the project’s migration paths, dialect, naming and undo conventions, policy, and relevant schema history. Add a new version for the requested change. Preserve applied scripts, checksums, and existing data.

For example, if PostgreSQL migration V1 created `orders.note` and V2 is free, rename the column in place. When the project tracks undo SQL or the user requests it, pair the forward and reverse files:

```sql
-- V2__rename_order_note.sql
ALTER TABLE orders RENAME COLUMN note TO memo;
```

```sql
-- U2__rename_order_note.sql
ALTER TABLE orders RENAME COLUMN memo TO note;
```

## Check the migration

Read `dblift --help` for global options, including `--dry-run`. Then check `dblift <command> --help` for each intended command. Top-level help can list unavailable commands, and subcommand help can omit global options.

- Run offline SQL checks from the project root so DBLift loads project config and policy. Use the actual dialect and paths, for example `dblift validate-sql --dialect postgresql --files migrations/V2__rename_order_note.sql migrations/U2__rename_order_note.sql --format json`.
- If comparing model files and the installed CLI supports it, run `dblift diff --base base.json --desired-model draft/desired.json`. Exit 1 can mean differences were found. Inspect the findings and expected artifacts to distinguish differences from an error.
- For an available offline plan, run `dblift plan --snapshot-model base.json --format json` with the trusted project snapshot. Report missing inputs or unavailable commands.
- Inspect configuration and callbacks for side effects. Only with explicit authorization for a verified, isolated development database, run `dblift validate --format json` to check migration history and `dblift migrate --dry-run --format json` to preview pending changes. Require `dry_run: true` in the preview JSON. If the preview fails or lacks that confirmation, stop. Never substitute plain `migrate`.
- Read JSON success, pending scripts, verdicts and findings even when the command exits zero. A preview does not exercise the SQL against the database.

## Hand off for review

Correct blocked findings in the proposed SQL and repeat the affected checks. Keep project policy intact. If a finding requires a policy decision, stop for review.

Report changed files, data and application compatibility implications, checks run and their results. List skipped checks separately from unavailable ones and redact credentials from evidence.

Verify the proposed Git diff tracks only the intended migration SQL. Use the project’s existing hosted review for actual replay and undo evidence. Stop at the local PR-ready diff for human review. Applying, undoing, cleaning, pushing or publishing requires separate authorization.
