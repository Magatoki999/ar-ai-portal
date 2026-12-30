"""Private web journal for the AtomS3 Aciel firmware."""
import base64
from datetime import datetime, timedelta, timezone
from html import escape
from html.parser import HTMLParser
from pathlib import Path
from string import Template
import os
import json
import math
import re
import secrets
from typing import Annotated, Literal
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, ConfigDict, Field, model_validator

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


# The existing journal state is the source of truth. A field receipt is not a
# device acknowledgement; show the receipt as such, never as an earned award.
def spot_names() -> dict:
    try:
        catalog = json.loads((files / "field_spot_names.json").read_text(encoding="utf-8"))
        if isinstance(catalog, dict):
            return {str(k): str(v) for k, v in catalog.items() if isinstance(v, str) and v.strip()}
    except (OSError, ValueError):
        pass
    return {}


async def field_entries(db: httpx.AsyncClient) -> list[dict]:
    result = await db.get("aciel_field_stamps", params={
        "select": "id,outcome,created_at", "order": "created_at.desc,id.desc", "limit": 30,
    })
    result.raise_for_status()
    receipts = [r for r in result.json() if r.get("outcome") in ("stamp", "revisit")]
    if not receipts:
        return []
    ids = ",".join(str(int(r["id"])) for r in receipts)
    result = await db.get("aciel_field_prepared", params={
        "id": f"in.({ids})", "select": "id,spot_id",
    })
    result.raise_for_status()
    destinations = {r["id"]: r.get("spot_id") for r in result.json()}
    catalog = spot_names()
    entries = []
    for row in receipts:
        spot = destinations.get(row["id"])
        stamp = row["outcome"] == "stamp"
        label = "調査結果を受信：新規押印" if stamp else "調査結果を受信：再訪"
        detail = "調査先：" + (catalog.get(spot) or f"ID {spot}" if spot else "不明")
        detail += "・規定加点 " + ("+6" if stamp else "+2") + "点（帰室・加点の確認とは別）"
        entries.append(dict(kind=6, label=label, detail=detail, synced_at=row["created_at"]))
    return entries


def period_start(period: str, now: datetime) -> datetime | None:
    if period == "all":
        return None
    midnight = now.astimezone(jst).replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight - timedelta(days=int(period) - 1)


async def growth_series(db: httpx.AsyncClient, state: dict, start: datetime | None) -> list[dict]:
    params = {
        "select": "id,points,previous_points,observed_at",
        "device_id": f"eq.{state['device_id']}",
        "observed_at": f"lte.{state['synced_at']}",
        "order": "observed_at.asc,id.asc", "limit": 500,
    }
    if start:
        params["and"] = f"(observed_at.gte.{start.isoformat()})"
    rows = []
    while True:
        result = await db.get("aciel_journal_growth", params={**params, "offset": len(rows)})
        result.raise_for_status()
        page = result.json()
        if not page:
            break
        rows.extend(page)
    return rows


async def recent_growth(db: httpx.AsyncClient, state: dict) -> list[dict]:
    result = await db.get("aciel_journal_growth", params={
        "select": "id,points,previous_points,observed_at", "device_id": f"eq.{state['device_id']}",
        "observed_at": f"lte.{state['synced_at']}", "previous_points": "not.is.null",
        "order": "observed_at.desc,id.desc", "limit": 30,
    })
    result.raise_for_status()
    entries = []
    for row in result.json():
        previous, points = int(row["previous_points"]), int(row["points"])
        change = points - previous
        if change:
            entries.append(dict(kind=7, synced_at=row["observed_at"],
                                label=f"成長ポイント {change:+d}点",
                                detail=f"{previous:,}点 → {points:,}点（同期時に確認）"))
    return entries


