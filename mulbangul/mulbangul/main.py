"""물방울이 서버 — 완도군 시범용 어르신 생활용수 안내. 화면(관리자 화면 포함)과 API를 함께 제공해요.
공공데이터포털 인증키는 이 서버의 환경변수에만 있고, 화면(HTML)에는 절대 보내지 않아요."""
import csv
import hashlib
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from xml.etree import ElementTree
from typing import List, Literal, Optional

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, field_validator

ROOT = Path(__file__).parent
KST = timezone(timedelta(hours=9))
# 저장소: DATABASE_URL(또는 POSTGRES_URL)이 있으면 Postgres, 없으면 이 컴퓨터의 SQLite 파일.
# Vercel은 서버가 여러 개로 나뉘고 /tmp가 지워지므로 Postgres를 꼭 연결해야 해요.
PG_URL = os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL") or ""
DB_PATH = os.environ.get("MULBANGUL_DB_PATH", "/tmp/mulbangul.db" if os.environ.get("VERCEL") else "mulbangul.db")
# 담당자 키. 설정하지 않으면 관리자 페이지는 잠겨 있어요.
INTERNAL_API_KEY = os.environ.get("INTERNAL_API_KEY", "")
# 공공데이터포털(data.go.kr) 인증키. 없으면 실시간 수질만 빠지고 나머지는 그대로 동작해요.
DATA_GO_KR_KEY = os.environ.get("DATA_GO_KR_KEY", "").strip()
LIVE_URL = os.environ.get("LIVE_URL", "https://apis.data.go.kr/B500001/rwis/waterQuality/list")

AREA = "전남광주통합특별시 완도군 "
TOWNS = ["완도읍", "금일읍", "노화읍", "군외면", "신지면", "고금면", "약산면", "청산면", "소안면", "금당면", "보길면", "생일면"]
LIMITS = {"tb": (0, 0.5), "cl": (0.1, 4.0), "ph": (5.8, 8.5)}  # MyWater 공개 기준

# 시연용: 표를 처음 만들 때 이 동네만 '마시지 마세요'로 시작해요. 실제로 쓸 때는 ""로 비우세요.
DEMO_RISK = "약산면"

Level = Literal["ok", "nodrink", "nouse", "cut"]
Stage = Literal[0, 1, 2, 3]
TITLES = {"ok": "마셔도 돼요", "nodrink": "마시지 마세요", "nouse": "쓰지 마세요", "cut": "물이 안 나와요"}


class Postgres:
    """sqlite3와 같은 모양으로 쓰기 위한 얇은 껍데기"""

    def __init__(self):
        import psycopg
        from psycopg.rows import dict_row

        self.raw = psycopg.connect(PG_URL, row_factory=dict_row, prepare_threshold=None, connect_timeout=10)
        self.used = time.monotonic()

    def execute(self, sql, args=()):
        return self.raw.execute(sql.replace("?", "%s"), args or None)

    def commit(self):
        self.raw.commit()


_idle: list = []
_ready = False
_ready_lock = threading.Lock()


def take():
    while _idle:
        try:
            c = _idle.pop()
        except IndexError:
            break
        try:
            if time.monotonic() - c.used > 30:  # 오래 쉰 연결은 끊겼을 수 있어요
                c.execute("SELECT 1")
                c.raw.rollback()
            return c
        except Exception:
            c.raw.close()
    return Postgres()


@contextmanager
def connect():
    if not PG_URL:
        c = sqlite3.connect(DB_PATH, timeout=10)
        c.row_factory = sqlite3.Row
        try:
            yield c
        finally:
            c.close()
        return
    c = take()
    try:
        yield c
        c.raw.rollback()
        c.used = time.monotonic()
        if len(_idle) < 5:
            _idle.append(c)
        else:
            c.raw.close()
    except BaseException as e:
        try:
            c.raw.rollback()
            keep = isinstance(e, HTTPException) and len(_idle) < 5
        except Exception:
            keep = False
        if keep:
            c.used = time.monotonic()
            _idle.append(c)
        else:
            c.raw.close()
        raise


