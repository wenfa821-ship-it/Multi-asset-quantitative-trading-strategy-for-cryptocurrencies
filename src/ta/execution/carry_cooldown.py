"""Persistent re-entry cooldowns for carry pairs stopped by the loss guard."""

from __future__ import annotations

import json
import os
from pathlib import Path

LOSS_GUARD_COOLDOWN_MS = 2 * 60 * 60 * 1000


class CarryGuardCooldownStore:
    """Remember per-symbol cooldowns across runner restarts."""

    def __init__(
        self,
        path: str | Path,
        *,
        duration_ms: int = LOSS_GUARD_COOLDOWN_MS,
    ) -> None:
        self.path = Path(path)
        self.duration_ms = max(0, int(duration_ms))
        self._until: dict[str, int] = {}

    def load(self, now_ms: int) -> None:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            payload = {}
        now_ms = int(now_ms)
        restored: dict[str, int] = {}
        if isinstance(payload, dict):
            for symbol, value in payload.items():
                try:
                    until = int(value)
                except (TypeError, ValueError):
                    continue
                if until > now_ms:
                    restored[str(symbol)] = until
        self._until = restored

    def active_until(self, symbol: str, now_ms: int) -> int:
        until = int(self._until.get(str(symbol), 0) or 0)
        if until <= int(now_ms):
            self._until.pop(str(symbol), None)
            return 0
        return until

    def remaining_ms(self, symbol: str, now_ms: int) -> int:
        until = self.active_until(symbol, now_ms)
        return max(0, until - int(now_ms))

    def record_loss_guard(self, symbol: str, now_ms: int) -> int:
        now_ms = int(now_ms)
        until = now_ms + self.duration_ms
        self._until[str(symbol)] = until
        self._save(now_ms)
        return until

    def _save(self, now_ms: int) -> None:
        self._until = {
            symbol: until for symbol, until in self._until.items() if until > now_ms
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(json.dumps(self._until, indent=1), encoding="utf-8")
        os.replace(temporary, self.path)