def growth_chart(rows: list[dict], state: dict | None, start: datetime | None,
                 now: datetime, period: str, path: str, available: bool) -> str:
    # Plot only recorded points. The last synchronized state is also a real
    # observation, even when there has been no change since the previous row.
    records = [(datetime.fromisoformat(r["observed_at"]), int(r["points"])) for r in rows]
    if state:
        latest = (datetime.fromisoformat(state["synced_at"]), int(state["points"]))
        if (start is None or latest[0] >= start) and latest not in records:
            records.append(latest)
    records = sorted(records, key=lambda r: r[0])
    path = escape(path, quote=True)
    links = "".join(
        f'<a href="{path}?period={key}"'
        + (' aria-current="page"' if key == period else '')
        + f'>{label}</a>'
        for key, label in (("7", "7日"), ("30", "30日"), ("all", "全期間"))
    )
    status = "" if available else '<p class="acj-note">履歴を取得できません。最新同期値のみ表示しています。</p>'
    title = f'{int(state["points"]):,}<small> 点</small>' if state else "—"
    if not records:
        plot = '<p class="acj-note">この期間の成長記録はまだありません。</p>'
    else:
        # Date interval is fixed for 7/30-day views, and actual recorded range
        # for all-time. Never extend points to dates when nothing was synced.
        begin = start or records[0][0]
        end = max(now, records[-1][0]) if start else records[-1][0]
        if begin >= end:
            begin, end = begin - timedelta(hours=12), end + timedelta(hours=12)
        span = (end - begin).total_seconds()
        lo = min(p for _, p in records)
        hi = max(p for _, p in records)
        raw_step = max(1, (hi - lo) / 4)
        unit = 10 ** math.floor(math.log10(raw_step))
        step = max(1, next(n * unit for n in (1, 2, 5, 10) if n * unit >= raw_step))
        bottom = max(0, math.floor(lo / step) * step)
        top = math.ceil(hi / step) * step
        if top == bottom:
            bottom = max(0, bottom - step)
            top += step
        W, H, left, right, up, down = 600, 235, 58, 580, 20, 186
        def x(t): return left + (right - left) * (t - begin).total_seconds() / span
        def y(p): return down - (down - up) * (p - bottom) / (top - bottom)
        grid = []
        for point in range(int(bottom), int(top) + 1, int(step)):
            yy = y(point)
            grid.append(f'<line x1="{left}" y1="{yy:.2f}" x2="{right}" y2="{yy:.2f}" stroke="currentColor" opacity=".15"/>'
                        f'<text x="{left-9}" y="{yy+5:.2f}" text-anchor="end">{point:,}</text>')
        for i in range(3):
            t = begin + (end - begin) * (i / 2)
            xx = x(t)
            fmt = "%m/%d %H:%M" if span <= 86400 * 2 else "%m/%d"
            if span > 86400 * 365:
                fmt = "%Y/%m"
            anchor = "start" if i == 0 else ("end" if i == 2 else "middle")
            grid.append(f'<line x1="{xx:.2f}" y1="{down}" x2="{xx:.2f}" y2="{down+5}" stroke="currentColor" opacity=".4"/>'
                        f'<text x="{xx:.2f}" y="{down+23}" text-anchor="{anchor}">{t.astimezone(jst).strftime(fmt)}</text>')
        coords = " ".join(f"{x(t):.2f},{y(p):.2f}" for t, p in records)
        marks = []
        # All observations are used in the line; dots are limited for clarity.
        if len(records) <= 60:
            for t, p in records:
                marks.append(f'<circle cx="{x(t):.2f}" cy="{y(p):.2f}" r="3" fill="#299a96"><title>{t.astimezone(jst):%Y/%m/%d %H:%M} JST・{p:,}点</title></circle>')
        t, p = records[-1]
        marks.append(f'<circle cx="{x(t):.2f}" cy="{y(p):.2f}" r="5" fill="#299a96" stroke="currentColor" stroke-width="1"><title>{t.astimezone(jst):%Y/%m/%d %H:%M} JST・{p:,}点</title></circle>')
        change = records[-1][1] - records[0][1]
        caption = ("まだ1件の実測値です。次の成長変化から線が表示されます。" if len(records) == 1
                   else f"期間内の記録差 {change:+,}点")
        plot = (f'<svg class="acj-plot" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" role="img" aria-label="成長ポイントの推移">'
                f'<title>成長ポイントの実測履歴</title><g fill="currentColor" font-size="16">{"".join(grid)}</g>'
                f'<polyline points="{coords}" fill="none" stroke="#299a96" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/>'
                f'{"".join(marks)}</svg><p class="acj-note">{caption}　{len(records):,}記録</p>')
    return f"""<section class="acj-growth" aria-labelledby="acj-growth-title">
<style>
.acj-growth{{box-sizing:border-box;grid-column:1/-1;flex-basis:100%;width:100%;max-width:100%;min-width:0;margin:.5rem auto 1rem;padding:1rem;border:1px solid rgba(128,128,128,.35);border-radius:14px}}
.acj-growth h2{{margin:0;font-size:1.12rem}} .acj-top{{display:flex;align-items:center;justify-content:space-between;gap:.6rem;flex-wrap:wrap}} .acj-value{{font-size:1.65rem;font-weight:700;margin:0;font-variant-numeric:tabular-nums;white-space:nowrap}}
.acj-value small{{font-size:.9rem}} .acj-nav{{display:flex;gap:.4rem;flex-wrap:wrap;margin:.7rem 0 .4rem}}
.acj-nav a{{text-decoration:none;color:inherit;padding:.4rem .8rem;border:1px solid rgba(128,128,128,.4);border-radius:8px;font-size:.9rem}}
.acj-nav a[aria-current=page]{{background:#176c68;color:white;border-color:#176c68}} .acj-plot{{width:100%;height:auto;max-height:270px;display:block}}
.acj-note{{opacity:.8;font-size:.85rem;margin:.35rem 0}} .acj-entry-detail{{display:block;overflow-wrap:anywhere;font-size:.85em;opacity:.8}}
.acj-history-more{{margin:.6rem 0 0;padding:.1rem 0;border-top:1px solid rgba(128,128,128,.25)}} .acj-history-more summary{{cursor:pointer;padding:.75rem .15rem;font-weight:600;color:inherit}} .acj-history-more summary:focus-visible{{outline:2px solid #299a96;outline-offset:2px}} .acj-history-more ol{{margin-top:.3rem}}
</style>
<div class="acj-top"><h2 id="acj-growth-title">成長ポイントの推移</h2><p class="acj-value">{title}</p></div>
<nav class="acj-nav" aria-label="成長履歴の表示期間">{links}</nav>{status}{plot}
<p class="acj-note">成長の変化時と最新同期時の実測値。過去に履歴が保存されていない期間は表示しません。</p>
</section>"""


