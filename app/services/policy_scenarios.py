"""Opt-in synthetic scenarios and paired, read-only simulation."""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.services.reply_simulator import simulate_snapshot
from app.storage.models import ChannelBinding, ChatBinding


class Scenario(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=60)
    kind: Literal["private", "chat", "channel"]
    binding_id: int = Field(default=0, ge=0, le=2_147_483_647)
    incoming: str = Field(default="", max_length=4096)
    reply_to_me: bool = False
    at: str | None = Field(default=None, max_length=48)

    @model_validator(mode="after")
    def consistent(self):
        if not self.name.isprintable():
            raise ValueError("Invalid name")
        if (self.kind == "private") != (self.binding_id == 0):
            raise ValueError("Invalid target")
        needs_text = self.kind != "channel"
        if needs_text != bool(self.incoming) or "\x00" in self.incoming:
            raise ValueError("Invalid example")
        if self.reply_to_me and self.kind != "chat":
            raise ValueError("Only groups can have an explicit reply")
        if self.at is not None and datetime.fromisoformat(self.at).tzinfo is None:
            raise ValueError("Expected timezone offset")
        return self


async def validate_cases(db, aid: int, cases) -> list[Scenario]:
    if not isinstance(cases, list) or not 1 <= len(cases) <= 20:
        raise ValueError("В наборе должно быть от 1 до 20 вымышленных примеров.")
    checked = []
    for index, raw in enumerate(cases, 1):
        try:
            case = Scenario.model_validate(raw)
        except ValidationError:
            raise ValueError(
                f"Пример №{index}. Проверьте название, тип, текст, привязку и время с часовым поясом."
            ) from None
        if case.kind != "private":
            model = ChannelBinding if case.kind == "channel" else ChatBinding
            binding = await db.get(model, case.binding_id)
            if not binding or binding.account_id != aid:
                raise ValueError(f"Пример №{index}. Привязка не найдена у этого аккаунта.")
            if case.reply_to_me and binding.chat_id >= 0:
                raise ValueError(f"Пример №{index}. Ответ на сообщение доступен только для группы.")
        checked.append(case)
    return checked


class _TimerSnapshot:
    """Expose just the read methods. Compare both variants against the same TTLs."""

    def __init__(self, redis):
        self.redis = redis
        self.cache = {}
        self.unavailable = False

    async def _read(self, command, key):
        pair = command, key
        if pair not in self.cache:
            if self.unavailable:
                raise ConnectionError("Redis unavailable during comparison")
            try:
                self.cache[pair] = await getattr(self.redis, command)(key)
            except (Exception, asyncio.CancelledError):
                # Avoid one timeout per case on an unavailable Redis server.
                self.unavailable = True
                raise
        return self.cache[pair]

    async def exists(self, key):
        return await self._read("exists", key)

    async def ttl(self, key):
        return await self._read("ttl", key)


async def compare_cases(db, redis, account, before, after, cases, *, encrypted_present_only):
    # Avoid mutating an ORM object even temporarily. A read could trigger autoflush.
    fixed = {
        key: getattr(account, key)
        for key in (
            "id",
            "enabled",
            "manual_pause",
            "username",
            "ai_enabled",
            "ai_agent_id",
            "learning_status",
        )
    }
    source = SimpleNamespace(**fixed, **before)
    proposed = SimpleNamespace(**fixed, **after)
    timers = _TimerSnapshot(redis)
    now = datetime.now(timezone.utc)
    results = []
    for case in cases:
        args = {
            "kind": case.kind,
            "binding_id": case.binding_id,
            "incoming": case.incoming,
            "reply_to_me": case.reply_to_me,
            "at": datetime.fromisoformat(case.at) if case.at else now,
            "encrypted_present_only": encrypted_present_only,
        }
        original = await simulate_snapshot(db, timers, source, **args)
        updated = await simulate_snapshot(db, timers, proposed, **args)
        if case.at:
            note = f"Время для расписания — {case.at}. Паузы Redis показаны на текущий момент.\n"
            original, updated = note + original, note + updated
        results.append({"name": case.name, "before": original, "after": updated})
    return results
