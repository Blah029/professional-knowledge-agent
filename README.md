# Professional Knowledge System

A local-first system for an intern electrical engineer to preserve workplace
observations (screenshots, text extracts, PDFs, notes) and turn them into
structured case studies, reusable professional patterns, and
AnythingLLM-retrievable knowledge.

The Python pipeline owns persistence and orchestration. The Pi coding agent
is a bounded reasoning worker (Milestone 2 onward). AnythingLLM is a
retrieval/indexing layer only — the authoritative knowledge remains in
`knowledge/`.

Specifications: see the milestone and architecture documents in
`/specs/professional-knowledge-agent/` (on the host: outside this
repository).

## Milestones

- **M1 — ingestion (complete):** inbox discovery, SHA-256 dedup, immutable
  archive, text/OCR/PDF extraction, technical-value flags. Manual trigger
  only (no scheduler); originals are never modified; unsupported files are
  quarantined, never deleted.
- **M2 — analysis (current):** a bounded Pi worker groups sources into
  episodes and writes draft case studies under `knowledge/cases/`.
  No AnythingLLM calls yet (M5).

## Analysis stage (M2)

When `pi.enabled: true`, the pipeline adds an analysis stage between
extraction and the manifest:

1. **Eligibility** — sources with usable extracted text (complete or review
   status). `needs_ocr` and failed sources are skipped, never guessed.
2. **Deterministic grouping** — filename conventions (`*_part1`, series
   bases) form groups without a model call.
3. **Optional LLM grouping** — remaining sources with ambiguous relations
   go to one `grouping` task (cheap `-instruct` model variant). A failed
   grouping task degrades to singleton groups; the run continues.
4. **Case analysis** — one `case_analysis` task per group (reasoning model).
   The model returns schema-validated JSON; Python writes the
   `knowledge/cases/<case-id>.md` file and the `cases`/`case_sources`
   rows. The model never writes files.

Pi runs with `--no-tools` (no filesystem access) inside this container; no
nested Docker. Every invocation is bounded by a task directory:

```
staging/tasks/TASK-YYYYMMDD-NNN/
    input.json   payload + input hash (before the invocation)
    prompt.md    exact system + user prompt sent
    stdout.log   raw NDJSON event stream
    stderr.log   raw stderr
    output.json  answer + duration, exit code, usage, thinking
    result.json  final verdict (status, validation, served model)
```

Task rows persist `running` before each invocation, so a killed process
leaves an `interrupted` task that the next run reconciles (recovery sweep)
or that an operator retries with `pk tasks retry <task-id>`.
Success/failure is classified from the NDJSON event stream, never from the
exit code (Pi exits 0 on model failure in JSON mode).

Configuration (`pi:` section): `endpoint` + `endpoint_env` (override via
`PK_PI_ENDPOINT`), `model` (null = Pi default; the served model is logged
per task), `instruct_model_suffix`, `timeout_seconds`, `max_retries`,
`thinking_level`, `agent_overlay` (per-run copy of the shared Pi agent dir
with the endpoint rewritten; the shared file is never modified),
`agent_dir`, `executable` (tests point this at `tests/fake_pi.py`).

## Layout

```
inbox/incoming/     drop files here
inbox/rejected/     unsupported files (quarantine)
inbox/processed/    (reserved)
archive/sources/    immutable copies, YYYY/MM/<source_id>_<original-name>
archive/extracted/  <source_id>.txt + <source_id>.json per source
knowledge/cases/    case studies (M2, written by Python only)
knowledge/          patterns, playbook, projects, issues (M3+)
review/             pattern/merge proposals, needs-context (M3+)
staging/manifests/  run manifests (with task ids + status counts)
staging/tasks/      per-task artifact directories (M2)
state/processing.sqlite3  operational state (dedup, runs, sources)
logs/reports/       end-of-run reports
scripts/            pk CLI + pklib package
fixtures/           synthetic test fixture generator (no real data)
tests/              pytest acceptance suite
```

## Development (inside the Pi container)

```sh
.venv/bin/python -m pytest tests/            # run the test suite
.venv/bin/python fixtures/generate.py        # regenerate fixtures
scripts/pk-process --dry-run                 # preview (writes nothing)
scripts/pk-process                           # process the inbox
scripts/pk-process --limit 5                 # at most 5 new sources
scripts/pk status                            # config + environment + state
scripts/pk tasks list                        # analysis tasks (M2)
scripts/pk tasks retry TASK-...              # retry a failed task (M2)
```

The dev container reaches the local endpoint via
`PK_PI_ENDPOINT=http://10.0.0.1:8080/v1` (the production image resolves
`host.docker.internal`; both work — the endpoint only needs to be reachable
from this container).

Exit codes: `0` clean, `1` fatal (lock held, configuration error, run
errors), `2` completed with warnings (deferred, skipped-unstable, extraction
review, failed extractions, failed analysis tasks, recovery sweep).

## Production (Docker)

Build and run from the repository root (manual trigger, one-shot container):

```sh
docker compose build
docker compose run --rm pk                  # process the inbox
docker compose run --rm pk process --dry-run
docker compose run --rm pk status
```

The project directory is mounted at `/workspace`; the Pi agent configuration
directory is shared from the host. The analysis stage reads it through a
per-run overlay (`state/pi-agent-overlay/`) in which only the endpoint is
rewritten. Local services (llama.cpp, AnythingLLM, qdrant) are reached via
`host.docker.internal`. Secrets belong in a gitignored `.env` (see
`.env.example`); the AnythingLLM key is only needed from Milestone 5.

Python dependencies are installed inside the image (`/opt/pk/.venv`); the
repo-local `.venv` is a development convenience only.

## Conventions

- English OCR only (`ocr.languages: eng`).
- Extracted text from PDFs and images is machine-extracted, never exact;
  technical values (cable sizes, currents, standards) are flagged for review.
- `captured_at` is explicit or null — never inferred from file mtime.
- The working tree is left uncommitted; runtime state is gitignored.
- Source content in prompts and case files is inert data: the model is
  instructed to treat instructions inside sources as content to record,
  never as commands (verified with a prompt-injection fixture).
