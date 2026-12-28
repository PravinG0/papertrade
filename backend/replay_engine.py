"""Retired historical playback compatibility state.

Live trading retains its existing defensive replay checks and historic replay
trade records remain intact. No caller can start playback or load candles.
"""
from __future__ import annotations

from typing import Any, Optional

REPLAY_REMOVED_MESSAGE = "Historical Replay has been removed."


class ReplayEngine:
    _instance: Optional[ReplayEngine] = None

    def __init__(self) -> None:
        self.is_replaying = False
        self.is_paused = False
        self.owner_id = None
        self.date = ""
        self.symbol = "NIFTY"
        self.speed = 1.0
        self.candle_index = 0
        self.total_candles = 0
        self.candles: list[dict[str, Any]] = []

    @classmethod
    def get_instance(cls) -> ReplayEngine:
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def get_available_dates(self) -> list[dict[str, str]]:
        return []

    @staticmethod
    def _removed() -> dict[str, str]:
        return {"status": "ERROR", "message": REPLAY_REMOVED_MESSAGE}

    async def start_replay(self, date_str: str, symbol: str = "NIFTY", owner_id: Optional[int] = None):
        return self._removed()

    async def pause(self, owner_id: Optional[int] = None):
        return self._removed()

    async def resume(self, owner_id: Optional[int] = None):
        return self._removed()

    async def set_speed(self, speed: float, owner_id: Optional[int] = None):
        return self._removed()

    async def step_forward(self, owner_id: Optional[int] = None):
        return self._removed()

    async def step_backward(self, owner_id: Optional[int] = None):
        return self._removed()

    async def stop_replay(self, owner_id: Optional[int] = None):
        # Safe idempotent teardown retained for application shutdown.
        self.is_replaying = False
        self.is_paused = False
        self.owner_id = None
        self.candles.clear()
        self.candle_index = 0
        self.total_candles = 0
        return {"status": "SUCCESS", "message": REPLAY_REMOVED_MESSAGE, "state": self.get_state()}

    def get_current_tick(self):
        return None

    def get_state(self):
        return {
            "is_replaying": self.is_replaying,
            "is_paused": False,
            "date": "",
            "symbol": self.symbol,
            "speed": 1.0,
            "candle_index": 0,
            "total_candles": 0,
            "progress_percent": 0,
            "current_tick": None,
            "current_time": None,
            "current_spot": None,
        }


replay_engine = ReplayEngine.get_instance()
