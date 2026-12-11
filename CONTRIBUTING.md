# Contributing

Thanks for helping. Bug reports, provider reports ("it works with X"), docs and code are all welcome.

## Set up

```bash
git clone https://github.com/codeNest23/skill-improver-cli.git
cd skill-improver-cli
python3 -m venv .venv && source .venv/bin/activate
pip install -e '.[dev]'
pytest
```

The tests need no API key and no internet: models are faked, and providers talk to a server on your own machine.

## Make a change

1. For anything large, open an issue first.
2. Branch from `main`.
3. For a bug, write a test that fails, then fix it.
4. Keep the change focused, and keep it working on Python 3.9.
5. Update the README, and add a line to `CHANGELOG.md`.
6. Open a pull request that says what changed and how you checked it.

## Where things are

| Path | What |
|---|---|
| `src/skillimprover/adapters/` | Reading and writing each skill format |
| `src/skillimprover/pipeline/` | One module per stage: audit, research, propose, test, apply, deliver |
| `src/skillimprover/gateway.py`, `providers.py` | Talking to models |
| `src/skillimprover/prompts/` | Versioned prompts: add a new version, do not edit an old one |
| `src/skillimprover/cli*.py` | Commands and wiring |

## Rules that matter

- Stages call a `ModelGateway`, never a vendor SDK.
- Text from a model, a web page or a skill is untrusted: check it before it reaches a path, a command, a terminal or a file.
- Nothing writes a user's file without an approval and a way back.
- No new dependency without discussing it first.
- Never commit a key, token or real user data, including in tests.

## Add a provider

An OpenAI-compatible service is one entry in `PROVIDERS` in `providers.py`, plus a row in the README. Set `own_hosts` to the service's real hosts: it limits where its key may be sent.

## License

By contributing you agree that your work is released under the [MIT license](LICENSE).