class _JournalLayoutParser(HTMLParser):
    """Find the real history block without assuming its CSS or tag names."""
    _void = frozenset("area base br col embed hr img input link meta param source track wbr".split())

    def __init__(self, source: str):
        super().__init__(convert_charrefs=True)
        self.line_offsets = [0]
        for line in source.splitlines(keepends=True):
            self.line_offsets.append(self.line_offsets[-1] + len(line))
        self.stack = []
        self.history = []
        self.labels = []
        self.feed(source)
        self.close()

    def position(self):
        row, column = self.getpos()
        return self.line_offsets[row - 1] + column

    def handle_starttag(self, tag, attrs):
        if tag not in self._void:
            self.stack.append({"tag": tag, "start": self.position(), "end": None})

    def handle_startendtag(self, tag, attrs):
        pass

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i]["tag"] == tag:
                for node in self.stack[i:]:
                    node["end"] = self.position()
                del self.stack[i:]
                break

    def handle_data(self, data):
        if any(node["tag"] in ("script", "style", "title") for node in self.stack):
            return
        if _HISTORY_TOKEN.search(data):
            self.history.append((self.position(), self.stack[:]))
        if "最近の出来事" in "".join(data.split()):
            self.labels.append((self.position(), self.stack[:]))


_HISTORY_TOKEN = re.compile(r"(?<!\$)\$(?:\{history\}|history\b)")
_DYNAMIC_TOKEN = re.compile(r"(?<!\$)\$(?:\{([a-z_][a-z_0-9]*)\}|([a-z_][a-z_0-9]*))", re.I)


