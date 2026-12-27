"""Admin panel adapters. Authorization is enforced on the entire router in main.py."""

from typing import Literal, Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import account_policies as policies, agent_comparison, analytics, budgets, drafts
from app.services.operations import redis_client, snapshot
from app.services.policy_scenarios import Scenario
from app.services.reply_diagnostics import journal_page
from app.storage.db import get_session
from app.storage.models import Account, AIAgent, ChatBinding, ChannelBinding, ReplyDraft, utcnow

router = APIRouter(prefix="/v1/panel")
DB = Annotated[AsyncSession, Depends(get_session)]
PathID = Annotated[int, Path(gt=0, le=2_147_483_647)]
ObjectID = Annotated[int, Field(gt=0, le=2_147_483_647)]
AccountFilter = Annotated[int | None, Query(gt=0, le=2_147_483_647)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


async def _validated(operation):
    """Only domain validation messages may be displayed to the operator."""
    try:
        return await operation
    except policies.PolicyConflict:
        raise
    except ValueError as exc:
        if type(exc) is not ValueError:
            raise
        raise HTTPException(400, str(exc)[:280]) from exc


@router.get("/catalog")
async def catalog(db: DB):
    accounts = (
        (
            await db.execute(
                select(
                    Account.id,
                    Account.display_name,
                    Account.enabled,
                    Account.manual_pause,
                    Account.connection_status,
                    Account.ai_enabled,
                    Account.ai_agent_id,
                    Account.reply_mode,
                ).order_by(Account.id)
            )
        )
        .mappings()
        .all()
    )
    agents = (
        (
            await db.execute(
                select(
                    AIAgent.id,
                    AIAgent.name,
                    AIAgent.model,
                    AIAgent.enabled,
                ).order_by(AIAgent.id)
            )
        )
        .mappings()
        .all()
    )
    count = await db.scalar(
        select(func.count(ReplyDraft.id)).where(
            ReplyDraft.status.in_(drafts.VISIBLE), ReplyDraft.expires_at > utcnow()
        )
    )
    return dict(
        accounts=accounts, agents=agents, scenarios=agent_comparison.SCENARIOS, draft_count=count
    )


@router.get("/analytics")
async def summary(db: DB, days: int = 7, account_id: AccountFilter = None):
    return await _validated(analytics.report(db, days, account_id))


@router.get("/health")
async def health(db: DB):
    async with redis_client() as redis:
        return await snapshot(db, redis)


@router.get("/drafts")
async def inbox(
    db: DB,
    page: int = Query(0, ge=0, le=1000000),
    account_id: AccountFilter = None,
    kind: Literal["chat", "trigger", "channel"] | None = None,
):
    return await drafts.list_drafts(db, account_id=account_id, kind=kind, page=page, page_size=12)


class DraftAction(Input):
    action: Literal["approve", "edit", "reject", "regenerate"]
    version: ObjectID
    text: str | None = Field(default=None, max_length=4096)
    confirm: StrictBool = False


@router.post("/drafts/{draft_id}")
async def moderate(db: DB, draft_id: PathID, request: DraftAction):
    if request.action != "edit" and not request.confirm:
        raise HTTPException(400, "Подтвердите действие.")
    if request.action != "edit" and request.text is not None:
        raise HTTPException(400, "Сначала сохраните новую версию черновика.")
    try:
        return await drafts.act_on_draft(
            db, draft_id, action=request.action, version=request.version, text=request.text
        )
    except drafts.DraftError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/budgets")
async def ledger(db: DB, period: Literal["day", "month", "7d", "30d"] = "day"):
    return await budgets.budget_report(db, period)


class Spending(Input):
    scope: Literal["global", "account", "agent"]
    id: int = Field(ge=0, le=2_147_483_647)
    daily_usd: str | None = Field(default=None, max_length=24)
    monthly_usd: str | None = Field(default=None, max_length=24)
    input_per_million: str | None = Field(default=None, max_length=24)
    output_per_million: str | None = Field(default=None, max_length=24)


@router.post("/budgets")
async def change_limits(db: DB, data: Spending):
    await _validated(
        budgets.save_budget(db, data.scope, data.id, **data.model_dump(exclude={"scope", "id"}))
    )
    await db.commit()
    return {"ok": True}


@router.get("/accounts/{aid}/journal")
async def journal(db: DB, aid: PathID, page: int = Query(0, ge=0, le=16)):
    if not await db.get(Account, aid):
        raise HTTPException(404, "Аккаунт не найден.")
    async with redis_client() as redis:
        message, more = await journal_page(redis, aid, page)
    return dict(message=message, more=more)


@router.get("/accounts/{aid}")
async def configuration(db: DB, aid: PathID):
    result = await _validated(policies.get_policies(db, aid))
    for name, cls in {"chats": ChatBinding, "channels": ChannelBinding}.items():
        fields = [cls.id, cls.title, cls.enabled]
        if cls is ChatBinding:
            fields.append((cls.chat_id > 0).label("private"))
        result[name] = (
            (
                await db.execute(
                    select(*fields).where(cls.account_id == aid).order_by(cls.title, cls.id)
                )
            )
            .mappings()
            .all()
        )
    return result


class Preview(Input):
    patch: dict | None = None
    template_id: ObjectID | None = None
    version_id: ObjectID | None = None
    cases: list[Scenario] | None = Field(default=None, max_length=20)
    suite_id: ObjectID | None = None


@router.post("/accounts/{aid}/preview")
async def preview(db: DB, aid: PathID, data: Preview):
    async with redis_client() as redis:
        return await _validated(
            policies.preview_policy(
                db, redis, aid, **data.model_dump(), encrypted_present_only=True
            )
        )


class Apply(Input):
    patch: dict
    revision: str = Field(max_length=128)
    confirm: StrictBool


@router.post("/accounts/{aid}/apply")
async def apply(db: DB, aid: PathID, data: Apply):
    result = await _validated(policies.apply_policy(db, aid, **data.model_dump()))
    await db.commit()
    return result


class Named(Input):
    name: str = Field(min_length=1, max_length=60)


class Suite(Named):
    confirm: StrictBool
    cases: list[Scenario] = Field(min_length=1, max_length=20)


@router.post("/accounts/{aid}/templates")
async def template(db: DB, aid: PathID, data: Named):
    result = await _validated(policies.save_template(db, aid, data.name))
    await db.commit()
    return {"id": result}


@router.post("/accounts/{aid}/suites")
async def suite(db: DB, aid: PathID, data: Suite):
    result = await _validated(policies.save_suite(db, aid, **data.model_dump()))
    await db.commit()
    return {"id": result}


@router.delete("/accounts/{aid}/suites/{suite_id}")
async def remove_suite(db: DB, aid: PathID, suite_id: PathID):
    await _validated(policies.delete_suite(db, aid, suite_id))
    await db.commit()
    return {"ok": True}


@router.delete("/templates/{template_id}")
async def remove_template(db: DB, template_id: PathID):
    await _validated(policies.delete_template(db, template_id))
    await db.commit()
    return {"ok": True}


class Compare(Input):
    left_id: ObjectID
    right_id: ObjectID
    scenario: str = Field(max_length=32)
    paid_consent: StrictBool
    request_id: str = Field(min_length=36, max_length=36)


@router.post("/compare")
async def compare(db: DB, data: Compare):
    async with redis_client() as redis:
        return {
            "job_id": await _validated(
                agent_comparison.start_comparison(db, redis, **data.model_dump())
            )
        }


@router.get("/compare/{job_id}")
async def comparison(job_id: str):
    async with redis_client() as redis:
        job = await agent_comparison.get_comparison(redis, job_id)
    if not job:
        raise HTTPException(404, "Срок результата истёк или такой проверки нет.")
    return job
