"""Private one-device relay from the Kitan Companion to StopWatch."""
from typing import Literal
from uuid import UUID

import httpx
from fastapi import APIRouter, Header, HTTPException, Response
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field
from .aciel_journal import database, require_secret

router = APIRouter(prefix="/api/aciel/field")


class Stamp(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    id: int = Field(ge=1, le=268435455)
    spot_id: UUID = Field(strict=False)
    outcome: Literal["stamp", "revisit"] = "stamp"


@router.post("/stamp", status_code=204)
async def put_stamp(event: Stamp, x_aciel_field_token: str = Header(default="")):
    require_secret("ACIEL_FIELD_COMPANION_TOKEN", x_aciel_field_token)
    try:
        async with database() as db:
            prepared = await db.get("aciel_field_prepared", params={
                "id": f"eq.{event.id}", "select": "spot_id",
            })
            prepared.raise_for_status()
            rows = prepared.json()
            if not rows:
                raise HTTPException(422, "Prepare the investigation before sending an observation")
            target = rows[0]["spot_id"]
            if target is None:
                raise HTTPException(422, "Investigation destination is missing")
            if str(event.spot_id) != target:
                raise HTTPException(422, "Observation does not match the investigation destination")
            reply = await db.post(
                "aciel_field_stamps", json={"id": event.id, "outcome": event.outcome},
                headers={"Prefer": "resolution=ignore-duplicates,return=minimal"},
            )
            reply.raise_for_status()
    except httpx.HTTPError:
        raise HTTPException(502, "Stamp storage unavailable") from None
    return Response(status_code=204)


@router.get("/stamp/{id}")
async def get_stamp(id: int, x_magatoki_bear_token: str = Header(default="")):
    require_secret("MAGATOKI_BEAR_ACCESS_TOKEN", x_magatoki_bear_token)
    if not 1 <= id <= 268435455:
        raise HTTPException(422, "Invalid investigation ID")
    try:
        async with database() as db:
            result = await db.get("aciel_field_stamps", params={"id": f"eq.{id}", "select": "outcome"})
            result.raise_for_status()
    except httpx.HTTPError:
        raise HTTPException(502, "Stamp storage unavailable") from None
    # Leave the receipt in place so network/advertising retries never lose it.
    receipts = result.json()
    status = (202 if receipts[0]["outcome"] == "revisit" else 200) if receipts else 204
    return Response(status_code=status,
                    headers={"Cache-Control": "no-store"})

class Preparation(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    id: int = Field(ge=1, le=268435455)


    spot_id: UUID = Field(strict=False)


@router.post("/prepare", status_code=204)
async def prepare(data: Preparation, x_aciel_field_token: str = Header(default="")):
    require_secret("ACIEL_FIELD_COMPANION_TOKEN", x_aciel_field_token)
    try:
        async with database() as db:
            reply = await db.post("rpc/aciel_field_prepare", json={
                "p_id": data.id, "p_spot": str(data.spot_id),
            })
            reply.raise_for_status()
    except httpx.HTTPError:
        raise HTTPException(502, "Investigation storage unavailable") from None
    result = reply.json()
    if result == "daily_limit":
        raise HTTPException(429, "One investigation per Japan calendar day")
    if result == "id_conflict":
        raise HTTPException(409, "Use a newer investigation ID")
    if result != "accepted":
        raise HTTPException(502, "Unexpected investigation storage response")
    return Response(status_code=204)


@router.get("/latest")
async def latest_field(x_magatoki_bear_token: str = Header(default="")):
    require_secret("MAGATOKI_BEAR_ACCESS_TOKEN", x_magatoki_bear_token)
    try:
        async with database() as db:
            latest = await db.post("rpc/aciel_field_latest", json={})
            latest.raise_for_status()
    except httpx.HTTPError:
        raise HTTPException(502, "Investigation storage unavailable") from None
    id = latest.json()
    if id is None:
        return Response(status_code=204, headers={"Cache-Control": "no-store"})
    return PlainTextResponse(str(id), headers={"Cache-Control": "no-store"})
