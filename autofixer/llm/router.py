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
class ModelCatalog:
    tiers: dict[str, TierSpec]
    network: NetworkConfig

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
        return cls(tiers=tiers, network=network)


class ModelRouter:
    """Selects executor/reviewer/triage tiers per project with budget enforcement and escalation."""

    def __init__(
        self,
        catalog: ModelCatalog,
        provider_factory: Callable[[TierSpec], LLMProvider],
        *,
        budgets: BudgetManager | None = None,
    ):
        self.catalog = catalog
        self.provider_factory = provider_factory
        self.budgets = budgets

    @staticmethod
    def _apply_policy_auth(tier: TierSpec, policy: ModelPolicy) -> TierSpec:
        override = policy.auth_path_for(provider=tier.provider, tier_name=tier.name)
        return replace(tier, auth_path=override) if override else tier

    def select_planner_tier(self, policy: ModelPolicy) -> TierSpec:
        if policy.planner and policy.planner in self.catalog.tiers:
            return self._apply_policy_auth(self.catalog.tiers[policy.planner], policy)
        return self.select_executor_tier(policy, "low", 1)

    def select_executor_tier(
        self,
        policy: ModelPolicy,
        complexity: ComplexityTier,
        attempt: int,
    ) -> TierSpec:
        start_idx = COMPLEXITY_LADDER.index(complexity)
        if policy.escalation and attempt > 1:
            idx = min(len(COMPLEXITY_LADDER) - 1, start_idx + (attempt - 1))
        else:
            idx = start_idx
        tier_name = getattr(policy, COMPLEXITY_LADDER[idx])
        if tier_name not in self.catalog.tiers:
            raise ValueError(f"unknown model tier {tier_name!r} in project policy")
        return self._apply_policy_auth(self.catalog.tiers[tier_name], policy)

    def select_reviewer_tiers(self, policy: ModelPolicy) -> list[TierSpec]:
        names: list[str] = [policy.reviewer]
        for item in policy.reviewer_fallback:
            if item and item not in names:
                names.append(item)
        tiers: list[TierSpec] = []
        for name in names:
            if name not in self.catalog.tiers:
                raise ValueError(f"unknown reviewer tier {name!r}")
            tiers.append(self._apply_policy_auth(self.catalog.tiers[name], policy))
        return tiers

    def select_reviewer_tier(self, policy: ModelPolicy) -> TierSpec:
        return self.select_reviewer_tiers(policy)[0]

    def select_triage_tiers(self, policy: ModelPolicy) -> list[TierSpec]:
        names: list[str] = [policy.triage]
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

    def select_triage_tier(self, policy: ModelPolicy) -> TierSpec:
        return self.select_triage_tiers(policy)[0]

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
        tiers = self.select_triage_tiers(policy)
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