def place_growth_chart(template: str) -> tuple[str, str]:
    """Put chart before the recent-activity card, not inside the event list.

    Only the template text in memory is changed. The installed HTML asset is
    left untouched. Fail closed for unsupported templates at install preflight.
    """
    parser = _JournalLayoutParser(template)
    if len(parser.history) != 1 or len(_HISTORY_TOKEN.findall(template)) != 1:
        raise ValueError("journal.html must contain one visible history placeholder.")
    position, history_stack = parser.history[0]
    earlier = [item for item in parser.labels if item[0] < position]
    label_stack = earlier[-1][1] if earlier else []
    containers = {"section", "article", "aside", "div"}
    # Prefer a complete, standalone recent-event card shared with its heading.
    # If the surrounding container also holds other status fields, do not lift
    # the chart above those fields; instead insert before the local heading.
    for node in reversed(history_stack):
        if node["tag"] not in containers or node["end"] is None:
            continue
        if label_stack and not any(node is label for label in label_stack):
            continue
        body = template[node["start"]:node["end"]]
        identifiers = {a or b for a, b in _DYNAMIC_TOKEN.findall(body)}
        if identifiers == {"history"}:
            index = node["start"]
            return template[:index] + "${acj_chart}\n" + template[index:], "before recent activity card"
    # A known heading may directly precede the list in a shared main/card.
    for node in reversed(label_stack):
        if node["tag"] in {"h1", "h2", "h3", "h4", "h5", "h6", "div", "p", "header"}:
            if node["end"] is not None and node["end"] < position:
                index = node["start"]
                return template[:index] + "${acj_chart}\n" + template[index:], "before recent activity heading"
    # Some versions expose only a history container, without a text heading.
    # Insert before that complete container rather than inside an ordered list.
    for node in reversed(history_stack):
        if node["tag"] in containers and node["end"] is not None:
            identifiers = {a or b for a, b in _DYNAMIC_TOKEN.findall(template[node["start"]:node["end"]])}
            if identifiers == {"history"}:
                index = node["start"]
                return template[:index] + "${acj_chart}\n" + template[index:], "before history container"
    # A placeholder directly under main/body is also a valid block boundary.
    if history_stack and history_stack[-1]["tag"] in {"main", "body", "section", "article", "div"}:
        match = _HISTORY_TOKEN.search(template, position)
        if match:
            index = match.start()
            return template[:index] + "${acj_chart}\n" + template[index:], "before history placeholder"
    raise ValueError("Could not safely locate the recent activity block.")


def render_history(entries: list[dict], notices: list[str]) -> str:
    # Preserve all 30 events the previous page displayed; show the newest five
    # initially, with the remainder available in a native expandable section.
    rows = entries[:30]
    first = "".join(render_entry(entry) for entry in rows[:5])
    remaining = "".join(render_entry(entry) for entry in rows[5:])
    history = f'<ol>{first}</ol>' if first else '<p>記録はまだありません。</p>'
    if remaining:
        history += (f'<details class="acj-history-more"><summary>残り{len(rows) - 5}件を表示</summary>'
                    f'<ol start="6">{remaining}</ol></details>')
    return history + "".join(f'<p class="acj-note">{escape(note)}</p>' for note in notices)


def insert_chart(page: str, chart: str) -> str:
    # The existing HTML/photo assets are kept intact. Use the main container
    # when the installed template has one; otherwise insert before body close.
    for tag in ("</main>", "</body>"):
        position = page.lower().rfind(tag)
        if position >= 0:
            return page[:position] + chart + page[position:]
    return page + chart


def render_entry(entry: dict) -> str:
    label = entry["label"] if "label" in entry else entry_label(entry["kind"], entry["quantity"])
    detail = f'<small class="acj-entry-detail">{escape(entry["detail"])}</small>' if entry.get("detail") else ""
    return f'<li><strong>{escape(label)}</strong>{detail}<time>{local_time(entry["synced_at"])} JST</time></li>'



