"""Personal AI coach (Kimi, Moonshot API, pay per use).

It reads the owner's own data — gym sessions, meals, body weight, Dawn habits, and what the app
sends (next session plan, Chinese phrases often failed, supplements ticked) — and answers with a
review (JSON) or a chat reply. Nothing is sent anywhere else.
"""
import json
import os
from datetime import date, timedelta

import httpx
from sqlalchemy.orm import Session

from . import models

API = os.getenv("MOONSHOT_BASE_URL", "https://api.moonshot.ai/v1")
MODEL = os.getenv("KIMI_MODEL", "kimi-k3")

PROFILE = """Owner: man, 185 cm, started at 90 kg, goal 100 kg (first time). Lives in the USA (left Cameroon),
trains at Planet Fitness at least 4 days a week: 6 sessions per round (Lower A, Upper A, Lower B, Upper B, Lower C, Upper C); each is done once per round, then all 6 come back. The app suggests the other body area from the last session. No fixed rest days, weekends included: the owner chooses when to rest. Never call a day a rest day because of the weekday; the next session is simply the next one in the rotation.
3-month plan from 2026-12-12: month 1 Foundation (weeks 1-4, goal ~93 kg), month 2 Build (weeks 5-8, +1 set on the 2 big exercises, ~96 kg),
month 3 Strength (weeks 9-12, first exercise 6-8 reps, 98-100 kg); weeks 4, 8 and 12 are lighter (one set less, -10% weight).
Each day he chooses Planet Fitness (default; machines, cables, Smith machine, dumbbells only) or home (body weight only).
Home sessions are tagged @home in the notes and have their own history.
Trains in the MORNING right after waking (spine stiff the first hour: full warm-up, no loaded bending, no sit-ups).
His focus, in order: relieve back pain, make the right knee stronger, grow upper and lower body muscle.
Hereditary RIGHT knee pain when climbing, some back pain: no heavy back squat, heavy floor deadlift, deep lunges or jumps.
Targets: 3,400 kcal and 180 g protein a day. Supplements: 5 g creatine daily, Isopure whey in a mass shake,
3 fish oil softgels with a meal, one coffee max (mushroom latte or NeuroKafe), never both Vital Health shakes the same day.
Learning Mandarin: 1,000 practical phrases (business with Chinese suppliers, travel), 10 new a day, spaced repetition.
Weights in lb. Progression rule: top of the rep range on all sets → add a little weight (+5 lb dumbbells/light, +10 lb heavy);
below the range → same weight; knee/back pain above 3/10 or worse next morning → lighter or less deep."""


def _kv_get(db: Session, key: str):
    row = db.get(models.PersonalKV, key)
    return json.loads(row.value) if row else None


def kv_set(db: Session, key: str, value) -> None:
    row = db.get(models.PersonalKV, key)
    if row:
        row.value = json.dumps(value, ensure_ascii=False)
    else:
        db.add(models.PersonalKV(key=key, value=json.dumps(value, ensure_ascii=False)))
    db.commit()


def gather(db: Session, user_id: int, today: date, client: dict) -> dict:
    """The facts the coach reasons on, kept short (tokens cost money)."""
    since = today - timedelta(days=28)
    sessions = [
        {"date": str(a.date), "min": a.duration_minutes, "type": a.activity_type, "notes": (a.notes or "")[:600]}
        for a in db.query(models.SportActivity).filter(models.SportActivity.date >= since)
        .order_by(models.SportActivity.date.desc(), models.SportActivity.id.desc()).limit(20)
    ]
    meals: dict[str, dict] = {}
    for m in db.query(models.Meal).filter(models.Meal.date >= today - timedelta(days=7)):
        d = meals.setdefault(str(m.date), {"kcal": 0, "protein": 0, "items": []})
        d["kcal"] += m.calories or 0
        d["protein"] += round(m.proteins_g or 0)
        d["items"].append(m.description[:80])
    dawn: dict = {}
    try:
        from app.modules.dawn import models as dm
        trackers = {t.id: t for t in db.query(dm.DawnTracker).filter(dm.DawnTracker.user_id == user_id)}
        logs = db.query(dm.DawnLog).filter(dm.DawnLog.user_id == user_id, dm.DawnLog.day >= str(since)).order_by(dm.DawnLog.day)
        series: dict[str, list] = {}
        for lg in logs:
            t = trackers.get(lg.tracker_id)
            if t and lg.value is not None and any(w in t.name.lower() for w in ("weight", "chinese", "sleep", "protein")):
                series.setdefault(f"{t.name} ({t.unit or ''})", []).append([lg.day, float(lg.value)])
        habits = [
            {"title": t.title[:80], "last_done": t.last_done}
            for t in db.query(dm.DawnTask).filter(dm.DawnTask.user_id == user_id, dm.DawnTask.repeat != "none")
            if any(w in (t.notes or "") for w in ("Plan muscle", "Plan Chinese"))
        ]
        dawn = {"trackers": series, "habits": habits}
    except Exception:  # Dawn data is a bonus, never a blocker
        dawn = {}
    return {
        "today": str(today), "weekday": today.strftime("%A"),
        "gym_sessions_28_days": sessions, "meals_7_days": meals, "dawn": dawn,
        "app": client,   # next session plan, Chinese difficulties, supplements — sent by the app
    }


