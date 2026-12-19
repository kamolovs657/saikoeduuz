import hmac
import json
import os
import re
import secrets
import sqlite3
import sys
import time
import traceback
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import Flask, abort, g, jsonify, request, send_from_directory, session
from werkzeug.exceptions import HTTPException
from werkzeug.security import check_password_hash, generate_password_hash

from curriculum import ANSWERS, LEVEL_XP, MAX_TRIES, PASS_SCORE, SECTIONS

BASE = Path(__file__).resolve().parent
OWNER = "+998942236823"
packs = json.loads((BASE/"practice.json").read_text(encoding="utf8"))
TASKS = packs["tasks"]
PROJECTS = {SECTIONS[c][-1]: a for c,a in packs["projects"].items()}
ALLOWED_DOCS = {".docx",".xlsx",".pptx",".csv",".py",".js",".css",".sql",".svg",".psd",".ai",".fig",".json",".md",".mov"}
DATA = Path(os.environ.get("DATA_DIR", str(BASE)))
DATA.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA / "saiko.db"
UPLOADS = DATA / "uploads"
UPLOADS.mkdir(exist_ok=True)
STARTED = time.time()
TZ = timezone(timedelta(hours=5))  # Toshkent

TOPICS = [t for ids in SECTIONS.values() for t in ids]
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
VIDEO_EXT = {".mp4", ".webm", ".mov"}
ALLOWED_EXT = ALLOWED_DOCS | IMAGE_EXT | VIDEO_EXT | {".html", ".zip", ".txt", ".pdf"}


def load_secret_key():
    path = DATA / "secret.key"
    if not path.exists():
        path.write_text(secrets.token_hex(32))
    return path.read_text().strip()


app = Flask(__name__)
app.config.update(
    SECRET_KEY=load_secret_key(),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("HTTPS") == "1",
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
    MAX_CONTENT_LENGTH=200 * 1024 * 1024,
)

# ---------------------------------------------------------------- baza

SCHEMA = """
CREATE TABLE IF NOT EXISTS used_keys(digest TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS sessions_test(phone TEXT REFERENCES users(phone) ON UPDATE CASCADE ON DELETE CASCADE,topic TEXT,token TEXT,PRIMARY KEY(phone,topic));

CREATE TABLE IF NOT EXISTS lessons(topic TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS users(
  phone TEXT PRIMARY KEY, role TEXT NOT NULL DEFAULT 'user', password_hash TEXT NOT NULL,
  name TEXT NOT NULL DEFAULT '', blocked INTEGER NOT NULL DEFAULT 0,
  created INTEGER NOT NULL, last_seen INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS course_access(phone TEXT REFERENCES users(phone) ON UPDATE CASCADE ON DELETE CASCADE, course TEXT NOT NULL, PRIMARY KEY(phone,course));
CREATE TABLE IF NOT EXISTS topic_state(
  phone TEXT NOT NULL REFERENCES users(phone) ON UPDATE CASCADE ON DELETE CASCADE,
  topic TEXT NOT NULL, passed INTEGER NOT NULL DEFAULT 0, best INTEGER NOT NULL DEFAULT 0,
  attempts INTEGER NOT NULL DEFAULT 0, unlocked INTEGER NOT NULL DEFAULT 0,
  done INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(phone, topic));
CREATE TABLE IF NOT EXISTS submissions(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  phone TEXT NOT NULL REFERENCES users(phone) ON UPDATE CASCADE ON DELETE CASCADE,
  topic TEXT NOT NULL, filename TEXT NOT NULL, stored TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'pending', score INTEGER, comment TEXT NOT NULL DEFAULT '',
  created INTEGER NOT NULL, reviewed INTEGER, seen INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS points(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  phone TEXT NOT NULL REFERENCES users(phone) ON UPDATE CASCADE ON DELETE CASCADE,
  delta INTEGER NOT NULL, reason TEXT NOT NULL, created INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, phone TEXT, kind TEXT NOT NULL,
  text TEXT NOT NULL, created INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS days(
  phone TEXT NOT NULL REFERENCES users(phone) ON UPDATE CASCADE ON DELETE CASCADE,
  day TEXT NOT NULL, PRIMARY KEY(phone, day));
CREATE TABLE IF NOT EXISTS errors(
  id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, message TEXT NOT NULL,
  detail TEXT NOT NULL DEFAULT '', url TEXT NOT NULL DEFAULT '', phone TEXT,
  agent TEXT NOT NULL DEFAULT '', created INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS ix_events ON events(created);
CREATE INDEX IF NOT EXISTS ix_sub ON submissions(status, created);
"""


def now():
    return int(time.time())


def today():
    return datetime.now(TZ).date().isoformat()


def connect():
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    return con


