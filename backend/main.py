# main.py
# ─────────────────────────────────────────────────────────────────────────────
# FastAPI アプリのエントリーポイント。
# ここには「ルーティング定義」と「起動 / 停止制御」のみを記述する。
# ビジネスロジックはすべて services/* に委譲する。
# ─────────────────────────────────────────────────────────────────────────────
import os
import re
import json
import asyncio
import base64
import random
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone


def _memory_mb() -> float:
    """Linux /proc から現在プロセスのRSS(MB)を取得。追加依存なし。"""
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024.0
    except Exception:
        pass
    return -1.0


def _log_memory(label: str) -> None:
    mb = _memory_mb()
    if mb >= 0:
        print(f"[MEM] {label}: {mb:.1f} MB")
    else:
        print(f"[MEM] {label}: unavailable")


def _log_runtime_diag(label: str) -> None:
    """RSSとWebSocket/asyncio Task数を同じ瞬間に記録する診断専用ログ。"""
    mb = _memory_mb()
    try:
        avatar_ws = len(state.manager.active_connections)
    except Exception:
        avatar_ws = -1
    try:
        hud_ws = len(glasses_hud_manager.active_connections)
    except Exception:
        hud_ws = -1
    try:
        tasks = asyncio.all_tasks()
        task_total = len(tasks)
        task_pending = sum(1 for t in tasks if not t.done())
    except Exception:
        task_total = -1
        task_pending = -1

    mem_text = f"{mb:.1f}MB" if mb >= 0 else "unavailable"
    print(
        f"[DIAG] {label}: MEM={mem_text} "
        f"avatar_ws={avatar_ws} hud_ws={hud_ws} "
        f"tasks={task_total} pending={task_pending}"
    )

from dotenv import load_dotenv
load_dotenv()                                    # ← ここに移動（importの直後、他のservices importより前）


from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse, JSONResponse
from pydantic import BaseModel

from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_core.messages import HumanMessage, AIMessage
from services.resilient_llm import build_fast_llm

# ─── Gemini無料枠フォールバック時のひとこと ───
# used_fallback フラグが立った回にランダムで1つ選び、ai_responseの末尾に添える。
FALLBACK_QUIPS = [
    "（あ、今のは無料枠オーバーでOpenAIさんに助けてもらったよ！）",
    "（えへへ、Geminiの無料枠を使い切っちゃったみたい。ピンチヒッターありがとう！）",
    "（今のひとこと、実はOpenAIさんにバトンタッチしてもらいました〜！）",
]
from langchain_community.tools.tavily_search import TavilySearchResults as TavilySearch
from apscheduler.schedulers.asyncio import AsyncIOScheduler

# ─── services インポート ───
import services.state as state
from services.tts import generate_tts
from services.emotion import (
    fetch_weather_by_location,
    fetch_weather_job,
    shift_emotion_by_conversation,
    build_emotion_context,
    get_calendar_context,
    get_growth_context,
)
from services.location import locate_current_position, judge_magatoki_sector
from services.memory import (
    save_episode_memory,
    get_recent_episodes,
    maybe_save_episode,
    update_episode_image_url,
    find_episode_image_by_location,
    find_episode_image_by_proximity,
    check_nearby_spot,
    register_memory_spot,
    get_active_agent_memos,
    mark_memos_as_consumed,
    get_user_profile,
    save_username_to_db,
    save_user_profile_field,
    should_generate_ai_news_today,
    detect_meal_mention,
    save_meal_log,
    get_recent_meal_logs,
    build_meal_context,
    should_check_meal_reminder,
)

from services.glasses.hud_status import glasses_hud_manager

from services.snap import generate_snap, upload_to_supabase_storage
from services.books import fetch_book_by_isbn, save_reading_log
from services.character_bible import generate_mind_profile, generate_growth_note
from services import timeline
from services import prompt_builder
from services.scheduler import (
    auto_research_job,
    proactive_talk_job,
    trigger_proactive_speech,
    calendar_prep_job,
    daily_ai_news_job,
    meal_reminder_job,
    reminder_prep_job,
    weather_prep_job,
    spot_proximity_job,
    calendar_upcoming_job,
)
from services.reminders import get_upcoming_reminders
from services.health import save_daily_steps, get_recent_steps, build_step_context, get_step_history
from services.journey import apply_daily_steps, apply_realtime_steps, announce_milestone, get_journey_status, get_journey_progress, current_position, journey_day_count, get_journey_full_status, compose_haiku_for_current_station, reset_journey
from services.weather_radar import fetch_radar_tile
from services.profile import build_memory_base
from services.user_growth import get_recent_growth_notes
from services.persona import (
    load_rukiruki_persona,
    load_magatoki_context,
    build_dynamic_constraints,
)

# agents モジュール（既存のまま）
from agents.router import analyze_and_route
from agents.graph import build_rukiruki_graph

# ─── LLM / ツール ───
# モデルは .env の LLM_MODEL_FAST で一括管理（nodes.py / router.py と同じ環境変数）。
# 2026-07-05: Router/Agent/Evaluator/Vision系はコスト最適化とプロバイダー分散のため
# OpenAIからGeminiへ移行（Synthesizer=llm_synthはOpenAIのまま維持）。
# 2026-07-05追記: Gemini無料枠のレート制限/クォータ枯渇時にOpenAI(gpt-4o-mini)へ
# 自動フォールバックするResilientLLMに変更（弱点解消）。
llm = build_fast_llm(temperature=0.8, name="MAIN-LLM")
search_tool = TavilySearch(max_results=2)  # type: ignore
llm_with_tools = llm.bind_tools([search_tool, locate_current_position])

# 起動時に一度だけ読み込む知識ベース
MAGATOKI_KNOWLEDGE = load_magatoki_context()

# APScheduler
scheduler = AsyncIOScheduler()

# LangGraph グラフ（lifespan で初期化）
rukiruki_graph = None


# ─────────────────────────────────────────────────────────────────────────────
# ライフサイクル管理
# ─────────────────────────────────────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    global rukiruki_graph
    rukiruki_graph = build_rukiruki_graph()
    _log_memory("startup after graph")

    # Even G2の歩数バッジ用キャッシュを起動時に一度だけDBから初期化する。
    # これが無いと、Render再起動直後は次にhealth_updateが叩かれる（＝翌日0時）
    # までバッジが空のままになってしまう。
    try:
        recent = await get_recent_steps(days=1)
        if recent:
            state.latest_step_count = recent[0].get("steps")
    except Exception as e:
        print(f"[起動時] 歩数キャッシュの初期化に失敗しました: {e}")

    # 東海道の旅：現在地キャッシュも同様に起動時にDBから初期化する
    # （latest_step_countと同じ理由。これを忘れていたため、Render再起動後は
    # 次のhealth_updateまでバッジから旅の位置情報が消えてしまっていた）。
    try:
        progress = await get_journey_progress()
        pos = current_position(progress["total_distance_km"])
        day_count = journey_day_count(progress["started_at"]) if progress["started_at"] else 1
        state.latest_journey_summary = f"{pos['last_station']['name']} {progress['total_distance_km']:.1f}km（第{day_count}日目）"
        state.latest_journey_ratio = pos["progress_ratio"]
        state.latest_journey_distance_km = float(progress["total_distance_km"])
        state.latest_journey_day_count = day_count
        state.latest_journey_current_station = pos["last_station"]
        state.latest_journey_next_station = pos["next_station"]
        if not hasattr(state, "latest_journey_haiku"):
            state.latest_journey_haiku = ""
    except Exception as e:
        print(f"[起動時] 旅の現在地キャッシュの初期化に失敗しました: {e}")

    # FastAPI が動いているイベントループを保持する。
    # APScheduler はスレッドプールから起動するため、
    # asyncio.create_task は使えない。run_coroutine_threadsafe で橋渡しする。
    loop = asyncio.get_event_loop()

    def _run(coro_fn, *args):
        asyncio.run_coroutine_threadsafe(coro_fn(*args), loop)

    scheduler.add_job(
        lambda: _run(fetch_weather_job),
        "interval", minutes=30,
    )
    # 2026-09-01 診断: 15分ごとの自動Webリサーチは一旦停止。
    # Tavily検索 + LLM要約 + DB保存を常駐バックエンドで繰り返す必要性が低く、
    # Render再起動との時間的相関も見えたため、安定性確認中は実行しない。
    # 必要なら後で「1日1回」または「アプリ起動時」に戻せる。
    # scheduler.add_job(
    #     lambda: _run(auto_research_job, llm),
    #     "interval", minutes=15,
    # )
    # 2026-08-08: 「1分間無言だったら雑談で話しかける」proactive_talk_jobの定期実行は廃止。
    # 意味のある変化（カレンダー予定・リマインダー期限・天気急変など）があった時だけ
    # 声をかける方針に変更したため。calendar_prep_job/reminder_prep_job/weather_prep_job/
    # meal_reminder_jobは[INITIAL_GREETING]駆動のまま変更なし（下記参照）。
    # proactive_talk_job / trigger_proactive_speech 関数自体はscheduler.py・
    # websocket_endpoint内に残っているが、呼び出し元が無いため実行されない。
    #
    # 2026-08-08追加: 「意味のある変化」の新規2種類。どちらもLLM呼び出しなしの
    # 機械的判定のみなので、他のcron（15分・30分おき）より短い間隔でも問題ない。
    # STEP7.9 TEST: 自律発話を完全停止。スポット接近/予定30分前ジョブは登録しない。
    # scheduler.add_job(lambda: _run(spot_proximity_job), "interval", minutes=2)
    # scheduler.add_job(lambda: _run(calendar_upcoming_job), "interval", minutes=5)
    print("[STEP7.9] autonomous speech jobs: OFF")
    # 無料Renderでもメモリ推移を追える軽量診断ログ。
    scheduler.add_job(
        lambda: _log_runtime_diag("periodic"),
        "interval", minutes=5,
    )
    # ⚠️ calendar_prep_job と daily_ai_news_job は、いずれもRender無料プランのスリープで
    # cronが時刻通りに動かないため、固定時刻のcron登録は廃止。
    # 代わりに [INITIAL_GREETING] 時に呼び出す方式に統一済み
    # （下記 /api/chat 内の is_initial_greeting 分岐を参照）。
    _log_memory("before scheduler start")
    scheduler.start()
    _log_runtime_diag("startup")
    print("[STEP7.10] connection/task diagnostic: ON")
    print("─── [APScheduler] 脳内情報調査部およびルキルキ随伴自発同期システムが自律常駐を開始しました ───")
    yield
    scheduler.shutdown()
    print("─── [APScheduler] スケジューラを停止しました ───")


