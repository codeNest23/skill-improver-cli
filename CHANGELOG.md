# Changelog

## Unreleased

### Added
- Several edits can be approved in one `apply` run. A later edit to text an earlier one changed is rewritten
  against the new text. Each is rolled back on its own, newest first.
- A finding about when a skill should be used can now change its frontmatter `description`; the rest of the
  header is left as written. Description changes are never applied without a person.

### Changed
- The check after writing rolls an edit back only if it is worse by more than a small margin in both judging orders.
  Before, a difference such as 0.95 against 0.93 undid an approved edit.
- Scoring: eight test tasks instead of four to six, each judged in both orders, reported as wins, losses and ties.
  An improvement is claimed only if a sign test says it is unlikely to be chance. This roughly doubles the model
  calls per edit.

### Changed
- **Without a person, policy mode now applies only newer versions of dependencies the skill declares**, written
  as `name==1.2`, `name@1.2.0`, `name v1.2` or `name 1.2.0`. A skill is plain-language
  instructions, so no list of dangerous commands can be complete. Set `quality_guards.auto_apply_scope: any` for
  the previous behaviour. An approved policy has to be approved once more.
- Every edit that changes code (fenced or indented blocks, inline code, prompt lines) is flagged for the approver.

### Added
- Cited pages are opened and checked: you are warned when a command, flag or version an edit adds is on none of
  them, and it is never auto-applied. Turn off with `research.verify_sources: false`.
- `skillimp log redact [--ask]` removes credentials, addresses and exact text you type from the audit log and the
  other files under `.skillimprover/`, then re-signs the log and records that it did.
- Redaction also removes random-looking strings, and `feedback add` and `memory note` print what was stored.

### Fixed
- A merged pull request could be recorded as applied when the merge was not in the local checkout.
- A rare race between processes crashed a run while taking a lock.
- `feedback.redact_before_log` did nothing: notes were logged as typed. Credential-like strings and email
  addresses are now removed first. This is pattern matching, not a guarantee, and does not change old entries.
- `status` and `apply` now report an edit whose check never finished (a killed process or power cut).
- A lock left by a killed process no longer blocks the next run.
- Rolling back a Claude API update forgot the skill's id, so the next delivery created a second skill.

### Removed
- Settings that no code read: `feedback.enabled`, `security.allow_script_execution`, `security.sandbox`,
  `triggers.schedule`, `horizon_scan.scope`. Leaving them in your config is harmless. An approved policy has to
  be approved once more.

### Fixed after merge (second review and a field test on public skills)
- Policy mode could auto-apply an edit to a section the writer had not declared, without tests for it.
- `rollback` could delete an earlier Claude API upload, missed copies delivered by hand and could not be retried.
- A config value of the wrong type silently disabled exclusions.
- Two skills with one name overwrote each other; a hand-edited installed copy was overwritten.
- A merged pull request was never confirmed.
- A failed run used up its trigger and exited 0; one broken skill file stopped the whole run.
- Stopping the process during the post-apply check left an unchecked edit.
- `--repo` wrote marked `CLAUDE.md` files to the checkout instead of a branch; zips lost script permissions.
- The approval prompt did not show the sources behind an edit.
- The audit reported supporting files as missing because it did not know they were there.
- `lint` reported a placeholder link in an example as broken.
- CI: Python 3.9 runs on Ubuntu 24.04.

### Added
- Model providers: Claude Code, Ollama, OpenAI, NVIDIA, AWS Bedrock, Azure, Gemini, Groq, OpenRouter and any
  OpenAI-compatible endpoint (`--provider`, `--model`, `--base-url`).
- `skillimp lint`: offline specification and broken-link checks.
- Warnings when an edit adds a link or a shell command, and when there are too few tests to show an improvement.
- Test suite, CI, license and contributor documents.

### Fixed
- Branch and pull request modes committed every uncommitted file in the repository (`git add -A`).
- An ignored or untracked skill was treated as clean, then could not be rolled back.
- A skill's `name` could place delivered files outside the project.
- Linked files outside a skill folder were packaged and uploaded with it.
- Writing a skill rewrote its frontmatter (comments, non-Latin text and extra dependency fields were lost),
  replaced symlinks and dropped file permissions and final newlines.
- `#` comments in code blocks were read as headings; a date in frontmatter crashed the run.
- Good edits were rolled back because of added headings or trailing newlines; edits naming a section by its
  heading were silently dropped.
- Removing entries from the end of the audit log was not detected.
- Lookalike domains passed the trusted-domain check.
- Changing quality guards, testing, delivery or model settings did not require the policy to be approved again,
  and a change that tested worse could be approved by policy.
- Errors after a write, failed model calls (budget), unopened pull requests and failed release runs were not handled.
- Terminal control characters from a model could hide part of a diff at approval time.
- `audit`, `apply` and `triggers check-releases` exited 0 after errors.
- A skill reached through a link into another repository could be read and edited; delivery could write through
  links; a refused commit or a detached HEAD left the repository on the tool's branch.
- An approval crashed in a container where git has no email and the user has no name.
- After one applied edit, `apply` still asked about further edits to that file and then failed them.

### Changed
- An approved policy must be approved once more, because more settings are now pinned.

## 0.1.0 — unreleased

- Project scaffold complete per plan.md §11: `pyproject.toml`,
  `src/skillimprover/` (`cli.py`, `config.py`, `gateway.py`,
  `state_machine.py`, all 6 `adapters/*.py`, all 14 `pipeline/*.py`),
  `prompts/` (versioning convention documented, no prompt content yet),
  `tests/` mirroring the package layout 1:1. A packaged
  `config.default.yaml` (verbatim from §11's schema, illustrative example
  values replaced with empty defaults) was added beyond §11's literal
  tree to give "configuration structure" concrete shape — flagged for
  confirmation, not assumed.

## 0.1.0 — P1 implemented

P1 per plan.md §12: CLI + SKILL.md format only, stages 1-3 (Ingest,
Memory, Audit), report-only, no writes.

