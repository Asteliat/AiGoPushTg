"""AI cost estimates in USD. Never persist prompts, model output or exceptions.

Charge the UTC date of the request. Serialize only the short accounting transactions
across bot, worker and web processes, never the network call. An unfinished request
keeps its reservation until the applicable daily/monthly window closes.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from sqlalchemy import func, or_, select, text, tuple_

from app.services.notifications import _destinations
from app.settings import get_settings
from app.storage.db import SessionFactory
from app.storage.models import Account, AIAgent, AIBudget, AIUsage, AppSetting, OutboxNotification

SCOPES = {"global": "Общий бюджет", "agent": "Агент", "account": "Аккаунт"}
PERIODS = {"day": "Сегодня", "month": "Этот месяц", "7d": "7 дней", "30d": "30 дней"}
_FIELDS = ("daily_usd", "monthly_usd", "input_per_million", "output_per_million")
_DEFAULT_MAX_TOKENS = 1024


class BudgetExceeded(RuntimeError):
    """No provider call was made."""


def _money(value):
    if value is None or value == "":
        return None
    try:
        number = Decimal(str(value).strip().replace(",", "."))
    except InvalidOperation:
        raise ValueError("Введите сумму в USD или оставьте поле пустым.") from None
    if (not number.is_finite() or not 0 <= number <= 1_000_000_000
            or number.as_tuple().exponent < -6):
        raise ValueError("Допустимо от 0 до 1 000 000 000 USD, до 6 знаков после запятой.")
    return number


def _usd(value):
    if value is None:
        return None
    return format(value.normalize(), "f") if value else "0"


def _start(at, period):
    today = at.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "month":
        return today.replace(day=1)
    if period == "day":
        return today
    if period in {"7d", "30d"}:
        return today - timedelta(days=int(period[:-1]) - 1)
    raise ValueError("Неизвестный период отчёта.")


async def _lock(db):
    # All writers use this transaction-scoped PostgreSQL lock, including the
    # very first request when there are no configuration or usage rows to lock.
    await db.execute(text("SELECT pg_advisory_xact_lock(5187053005)"))


async def save_budget(db, scope: str, target_id: int, *, daily_usd=None, monthly_usd=None,
                      input_per_million=None, output_per_million=None) -> None:
    """Replace a full set of limits. The caller owns commit and any audit entry."""
    if scope not in SCOPES or not isinstance(target_id, int) or not 0 <= target_id <= 2**31 - 1:
        raise ValueError("Неизвестный бюджет.")
    if (scope == "global") != (target_id == 0):
        raise ValueError("Проверьте номер агента или аккаунта.")
    values = [_money(v) for v in (daily_usd, monthly_usd, input_per_million, output_per_million)]
    if scope != "agent" and any(v is not None for v in values[2:]):
        raise ValueError("Тарифы можно задать только для агента.")
    await _lock(db)
    if scope != "global":
        cls = AIAgent if scope == "agent" else Account
        if not await db.get(cls, target_id):
            raise ValueError("Агент или аккаунт удалён.")
    row = await db.get(AIBudget, (scope, target_id), populate_existing=True)
    if not row:
        row = AIBudget(scope=scope, target_id=target_id)
        db.add(row)
    for name, value in zip(_FIELDS, values):
        setattr(row, name, value)


def _cost(row, incoming, outgoing):
    if None in (incoming, outgoing, row.input_per_million, row.output_per_million):
        return None
    return (incoming * row.input_per_million + outgoing * row.output_per_million) / 1_000_000


def _estimate_input(messages):
    """Reserve UTF-8 bytes plus framing headroom. Vision tokenization varies by model."""
    count = 32
    for message in messages:
        count += 16
        content = message["content"]
        if isinstance(content, str):
            count += len(content.encode())
        else:
            for part in content:
                count += 8192 if part["type"] == "image_url" else len(part["text"].encode())
    return count


async def _configs(db, agent_id, account_id):
    keys = [("global", 0), ("agent", agent_id)]
    if account_id is not None:
        keys.append(("account", account_id))
    rows = (await db.scalars(select(AIBudget).where(
        tuple_(AIBudget.scope, AIBudget.target_id).in_(keys)
    ))).all()
    return {row.scope: row for row in rows}


def _caps(configs, at):
    for row in configs.values():
        for period, limit in (("day", row.daily_usd), ("month", row.monthly_usd)):
            if limit is not None:
                yield row, period, limit, _start(at, period)


def _title(row, period):
    who = SCOPES[row.scope] + (f" #{row.target_id}" if row.target_id else "")
    return f"{who} · {'день' if period == 'day' else 'месяц'} UTC"


async def _spent(db, row, start, *, settled=False):
    # cost and hold are mutually exclusive. Unknown pre-tariff history has neither.
    query = select(func.sum(func.coalesce(AIUsage.cost_usd, AIUsage.held_usd))).where(
        AIUsage.created_at >= start
    )
    if row.scope == "agent":
        query = query.where(AIUsage.agent_id == row.target_id)
    elif row.scope == "account":
        query = query.where(AIUsage.account_id == row.target_id)
    if settled:
        query = query.where(AIUsage.status != "pending")
    return await db.scalar(query) or Decimal(0)


async def _reserve(agent_id, account_id, purpose, params):
    async with SessionFactory() as db:
        await _lock(db)
        now = datetime.now(timezone.utc)
        configs = await _configs(db, agent_id, account_id)
        tariffs = configs.get("agent")
        entry = AIUsage(
            agent_id=agent_id, account_id=account_id, purpose=purpose, created_at=now,
            status="pending", input_per_million=tariffs.input_per_million if tariffs else None,
            output_per_million=tariffs.output_per_million if tariffs else None,
        )
        caps = list(_caps(configs, now))
        if caps and not ("max_tokens" in params or "max_completion_tokens" in params):
            params["max_tokens"] = _DEFAULT_MAX_TOKENS
        max_output = params.get("max_completion_tokens") or params.get("max_tokens") or _DEFAULT_MAX_TOKENS
        entry.held_usd = _cost(entry, _estimate_input(params["messages"]), max_output)
        for row, period, limit, start in caps:
            if entry.held_usd is None:
                raise BudgetExceeded(f"Для бюджета укажите оба тарифа агента #{agent_id}.")
            used = await _spent(db, row, start)
            if used >= limit or used + entry.held_usd > limit:
                raise BudgetExceeded(
                    f"{_title(row, period)}. Лимит {_usd(limit)} USD. "
                    "Недостаточно остатка для резерва запроса."
                )
        db.add(entry)
        await db.commit()
        return entry.id


async def _warn(db, entry):
    configs = await _configs(db, entry.agent_id, entry.account_id)
    now = datetime.now(timezone.utc)
    for row, period, limit, start in _caps(configs, now):
        attr = "warned_" + period
        if not limit or entry.created_at.date() < start.date() or getattr(row, attr) == start.date():
            continue
        spent = await _spent(db, row, start, settled=True)
        if spent < limit * Decimal("0.8"):
            continue
        setting = await db.get(AppSetting, "log_chat_ids_main")
        destinations = (_destinations(setting.value or "") if setting else
                        _destinations(str(get_settings().log_chat_id)))
        if not destinations:
            continue
        # The marker and every outbox row commit together under the same lock.
        setattr(row, attr, start.date())
        for chat_id, thread_id in destinations:
            db.add(OutboxNotification(
                category="main", chat_id=chat_id, thread_id=thread_id,
                text=(f"⚠️ {_title(row, period)}. Использовано не менее 80% бюджета ИИ.\n"
                      f"Оценка с учётом резервов без usage — {_usd(spent)} из {_usd(limit)} USD."),
            ))


def _tokens(usage, *names):
    for name in names:
        value = usage.get(name) if isinstance(usage, dict) else getattr(usage, name, None)
        if type(value) is int and 0 <= value <= 2**63 - 1:
            return value
    return None


async def _settle(entry_id, usage, *, failed=False, rejected=False):
    async with SessionFactory() as db:
        await _lock(db)
        entry = await db.get(AIUsage, entry_id)
        if entry.status != "pending":
            return
        entry.status = "failed" if failed else "ok"
        entry.input_tokens = _tokens(usage, "prompt_tokens", "input_tokens")
        entry.output_tokens = _tokens(usage, "completion_tokens", "output_tokens")
        entry.cost_usd = _cost(entry, entry.input_tokens, entry.output_tokens)
        if entry.cost_usd is not None or rejected:
            entry.held_usd = None
        await db.flush()
        await _warn(db, entry)
        await db.commit()


async def metered_request(create, *, agent_id: int, account_id: int | None, purpose: str, **params):
    """Called inside the retry loop: one reservation per actual SDK attempt."""
    try:
        entry_id = await _reserve(agent_id, account_id, purpose, params)
    except BudgetExceeded:
        raise
    except Exception as exc:
        raise RuntimeError("Не удалось зарезервировать бюджет ИИ.") from exc
    try:
        response = await create(**params)
    except (Exception, asyncio.CancelledError) as exc:
        # A timeout can hide a billable result. Only release on a clear rejection.
        rejected = getattr(exc, "status_code", None) in {400, 401, 403, 404, 413, 422, 429}
        try:
            await _settle(entry_id, getattr(exc, "usage", None), failed=True, rejected=rejected)
        except Exception as error:
            raise RuntimeError("Не удалось обновить резерв ИИ.") from error
        raise
    try:
        await _settle(entry_id, getattr(response, "usage", None))
    except Exception as exc:
        # A storage timeout must not make the SDK retry a successful request.
        raise RuntimeError("Не удалось сохранить расход ИИ.") from exc
    return response


def _blank(key):
    return dict(id=key, calls=0, failed=0, input_tokens=0, output_tokens=0, unknown_usage=0,
                unknown_cost=0, cost_usd=None, held_usd="0")


async def _stats(db, start, column=None):
    columns = [
        func.count(AIUsage.id), func.count().filter(AIUsage.status == "failed"),
        func.sum(AIUsage.input_tokens), func.sum(AIUsage.output_tokens),
        func.count().filter(or_(AIUsage.input_tokens.is_(None), AIUsage.output_tokens.is_(None))),
        func.count().filter(AIUsage.cost_usd.is_(None)),
        func.sum(AIUsage.cost_usd), func.sum(AIUsage.held_usd),
    ]
    query = select(*columns).where(AIUsage.created_at >= start)
    if column is not None:
        query = query.add_columns(column).group_by(column).order_by(column)
    stats = {}
    for result in (await db.execute(query)).all():
        key = result[8] if column is not None else None
        calls, failed, inputs, outputs, unknown_usage, unknown_cost, cost, held = result[:8]
        stats[key] = dict(
            id=key, calls=calls, failed=failed, input_tokens=int(inputs or 0),
            output_tokens=int(outputs or 0), unknown_usage=unknown_usage, unknown_cost=unknown_cost,
            cost_usd=_usd(cost) if calls else "0", held_usd=_usd(held) or "0",
        )
    return stats


async def budget_report(db, period: str = "day") -> dict:
    """JSON-ready aggregates. When some costs are unknown, report only the known subtotal."""
    now = datetime.now(timezone.utc)
    start = _start(now, period)
    grouped = {}
    for since in dict.fromkeys((start, _start(now, "day"), _start(now, "month"))):
        grouped[since] = {
            "global": {0: (await _stats(db, since))[None]},
            "agent": await _stats(db, since, AIUsage.agent_id),
            "account": await _stats(db, since, AIUsage.account_id),
        }
    rows = {(row.scope, row.target_id): row for row in (await db.scalars(select(AIBudget))).all()}
    limits = []
    for scope, entity in (("global", None), ("agent", AIAgent), ("account", Account)):
        ids = [0] if entity is None else (await db.scalars(select(entity.id).order_by(entity.id))).all()
        for key in ids:
            row = rows.get((scope, key))
            item = {"scope": scope, "id": key}
            item.update({field: _usd(getattr(row, field, None)) for field in _FIELDS})
            for window in ("day", "month"):
                item[window] = grouped[_start(now, window)][scope].get(key, _blank(key))
            limits.append(item)
    return dict(
        period=period, start=start.isoformat(), totals=grouped[start]["global"][0],
        agents=list(grouped[start]["agent"].values()), accounts=list(grouped[start]["account"].values()),
        limits=limits,
    )