# ─────────────────────────────────────────────────────────────────────────────
# FastAPI アプリ定義
# ─────────────────────────────────────────────────────────────────────────────
app = FastAPI(
    title="MagatokiLab RukiRuki XR Gateway [Production v7 - Refactored]",
    lifespan=lifespan,
)

cors_origins_env = os.getenv(
    "CORS_ORIGINS",
    "http://localhost:3000,https://ar-ai-portal.vercel.app",
)
origins = [o.strip() for o in cors_origins_env.split(",")]

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ─── グラス連携ルーター登録（2026-08-03追加） ───
# 既存の /api/chat, /ws/avatar には一切手を加えず、
# services/glasses/voice_stream.py 側から遅延importで /api/chat を呼び出す
# 独立したエンドポイント（/ws/glasses/voice）を追加するだけ。
from services.glasses.voice_stream import router as glasses_router
app.include_router(glasses_router)
from services.glasses.hud_status import router as glasses_hud_router
app.include_router(glasses_hud_router)
from services.glasses.stt import router as glasses_stt_router
app.include_router(glasses_stt_router)

# ─────────────────────────────────────────────────────────────────────────────
# Pydantic モデル
# ─────────────────────────────────────────────────────────────────────────────
class HistoryItem(BaseModel):
    role: str
    text: str
    timestamp: str | None = None


class ChatMessage(BaseModel):
    message: str
    wallet_address: str | None = None
    image_base64: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    # STEP7.21: iPhone側で逆ジオコーディング済みの現在地名。
    # 未送信なら既存スマホ版の挙動をそのまま維持する。
    location_name: str | None = None
    history: list[HistoryItem] | None = None


class TTSRequest(BaseModel):
    text: str


class MemoryImagePayload(BaseModel):
    wallet_address: str | None = None
    image_url: str
    # 📷ボタンを押す直前のユーザー発話。「これ食べてる」のような食事の話と一緒に撮られた場合、
    # この発話をきっかけに食事写真としての判定（Vision解析）を行い meal_logs に紐付ける。
    recent_user_text: str = ""


class MemoryPhotoRequest(BaseModel):
    arweave_tx_id: str = ""
    image_url: str


class SnapRequest(BaseModel):
    member_name: str
    # 2026-07-06追加：指定すると2キャラクター一緒のスナップになる（任意）
    member_name_2: str | None = None
    camera_image: str
    wallet_address: str | None = None


# 2026-07-10追加：MetaMask接続が不安定な環境向けのパスワード認証回避策（テスト運用限定）
class PasswordAuthRequest(BaseModel):
    password: str


# 2026-08-09追加：iOSショートカットからの歩数Webhook用。ブラウザ側の認証とは別に、
# 誰でも叩けるURLにならないよう簡易シークレットで保護する。
class HealthUpdatePayload(BaseModel):
    date: str          # "YYYY-MM-DD"
    steps: int
    secret: str


class BookLogPayload(BaseModel):
    isbn: str | None = None
    title: str
    author: str | None = None
    publisher: str | None = None
    price: int | None = None
    cover_url: str | None = None
    genre: str | None = None
    series_title: str | None = None
    volume: str | None = None
    published_year: int | None = None


# ─────────────────────────────────────────────────────────────────────────────
# ヘルスチェック
# ─────────────────────────────────────────────────────────────────────────────
@app.get("/")
def read_root():
    return {"status": "healthy", "message": "RukiRuki Dynamic Sync Gateway Online"}


# ─────────────────────────────────────────────────────────────────────────────
# TTS エンドポイント
# ─────────────────────────────────────────────────────────────────────────────
@app.post("/api/tts")
async def tts_endpoint(payload: TTSRequest):
    audio_base64 = await generate_tts(payload.text)
    return {"audio_data": audio_base64}


# ─────────────────────────────────────────────────────────────────────────────
# 食事記録の抽出・保存（孤食ロボット機能）
# ユーザー発話に食事キーワードが含まれていたとき、main.py の /api/chat から
# fire-and-forget で呼ばれる。LLMに軽く内容を整理させてから meal_logs に保存する。
# ─────────────────────────────────────────────────────────────────────────────
async def _extract_and_save_meal_log(
    user_text: str, llm, lat: float | None, lng: float | None
) -> None:
    extract_prompt = (
        "次のユーザー発言から、食事に関する情報だけを抜き出してJSON形式で返してください。\n"
        "出力は厳密にJSONのみ（説明文や前置き、Markdownのコードブロックは禁止）。\n"
        '{"description": "食べた物の短い説明（10〜20文字程度。例: コンビニのおにぎり）", '
        '"meal_type": "breakfast/lunch/dinner/snackのいずれか。不明ならnull", '
        '"is_alone": "一人で食べたと明言・推測できればtrue、誰かと食べたならfalse、不明ならnull", '
        '"healthiness": "good（野菜・自炊・バランス良い）/so-so（普通）/junk（コンビニ・ジャンク・インスタント）。不明ならnull"}\n\n'
        f"ユーザー発言: {user_text}"
    )
    try:
        response = await llm.ainvoke(extract_prompt)
        clean    = re.sub(r"```json|```", "", response.content.strip()).strip()
        data     = json.loads(clean)

        description = data.get("description", "")
        if not description:
            return  # 食事の具体的な内容が抽出できなかった場合は保存しない

        await save_meal_log(
            description=description,
            meal_type=data.get("meal_type"),
            is_alone=data.get("is_alone"),
            healthiness=data.get("healthiness"),
            lat=lat,
            lng=lng,
        )
    except json.JSONDecodeError:
        print("[食事記録] LLM応答のJSON解析に失敗しました")
    except Exception as e:
        print(f"[食事記録] 抽出エラー: {e}")


async def _extract_and_save_meal_log_with_photo(
    user_text: str, image_url: str, llm
) -> None:
    """
    📷ボタンで撮った写真と、その直前のユーザー発話（食事キーワードを含む）から、
    Vision解析で食事内容を判定し meal_logs に画像付きで保存する。
    写真に食べ物が写っていないと判定された場合は保存しない
    （「これ食べてる」と言いつつ無関係な写真を撮った場合の誤登録を防ぐため）。
    """
    vision_prompt = (
        "この画像を見て、食事や飲食物が写っているか判定し、JSON形式で返してください。\n"
        "出力は厳密にJSONのみ（説明文や前置き、Markdownのコードブロックは禁止）。\n"
        '{"is_food": true/false, '
        '"description": "写っている食事の短い説明（10〜20文字程度。例: コンビニのおにぎりとお茶）。'
        'is_foodがfalseならnullでよい", '
        '"healthiness": "good（野菜・自炊・バランス良い）/so-so（普通）/junk（コンビニ・ジャンク・インスタント）。'
        'is_foodがfalseまたは不明ならnull"}\n\n'
        f"参考：ユーザーは「{user_text}」と言っていました。"
    )
    try:
        response = await llm.ainvoke([
            HumanMessage(content=[
                {"type": "text",      "text": vision_prompt},
                # 辞書形式はOpenAI/Gemini両対応（フォールバック時にOpenAIでも動くようにするため）
                {"type": "image_url", "image_url": {"url": image_url}},
            ])
        ])
        clean = re.sub(r"```json|```", "", response.content.strip()).strip()
        data  = json.loads(clean)

        if not data.get("is_food"):
            print("[食事記録(写真)] 食事と判定されなかったため保存しませんでした")
            return

        description = data.get("description") or "撮影された食事"
        # meal_type / is_alone はテキストからも軽く推測したいが、ここでは写真判定を主とし、
        # 詳細な時間帯・人数の推測は省略する（テキスト版 _extract_and_save_meal_log と違い、
        # ここはVision判定のコストを抑えるための簡易版）。
        await save_meal_log(
            description=description,
            healthiness=data.get("healthiness"),
            image_url=image_url,
        )
        print(f"[食事記録(写真)] 保存しました: {description}")
    except json.JSONDecodeError:
        print("[食事記録(写真)] LLM応答のJSON解析に失敗しました")
    except Exception as e:
        print(f"[食事記録(写真)] 抽出エラー: {e}")


