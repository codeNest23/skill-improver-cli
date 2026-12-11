"""Loads and validates .skillimprover/config.yaml (plan.md §11)."""

from __future__ import annotations

import os
from pathlib import Path

import yaml

from skillimprover.providers import PROVIDERS

_DEFAULT_CONFIG_PATH = Path(__file__).parent / "config.default.yaml"


def _deep_merge(base: dict, override: dict) -> dict:
    merged = dict(base)
    for key, value in override.items():
        if value is None and merged.get(key) is not None:
            continue  # "key:" with nothing after it keeps the default
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _check_types(value, default, source: Path, where: str = "") -> None:
    """A value of the wrong type must stop the run: `exclude_paths: private`
    would otherwise be read letter by letter and exclude nothing."""
    if isinstance(default, dict):
        ok, wanted = isinstance(value, dict), "a mapping"
    elif isinstance(default, list):
        ok, wanted = isinstance(value, list) and all(isinstance(v, str) for v in value), "a list of text values"
    elif isinstance(default, bool):
        ok, wanted = isinstance(value, bool), "true or false"
    elif isinstance(default, (int, float)):
        ok, wanted = isinstance(value, (int, float)) and not isinstance(value, bool), "a number"
    elif isinstance(default, str):
        ok, wanted = isinstance(value, str), "text"
    else:
        return  # null by default: optional, checked where it is used
    if not ok:
        raise SystemExit(f"{source}: {where or 'the file'} should be {wanted}")
    if isinstance(default, dict):
        for key, expected in default.items():
            _check_types(value[key], expected, source, f"{where}.{key}" if where else key)


def _select_models(data: dict, overrides: dict) -> None:
    """Environment (or the CLI flags, which set it) beats the project file.
    The packaged model names are Claude's, so another provider gets its own."""
    llm = data["llm"]
    llm["provider"] = os.environ.get("SKILLIMP_PROVIDER") or llm["provider"]
    llm["model"] = os.environ.get("SKILLIMP_MODEL") or llm["model"]
    llm["base_url"] = os.environ.get("SKILLIMP_BASE_URL") or llm["base_url"]
    provider = PROVIDERS.get(llm["provider"])
    if provider is None:
        raise SystemExit(f"unknown llm.provider {llm['provider']!r}; choose one of: {', '.join(PROVIDERS)}")
    for role in data["models"]:
        if llm["model"]:
            data["models"][role] = llm["model"]
        elif llm["provider"] != "anthropic" and role not in (overrides.get("models") or {}):
            stronger = llm["provider"] == "claude-code" and role != "writer"
            data["models"][role] = "opus" if stronger else provider.model


