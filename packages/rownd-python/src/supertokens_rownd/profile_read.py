from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Awaitable, Callable, Literal, TypeVar, cast

from .constants import PLUGIN_VERSION
from .logger import log_debug
from .telemetry.create_telemetry_client import record_profile_read
from .types import JsonDict, RowndPluginConfig, RowndTelemetryClient

ReadKind = Literal["user", "mapping", "metadata", "sessionList", "sessionDetail"]
T = TypeVar("T")


def _retrieve_read_exception(task: asyncio.Task[object]) -> None:
    if not task.cancelled():
        task.exception()


class ProfileReadOperation:
    """Deduplicate SDK reads within a single profile assembly."""

    def __init__(self) -> None:
        self.id = str(uuid.uuid4())
        self._started_at = time.perf_counter()
        self._counts = {"user": 0, "mapping": 0, "metadata": 0, "sessionList": 0, "sessionDetail": 0}
        self._reads: dict[tuple[ReadKind, str | tuple[str, ...]], asyncio.Task[object]] = {}

    async def read(
        self, kind: ReadKind, key: str | tuple[str, ...], load: Callable[[], Awaitable[T]]
    ) -> T:
        cache_key = (kind, key)
        task = self._reads.get(cache_key)
        if task is None:
            async def run() -> T:
                return await load()

            self._counts[kind] += 1
            task = asyncio.create_task(run())
            task.add_done_callback(_retrieve_read_exception)
            self._reads[cache_key] = task
        return cast(T, await task)

    def finish(
        self,
        include_activity: bool,
        config: RowndPluginConfig | None,
        client: RowndTelemetryClient | None,
        failed: bool,
    ) -> None:
        for task in self._reads.values():
            if not task.done():
                task.cancel()
        self._reads.clear()
        outcome = "error" if failed else "success"
        event: JsonDict = {
            "operation": "profile_read",
            "requestId": self.id,
            "pluginVersion": PLUGIN_VERSION,
            "durationMs": (time.perf_counter() - self._started_at) * 1000,
            "stage": "profile_assembly",
            "eventType": "terminal",
            "profileMode": "active-sessions" if include_activity else "profile",
            "profileConfig": "dynamic" if config is not None and config.resolve_config else "static",
            "profileFallbackReason": "none" if include_activity else "activity_not_requested",
            "sdkCalls": {key: count for key, count in self._counts.items()},
            "outcome": outcome,
            "result": outcome,
        }
        if failed:
            event["error"] = {"message": "Profile read failed"}
        if config is not None:
            log_debug(config, json.dumps(event))
        if client is not None:
            record_profile_read(client, event)