# ─────────────────────────────────────────────────────────────────────────────
# チャットエンドポイント
# ─────────────────────────────────────────────────────────────────────────────
_JP_SCRIPT = re.compile(r"[ぁ-ゟァ-ヿ㐀-䶿一-鿿]")
_EN_RETRY = "I couldn't finish that reply. Could you ask me again?"


def _english_turn(message: str, history: list[HistoryItem] | None) -> bool:
    # 現在の発話を優先し、言語の手掛かりが薄い相づちだけ履歴を参照。
    def classify(text: str) -> bool | None:
        if _JP_SCRIPT.search(text):
            return False
        words = re.findall(r"[A-Za-z]+(?:['’][A-Za-z]+)?", text.lower())
        if not words or words in (["ok"], ["okay"]):
            return None
        return True

    if message in {"[GLASSES_SUMMON]", "[INITIAL_GREETING]"}:
        return False
    language = classify(message)
    if language is not None:
        return language
    for item in reversed(history or []):
        if item.role == "user":
            language = classify(item.text)
            if language is not None:
                return language
    return False



def _image_translation_language(message: str) -> str | None:
    """画像翻訳の依頼で明示された日英の翻訳先を返す。"""
    japanese = re.search(
        r"(英語|日本語)\s*(?:に|へ|で)\s*(?:翻訳|訳し|訳す|訳せ|訳を)"
        r"|(英訳|和訳)\s*(?:して|しろ|お願い|を|できる|[。！？!?]|$)",
        message,
    )
    if japanese:
        return "en" if (japanese.group(1) or japanese.group(2)) in {"英語", "英訳"} else "ja"
    english = re.search(r"\btranslate\b[^.!?]*?\b(?:to|into)\s+(English|Japanese)\b", message, re.I)
    if english:
        return "en" if english.group(1).lower() == "english" else "ja"
    return None


# The watch's bear conversation uses its own model and does not enter Ruki's graph.
from services.magatoki_muse_route import router as magatoki_muse_router
app.include_router(magatoki_muse_router)
from services.magatoki_bear_photo import router as magatoki_bear_photo_router
app.include_router(magatoki_bear_photo_router)

from services.aciel_journal import router as aciel_journal_router
app.include_router(aciel_journal_router)

from services.aciel_field import router as aciel_field_router
app.include_router(aciel_field_router)


