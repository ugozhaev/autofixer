"""Simple model routing backed by models.toml [defaults], per-project overrides, and live SQLite overrides."""
from dataclasses import dataclass, replace
from pathlib import Path
import time
import tomllib
from typing import Any, Callable

from ..core.budgets import BudgetManager
from ..core.models import BudgetPolicy, ModelPolicy
from .executor import AgenticContext, ContainerLLMProvider, NetworkConfig, SessionPausedError
from .providers import LLMProvider, ProviderResult, RejectedReply, SessionPausedInterrupt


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
    worker_fallback: tuple[str, ...] = ()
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
        raw_def_wfb = def_raw.get("worker_fallback", [])
        if isinstance(raw_def_wfb, str):
            def_wfb = (raw_def_wfb.strip(),) if raw_def_wfb.strip() else ()
        elif isinstance(raw_def_wfb, list) and all(isinstance(x, str) and x.strip() for x in raw_def_wfb):
            def_wfb = tuple(x.strip() for x in raw_def_wfb)
        else:
            raise ValueError("defaults.worker_fallback must be a tier name or list of tier names")
        raw_def_fb = def_raw.get("reviewer_fallback", [])
        if isinstance(raw_def_fb, str):
            def_fb = (raw_def_fb.strip(),) if raw_def_fb.strip() else ()
        elif isinstance(raw_def_fb, list) and all(isinstance(x, str) and x.strip() for x in raw_def_fb):
            def_fb = tuple(x.strip() for x in raw_def_fb)
        else:
            raise ValueError("defaults.reviewer_fallback must be a tier name or list of tier names")
        defaults = ModelDefaults(
            worker=str(def_raw.get("worker", "")).strip(),
            worker_fallback=def_wfb,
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
        for tname in defaults.worker_fallback:
            if tname not in tiers:
                raise ValueError(f"unknown tier {tname!r} in defaults.worker_fallback")
        for tname in defaults.reviewer_fallback:
            if tname not in tiers:
                raise ValueError(f"unknown tier {tname!r} in defaults.reviewer_fallback")
        return cls(tiers=tiers, network=network, defaults=defaults)


class ModelRouter:
    """Resolves worker/reviewer/fast tiers with live SQLite overrides and budget enforcement."""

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
        return store.get_model_override(None).get(role, "")

    def _resolve_tier(self, tier_name: str, policy: ModelPolicy, label: str = "model") -> TierSpec:
        if tier_name not in self.catalog.tiers:
            raise ValueError(f"unknown {label} tier {tier_name!r}")
        return self._apply_policy_auth(self.catalog.tiers[tier_name], policy)

    def _first_tier_name(self) -> str:
        return next(iter(self.catalog.tiers))

    def select_worker_tier(self, policy: ModelPolicy, *, attempt: int = 1, project_id: str = "") -> TierSpec:
        primary = (
            self._runtime_override("worker", project_id)
            or policy.worker
            or self.catalog.defaults.worker
            or self._first_tier_name()
        )
        if attempt >= 3:
            fallbacks = [
                t for t in (policy.worker_fallback or self.catalog.defaults.worker_fallback)
                if t and t != primary and t in self.catalog.tiers
            ]
            if fallbacks:
                chosen = fallbacks[min(attempt - 3, len(fallbacks) - 1)]
                return self._resolve_tier(chosen, policy, "worker")
        return self._resolve_tier(primary, policy, "worker")

    def select_executor_tier(self, policy: ModelPolicy, _complexity: Any = None, attempt: int = 1, *, project_id: str = "") -> TierSpec:
        return self.select_worker_tier(policy, attempt=attempt, project_id=project_id)

    def select_reviewer_tiers(self, policy: ModelPolicy, *, project_id: str = "") -> list[TierSpec]:
        primary = (
            self._runtime_override("reviewer", project_id)
            or policy.reviewer
            or self.catalog.defaults.reviewer
            or self.select_worker_tier(policy, project_id=project_id).name
        )
        fallbacks = policy.reviewer_fallback or self.catalog.defaults.reviewer_fallback
        names: list[str] = [primary]
        for item in fallbacks:
            if item and item not in names:
                names.append(item)
        return [self._resolve_tier(n, policy, "reviewer") for n in names]

    def select_reviewer_tier(self, policy: ModelPolicy, *, project_id: str = "") -> TierSpec:
        return self.select_reviewer_tiers(policy, project_id=project_id)[0]

    def select_triage_tiers(self, policy: ModelPolicy, *, project_id: str = "") -> list[TierSpec]:
        primary = (
            self._runtime_override("fast", project_id)
            or policy.fast
            or self.catalog.defaults.fast
            or self.select_worker_tier(policy, project_id=project_id).name
        )
        return [self._resolve_tier(primary, policy, "fast")]

    def select_triage_tier(self, policy: ModelPolicy, *, project_id: str = "") -> TierSpec:
        return self.select_triage_tiers(policy, project_id=project_id)[0]

    def effective_models_for_project(self, project_id: str, policy: ModelPolicy) -> dict[str, Any]:
        worker_tier = self.select_worker_tier(policy, project_id=project_id)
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
        try:
            if agentic is not None and isinstance(provider, ContainerLLMProvider):
                result = provider.structured(prompt, schema, agentic=agentic)
            else:
                result = provider.structured(prompt, schema)
        except (SessionPausedError, SessionPausedInterrupt) as exc:
            duration_ms = max(0, int(round((time.monotonic() - t0) * 1000)))
            in_tok = int(exc.input_tokens)
            out_tok = int(exc.output_tokens)
            cost = tier.estimate_cost(in_tok, out_tok)
            if self.budgets is not None and (in_tok + out_tok) > 0:
                self.budgets.record_usage(
                    project_id,
                    run_id,
                    in_tok + out_tok,
                    cost,
                    model=tier.model,
                    provider=tier.provider,
                    tier=tier.name,
                    stage=stage,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    duration_ms=duration_ms,
                )
            if isinstance(exc, SessionPausedInterrupt):
                raise SessionPausedError(
                    conversation_id=exc.conversation_id,
                    metadata={**exc.metadata, "cost_usd": cost},
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                ) from exc
            exc.metadata["cost_usd"] = cost
            raise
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
