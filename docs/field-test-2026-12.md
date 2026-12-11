# Field test on public skills, December 2026

We ran `skillimp` on public agent skills to see what it catches and where it fails. Short version: it found some real problems, including one with security weight, and it also **proposed one edit that would have broken a correct skill**. Read every diff and open every source.

## What was run

| | |
|---|---|
| Lint (no model) | 172 `SKILL.md` files from five public collections |
| Audit with web research | 12 of those skills, with the `claude-code` provider (Sonnet), one run on 11 December 2026 |
| Per skill | A full audit, web research on at most two findings, and one proposed edit for the first |
| Not run | The old-versus-new scoring stage, and `apply`. No skill was changed |

Model output varies from run to run. Commits tested: [anthropics/skills](https://github.com/anthropics/skills) `c82f95b`, [obra/superpowers](https://github.com/obra/superpowers) `22f0b46`, [huggingface/skills](https://github.com/huggingface/skills) `b6c2970`, [vercel-labs/agent-skills](https://github.com/vercel-labs/agent-skills) `18e8440`, [trailofbits/skills](https://github.com/trailofbits/skills) `c8b8821`.

These are well-maintained collections. Nothing here is a judgement on their quality, and they may have changed since.

## Lint

No crashes. Against the strict specification:

| Result | Count | Note |
|---|---|---|
| `name` does not match its folder | 5 | The specification requires a match; some clients do not care |
| Description over 1024 characters | 1 | |
| Key not in the specification | 24 | Mostly keys that Claude Code and others add |
| Body over 500 lines | 9 | |
| Broken link | 1 | **False alarm**: a `[Title](URL)` placeholder in an example. Since fixed |

## Audit

The audit raised 102 findings on 12 skills. Many are reminders ("no version is pinned", "this may have changed") rather than defects. 23 were researched.

### Real catches

Each was checked against the skill file and the project's documentation.

| Skill | What it caught |
|---|---|
| anthropics `pdf` | The password example calls `writer.encrypt()` with no `algorithm`. pypdf [uses RC4 by default](https://pypdf.readthedocs.io/en/stable/user/encryption-decryption.html), which is weak. The proposed fix passes `algorithm="AES-256"` |
| anthropics `webapp-testing` | Calls waiting for `networkidle` critical. Playwright [marks it discouraged](https://playwright.dev/python/docs/api/class-page#page-wait-for-load-state) |
| trailofbits `modern-python` | Uses a `[tool.pytest]` table without saying it [needs pytest 9](https://docs.pytest.org/en/stable/reference/customize.html) |
| vercel-labs `deploy-to-vercel` | Uses `--format json`, while the [documented option is `--json`](https://vercel.com/docs/cli/teams). We did not run the CLI. The proposed edit fixed only one of the places |

### What it got wrong

| Skill | What happened |
|---|---|
| anthropics `mcp-builder` | **The worst result.** Research reported that the official migration guide uses `codemod@beta`. The [guide uses `@latest`](https://ts.sdk.modelcontextprotocol.io/v2/migration/upgrade-to-v2), as the skill does. The proposed edit changed the correct command to `@beta`, cited an official source and raised no warning |
| obra `systematic-debugging` | Said three supporting files might be missing. They are in the folder; the audit only read `SKILL.md` |
| vercel-labs `react-best-practices` | Said the memoization rules give no guidance about React Compiler. Rule files in the same skill mention it |
| anthropics `pdf` | The audit claimed `merge_page` is deprecated. Research found it is not, and the edit correctly left it alone |
| huggingface `trl-training` | The edit removed an import path on the strength of "search results indicate". We did not confirm it either way |

### Evidence labels cannot be trusted on their own

A third-party documentation mirror and another tool's lint-rule page were both labelled `official_docs`. The label is the model's own, unless you list the real domains under `research.trusted_domains`.

### The proposed edits

Of 12 attempts, one correctly changed nothing. Of the other 11, we would take the `pdf` fix as it is. Several mainly add "as of December 2026" notes, which add length and go stale themselves. `mcp-builder` should be rejected.

## What changed because of this

- The approval prompt now lists each cited source, with the model's summary, and says they were not checked.
- The audit is told which other files the skill has.
- `lint` no longer reports placeholder links.

Not fixed: nothing yet checks that a page really says what the model reports. Until then, **do not use policy auto-apply for changes you would not accept without reading**.