@app.post("/api/chat")
async def chat_endpoint(payload: ChatMessage):
    _log_memory("CHAT start")
    state.last_user_interaction = datetime.now(timezone.utc)

    user_text      = payload.message
    wallet_address = payload.wallet_address
    image_base64   = payload.image_base64
    translation_language = _image_translation_language(user_text) if image_base64 else None
    print(f"[CAMERA CHECK] attached={bool(image_base64)} base64_chars={len(image_base64 or '')} target={translation_language or '-'}", flush=True)
    english = (
        translation_language == "en"
        if translation_language is not None
        else _english_turn(user_text, payload.history)
    )
    lat            = payload.latitude
    lng            = payload.longitude
    location_name  = (payload.location_name or "").strip()[:120]

    # ── 場所登録フロー（2ターン完結） ──
    register_keywords = ["ここを登録", "この場所を登録", "登録して", "ここを覚えて", "ここを刻んで"]
    session_key = wallet_address or "anonymous"

    pending_data = state.registration_pending.get(session_key, {})

    # ── ターン3: 読みを受け取って登録完了 ──
    if pending_data.get("waiting_reading"):
        name_reading = user_text.strip()
        pending      = state.registration_pending.pop(session_key)
        spot_name    = pending["name"]
        success      = await register_memory_spot(
            spot_name, pending["lat"], pending["lng"],
            name_reading=name_reading
        )
        reply_text = (
            f"『{spot_name}』（{name_reading}）として登録しました。"
            f"次回ここに来たとき、記憶を刻むか聞きますね。||EFFECT:sakura||"
            if success
            else "ごめんなさい、登録に失敗しました。もう一度試してみてください。||EFFECT:cyber||"
        )
        if english:
            reply_text = (
                "I've registered this place. Next time you visit, I'll ask if you want to save a memory."
                if success else "I couldn't register this place. Please try again."
            )
        await state.manager.broadcast({"type": "status", "status": "talking", "text": reply_text})
        audio = await generate_tts(reply_text, language="en" if english else None)
        await state.manager.broadcast({"type": "status", "status": "idle"})
        return {
            "reply":          re.sub(r"\|\|EFFECT:.*?\|\|", "", reply_text).strip(),
            "audio_data":     audio,
            "spatial_effect": "sakura" if success else "cyber",
            "spot_proposal":  "",
            "arweave_tx_id":  "",
            "status":         "success",
        }

    # ── ターン2: 名前を受け取って読みを聞く ──
    if pending_data.get("waiting"):
        spot_name = user_text.strip()
        state.registration_pending[session_key] = {
            "waiting_reading": True,
            "name":   spot_name,
            "lat":    pending_data["lat"],
            "lng":    pending_data["lng"],
        }
        ask_text = f"『{spot_name}』ですね！ひらがなで読み方を教えてもらえますか？||EFFECT:cyber||"
        if english:
            ask_text = "How do you pronounce that name? Please give me the reading in hiragana."
        await state.manager.broadcast({"type": "status", "status": "talking", "text": ask_text})
        audio = await generate_tts(ask_text, language="en" if english else None)
        await state.manager.broadcast({"type": "status", "status": "idle"})
        return {
            "reply":          re.sub(r"\|\|EFFECT:.*?\|\|", "", ask_text).strip(),
            "audio_data":     audio,
            "spatial_effect": "cyber",
            "spot_proposal":  "",
            "arweave_tx_id":  "",
            "status":         "success",
        }

    if any(k in user_text for k in register_keywords):
        if lat is not None and lng is not None:
            state.registration_pending[session_key] = {"waiting": True, "lat": lat, "lng": lng}
            ask_text = "この場所にどんな名前をつけますか？||EFFECT:cyber||"
            await state.manager.broadcast({"type": "status", "status": "talking", "text": ask_text})
            audio = await generate_tts(ask_text)
            await state.manager.broadcast({"type": "status", "status": "idle"})
            return {
                "reply":          "この場所にどんな名前をつけますか？",
                "audio_data":     audio,
                "spatial_effect": "cyber",
                "spot_proposal":  "",
                "arweave_tx_id":  "",
                "status":         "success",
            }
        else:
            no_gps = "GPSが取得できていません。位置情報の許可を確認してください。||EFFECT:cyber||"
            await state.manager.broadcast({"type": "status", "status": "talking", "text": no_gps})
            audio = await generate_tts(no_gps)
            await state.manager.broadcast({"type": "status", "status": "idle"})
            return {
                "reply":          "GPSが取得できていません。位置情報の許可を確認してください。",
                "audio_data":     audio,
                "spatial_effect": "cyber",
                "spot_proposal":  "",
                "arweave_tx_id":  "",
                "status":         "success",
            }

    await state.manager.broadcast({"type": "status", "status": "thinking"})

    # ── G2スマートグラスからの召喚 ──
    is_glasses_summon = user_text == "[GLASSES_SUMMON]"

    if is_glasses_summon:
        user_text = (
            "（システム絶対指示：まがときさんがスマートグラスからあなたを呼び出しました。"
            "ARカードやカメラについては言及せず、すぐそばに現れたような自然な短い挨拶を、"
            "親しみのある丁寧語で返してください。URLの出力は厳禁です。）"
        )

    # ── 初期挨拶置換 ──
    is_initial_greeting = user_text == "[INITIAL_GREETING]"
    if is_initial_greeting:
        user_text = (
            "（システム絶対指示：まがときさんがARカメラをターゲットにかざし、あなたが現実世界に出現した"
            "【最初の瞬間】です。実体化できた喜びと、まがときさんを歓迎する気の利いた挨拶を短く"
            "親しみのある丁寧語で呟いてください。空間エフェクトタグの埋め込みを忘れないでください。"
            "URLの出力は厳禁です。）"
        )
        # カレンダー先回り提案チェック（fire-and-forget）。
        # 通常の挨拶応答をブロックしないよう非同期タスクとして投げる。
        # 内部で「前回チェックから6時間経過しているか」を判定するので、
        # アプリを開くたびに呼んでも問題ない（間隔が空いていなければ即returnする）。
        # ⚠️ 挨拶の音声再生と被って上書きされないよう、8秒待ってから発火する。
        async def _delayed_calendar_check():
            await asyncio.sleep(8)
            await calendar_prep_job(llm)
        # STEP7.9 TEST: autonomous speech OFF
        # asyncio.create_task(_delayed_calendar_check())

        # AI情報ダイジェストの生成チェック（fire-and-forget）。
        # 当初はAPSchedulerのcronで毎日5:00 JSTに固定実行していたが、
        # Render無料プランはその時刻にスリープしていることが多く、
        # 実行が空振りするリスクが高かった。calendar_prep_job と同じ方式に変更し、
        # 「アプリが開かれたタイミング」で「今日の分がまだ無いか」を判定して生成する。
        # 検索・LLM要約に数秒〜十数秒かかるため、挨拶の音声再生とは被らないよう
        # calendar_prep_job より少し後ろ（15秒後）にずらして発火する。
        async def _delayed_ai_news_check():
            await asyncio.sleep(15)
            if await should_generate_ai_news_today():
                await daily_ai_news_job(llm)
        # STEP7.9 TEST: autonomous speech OFF
        # asyncio.create_task(_delayed_ai_news_check())

        # 食事リマインダーチェック（fire-and-forget・孤食ロボット機能）。
        # 今が食事時間帯（朝/昼/晩）で、まだ今日その食事の記録が無ければ
        # 「一緒に食べている気分」になれる一言を自発的に届ける。
        # calendar_prep_job(8秒) / daily_ai_news_job(15秒) よりさらに後ろ（22秒後）にずらす。
        async def _delayed_meal_check():
            await asyncio.sleep(22)
            await meal_reminder_job(llm)
        # STEP7.9 TEST: autonomous speech OFF
        # asyncio.create_task(_delayed_meal_check())

        # 軽量リマインダーの期限通知チェック（fire-and-forget）。
        # calendar_prep_job(8秒) / daily_ai_news_job(15秒) / meal_reminder_job(22秒)
        # よりさらに後ろ（29秒後）にずらす。
        async def _delayed_reminder_check():
            await asyncio.sleep(29)
            await reminder_prep_job(llm)
        # STEP7.9 TEST: autonomous speech OFF
        # asyncio.create_task(_delayed_reminder_check())

        # 天気ベースの自発提案チェック（fire-and-forget）。
        # calendar_prep_job(8秒) / daily_ai_news_job(15秒) / meal_reminder_job(22秒) /
        # reminder_prep_job(29秒) よりさらに後ろ（36秒後）にずらす。
        async def _delayed_weather_check():
            await asyncio.sleep(36)
            await weather_prep_job(llm)
        # STEP7.9 TEST: autonomous speech OFF
        # asyncio.create_task(_delayed_weather_check())

    # ── 時刻 / 位置コンテキスト ──
    JST     = timezone(timedelta(hours=+9))
    now_str = datetime.now(JST).strftime("%Y年%m月%d日 %H時%M分%S秒")
    time_context     = f"【現在の観測日時（日本時間）】\n現在時刻: {now_str}\n\n"
    location_context = ""
    if lat is not None and lng is not None:
        sector_info = judge_magatoki_sector(lat, lng)

        if location_name:
            # STEP7.21: G2経路ではiPhoneで地名まで解決済み。
            # 現在地質問のためだけにBackend側で外部逆ジオコーディングを呼ばせない。
            location_context = (
                f"【現在の観測位置（iPhone GPS空間同期）】\n"
                f"現在地名: {location_name}\n"
                f"現在の座標: 緯度 {lat} / 経度 {lng}\n"
                f"識別セクター: {sector_info}\n"
                "現在地名はiPhoneが取得したGPSを元に解決済みの一次情報です。\n"
                "ユーザーに現在地を尋ねられた場合は、この現在地名を優先して自然に答えてください。\n"
                "このターンでは現在地特定のために locate_current_position ツールや外部逆ジオコーディングを呼び出さないでください。\n\n"
            )
        else:
            # 既存スマホ版など location_name 未送信の経路は従来挙動を維持する。
            location_context = (
                f"【現在の観測位置（GPS空間同期）】\n"
                f"現在の座標: 緯度 {lat} / 経度 {lng}\n"
                f"識別セクター: {sector_info}\n\n"
            )

        asyncio.create_task(fetch_weather_by_location(lat, lng))
    elif location_name:
        location_context = (
            f"【現在の観測位置（iPhone位置情報）】\n"
            f"現在地名: {location_name}\n"
            "ユーザーに現在地を尋ねられた場合は、この現在地名を優先して答えてください。\n"
            "このターンでは現在地特定のために locate_current_position ツールや外部逆ジオコーディングを呼び出さないでください。\n\n"
        )

    # ── メモリースポット ──
    nearby_spot = None
    spot_context = ""
    if lat is not None and lng is not None:
        nearby_spot = await check_nearby_spot(lat, lng)
        if nearby_spot:
            # name_reading があれば TTS 用読みとして使う（なければ name にフォールバック）
            _spot_display  = nearby_spot["name"]
            _spot_reading  = nearby_spot.get("name_reading") or _spot_display
            spot_context = (
                f"【メモリースポット検知】\n"
                f"まがときさんは現在、登録済みの特別な場所『{_spot_display}』（読み: {_spot_reading}）の近くにいます。\n"
                f"セリフで場所名を読み上げるときは『{_spot_reading}』と読んでください。\n"
                "会話の流れが自然であれば、「ここでの記憶を覚えておこうか？」と提案してください。\n"
                f"提案するときは必ずセリフの末尾に ||SPOT_PROPOSAL:{_spot_display}|| タグを追加してください。\n\n"
            )

    # ── 感情 / エピソード / カレンダー ──
    shift_emotion_by_conversation(user_text)
    emotion_context  = build_emotion_context()
    episode_context  = await get_recent_episodes(limit=5)
    if episode_context:
        _has_image = "[image:" in episode_context
        print(f"[episode_context] 長さ={len(episode_context)} image含む={_has_image}")
    calendar_context = get_calendar_context()
    growth_context   = get_growth_context()

    # ── 食事記録（孤食ロボット機能） ──
    # 直近の食事記録を振り返り用コンテキストとして渡す。
    # 0件の場合は build_meal_context() が空文字を返すので、プロンプトに何も追加されない。
    recent_meal_logs = await get_recent_meal_logs(limit=7)
    meal_context     = build_meal_context(recent_meal_logs)

    # ── 歩数記録（ヘルスケア連携） ──
    # 0件（iOSショートカット未設定・当日未集計等）の場合は build_step_context() が
    # 空文字を返すので、プロンプトに何も追加されない（meal_context と同じ設計）。
    recent_steps = await get_recent_steps(days=7)
    step_context = build_step_context(recent_steps)

    # ── ユーザープロフィール / identity_context ──
    user_profile = await get_user_profile(wallet_address) if wallet_address else None
    user_call    = "まがとき"
    user_birthday_context = ""

    if user_profile:
        user_call = (
            user_profile.get("preferred_call")
            or user_profile.get("user_name")
            or "まがとき"
        )
        birthday_raw = user_profile.get("birthday")
        if birthday_raw:
            try:
                from datetime import date
                bday            = date.fromisoformat(birthday_raw[:10])
                today           = datetime.now(JST).date()
                bday_this_year  = bday.replace(year=today.year)
                diff            = (bday_this_year - today).days
                if diff < 0:
                    bday_this_year = bday.replace(year=today.year + 1)
                    diff = (bday_this_year - today).days
                if diff == 0:
                    user_birthday_context = f"🎂【今日は{user_call}さんの誕生日です！】心を込めてお祝いしてください。\n"
                elif diff <= 3:
                    user_birthday_context = f"📅【{diff}日後に{user_call}さんの誕生日】さりげなく楽しみにしていることを伝えてもよいです。\n"
            except Exception:
                pass

        identity_context = (
            f"【対話コンテキスト】\n"
            f"対話相手の呼び名: 『{user_call}』さん\n"
            f"この呼び名で自然に呼びかけてください。\n"
            f"{user_birthday_context}"
        )
    elif wallet_address:
        short_addr = f"{wallet_address[:6]}...{wallet_address[-4:]}"
        identity_context = (
            f"【対話コンテキスト】\n"
            f"ウォレット（{short_addr}）が接続されました。\n"
            "まだお名前が登録されていません。自然な流れで「なんてお呼びすればいいですか？」と聞いてください。\n"
            "名前を教えてもらったら ||NAME:名前|| タグを使って保存してください。\n"
        )
    else:
        # STEP7.14: G2はウォレットを持たない常用端末。
        # wallet_address=None を「知らないユーザー」と扱うと、既知の対話相手まで忘れたように振る舞う。
        # 個人用G2セッションでは既定の呼び名を使い、認証要求はしない。
        identity_context = (
            "【対話コンテキスト】\n"
            f"現在の対話相手は、この個人用ルキルキ環境の『{user_call}』さんです。\n"
            f"対話相手の呼び名: 『{user_call}』さん\n"
            "ウォレット未接続を理由に、名前を忘れた・初対面だとは扱わないでください。\n"
        )

    base_persona        = load_rukiruki_persona(user_call)
    dynamic_constraints = build_dynamic_constraints(user_call, episode_context)
    if english:
        dynamic_constraints += (
            "\n\n[Response language] "
            "Write all user-facing prose in English, even when history or reference material is Japanese. "
            "Romanize Japanese proper names in the prose. Preserve machine-readable tags and their values."
        )

    elif translation_language == "ja" or _JP_SCRIPT.search(payload.message):
        dynamic_constraints += "\n\n【回答言語】日本語で回答してください。"

    if translation_language:
        dynamic_constraints += (
            "\n\n[Image translation] Read the visible text in the attached image and translate it "
            "into the specified response language. Return the translation without repeating the source. "
            "If the text is illegible, say so in the specified language without guessing."
        )

    # ── エージェントメモ取得 ──
    fetched_memos, active_memo_ids = await get_active_agent_memos(
        ["chronicle", "keeper", "pulse"]
    )
    memo_context = (
        f"【🧠 バックグラウンド思考層からのリアルタイム共有知識】\n{fetched_memos}\n"
        if fetched_memos else ""
    )

    # ── 会話履歴変換 ──
    history_messages = []
    if payload.history and not is_initial_greeting:
        for item in payload.history:
            if item.role == "user":
                history_messages.append(HumanMessage(content=item.text))
            elif item.role == "ruki":
                history_messages.append(AIMessage(content=item.text))

    # ── Vision 対応メッセージ組み立て ──
    # STEP7.15: G2/iPhone camera is one-shot. If an image is attached to this turn,
    # always treat the turn as Vision input. Do not gate it by transcript keywords.
    # This avoids losing camera understanding for phrases such as 「どう？」「これは？」.
    if image_base64:
        if not image_base64.startswith("data:image/"):
            image_base64 = f"data:image/jpeg;base64,{image_base64}"
        vision_text = user_text if user_text else "これ見て、何かわかる？"
        if not is_initial_greeting:
            vision_text += "\n\n(※システム絶対指示: 画像内のARカード等は完全無視し、その向こうの現実の物体のみに言及してください。)"
        current_human_msg = HumanMessage(content=[
            {"type": "text",      "text": vision_text},
            {"type": "image_url", "image_url": {"url": image_base64, "detail": "high"}},
        ])
    else:
        current_human_msg = HumanMessage(content=user_text or "")

    # ── LangGraph 呼び出し ──
    ai_response    = "あ、すみません！空間ノイズで同期が一瞬ブレちゃいました。もう一回言ってください？"
    if english:
        ai_response = _EN_RETRY
    facial_emotion = "neutral"
    spatial_effect = "cyber"
    audio_base64   = None
    result: dict   = {}
    _show_image    = ""   # except 時の NameError 防止
    _engrave       = False

    try:
        graph_input = {
            "messages":                  history_messages + [current_human_msg],
            "intent":                    "",
            "selected_agents":           [],
            "chronicle_output":          "",
            "keeper_output":             "",
            "pulse_output":              "",
            "memo_context":              memo_context,
            "system_constraints_override": dynamic_constraints,
            "spot_context":              spot_context,
            "nearby_spot":               nearby_spot,
            "spot_proposal":             "",
            "engrave_triggered":         False,
            "show_image_url":            "",
            "show_video_url":            "",
            "calendar_context":          calendar_context,
            "growth_context":            growth_context,
            "episode_context":           episode_context,
            "emotion_context":           emotion_context,
            "meal_context":              meal_context,
            "step_context":              step_context,
            "identity_context":          identity_context,
            "location_context":          location_context,
            "time_context":              time_context,
            "image_base64":              image_base64,
            "is_initial_greeting":       is_initial_greeting,
            "ai_reply":                  "",
            "spatial_effect":            "cyber",
            "active_memo_ids":           [],
            "eval_score":                10,
            "retry_count":               0,
            "arweave_tx_id":             "",
            "used_fallback":             False,
            "_lat":                      lat,
            "_lng":                      lng,
        }
        # ── 割り込み対応 ──
        # /ws/avatar 経由で "interrupt" を受信すると、state.active_chat_task を
        # cancel() する。asyncio.CancelledError は Exception ではなく
        # BaseException のサブクラスなので、resilient_llm.py の except Exception には
        # 捕捉されず安全に上まで伝播する。
        _log_memory("CHAT before graph")
        state.active_chat_task = asyncio.ensure_future(rukiruki_graph.ainvoke(graph_input))
        try:
            result = await state.active_chat_task
        except asyncio.CancelledError:
            print("[Chat] 割り込みにより生成をキャンセルしました")
            await state.manager.broadcast({"type": "status", "status": "idle"})
            return {
                "reply":          "",
                "audio_data":     None,
                "spatial_effect": "cyber",
                "spot_proposal":  "",
                "arweave_tx_id":  "",
                "status":         "cancelled",
            }
        finally:
            state.active_chat_task = None
        _log_memory("CHAT after graph")
        ai_response    = result.get("ai_reply", ai_response)
        spatial_effect = result.get("spatial_effect", "cyber")
        active_memo_ids = result.get("active_memo_ids", active_memo_ids)
        arweave_tx_id  = result.get("arweave_tx_id", "")
        _used_fallback = result.get("used_fallback", False)
        # RukiFaceIcon（マーカーロスト中の顔アイコン）の表情切替に使う。
        # evaluator_node が品質評価と同時に分類している（追加LLM呼び出しなし）。
        facial_emotion = result.get("facial_emotion", "neutral")

        # ENGRAVE 判定
        _engrave = result.get("engrave_triggered", False)
        if not _engrave and any(k in payload.message for k in ["覚えて", "おぼえて", "記憶して"]):
            _engrave = True

        _show_image = result.get("show_image_url", "")
        _show_video = result.get("show_video_url", "")
        print(
            f"[DEBUG] engrave_triggered={_engrave} "
            f"arweave_tx_id={bool(arweave_tx_id)} "
            f"show_image_url={bool(_show_image)} "
            f"show_video_url={bool(_show_video)}"
        )

        # NAME タグ処理
        name_match = re.search(r"\|\|NAME:(.*?)\|\|", ai_response)
        if name_match and wallet_address:
            extracted_name = name_match.group(1).strip()
            await save_username_to_db(wallet_address, extracted_name)
            await save_user_profile_field(wallet_address, "preferred_call", extracted_name)
            ai_response = re.sub(r"\|\|NAME:.*?\|\|", "", ai_response).strip()

        # SEARCH_LOCATION_PHOTO タグ処理
        # nodes.py の synthesizer_node がタグ未解決のまま末尾に残している場合のみ発火。
        # タグの内容が "HERE" の場合は「この場所」のような指示語ベースの依頼を意味し、
        # 固有名詞での検索ではなく、現在のGPS座標からの近接検索（find_episode_image_by_proximity）
        # を行う。それ以外は通常通り location_name の文字列一致検索。
        loc_photo_match = re.search(r"\|\|SEARCH_LOCATION_PHOTO:(.*?)\|\|", ai_response)
        if loc_photo_match:
            loc_query = loc_photo_match.group(1).strip()
            ai_response = re.sub(r"\|\|SEARCH_LOCATION_PHOTO:.*?\|\|", "", ai_response).strip()
            if not _show_image:
                if loc_query.upper() == "HERE":
                    if lat is not None and lng is not None:
                        found_url = await find_episode_image_by_proximity(lat, lng)
                        if found_url:
                            _show_image = found_url
                    else:
                        print("[近接検索] GPS座標が無いため検索をスキップしました")
                else:
                    found_url = await find_episode_image_by_location(loc_query)
                    if found_url:
                        _show_image = found_url

        # ── フォールバック: タグなしで「保存されていない」と答えてしまった場合の補完 ──
        # LLMがプロンプトの指示（SEARCH_LOCATION_PHOTOタグ使用）に従わず、タグを付けずに
        # 「保存されていません」系の発話をしてしまうケースへの保険。
        # ユーザーの発話自体から場所名らしき部分を正規表現で抽出し、ダメ元でDB検索を試す。
        # 既にshow_imageが見つかっている場合や、写真に関する話題でない場合は何もしない（コスト最小化）。
        if not _show_image and not loc_photo_match:
            negative_phrases = ["保存されていません", "保存されてい", "見つかりません", "見つからな", "ありません"]
            mentions_photo   = any(k in payload.message for k in ["写真", "画像", "フォト"])
            said_negative    = any(p in ai_response for p in negative_phrases)

            if mentions_photo and said_negative:
                # 「この場所」「ここ」「さっきの場所」のような指示語が含まれる場合は、
                # 固有名詞の場所名として検索しても絶対に見つからないため、
                # 先にGPS近接検索を試す（こちらを優先）。
                demonstrative_words = ["この場所", "ここ", "この辺", "さっきの場所", "今いる場所", "現在地"]
                is_demonstrative = any(w in payload.message for w in demonstrative_words)

                if is_demonstrative:
                    if lat is not None and lng is not None:
                        print("[近接検索フォールバック] 指示語を検出。GPS座標で検索します")
                        found_url = await find_episode_image_by_proximity(lat, lng)
                        if found_url:
                            _show_image = found_url
                            ai_response = "あ、ありました！この辺りで撮った写真です！"
                            print("[近接検索フォールバック] 発見。応答テキストも修正しました")
                    else:
                        print("[近接検索フォールバック] GPS座標が無いため検索をスキップしました")
                else:
                    # 「〇〇の写真」「〇〇で撮った」「〇〇にいた時の」のようなパターンから場所名を推測
                    fallback_loc = None
                    for pattern in (
                        r"(.+?)にいた時の写真",
                        r"(.+?)に行った時の写真",
                        r"(.+?)で撮った",
                        r"(.+?)の写真",
                    ):
                        m = re.search(pattern, payload.message)
                        if m:
                            candidate = m.group(1).strip()
                            # 助詞や指示語だけの短すぎる候補・指示語を含む候補は場所名として扱わない
                            if (
                                len(candidate) >= 2
                                and candidate not in ("あの", "この", "その", "前")
                                and not any(w in candidate for w in demonstrative_words)
                            ):
                                fallback_loc = candidate
                                break

                    if fallback_loc:
                        print(f"[場所検索フォールバック] タグ未検出のため発話から「{fallback_loc}」を推測し検索します")
                        found_url = await find_episode_image_by_location(fallback_loc)
                        if found_url:
                            _show_image = found_url
                            # 「保存されていません」と既に言ってしまっているテキストは画像と矛盾するため、
                            # 見つかった旨の自然な一言に置き換える（エフェクトタグ等の末尾装飾は維持したいので
                            # 文章全体ではなく否定フレーズ周辺のみを置換する簡易対応）
                            ai_response = f"あ、ありました！「{fallback_loc}」の写真です！"
                            print(f"[場所検索フォールバック] 「{fallback_loc}」で発見。応答テキストも修正しました")

        # SAVE_PHOTO タグ処理
        # 「ここを記憶して」等、ユーザーが明示的に依頼したときのみ persona.py の指示で発火する。
        # 今回のリクエストに乗っている image_base64（カメラ映像）を Supabase に保存し、
        # その image_url をエピソードメモリ保存に渡す。
        _photo_url = ""
        save_photo_match = re.search(r"\|\|SAVE_PHOTO\|\|", ai_response)
        if save_photo_match:
            ai_response = re.sub(r"\|\|SAVE_PHOTO\|\|", "", ai_response).strip()
            if image_base64:
                try:
                    cam_b64 = image_base64
                    if "," in cam_b64:
                        cam_b64 = cam_b64.split(",", 1)[1]
                    cam_bytes = base64.b64decode(cam_b64)
                    JST_now   = timezone(timedelta(hours=+9))
                    ts        = datetime.now(JST_now).strftime("%Y%m%d_%H%M%S")
                    filename  = f"location_{ts}.jpg"
                    _photo_url = await upload_to_supabase_storage(cam_bytes, filename) or ""
                    if _photo_url:
                        print(f"[場所記憶撮影] 保存完了: {_photo_url}")
                    else:
                        print("[場所記憶撮影] Supabase保存に失敗しました")
                except Exception as e:
                    print(f"[場所記憶撮影エラー] {e}")
            else:
                print("[場所記憶撮影] image_base64 が無いため撮影をスキップしました")

        # エピソードメモリ保存（fire-and-forget）
        # lat/lng も一緒に保存し、今後「この場所の写真見せて」のような
        # 指示語ベースの依頼にGPS近接検索で対応できるようにする。
        _location = nearby_spot["name"] if nearby_spot else ""
        asyncio.create_task(
            maybe_save_episode(
                payload.message,
                ai_response,
                arweave_tx_id=result.get("arweave_tx_id", ""),
                location_name=_location,
                image_url=_photo_url,
                llm=llm,
                lat=lat,
                lng=lng,
            )
        )

        # 食事記録の保存（孤食ロボット機能・fire-and-forget）
        # ユーザー発話に食事キーワードが含まれる場合のみ、LLMに軽く内容を整理させてから保存する。
        # 雑談中は一切呼ばれないため、通常会話のコストは増えない。
        if detect_meal_mention(payload.message):
            asyncio.create_task(
                _extract_and_save_meal_log(payload.message, llm, lat, lng)
            )

        if active_memo_ids:
            await mark_memos_as_consumed(active_memo_ids)

        if english:
            visible_reply = re.sub(r"\|\|.*?\|\|", "", ai_response).strip()
            if not re.search(r"[A-Za-z]", visible_reply) or _JP_SCRIPT.search(visible_reply):
                print("[Chat] English turn received a reply outside the expected language")
                ai_response = _EN_RETRY
        if _used_fallback and not english:
            ai_response = f"{ai_response}\n{random.choice(FALLBACK_QUIPS)}"
            print("[フォールバック通知] 今回はGemini→OpenAIの自動フォールバックが発生しました")

        await state.manager.broadcast({"type": "status", "status": "talking", "text": ai_response})

        # Even G2等の表示専用グラスへのHUDミラー配信（2026-08-03追加）
        # 上のstate.manager.broadcast（AR画面向け）とは別の購読リストへの配信であり、
        # 既存のAR側の動作には一切影響しない。
        await glasses_hud_manager.broadcast_hud(facial_emotion, ai_response, user_text)

        _log_memory("CHAT before TTS")
        audio_base64 = await generate_tts(ai_response, language="en" if english else None)
        _log_memory("CHAT after TTS")

    except Exception as e:
        print(f"[LangGraph Error] {e}")
        if english:
            ai_response = _EN_RETRY
            await glasses_hud_manager.broadcast_hud("neutral", ai_response, user_text)
            audio_base64 = await generate_tts(ai_response, language="en")
        await state.manager.broadcast({"type": "status", "status": "talking", "text": ai_response})

    await state.manager.broadcast({"type": "status", "status": "idle"})
    _log_memory("CHAT before response")

    audio_mime = (
        "audio/wav"
        if os.getenv("TTS_PROVIDER", "gemini").lower() == "gemini"
        else "audio/mpeg"
    )
    return {
        "reply":            ai_response,
        "audio_data":       audio_base64,
        "spatial_effect":   spatial_effect,
        "spot_proposal":    result.get("spot_proposal", ""),
        "arweave_tx_id":    result.get("arweave_tx_id", ""),
        "show_image_url":   _show_image,
        "show_video_url":   _show_video,
        "engrave_triggered": result.get("engrave_triggered", False),
        "audio_mime":       audio_mime,
        "facial_emotion":   facial_emotion,
        "status":           "success",
    }