def init_db():
    con = connect()
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(SCHEMA)
    con.execute("CREATE INDEX IF NOT EXISTS sub_phone ON submissions(phone,topic,status)")
    con.execute("CREATE INDEX IF NOT EXISTS point_phone ON points(phone)")
    for field in ("audio","video"):
        con.execute(f"CREATE INDEX IF NOT EXISTS lesson_{field} ON lessons(json_extract(data,'$.{field}'))")
    cols = {r[1] for r in con.execute("PRAGMA table_info(users)")}
    for col in ("access_start", "access_end"):
        if col not in cols: con.execute(f"ALTER TABLE users ADD COLUMN {col} INTEGER")
    for topic, lesson in json.loads((BASE / "lesson_seed.json").read_text(encoding="utf-8")).items():
        con.execute("INSERT OR IGNORE INTO lessons VALUES(?,?)", (topic, json.dumps(lesson)))
        if lesson.get("content_revision"):
            existing = json.loads(con.execute("SELECT data FROM lessons WHERE topic=?", (topic,)).fetchone()[0])
            if existing.get("content_revision", 0) < lesson["content_revision"]:
                for key in ("title", "content", "draft", "content_revision"):
                    existing[key] = lesson[key]
                con.execute("UPDATE lessons SET data=? WHERE topic=?", (json.dumps(existing), topic))
        if lesson.get("quiz_revision"):
            existing = json.loads(con.execute("SELECT data FROM lessons WHERE topic=?", (topic,)).fetchone()[0])
            if existing.get("quiz_revision", 0) < lesson["quiz_revision"]:
                existing.update(questions=lesson["questions"], quiz_revision=lesson["quiz_revision"])
                con.execute("UPDATE lessons SET data=? WHERE topic=?", (json.dumps(existing), topic))
    # Eski users.json / progress.json dan bir marta ko'chirish
    if not con.execute("SELECT 1 FROM users LIMIT 1").fetchone():
        users_file = BASE / "users.json"
        if users_file.exists():
            for phone, u in json.loads(users_file.read_text(encoding="utf-8")).items():
                con.execute("INSERT INTO users(phone,role,password_hash,created) VALUES(?,?,?,?)",
                            (phone, u["role"], u["password_hash"], now()))
            prog_file = BASE / "progress.json"
            if prog_file.exists():
                for phone, p in json.loads(prog_file.read_text(encoding="utf-8")).items():
                    if not con.execute("SELECT 1 FROM users WHERE phone=?", (phone,)).fetchone():
                        continue
                    for d in p.get("days", []):
                        con.execute("INSERT OR IGNORE INTO days VALUES(?,?)", (phone, d))
                    for t in p.get("done", []):
                        con.execute("INSERT OR IGNORE INTO topic_state(phone,topic,passed,done) VALUES(?,?,1,1)",
                                    (phone, t))
    # Bootstrap the owner from private deployment environment variables.
    admin_phone = os.getenv("ADMIN_PHONE", "").strip()
    admin_password = os.getenv("ADMIN_PASSWORD", "")
    if admin_phone or admin_password:
        if re.sub(r"\D", "", admin_phone) != re.sub(r"\D", "", OWNER):
            raise RuntimeError("ADMIN_PHONE must match the configured owner")
        if not 12 <= len(admin_password) <= 128:
            raise RuntimeError("ADMIN_PASSWORD must contain 12-128 characters")
        admin_name = os.getenv("ADMIN_NAME", "Admin").strip() or "Admin"
        existing = con.execute("SELECT password_hash FROM users WHERE phone=?", (OWNER,)).fetchone()
        pw_hash = existing[0] if existing and check_password_hash(existing[0], admin_password) else generate_password_hash(admin_password)
        con.execute("""INSERT INTO users(phone,name,role,password_hash,created) VALUES(?,?,'admin',?,?)
            ON CONFLICT(phone) DO UPDATE SET name=excluded.name,role='admin',blocked=0,password_hash=excluded.password_hash""", (OWNER, admin_name, pw_hash, now()))
    con.execute("UPDATE users SET name='Admin' WHERE role='admin' AND name=''")
    con.commit()
    con.close()


init_db()
with connect() as conn:
    QUIZ = {r[0]: bool(r[1]) for r in conn.execute("SELECT topic,json_array_length(data,'$.questions') FROM lessons")}
conn.close()


def db():
    if "db" not in g:
        g.db = connect()
    return g.db


@app.teardown_appcontext
def close_db(_):
    con = g.pop("db", None)
    if con:
        con.close()


def rows(sql, *args):
    return [dict(r) for r in db().execute(sql, args).fetchall()]


def row(sql, *args):
    r = db().execute(sql, args).fetchone()
    return dict(r) if r else None


def run(sql, *args):
    cur = db().execute(sql, args)
    db().commit()
    return cur


def log_event(kind, phone, text):
    run("INSERT INTO events(phone,kind,text,created) VALUES(?,?,?,?)", phone, kind, text, now())


def log_error(source, message, detail="", url="", phone=None, agent=""):
    try:
        run("INSERT INTO errors(source,message,detail,url,phone,agent,created) VALUES(?,?,?,?,?,?,?)",
            source, message[:500], detail[:4000], url[:300], phone, agent[:200], now())
    except Exception:
        pass


# ---------------------------------------------------------------- xavfsizlik

DUMMY_HASH = generate_password_hash(secrets.token_hex(16))
MAX_TRIES_LOGIN = 5
BLOCK_SECONDS = 15 * 60
failed = {}
report_times = []


def recent_fails(key):
    t = time.time()
    failed[key] = [x for x in failed.get(key, []) if t - x < BLOCK_SECONDS]
    return failed[key]


@app.before_request
def check_csrf():
    if request.method == "POST" and request.headers.get("X-Requested-With") != "saiko":
        abort(400)


