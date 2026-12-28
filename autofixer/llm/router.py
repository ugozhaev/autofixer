"""Per-project model routing, complexity tier escalation, and independent stronger reviewer."""
from dataclasses import dataclass, replace
from pathlib import Path
import time
import tomllib
from typing import Any, Callable

from ..core.budgets import BudgetManager
from ..core.models import BudgetPolicy, ComplexityTier, ModelPolicy
from .executor import AgenticContext, ContainerLLMProvider, NetworkConfig
from .providers import LLMProvider, ProviderResult, RejectedReply

COMPLEXITY_LADDER: tuple[ComplexityTier, ...] = ("low", "medium", "high")


@dataclass(frozen=True)
class TierSpec:
    name: str
    provider: str
    model: str
    effort: str = "low"
    endpoint: str = ""
    cost_per_1k_input_usd: float = 0.0
    cost_per_1k_output_usd: float = 0.0
    auth_path: str = ""

    def estimate_cost(self, input_tokens: int, output_tokens: int) -> float:
        return (input_tokens / 1000.0) * self.cost_per_1k_input_usd + (
            output_tokens / 1000.0
        ) * self.cost_per_1k_output_usd


@dataclass(frozen=True)
class ModelDefaults:
    worker: str = ""
    reviewer: str = ""
    reviewer_fallback: tuple[str, ...] = ()
    fast: str = ""


@dataclass(frozen=True)
class ModelCatalog:
    tiers: dict[str, TierSpec]
    network: NetworkConfig
    defaults: ModelDefaults = ModelDefaults()

    @classmethod
    def load(cls, path: Path) -> "ModelCatalog":
        target = Path(path)
        if target.is_symlink() or not target.is_file():
            raise ValueError(f"models catalog file required: {target}")
        raw = tomllib.loads(target.read_text(encoding="utf-8"))
        if raw.get("schema_version") != 1:
            raise ValueError(f"unsupported models schema_version: {raw.get('schema_version')!r}")
        net_raw = raw.get("network", {})
        network = NetworkConfig(
            mode=net_raw.get("mode", "direct"),
            require_vpn=bool(net_raw.get("require_vpn", False)),
            proxy_url=str(net_raw.get("proxy_url", "")),
            no_proxy=str(net_raw.get("no_proxy", "localhost,127.0.0.1")),
            vpn_service=str(net_raw.get("vpn_service", "autofixer-vpn")),
            healthcheck_url=str(net_raw.get("healthcheck_url", "")),
        )
        tiers: dict[str, TierSpec] = {}
        for name, cfg in (raw.get("tiers") or {}).items():
            raw_auth = str(cfg.get("auth_path", "")).strip()
            if raw_auth:
                expanded = Path(raw_auth).expanduser()
                if not expanded.is_absolute():
                    expanded = target.parent / expanded
                auth_path = str(expanded)
            else:
                auth_path = ""
            tiers[name] = TierSpec(
                name=name,
                provider=str(cfg["provider"]),
                model=str(cfg["model"]),
                effort=str(cfg.get("effort", "low")),
                endpoint=str(cfg.get("endpoint", "")),
                cost_per_1k_input_usd=float(cfg.get("cost_per_1k_input_usd", 0.0)),
                cost_per_1k_output_usd=float(cfg.get("cost_per_1k_output_usd", 0.0)),
                auth_path=auth_path,
            )
        if not tiers:
            raise ValueError("models catalog must define at least one tier")
        def_raw = raw.get("defaults") or {}
        if not isinstance(def_raw, dict):
            raise ValueError("models [defaults] must be a table")
        raw_def_fb = def_raw.get("reviewer_fallback", [])
        if isinstance(raw_def_fb, str):
            def_fb = (raw_def_fb.strip(),) if raw_def_fb.strip() else ()
        elif isinstance(raw_def_fb, list) and all(isinstance(x, str) and x.strip() for x in raw_def_fb):
            def_fb = tuple(x.strip() for x in raw_def_fb)
        else:
            raise ValueError("defaults.reviewer_fallback must be a tier name or list of tier names")
        defaults = ModelDefaults(
            worker=str(def_raw.get("worker", "")).strip(),
            reviewer=str(def_raw.get("reviewer", "")).strip(),
            reviewer_fallback=def_fb,
            fast=str(def_raw.get("fast", "")).strip(),
        )
        for field_name, tname in (
            ("defaults.worker", defaults.worker),
            ("defaults.reviewer", defaults.reviewer),
            ("defaults.fast", defaults.fast),
        ):
            if tname and tname not in tiers:
                raise ValueError(f"unknown tier {tname!r} in {field_name}")
        for tname in defaults.reviewer_fallback:
            if tname not in tiers:
                raise ValueError(f"unknown tier {tname!r} in defaults.reviewer_fallback")
        return cls(tiers=tiers, network=network, defaults=defaults)


