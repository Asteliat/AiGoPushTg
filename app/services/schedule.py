"""Local reply windows. Weekdays refer to the day a shift starts."""

from datetime import datetime, timezone
from typing import Annotated
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator

Clock = Annotated[str, Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")]


class Schedule(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    timezone: str = Field(min_length=1, max_length=80)
    days: list[Annotated[int, Field(ge=0, le=6)]] = Field(min_length=1, max_length=7)
    start: Clock
    end: Clock

    @field_validator("timezone")
    @classmethod
    def validate_zone(cls, key):
        try:
            ZoneInfo(key)
        except (ValueError, ZoneInfoNotFoundError, OSError) as exc:
            raise ValueError("Укажите часовой пояс IANA, например Europe/Moscow.") from exc
        return key

    @field_validator("days")
    @classmethod
    def weekdays(cls, days):
        return sorted(set(days))

    def allows(self, now: datetime) -> bool:
        if now.tzinfo is None:
            raise ValueError("Нужно время с часовым поясом.")
        local = now.astimezone(ZoneInfo(self.timezone))
        clock, day = local.strftime("%H:%M"), local.weekday()
        if self.start < self.end:
            return day in self.days and self.start <= clock < self.end
        # A night shift may end on an unchecked day. Equal boundaries mean 24 h.
        return (day in self.days and clock >= self.start) or (
            (day - 1) % 7 in self.days and clock < self.end
        )


def schedule_open(account, now: datetime | None = None) -> bool:
    raw = getattr(account, "schedule", None)
    if raw is None:
        return True
    try:
        return Schedule.model_validate(raw).allows(now or datetime.now(timezone.utc))
    except (ValueError, OverflowError):
        # A bad legacy value or missing zone data must never enable automatic sends.
        return False
