"""Model catalog (models.yml) and route selection (routing.yml)."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable

import yaml

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"


class NoRoute(LookupError):
    """No route fits the request; the caller queues the task and pings #needs-you."""


@dataclass(frozen=True)
class Route:
    id: str
    harness: str
    provider: str
    model: str
    family: str
    tags: frozenset[str]
    cost: str = "unknown"


@dataclass
class Catalog:
    routes: dict[str, Route]
    preference: list[str]
    routing: dict = field(default_factory=dict)

    @classmethod
    def load(cls, models: Path | None = None, routing: Path | None = None) -> "Catalog":
        models = models or CONFIG_DIR / "models.yml"
        routing = routing or CONFIG_DIR / "routing.yml"
        data = yaml.safe_load(models.read_text(encoding="utf-8")) or {}
        routes: dict[str, Route] = {}
        for r in data.get("routes", []):
            route = Route(
                id=r["id"], harness=r["harness"], provider=r["provider"], model=r["model"],
                family=r["family"], tags=frozenset(r.get("tags", [])), cost=str(r.get("cost", "unknown")),
            )
            if route.id in routes:
                raise ValueError(f"duplicate route id: {route.id}")
            routes[route.id] = route
        preference = list(data.get("preference", []))
        unknown = [p for p in preference if p not in routes]
        if unknown:
            raise ValueError(f"preference names unknown routes: {unknown}")
        # Routes left out of `preference` still count, after the preferred ones.
        preference += [rid for rid in routes if rid not in preference]
        rules = yaml.safe_load(routing.read_text(encoding="utf-8")) if routing.exists() else {}
        return cls(routes=routes, preference=preference, routing=rules or {})

    def select(
        self,
        needs: Iterable[str] = (),
        *,
        harness: str | None = None,
        model: str | None = None,
        exclude_families: Iterable[str] = (),
        available: Iterable[str] | None = None,
        over_limit: Iterable[str] = (),
    ) -> Route:
        """First preferred route that fits.

        needs: every tag must be on the route. harness/model: explicit request (task > project > group).
        exclude_families: reviewer diversity. available: route ids on an online node (None = all).
        over_limit: providers or route ids over their usage limit right now.
        """
        needs = set(needs)
        excluded = set(exclude_families)
        avail = None if available is None else set(available)
        limited = set(over_limit)
        for rid in self.preference:
            r = self.routes[rid]
            if not needs <= r.tags:
                continue
            if harness and r.harness != harness:
                continue
            if model and model not in (r.model, r.id):
                continue
            if r.family in excluded:
                continue
            if avail is not None and rid not in avail:
                continue
            if rid in limited or r.provider in limited:
                continue
            return r
        raise NoRoute(
            f"no route for needs={sorted(needs)} harness={harness} model={model} "
            f"exclude_families={sorted(excluded)}"
        )
