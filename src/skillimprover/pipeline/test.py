"""Stage 6: Test — old-vs-new judged comparison + held-out tests + section
coverage (plan.md §5 stage 6, §8). Not yet implemented — see plan.md §12 (P3).

Tasks run by injecting the skill body as the system prompt. For SKILL.md
skills with `testing.skills_api_harness` on, they run through the Skills API
instead (`skills_api.py`), which also exercises scripts.
"""

from __future__ import annotations

import dataclasses
import random
from dataclasses import dataclass

from skillimprover import prompts
from skillimprover.gateway import GatewayError, ModelGateway
from skillimprover.models import ProposedDiff, SkillModel, TestCase, TestResult
from skillimprover.pipeline.skills_api import HarnessError


@dataclass(frozen=True)
class _JudgedPair:
    """One judged old-vs-new comparison for a single test — internal to
    this module; `TestResult` is the public, aggregated shape."""

    old_score: float
    new_score: float
    notes: str
    sample: tuple = ()


_GENERATE_TESTS_SCHEMA = {
    "type": "object",
    "properties": {
        "tests": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "input": {"type": "string"},
                    "covers_section": {"type": ["string", "null"]},
                },
                "required": ["input"],
            },
        }
    },
    "required": ["tests"],
}

_JUDGE_SCHEMA = {
    "type": "object",
    "properties": {
        "score_a": {"type": "number"},
        "score_b": {"type": "number"},
        "notes": {"type": "string"},
    },
    "required": ["score_a", "score_b", "notes"],
}

_GENERATE_TESTS_SYSTEM_PROMPT = prompts.load("test_generate_tests.v1")

_JUDGE_SYSTEM_PROMPT = prompts.load("test_judge.v1")