# ─────────────────────────────────────────────────────────────────────────────
# メモリ画像保存エンドポイント
# ─────────────────────────────────────────────────────────────────────────────
@app.post("/api/save_memory_image")
async def save_memory_image_endpoint(payload: MemoryImagePayload):
    ok = await update_episode_image_url(payload.image_url)

    # 「これ食べてる」のように食事の話をしながら撮られた場合、
    # Vision解析で写真の内容を判定し、meal_logs にも自動で紐付ける（孤食ロボット機能）。
    # 食事に無関係な発話・無発話の場合は何もしない（コスト最小化）。
    if payload.recent_user_text and detect_meal_mention(payload.recent_user_text):
        asyncio.create_task(
            _extract_and_save_meal_log_with_photo(
                payload.recent_user_text, payload.image_url, llm
            )
        )

    return {"status": "ok" if ok else "error"}


# ─────────────────────────────────────────────────────────────────────────────
# 雨雲レーダー画像の中継エンドポイント（Even G2から定期的に取得される）
# app.jsonのネットワーク許可がバックエンドURLのみのため、グラス側は直接
# OpenWeatherMapを叩けない。ここでプロキシする。
# ─────────────────────────────────────────────────────────────────────────────
# ─────────────────────────────────────────────────────────────────────────────
# 東海道五十三次マップ画面（public/tools/journey_map_ui.html）向けAPI
# ─────────────────────────────────────────────────────────────────────────────
@app.get("/api/journey/status")
async def journey_status_endpoint():
    return await get_journey_full_status()