class ModelRouter:
    """Selects worker/reviewer/fast tiers per project with live SQLite overrides and budget enforcement."""

    def __init__(
        self,
        catalog: ModelCatalog,
        provider_factory: Callable[[TierSpec], LLMProvider],
        *,
        budgets: BudgetManager | None = None,
        store: Any | None = None,
    ):
        self.catalog = catalog
        self.provider_factory = provider_factory
        self.budgets = budgets
        self._store = store if store is not None else getattr(budgets, "store", None)

    @staticmethod
    def _apply_policy_auth(tier: TierSpec, policy: ModelPolicy) -> TierSpec:
        override = policy.auth_path_for(provider=tier.provider, tier_name=tier.name)
        return replace(tier, auth_path=override) if override else tier

    def _runtime_override(self, role: str, project_id: str = "") -> str:
        store = self._store
        if store is None or not hasattr(store, "get_model_override"):
            return ""
        if project_id:
            proj_ov = store.get_model_override(project_id)
            if proj_ov.get(role):
                return proj_ov[role]
        glob_ov = store.get_model_override(None)
        return glob_ov.get(role, "")

    def _resolve_tier(self, tier_name: str, policy: ModelPolicy, label: str = "model") -> TierSpec:
        if tier_name not in self.catalog.tiers:
            raise ValueError(f"unknown {label} tier {tier_name!r} in project policy")
        return self._apply_policy_auth(self.catalog.tiers[tier_name], policy)

    def select_planner_tier(self, policy: ModelPolicy, *, project_id: str = "") -> TierSpec:
        ov = self._runtime_override("worker", project_id)
        if ov and ov in self.catalog.tiers:
            return self._apply_policy_auth(self.catalog.tiers[ov], policy)
        if policy.worker and policy.worker in self.catalog.tiers:
            return self._apply_policy_auth(self.catalog.tiers[policy.worker], policy)
        if policy.planner and policy.planner in self.catalog.tiers:
            return self._apply_policy_auth(self.catalog.tiers[policy.planner], policy)
        return self.select_executor_tier(policy, "low", 1, project_id=project_id)

    def select_executor_tier(
        self,
        policy: ModelPolicy,
        complexity: ComplexityTier,
        attempt: int,
        *,
        project_id: str = "",
    ) -> TierSpec:
        # 1. Live runtime override (project -> global)
        ov = self._runtime_override("worker", project_id)
        if ov and ov in self.catalog.tiers:
            return self._apply_policy_auth(self.catalog.tiers[ov], policy)
        # 2. Explicit single reliable worker in profile
        if policy.worker:
            return self._resolve_tier(policy.worker, policy, "worker")
        # 3. Legacy explicit complexity ladder if profile explicitly set low/medium/high or catalog has no default worker
        has_legacy_explicit = any(f in policy.explicit_fields for f in ("low", "medium", "high"))
        if not has_legacy_explicit and self.catalog.defaults.worker:
            return self._resolve_tier(self.catalog.defaults.worker, policy, "worker")
        start_idx = COMPLEXITY_LADDER.index(complexity)
        if policy.escalation and attempt > 1:
            idx = min(len(COMPLEXITY_LADDER) - 1, start_idx + (attempt - 1))
        else:
            idx = start_idx
        tier_name = getattr(policy, COMPLEXITY_LADDER[idx])
        return self._resolve_tier(tier_name, policy, "model")

    def select_reviewer_tiers(self, policy: ModelPolicy, *, project_id: str = "") -> list[TierSpec]:
        ov = self._runtime_override("reviewer", project_id)
        if ov and ov in self.catalog.tiers:
            primary = ov
        elif "reviewer" in policy.explicit_fields or not self.catalog.defaults.reviewer:
            primary = policy.reviewer
        else:
            primary = self.catalog.defaults.reviewer
        fallbacks = policy.reviewer_fallback or self.catalog.defaults.reviewer_fallback
        names: list[str] = [primary]
        for item in fallbacks:
            if item and item not in names:
                names.append(item)
        tiers: list[TierSpec] = []
        for name in names:
            if name not in self.catalog.tiers:
                raise ValueError(f"unknown reviewer tier {name!r}")
            tiers.append(self._apply_policy_auth(self.catalog.tiers[name], policy))
        return tiers

    def select_reviewer_tier(self, policy: ModelPolicy, *, project_id: str = "") -> TierSpec:
        return self.select_reviewer_tiers(policy, project_id=project_id)[0]

    def select_triage_tiers(self, policy: ModelPolicy, *, project_id: str = "") -> list[TierSpec]:
        ov = self._runtime_override("fast", project_id)
        if ov and ov in self.catalog.tiers:
            primary = ov
        elif policy.fast:
            primary = policy.fast
        elif "triage" in policy.explicit_fields or not self.catalog.defaults.fast:
            primary = policy.triage
        else:
            primary = self.catalog.defaults.fast
        names: list[str] = [primary]
        if policy.escalation:
            for item in policy.triage_escalation:
                if item and item not in names:
                    names.append(item)
        tiers: list[TierSpec] = []
        for name in names:
            if name not in self.catalog.tiers:
                raise ValueError(f"unknown triage tier {name!r}")
            tiers.append(self._apply_policy_auth(self.catalog.tiers[name], policy))
        return tiers

    def select_triage_tier(self, policy: ModelPolicy, *, project_id: str = "") -> TierSpec:
        return self.select_triage_tiers(policy, project_id=project_id)[0]

    def effective_models_for_project(self, project_id: str, policy: ModelPolicy) -> dict[str, Any]:
        worker_tier = self.select_executor_tier(policy, "medium", 1, project_id=project_id)
        reviewer_tier = self.select_reviewer_tier(policy, project_id=project_id)
        fast_tier = self.select_triage_tier(policy, project_id=project_id)
        proj_ov = self._store.get_model_override(project_id) if self._store and hasattr(self._store, "get_model_override") else {}
        return {
            "worker": worker_tier.name,
            "worker_model": worker_tier.model,
            "reviewer": reviewer_tier.name,
            "reviewer_model": reviewer_tier.model,
            "fast": fast_tier.name,
            "fast_model": fast_tier.model,
            "override": proj_ov,
        }

    def invoke_triage(
        self,
        *,
        policy: ModelPolicy,
        project_id: str,
        run_id: str,
        budget_policy: BudgetPolicy,
        prompt: str,
        schema: dict[str, Any],
        parse: Callable[[ProviderResult, float], tuple[bool, Any]],
        allow_project_paused: bool = False,
        stage: str = "triage",
    ) -> Any:
        """Run triage across `triage` + `triage_escalation`, escalating on failure or unaccepted result."""
        tiers = self.select_triage_tiers(policy, project_id=project_id)
        last_value: Any = None
        has_value = False
        last_error: Exception | None = None
        for tier in tiers:
            try:
                res, cost = self.invoke(
                    project_id=project_id,
                    run_id=run_id,
                    tier=tier,
                    budget_policy=budget_policy,
                    prompt=prompt,
                    schema=schema,
                    allow_project_paused=allow_project_paused,
                    stage=stage,
                )
                accepted, value = parse(res, cost)
            except (RejectedReply, ValueError, OSError) as exc:
                last_error = exc
                continue
            last_value = value
            has_value = True
            if accepted:
                return value
        if has_value:
            return last_value
        assert last_error is not None
        raise last_error

    def invoke(
        self,
        *,
        project_id: str,
        run_id: str,
        tier: TierSpec,
        budget_policy: BudgetPolicy,
        prompt: str,
        schema: dict[str, Any],
        allow_project_paused: bool = False,
        agentic: AgenticContext | None = None,
        stage: str = "",
    ) -> tuple[ProviderResult, float]:
        if self.budgets is not None:
            self.budgets.check_allowed(
                project_id,
                budget_policy,
                run_id=run_id,
                allow_project_paused=allow_project_paused,
            )
        provider = self.provider_factory(tier)
        t0 = time.monotonic()
        if agentic is not None and isinstance(provider, ContainerLLMProvider):
            result = provider.structured(prompt, schema, agentic=agentic)
        else:
            result = provider.structured(prompt, schema)
        duration_ms = max(0, int(round((time.monotonic() - t0) * 1000)))
        cost = tier.estimate_cost(result.input_tokens, result.output_tokens)
        if self.budgets is not None:
            self.budgets.record_usage(
                project_id,
                run_id,
                result.total_tokens,
                cost,
                model=tier.model,
                provider=tier.provider,
                tier=tier.name,
                stage=stage,
                input_tokens=result.input_tokens,
                output_tokens=result.output_tokens,
                duration_ms=duration_ms,
            )
        return result, cost
