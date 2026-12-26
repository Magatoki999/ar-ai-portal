"""Private one-device relay from the Kitan Companion to StopWatch."""
from typing import Literal

import httpx
from fastapi import APIRouter, Header, HTTPException, Response
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field
from .aciel_journal import database, require_secret

router = APIRouter(prefix="/api/aciel/field")
ICHIJO = "2c403302-008d-4011-bdc3-c885c599d12a"


class Stamp(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    id: int = Field(ge=1, le=268435455)
    spot_id: str
    outcome: Literal["stamp", "revisit"] = "stamp"


@router.post("/stamp", status_code=204)
async def put_stamp(event: Stamp, x_aciel_field_token: str = Header(default="")):
    require_secret("ACIEL_FIELD_COMPANION_TOKEN", x_aciel_field_token)
    if event.spot_id != ICHIJO:
        raise HTTPException(422, "This trial uses Ichijo Modoribashi")
    try:
        async with database() as db:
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


@router.post("/prepare", status_code=204)
async def prepare(data: Preparation, x_aciel_field_token: str = Header(default="")):
    require_secret("ACIEL_FIELD_COMPANION_TOKEN", x_aciel_field_token)
    try:
        async with database() as db:
            reply = await db.post("aciel_field_prepared", json={"id": data.id},
                headers={"Prefer": "resolution=ignore-duplicates,return=minimal"})
            reply.raise_for_status()
            latest = await db.post("rpc/aciel_field_latest", json={})
            latest.raise_for_status()
    except httpx.HTTPError:
        raise HTTPException(502, "Investigation storage unavailable") from None
    if latest.json() != data.id:
        raise HTTPException(409, "Use a newer investigation ID")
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