def prepare():
    """처음 한 번 표를 만들어요."""
    global _ready
    with _ready_lock:
        if _ready:
            return
        number = "BIGSERIAL PRIMARY KEY" if PG_URL else "INTEGER PRIMARY KEY AUTOINCREMENT"
        with connect() as c:
            if PG_URL:
                c.execute("SELECT pg_advisory_xact_lock(74110)")  # 여러 서버가 동시에 만들지 않게
            for sql in (
                "town_state (town TEXT PRIMARY KEY, level TEXT NOT NULL, cut_text TEXT NOT NULL)",
                f"notices (id {number}, town TEXT NOT NULL, level TEXT NOT NULL, title TEXT NOT NULL, created_at TEXT NOT NULL)",
                f"reports (id {number}, text TEXT NOT NULL, created_at TEXT NOT NULL, user_id BIGINT, stage INTEGER NOT NULL DEFAULT 0)",
                f"deliveries (id {number}, qty INTEGER NOT NULL, created_at TEXT NOT NULL, user_id BIGINT, addr TEXT, done INTEGER NOT NULL DEFAULT 0)",
                f"users (id {number}, token_hash TEXT UNIQUE NOT NULL, name TEXT NOT NULL, phone TEXT NOT NULL, addr TEXT NOT NULL, agreed_at TEXT NOT NULL, town TEXT, seen BIGINT NOT NULL DEFAULT 0, pos TEXT)",
            ):
                c.execute("CREATE TABLE IF NOT EXISTS " + sql)
            for t in TOWNS:
                level = "nodrink" if t == DEMO_RISK else "ok"
                new = c.execute("INSERT INTO town_state VALUES (?, ?, '곧 알려 드려요') ON CONFLICT DO NOTHING RETURNING town", (t, level)).fetchone()
                if new and level != "ok":
                    c.execute("INSERT INTO notices (town, level, title, created_at) VALUES (?, ?, ?, ?)", (t, level, TITLES[level], now()))
            c.commit()
        _ready = True


def db():
    if not _ready:
        prepare()
    return connect()


def now() -> str:
    return datetime.now(KST).isoformat(timespec="seconds")


def town_of(addr: str) -> Optional[str]:
    """시범 지역(완도군) 주소면 읍·면 이름, 아니면 None"""
    word = addr[len(AREA):].split(" ")[0] if addr.startswith(AREA) else ""
    return word if word in TOWNS else None


app = FastAPI(title="물방울이 API", description="완도군 시범용 어르신 생활용수 안내", version="4.0.0")


app.mount("/ocr", StaticFiles(directory=ROOT / "static" / "ocr"))  # 주소 사진 글자 인식 (휴대폰에서 돌아가요)


class Input(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)


class ReportIn(Input):
    text: str = Field(min_length=1, max_length=100)


class DeliveryIn(Input):
    qty: int = Field(ge=1, le=3)


class MeIn(Input):
    name: str = Field(min_length=1, max_length=20)
    phone: str = Field(max_length=20)
    addr: str = Field(min_length=5, max_length=100)
    pos: str = Field(default="", pattern=r"^(-?\d{1,5},-?\d{1,5})?$")  # 앱 안 완도군 지도의 좌표 (1칸 ≈ 17m)
    agree: Literal[True]  # 개인정보 이용 동의 없이는 저장하지 않아요

    @field_validator("phone")
    @classmethod
    def check_phone(cls, v: str) -> str:
        if not re.fullmatch(r"0\d{8,10}", v.replace("-", "")):
            raise ValueError("전화번호를 확인해 주세요.")
        return v


class StateIn(Input):
    towns: List[str] = Field(min_length=1, max_length=12)
    level: Level
    cut_text: Optional[str] = Field(default=None, min_length=1, max_length=20)


class StageIn(BaseModel):
    stage: Stage


class SeenIn(BaseModel):
    notice_id: int = Field(ge=0)


