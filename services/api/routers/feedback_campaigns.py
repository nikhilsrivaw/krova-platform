"""
Feedback campaigns: the business's own questions, asked by call or on WhatsApp, and only their answers shown.

Run from the Feedback campaigns page. A call one is a CallCampaign with questions (call_campaigns.py - KROVA asks them
one at a time on the call); a WhatsApp one is a Campaign whose template is question 1 and whose other questions go in
the chat as each is answered (shared/care/surveys.py). Both keep answers as CallScriptResponse rows against their own
survey CallScript, so this page lists them together and reads them the same way.
"""

import uuid
from typing import Literal

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import select

from services.api.dependencies import DbDep, OwnerOrAdminDep
from services.api.routers.call_campaigns import FeedbackResultsOut, script_results
from shared.billing import features as plan_features
from shared.care import surveys
from shared.db.models import CallCampaign, Campaign

router = APIRouter(
    prefix="/feedback-campaigns", tags=["feedback-campaigns"],
    dependencies=[plan_features.dependency(plan_features.FEEDBACK)],
)


class FeedbackCampaignOut(BaseModel):
    id: str  # the CallCampaign's or Campaign's own id
    channel: Literal["call", "whatsapp"]
    name: str
    status: str
    sent: int
    created_at: str


def _value(v) -> str:
    return v.value if hasattr(v, "value") else str(v)


@router.get("", response_model=list[FeedbackCampaignOut])
async def list_feedback_campaigns(current_user: OwnerOrAdminDep, db: DbDep) -> list[FeedbackCampaignOut]:
    calls = (
        await db.execute(
            select(CallCampaign).where(
                CallCampaign.business_id == current_user.business, CallCampaign.call_script_id.is_not(None),
            )
        )
    ).scalars().all()
    chats = (
        await db.execute(select(Campaign).where(Campaign.business_id == current_user.business))
    ).scalars().all()
    out = [
        FeedbackCampaignOut(
            id=str(c.id), channel="call", name=c.name, status=_value(c.status), sent=c.sent_count or 0,
            created_at=c.created_at.isoformat(),
        )
        for c in calls if (c.extra or {}).get("feedback")
    ] + [
        FeedbackCampaignOut(
            id=str(c.id), channel="whatsapp", name=c.name, status=_value(c.status), sent=c.sent_count or 0,
            created_at=c.created_at.isoformat(),
        )
        for c in chats if (c.extra or {}).get(surveys.SCRIPT_KEY)
    ]
    return sorted(out, key=lambda c: c.created_at, reverse=True)


@router.get("/{channel}/{campaign_id}", response_model=FeedbackResultsOut)
async def feedback_answers(
    channel: Literal["call", "whatsapp"], campaign_id: uuid.UUID, current_user: OwnerOrAdminDep, db: DbDep,
) -> FeedbackResultsOut:
    missing = HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Feedback campaign not found")
    if channel == "call":
        campaign = await db.get(CallCampaign, campaign_id)
        if campaign is None or campaign.business_id != current_user.business:
            raise missing
        script_id = campaign.call_script_id
    else:
        campaign = await db.get(Campaign, campaign_id)
        if campaign is None or campaign.business_id != current_user.business:
            raise missing
        raw = (campaign.extra or {}).get(surveys.SCRIPT_KEY)
        script_id = uuid.UUID(raw) if raw else None
    if script_id is None:
        raise missing
    return await script_results(
        db, business_id=current_user.business, script_id=script_id, campaign_id=campaign.id, name=campaign.name,
        called=campaign.sent_count or 0,
    )