class MediaReport(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    report_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    kind: Literal["book", "movie"]
    title: str = Field(min_length=1, max_length=255)
    reported_at: int = Field(ge=1704067200, le=4102444800)
    result: int = Field(ge=0, le=8)
    points_added: int | None = Field(default=None, ge=0, le=3)
    total_points: int | None = Field(default=None, ge=0, le=9999)

    @model_validator(mode="after")
    def check_report(self):
        if (not self.title.strip() or len(self.title.encode("utf-8")) > 255
                or any(ord(c) < 32 or ord(c) == 127 for c in self.title)):
            raise ValueError("Invalid title")
        if self.result == 0:
            if not self.points_added or self.total_points is None or self.total_points < self.points_added:
                raise ValueError("Missing award receipt")
        elif self.result == 4:
            if self.points_added != 0 or self.total_points != 9999:
                raise ValueError("Invalid full-growth receipt")
        elif self.points_added is not None or self.total_points is not None:
            raise ValueError("Unconfirmed or rejected action cannot claim points")
        return self


def media_payload(data: MediaReport) -> dict:
    return {
        "report_id": str(UUID(data.report_id)),
        "kind": data.kind, "title": data.title,
        "reported_at": datetime.fromtimestamp(data.reported_at, timezone.utc).isoformat(),
        "result": data.result, "points_added": data.points_added, "total_points": data.total_points,
    }


def same_media_report(stored: dict, payload: dict) -> bool:
    return (all(stored.get(k) == v for k, v in payload.items() if k != "reported_at")
            and datetime.fromisoformat(stored["reported_at"]) == datetime.fromisoformat(payload["reported_at"]))


@router.post("/media")
async def put_media(data: MediaReport, x_magatoki_bear_token: str = Header(default="")):
    require_secret("MAGATOKI_BEAR_ACCESS_TOKEN", x_magatoki_bear_token)
    payload = media_payload(data)
    try:
        async with database() as db:
            inserted = await db.post("aciel_journal_media", json=payload, headers={
                "Prefer": "resolution=ignore-duplicates,return=representation",
            })
            inserted.raise_for_status()
            rows = inserted.json() if inserted.content else []
            if not rows:
                existing = await db.get("aciel_journal_media", params={
                    "report_id": f"eq.{payload['report_id']}",
                    "select": ",".join(payload.keys()), "limit": 1,
                })
                existing.raise_for_status()
                rows = existing.json()
            if not rows:
                raise HTTPException(502, "Report storage not confirmed")
            if not same_media_report(rows[0], payload):
                raise HTTPException(409, "Report ID already belongs to different content")
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        raise HTTPException(502, "Report storage is unavailable") from None
    return {"ok": True}


def media_result_label(row: dict) -> str:
    result = row["result"]
    if result == 0:
        return f"成長 +{row['points_added']}点"
    if result == 4:
        return "成長上限・加点なし"
    return {
        1: "睡眠中・加点なし", 2: "別の動作中・加点なし",
        3: "成長保存エラー", 5: "加点未確認", 6: "日付未確認",
        7: "アクション・加点未確認", 8: "アクション未開始・加点なし",
    }.get(result, "加点未確認")


async def load_media(db: httpx.AsyncClient) -> dict:
    """Keep books and films separately discoverable, regardless of activity mix."""
    output = {}
    for kind in ("book", "movie"):
        response = await db.get("aciel_journal_media", params={
            "select": "report_id,kind,title,reported_at,result,points_added,total_points",
            "kind": f"eq.{kind}", "order": "reported_at.desc,report_id.desc", "limit": 30,
        })
        response.raise_for_status()
        output[kind] = response.json()
    return output


def media_panel(records: dict, failed: bool) -> str:
    def entry(row):
        return (f'<li><strong>{escape(row["title"])}</strong>'
                f'<small>{local_time(row["reported_at"])} JST · {escape(media_result_label(row))}</small></li>')
    sections = []
    for kind, label in (("book", "読書"), ("movie", "映画鑑賞")):
        rows = records.get(kind, [])
        first = "".join(entry(row) for row in rows[:3])
        rest = "".join(entry(row) for row in rows[3:])
        content = f"<ul>{first}</ul>" if first else "<p>まだ記録はありません。</p>"
        if rest:
            content += f'<details><summary>残り{len(rows)-3}件を表示</summary><ul>{rest}</ul></details>'
        sections.append(f'<div class="acj-media-group"><h3>{label}</h3>{content}</div>')
    if failed:
        sections = ['<p class="acj-note">作品の記録を取得できませんでした。</p>']
    return f"""<section class="acj-media" aria-labelledby="acj-media-label">
<style>
.acj-media{{box-sizing:border-box;width:100%;min-width:0;grid-column:1/-1;flex-basis:100%;margin:.5rem auto 1rem;padding:1rem;border:1px solid rgba(128,128,128,.35);border-radius:14px}}
.acj-media h2{{font-size:1.12rem;margin:0 0 .7rem}} .acj-media h3{{font-size:1rem;margin:0 0 .45rem}}
.acj-media-grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,240px),1fr));gap:1rem}}
.acj-media-group{{min-width:0}} .acj-media-group ul{{list-style:none;padding:0;margin:0}}
.acj-media-group li{{display:block;border-bottom:1px solid rgba(128,128,128,.23);padding:.55rem 0;overflow-wrap:anywhere}}
.acj-media-group small{{display:block;font-size:.78rem;opacity:.75;line-height:1.4;margin-top:.2rem}}
.acj-media-group summary{{cursor:pointer;padding:.65rem 0}} .acj-media-group p{{font-size:.85rem;opacity:.8}}
</style><h2 id="acj-media-label">文化体験の記録</h2>
<div class="acj-media-grid">{"".join(sections)}</div>
<p class="acj-note">各種類の最新30件まで表示。作品名の報告とAcielの加点は別に記録されます。</p></section>"""


@router.get("", response_class=HTMLResponse)
async def journal(request: Request, credentials: HTTPBasicCredentials | None = Depends(basic),
                  period: Literal["7", "30", "all"] = "30"):
    now = datetime.now(jst)
    start = period_start(period, now)
    growth_rows = []
    growth_available = True
    notices = []
    media_records = {}
    media_failed = False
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
                try:
                    entries.extend(await field_entries(db))
                except (httpx.HTTPError, ValueError, KeyError, TypeError):
                    notices.append("調査結果を読み込めませんでした。")
                try:
                    growth_rows = await growth_series(db, state, start)
                    entries.extend(await recent_growth(db, state))
                except (httpx.HTTPError, ValueError, KeyError, TypeError):
                    growth_available = False
                    growth_rows = []
                    notices.append("成長変化の記録を読み込めませんでした。")
            try:
                media_records = await load_media(db)
                for kind, rows in media_records.items():
                    label = "読書" if kind == "book" else "映画鑑賞"
                    entries.extend(dict(kind=8, label=f"{label}：{row['title']}",
                                        detail=media_result_label(row), synced_at=row["reported_at"])
                                   for row in rows)
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                media_failed = True
                media_records = {}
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
    values["history"] = render_history(entries, notices)
    values["image"] = base64.b64encode((files / f"{art}.png").read_bytes()).decode("ascii")
    template = (files / "journal.html").read_text(encoding="utf-8")
    refresh = escape(request.url.path + f"?period={period}", quote=True)
    chart = growth_chart(growth_rows, state, start, now, period, request.url.path, growth_available)
    chart += media_panel(media_records, media_failed)
    try:
        placed, _ = place_growth_chart(template)
    except ValueError:
        # If a future template changes unexpectedly, keep the page functional.
        page = insert_chart(Template(template).substitute(values, refresh=refresh), chart)
    else:
        page = Template(placed).substitute(values, refresh=refresh, acj_chart=chart)
    return HTMLResponse(page, headers=private_headers)