class Config:
    """Validated, merged configuration: the packaged `config.default.yaml`
    with the project's own `.skillimprover/config.yaml` (if present)
    merged on top (plan.md §11). Exposes typed accessors only for what
    P1 actually uses; everything else is reachable via `.raw` until a
    later phase needs typed access to it — a full dataclass tree mirroring
    every section now would model config no stage reads yet."""

    def __init__(self, data: dict):
        self._data = data

    @property
    def raw(self) -> dict:
        return self._data

    def get(self, section: str, key: str):
        return self._data[section][key]

    @property
    def discovery_scan_paths(self) -> list[str]:
        return self._data["discovery"]["scan_paths"]

    @property
    def discovery_include(self) -> list[str]:
        return self._data["discovery"]["include"]

    @property
    def discovery_exclude(self) -> list[str]:
        return self._data["discovery"]["exclude"]

    @property
    def api_key_env(self) -> str:
        return self._data["api_key_env"]

    @property
    def writer_model(self) -> str:
        return self._data["models"]["writer"]

    @property
    def gateway_max_retries(self) -> int:
        return self._data["gateway"]["max_retries"]

    @property
    def gateway_base_backoff_seconds(self) -> float:
        return self._data["gateway"]["base_backoff_seconds"]

    @property
    def gateway_max_backoff_seconds(self) -> float:
        return self._data["gateway"]["max_backoff_seconds"]

    @property
    def research_trusted_domains(self) -> dict[str, list[str]]:
        return self._data["research"]["trusted_domains"]

    @property
    def research_max_sources_per_finding(self) -> int:
        return self._data["research"]["max_sources_per_finding"]

    @property
    def judge_model(self) -> str:
        return self._data["models"]["judge"]

    @property
    def test_generator_model(self) -> str:
        return self._data["models"]["test_generator"]

    @property
    def testing_held_out_ratio(self) -> float:
        return self._data["testing"]["held_out_ratio"]

    @property
    def testing_min_tests_for_held_out(self) -> int:
        return self._data["testing"]["min_tests_for_held_out"]

    @property
    def quality_guards_max_diff_lines_per_change(self) -> int:
        return self._data["quality_guards"]["max_diff_lines_per_change"]

    @property
    def quality_guards_max_diff_lines_per_change_structural(self) -> int:
        return self._data["quality_guards"]["max_diff_lines_per_change_structural"]

    @property
    def quality_guards_section_scope_slack_lines(self) -> int:
        return self._data["quality_guards"]["section_scope_slack_lines"]

    @property
    def quality_guards_max_propose_test_iterations(self) -> int:
        return self._data["quality_guards"]["max_propose_test_iterations"]

    @property
    def budgets_max_tokens_per_run(self) -> int:
        return self._data["budgets"]["max_tokens_per_run"]

    @property
    def budgets_max_searches_per_run(self) -> int:
        return self._data["budgets"]["max_searches_per_run"]

    @property
    def triggers_watch_releases_for(self) -> list[str]:
        return self._data["triggers"]["watch_releases_for"]

    @property
    def horizon_scan_enabled(self) -> bool:
        return self._data["horizon_scan"]["enabled"]

    @property
    def horizon_scan_max_searches_per_skill(self) -> int:
        return self._data["horizon_scan"]["max_searches_per_skill"]

    @property
    def version_intelligence_enabled(self) -> bool:
        return self._data["version_intelligence"]["enabled"]

    @property
    def version_intelligence_min_latest_age_days(self) -> int:
        return self._data["version_intelligence"]["min_latest_age_days"]

    @property
    def knowledge_repository_path(self) -> str:
        return self._data["knowledge_repository"]["path"]

    @property
    def knowledge_repository_ttl_days(self) -> int:
        return self._data["knowledge_repository"]["ttl_days"]

    @property
    def knowledge_repository_soft_revalidate_at_pct(self) -> float:
        return self._data["knowledge_repository"]["soft_revalidate_at_pct"]

    @property
    def knowledge_repository_min_corroborating_sources(self) -> int:
        return self._data["knowledge_repository"]["min_corroborating_sources"]

    @property
    def quality_guards_evidence_tier_floor_low(self) -> str:
        return self._data["quality_guards"]["evidence_tier_floor_by_risk"]["low"]


    @property
    def horizon_scan_cadence_days(self) -> int:
        return self._data["horizon_scan"]["cadence_days"]

    @property
    def feedback_manual_command(self) -> bool:
        return self._data["feedback"]["manual_command"]

    @property
    def feedback_automated_local_signals(self) -> bool:
        return self._data["feedback"]["automated_local_signals"]

    @property
    def feedback_min_occurrences(self) -> int:
        return self._data["feedback"]["min_occurrences"]

    @property
    def feedback_window_days(self) -> int:
        return self._data["feedback"]["window_days"]

    @property
    def triggers_security_watch(self) -> bool:
        return self._data["triggers"]["security_watch"]

    @property
    def triggers_security_watch_check_hours(self) -> float:
        return self._data["triggers"]["security_watch_check_hours"]

    @property
    def concurrency_lock_wait_timeout_minutes(self) -> float:
        return self._data["concurrency"]["lock_wait_timeout_minutes"]

    @property
    def quality_guards_min_evidence_per_opportunity_finding(self) -> int:
        return self._data["quality_guards"]["min_evidence_per_opportunity_finding"]


class ConfigLoader:
    """Loading/merging is a separate responsibility from reading config
    values (SRP) — this class produces a Config; Config never touches
    the filesystem itself."""

    def __init__(self, default_config_path: Path = _DEFAULT_CONFIG_PATH):
        self._default_config_path = default_config_path

    def load(self, project_root: Path) -> Config:
        defaults = self._read_yaml(self._default_config_path)
        project_config_path = project_root / ".skillimprover" / "config.yaml"
        overrides = self._read_yaml(project_config_path) if project_config_path.is_file() else {}
        data = _deep_merge(defaults, overrides)
        _check_types(data, defaults, project_config_path)
        _select_models(data, overrides)
        return Config(data)

    @staticmethod
    def _read_yaml(path: Path) -> dict:
        with path.open(encoding="utf-8") as handle:
            data = yaml.safe_load(handle)
        if data is not None and not isinstance(data, dict):
            raise SystemExit(f"{path}: should be a mapping of settings")
        return data or {}
