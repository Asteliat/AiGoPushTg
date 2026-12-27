"""Account policy snapshots. Callers own the transaction, including commit/rollback."""

import json
from hashlib import sha256
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import load_only

from app.services.schedule import Schedule, schedule_open
from app.services.policy_scenarios import compare_cases, validate_cases
from app.storage.models import (
    POLICY_FIELDS,
    Account,
    AuditEvent,
    PolicyTemplate,
    PolicyVersion,
    ScenarioSuite,
)

Mode = Literal["manual", "automatic"]
Seconds = Annotated[int, Field(ge=0, le=2_147_483_647)]


class PolicyConflict(ValueError):
    """The operator is acting on an outdated preview."""


class PolicySettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    schedule: Schedule | None
    reply_mode: Mode
    channel_reply_mode: Mode
    channel_chat_replies_enabled: bool
    reply_cooldown_seconds_override: Seconds | None
    channel_reply_cooldown_seconds: Seconds
    channel_reply_probability: int = Field(ge=0, le=100)
    channel_wait_seconds: Seconds
    channel_min_comments: int = Field(ge=1, le=10)
    channel_insufficient_action: Literal[
        "wait", "skip", "skip_empty", "off", "off_wait", "off_skip", "off_empty"
    ]


def _validate(settings: dict) -> dict:
    try:
        return PolicySettings.model_validate(settings).model_dump()
    except ValidationError as exc:
        # Keep submitted values out of the web and Telegram error messages.
        field = exc.errors(include_input=False)[0]["loc"][0]
        if field == "schedule":
            raise ValueError(
                "Проверьте часовой пояс IANA, дни недели и время в формате ЧЧ:ММ."
            ) from None
        if field not in POLICY_FIELDS:
            raise ValueError("Это поле нельзя менять через шаблон или сценарий.") from None
        raise ValueError(f"Недопустимое значение поля {field}.") from None


def _snapshot(account: Account) -> dict:
    return _validate({field: getattr(account, field) for field in POLICY_FIELDS})


def _revision(account: Account, settings: dict) -> str:
    # Include the counter to catch a change followed by a restore to identical settings.
    value = json.dumps(
        [
            account.id,
            account.policy_revision,
            account.ai_agent_id,
            account.enabled,
            account.manual_pause,
            account.ai_enabled,
            settings,
        ],
        sort_keys=True,
    )
    return sha256(value.encode()).hexdigest()


def _name(name: str) -> str:
    if (
        not isinstance(name, str)
        or not name.strip()
        or len(name.strip()) > 60
        or not name.isprintable()
    ):
        raise ValueError("Введите название в одну строку от 1 до 60 символов.")
    return name.strip()


async def _account(db, aid: int, *, lock=False) -> Account:
    account = await db.get(Account, aid, populate_existing=True, with_for_update=lock)
    if not account:
        raise ValueError("Аккаунт не найден.")
    return account


async def get_policies(db, aid: int) -> dict:
    account = await _account(db, aid)
    settings = _snapshot(account)
    templates = (
        await db.scalars(
            select(PolicyTemplate)
            .options(load_only(PolicyTemplate.id, PolicyTemplate.name))
            .order_by(PolicyTemplate.name)
        )
    ).all()
    versions = (
        await db.scalars(
            select(PolicyVersion)
            .where(PolicyVersion.account_id == aid)
            .options(load_only(PolicyVersion.id, PolicyVersion.created_at, PolicyVersion.source))
            .order_by(PolicyVersion.id.desc())
            .limit(100)
        )
    ).all()
    suites = (
        await db.scalars(
            select(ScenarioSuite)
            .where(ScenarioSuite.account_id == aid)
            .options(load_only(ScenarioSuite.id, ScenarioSuite.name, ScenarioSuite.case_count))
            .order_by(ScenarioSuite.name)
        )
    ).all()
    return {
        "settings": settings,
        "revision": _revision(account, settings),
        "schedule_open": schedule_open(account),
        "templates": [{"id": t.id, "name": t.name} for t in templates],
        "versions": [
            {"id": v.id, "created_at": v.created_at.isoformat(), "source": v.source}
            for v in versions
        ],
        "suites": [{"id": s.id, "name": s.name, "count": s.case_count} for s in suites],
    }