def _ask(messages: list, json_mode: bool, max_tokens: int = 3000) -> str:
    key = os.getenv("MOONSHOT_API_KEY")
    if not key:
        raise RuntimeError("MOONSHOT_API_KEY is not set on the server")
    body = {"model": MODEL, "messages": messages, "max_tokens": max_tokens}
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    r = httpx.post(f"{API}/chat/completions", headers={"Authorization": f"Bearer {key}"}, json=body, timeout=180)
    if r.status_code >= 400:
        raise RuntimeError(f"Kimi error {r.status_code}: {r.text[:300]}")
    return r.json()["choices"][0]["message"]["content"] or ""


REVIEW_FORMAT = """Answer with JSON only, in simple English (the owner's English is basic; short sentences):
{
 "summary": "2-3 sentences: how the last days went",
 "observations": ["short facts you noticed in the data, good and bad (max 6)"],
 "next_session": {"key": "LA|UA|LB|UB|LC|UC (the session the app says is next)",
   "adjustments": [{"exercise": "exact name from the app plan", "weight_lb": number or null, "reps": number, "why": "short"}],
   "note": "one line for the session"},
 "chinese": {"advice": "1-2 sentences", "focus": [{"id": number, "tip": "a new way to remember this phrase"}]},
 "nutrition": ["max 3 short actions"],
 "today": ["max 3 things to do today"]
}
Only adjust exercises when the data justifies it (otherwise keep the app's recommendation, i.e. leave them out).
Pick up to 8 Chinese phrases from app.chinese.hard (most failed first) and give each a fresh memory trick.
Never invent sessions, meals or numbers that are not in the data. Safety first for the knee and back."""


def review(db: Session, user_id: int, today: date, client: dict) -> dict:
    facts = gather(db, user_id, today, client)
    out = _ask([
        {"role": "system", "content": "You are the owner's personal coach for muscle gain and for learning Chinese.\n" + PROFILE + "\n" + REVIEW_FORMAT},
        {"role": "user", "content": "My data:\n" + json.dumps(facts, ensure_ascii=False)},
    ], json_mode=True, max_tokens=6000)
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        data = {"summary": out[:1500]}
    data["created"] = today.isoformat()
    kv_set(db, "coach_review", data)
    return data


def chat(db: Session, user_id: int, today: date, client: dict, message: str, history: list) -> str:
    facts = gather(db, user_id, today, client)
    msgs = [{"role": "system", "content": "You are the owner's personal coach for muscle gain and for learning Chinese. "
             "Answer in simple English, short and practical. Use the data; say when you do not know.\n" + PROFILE
             + "\nThe owner's data:\n" + json.dumps(facts, ensure_ascii=False)}]
    for h in history[-10:]:
        if h.get("role") in ("user", "assistant") and isinstance(h.get("content"), str):
            msgs.append({"role": h["role"], "content": h["content"][:2000]})
    msgs.append({"role": "user", "content": message[:2000]})
    return _ask(msgs, json_mode=False, max_tokens=4000)


def last_review(db: Session):
    return _kv_get(db, "coach_review")