@app.post("/api/journey/haiku")
async def journey_haiku_endpoint():
    result = await compose_haiku_for_current_station()
    if not result:
        return Response(status_code=500)
    return result


@app.post("/api/journey/reset")
async def journey_reset_endpoint():
    ok = await reset_journey()
    if not ok:
        return Response(status_code=500)
    # DBだけでなく、Even G2表示用のメモリ上キャッシュも即座に三条大橋(0km)へ戻す。
    # ここを揃えておかないと、次回health_updateまでグラス側だけ古い値が残り続ける
    # （今回のズレの原因と同じ問題が起きる）。
    state.latest_journey_summary = "三条大橋 0.0km（第1日目）"
    state.latest_journey_ratio = 0.0
    return {"status": "ok"}


@app.get("/api/weather/radar")
async def weather_radar_endpoint():
    lat, lng = state.weather_cache.get("lat"), state.weather_cache.get("lng")
    if lat is None or lng is None:
        return Response(status_code=404)

    tile_bytes = await fetch_radar_tile(lat, lng)
    if not tile_bytes:
        return Response(status_code=404)

    return Response(content=tile_bytes, media_type="image/png")


# ─────────────────────────────────────────────────────────────────────────────
# M5Atom リアルタイム歩数エンドポイント
# PulseBLEBridge がまとめた「増分歩数」だけを受け取り、既存の東海道ロジックへ流す。
# M5側のセッション累積値そのものは加算しないため、再起動時の0リセットで旅が戻らない。
# ─────────────────────────────────────────────────────────────────────────────
@app.post("/api/m5_steps")
async def m5_steps_endpoint(request: Request):
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"status": "error", "detail": "invalid json"})

    expected_secret = os.getenv("M5_STEP_WEBHOOK_SECRET") or os.getenv("HEALTH_WEBHOOK_SECRET")
    if not expected_secret or payload.get("secret") != expected_secret:
        return JSONResponse(status_code=401, content={"status": "error", "detail": "invalid secret"})

    try:
        delta_steps = int(payload.get("delta_steps", 0))
    except (TypeError, ValueError):
        return JSONResponse(status_code=400, content={"status": "error", "detail": "invalid delta_steps"})

    if delta_steps <= 0 or delta_steps > 5000:
        return JSONResponse(status_code=400, content={"status": "error", "detail": "delta_steps out of range"})

    # G2の歩数表示には、iPhone側で日付ごとに永続化した「今日の累積歩数」を優先する。
    # today_stepsが無い旧クライアントだけsession_stepsへフォールバックする。
    today_steps = payload.get("today_steps")
    session_steps = payload.get("session_steps")
    display_steps = today_steps if today_steps is not None else session_steps
    if display_steps is not None:
        try:
            state.latest_step_count = max(0, int(display_steps))
        except (TypeError, ValueError):
            pass

    try:
        milestone = await apply_realtime_steps(delta_steps)
        if milestone:
            new_haiku = await announce_milestone(milestone)
            if new_haiku:
                state.latest_journey_haiku = new_haiku
    except Exception as e:
        print(f"[M5歩数] 旅の進捗反映エラー: {e}")
        # Non-2xx is intentional: the iPhone bridge can retain/retry the unsent delta.
        return JSONResponse(status_code=503, content={"status": "error", "detail": "journey update failed"})

    # STEP7.13: /api/journey/status をG2からpollしない。
    # apply_realtime_steps() が同じ更新処理内で作った軽量キャッシュだけを返す。
    distance_km = float(getattr(state, "latest_journey_distance_km", 0.0) or 0.0)
    ratio = float(getattr(state, "latest_journey_ratio", 0.0) or 0.0)
    current_station = getattr(state, "latest_journey_current_station", None) or {}
    next_station = getattr(state, "latest_journey_next_station", None)
    next_km = next_station.get("km") if isinstance(next_station, dict) else None
    remaining_km = max(0.0, float(next_km) - distance_km) if next_km is not None else 0.0

    return {
        "status": "ok",
        "delta_steps": delta_steps,
        "session_steps": session_steps,
        "today_steps": state.latest_step_count,
        "journey_summary": state.latest_journey_summary,
        "journey_ratio": ratio,
        "journey": {
            "total_distance_km": distance_km,
            "progress_ratio": ratio,
            "day_count": int(getattr(state, "latest_journey_day_count", 1) or 1),
            "current_station": current_station.get("name", "") if isinstance(current_station, dict) else "",
            "next_station": next_station.get("name", "") if isinstance(next_station, dict) else "",
            "remaining_km": remaining_km,
            "haiku": str(getattr(state, "latest_journey_haiku", "") or ""),
        },
    }


