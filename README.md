# skill-improver-cli

[![tests](https://github.com/codeNest23/skill-improver-cli/actions/workflows/tests.yml/badge.svg)](https://github.com/codeNest23/skill-improver-cli/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

Keeps AI agent skills and prompts current. `skillimp` audits them, researches what is outdated, proposes small edits, compares old against new on test tasks, and changes a file only after you approve it (or through an automation mode you set up).

Runs on **free local models** (Ollama), your **Claude Code** sign-in, or the Anthropic, OpenAI, NVIDIA, AWS, Microsoft Azure, Google, Groq or OpenRouter APIs.

## Contents

- [What it does](#what-it-does)
- [Install](#install)
- [Quick start](#quick-start)
- [Choose a model provider](#choose-a-model-provider)
- [Commands](#commands)
- [What keeps your files safe](#what-keeps-your-files-safe)
- [Limits](#limits)
- [Contributing](#contributing)

## What it does

- Reads `SKILL.md` skills, zipped skills, prompt files, and marked sections of `CLAUDE.md` / `AGENTS.md`
- Lints skills against the [Agent Skills specification](https://agentskills.io/specification), offline and free
- Audits for drift, then researches each finding on the web
- Proposes small diffs to the text or the `description`, and compares old and new on test tasks
- Applies only approved changes, with rollback
- Keeps a tamper-evident log and a changelog for each skill

## Install

Needs Python 3.9+ and git. Not on PyPI yet.

```bash
pipx install git+https://github.com/codeNest23/skill-improver-cli.git
```

Or from a clone:

```bash
git clone https://github.com/codeNest23/skill-improver-cli.git
cd skill-improver-cli
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

## Quick start

Check a skill with no model, key or network:

```bash
skillimp lint path/to/skill
```

Then audit it with a free local model ([install Ollama](https://ollama.com) first):

```bash
ollama pull qwen3:8b
skillimp audit path/to/skill --provider ollama
```

Preview edits, then apply them one approval at a time. The skill must be committed to git:

```bash
skillimp apply path/to/skill --provider ollama --dry-run
skillimp apply path/to/skill --provider ollama
```

You are asked about each proposed edit in turn. `skillimp rollback <change_id>` undoes them one at a time, newest first.

Always pass a skill path, or set `discovery.scan_paths` in `.skillimprover/config.yaml`: by default your personal skills in `~/.claude/skills` are included.

## Choose a model provider

Pass `--provider` (and `--model`), set `SKILLIMP_PROVIDER` / `SKILLIMP_MODEL`, or write it in `.skillimprover/config.yaml`:

```yaml
llm:
  provider: ollama
  model: qwen3:8b
```

| `--provider` | What it reads | Default model | Web research | Cost |
|---|---|---|---|---|
| `anthropic` (default) | `ANTHROPIC_API_KEY` | Claude Sonnet / Opus | yes | paid |
| `claude-code` | your `claude` sign-in | sonnet / opus | yes | your plan |
| `ollama` | nothing (`OLLAMA_HOST` if remote) | `qwen3:8b` | no | free, local |
| `nvidia` | `NVIDIA_API_KEY` | `nvidia/nemotron-3-nano-30b-a3b` | no | free tier |
| `bedrock` (AWS) | `AWS_BEARER_TOKEN_BEDROCK`, `AWS_REGION` | `openai.gpt-oss-120b-1:0` | no | paid |
| `azure` (Microsoft) | `AZURE_OPENAI_API_KEY`, `AZURE_OPENAI_ENDPOINT` | pass your deployment name with `--model` | no | paid |
| `openai` | `OPENAI_API_KEY` | `gpt-6-luna` | no | paid |
| `gemini` | `GEMINI_API_KEY` | `gemini-3.8-flash` | no | see provider |
| `groq` | `GROQ_API_KEY` | pass `--model` | no | see provider |
| `openrouter` | `OPENROUTER_API_KEY` | pass `--model` | no | see provider |
| `openai-compatible` | `SKILLIMP_API_KEY` (optional) | pass `--model` and `--base-url` | no | yours |

`openai-compatible` covers LM Studio, vLLM, llama.cpp and similar servers:

```bash
skillimp audit path/to/skill --provider openai-compatible --base-url http://localhost:8000/v1 --model my-model
```

Notes:

- **Without web research** no sources are gathered, and the model is never asked to cite any (it could only invent them). Edits are marked unsupported and are never applied by policy. Horizon scan and the security watch need research.
- `claude-code` is meant for your own use. If `ANTHROPIC_API_KEY` is set, Claude Code may bill that key instead of your plan.
- GitHub Models, Microsoft's former free option, was retired in July 2026, so Microsoft means Azure here.
- Model names and free tiers change; `--model` overrides any default.
- **Live-tested so far: `claude-code` and `ollama`.** The others are tested against a local stand-in server only. Reports are welcome.
- Your skill text is sent to the provider you choose.

## Commands

| Command | What it does |
|---|---|
| `lint` | Check `SKILL.md` files; `--format json`, `--strict`, `--profile claude-code` |
| `audit` | Findings, evidence and proposed diffs; writes no skill file |
| `apply` | The same, then asks you and writes what you approve |
| `rollback`, `status`, `deliver` | Undo a change, see what is installed, ship a skill elsewhere |
| `feedback`, `monitor` | Report problems and run what has come due |
| `horizon-scan` | Look for better approaches in the skill's field |
| `log verify` | Check the audit log has not been rewritten or cut |
| `log redact` | Remove a leaked value from what the tool stored (`--ask` for exact text) |

`skillimp <command> --help` lists every option. [plan.md](plan.md) is the original design; not everything in it is built.

### Lint in CI

```yaml
- run: pipx run --spec git+https://github.com/codeNest23/skill-improver-cli.git skillimp lint path/to/skills
```

It exits 1 on errors and 2 if it found no skill to check.

## What keeps your files safe

- Only a file that git tracks and that has no uncommitted change is written, so there is always something to roll back to.
- Branches and commits contain the skill file only, never your other work.
- The frontmatter is carried over exactly as you wrote it.
- The cited pages are opened, and you are warned when a command, flag or version the edit adds is not on them.
- You are warned when an edit changes any code, adds a link, or tested worse.
- Without a person, policy mode applies only newer versions of dependencies the skill declares.
- A provider's key goes to that provider's own address; a project's config file cannot redirect it.
- Claude Code is run with no tools (web search only during research), settings, hooks or MCP servers.

These reduce risk; they do not remove it. Skill text and web pages are untrusted input to the model, so read each diff. See [SECURITY.md](SECURITY.md).

## Limits

Early software (0.1.0). In a [field test on public skills](docs/field-test-2026-12.md) it found real problems and also proposed one edit that would have broken a correct skill. Cited pages are now checked for the commands and versions an edit adds, not for whether its sentences are true, so still open the sources. Each test task is judged in both orders and reported as better, worse or the same; "better" is claimed only when the count beats chance (for example five wins and no losses). The judge is still a language model, and the tasks are ones a model wrote unless you confirm your own with `skillimp tests`. Testing one edit takes about 40 model calls. See [ROADMAP.md](ROADMAP.md).

## Contributing

Contributions are welcome: see [CONTRIBUTING.md](CONTRIBUTING.md) and the [code of conduct](CODE_OF_CONDUCT.md).

## License

[MIT](LICENSE)