async def _save_named(db, row) -> int:
    db.add(row)
    try:
        await db.flush()
    except IntegrityError:
        raise PolicyConflict("Это название уже занято. Укажите другое.") from None
    return row.id


async def save_template(db, aid: int, name: str) -> int:
    settings = _snapshot(await _account(db, aid))
    return await _save_named(db, PolicyTemplate(name=_name(name), settings=settings))


async def delete_template(db, template_id: int) -> None:
    template = await db.get(PolicyTemplate, template_id, with_for_update=True)
    if not template:
        raise ValueError("Шаблон не найден.")
    await db.delete(template)


async def save_suite(db, aid: int, name: str, cases: list[dict], *, confirm: bool) -> int:
    """Only save explicit examples approved for storage, never simulator history."""
    if confirm is not True:
        raise ValueError("Подтвердите, что примеры вымышлены и их можно сохранить.")
    await _account(db, aid)
    validated = await validate_cases(db, aid, cases)
    return await _save_named(
        db,
        ScenarioSuite(
            account_id=aid,
            name=_name(name),
            case_count=len(validated),
            cases=[case.model_dump() for case in validated],
        ),
    )


async def _suite(db, aid: int, suite_id: int, *, lock=False):
    query = select(ScenarioSuite).where(
        ScenarioSuite.id == suite_id, ScenarioSuite.account_id == aid
    )
    suite = await db.scalar(query.with_for_update() if lock else query)
    if not suite:
        raise ValueError("Набор не найден у этого аккаунта.")
    return suite


async def delete_suite(db, aid: int, suite_id: int) -> None:
    await db.delete(await _suite(db, aid, suite_id, lock=True))


async def preview_policy(
    db,
    redis,
    aid: int,
    *,
    patch=None,
    template_id=None,
    version_id=None,
    cases=None,
    suite_id=None,
    encrypted_present_only=False,
) -> dict:
    """Compare one candidate with current values without ever dirtying the ORM row."""
    account = await _account(db, aid)
    if sum(x is not None for x in (patch, template_id, version_id)) > 1:
        raise ValueError("Выберите одно изменение, шаблон или версию.")
    before = _snapshot(account)
    if template_id is not None:
        template = await db.get(PolicyTemplate, template_id)
        if not template:
            raise ValueError("Шаблон не найден.")
        patch = template.settings
    elif version_id is not None:
        version = await db.get(PolicyVersion, version_id)
        if not version or version.account_id != aid:
            raise ValueError("Версия не найдена у этого аккаунта.")
        patch = version.settings
    if patch is not None and not isinstance(patch, dict):
        raise ValueError("Нужен объект настроек.")
    after = _validate(before | (patch or {}))
    if suite_id is not None:
        if cases:
            raise ValueError("Выберите сохранённый набор или передайте новые примеры.")
        cases = (await _suite(db, aid, suite_id)).cases
    results = []
    if cases is not None and cases != []:
        checked = await validate_cases(db, aid, cases)
        results = await compare_cases(
            db,
            redis,
            account,
            before,
            after,
            checked,
            encrypted_present_only=encrypted_present_only,
        )
    return {
        "revision": _revision(account, before),
        "before": before,
        "after": after,
        "changes": {k: [before[k], after[k]] for k in before if before[k] != after[k]},
        "results": results,
    }


async def apply_policy(
    db, aid: int, *, patch: dict, revision: str, confirm: bool, actor_id: int | None = None
) -> dict:
    """Revalidate a reviewed patch under the account lock. Never re-fetch a mutable template."""
    if confirm is not True:
        raise ValueError("Подтвердите изменения после сравнения.")
    if not isinstance(patch, dict):
        raise ValueError("Нужен объект настроек.")
    account = await _account(db, aid, lock=True)
    before = _snapshot(account)
    if revision != _revision(account, before):
        raise PolicyConflict("Настройки изменились. Сравните их ещё раз.")
    after = _validate(before | patch)
    if before != after:
        account._policy_source = "confirmed"
        for key in POLICY_FIELDS:
            if after[key] != before[key]:
                setattr(account, key, after[key])
        db.add(
            AuditEvent(
                actor_telegram_id=actor_id,
                action="policy.apply",
                object_type="account",
                object_id=str(aid),
            )
        )
        await db.flush()
    return {"revision": _revision(account, after), "settings": after}