@app.after_request
def security_headers(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers.setdefault("Cache-Control", "no-store")
    return resp


MESSAGES = {400: "So'rov noto'g'ri.", 401: "Avval kiring.", 403: "Ruxsat yo'q.",
            404: "Topilmadi.", 413: "Fayl juda katta (200 MB gacha)."}


@app.errorhandler(Exception)
def on_error(e):
    if isinstance(e, HTTPException):
        return jsonify(error=MESSAGES.get(e.code, e.description)), e.code
    log_error("backend", f"{type(e).__name__}: {e}", traceback.format_exc(), request.path,
              session.get("phone"), request.headers.get("User-Agent", ""))
    return jsonify(error="Serverda xatolik. Admin xabardor qilindi."), 500


def public_user(u):
    return {"phone": u["phone"], "role": u["role"], "name": u["name"],
            "owner": u["phone"]==OWNER and u["role"]=="admin", "impersonating": bool(session.get("admin"))}


def expired(u):
    return u["role"] == "user" and ((u["access_start"] is not None and now() < u["access_start"]) or (u["access_end"] is not None and now() >= u["access_end"]))

def local_input(ts):
    return datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%dT%H:%M") if ts is not None else ""

def stamp(u):
    import hashlib
    return hashlib.sha256(u["password_hash"].encode()).hexdigest()

def validate_session():
    actor=row("SELECT * FROM users WHERE phone=?",session.get("admin") or session.get("phone"))
    if not actor or actor["blocked"] or session.get("stamp")!=stamp(actor) or (session.get("admin") and actor["role"]!="admin"):
        session.clear()
        abort(401)
    return actor

def current():
    validate_session()
    u = row("SELECT * FROM users WHERE phone=?", session.get("phone"))
    if not u or (u["blocked"] and not session.get("admin")):
        session.clear()
        abort(401)
    if expired(u) and request.endpoint not in ("state", "me", "logout", "unimpersonate"):
        abort(403)
    run("UPDATE users SET last_seen=? WHERE phone=?", now(), u["phone"]) if not session.get("admin") and now()-u["last_seen"]>=60 else None
    return u


def require_admin():
    a = validate_session()
    if not a or a["role"] != "admin" or a["blocked"] or session.get("admin"):
        abort(403)
    return a


def label(u):
    if u.get("name"):
        return u["name"]
    p = u["phone"]
    return p[:4] + " ** *** " + p[-4:-2] + " " + p[-2:] if len(p) > 8 else p


# ---------------------------------------------------------------- kirish

@app.get("/api/me")
def me():
    return jsonify(public_user(current()))


@app.post("/api/login")
def login():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        abort(400)
    code = re.sub(r"\D", "", str(data.get("code", "")))[:4]
    number = re.sub(r"\D", "", str(data.get("number", "")))[:15]
    password = str(data.get("password", ""))[:128]
    phone = make_phone(code,number) or ""
    keys = [f"ip:{request.remote_addr}", f"phone:{phone}"]
    if any(len(recent_fails(k)) >= MAX_TRIES_LOGIN for k in keys):
        return jsonify(error="Juda ko'p urinish. 15 daqiqadan keyin qayta urinib ko'ring."), 429

    user = row("SELECT * FROM users WHERE phone=?", phone)
    ok = check_password_hash(user["password_hash"] if user else DUMMY_HASH, password) and user
    if ok:
        if user["blocked"]:
            return jsonify(error="Hisobingiz bloklangan. Admin bilan bog'laning."), 403
        for k in keys:
            failed.pop(k, None)
        session.clear()
        session.permanent = True
        session["stamp"]=stamp(user)
        session["phone"] = phone
        log_event("login", phone, "tizimga kirdi")
        return jsonify(public_user(user))
    for k in keys:
        failed.setdefault(k, []).append(time.time())
    return jsonify(error="Telefon raqam yoki parol noto'g'ri."), 401


@app.post("/api/logout")
def logout():
    session.clear()
    return jsonify(ok=True)


# ---------------------------------------------------------------- o'quvchi

COURSE_SECTIONS = {'web': ('WEB-INTRO', 'WEB-HTML', 'WEB-CSS', 'WEB-JS', 'WEB-BS', 'WEB-REACT', 'WEB-GIT', 'WEB-HOST', 'WEB-PORT'), 'python': ('PY-BASIC', 'PY-LOGIC', 'PY-DATA', 'PY-FUNC', 'PY-OOP', 'PY-FILE', 'PY-API', 'PY-DB', 'PY-BACKEND', 'PY-PROJECT'), 'design': ('GD-BASIC', 'GD-COLOR', 'GD-COMP', 'GD-TYPE', 'GD-PS', 'GD-AI', 'GD-FIGMA', 'GD-UIUX', 'GD-BRAND', 'GD-PORT'), 'literacy': ('CL-BASIC', 'CL-WIN', 'CL-FILE', 'CL-KEY', 'CL-WORD', 'CL-EXCEL', 'CL-PPT', 'CL-NET', 'CL-MAIL', 'CL-SEC', 'CL-AI')}

COURSE_SECTIONS["backend"] = ("WEB-BACKEND",)

def assigned_courses(phone):
    return [r['course'] for r in rows('SELECT course FROM course_access WHERE phone=?', phone)]

def topic_statuses(phone):
    allowed = {sec for c in assigned_courses(phone) for sec in COURSE_SECTIONS.get(c, ())}
    st = {r["topic"]: r for r in rows("SELECT * FROM topic_state WHERE phone=?", phone)}
    pending = {r["topic"] for r in rows("SELECT topic FROM submissions WHERE phone=? AND status='pending'", phone)}
    out = {}

    for sec, ids in SECTIONS.items():
        for i, t in enumerate(ids):
            r = st.get(t)
            if sec not in allowed or (r and r["unlocked"] == -1):
                s = "locked"
            elif r and r["done"]:
                s = "done"
            elif t in pending:
                s = "submitted"
            elif r and r["passed"]:
                s = "passed"
            elif (r and r["unlocked"]) or i == 0 or (st.get(ids[i - 1]) or {}).get("done"):
                s = "open"
            else:
                s = "locked"
            out[t] = {"status": s, "best": r["best"] if r else 0,
                      "tries_left": max(0, MAX_TRIES - (r["attempts"] if r else 0)),
                      "has_test": QUIZ.get(t,False)}
    return out


def xp_of(phone):
    return row("SELECT COALESCE(SUM(delta),0) x FROM points WHERE phone=?", phone)["x"]


def streak_of(phone):
    days = {r["day"] for r in rows("SELECT day FROM days WHERE phone=?", phone)}
    d = datetime.now(TZ).date()
    if d.isoformat() not in days:
        d -= timedelta(days=1)
    n = 0
    while d.isoformat() in days:
        n += 1
        d -= timedelta(days=1)
    return n


def leaderboard(limit=10):
    return rows("""SELECT u.phone, u.name, COALESCE(SUM(p.delta),0) xp FROM users u
                   LEFT JOIN points p ON p.phone=u.phone WHERE u.role='user' AND u.blocked=0
                   GROUP BY u.phone ORDER BY xp DESC, u.created LIMIT ?""", limit)


@app.get("/api/state")
def state():
    u = current()
    phone = u["phone"]
    if expired(u): return jsonify(expired=True, courses=[], topics={})
    run("INSERT OR IGNORE INTO days VALUES(?,?)", phone, today())
    xp = xp_of(phone)
    board = leaderboard(50)
    rank = next((i + 1 for i, b in enumerate(board) if b["phone"] == phone), None)
    subs = rows("""SELECT id,topic,status,score,comment,created,seen FROM submissions
                   WHERE phone=? ORDER BY id DESC LIMIT 50""", phone)
    return jsonify(
        access_end=u["access_end"], courses=assigned_courses(phone), topics={t:v for t,v in topic_statuses(phone).items() if v["status"]!="locked"}, xp=xp, level=xp // LEVEL_XP + 1, level_xp=LEVEL_XP,
        streak=streak_of(phone), rank=rank, subs=subs,
        news=[s for s in subs if s["status"] != "pending" and not s["seen"]],
        board=[{"name": label(b), "xp": b["xp"], "me": b["phone"] == phone} for b in board[:10]],
    )


@app.post("/api/test/start")
def start_test():
    phone=current()["phone"]
    t=body().get("topic")
    db().execute("BEGIN IMMEDIATE")
    info=topic_statuses(phone).get(t)
    if not info or info["status"]!="open" or not info["has_test"] or not info["tries_left"]:
        return jsonify(error="Test yopiq yoki jon qolmadi."),409
    token=secrets.token_hex(24)
    db().execute("INSERT INTO topic_state(phone,topic,attempts) VALUES(?,?,1) ON CONFLICT(phone,topic) DO UPDATE SET attempts=attempts+1",(phone,t))
    run("INSERT OR REPLACE INTO sessions_test VALUES(?,?,?)",phone,t,token)
    return jsonify(token=token,lives=info["tries_left"])

@app.post("/api/test/leave")
def leave_test():
    d=body()
    run("DELETE FROM sessions_test WHERE phone=? AND topic=? AND token=?",current()["phone"],d.get("topic"),d.get("token"))
    return jsonify(ok=True)

@app.post("/api/test")
def take_test():
    u = current()
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        abort(400)
    topic, given = data.get("topic"), data.get("answers")
    if topic not in TOPICS:
        abort(400)
    if not lesson_answers(topic):
        return jsonify(error="Bu mavzuga test hali qo'shilmagan."), 400
    right = lesson_answers(topic)
    if not isinstance(given, list) or len(given) != len(right):
        abort(400)
    db().execute("BEGIN IMMEDIATE")
    if topic_statuses(u["phone"])[topic]["status"]!="open" or not db().execute(
        "DELETE FROM sessions_test WHERE phone=? AND topic=? AND token=?", (u["phone"],topic,data.get("token"))).rowcount:
        return jsonify(error="Test yakunlangan yoki boshqa oynada ochilgan."),409
    wrong = [i for i, (a, b) in enumerate(zip(given, right)) if a != b]
    score = len(right) - len(wrong)
    passed = score * 100 >= len(right) * 80
    was = row("SELECT passed FROM topic_state WHERE phone=? AND topic=?", u["phone"], topic)
    db().execute("UPDATE topic_state SET best=max(best,?), passed=?,attempts=max(0,attempts-?) WHERE phone=? AND topic=?",(score,int(passed),int(passed),u["phone"],topic))
    xp_gain = 0
    if passed and not (was and was["passed"]):
        xp_gain = score * 5
        run("INSERT INTO points(phone,delta,reason,created) VALUES(?,?,?,?)",
            u["phone"], xp_gain, f"Test: {topic}", now())
    db().commit()
    if passed and topic not in TASKS:
        run("UPDATE topic_state SET done=1 WHERE phone=? AND topic=?", u["phone"], topic)
    log_event("test", u["phone"], f"{topic} testi: {score}/{len(right)} " + ("✓ o'tdi" if passed else "✗ o'tmadi"))
    return jsonify(score=score, total=len(right), passed=passed, wrong=wrong, xp=xp_gain,
                   tries_left=topic_statuses(u["phone"])[topic]["tries_left"])


@app.post("/api/submit")
def submit_work():
    u = current()
    topic = request.form.get("topic", "")
    f = request.files.get("file")
    if topic not in TASKS or not f or not f.filename:
        abort(400)
    info = topic_statuses(u["phone"])[topic]
    if info["status"] not in ("open", "passed") or (info["has_test"] and info["status"] != "passed"):
        return jsonify(error="Hozir bu mavzuga ish yuborib bo'lmaydi."), 403
    ext = Path(f.filename).suffix.lower()
    if ext not in ALLOWED_EXT:
        return jsonify(error="Bu fayl turi qabul qilinmaydi."), 400
    stored = uuid.uuid4().hex + ext
    f.save(UPLOADS / stored)
    db().execute("BEGIN IMMEDIATE")
    if topic_statuses(u["phone"])[topic]["status"]!=info["status"]:
        (UPLOADS/stored).unlink(missing_ok=True)
        abort(409)
    run("INSERT INTO submissions(phone,topic,filename,stored,note,created) VALUES(?,?,?,?,?,?)",
        u["phone"], topic, Path(f.filename).name[:120], stored, request.form.get("note", "")[:500], now())
    log_event("submit", u["phone"], f"{topic} bo'yicha amaliy ish yubordi")
    return jsonify(ok=True)


@app.post("/api/seen")
def seen():
    u = current()
    ids = [int(i) for i in (request.get_json(silent=True) or {}).get("ids", []) if str(i).isdigit()]
    for i in ids:
        run("UPDATE submissions SET seen=1 WHERE id=? AND phone=?", i, u["phone"])
    return jsonify(ok=True)


@app.get("/api/file/<int:sid>")
def get_file(sid):
    s = row("SELECT * FROM submissions WHERE id=?", sid)
    if not s:
        abort(404)
    current()
    owner = session.get("phone") == s["phone"]
    if not owner:
        require_admin()
    ext = Path(s["stored"]).suffix.lower()
    inline = ext in IMAGE_EXT | {".mp4", ".webm"}
    resp = send_from_directory(UPLOADS, s["stored"], as_attachment=not inline,
                               download_name=s["filename"], conditional=True)
    resp.headers["Content-Security-Policy"] = "sandbox; default-src 'none'; img-src 'self'; media-src 'self'"
    return resp


@app.post("/api/report-error")
def report_error():
    t = time.time()
    report_times[:] = [x for x in report_times if t - x < 60]
    if len(report_times) >= 30:
        return jsonify(ok=False)
    report_times.append(t)
    d = request.get_json(silent=True) or {}
    log_error("frontend", str(d.get("message", "?")), str(d.get("stack", "")), str(d.get("url", "")),
              session.get("phone"), request.headers.get("User-Agent", ""))
    return jsonify(ok=True)


# ---------------------------------------------------------------- admin

def make_phone(code, number):
    code = re.sub(r"\D", "", str(code))[:4]
    digits = re.sub(r"\D", "", str(number))
    if digits.startswith(code) and len(digits) >= len(code) + 9:
        digits = digits[len(code):]
    full = code + digits
    ok = len(full) == 12 if code == "998" else 8 <= len(full) <= 15
    return f"+{full}" if ok else None


def body():
    d = request.get_json(silent=True)
    if not isinstance(d, dict):
        abort(400)
    return d


@app.get("/api/admin/overview")
def overview():
    require_admin()
    since = now() - 7 * 86400
    series = []
    for i in range(6, -1, -1):
        day = (datetime.now(TZ).date() - timedelta(days=i)).isoformat()
        active = row("SELECT COUNT(*) c FROM days WHERE day=?", day)["c"]
        works = row("""SELECT COUNT(*) c FROM submissions
                       WHERE date(created+18000,'unixepoch')=?""", day)["c"]
        series.append({"day": day[5:], "active": active, "works": works})
    feed = rows("""SELECT e.kind,e.text,e.created,e.phone,u.name FROM events e
                   LEFT JOIN users u ON u.phone=e.phone ORDER BY e.id DESC LIMIT 25""")
    for f in feed:
        f["who"] = label({"name": f.pop("name") or "", "phone": f["phone"] or ""})
    return jsonify(
        students=row("SELECT COUNT(*) c FROM users WHERE role='user'")["c"],
        active_today=row("SELECT COUNT(*) c FROM days WHERE day=?", today())["c"],
        pending=row("SELECT COUNT(*) c FROM submissions WHERE status='pending'")["c"],
        errors_24h=row("SELECT COUNT(*) c FROM errors WHERE created>?", now() - 86400)["c"],
        tests=row("SELECT COUNT(*) c FROM events WHERE kind='test' AND created>?", since)["c"],
        series=series, feed=feed,
        board=[{"name": label(b), "xp": b["xp"], "phone": b["phone"]} for b in leaderboard(5)],
    )


@app.get("/api/admin/students")
def students():
    require_admin()
    out = rows("""SELECT u.phone,u.name,u.blocked,u.created,u.last_seen,u.access_start,u.access_end,
                  (SELECT MAX(created) FROM submissions WHERE phone=u.phone) latest_work,
                  COALESCE((SELECT SUM(delta) FROM points WHERE phone=u.phone),0) xp,
                  (SELECT COUNT(*) FROM topic_state WHERE phone=u.phone AND done=1) done,
                  (SELECT COUNT(*) FROM submissions WHERE phone=u.phone AND status='pending') pending,
                  (SELECT COUNT(*) FROM submissions WHERE phone=u.phone AND status!='pending') reviewed
                  FROM users u WHERE u.role='user' ORDER BY u.created DESC""")
    return jsonify(students=out, total_topics=len(TOPICS))


def new_password():
    return secrets.token_urlsafe(6)


@app.post("/api/admin/students")
def add_student():
    require_admin()
    d = body()
    name = str(d.get("name", "")).strip()[:60]
    phone = make_phone(d.get("code", "998"), d.get("number", ""))
    if not name:
        return jsonify(error="Ismni kiriting."), 400
    if phone==OWNER or (d.get("role")=="admin" and require_admin()["phone"]!=OWNER): abort(403)
    if not phone:
        return jsonify(error="Telefon raqam noto'g'ri."), 400
    if row("SELECT 1 FROM users WHERE phone=?", phone):
        return jsonify(error="Bu raqam avval qo'shilgan."), 409
    pw = str(body().get("password", ""))
    if not 8 <= len(pw) <= 128:
        return jsonify(error="Parol 8–128 belgi bo‘lsin."), 400
    start=end=None
    if d.get("days") and d.get("role")!="admin":
        if not re.fullmatch("[0-9]{1,4}",str(d["days"])) or not 1<=int(d["days"])<=3650: abort(400)
        start=now()
        end=start+86400*int(d["days"])
    run("INSERT INTO users(phone,role,password_hash,name,created,access_start,access_end) VALUES(?,?,?,?,?,?,?)",
        phone, "admin" if d.get("role") == "admin" else "user", generate_password_hash(pw), name, now(),start,end)
    log_event("admin", phone, f"{name} qo'shildi")
    return jsonify(phone=phone, name=name, password=pw)


def student_or_404(phone):
    s = row("SELECT * FROM users WHERE phone=? AND role='user'", phone)
    if not s:
        abort(404)
    return s


@app.get("/api/admin/student/<phone>")
def student_detail(phone):
    require_admin()
    s = student_or_404(phone)
    st = {r["topic"]: r for r in rows("SELECT * FROM topic_state WHERE phone=?", phone)}
    topics = {t: {**v, "attempts": st.get(t, {}).get("attempts", 0), "unlocked": st.get(t, {}).get("unlocked", 0)}
              for t, v in topic_statuses(phone).items()}
    return jsonify(
        student={**{k: s[k] for k in ("phone", "name", "blocked", "created", "last_seen")}, "access_start":local_input(s["access_start"]), "access_end":local_input(s["access_end"])},
        courses=assigned_courses(phone), xp=xp_of(phone), streak=streak_of(phone), topics=topics, max_tries=MAX_TRIES,
        points=rows("SELECT delta,reason,created FROM points WHERE phone=? ORDER BY id DESC LIMIT 15", phone),
        subs=rows("SELECT id,topic,filename,status,score,created FROM submissions WHERE phone=? ORDER BY id DESC LIMIT 15", phone),
    )


@app.post("/api/admin/student/<phone>/access")
def student_access(phone):
    require_admin()
    student_or_404(phone)
    d=body()
    try:
        start,end=[int(datetime.strptime(d[k], "%Y-%m-%dT%H:%M").replace(tzinfo=TZ).timestamp()) if d.get(k) else None for k in ("start","end")]
        if start is not None and end is not None and end <= start: raise ValueError()
    except (ValueError, TypeError): return jsonify(error="Muddat noto‘g‘ri"),400
    run("UPDATE users SET access_start=?,access_end=? WHERE phone=?",start,end,phone)
    return jsonify(ok=True)

@app.post("/api/admin/student/<phone>/update")
def student_update(phone):
    require_admin()
    student_or_404(phone)
    d = body()
    name = str(d.get("name", "")).strip()[:60]
    new = make_phone(d.get("code", "998"), d.get("number", "")) if d.get("number") else phone
    if new == OWNER: abort(403)
    if not name or not new:
        return jsonify(error="Ism yoki raqam noto'g'ri."), 400
    if new != phone and row("SELECT 1 FROM users WHERE phone=?", new):
        return jsonify(error="Bu raqam boshqa o'quvchida bor."), 409
    run("UPDATE users SET name=?, phone=? WHERE phone=?", name, new, phone)
    return jsonify(phone=new)


@app.post("/api/admin/student/<phone>/password")
def student_password(phone):
    require_admin()
    student_or_404(phone)
    pw = str(body().get("password", ""))
    if not 8 <= len(pw) <= 128:
        return jsonify(error="Parol 8–128 belgi bo‘lsin."), 400
    run("UPDATE users SET password_hash=? WHERE phone=?", generate_password_hash(pw), phone)
    return jsonify(password=pw)


@app.post("/api/admin/student/<phone>/block")
def student_block(phone):
    require_admin()
    student_or_404(phone)
    run("UPDATE users SET blocked=? WHERE phone=?", int(bool(body().get("blocked"))), phone)
    return jsonify(ok=True)


@app.post("/api/admin/student/<phone>/delete")
def student_delete(phone):
    require_admin()
    student_or_404(phone)
    files = [r["stored"] for r in rows("SELECT stored FROM submissions WHERE phone=?", phone)]
    run("DELETE FROM users WHERE phone=?", phone)
    for f in files:
        (UPLOADS / f).unlink(missing_ok=True)
    return jsonify(ok=True)


@app.post("/api/admin/student/<phone>/course")
def student_course(phone):
    require_admin()
    student_or_404(phone)
    d = body()
    course = d.get('course')
    if course not in COURSE_SECTIONS or not isinstance(d.get('enabled'), bool): abort(400)
    if d['enabled']:
        run('INSERT OR IGNORE INTO course_access VALUES(?,?)', phone, course)
    else:
        run('DELETE FROM course_access WHERE phone=? AND course=?', phone, course)
    return jsonify(ok=True)

@app.post("/api/admin/student/<phone>/topic")
def student_topic(phone):
    require_admin()
    student_or_404(phone)
    d = body()
    topic, action = d.get("topic"), d.get("action")
    if topic not in TOPICS:
        abort(400)
    if not any(topic in SECTIONS[sec] for c in assigned_courses(phone) for sec in COURSE_SECTIONS[c]): abort(403)
    if action in ("wipe","reset","lock","done"):
        run("DELETE FROM sessions_test WHERE phone=? AND topic=?",phone,topic)
    if action == 'wipe':
        con = db()
        with con:
            con.execute('DELETE FROM submissions WHERE phone=? AND topic=?', (phone, topic))
            con.execute('DELETE FROM points WHERE phone=? AND reason IN (?,?)', (phone, f'Test: {topic}', f'Amaliy ish: {topic}'))
            con.execute('INSERT INTO topic_state(phone,topic,unlocked) VALUES(?,?,1) ON CONFLICT(phone,topic) DO UPDATE SET unlocked=1,done=0,passed=0,best=0,attempts=0', (phone,topic))
        return jsonify(ok=True)
    run("INSERT OR IGNORE INTO topic_state(phone,topic) VALUES(?,?)", phone, topic)
    sql = {"life":"UPDATE topic_state SET attempts=max(0,attempts-1) WHERE phone=? AND topic=?", "unlock": "UPDATE topic_state SET unlocked=1 WHERE phone=? AND topic=?",
           "lock": "UPDATE topic_state SET unlocked=-1 WHERE phone=? AND topic=?",
           "done": "UPDATE topic_state SET done=1, passed=1, unlocked=1 WHERE phone=? AND topic=?",
           "reset": "UPDATE topic_state SET attempts=0 WHERE phone=? AND topic=?",
           "wipe": "DELETE FROM topic_state WHERE phone=? AND topic=?"}.get(action)
    if not sql:
        abort(400)
    run(sql, phone, topic)
    return jsonify(ok=True)


@app.post("/api/admin/points")
def add_points():
    require_admin()
    d = body()
    s = student_or_404(str(d.get("phone", "")))
    try:
        delta = int(d.get("delta"))
    except (TypeError, ValueError):
        abort(400)
    reason = str(d.get("reason", "")).strip()[:80] or "Admin ball"
    if delta == 0 or abs(delta) > 1000:
        return jsonify(error="Ball 1 dan 1000 gacha bo'lsin."), 400
    run("INSERT INTO points(phone,delta,reason,created) VALUES(?,?,?,?)", s["phone"], delta, reason, now())
    log_event("points", s["phone"], f"{delta:+d} ball: {reason}")
    return jsonify(xp=xp_of(s["phone"]))


@app.get("/api/admin/submissions")
def submissions():
    require_admin()
    conditions, params = [], []
    if request.args.get("status") == "pending":
        conditions.append("s.status='pending'")
    if request.args.get("phone"):
        conditions.append("s.phone=?")
        params.append(request.args["phone"])
    only = "WHERE " + " AND ".join(conditions) if conditions else ""
    out = rows(f"""SELECT s.id,s.phone,s.topic,s.filename,s.stored,s.note,s.status,s.score,s.comment,s.created,u.name
                   FROM submissions s JOIN users u ON u.phone=s.phone {only}
                   ORDER BY (s.status='pending') DESC, s.id DESC LIMIT 60""", *params)
    for s in out:
        ext = Path(s.pop("stored")).suffix.lower()
        s["kind"] = "image" if ext in IMAGE_EXT else "video" if ext in {".mp4", ".webm"} else "file"
    return jsonify(submissions=out)

@app.get("/api/admin/answers/<topic>")
def solutions(topic):
    require_admin()
    return jsonify(items=[a["admin_only"] for a in (TASKS.get(topic),PROJECTS.get(topic)) if a])

@app.get("/api/admin/team")
def team():
    if require_admin()["phone"]!=OWNER: abort(403)
    return jsonify(items=rows("SELECT phone,name FROM users WHERE role='admin'"))

@app.post("/api/admin/team/remove")
def remove_admin():
    if require_admin()["phone"]!=OWNER: abort(403)
    phone=body().get("phone")
    if phone==OWNER: abort(403)
    if not run("DELETE FROM users WHERE role='admin' AND phone=?",phone).rowcount: abort(404)
    log_event("admin",OWNER,"Admin o‘chirildi "+phone)
    return jsonify(ok=True)

@app.post("/api/owner/reset")
def reset_owner():
    import hashlib
    d=body()
    key=os.getenv("OWNER_RECOVERY_KEY","")
    pw=str(d.get("password",""))
    if len(key)<32 or not secrets.compare_digest(key.encode(),str(d.get("key","")).encode()) or make_phone("998",d.get("number",""))!=OWNER: abort(403)
    if not 12<=len(pw)<=128: return jsonify(error="Yangi parol 12–128 belgi bo‘lsin."),400
    profile=os.getenv("OWNER_PROFILE_HASH")
    if profile:
        answers=[str(d.get(k,"")).strip().casefold() for k in ("name","alias","birth","father","grandfather","song")]
        if answers[0]=="said": answers[0]="saidbek"
        if not check_password_hash(profile,"|".join(answers)): abort(403)
    digest=hashlib.sha256(key.encode()).hexdigest()
    if not db().execute("INSERT OR IGNORE INTO used_keys VALUES(?)",(digest,)).rowcount:
        return jsonify(error="Kalit ishlatilgan. Serverda yangi kalit belgilang."),409
    run("""INSERT INTO users(phone,name,role,password_hash,created) VALUES(?,'Saidbek','admin',?,?)
        ON CONFLICT(phone) DO UPDATE SET role='admin',blocked=0,name='Saidbek',password_hash=excluded.password_hash""",OWNER,generate_password_hash(pw),now())
    failed.pop("phone:"+OWNER,None)
    session.clear()
    return jsonify(ok=True)


@app.post("/api/admin/submissions/<int:sid>/review")
def review(sid):
    require_admin()
    s = row("SELECT * FROM submissions WHERE id=?", sid)
    if not s or s["status"] != "pending":
        return jsonify(error="Bu ish allaqachon ko'rib chiqilgan."), 409
    d = body()
    approve = bool(d.get("approve"))
    comment = str(d.get("comment", "")).strip()[:300]
    score = max(0, min(100, int(d.get("score") or 0))) if approve else None
    if not run("UPDATE submissions SET status=?, score=?, comment=?, reviewed=? WHERE id=? AND status='pending'",
        "approved" if approve else "rejected", score, comment, now(), sid).rowcount: abort(409)
    if approve:
        run("""INSERT INTO topic_state(phone,topic,passed,done) VALUES(?,?,1,1)
               ON CONFLICT(phone,topic) DO UPDATE SET done=1, passed=1""", s["phone"], s["topic"])
        run("INSERT INTO points(phone,delta,reason,created) VALUES(?,?,?,?)",
            s["phone"], score, f"Amaliy ish: {s['topic']}", now())
    log_event("review", s["phone"], f"{s['topic']} ishi " + (f"qabul qilindi ({score} ball)" if approve else "qaytarildi"))
    return jsonify(ok=True)


@app.post("/api/admin/impersonate")
def impersonate():
    admin = require_admin()
    s = student_or_404(str(body().get("phone", "")))
    session["admin"] = admin["phone"]
    session["phone"] = s["phone"]
    return jsonify(public_user(s))


@app.post("/api/unimpersonate")
def unimpersonate():
    if not session.get("admin"):
        abort(400)
    session["phone"] = session.pop("admin")
    return jsonify(public_user(current()))


@app.get("/api/admin/errors")
def errors():
    require_admin()
    return jsonify(errors=rows("""SELECT e.*,u.name FROM errors e LEFT JOIN users u ON u.phone=e.phone
                                  ORDER BY e.id DESC LIMIT 80"""))


@app.post("/api/admin/errors/clear")
def errors_clear():
    require_admin()
    run("DELETE FROM errors")
    return jsonify(ok=True)


@app.get("/api/admin/health")
def health():
    require_admin()
    size = sum(f.stat().st_size for f in UPLOADS.iterdir() if f.is_file())
    return jsonify(uptime=int(time.time() - STARTED), db_kb=DB_PATH.stat().st_size // 1024,
                   uploads_mb=round(size / 1048576, 1), python=sys.version.split()[0])


def lesson_answers(topic):
    r = row("SELECT data FROM lessons WHERE topic=?", topic)
    return [q["answer"] for q in json.loads(r["data"])["questions"]] if r else ANSWERS.get(topic, [])

@app.get("/api/lesson/<topic>")
def lesson_get(topic):
    u = current()
    status=topic_statuses(u["phone"]).get(topic,{}).get("status","locked")
    if u["role"]!="admin" and status=="locked": abort(403)
    r = row("SELECT data FROM lessons WHERE topic=?", topic)
    if not r: return jsonify(lesson=None)
    d = json.loads(r["data"])
    for q in d["questions"]:
        q.pop("answer", None)
        q.pop("explanation", None)
    d["requires_practice"]=topic in TASKS
    if topic in TASKS:
        if not QUIZ.get(topic) or status in ("passed","submitted","done"):
            d["practice"]=[{k:v for k,v in a.items() if k!="admin_only"} for a in (TASKS[topic],PROJECTS.get(topic)) if a]
    return jsonify(lesson=d)

@app.get("/api/admin/lessons")
def lesson_list():
    require_admin()
    return jsonify(lessons={r.pop("topic"):r for r in rows("""SELECT topic,json_extract(data,'$.title') title,json_extract(data,'$.audio') audio,json_extract(data,'$.video') video,json_extract(data,'$.draft') draft FROM lessons""")})

@app.post("/api/admin/lesson/<topic>")
def lesson_save(topic):
    require_admin()
    if topic not in TOPICS: abort(404)
    r = row("SELECT data FROM lessons WHERE topic=?", topic)
    if not r: abort(404)
    d = json.loads(r["data"])
    kind = request.form.get("kind")
    if kind not in ("audio", "video"): abort(400)
    f = request.files.get("file")
    if request.form.get("remove") == "1":
        d[kind] = ""
    else:
        ext = Path(f.filename).suffix.lower() if f else ""
        allowed = {".mp3", ".wav", ".ogg", ".m4a"} if kind == "audio" else {".mp4", ".webm"}
        if ext not in allowed: abort(400)
        name = uuid.uuid4().hex + ext
        f.save(UPLOADS / name)
        d[kind] = "/api/media/" + name
    run("UPDATE lessons SET data=? WHERE topic=?", json.dumps(d), topic)
    return jsonify(lesson={k:d.get(k) for k in ("title","draft","audio","video")})

@app.get("/api/media/<name>")
@app.get("/api/audio/<name>")
def audio_get(name):
    u = current()
    if not re.fullmatch(r"[a-f0-9]{32}\.(mp3|wav|ogg|m4a|webm|mp4)", name): abort(404)
    if u["role"] != "admin":
        statuses = topic_statuses(u["phone"])
        urls=("/api/media/"+name,"/api/audio/"+name)
        links=rows("SELECT topic FROM lessons WHERE json_extract(data,'$.audio') IN (?,?) OR json_extract(data,'$.video') IN (?,?)",*urls,*urls)
        if not any(statuses.get(r["topic"],{}).get("status","locked")!="locked" for r in links):abort(403)
    return send_from_directory(UPLOADS, name)

@app.get("/healthz")
def healthz():
    return jsonify(status="ok")


@app.get("/")
@app.get("/<path:path>")
def frontend(path="index.html"):
    if path in ("admin","admin/"): path="index.html"
    if path.startswith("api/"): abort(404)
    root=BASE.parent/"frontend"/"dist"
    if re.fullmatch(r"assets/[a-zA-Z0-9_-]+\.(js|css)",path) and request.accept_encodings["gzip"] and (root/(path+".gz")).is_file():
        resp=send_from_directory(root,path+".gz",mimetype="text/css" if path.endswith(".css") else "text/javascript",max_age=31536000)
        resp.headers["Content-Encoding"]="gzip"
        resp.vary.add("Accept-Encoding")
        return resp
    return send_from_directory(root,path,max_age=31536000 if path.startswith("assets/") else 0)

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
