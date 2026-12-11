# Roadmap

Ideas, roughly in order. Open an issue before starting a large one.

## Make the verdict more trustworthy
- Check each reported claim against the page it cites. In the [field test](docs/field-test-2026-12.md) one wrong claim led to a wrong edit.
- Read the other files of a skill, not only their names.
- Repeat each judgement, judge both orders, allow ties, and report wins and losses rather than a mean.
  Language-model judges change their verdict on identical input often enough to matter ([study](https://arxiv.org/html/2606.13685v1)).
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
- One edit per skill per run in review mode: commit it, then run `apply` again.
- Only the body is edited. A finding about the description is answered in the body, not in the frontmatter.
- Rolling back an update delivered to the Claude API forgets the skill's id, so the next delivery creates a new one.
- A lock left by a killed process has to be deleted by hand.
- The knowledge cache is keyed by library or topic, so evidence for one finding can be reused for another about the same subject.
