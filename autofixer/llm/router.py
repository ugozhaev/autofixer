"""Per-project model routing, complexity tier escalation, and independent stronger reviewer."""
from dataclasses import dataclass
from pathlib import Path
import tomllib
from typing import Any, Callable

from ..core.budgets import BudgetManager
from ..core.models import BudgetPolicy, ComplexityTier, ModelPolicy
from .executor import NetworkConfig
from .providers import LLMProvider, ProviderResult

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
            tiers[name] = TierSpec(
                name=name,
                provider=str(cfg["provider"]),
                model=str(cfg["model"]),
                effort=str(cfg.get("effort", "low")),
                endpoint=str(cfg.get("endpoint", "")),
                cost_per_1k_input_usd=float(cfg.get("cost_per_1k_input_usd", 0.0)),
                cost_per_1k_output_usd=float(cfg.get("cost_per_1k_output_usd", 0.0)),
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
        return self.catalog.tiers[tier_name]

    def select_reviewer_tier(self, policy: ModelPolicy) -> TierSpec:
        if policy.reviewer not in self.catalog.tiers:
            raise ValueError(f"unknown reviewer tier {policy.reviewer!r}")
        return self.catalog.tiers[policy.reviewer]

    def select_triage_tier(self, policy: ModelPolicy) -> TierSpec:
        if policy.triage not in self.catalog.tiers:
            raise ValueError(f"unknown triage tier {policy.triage!r}")
        return self.catalog.tiers[policy.triage]

    def invoke(
        self,
        *,
        project_id: str,
        run_id: str,
        tier: TierSpec,
        budget_policy: BudgetPolicy,
        prompt: str,
        schema: dict[str, Any],
    ) -> tuple[ProviderResult, float]:
        if self.budgets is not None:
            self.budgets.check_allowed(project_id, budget_policy, run_id=run_id)
        provider = self.provider_factory(tier)
        result = provider.structured(prompt, schema)
        cost = tier.estimate_cost(result.input_tokens, result.output_tokens)
        if self.budgets is not None:
            self.budgets.record_usage(project_id, run_id, result.total_tokens, cost)
        return result, cost