# ─────────────────────────────────────────────────────────────────────────────
# 歩数Webhookエンドポイント（iOSショートカットの個人用オートメーションから叩かれる）
# ─────────────────────────────────────────────────────────────────────────────
@app.post("/api/health_update")
async def health_update_endpoint(request: Request):
    raw_body = await request.body()

    try:
        payload = json.loads(raw_body)
    except json.JSONDecodeError as e:
        print(f"[歩数Webhook] JSON解析エラー: {e}")
        return {"status": "error", "detail": f"invalid json: {e}"}

    expected_secret = os.getenv("HEALTH_WEBHOOK_SECRET")
    if not expected_secret or payload.get("secret") != expected_secret:
        print("[歩数Webhook] secret不一致のため拒否しました")
        return {"status": "error", "detail": "invalid secret"}

    date  = payload.get("date")
    steps = payload.get("steps")
    if not date or steps is None:
        return {"status": "error", "detail": "missing date or steps"}

    ok = await save_daily_steps(date, steps)
    print(f"[歩数Webhook] {date} → {steps}歩 ({'成功' if ok else '失敗'})")

    # 東海道の旅シミュレーション。
    # JOURNEY_STEP_SOURCE=m5 のときはHealthKitを記録用途だけに残し、旅には二重加算しない。
    journey_step_source = os.getenv("JOURNEY_STEP_SOURCE", "healthkit").strip().lower()
    if ok and journey_step_source != "m5":
        try:
            milestone = await apply_daily_steps(steps)
            if milestone:
                await announce_milestone(milestone)
        except Exception as e:
            print(f"[旅] 進捗反映エラー: {e}")

    return {"status": "ok" if ok else "error"}



@app.post("/api/memory/photo")
async def save_memory_photo(payload: MemoryPhotoRequest):
    ok = await update_episode_image_url(payload.image_url)
    if ok:
        return {"status": "ok", "image_url": payload.image_url}
    return {"status": "error"}


# ─────────────────────────────────────────────────────────────────────────────
# 読書通帳エンドポイント
# ─────────────────────────────────────────────────────────────────────────────
@app.get("/api/books/lookup")
async def lookup_book_endpoint(isbn: str):
    """
    ISBNから書誌情報を取得して返す（保存はしない）。
    フロントの記帳確認モーダルが、スキャン直後にこれを呼んで
    タイトル・著者等を表示するために使う。
    """
    book = await fetch_book_by_isbn(isbn)
    if not book:
        return {"title": None}
    return book


@app.post("/api/books/log")
async def log_book_endpoint(payload: BookLogPayload):
    """確認モーダルで「記帳する」を押した内容を保存する。"""
    ok = await save_reading_log({
        "isbn": payload.isbn,
        "title": payload.title,
        "author": payload.author,
        "publisher": payload.publisher,
        "price": payload.price,
        "cover_url": payload.cover_url,
        "genre": payload.genre,
        "series_title": payload.series_title,
        "volume": payload.volume,
        "published_year": payload.published_year,
    })
    return {"status": "ok" if ok else "error"}


# ─────────────────────────────────────────────────────────────────────────────
# ルキルキ マインドプロファイル（Curator）エンドポイント
# 現時点では手動トリガー用。将来的にはschedulerの月次ジョブから呼ぶ想定。
# ユーザー向けの会話フローには一切接続されていない（裏方専用）。
# ─────────────────────────────────────────────────────────────────────────────
@app.api_route("/api/internal/generate_mind_profile", methods=["GET", "POST"])
async def generate_mind_profile_endpoint(year: int | None = None, month: int | None = None):
    """
    手動でマインドプロファイルを生成するための診断用エンドポイント。
    year/monthを省略すると今月分を生成する。
    既に同名ファイル（ruki_mind/YYYY-MM.md）が存在する場合は上書きしない。

    マインドプロファイル本体に加え、「先月との変化」の一言（growth note）も
    同時に生成する（2026-07-14追加。前月分が無い初回月はNoneのままスキップされる）。
    """
    markdown = await generate_mind_profile(year=year, month=month)
    growth_note = await generate_growth_note(year=year, month=month)
    if markdown is None:
        return {"status": "error", "message": "生成に失敗、または既に同月分が存在します"}
    return {"status": "ok", "markdown": markdown, "growth_note": growth_note}


@app.get("/api/internal/view_mind_profile", response_class=PlainTextResponse)
async def view_mind_profile_endpoint(year: int | None = None, month: int | None = None):
    """
    生成済みのマインドプロファイルを、JSON包装せずプレーンテキストでそのまま返す。
    スマホのブラウザでそのまま読みやすく確認するための診断用エンドポイント。
    生成自体は行わない（既存ファイルを読むだけ）。
    """
    from services.character_bible import _RUKI_MIND_DIR
    now = datetime.now(timezone.utc)
    year = year or now.year
    month = month or now.month
    path = _RUKI_MIND_DIR / f"{year}-{month:02d}.md"
    if not path.exists():
        return f"{year}-{month:02d}.md はまだ生成されていません。"
    return path.read_text(encoding="utf-8")


# ─────────────────────────────────────────────────────────────────────────────
# プロンプトビルダー（AI動画生成用プロンプト生成）エンドポイント
# generate_mind_profile / view_mind_profile と同じく、ユーザー向け会話フローとは
# 完全に別経路。GET/POST両対応でスマホから直接叩ける。
# ─────────────────────────────────────────────────────────────────────────────
@app.api_route("/api/internal/list_scene_references", methods=["GET", "POST"])
async def list_scene_references_endpoint(limit: int = 20):
    """直近のscene_referencesを一覧表示（scene_idを選ぶための下見用）。"""
    try:
        rows = await prompt_builder.list_recent_scene_references(limit=limit)
        return {"status": "ok", "count": len(rows), "scene_references": rows}
    except Exception as e:
        return {"status": "error", "message": str(e)}
 
 
@app.api_route("/api/internal/generate_video_prompt", methods=["GET", "POST"])
async def generate_video_prompt_endpoint(scene_id: str, genre: str = "日常"):
    """
    指定したscene_referenceから動画生成プロンプトを作り、video_promptsに保存する。
    例: /api/internal/generate_video_prompt?scene_id=42&genre=会話交流
    """
    try:
        saved = await prompt_builder.generate_video_prompt(scene_id=scene_id, genre=genre)
        return {"status": "ok", "video_prompt": saved}
    except ValueError as e:
        return {"status": "error", "message": str(e)}
    except RuntimeError as e:
        return {"status": "error", "message": str(e)}
    except Exception as e:
        return {"status": "error", "message": f"予期しないエラー: {e}"}
 
 
@app.api_route("/api/internal/list_video_prompts", methods=["GET", "POST"])
async def list_video_prompts_endpoint(status: str | None = None, limit: int = 20):
    """
    蓄積したvideo_promptsを一覧表示。
    例: /api/internal/list_video_prompts?status=generated
    """
    try:
        rows = await prompt_builder.list_video_prompts(status=status, limit=limit)
        return {"status": "ok", "count": len(rows), "video_prompts": rows}
    except Exception as e:
        return {"status": "error", "message": str(e)}
 
 
