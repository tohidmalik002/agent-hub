"""Automatic guards: hop cap and loop detection per chain.

State is stored as ``hop`` events in the hub database, so a restart does not reset it.
Each hop event's data is ``{"chain": chain_id, "frm": frm, "to": to, "artifact": artifact}``.
"""
from __future__ import annotations

from typing import Any

from hub.db import Db

_PAGE = 200


class Guards:
    """Enforce the per-chain hop cap and detect agents bouncing without progress."""

    def __init__(self, db: Db, hop_cap: int = 5) -> None:
        if hop_cap < 0:
            raise ValueError(f"hop_cap must be >= 0, got {hop_cap}")
        self.db = db
        self.hop_cap = hop_cap

    def _hop_data(self, chain_id: str) -> list[dict[str, Any]]:
        """Return the data dicts of all hop events for ``chain_id``, oldest first."""
        hops: list[dict[str, Any]] = []
        since_id = 0
        while True:
            batch = self.db.events(since_id=since_id, kind="hop", limit=_PAGE)
            if not batch:
                break
            for event in batch:
                if event.data.get("chain") == chain_id:
                    hops.append(event.data)
            since_id = batch[-1].id
            if len(batch) < _PAGE:
                break
        return hops

    def check_hop(self, chain_id: str, reset_by: str | None = None) -> bool:
        """True while the chain has made fewer than ``hop_cap`` agent-to-agent hops.

        With ``reset_by`` (e.g. "pm"), only hops after that persona last sent or received one count: the
        chain's owner stepping in starts a fresh budget, so the cap stops runaway agent chatter, not a PM
        steering a normal coder → tester → reviewer flow."""
        hops = self._hop_data(chain_id)
        if reset_by is not None:
            owner = reset_by.lower()
            last = max((i for i, h in enumerate(hops)
                        if owner in (str(h.get("frm", "")).lower(), str(h.get("to", "")).lower())), default=-1)
            hops = hops[last + 1:]
        return len(hops) < self.hop_cap

    def record_hop(self, chain_id: str, frm: str, to: str, artifact: str | None) -> None:
        """Append one agent-to-agent hop of ``chain_id`` to the event log."""
        self.db.log("hop", chain=chain_id, frm=frm, to=to, artifact=artifact)

    def loop_detected(self, chain_id: str) -> bool:
        """True when the same pair bounced 3+ consecutive hops introducing no new artifact."""
        seen: set[str] = set()
        run_pair: tuple[str, str] | None = None
        run_len = 0
        for data in self._hop_data(chain_id):
            artifact = data.get("artifact")
            is_new = artifact is not None and artifact not in seen
            if artifact is not None:
                seen.add(artifact)
            frm = str(data.get("frm", ""))
            to = str(data.get("to", ""))
            pair = tuple(sorted((frm, to)))
            if is_new:
                # Progress: this hop delivered something new, so the bounce starts over.
                run_pair, run_len = None, 0
            elif pair == run_pair:
                run_len += 1
            else:
                run_pair, run_len = pair, 1
        return run_pair is not None and run_len >= 3