class TestStage:
    """Depends on a ModelGateway (dependency inversion) and an injected
    `random.Random` (defaults to a real one; tests inject a seeded
    instance for determinism) — never a bare module-level `random` call,
    so the held-out split and A/B ordering are both reproducible under
    test."""

    __test__ = False  # tells pytest's "Test*" collection heuristic this isn't a test class — it's plan.md §5 stage 6

    def __init__(
        self,
        gateway: ModelGateway,
        *,
        test_generator_model: str,
        judge_model: str,
        task_runner_model: str,
        held_out_ratio: float,
        min_tests_for_held_out: int,
        rng: random.Random | None = None,
        harness=None,
    ):
        self._harness = harness  # SkillsApiHarness for SKILL.md skills; None injects the body as a system prompt
        self._gateway = gateway
        self._test_generator_model = test_generator_model
        self._judge_model = judge_model
        self._task_runner_model = task_runner_model
        self._held_out_ratio = held_out_ratio
        self._min_tests_for_held_out = min_tests_for_held_out
        self._rng = rng or random.Random()

    def generate_tests(self, skill: SkillModel) -> list[TestCase]:
        """Only called when `skill.tests` is empty — plan.md §5 stage 6:
        "No existing tests → generate candidates, present to user as its
        own approval step before they count as ground truth." P3 has no
        real approval gate (P4), so these are surfaced in the CLI report
        as `confirmed_by_user=False` rather than through an interactive
        prompt — the same deferral P1 already made for file discovery's
        confirmation table."""
        response = self._gateway.complete_structured(
            model=self._test_generator_model,
            system=_GENERATE_TESTS_SYSTEM_PROMPT,
            user=f"Skill: {skill.name}\nDescription: {skill.description}\nValid section ids: {sorted(skill.section_ids())}",
            json_schema=_GENERATE_TESTS_SCHEMA,
        )
        valid_sections = skill.section_ids()
        return [
            TestCase(
                id=f"generated-{i}",
                input=str(raw["input"]),
                covers_section=raw.get("covers_section") if raw.get("covers_section") in valid_sections else None,
                confirmed_by_user=False,
            )
            for i, raw in enumerate(response.get("tests", []))
            if isinstance(raw, dict) and raw.get("input")
        ]

    def split_held_out(self, tests: list[TestCase]) -> tuple[list[TestCase], list[TestCase]]:
        """`testing.held_out_ratio` of tests are withheld; below
        `testing.min_tests_for_held_out` there's nothing meaningful to
        hold out at all — every test stays visible and `held_out_pass`
        will be `None` (plan.md §8)."""
        if len(tests) < self._min_tests_for_held_out:
            return list(tests), []
        shuffled = list(tests)
        self._rng.shuffle(shuffled)
        held_out_count = round(len(shuffled) * self._held_out_ratio)
        return shuffled[held_out_count:], shuffled[:held_out_count]

    def run(self, old_skill: SkillModel, diff: ProposedDiff, visible: list[TestCase], held_out: list[TestCase]) -> TestResult:
        try:
            return self._score(old_skill, diff, visible, held_out)
        except HarnessError as exc:  # plan.md §5 stage 6: counted as a failure, never skipped
            return TestResult(0.0, 0.0, str(exc), False, 0.0, status="error")

    def _score(self, old_skill: SkillModel, diff: ProposedDiff, visible: list[TestCase], held_out: list[TestCase]) -> TestResult:
        if not visible and not held_out:
            return TestResult(0.0, 0.0, "no tests were generated, so nothing was compared", None, 0.0, status="error")
        new_skill = diff.apply_to(old_skill)

        visible_results = self._run_pairwise(old_skill, new_skill, visible)
        old_score = self._mean(r.old_score for r in visible_results)
        new_score = self._mean(r.new_score for r in visible_results)
        judge_notes = "; ".join(r.notes for r in visible_results if r.notes)

        held_out_pass: bool | None = None
        if held_out:
            held_out_results = self._run_pairwise(old_skill, new_skill, held_out)
            held_out_pass = self._mean(r.new_score for r in held_out_results) >= self._mean(
                r.old_score for r in held_out_results
            )

        coverage = self._coverage(diff, visible + held_out)

        return TestResult(
            old_score=old_score,
            new_score=new_score,
            judge_notes=judge_notes,
            held_out_pass=held_out_pass,
            coverage_of_touched_sections=coverage,
            samples=tuple(r.sample for r in visible_results),
            tests_run=len(visible) + len(held_out),
            tests_confirmed=bool(visible + held_out) and all(t.confirmed_by_user for t in visible + held_out),
        )

    def rerun_one(self, old_skill: SkillModel, new_skill: SkillModel, test: TestCase) -> tuple[float, float]:
        """plan.md §5 stage 8.5: "One held-out test re-run (same
        judge-call shape as stage 6)" — run against the real,
        re-ingested on-disk artifact (`new_skill`), not a scratch copy.
        Public (unlike `_run_pairwise`) because Apply, not just this
        stage, needs it."""
        [result] = self._run_pairwise(old_skill, new_skill, [test])
        return result.old_score, result.new_score

    def _run_pairwise(self, old_skill: SkillModel, new_skill: SkillModel, tests: list[TestCase]) -> list["_JudgedPair"]:
        results = []
        for test in tests:
            old_output = self._run_task(old_skill, test)
            new_output = self._run_task(new_skill, test)
            judged = self._judge(old_skill, test, old_output, new_output)
            results.append(dataclasses.replace(judged, sample=(test.input, old_output, new_output)))
        return results

    def _run_task(self, skill: SkillModel, test: TestCase) -> str:
        if self._harness is not None and self._harness.handles(skill):
            return self._harness.run(skill, test.input)
        system = "\n\n".join(f"## {s.heading or '(preamble)'}\n{s.text}" for s in skill.body_sections)
        return self._gateway.complete_text(model=self._task_runner_model, system=system, user=test.input)

    def _judge(self, skill: SkillModel, test: TestCase, old_output: str, new_output: str) -> "_JudgedPair":
        """Blind, randomly ordered (plan.md §8) — the judge is never told
        which label is old/new; the mapping back is done here, in code,
        from the random assignment this call itself made."""
        old_is_a = self._rng.random() < 0.5
        response_a, response_b = (old_output, new_output) if old_is_a else (new_output, old_output)
        response = self._gateway.complete_structured(
            model=self._judge_model,
            system=_JUDGE_SYSTEM_PROMPT,
            user=(
                f"Skill's stated goal: {skill.description}\n"
                f"Task given: {test.input}\n\n"
                f"Response A:\n{response_a}\n\n"
                f"Response B:\n{response_b}"
            ),
            json_schema=_JUDGE_SCHEMA,
        )
        try:
            score_a, score_b = (min(1.0, max(0.0, float(response[key]))) for key in ("score_a", "score_b"))
        except (KeyError, TypeError, ValueError) as exc:
            raise GatewayError(f"the judge did not return two scores: {exc}") from exc
        old_score, new_score = (score_a, score_b) if old_is_a else (score_b, score_a)
        return _JudgedPair(old_score=old_score, new_score=new_score, notes=str(response.get("notes", "")))

    @staticmethod
    def _mean(scores) -> float:
        scores = list(scores)
        return sum(scores) / len(scores) if scores else 0.0

    @staticmethod
    def _coverage(diff: ProposedDiff, tests: list[TestCase]) -> float:
        touched = set(diff.touched_sections)
        if not touched:
            return 1.0
        covered_sections = {t.covers_section for t in tests if t.covers_section}
        return len(touched & covered_sections) / len(touched)
