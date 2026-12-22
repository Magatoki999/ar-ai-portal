"""Private web journal for the AtomS3 Aciel firmware."""
import base64
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from string import Template
import os
import secrets
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, ConfigDict, Field

router = APIRouter(prefix="/api/aciel/journal")
basic = HTTPBasic(auto_error=False)
files = Path(__file__).with_name("aciel_journal_assets")
jst = timezone(timedelta(hours=9))
private_headers = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; img-src data:; style-src 'unsafe-inline'; frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
}


class Snapshot(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    device_id: int = Field(ge=1, le=2**32 - 1)
    energy: int = Field(ge=0, le=100)
    mode: int = Field(ge=0, le=2)
    points: int = Field(ge=0, le=9999)
    days: int = Field(ge=0, le=65535)
    tea_count: int = Field(ge=0, le=2**32 - 1)
    events: list[Annotated[int, Field(ge=0, le=16777215)]] | None = Field(
        default=None, min_length=5, max_length=5
    )


def require_secret(name: str, provided: str, challenge: bool = False) -> None:
    expected = os.getenv(name, "").strip().encode()
    if len(expected) < 32:
        raise HTTPException(503, "Journal credentials are not configured")
    if not secrets.compare_digest(expected, provided.encode()):
        headers = {"WWW-Authenticate": 'Basic realm="Aciel journal"'} if challenge else None
        raise HTTPException(401, "Journal credentials required", headers=headers)


def database() -> httpx.AsyncClient:
    url = os.getenv("ACIEL_JOURNAL_SUPABASE_URL", "").strip().rstrip("/")
    key = os.getenv("ACIEL_JOURNAL_SUPABASE_SERVICE_ROLE_KEY", "").strip()
    if not url.startswith("https://") or not key:
        raise HTTPException(503, "Journal storage is not configured")
    return httpx.AsyncClient(
        base_url=url + "/rest/v1/",
        headers={"apikey": key, "Authorization": f"Bearer {key}"},
        timeout=10,
    )


@router.post("/sync")
async def sync(data: Snapshot, x_magatoki_bear_token: str = Header(default="")):
    require_secret("MAGATOKI_BEAR_ACCESS_TOKEN", x_magatoki_bear_token)
    payload = {f"p_{key}": value for key, value in data.model_dump(exclude_none=True).items()}
    rpc = "aciel_journal_sync_v2" if data.events is not None else "aciel_journal_sync"
    try:
        async with database() as db:
            result = await db.post(f"rpc/{rpc}", json=payload)
            result.raise_for_status()
    except httpx.HTTPError:
        raise HTTPException(502, "Journal storage is unavailable") from None
    return {"ok": True}


def local_time(iso: str) -> str:
    return datetime.fromisoformat(iso).astimezone(jst).strftime("%Y/%m/%d %H:%M")


def entry_label(kind: int, quantity: int) -> str:
    if kind == 0:
        return f"紅茶を{quantity}杯飲んだ"
    label = (
        "写真を観測した", "眠りについた", "起きた",
        "光るヘッドホンを獲得した", "エメラルドのベストを獲得した",
    )[kind - 1]
    return f"{label}（{quantity}回）" if quantity != 1 else label


def care_wish(energy: int, mode: int) -> tuple[str, str]:
    if mode:
        return "すやすや…", "起きたら、また一緒に観測しよう。"
    # Same thresholds as the AtomS3 display.
    if energy <= 25:
        return "少し休んでもいい？", "「アシェルを寝かせて」と声をかける。"
    if energy <= 65:
        return "紅茶でひと息つきたいな。", "「アシェルに紅茶をあげて」と声をかける。"
    return "何か面白いもの、見つけた？", "iPhoneで写真を共有して、G2で何が写っているか聞く。"


@router.get("", response_class=HTMLResponse)
async def journal(request: Request, credentials: HTTPBasicCredentials | None = Depends(basic)):
    password = credentials.password if credentials and credentials.username == "aciel" else ""
    require_secret("ACIEL_JOURNAL_WEB_PASSWORD", password, challenge=True)
    try:
        async with database() as db:
            latest = await db.get(
                "aciel_journal_state",
                params={"select": "*", "order": "synced_at.desc,device_id.desc", "limit": 1},
            )
            latest.raise_for_status()
            rows = latest.json()
            state = rows[0] if rows else None
            entries = []
            if state:
                history = await db.get(
                    "aciel_journal_tea",
                    params={
                        "device_id": f"eq.{state['device_id']}",
                        "select": "cups,synced_at",
                        "order": "synced_at.desc,tea_count.desc",
                        "limit": 30,
                    },
                )
                history.raise_for_status()
                entries = [dict(kind=0, quantity=row["cups"], synced_at=row["synced_at"])
                           for row in history.json()]
                events = await db.get(
                    "aciel_journal_events",
                    params={
                        "device_id": f"eq.{state['device_id']}",
                        "select": "kind,quantity,synced_at",
                        "order": "synced_at.desc,kind.asc,total.desc",
                        "limit": 30,
                    },
                )
                events.raise_for_status()
                entries.extend(events.json())
                entries.sort(
                    key=lambda row: (-datetime.fromisoformat(row["synced_at"]).timestamp(), row["kind"])
                )
    except (httpx.HTTPError, ValueError):
        raise HTTPException(502, "Journal storage is unavailable") from None

    art = "idle"
    values = dict(mode="同期待ち", energy="—", points="—", days="—", meter=0,
                  updated="まだ同期されていません",
                  wish="アシェルの様子は同期待ちです。",
                  care_hint="AtomS3とStopWatchが近くにあると自動で同期します。",
                  unlock="最初の同期後に、次の装備までの条件が表示されます。")
    if state:
        points, days, mode = state["points"], state["days"], state["mode"]
        wish, care_hint = care_wish(state["energy"], mode)
        values.update(wish=wish, care_hint=care_hint)
        headphones = points >= 500 and days >= 10
        emerald = points >= 1000 and days >= 20
        art = ("dark" if mode == 2 else "sleep") if mode else (
            "emerald" if emerald else "headphones" if headphones else "idle")
        goal_points, goal_days = (1000, 20) if headphones else (500, 10)
        name = "エメラルドのベスト" if headphones else "光るヘッドホン"
        values.update(mode=("起きている", "睡眠中", "睡眠中・消灯")[mode],
                      energy=state["energy"], meter=state["energy"], points=points, days=days,
                      updated=local_time(state["synced_at"]) + " JST",
                      unlock="すべての装備を獲得しました。" if emerald else
                      f"{name}まで あと {max(0, goal_points - points):,}点・観測{max(0, goal_days - days)}日")
    items = "".join(
        f'<li><strong>{entry_label(entry["kind"], entry["quantity"])}</strong>'
        f'<time>{local_time(entry["synced_at"])} JST</time></li>' for entry in entries[:30]
    )
    values["history"] = f"<ol>{items}</ol>" if items else "<p>記録はまだありません。</p>"
    values["image"] = base64.b64encode((files / f"{art}.png").read_bytes()).decode("ascii")
    html = Template((files / "journal.html").read_text(encoding="utf-8"))
    return HTMLResponse(html.substitute(values, refresh=escape(request.url.path, quote=True)),
                        headers=private_headers)