def hashed(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def optional_user(authorization: str = Header(default="")) -> Optional[int]:
    """가입한 휴대폰이면 회원 번호, 아니면 None. 모르는 토큰은 401."""
    if not authorization.startswith("Bearer "):
        return None
    with db() as c:
        row = c.execute("SELECT id FROM users WHERE token_hash = ?", (hashed(authorization[7:]),)).fetchone()
    if not row:
        raise HTTPException(401, "다시 가입해 주세요.")
    return row["id"]


def current_user(uid: Optional[int] = Depends(optional_user)) -> int:
    if uid is None:
        raise HTTPException(401, "가입이 필요합니다.")
    return uid


def require_key(x_api_key: str = Header(default="")) -> None:
    if not INTERNAL_API_KEY:
        raise HTTPException(503, "서버에 INTERNAL_API_KEY가 설정되지 않았습니다.")
    if not secrets.compare_digest(x_api_key.encode(), INTERNAL_API_KEY.encode()):
        raise HTTPException(401, "담당자 키가 필요합니다.")


def page_file(name: str):
    return FileResponse(ROOT / "static" / name, media_type="text/html", headers={"Cache-Control": "no-cache", "X-Frame-Options": "DENY"})


@app.get("/", include_in_schema=False)
def page():
    return page_file("index.html")


@app.get("/health")
def health():
    return {"status": "ok"}


def squash(s: str) -> str:
    return re.sub(r"\s", "", s)


def load_residents() -> list:
    """주민 명단(residents.csv). 파일이 없으면 명단 확인을 하지 않아요."""
    f = ROOT / "residents.csv"
    if not f.exists():
        return []
    with f.open(encoding="utf-8-sig", newline="") as fp:
        return [(squash(r["이름"]), re.sub(r"\D", "", r["전화번호(가상)"]), re.sub(r"^.*?완도군", "", squash(r["주소(가상)"]))) for r in csv.DictReader(fp)]


RESIDENTS = load_residents()


def check_resident(p: MeIn, before=None) -> None:
    """가입: 이름·번호·주소가 명단의 한 사람과 모두 같아야 해요. 고치기: 바꾼 칸이 명단에 있는 값이어야 해요."""
    if not RESIDENTS:
        return

    def key(name, phone, addr):
        return squash(name), re.sub(r"\D", "", phone), re.sub(r"^.*?완도군", "", squash(addr))

    new = key(p.name, p.phone, p.addr)
    if before is None:
        ok = new in RESIDENTS
    else:
        old = key(before["name"], before["phone"], before["addr"])
        ok = all(new[i] == old[i] or any(r[i] == new[i] for r in RESIDENTS) for i in range(3))
    if not ok:
        raise HTTPException(403, "잘못된 정보를 입력하셨습니다")


def all_towns(c) -> list:
    return sorted((dict(r) for r in c.execute("SELECT town, level, cut_text FROM town_state")), key=lambda r: TOWNS.index(r["town"]))


@app.get("/api/state")
def get_state(town: Optional[str] = None):
    """완도군 모든 읍·면의 물 상태(지도용). town을 주면 그 동네 상태와 알림도 함께. 상태는 담당자가 정하고 측정값으로 자동으로 바뀌지 않아요."""
    if town is not None and town not in TOWNS:
        raise HTTPException(404, "완도군 읍·면만 볼 수 있어요.")
    with db() as c:
        towns = all_towns(c)
        if town is None:
            return {"towns": towns}
        s = next(t for t in towns if t["town"] == town)
        items = [dict(r) for r in c.execute("SELECT id, level, title, created_at FROM notices WHERE town = ? ORDER BY id DESC LIMIT 10", (town,))]
    return {"level": s["level"], "cut_text": s["cut_text"], "notices": items, "towns": towns}


@app.post("/api/me", status_code=201)
def sign_up(p: MeIn):
    """가입. 돌려주는 token은 그 휴대폰에만 저장되고, 서버에는 해시만 남아요."""
    check_resident(p)
    token = secrets.token_urlsafe(32)
    with db() as c:
        c.execute("INSERT INTO users (token_hash, name, phone, addr, agreed_at, town, pos) VALUES (?, ?, ?, ?, ?, ?, ?)", (hashed(token), p.name, p.phone, p.addr, now(), town_of(p.addr), p.pos))
        c.commit()
    return {"token": token}


@app.get("/api/me")
def get_me(uid: int = Depends(current_user)):
    with db() as c:
        return dict(c.execute("SELECT name, phone, addr FROM users WHERE id = ?", (uid,)).fetchone())


@app.put("/api/me")
def edit_me(p: MeIn, uid: int = Depends(current_user)):
    with db() as c:
        before = c.execute("SELECT name, phone, addr FROM users WHERE id = ?", (uid,)).fetchone()
        check_resident(p, before)
        if (before["name"], before["phone"], before["addr"]) != (p.name, p.phone, p.addr):
            c.execute("DELETE FROM reports WHERE user_id = ?", (uid,))  # 회원 정보가 바뀌면 전에 한 신고는 지워요
        c.execute("UPDATE users SET name = ?, phone = ?, addr = ?, town = ?, pos = ? WHERE id = ?", (p.name, p.phone, p.addr, town_of(p.addr), p.pos, uid))
        c.commit()
    return {"ok": True}


@app.get("/api/me/reports")
def my_reports(uid: int = Depends(current_user)):
    with db() as c:
        return {"items": [dict(r) for r in c.execute("SELECT id, text, stage FROM reports WHERE user_id = ? ORDER BY id DESC LIMIT 30", (uid,))]}


@app.post("/api/me/seen", status_code=204)
def seen(p: SeenIn, uid: int = Depends(current_user)):
    with db() as c:
        c.execute("UPDATE users SET seen = CASE WHEN seen > ? THEN seen ELSE ? END WHERE id = ?", (p.notice_id, p.notice_id, uid))
        c.commit()


@app.delete("/api/me", status_code=204)
def leave(uid: int = Depends(current_user)):
    """탈퇴. 이름·전화·주소와 배달 요청, 신고를 모두 지워요."""
    with db() as c:
        c.execute("DELETE FROM deliveries WHERE user_id = ?", (uid,))
        c.execute("DELETE FROM reports WHERE user_id = ?", (uid,))
        c.execute("DELETE FROM users WHERE id = ?", (uid,))
        c.commit()


@app.post("/api/reports", status_code=201)
def add_report(p: ReportIn, uid: Optional[int] = Depends(optional_user)):
    with db() as c:
        # 같은 사람의 같은 신고는 다 고칠 때까지 한 번만
        if uid is not None and c.execute("SELECT 1 FROM reports WHERE user_id = ? AND text = ? AND stage < 3", (uid, p.text)).fetchone():
            raise HTTPException(409, "이미 신고했어요.")
        rid = c.execute("INSERT INTO reports (text, created_at, user_id) VALUES (?, ?, ?) RETURNING id", (p.text, now(), uid)).fetchone()["id"]
        c.commit()
    return {"id": rid}


@app.post("/api/deliveries", status_code=201)
def add_delivery(p: DeliveryIn, uid: int = Depends(current_user)):
    with db() as c:
        if not c.execute("SELECT town FROM users WHERE id = ?", (uid,)).fetchone()["town"]:
            raise HTTPException(403, "완도군 주소가 필요해요.")
        rid = c.execute("INSERT INTO deliveries (qty, created_at, user_id, addr) SELECT ?, ?, id, addr FROM users WHERE id = ? RETURNING id", (p.qty, now(), uid)).fetchone()["id"]
        c.commit()
    return {"id": rid}


# ── 관리자 ──
admin = Depends(require_key)


@app.get("/api/admin/overview", dependencies=[admin])
def overview():
    with db() as c:
        def rows(sql):
            return [dict(r) for r in c.execute(sql)]

        return {
            "storage": "temp" if os.environ.get("VERCEL") and not PG_URL else "ok",
            "towns": all_towns(c),
            "reports": rows("SELECT r.id, r.text, r.stage, r.created_at, u.name, u.phone, u.addr, u.pos FROM reports r LEFT JOIN users u ON u.id = r.user_id ORDER BY r.stage = 3, r.id DESC LIMIT 100"),
            "deliveries": rows("SELECT d.id, d.qty, d.done, d.created_at, u.name, u.phone, d.addr FROM deliveries d LEFT JOIN users u ON u.id = d.user_id ORDER BY d.done, d.id DESC LIMIT 100"),
            "unseen": rows("""SELECT u.name, u.phone, u.town, n.title, n.created_at FROM users u JOIN notices n ON n.id = (SELECT MAX(id) FROM notices WHERE town = u.town)
                              WHERE n.level != 'ok' AND u.seen < n.id ORDER BY n.id"""),
        }


@app.post("/api/admin/state", dependencies=[admin])
def set_state(p: StateIn):
    """고른 읍·면의 물 상태를 바꾸고 알림을 보내요."""
    if set(p.towns) - set(TOWNS):
        raise HTTPException(422, "완도군 읍·면만 고를 수 있어요.")
    with db() as c:
        for t in dict.fromkeys(p.towns):
            c.execute("UPDATE town_state SET level = ?, cut_text = COALESCE(?, cut_text) WHERE town = ?", (p.level, p.cut_text, t))
            c.execute("INSERT INTO notices (town, level, title, created_at) VALUES (?, ?, ?, ?)", (t, p.level, TITLES[p.level], now()))
        c.commit()
    return {"ok": True}


def update_one(sql: str, args: tuple):
    with db() as c:
        if not c.execute(sql, args).rowcount:
            raise HTTPException(404, "찾을 수 없습니다.")
        c.commit()
    return {"ok": True}


@app.post("/api/admin/reports/{rid}/stage", dependencies=[admin])
def report_stage(rid: int, p: StageIn):
    return update_one("UPDATE reports SET stage = ? WHERE id = ?", (p.stage, rid))


@app.post("/api/admin/deliveries/{did}/done", dependencies=[admin])
def delivery_done(did: int):
    return update_one("UPDATE deliveries SET done = 1 WHERE id = ?", (did,))


# ── 실시간 수질 (K-water 공공데이터 API 중계) ──
class LiveError(Exception):
    pass


def from_xml(text: str) -> dict:
    root = ElementTree.fromstring(text)
    items = [{c.tag: (c.text or "").strip() for c in x} for x in root.iter("item")]
    code = root.findtext(".//resultCode")
    if code is None:
        raise ValueError
    return {"header": {"resultCode": code.strip()}, "body": {"items": {"item": items}, "totalCount": root.findtext(".//totalCount") or len(items)}}


def call_live(start: datetime, end: datetime, facility: str = "") -> list:
    q = {"_type": "json", "numOfRows": "1000", "pageNo": "1", "liIndDiv": "1", "stDt": f"{start:%Y-%m-%d}", "stTm": f"{start:%H}", "edDt": f"{end:%Y-%m-%d}", "edTm": f"{end:%H}"}
    if facility:
        q["fcltyMngNo"] = facility
    key = DATA_GO_KR_KEY if "%" in DATA_GO_KR_KEY else urllib.parse.quote(DATA_GO_KR_KEY, safe="")  # Encoding/Decoding 키 모두 가능
    out, page = [], 1
    while page <= 5:
        q["pageNo"] = str(page)
        try:
            with urllib.request.urlopen(f"{LIVE_URL}?serviceKey={key}&{urllib.parse.urlencode(q)}", timeout=12) as r:
                text = r.read().decode("utf-8", "replace")
        except Exception as e:  # 주소에 키가 들어 있으니 원래 오류 내용은 내보내지 않아요
            code = getattr(e, "code", None)
            raise LiveError("인증키를 확인해 주세요." if code in (401, 403) else "K-water 서버가 응답하지 않아요.") from None
        try:
            res = json.loads(text)["response"] if text.lstrip().startswith("{") else from_xml(text)
        except (ValueError, KeyError, TypeError, ElementTree.ParseError):
            raise LiveError("인증키를 확인해 주세요. 방금 신청했다면 잠시 뒤에 다시 해 보세요." if "KEY" in text.upper() else "K-water 서버가 예상과 다른 답을 보냈어요.") from None
        if str(res.get("header", {}).get("resultCode")) not in ("00", "0"):
            raise LiveError("K-water 서버가 오류를 알려 왔어요.")
        body = res.get("body") or {}
        items = (body.get("items") or {}).get("item") if isinstance(body.get("items"), dict) else []
        items = [items] if isinstance(items, dict) else (items or [])
        out += items
        if len(items) < 1000 or len(out) >= int(body.get("totalCount") or 0):
            break
        page += 1
    return out


def number(v) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def when(v) -> Optional[datetime]:
    s = re.sub(r"\D", "", str(v or ""))[:10]  # 예: 2015111824 (24시 = 다음 날 0시)
    try:
        return datetime.strptime(s[:8], "%Y%m%d").replace(tzinfo=KST) + timedelta(hours=int(s[8:10]))
    except ValueError:
        return None


def in_wando(x: dict) -> bool:
    return "완도" in f"{x.get('fcltyAddr')}{x.get('fcltyMngNm')}" or str(x.get("fcltyMngNo", "")).startswith("46890")


def fetch_live() -> dict:
    t = datetime.now(KST)
    latest = {}
    for x in filter(in_wando, call_live(t - timedelta(hours=6), t)):
        at = when(x.get("occrrncDt"))
        no = str(x.get("fcltyMngNo"))
        v = {k: number(x.get(f)) for k, f in (("tb", "tbVal"), ("cl", "clVal"), ("ph", "phVal"))}
        if at and any(n is not None for n in v.values()) and (no not in latest or at > latest[no]["at"]):
            name = re.sub(r"\(.*?\)|완도|정수장|\s", "", str(x.get("fcltyMngNm") or "")) or no
            latest[no] = {"name": name, "at": at, **v}
    items = [{**r, "at": r["at"].isoformat(timespec="minutes"), "late": t - r["at"] > timedelta(hours=3), "bad": [k for k, (lo, hi) in LIMITS.items() if r[k] is not None and not lo <= r[k] <= hi]} for r in latest.values()]
    return {"status": "ok" if items else "empty", "items": sorted(items, key=lambda r: r["name"]), "checked_at": now()}


_live: dict = {"until": 0.0, "data": None}
_live_lock = threading.Lock()


@app.get("/api/admin/live", dependencies=[admin])
def live():
    """정수장 실시간 수질. 하루 호출 한도를 아끼려고 10분 동안 같은 결과를 써요."""
    if not DATA_GO_KR_KEY:
        return {"status": "no_key", "items": []}
    with _live_lock:
        if time.monotonic() > _live["until"]:
            try:
                data, keep = fetch_live(), 600
            except LiveError as e:
                data, keep = {"status": "error", "message": str(e), "items": [], "checked_at": now()}, 60
            _live.update(data=data, until=time.monotonic() + keep)
        return _live["data"]