@app.api_route("/api/internal/update_video_prompt_result", methods=["GET", "POST"])
async def update_video_prompt_result_endpoint(
    prompt_id: int,
    tested_model: str,
    result_video_url: str | None = None,
    result_notes: str | None = None,
    status: str = "tested",
):
    """
    Kling/Pollo AI等で実際に試した後、結果を書き戻す。
    例: /api/internal/update_video_prompt_result?prompt_id=7&tested_model=kling&status=adopted
    """
    try:
        saved = await prompt_builder.update_video_prompt_result(
            prompt_id=prompt_id,
            tested_model=tested_model,
            result_video_url=result_video_url,
            result_notes=result_notes,
            status=status,
        )
        return {"status": "ok", "video_prompt": saved}
    except Exception as e:
        return {"status": "error", "message": str(e)}

# ─────────────────────────────────────────────────────────────────────────────
# スナップエンドポイント
# ─────────────────────────────────────────────────────────────────────────────
@app.post("/api/auth/password")
async def password_auth(payload: PasswordAuthRequest):
    """
    MetaMask接続が不安定な環境（屋外での実機テスト等）向けの回避策。
    2026-07-10追加。あくまでテスト運用限定の簡易チェックであり、
    SBT保有確認の代替として本番公開する場合は使わないこと。
    """
    correct_password = os.getenv("TEST_ACCESS_PASSWORD")
    if not correct_password:
        return {"status": "error", "message": "パスワード認証が設定されていません"}
    if payload.password == correct_password:
        return {"status": "ok"}
    return {"status": "error", "message": "パスワードが違います"}


@app.post("/api/snap")
async def create_snap(payload: SnapRequest):
    is_duo = bool(payload.member_name_2 and payload.member_name_2.strip())
    image_url, error = await generate_snap(
        payload.member_name, payload.camera_image, member_name_2=payload.member_name_2
    )
    if error:
        return {"status": "error", "message": error}

    # episode_memories に記録
    JST     = timezone(timedelta(hours=+9))
    now_str = datetime.now(JST).strftime("%m月%d日 %H時%M分")
    if is_duo:
        summary = (
            f"{now_str}、まがときさんが{payload.member_name}と{payload.member_name_2}と"
            "一緒にスナップ写真を撮影した。"
        )
        keywords = ["スナップ", payload.member_name, payload.member_name_2, "写真", "思い出"]
        message  = f"{payload.member_name}と{payload.member_name_2}とのスナップ写真ができたよ！"
    else:
        summary  = f"{now_str}、まがときさんが{payload.member_name}とスナップ写真を撮影した。"
        keywords = ["スナップ", payload.member_name, "写真", "思い出"]
        message  = f"{payload.member_name}とのスナップ写真ができたよ！"

    await save_episode_memory(
        summary=summary,
        mood_at_time=state.emotional_state.get("mood", "neutral"),
        keywords=keywords,
        arweave_tx_id="",
        location_name="",
        image_url=image_url,
    )
    print("[スナップ] episode_memories に記録完了")

    return {
        "status":      "ok",
        "image_url":   image_url,
        "member_name": payload.member_name,
        "member_name_2": payload.member_name_2,
        "message":     message,
    }


# ─────────────────────────────────────────────────────────────────────────────
# WebSocket エンドポイント
# ─────────────────────────────────────────────────────────────────────────────
@app.websocket("/ws/avatar")
async def websocket_endpoint(websocket: WebSocket):
    await state.manager.connect(websocket)
    print("[WebSocket] まがときさんのデバイスがアバター同期リンクに接続しました。")
    try:
        while True:
            raw = await websocket.receive_text()
            try:
                msg      = json.loads(raw)
                msg_type = msg.get("type", "")

                if msg_type == "target_lost":
                    state.is_target_found = False
                    print("[WebSocket] ARマーカー: ロスト → 自発発話を停止")

                elif msg_type == "target_found":
                    state.is_target_found = True
                    print("[WebSocket] ARマーカー: 認識 → 自発発話を再開")

                elif msg_type == "request_proactive":
                    # STEP7.9 TEST: フロントからの無言検知も受信だけして発話しない。
                    print("[STEP7.9] request_proactive received -> ignored (autonomous speech OFF)")

                elif msg_type == "interrupt":
                    task = state.active_chat_task
                    if task and not task.done():
                        task.cancel()
                        print("[WebSocket] 割り込みを受信。生成中のリクエストをキャンセルします。")
                    else:
                        print("[WebSocket] 割り込みを受信しましたが、キャンセル対象のタスクはありませんでした。")

                elif msg_type == "location_update":
                    # フロントが数分おきに送ってくる現在地。会話が発生していない間も
                    # spot_proximity_job / weather_prep_job が「最後に分かった現在地」として
                    # 参照できるよう、既存のweather_cacheをそのまま流用して更新する。
                    lat = msg.get("lat")
                    lng = msg.get("lng")
                    if lat is not None and lng is not None:
                        state.weather_cache["lat"] = lat
                        state.weather_cache["lng"] = lng

                else:
                    await websocket.send_json({"type": "heartbeat", "status": "stable"})

            except Exception:
                await websocket.send_json({"type": "heartbeat", "status": "error"})

    except WebSocketDisconnect:
        pass
    except Exception as e:
        print(f"[WebSocket] 接続エラー: {e}")
    finally:
        # HUD側と同様、どの切断経路でも死んだ接続を必ず掃除する。
        state.manager.disconnect(websocket)
        print(f"[WebSocket] 切断されました。active={len(state.manager.active_connections)}")

# ─────────────────────────────────────────────────────────────────────────
# アルバム（タイムライン）用エンドポイント
# ─────────────────────────────────────────────────────────────────────────

@app.api_route("/api/internal/list_timeline", methods=["GET", "POST"])
async def list_timeline_endpoint(
    limit: int = 40,
    include_reading: bool = False,
    include_movies: bool = False,
):
    """
    写真・動画・成長の節目を時系列で統合したタイムラインを返す（アルバムUI用）。
    例: /api/internal/list_timeline?limit=60&include_reading=true&include_movies=true
    """
    try:
        items = await timeline.get_timeline(
            limit=limit, include_reading=include_reading, include_movies=include_movies
        )
        return {"status": "ok", "count": len(items), "timeline": items}
    except Exception as e:
        return {"status": "error", "message": str(e)}

# ─────────────────────────────────────────────────────────────────────────
# 食事の記録（孤食ロボット機能）閲覧用エンドポイント
# ─────────────────────────────────────────────────────────────────────────
 

@app.api_route("/api/internal/list_meal_logs", methods=["GET", "POST"])
async def list_meal_logs_endpoint(limit: int = 30):
    """
    食事の記録を新しい順に返す（食事ページ専用。アルバムのタイムラインには含めない）。
    例: /api/internal/list_meal_logs?limit=30
    """
    try:
        logs = await get_recent_meal_logs(limit=limit)
        return {"status": "ok", "count": len(logs), "meal_logs": logs}
    except Exception as e:
        return {"status": "error", "message": str(e)}


# ─────────────────────────────────────────────────────────────────────────
# 軽量リマインダー（タスク）一覧取得用エンドポイント
# ─────────────────────────────────────────────────────────────────────────

@app.api_route("/api/internal/list_reminders", methods=["GET", "POST"])
async def list_reminders_endpoint(limit: int = 20, include_done: bool = False):
    """
    登録済みのリマインダーを期限が近い順に返す（将来のUI用。会話Toolとは別経路）。
    例: /api/internal/list_reminders?limit=20&include_done=false
    """
    try:
        reminders = await get_upcoming_reminders(limit=limit, include_done=include_done)
        return {"status": "ok", "count": len(reminders), "reminders": reminders}
    except Exception as e:
        return {"status": "error", "message": str(e)}


# ─────────────────────────────────────────────────────────────────────────
# 記憶ベース（ユーザー向けマイプロフィール）取得用エンドポイント
# ─────────────────────────────────────────────────────────────────────────

@app.api_route("/api/internal/get_memory_base", methods=["GET", "POST"])
async def get_memory_base_endpoint(meal_days: int = 30):
    """
    よく行く場所・最近の出来事・読書/映画の記録・食事の傾向・ルキルキから見た変化の一言・
    ユーザー自身の成長記録を横断集計して返す（memory_base_ui.html 専用。会話フローとは完全に別経路）。
    例: /api/internal/get_memory_base?meal_days=30
    """
    try:
        data = await build_memory_base(meal_days=meal_days)
        return {"status": "ok", "memory_base": data}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@app.api_route("/api/internal/list_growth_notes", methods=["GET", "POST"])
async def list_growth_notes_endpoint(limit: int = 20):
    """
    まがときさんが自分から語った成長・自慢の記録を新しい順に返す（将来のUI用。会話Toolとは別経路）。
    例: /api/internal/list_growth_notes?limit=20
    """
    try:
        notes = await get_recent_growth_notes(limit=limit)
        return {"status": "ok", "count": len(notes), "growth_notes": notes}
    except Exception as e:
        return {"status": "error", "message": str(e)}
 