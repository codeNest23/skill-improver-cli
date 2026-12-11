# Roadmap

Ideas, roughly in order. Open an issue before starting a large one.

## Make the verdict more trustworthy
- Repeat each judgement more than once per order: language-model judges change their verdict on identical input
  ([study](https://arxiv.org/html/2606.13685v1)).
- Check whole claims against the cited page, not only the terms an edit adds ([field test](docs/field-test-2026-12.md)).
- Read the other files of a skill, not only their names.
- Accept an edit on fresh test tasks the writer never saw ([study](https://arxiv.org/abs/2610.09239)).
- An A/A check that compares a skill with itself, to show how noisy your model is.
- Test tasks you can commit and edit, with plain-code graders before the model judge.
- Check that a changed description still makes the skill trigger.

## Easier to adopt
- Publish to PyPI.
- SARIF output for GitHub code scanning, and a pre-commit hook.
- Offline drift checks: missing paths, dead scripts, stale version pins.

## Providers
- Live-test every provider in the README table.
- Web research for providers without their own search, through a search service you choose.

## Known gaps
- The knowledge cache is keyed by library or topic, so evidence for one finding can be reused for another about the same subject.