- Added `src/skillimprover/models.py` (new, beyond §11's literal file
  list — the shared SkillModel/Finding/MemoryContext dataclasses every
  P1 module needs; one small file beats duplicating them, see the
  module's own docstring).
- Implemented `adapters/skill_md.py`: frontmatter+body parsing,
  section-id extraction with stable, collision-safe slugs, asset
  listing, a `content_hash` over the *full* normalized model (not body
  alone — plan.md §4's M1 fix), and the UNVERIFIED-on-malformed-input
  failure mode (never raises, always loads with blanks + a warning).
  `write()` is inherited from the new `FormatAdapter` ABC
  (`adapters/__init__.py`) and still raises `NotImplementedError` — P4
  adds write-back.
- Implemented `pipeline/ingest.py` (`IngestStage`, adapter dispatch by
  `can_handle`), `pipeline/memory.py` (`MemoryStage`, always-empty
  `MemoryContext` in P1 since nothing writes history before P4 — never
  creates the index file itself), `pipeline/audit.py` (`AuditStage`,
  the exact structured-output prompt from plan.md §5 stage 3, run
  through a real model call).
- Implemented `gateway.py`: `ModelGateway` abstraction +
  `AnthropicGateway` (structured JSON via forced tool-use, retry/backoff
  per plan.md §10's `gateway.*` config, one re-prompt on a
  schema-nonconforming response, non-retryable errors fail immediately).
- Implemented `config.py`: `ConfigLoader`/`Config`, merges the project's
  `.skillimprover/config.yaml` onto the packaged `config.default.yaml`;
  typed accessors for what P1 uses, `.raw` for everything else.
- Implemented `cli.py`: `skillimp audit [PATHS...] [--project-root]`.
  `DiscoveryService` (file discovery, §4) does non-interactive
  scan+include/exclude filtering — the interactive per-row confirmation
  table §4 describes is deferred as UX polish, not part of P1's
  acceptance criterion. `SkillAuditRunner` wires stages 1-3; one bad
  skill never aborts the run. `TextReportFormatter` is separate from the
  runner (presentation vs. orchestration).
- `dependencies:`/`triggers:` in SKILL.md frontmatter are read only as
  optional, explicit, skillimprover-specific keys — plan.md §2's F8 only
  verifies name/description/allowed-tools/license/compatibility/metadata
  as real SKILL.md frontmatter fields, so nothing here mines prose for
  dependency mentions; Audit's model call still sees the full body text
  regardless.
- Tests: 40, all passing — unit tests per module plus two integration
  tests that are plan.md §12's own P1 verification step, run against 3
  real fixture skills (`tests/fixtures/skills/`, one with a known-EOL
  `pdfplumber>=0.9` pin): the outdated dependency is flagged, the other
  two are not, and a full directory-manifest diff confirms the project
  tree is bit-for-bit unchanged after the run. No test needs a real
  `ANTHROPIC_API_KEY` or makes a network call — every stage depends on
  `ModelGateway` (dependency inversion), so tests inject a scripted fake.
  Real-API verification (with a live key) is still a follow-up — see the
  implementation report.
- `pyproject.toml`: pinned `anthropic>=0.125`, `pyyaml>=6.0`,
  `pytest>=8.0` to the versions actually verified working; added
  `pythonpath = ["src"]` so tests run against source without requiring
  an install.
- `.gitignore`: added `build/`, `dist/`, `.skillimprover/`.
- Untouched, as P1 requires: `state_machine.py` and every P2+ pipeline
  stage / format adapter remain the docstring-only stubs from the
  scaffold pass.

## 0.1.0 — P2 implemented

P2 per plan.md §12: + Research (stage 4), evidence attached to findings
in the report, still no diffs written.

- Implemented `pipeline/research.py` (`ResearchStage`): one real,
  `web_search`-backed model call per finding, covering both `drift` and
  `behavior` categories (the only two Audit can emit so far) — P2's
  roadmap line says "drift findings," but plan.md §5 stage 4's detailed
  spec covers both, and Audit already emits both in P1, so Research
  handles what Audit actually produces rather than an artificially
  narrower slice.
  - `evidence_status`: `researched` (real `Evidence[]`), `no_evidence`
    (searched, found nothing — the finding is kept, never dropped), or
    `self_evident` (a `behavior` finding that's purely a critique of the
    skill's own text, after checking it against the SKILL.md spec and
    Anthropic's authoring guide first, per plan.md §5 stage 4).
  - `research.trusted_domains` (§11) downgrades a claimed `official_docs`
    tier to `blogs` when the cited URL doesn't match the pinned canonical
    domain for the *specific* dependency the evidence's own claim text
    names — not just "any dependency this skill happens to declare."
- Extended `gateway.py`: `complete_structured()` gained
  `enable_web_search`/`max_search_uses` parameters rather than a second
  method — one call shape, reusing the existing retry/backoff/one-reprompt
  machinery unchanged; Audit's existing call site needed no changes.
  With web search enabled, `tool_choice` relaxes from forced to `"auto"`
  so the model can search before it must still finish by calling the
  result tool; a turn that searches but never calls it is recovered by
  the same one-reprompt path already built for a malformed response —
  no new recovery logic needed.
- **Explicit scope boundary, not an oversight:** the Shared Knowledge
  Repository (cross-skill evidence caching/reuse, `knowledge.sqlite`) is
  plan.md §12's own **P7** scope, even though §5 stage 4's prose
  describes Research checking it before searching. Building it now would
  implement P7 under cover of "P2" — Research in this phase always
  searches fresh and persists nothing; no `.sqlite` file, no log, no
  write of any kind. P1's "no writes" constraint still holds.
- Extended `config.py`: `research_trusted_domains`,
  `research_max_sources_per_finding` accessors.
- Extended `cli.py`: `SkillAuditRunner` now runs Research after Audit for
  each skill; `SkillAuditResult` gained `research_results` and a separate
  `research_error` (Research failing never discards Audit's findings —
  SkillAuditResult's existing single `error` field already meant "nothing
  usable for this skill," which isn't true when Audit succeeded and only
  Research failed). `TextReportFormatter` now prints each finding's
  evidence status and, when present, its tier/claim/URL.
- Tests: 55 passing (40 from P1 + 15 new). New: `tests/pipeline/test_research.py`
  (8 tests — researched/no_evidence/self_evident outcomes, the
  trusted_domains downgrade *and* its negative case — a pinned domain for
  a dependency the evidence doesn't actually mention must not affect that
  evidence's tier), 4 new `tests/test_gateway.py` tests exercising the
  real `AnthropicGateway`'s tool/tool_choice wiring and its handling of
  `server_tool_use` content blocks mixed in with the result tool_use
  block, and plan.md §12's own P2 verification step in `tests/test_cli.py`:
  the recorded evidence's URL/date/claim for the known-outdated
  `pdfplumber` pin, and a finding that gets a genuine `no_evidence`
  result rather than being dropped. Same constraint as P1: no test needs
  a real `ANTHROPIC_API_KEY` or makes a network call.
- Untouched, as P2 requires: `state_machine.py` and every P3+ pipeline
  stage / format adapter remain the docstring-only stubs.

## 0.1.0 — P3 implemented

P3 per plan.md §12: + Propose + Test (stages 5-6); diffs are shown but
nothing is ever applied — Apply doesn't exist until P4.

- Implemented `pipeline/propose.py` (`ProposeStage`): one call per
  finding; the model writes full replacement *text* per touched
  section (never a hand-formatted diff), and the hunk itself is always
  computed mechanically via `difflib` — plan.md §4: "enforced in code,
  not left to the writer model's compliance." Validates the hunk's
  actual changed lines stay within the declared `touched_sections`
  (`section_scope_slack_lines` tolerates a *small number of leaked
  lines*, not an entire extra section — corrected mid-implementation
  after a test caught the first, too-permissive interpretation). Flags
  `unsupported` (no evidence linked), `exceeds_size_guard` (over the
  ceiling for its `change_type`), and fails closed on an invalid
  `risk_level`/`change_type` (defaults to `high`/`structural`, never a
  silent low-risk/auto-appliable guess).
- Implemented `pipeline/test.py` (`TestStage`): generates candidate
  tests when `skill.tests` is empty (surfaced in the report as
  `confirmed_by_user=False`, since P3 has no real approval gate yet to
  confirm them against — P1's precedent for deferring interactive
  confirmation UX); splits off `testing.held_out_ratio` as held-out;
  runs old-vs-new pairwise via the lighter "inject body as system
  prompt" harness (see scope note below); judges blind and randomly
  ordered (an injected `random.Random`, never a bare module-level
  call, so both the split and the A/B ordering are reproducible under
  test); computes `held_out_pass` and `coverage_of_touched_sections`.
- Added `pipeline/propose.py`+`pipeline/test.py`'s orchestrator,
  `ProposeTestLoop` (in `cli.py`, alongside `SkillAuditRunner` for the
  same reason — neither stage alone should own "run my sibling and
  loop"): retries up to `quality_guards.max_propose_test_iterations`
  times, feeding the prior judge_notes/score back into the next Propose
  attempt, generating tests once and reusing the same held-out split
  across retries. Exhausting the cap always resolves to `unresolved`
  (plan.md §8), never silently re-queued.
- Extended `gateway.py`: `complete_text()` — an ordinary, tool-free
  completion for the harness's task-execution step. `_call_with_retry`
  generalized to accept `tools=None`/`tool_choice=None` so a plain-text
  call never sends an empty `tools: []` to the API.
- **Explicit scope boundary, not an oversight:** plan.md §8's real
  SKILL.md harness (upload both versions to the Skills API, run with
  code-execution, delete immediately) is a separate, high-risk
  capability — genuine multipart uploads holding skill content on
  Anthropic's servers — that cannot be meaningfully verified without a
  live API key. P3 implements §8's *lighter* harness ("inject body as
  system prompt, run the same task, compare outputs") uniformly for all
  formats instead. This is honest for the 3 fixture skills (their
  `scripts/` are inert placeholders) but would not faithfully exercise
  a skill whose real behavior depends on executing a script — flagged
  as a genuine gap for live follow-up, not silently assumed equivalent.
- Extended `config.py`: `judge_model`, `test_generator_model`,
  `testing_held_out_ratio`, `testing_min_tests_for_held_out`,
  `quality_guards_max_diff_lines_per_change(_structural)`,
  `quality_guards_section_scope_slack_lines`,
  `quality_guards_max_propose_test_iterations`.
- Extended `cli.py`: `SkillAuditRunner` now runs Propose/Test after
  Research for each finding; `SkillAuditResult` gained `proposals` and
  a separate `propose_test_error` (same reasoning as P2's
  `research_error` — one stage failing doesn't discard an earlier
  stage's real output). `TextReportFormatter` now prints each finding's
  proposed diff, its risk/change-type/flags, and its test scores.
  `autonomy.mode` is never read anywhere in this codebase — confirmed by
  grep, not just by design — so a tampered config has structurally
  nothing to redirect.
- Tests: 73 passing (55 from P1+P2 + 18 new): `tests/pipeline/test_propose.py`
  (8 tests, including the slack-semantics bug caught and fixed via a
  failing test before this was merged) and `tests/pipeline/test_test.py`
  (5 tests), 3 new `tests/test_gateway.py` tests for `complete_text`,
  and plan.md §12's own P3 verification step in `tests/test_cli.py`:
  minimal diff within `touched_sections`, held-out test input text
  verified absent from the Propose prompt sent to the writer, the judge
  scoring a deliberately-wrong old output lower than a correct new one,
  and a tampered `autonomy.mode: policy` config producing an identical
  run and an identical project directory. P1 and P2's own acceptance
  tests re-verified and still passing. Same constraint throughout: no
  test needs a real `ANTHROPIC_API_KEY` or makes a network call.
- Untouched, as P3 requires: `state_machine.py` and every P4+ pipeline
  stage / format adapter remain the docstring-only stubs.

## 0.1.0 — P4 implemented

P4 per plan.md §12: full state machine, Approval gate, Apply, audit log
(hash chain), Memory read/write — the first phase that can mutate a
real file.

- Implemented `state_machine.py`: `ChangeStateMachine`, every edge
  plan.md §6's diagram actually draws, nothing else — an illegal
  transition (e.g. skipping straight to `delivered`) raises rather than
  silently succeeding. `FailureReason` is the canonical `failed.reason`
  enum, extended with `not_in_git_repo` (see below).
- Implemented `adapters/skill_md.py`'s `write()`: substitutes only
  `touched_sections`, preserves every frontmatter key the model doesn't
  itself carry (license, compatibility, metadata, ...) by re-reading
  them fresh rather than dropping them, and writes atomically (temp
  file + `os.replace`).
- Added `git_utils.py` and `signing.py` (new, beyond §11's literal file
  list — see each module's own docstring for why). `git_utils` shells
  out to the real `git` binary for the three operations Apply actually
  needs: find the repo, check it's clean, restore a path from HEAD.
  `signing.py` is the local HMAC key from plan.md §6's C1 fix —
  generated on first use at `~/.skillimprover/keys/<hash>.key`, `0600`,
  outside the project tree and the sandbox's reach.
- Implemented `pipeline/log.py` (`AuditLog`): append-only JSONL,
  hash-chained *and* HMAC-signed. Verified against both attack shapes
  plan.md §6 names: rewriting an existing entry (hash mismatch) and a
  forged append with a perfectly valid hash but no way to produce a
  valid `mac` without the key. `find_unconfirmed_applies()` is the
  `apply_unconfirmed` reconciliation sweep for a process that died
  mid-WAL.
- Extended `pipeline/memory.py`: real `rejected_patterns`/
  `approved_patterns` read+write (schema created on first write, not
  eagerly), `retract_approval()` for a later rollback. Confirmed, not
  just designed: a second run's Audit prompt genuinely carries the
  first run's rejection text, and a responder that honors stage 3's
  existing "skip anything matching a prior rejection" instruction
  suppresses the finding — no new code-level matching filter needed,
  since P1 already built the prompt-level mechanism; it just had
  nothing to work with until Memory could actually write.
- Implemented `pipeline/approval.py` (`ApprovalStage`,
  `ApprovalPrompter`/`CliApprovalPrompter`): a **real**, interactive
  `review`-mode prompt — unlike Discovery's confirmation table (P1,
  deferred as UX polish), this is the system's core safety premise, so
  it's built for real, with the prompter abstracted (dependency
  inversion) so tests script a decision instead of blocking on stdin.
  The deterministic risk floor takes the more conservative of the
  writer's self-reported `risk_level` and 4 of plan.md's 6 named floor
  conditions — the other 2 ("touches `allowed-tools`," "a major-version
  bump") aren't checkable yet (Propose only edits body sections, never
  frontmatter; no semver comparison exists) and are flagged, not
  silently assumed benign.
- Implemented `pipeline/apply.py` (`ApplyStage`, stages 8 + 8.5): WAL
  pending-entry-before-write (plan.md's own precondition, not just
  ordering), content_hash CAS re-check, `touched_sections_valid`
  re-check, dirty/not-in-git-repo preconditions, atomic write, then
  post-apply re-parse + per-section content verification + one
  held-out test re-run against the real artifact — failure auto-reverts
  via `git checkout HEAD` (`rolled_back`), or `rollback_failed` if the
  revert itself can't complete. Verified against a real adapter
  write-back bug (not simulated at the assertion level — an actual
  buggy adapter that writes the wrong content), and the revert really
  restores the original file, confirmed by re-reading it from disk.
- Extended `cli.py`: new `ApplyRunner` (composes the existing
  `SkillAuditRunner` rather than re-orchestrating stages 1-6 a second
  way) and `skillimp apply [PATHS...] [--dry-run]` /
  `skillimp log verify`. `autonomy.mode` is read in exactly one place —
  `policy`/`pull_request` are refused explicitly (`ValueError`), not
  silently mishandled, since both are plan.md §12's P6 scope.
- **What `post_apply_check` passing actually means for a `local_path`
  skill, stated plainly:** plan.md's formal state machine has
  `post_apply_check` succeed into `delivered`, which is stage 9
  (Deliver)'s state — Deliver doesn't exist until P5. For a skill whose
  own source *is* its real, canonical location (every fixture here),
  Apply already wrote to that real location, so there's no separate
  "target" left to deliver to — but this plan never claims the formal
  `delivered` state for that; `ApplyRunner` reports `post_apply_check`
  honestly as the terminal outcome instead of overclaiming a state
  stage 9 never actually reached.
- Tests: 135 passing (73 from P1-P3 + 62 new). New top-level
  `tests/test_state_machine.py`, `tests/test_git_utils.py` (against
  real, disposable git repos — not mocked), `tests/test_signing.py`;
  `tests/pipeline/test_log.py`, `test_approval.py`, `test_apply.py`
  (real git repos throughout — a genuine adapter bug, a genuine
  dirty-tree, a genuine race, a genuine revert); extended
  `test_memory.py`, `test_skill_md.py` (`write()`'s round-trip and
  frontmatter preservation). `tests/conftest.py` gained
  `git_scratch_project` (a real, committed git repo — plain
  `scratch_project` has no git history for Apply to roll back to).
  plan.md §12's own P4 verification step in `test_cli.py`: a full
  `review`-mode run end to end, `log verify` after, a rejection leaving
  the file untouched, a second run's `MemoryContext.rejected_patterns`
  genuinely suppressing the same finding, and a hand-crafted
  out-of-scope diff refused `failed{reason: conflict}` at Apply. P1-P3
  acceptance tests re-verified and still passing. Same constraint
  throughout: no test needs a real `ANTHROPIC_API_KEY` or makes a
  network call — git operations are real, model calls are still faked.
- Untouched, as P4 requires: every P5+ pipeline stage (`deliver.py`,
  `monitor.py`, `horizon_scan.py`, `feedback.py`,
  `version_intelligence.py`) and format adapter (`prompt_file.py`,
  `embedded.py`, `zip.py`, `pasted.py`, `github.py`) remain the
  docstring-only stubs.

## 0.1.0 — P5 implemented

P5 per plan.md §12: all 6 delivery adapters (stage 9) + the remaining
format adapters (prompt-embedded, zip, pasted, GitHub repo).

- Added `FormatAdapter.write_full(skill, target_path)` to
  `adapters/__init__.py` — distinct from `write()`'s in-place,
  disk-merging diff patch, since a brand-new delivery target has
  nothing on disk yet to merge frontmatter with. Also moved the
  section-parsing/slugifying/rendering helpers that `skill_md.py` had
  into shared module-level functions (`parse_markdown_sections`,
  `render_sections`, `slugify_heading`) so every new adapter reuses
  them instead of re-implementing markdown section handling (DRY).
- Implemented `adapters/skill_md.py`'s `write_full()`: resolves the
  target by *name* (`"SKILL.md"` vs. a directory to append it to),
  not by `is_dir()` — a brand-new target never exists yet, so an
  existence-based check silently picked the wrong path. Caught by a
  test before it shipped.
- Implemented `adapters/prompt_file.py` (any non-`SKILL.md` file —
  deliberately broad; discovery never auto-scans for this format, so a
  user only reaches it by naming the file explicitly) and
  `adapters/pasted.py` (`read_text()` is the real entry point; `read()`
  raises on purpose — there's no file to read from).
- Implemented `adapters/zip.py`: a decorator around an inner adapter
  (`SkillMdAdapter` by default). Extracts to a content-keyed scratch
  dir (sha256 of the archive path) and requires a `SKILL.md` somewhere
  under the root (F2). `write_full()` reuses the inner adapter's own
  `write_full()` rather than duplicating zip-building logic, which is
  why Download's and claude.ai's zip output both go through
  `ZipAdapter` instead of writing archives by hand.
- Implemented `adapters/embedded.py` (CLAUDE.md-style
  `<!-- skillimp:<id>:start/end -->` markers): `content_hash` is
  computed over *both* the inside-marker body and a hash of everything
  outside the markers, so a change on either side changes the hash —
  Apply's existing, unmodified content_hash CAS check (P4) already
  aborts `failed{reason: conflict}` on a mismatch, which is exactly
  plan.md §4's "if the file changed around the markers since last
  read... abort." No adapter-specific conflict path was needed.
  `detect_candidate_section()` (heading + an imperative sentence)
  implements the heuristic for proposing *new* markers in an unmarked
  file, but wiring a new `add_markers` finding/change_type through
  Audit → Propose → Approval is a separate, larger integration than
  "build the format adapter" and isn't done here.
- Implemented `adapters/github.py`: local-repo-only, by design — the
  plan's "clone/pull to a scratch worktree" describes fetching from a
  *remote*, which needs real network access and the user's own
  credentials; cloning a fresh remote repo is a separate, higher-risk
  capability that can't be meaningfully verified without one (the same
  call P3 made deferring the live Skills-API harness, and P4 made
  scoping `git_utils` to the user's already-authenticated `git`/`gh`).
  What's real: dirty/mid-merge precondition checks (both at read and
  again at write — time may have passed), branch-create + commit, and
  a best-effort push that degrades to "do it manually" rather than a
  hard failure.
- Resolved plan.md's open question #1 directly against the installed
  `anthropic` SDK (0.125.0, via `inspect.getsource()`, not docs or
  assumption): `client.skills.{create,retrieve,list,delete}` and
  `client.skills.versions.{create,retrieve,list,delete}` are real,
  stable, non-beta endpoints. Recorded as fact **F13** in plan.md §2
  and used to update §9's Claude API delivery row and close open
  question #1 in §16.
- Implemented `pipeline/deliver.py` (stage 9): `InstallsTracker`
  (`.skillimprover/installs.json`, every write itself a logged
  `installs_updated` event — never hand-trusted as its own source of
  truth) and all 6 `DeliveryAdapter`s —
  `DownloadDeliveryAdapter`/`ClaudeAiDeliveryAdapter` (zip via
  `ZipAdapter`, the claude.ai one returns `MANUAL_ACTION_REQUIRED` and
  is never reported as a success, per F7), `ClaudeCodeGlobalDeliveryAdapter`/
  `ClaudeCodeProjectDeliveryAdapter` (write through the skill's own
  format adapter via `write_full()`; project delivery adds an optional
  best-effort branch+commit+push+`gh pr create` after the file write
  succeeds — git/`gh` steps never turn a successful delivery into a
  reported failure), `ClaudeApiDeliveryAdapter` (F13: `skills.create`
  on first delivery, `skills.versions.create` against the recorded
  `skill_id` on redelivery; rollback deletes just the version for an
  update or the whole skill for a first-ever delivery, decided by
  whether `installs.json` recorded a `skill_version_id`), and
  `PlainTextDeliveryAdapter`. `DeliverStage` dispatches to whichever
  targets are configured; one bad target never blocks another.
- Fixed a real bug caught by the test suite, not introduced by it:
  `ZipAdapter.write_full()`'s staging directory was keyed only by
  `os.getpid()`, which stays constant across every call within one
  process — a changelog file written by one delivery leaked into a
  later, unrelated delivery's zip in the same test run, violating F2's
  "one top-level directory" packaging rule (`test_claude_ai_zip_opens_and_matches_f2s_packaging_rule`
  failed with 2 top-level entries instead of 1). Fixed by keying the
  staging dir with a fresh uuid per call and cleaning it up
  unconditionally afterward, mirroring `_extract()`'s own
  clean-before-use discipline.
- **Deliberately not done, and why:** `DeliverStage` and the new format
  adapters are fully implemented and tested standalone, but **not**
  wired into `cli.py` — `_default_adapters()` still returns only
  `[SkillMdAdapter()]`, and `apply` still stops at `post_apply_check`
  exactly as P4 left it. plan.md §12's own P5 verification step asks
  only for real installation per target, a hand-verified claude.ai
  zip, and `installs.json` matching reality — all three are covered at
  the adapter/`DeliverStage` level by `tests/pipeline/test_deliver.py`.
  CLI integration is a separate decision with a real failure mode worth
  flagging rather than bolting on quickly: `GithubAdapter`'s `can_handle`
  fires on *any* `SKILL.md` inside a git repo once registered into
  default discovery (not just an explicitly-named external repo), which
  would silently make its dirty/mid-merge precondition gate ordinary
  `audit` runs that work fine today on a dirty tree elsewhere in the
  repo — a behavior change plan.md doesn't ask for and this phase never
  tested for. Left for a follow-up pass once that dispatch question is
  deliberately resolved, along with: `DiscoveryService` treating an
  explicit file path (zip, prompt-file) as a direct ingest target
  instead of an rglob scan root; a `--paste` entry point for
  `PastedAdapter.read_text()`; and wiring `DeliverStage` into `apply`
  against `delivery.default_targets`.
- Tests: 204 passing (135 from P1-P4 + 69 new). New
  `tests/adapters/test_prompt_file.py`, `test_pasted.py`, `test_zip.py`,
  `test_github.py`, `test_embedded.py` (real markers, real zips, real
  git repos — never mocked); extended `test_skill_md.py` for
  `write_full()`; extended `test_git_utils.py` for the new
  mid-merge/branch/commit/push helpers; new
  `tests/pipeline/test_deliver.py` (`InstallsTracker`, all 6 delivery
  adapters, `DeliverStage` orchestration — `FakeSkillsClient`/
  `FakeSkillsVersions` stand in for the Claude API, the one call this
  project genuinely cannot make without a real key; everything else is
  real files, real zips, real git). P1-P4 acceptance tests re-verified
  and still passing.
- Untouched: `pipeline/monitor.py`, `horizon_scan.py`, `feedback.py`,
  `version_intelligence.py` remain the docstring-only stubs; `cli.py`
  is unmodified this phase (see the deferral above).

## 0.1.0 — P6 implemented

P6 per plan.md §12: `pull_request` autonomy mode, a CI action, and the
release-watch trigger (R2.9).

- Implemented `pipeline/pull_request.py` (new, beyond §11's literal
  file list — same precedent as `git_utils.py`/`signing.py`): the full
  `pull_request`-mode stage mapping from plan.md §6. `PullRequestGateway`
  (ABC) + `GhPullRequestGateway` (real `gh` CLI — branch protection via
  `gh api .../branches/.../protection`, PR open/status via `gh pr
  create`/`gh pr view`; cannot be exercised live in this environment,
  same documented constraint as every other live-GitHub/live-API
  integration in this project). `PullRequestTracker` re-derives "is
  there already an open PR for this change" from the audit log on every
  run — never trusted in-process state, since a PR can sit open for
  days across separate `apply` invocations. `PullRequestFlow` owns both
  halves: Approval's action becomes "push the tested diff to a new
  branch, open a PR, log `awaiting_approval`"; once a later run detects
  the merge, Apply's action becomes verify-only confirmation — it never
  calls `write()` on the tracked file itself.
- Extended `pipeline/apply.py`: factored `ApplyStage`'s post-apply
  verification out into a standalone `verify_post_apply()` function so
  `PullRequestFlow` reuses the exact same check (DRY) instead of
  duplicating it.
- Extended `git_utils.py`: `checkout_branch`, `current_branch`,
  `merge_branch` (real `git merge --no-ff`, raises on a real conflict).
- Added `models.py`: `PullRequestState`, `PullRequestInfo`,
  `BranchProtectionResult`; `ProposedDiff.shape()` (moved from cli.py's
  own `hunk_shape()`, which now delegates to it, so a pipeline module
  can reuse the same signature without importing cli.py — "a pipeline
  stage must never import a CLI concern," AGENTS.md's own standard).
- **Two real bugs found and fixed during this phase's own testing, not
  papered over:**
  1. The conflict check originally reconstructed an "expected" hash
     from a freshly re-ingested skill for any section outside
     `touched_sections` — meaning tampering landed in an *untouched*
     section (confirmed with a real extra commit touching a different
     heading than the diff's own) was silently absorbed into both sides
     of the comparison and never caught. Fixed by capturing the real,
     committed `content_hash` once, at the moment the diff is actually
     written to the PR branch, and comparing the merged result against
     *that* stored value — the same `version_before`-style discipline
     ordinary Apply's CAS check already uses, not a re-derived
     approximation.
  2. The held-out re-run's "old" baseline was a freshly re-ingested
     skill too — once a merge had happened, re-ingesting the tracked
     file on a later invocation already returned the *post-merge*
     content, making the "old" and "new" sides of the judge comparison
     identical and the pass/fail outcome genuinely random (reproduced
     directly: real failures with `old=0.90, new=0.30`, the labels
     randomly swapped by `TestStage`'s own A/B randomization). Fixed by
     persisting just enough of the true pre-diff skill (description +
     body sections) in the `awaiting_approval` log entry and
     reconstructing it for the held-out re-run specifically.
  3. A related, narrower gap in `verify_post_apply` itself (found while
     fixing the above): the held-out re-run's gateway call was
     unguarded — a `GatewayError`/`BudgetExceededError` from it would
     propagate uncaught out of `ApplyStage.apply()` *after* a real
     write already happened. Now caught and treated as a verification
     problem, triggering the same, already-tested auto-revert path.
  Each was root-caused with a real, reproducible repro script before
  being fixed — none were patched from symptom alone.
- **Deliberate design decision:** if post_apply_check fails *after* a
  real merge, `pull_request` mode does not attempt an automatic
  revert — reverting a merge commit is a history-rewriting git
  operation (`git revert`/`git reset --hard`) the user's own standing
  rule requires confirming every time, unlike `review` mode's safe
  revert of an uncommitted working-tree write. Reported as
  `rollback_failed` ("requires mandatory human intervention," already
  the state machine's own meaning for that state) rather than
  attempting a risky revert or overclaiming `rolled_back`.
- Implemented `budget.py` (new; plan.md §11's file tree files "budget
  accounting" under `gateway.py` itself — a deliberate deviation, see
  the module's own docstring): `RunBudget` + `BudgetTrackingGateway`, a
  decorator around any `ModelGateway` (same shape as `ZipAdapter`/
  `GithubAdapter`) that estimates cost *before* each call and refuses
  it — never attempting it at all — once `budgets.max_tokens_per_run`/
  `max_searches_per_run` would be exceeded. The estimate is a
  deliberate, stated over-estimate (input chars/4 plus a fixed
  reservation for `AnthropicGateway`'s own hardcoded 4096-token output
  cap; `max_search_uses`, not actual searches performed, when search is
  enabled) — the real per-call token usage lives on the Anthropic SDK's
  response object, which the existing `ModelGateway` ABC never exposes,
  and changing that ABI now would ripple through every stage and test
  built across P1-P5.
- Extended `cli.py`: `SkillAuditRunner` now catches `BudgetExceededError`
  distinctly from an ordinary `GatewayError` — it's run-level, not
  skill-level, so once exhausted, every *remaining* path is reported as
  skipped rather than each one separately re-raising the same known
  exhaustion. `ApplyRunner` now accepts `mode="pull_request"` (wiring
  `PullRequestFlow` in place of `ApplyStage`) and refuses `policy` with
  a corrected message — plan.md §12's roadmap table never actually
  assigns `policy` mode to any phase at all (P4's own comment here
  previously claimed "P6: pull_request/policy," which doesn't match the
  table's real text; corrected, flagged as a genuine roadmap gap rather
  than silently resolved). New `skillimp triggers check-releases`
  command (R2.9): checks `triggers.watch_releases_for` via
  `pipeline/release_watch.py`'s `ReleaseWatchStage`, and only when a
  watched dependency has genuinely released something new does it
  filter discovered skills down to the ones that actually declare that
  dependency and drive the real, budgeted audit+apply pipeline against
  just those.
- Implemented `pipeline/release_watch.py` (new): `ReleaseChecker` (ABC)
  + `PyPiReleaseChecker` (real `pypi.org/pypi/<name>/json` call; cannot
  be exercised live in this environment, same constraint as every
  other live-network integration here) + `ReleaseWatermarkStore`
  (`.skillimprover/release_watermarks.json`, the last-seen version per
  watched dependency — the persisted record "fires only on a NEW
  release" needs across separate CLI invocations) + `ReleaseWatchStage`.
  An undeterminable check (network failure, unknown package) neither
  fires nor clobbers a known-good watermark.
- Added `.github/workflows/skillimp.yml`: the CI action, running
  `skillimp triggers check-releases` on a schedule (illustrative cron,
  documented as needing manual sync with `triggers.schedule` — GitHub
  Actions cannot read that value out of `.skillimprover/config.yaml` at
  workflow-parse time) and on `workflow_dispatch`. Reads the API key
  generically from a repo secret into whatever env var
  `config.api_key_env` names (plan.md §16 open question #5's own stated
  fallback — no specific secrets-manager integration assumed). Its
  actual scheduled-run behavior on GitHub's infrastructure is
  necessarily unverified without pushing to a real remote — the
  underlying `triggers check-releases` command it calls is what's
  actually tested.
- **Deliberately not done, and why:** `policy` autonomy mode (no
  roadmap phase assigns it — flagged for a human to decide which phase
  should own it, same as the pre-existing `security_watch` fast-track
  gap this phase also noticed: plan.md §12 never assigns *that* a phase
  either). `DeliverStage` remains unwired into `cli.py` for every mode,
  including `pull_request` (P5's deferral, still open) — §6's note that
  `claude_code_project` delivery is a no-op-beyond-confirmation in this
  mode is therefore still only a documented design intent, not yet
  something a test exercises end-to-end through the CLI.
- Tests: 237 passing (204 from P1-P5 + 33 new). New
  `tests/test_budget.py`; new `tests/pipeline/test_pull_request.py` (11
  tests — real git branches and merges throughout, only the GitHub-
  specific half faked via `FakePullRequestGateway`, whose
  `simulate_merge` still performs a real local `git merge`); new
  `tests/pipeline/test_release_watch.py`; extended `test_git_utils.py`
  for the new branch/merge helpers; extended `test_apply.py` for the
  budget-exhaustion-mid-post-apply-check fix; extended `test_cli.py`
  with P6's own acceptance tests (PR mechanics end-to-end including the
  actor-is-merger and extra-commit-causes-conflict checks from plan.md
  §15's C2, and the budget-exceeded-no-partial-writes check from §12's
  P6 row) — all reconfirmed deterministic across repeated runs after
  the two bugs above were fixed (the bugs were genuinely
  non-deterministic: ~50% failure rate from `TestStage`'s own A/B
  randomization, not a one-off flake). P1-P5 acceptance tests
  re-verified and still passing.
- Untouched: `pipeline/monitor.py`, `horizon_scan.py`, `feedback.py`,
  `version_intelligence.py` remain the docstring-only stubs.
- **Standards note:** `cli.py` is now 713 lines and the new
  `pipeline/pull_request.py` is 528 — both over AGENTS.md's proposed
  (not yet agreed) 500-line file cap. Flagged, not silently ignored;
  splitting either is a refactor with its own risk and is left for a
  deliberate pass rather than being done incidentally inside a feature
  phase.

## 0.1.0 — P7 implemented

P7 per plan.md §12: Horizon Scan (3H), Version Intelligence (4V), and
the Shared Knowledge Repository (§7).

- Implemented `pipeline/horizon_scan.py`: `HorizonScanStage.scan()` —
  one `web_search`-enabled call per skill (not per finding, since
  there's no finding yet; this stage is what creates one), producing
  `Finding{category: opportunity, candidate: {name, claim}}`. Explicitly
  **not scoped** to the skill's own declared dependencies/techniques
  (plan.md §5 stage 3H) — the one call in the pipeline allowed to
  surface something the skill's text never mentions. Surfaces any
  already-known Shared Knowledge Repository claims about the skill's
  declared subjects in its own prompt, and skips re-proposing a
  `MemoryContext.rejected_patterns` match unless the evidence has
  changed, same discipline as Audit's.
- Implemented `pipeline/version_intelligence.py`: `VersionIntelligenceStage.
  recommend()` — the exact 5-rule decision tree from plan.md §7, applied
  in plain Python against what the model *reports finding* (latest/
  second-latest version, known issues, a security advisory's severity/
  scope/fix-status), never decided by the model directly — the same
  deterministic-floor discipline `ApprovalStage.floor_risk_level` (P4)
  already established. Rule 1 (a security-driven upgrade to `latest`)
  requires advisory-grade evidence (`security_advisories`/`official_docs`
  tier) before it can fire at all, matching plan.md's own "a CVE/
  advisory, not a blog."
- Implemented `pipeline/knowledge.py` (new; plan.md §11's file tree
  only lists the *data file*, not a source module — same precedent as
  `git_utils.py`/`budget.py`): `KnowledgeRepository`, a
  `MemoryStage`-shaped SQLite wrapper, cross-skill, keyed by
  `subject_key` (`"lib:<name>"` / `"topic:<name>"`), never by
  `skill_id` — deliberately not confused with the per-skill Memory
  index (plan.md §5's own note). Real TTL/soft-revalidation arithmetic
  (`is_expired`, `needs_soft_revalidation` at `soft_revalidate_at_pct`),
  `confidence_for()` (verified requires `min_corroborating_sources`),
  and `verified_by_skills` bookkeeping for a later retraction's
  blast-radius list.
- Extended `pipeline/research.py` (Stage 4): now takes optional
  `knowledge`/`version_intelligence` dependencies. A finding's
  `subject_key` is determined by mention-matching a declared
  dependency/technique name in its own text (the same heuristic
  `_policed_source_tier` already used for `trusted_domains`) or, for an
  `opportunity` finding, its exact `candidate.name` — then: a fresh/
  expired/revalidation-due/below-floor-tier entry researches normally
  and records the result; a good cache hit is reused directly
  (`ResearchResult.knowledge_reused=True`), zero new `web_search` calls.
  A `provisional` entry reused by a *second* skill always revalidates
  (plan.md §7: "provisional status buys you a saved query formulation,
  never a skipped validation") — the *same* skill reusing it again does
  not, since that's not "a second skill." Omitting both new
  dependencies reproduces P2's exact prior behavior unchanged — every
  P2 test still passes with zero modification.
- **A real regression found and fixed before it shipped:** wiring a
  real `KnowledgeRepository` into `ResearchStage` by default broke
  `audit`'s "writes nothing to disk at all" contract — re-verified as
  an acceptance criterion since P1
  (`test_p1_acceptance_criterion_memory_sqlite_is_not_created_by_a_run`)
  — because Research's own cache write now created
  `.skillimprover/knowledge.sqlite` during a plain, report-only `audit`
  run. Fixed by making the cache an explicit, non-config-driven
  `with_knowledge_cache` choice in `cli.py`'s own builder functions:
  `audit`, `horizon-scan`, and `--dry-run`/`dry_run`-mode `apply` all
  stay cache-write-free (their own "report-only"/"never writes"
  contracts, read literally); only a mode that can actually write
  (`review`, `policy`, `pull_request`) gets the cache's real
  write-through. Version Intelligence needed no equivalent fix — it
  has no filesystem side effects of its own.
- Added `models.py`: `FindingCategory.OPPORTUNITY`; `Finding.candidate`;
  `VersionRecommendation`; `KnowledgeConfidence`/`KnowledgeEntry`;
  `ResearchResult.knowledge_reused`/`.version_recommendation`. All new
  fields default such that P1-P6 construction call sites are
  unaffected.
- Extended `cli.py`: new `skillimp horizon-scan [PATHS...]` command
  (report-only, same shape as `audit`) — `_HorizonScanAsAudit` adapts
  `HorizonScanStage.scan()` to `SkillAuditRunner`'s expected
  `audit.audit()` shape so the new command reuses
  `SkillAuditRunner`'s/`ProposeTestLoop`'s substantial existing
  machinery (budget-exhaustion handling included) rather than
  duplicating it. New `config.py` accessors for
  `horizon_scan.*`/`version_intelligence.*`/`knowledge_repository.*`.
- **Deliberately not wired into the automatic `audit`/`apply` flow:**
  Horizon Scan has its own explicit command rather than running on
  every ordinary invocation. plan.md §7 is explicit that *Monitor*
  ("tracks `last_horizon_scan_at`... enqueues a trigger once elapsed")
  owns the cadence gate, and Monitor is P8 scope, not built yet —
  wiring Horizon Scan into the default flow now, with no gate at all,
  would give every ordinary `audit`/`apply` call the "expensive,
  speculative" cost profile plan.md explicitly argues this stage must
  *not* have. Same scope boundary already drawn for Deliver (P5) and
  the live-remote-clone/live-API gaps throughout this project: build
  the real thing, don't wire it somewhere its own safety net doesn't
  exist yet. Opportunity findings surfaced by `horizon-scan` are
  report-only in this phase — there's no CLI path yet carrying one
  through Approval/Apply/Deliver (though `ProposeTestLoop`/Approval/
  Apply themselves are already category-agnostic and would handle one
  identically to a drift finding, by construction, not by a new case).
- Tests: 269 passing (237 from P1-P6 + 32 new). New
  `tests/pipeline/test_knowledge.py`, `test_horizon_scan.py`,
  `test_version_intelligence.py` (all 5 of plan.md §7's decision-tree
  rules, individually); extended `test_research.py` with 7 P7
  integration tests (cross-skill reuse, TTL expiry, provisional
  second-skill revalidation, no-determinable-subject skip, Version
  Intelligence invoked/not-invoked); extended `test_cli.py` with P7's
  own acceptance tests, including the regression-catching pair above
  (audit/horizon-scan never write the cache; a real `apply` run does).
  P1-P6 acceptance tests re-verified and still passing.
- Untouched: `pipeline/monitor.py`, `feedback.py` remain the
  docstring-only stubs (P8 scope).
- **Standards note (unchanged from P6, now worse):** `cli.py` is 837
  lines. Flagged again, not silently ignored; still left for a
  deliberate refactor pass rather than one done incidentally inside a
  feature phase.

## 0.1.0 — P8 implemented

P8 per plan.md §12: Feedback intake (3F), Monitor (9.5), and the
continuous-loop wiring.

- `pipeline/feedback.py`: reports, findings and completions are entries in
  the signed audit log. Reports corroborate when they share a skill and
  `--section`. A non-human actor is quarantined. Opt-in local signal
  extraction is a keyword heuristic (no model call) that logs only
  section id, category and a hash of the session file's path.
- `pipeline/monitor.py`: five triggers (Horizon Scan cadence, feedback,
  new release, security advisory, expired knowledge entry), queued in
  `memory.sqlite`, one per cause, kept until the run completes.
- `locks.py`: the per-`skill_id` lock of plan.md §6, now held by `audit`,
  `horizon-scan`, `apply`, `triggers check-releases` and `monitor run`.
  Audit-log appends are locked too, so concurrent runs cannot fork the
  hash chain. A stale lock is reported, never broken automatically.
- New commands (`cli_continuous.py`): `feedback add|list|scan`,
  `monitor tick|run`. `monitor run` refuses `review` mode without a
  terminal, before any model call.
- Feedback-derived diffs are always `change_type: feedback_derived` with
  a risk floor of `high`.
- Monitor-run opportunity findings below
  `min_evidence_per_opportunity_finding` are not proposed.
- Fixed: `pull_request` mode's `git add -A` could commit a held lock file.
- Tests: 300 passing (269 from P1-P7 + 31 new), no live API or network.
- Limits: `policy` mode is still unimplemented, so "feedback cannot be
  auto-applied" rests on that refusal plus the two markers above. Monitor
  watches every discovered skill, not only delivered ones. The CI workflow
  does not run `monitor` (its state would not persist between runs), so the
  6-hour security watch needs `monitor tick` scheduled somewhere that keeps
  `.skillimprover/`.
- Standards note: `cli.py` is now about 900 lines.

## 0.1.0 — stage 10 (Log) completed

plan.md has no phase 10; this finishes the parts of §5 stage 10 that
earlier phases deferred.

- `apply` now logs `proposed` (diff, reason, evidence), `tested` (scores),
  `awaiting_approval` and the decision. If the log cannot be written,
  nothing is applied. `audit` and dry runs still write nothing.
- Markdown changelog per skill under `logging.changelog_dir`, regenerated
  from the log; rolled-back changes are left out.
- New `skillimp memory rebuild` replays the log's decisions into the memory
  index. It replaces existing approvals and rejections, so any recorded in
  `review` mode before this change (never logged) are dropped.
- `pull_request` mode now updates the memory index.
- `audit` and `apply` report `apply_unconfirmed` entries.
- Not done: `ephemeral_upload_pending` sweep (nothing is uploaded),
  committing `log.jsonl.hashtail` to the host repo (§6), "Delivered to" in
  the changelog (`apply` does not call Deliver).

## 0.1.0 — plan.md gap audit

Everything found by comparing plan.md with the code after P1–P8 and stage 10.

- **Safety (§5, §10):** `security.exclude_paths` enforced at ingest; log
  verified before `apply`; model prompts mark skill and web text as untrusted
  data; edits to the tool's own controls are forced to high risk; one finding's
  API error no longer discards the rest; subjective skills get advisory scores;
  plain-words summary at approval.
- **Pipeline:** version recommendation reaches Propose; source priority and
  limit in Research; rejection TTL, recurring false positives, user notes and
  score baselines in Memory; "request changes" at approval; confirmed tests are
  split into visible and held-out sets.
- **Formats (§4):** the CLI now handles zip, prompt-file and embedded sources,
  not only `SKILL.md`; new `discover` (with approval-gated markers), `paste`,
  `tests`, and `--repo <git url>` on `audit`/`apply`.
- **Delivery (§9):** `apply` now delivers (default: `.claude/skills/`), with one
  retry and a revert on failure; new `deliver`, `status`, `rollback`. A skill
  skillimp did not install is never overwritten.
- **Autonomy (§6):** `policy` mode with drift pinning; `policy approve`/`audit`.
- **Memory and knowledge:** `memory note`/`audit`, `knowledge retract` (queues
  a re-check of every skill that used the entry).
- **Test harness (§8):** Skills API upload harness with secret scan, leftover
  sweep and `cleanup`. Off by default (`testing.skills_api_harness`) and **not
  verified against the live API**.
- Prompts moved to versioned files under `src/skillimprover/prompts/`.
- Fixed while testing: delivered copies were not restored by a rollback; every
  prompt-file apply was rolled back as "UNVERIFIED"; `--repo` apply failed
  re-reading its own write.

Not implemented: a script-execution sandbox (nothing executes skill scripts
locally) and model-based memory compaction.
