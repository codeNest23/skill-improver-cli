"""Run-level budget enforcement (plan.md §7's "hard stops":
`budgets.max_tokens_per_run` / `budgets.max_searches_per_run`, §12 P6's
acceptance step: "a budget-exceeded run fails cleanly with no partial
writes").

plan.md §11's file-tree comment files this under `gateway.py` itself
("thin wrapper... model ids, retries, budget accounting"). It lives in
its own module instead, as a decorator around `ModelGateway`
(dependency inversion, same shape as `ZipAdapter`/`GithubAdapter`'s
decorator pattern) rather than logic duplicated inside
`AnthropicGateway` — so the same enforcement applies uniformly to any
gateway implementation, including `FakeGateway` in tests, without
`AnthropicGateway` needing to know budgets exist at all. A new file
beyond §11's literal list, same precedent as `models.py`/`git_utils.py`/
`signing.py`.

**Why this is an estimate, stated plainly rather than implied:**
`ModelGateway.complete_structured`/`complete_text` (gateway.py) return
only a parsed dict/str — real per-call token usage lives on the
Anthropic SDK's `Message.usage` object, which the ABC never exposes to
callers, and `FakeGateway` (tests/fakes.py) never calls a real model at
all, so it has no usage to report either. Changing the ABC's return
shape to carry real usage would ripple through every stage and test
built across P1-P5. Instead, `BudgetTrackingGateway` wraps any
`ModelGateway` and estimates cost *before* each call — `(len(system) +
len(user)) // 4` for input, plus a fixed reservation equal to
`AnthropicGateway`'s own hardcoded `max_tokens=4096` for the worst-case
output, and `max_search_uses` (the cap passed to the call, not the
count of searches actually performed) when `enable_web_search=True`.
Every one of these is a deliberate over-estimate: the budget can run
out a little *earlier* than a real token count would allow, never
later. That asymmetry is what makes "nothing is left half-applied"
actually hold — the check happens before the call, with a reservation
that can only be pessimistic, never optimistic.
"""

from __future__ import annotations

from skillimprover.gateway import ModelGateway


class BudgetExceededError(Exception):
    """Raised before a model call would push the run over
    `budgets.max_tokens_per_run` or `budgets.max_searches_per_run` — the
    call is never made at all once this fires (plan.md §7: "nothing is
    left half-applied")."""


class RunBudget:
    """One run's worth of token/search allowance — constructed fresh per
    CLI invocation (`max_tokens_per_run`/`max_searches_per_run` are
    explicitly *per run*, not persisted across invocations)."""

    def __init__(self, max_tokens: int, max_searches: int):
        self.max_tokens = max_tokens
        self.max_searches = max_searches
        self.tokens_used = 0
        self.searches_used = 0
        self._exhausted = False

    @property
    def is_exhausted(self) -> bool:
        return self._exhausted

    def ensure_available(self, estimated_tokens: int, estimated_searches: int = 0) -> None:
        if self.tokens_used + estimated_tokens > self.max_tokens:
            self._exhausted = True
            raise BudgetExceededError(
                f"estimated {estimated_tokens} more tokens would exceed budgets.max_tokens_per_run "
                f"({self.tokens_used}/{self.max_tokens} already used)"
            )
        if self.searches_used + estimated_searches > self.max_searches:
            self._exhausted = True
            raise BudgetExceededError(
                f"estimated {estimated_searches} more searches would exceed budgets.max_searches_per_run "
                f"({self.searches_used}/{self.max_searches} already used)"
            )

    def charge(self, tokens: int, searches: int = 0) -> None:
        self.tokens_used += tokens
        self.searches_used += searches


class BudgetTrackingGateway(ModelGateway):
    """Decorator around any `ModelGateway` (dependency inversion, same
    shape as `ZipAdapter`/`GithubAdapter`'s decorator pattern) — the
    inner gateway never needs to know a budget exists."""

    _ASSUMED_OUTPUT_TOKENS = 8192  # mirrors AnthropicGateway's own hardcoded max_tokens cap
    _CHARS_PER_TOKEN_ESTIMATE = 4

    def __init__(self, inner: ModelGateway, budget: RunBudget):
        self._inner = inner
        self._budget = budget

    @property
    def budget(self) -> RunBudget:
        return self._budget

    @property
    def supports_web_search(self) -> bool:
        return self._inner.supports_web_search

    def complete_structured(
        self,
        *,
        model: str,
        system: str,
        user: str,
        json_schema: dict,
        enable_web_search: bool = False,
        max_search_uses: int = 5,
    ) -> dict:
        estimated_tokens = self._estimate_tokens(system, user)
        estimated_searches = max_search_uses if enable_web_search else 0
        self._budget.ensure_available(estimated_tokens, estimated_searches)
        self._budget.charge(estimated_tokens, estimated_searches)  # first: a failed call still costs money
        return self._inner.complete_structured(
            model=model,
            system=system,
            user=user,
            json_schema=json_schema,
            enable_web_search=enable_web_search,
            max_search_uses=max_search_uses,
        )

    def complete_text(self, *, model: str, system: str, user: str) -> str:
        estimated_tokens = self._estimate_tokens(system, user)
        self._budget.ensure_available(estimated_tokens)
        self._budget.charge(estimated_tokens)
        return self._inner.complete_text(model=model, system=system, user=user)

    @classmethod
    def _estimate_tokens(cls, system: str, user: str) -> int:
        return (len(system) + len(user)) // cls._CHARS_PER_TOKEN_ESTIMATE + cls._ASSUMED_OUTPUT_TOKENS
