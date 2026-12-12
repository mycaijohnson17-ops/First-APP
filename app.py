"""Campus Circle: college-only app to find your people.

Run:   pip install flask pillow
       python app.py          -> http://localhost:5000
Dev mode (default) prints the email code to the console and shows it on screen.
Production: DEV=0 SECRET_KEY=... SMTP_HOST=... SMTP_USER=... SMTP_PASS=... SMTP_FROM=...
schools.json: US schools and email domains. student_domains.json (optional): {school: [student-only domains]}.
ADMIN_EMAILS=you@school.edu enables /admin (review reports and student-added schools).
Yoti 18+ check: set YOTI_SDK_ID, YOTI_API_KEY and BASE_URL (your public URL). AGE_CHECK=dev gives a simulated check.
"""
import datetime, io, json, os, random, secrets, smtplib, sqlite3, time, urllib.request
from email.message import EmailMessage
from functools import wraps
from flask import Flask, abort, flash, g, jsonify, redirect, make_response, render_template_string, request, send_from_directory, session, url_for
from markupsafe import Markup, escape
from PIL import Image, ImageOps
from werkzeug.security import check_password_hash, generate_password_hash

DEV = os.environ.get("DEV", "1") == "1"
DB = os.environ.get("DB", "campus.db")
YOTI_SDK, YOTI_KEY = os.environ.get("YOTI_SDK_ID", ""), os.environ.get("YOTI_API_KEY", "")
BASE_URL = os.environ.get("BASE_URL", os.environ.get("RENDER_EXTERNAL_URL", "http://localhost:5000")).rstrip("/")
AGE_MODE = "yoti" if YOTI_SDK and YOTI_KEY else "dev" if os.environ.get("AGE_CHECK") == "dev" else "off"
ADMINS = {e.strip().lower() for e in os.environ.get("ADMIN_EMAILS", "").split(",") if e.strip()}
BETA_EMAILS = {e.strip().lower() for e in os.environ.get("BETA_EMAILS", "").split(",") if e.strip()}
BETA_ONLY = os.environ.get("BETA_ONLY", "1") == "1"
SECRET_KEY = os.environ.get("SECRET_KEY", "dev-only-change-me")
if not DEV:
    required = ("SECRET_KEY", "SMTP_HOST", "SMTP_USER", "SMTP_PASS", "SMTP_FROM", "YOTI_SDK_ID", "YOTI_API_KEY")
    missing = [key for key in required if not os.environ.get(key)]
    if BETA_ONLY and not BETA_EMAILS:
        missing.append("BETA_EMAILS (one or more invite addresses)")
    if SECRET_KEY == "dev-only-change-me":
        missing.append("a non-default SECRET_KEY")
    if os.environ.get("AGE_CHECK") == "dev":
        raise RuntimeError("AGE_CHECK=dev is only allowed when DEV=1.")
    if missing:
        raise RuntimeError("Production configuration is incomplete: " + ", ".join(missing))
    if not BASE_URL.startswith("https://"):
        raise RuntimeError("Production BASE_URL must use HTTPS.")
BLOCKED = {"faculty", "staff", "employee", "employees", "alumni", "alum", "retiree", "retirees", "hr", "admin"}
SEED = [("📚", "Study Buddies", "Find people to grind through finals with."), ("⚽", "Intramurals", "Pickup games and rec leagues."),
        ("🍜", "Foodies", "Cheap eats and dining hall hacks."), ("🎮", "Gamers", "Console, PC and tabletop."),
        ("👋", "Newcomers & Transfers", "New here? Start here.")]

app = Flask(__name__)
app.secret_key = SECRET_KEY
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=not DEV,
    MAX_CONTENT_LENGTH=8 * 1024 * 1024,
)
Image.MAX_IMAGE_PIXELS = 40_000_000  # refuse decompression bombs

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, email TEXT UNIQUE, pw TEXT, name TEXT, school TEXT,
  year TEXT DEFAULT '', major TEXT DEFAULT '', bio TEXT DEFAULT '', interests TEXT DEFAULT '',
  verified INTEGER DEFAULT 0, code TEXT, code_exp REAL, tries INTEGER DEFAULT 0, grad INTEGER, verified_at REAL, suspended INTEGER DEFAULT 0, age_ok INTEGER DEFAULT 0, yoti_session TEXT);
CREATE TABLE IF NOT EXISTS swipes(a INTEGER, b INTEGER, liked INTEGER, PRIMARY KEY(a,b));
CREATE TABLE IF NOT EXISTS communities(id INTEGER PRIMARY KEY, school TEXT, name TEXT, about TEXT, emoji TEXT, owner INTEGER);
CREATE TABLE IF NOT EXISTS members(cid INTEGER, uid INTEGER, PRIMARY KEY(cid,uid));
CREATE TABLE IF NOT EXISTS posts(id INTEGER PRIMARY KEY, cid INTEGER, uid INTEGER, body TEXT, ts REAL);
CREATE TABLE IF NOT EXISTS msgs(id INTEGER PRIMARY KEY, a INTEGER, b INTEGER, body TEXT, ts REAL);
CREATE TABLE IF NOT EXISTS schools(name TEXT PRIMARY KEY, domains TEXT, student_domains TEXT DEFAULT '', reviewed INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS reports(reporter INTEGER, target INTEGER, reason TEXT, ts REAL, PRIMARY KEY(reporter,target));
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, cid INTEGER, uid INTEGER, title TEXT, place TEXT, ts REAL, cap INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS rsvps(eid INTEGER, uid INTEGER, PRIMARY KEY(eid,uid));
CREATE TABLE IF NOT EXISTS photos(uid INTEGER PRIMARY KEY, data BLOB, etag TEXT);
"""

# ---------- data helpers ----------
def db():
    if "db" not in g:
        g.db = sqlite3.connect(DB)
        g.db.row_factory = sqlite3.Row
    return g.db

@app.teardown_appcontext
def close_db(_):
    d = g.pop("db", None)
    if d:
        d.close()

def q(sql, *a): return db().execute(sql, a).fetchall()
def q1(sql, *a): return db().execute(sql, a).fetchone()
def run(sql, *a):
    c = db().execute(sql, a)
    db().commit()
    return c.lastrowid

def init():
    here = os.path.dirname(os.path.abspath(__file__))
    with sqlite3.connect(DB) as c:
        c.executescript(SCHEMA)
        for col in ("grad INTEGER", "verified_at REAL", "suspended INTEGER DEFAULT 0", "age_ok INTEGER DEFAULT 0", "yoti_session TEXT"):  # upgrade older databases
            try:
                c.execute("ALTER TABLE users ADD COLUMN " + col)
            except sqlite3.OperationalError:
                pass
        with open(os.path.join(here, "schools.json"), encoding="utf-8") as f:
            c.executemany("INSERT OR IGNORE INTO schools(name,domains) VALUES(?,?)", [(n, json.dumps(d)) for n, d in json.load(f).items()])
        p = os.path.join(here, "student_domains.json")
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                for n, d in json.load(f).items():
                    c.execute("UPDATE schools SET student_domains=? WHERE name=?", (json.dumps(d), n))

def seed_school(school):
    if not q1("SELECT 1 FROM communities WHERE school=?", school):
        db().executemany("INSERT INTO communities(school,name,about,emoji,owner) VALUES(?,?,?,?,0)",
                         [(school, n, a, e) for e, n, a in SEED])
        db().commit()

def tags(s): return [t.strip().lower() for t in (s or "").split(",") if t.strip()]

def ago(ts):
    s = int(time.time() - ts)
    return "now" if s < 60 else f"{s // 60}m" if s < 3600 else f"{s // 3600}h" if s < 86400 else f"{s // 86400}d"

def when(ts):
    d = datetime.datetime.fromtimestamp(ts)
    return f"{d:%a %b} {d.day} · {d.hour % 12 or 12}:{d:%M} {'AM' if d.hour < 12 else 'PM'}"

def avatar(uid, name, size=38):
    """Round avatar: initial on a color, with the student's photo laid over it when they have one."""
    n = escape((name or "?")[:1].upper())
    return Markup(f'<div class=av style="width:{size}px;height:{size}px;font-size:{int(size / 2.4)}px;background:hsl({205 + (int(uid) * 47) % 16} 55% 45%)">'
                  f'{n}<img src="/photo/{int(uid)}" alt="" loading=lazy onerror="this.remove()"></div>')

app.jinja_env.globals.update(avatar=avatar, when=when, hue=lambda i: 205 + (i * 47) % 16, ago=ago, admins=ADMINS)

# ---------- auth ----------
def matches(d, bases): return any(d == b or d.endswith("." + b) for b in bases)

def school_for_domain(d):
    return next((r for r in q("SELECT * FROM schools") if matches(d, json.loads(r["domains"]))), None)

def email_error(email, sch):
    """Student-only rule: use the school's student-only domains if known, and refuse staff/alumni subdomains."""
    d = email.rsplit("@", 1)[-1].lower()
    allowed = json.loads(sch["student_domains"] or "[]") or json.loads(sch["domains"])
    if not matches(d, allowed):
        return f"Use your official {sch['name']} student email."
    if BLOCKED & set(d.split(".")[:-2]):
        return "That looks like a staff or alumni address. Use your student email."

def graduated(u):
    t = datetime.date.today()
    return bool(u["grad"]) and (t.year, t.month) > (u["grad"], 6)

def send_code(email, code):
    host = os.environ.get("SMTP_HOST")
    if not host:
        print(f"[verify] {email}: {code}")
        return
    m = EmailMessage()
    m["Subject"], m["From"], m["To"] = "Your Campus Circle code", os.environ["SMTP_FROM"], email
    m.set_content(f"Your verification code is {code}. It expires in 10 minutes.")
    with smtplib.SMTP(host, 587) as s:
        s.starttls()
        s.login(os.environ["SMTP_USER"], os.environ["SMTP_PASS"])
        s.send_message(m)

def auth(f):
    @wraps(f)
    def w(*a, **k):
        u = q1("SELECT * FROM users WHERE id=? AND verified=1", session.get("uid"))
        if not u:
            return redirect(url_for("login"))
        if u["suspended"] or graduated(u):
            session.clear()
            flash("Your account is under review." if u["suspended"] else "Campus Circle is for current students. Congrats on graduating!")
            return redirect(url_for("login"))
        if AGE_MODE != "off" and not u["age_ok"]:
            return redirect(url_for("agecheck"))
        if time.time() - (u["verified_at"] or 0) > 180 * 86400:  # student mailboxes close after graduation
            return redirect(url_for("reverify"))
        g.u = u
        return f(*a, **k)
    return w

@app.before_request
def csrf():
    if request.method == "POST" and not request.is_json:
        tok = request.form.get("_t", "").encode()
        if not secrets.compare_digest(tok, session.get("t", "x").encode()):
            abort(400)

@app.after_request
def security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(self), microphone=(), geolocation=()")
    return response

def page(body, **ctx):
    session.setdefault("t", secrets.token_hex(16))
    body = body.replace("@T", '<input type=hidden name=_t value="{{t}}">')
    inner = render_template_string(body, t=session["t"], u=g.get("u"), **ctx)
    return render_template_string(BASE, body=inner, **ctx)

@app.route("/")
def index():
    return redirect(url_for("discover"))

@app.get("/healthz")
def healthcheck():
    q1("SELECT 1")
    return jsonify(status="ok")

@app.get("/service-worker.js")
def service_worker():
    response = make_response(send_from_directory(app.static_folder, "service-worker.js"))
    response.headers["Service-Worker-Allowed"] = "/"
    response.headers["Cache-Control"] = "no-cache"
    return response

@app.route("/signup", methods=["GET", "POST"])
def signup():
    err, year = None, datetime.date.today().year
    if request.method == "POST":
        f = request.form
        name, school = f.get("name", "").strip()[:40], f.get("school", "").strip()[:120]
        email, pw = f.get("email", "").strip().lower(), f.get("pw", "")
        grad = int(f["grad"]) if f.get("grad", "").isdigit() else 0
        d = email.rsplit("@", 1)[-1]
        sch = q1("SELECT * FROM schools WHERE name=?", school)
        if not name or not f.get("adult"):
            err = "Add your name and confirm you're 18 or older."
        elif not year <= grad <= year + 6:
            err = "Pick your expected graduation year."
        elif "@" not in email:
            err = "Enter your school email."
        elif len(pw) < 8:
            err = "Password needs at least 8 characters."
        elif not DEV and BETA_ONLY and email not in BETA_EMAILS:
            err = "Campus Circle is in a limited beta. Your email isn't on the invite list."
        else:
            if not sch:  # school missing from the list: any .edu domain is a US college, so add it for review
                hit = school_for_domain(d)
                if hit:
                    err = f"That email belongs to {hit['name']}. Pick it from the list."
                elif d.endswith(".edu") and len(school) >= 4:
                    run("INSERT INTO schools(name,domains,reviewed) VALUES(?,?,0)", school, json.dumps([".".join(d.split(".")[-2:])]))
                    sch = q1("SELECT * FROM schools WHERE name=?", school)
                else:
                    err = "We couldn't find that school. Sign up with its .edu email to add it."
            err = err or email_error(email, sch)
        if not err:
            ex = q1("SELECT id, verified FROM users WHERE email=?", email)
            if ex and ex["verified"]:
                err = "That email already has an account. Log in instead."
            else:
                code = f"{secrets.randbelow(10**6):06d}"
                vals = (name, school, generate_password_hash(pw), code, time.time() + 600, grad)
                if ex:
                    uid = ex["id"]
                    run("UPDATE users SET name=?,school=?,pw=?,code=?,code_exp=?,grad=?,tries=0 WHERE id=?", *vals, uid)
                else:
                    uid = run("INSERT INTO users(name,school,pw,code,code_exp,grad,email) VALUES(?,?,?,?,?,?,?)", *vals, email)
                send_code(email, code)
                session.clear()
                session["pending"] = uid
                if DEV:
                    flash(f"Dev mode: your code is {code}")
                return redirect(url_for("verify"))
    names = [r["name"] for r in q("SELECT name FROM schools ORDER BY name")]
    return page(SIGNUP, err=err, schools=names, years=range(year, year + 7), bare=True)

@app.route("/reverify")
def reverify():
    u = q1("SELECT * FROM users WHERE id=? AND verified=1", session.get("uid"))
    if not u:
        return redirect(url_for("login"))
    code = f"{secrets.randbelow(10**6):06d}"
    run("UPDATE users SET code=?,code_exp=?,tries=0 WHERE id=?", code, time.time() + 600, u["id"])
    send_code(u["email"], code)
    session["pending"] = u["id"]
    flash("Quick check: confirm your student email to keep going.")
    if DEV:
        flash(f"Dev mode: your code is {code}")
    return redirect(url_for("verify"))

@app.route("/verify", methods=["GET", "POST"])
def verify():
    u = q1("SELECT * FROM users WHERE id=?", session.get("pending"))
    if not u:
        return redirect(url_for("signup"))
    err = None
    if request.method == "POST":
        if u["tries"] >= 5 or time.time() > (u["code_exp"] or 0):
            err = "That code expired. Sign up again to get a new one."
        elif secrets.compare_digest(request.form.get("code", "").strip().encode(), (u["code"] or "").encode()):
            run("UPDATE users SET verified=1, verified_at=?, code=NULL WHERE id=?", time.time(), u["id"])
            seed_school(u["school"])
            session.clear()
            session["uid"] = u["id"]
            return redirect(url_for("profile"))
        else:
            run("UPDATE users SET tries=tries+1 WHERE id=?", u["id"])
            err = "That code doesn't match. Check your email and try again."
    return page(VERIFY, err=err, email=u["email"], bare=True)

@app.route("/login", methods=["GET", "POST"])
def login():
    err = None
    if request.method == "POST":
        u = q1("SELECT * FROM users WHERE email=? AND verified=1", request.form.get("email", "").strip().lower())
        if u and check_password_hash(u["pw"], request.form.get("pw", "")):
            session.clear()
            session["uid"] = u["id"]
            return redirect(url_for("discover"))
        err = "Email or password is wrong."
    return page(LOGIN, err=err, bare=True)

@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))

# ---------- discover (swipe) ----------
@app.route("/discover")
@auth
def discover():
    mine = set(tags(g.u["interests"]))
    rows = q("""SELECT * FROM users WHERE school=? AND verified=1 AND suspended=0 AND id!=? AND (grad IS NULL OR grad>=?)
                AND id NOT IN (SELECT b FROM swipes WHERE a=?)""", g.u["school"], g.u["id"], datetime.date.today().year, g.u["id"])
    cards = []
    for r in rows:
        t = tags(r["interests"])
        cards.append(dict(r=r, tags=t, shared=[x for x in t if x in mine]))
    cards.sort(key=lambda c: (-len(c["shared"]), random.random()))  # most in common first
    return page(DISCOVER, cards=cards[:15], tab="discover")

@app.post("/swipe/<int:uid>")
@auth
def swipe(uid):
    data = request.get_json(silent=True)
    t = q1("SELECT * FROM users WHERE id=? AND school=? AND verified=1", uid, g.u["school"])
    if data is None or not t or uid == g.u["id"]:
        abort(400)
    liked = 1 if data.get("like") else 0
    run("INSERT OR REPLACE INTO swipes VALUES(?,?,?)", g.u["id"], uid, liked)
    mutual = liked and q1("SELECT 1 FROM swipes WHERE a=? AND b=? AND liked=1", uid, g.u["id"])
    return jsonify(match=bool(mutual), name=t["name"], id=uid)

# ---------- 18+ age check (Yoti Age Verification) ----------
def yoti_call(method, path, body=None):
    req = urllib.request.Request("https://age.yoti.com" + path, method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": "Bearer " + YOTI_KEY, "Yoti-Sdk-Id": YOTI_SDK, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)

def signed_in():
    return q1("SELECT * FROM users WHERE id=? AND verified=1 AND suspended=0", session.get("uid"))

@app.route("/agecheck")
def agecheck():
    u = signed_in()
    if not u:
        return redirect(url_for("login"))
    if u["age_ok"] or AGE_MODE == "off":
        return redirect(url_for("discover"))
    return page(AGE, mode=AGE_MODE, bare=True)

@app.post("/agecheck/start")
def agecheck_start():
    u = signed_in()
    if not u or AGE_MODE != "yoti":
        return redirect(url_for("login"))
    try:
        sess = yoti_call("POST", "/api/v1/sessions", {
            "type": "OVER", "ttl": 900, "reference_id": secrets.token_hex(8), "synchronous_checks": True,
            "age_estimation": {"allowed": True, "threshold": 21, "level": "PASSIVE"},  # 21 buffer, then ID as fallback
            "digital_id": {"allowed": True, "threshold": 18},
            "doc_scan": {"allowed": True, "threshold": 18, "authenticity": "AUTO", "level": "PASSIVE", "preset_issuing_country": "USA"},
            "credit_card": {"allowed": False}, "mobile": {"allowed": False},
            "callback": {"auto": True, "url": BASE_URL + "/agecheck/return"}, "cancel_url": BASE_URL + "/agecheck"})
        run("UPDATE users SET yoti_session=? WHERE id=?", sess["id"], u["id"])
        return redirect(f"https://age.yoti.com?sessionId={sess['id']}&sdkId={YOTI_SDK}")
    except Exception as e:
        print("[yoti] could not start:", e)
        flash("We couldn't start the age check. Try again in a minute.")
        return redirect(url_for("agecheck"))

@app.route("/agecheck/return")
def agecheck_return():
    u, sid = signed_in(), request.args.get("sessionId", "")
    if not u or AGE_MODE != "yoti" or not sid or sid != u["yoti_session"]:  # must be this user's own session
        return redirect(url_for("agecheck"))
    try:
        res = yoti_call("GET", f"/api/v1/sessions/{sid}/result")  # ask Yoti directly; never trust the redirect alone
    except Exception as e:
        print("[yoti] result failed:", e)
        flash("We couldn't confirm the result. Try again.")
        return redirect(url_for("agecheck"))
    if res.get("status") == "COMPLETE":
        run("UPDATE users SET age_ok=1 WHERE id=?", u["id"])
        return redirect(url_for("discover"))
    flash("We couldn't confirm you're 18 or older. You can try again with a photo ID.")
    return redirect(url_for("agecheck"))

@app.post("/agecheck/dev")
def agecheck_dev():
    u = signed_in()
    if u and DEV and AGE_MODE == "dev":
        run("UPDATE users SET age_ok=1 WHERE id=?", u["id"])
    return redirect(url_for("agecheck"))

# ---------- profile photos ----------
def photo_allowed(jpeg_bytes):
    """Hook for image moderation. Plug in a nudity/violence detection API here and return False to reject.
    Until you do, photos are only checked by the report button and admin review."""
    return True

@app.errorhandler(413)
def too_big(_):
    flash("That photo is too big. The limit is 8 MB.")
    return redirect(url_for("profile"))

@app.post("/me/photo")
@auth
def upload_photo():
    try:
        img = Image.open(request.files["photo"].stream)
        if img.format not in ("JPEG", "PNG", "WEBP"):
            raise ValueError("format")
        img = ImageOps.exif_transpose(img)
        if img.mode in ("RGBA", "LA", "P"):  # flatten transparency onto white
            img = img.convert("RGBA")
            flat = Image.new("RGB", img.size, "white")
            flat.paste(img, mask=img.split()[-1])
            img = flat
        img = ImageOps.fit(img.convert("RGB"), (720, 900))  # portrait crop; re-encoding also strips EXIF/GPS data
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=85, optimize=True)
        data = buf.getvalue()
        if not photo_allowed(data):
            flash("That photo can't be used. Pick a different one.")
        else:
            run("INSERT OR REPLACE INTO photos VALUES(?,?,?)", g.u["id"], data, secrets.token_hex(8))
            flash("Photo updated")
    except Exception:
        flash("That doesn't look like a photo. Try a JPG, PNG, or WebP.")
    return redirect(url_for("profile"))

@app.post("/me/photo/delete")
@auth
def delete_photo():
    run("DELETE FROM photos WHERE uid=?", g.u["id"])
    flash("Photo removed")
    return redirect(url_for("profile"))

@app.route("/photo/<int:uid>")
@auth
def photo(uid):  # photos are only visible to signed-in, verified students at the same school
    r = q1("SELECT p.data, p.etag FROM photos p JOIN users u ON u.id=p.uid WHERE p.uid=? AND u.school=? AND u.suspended=0",
           uid, g.u["school"])
    if not r:
        abort(404)
    resp = make_response(r["data"])
    resp.mimetype = "image/jpeg"
    resp.set_etag(r["etag"])
    resp.headers["Cache-Control"] = "private, no-cache"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp.make_conditional(request)

# ---------- trust and safety ----------
@app.post("/report/<int:uid>")
@auth
def report(uid):
    if q1("SELECT 1 FROM users WHERE id=? AND school=?", uid, g.u["school"]) and uid != g.u["id"]:
        run("INSERT OR REPLACE INTO reports VALUES(?,?,?,?)", g.u["id"], uid, "not a student or abuse", time.time())
        run("INSERT OR REPLACE INTO swipes VALUES(?,?,0)", g.u["id"], uid)  # hide them from the reporter
        if q1("SELECT COUNT(*) n FROM reports WHERE target=?", uid)["n"] >= 3:
            run("UPDATE users SET suspended=1 WHERE id=?", uid)  # 3 reports = suspended until an admin reviews
    if request.is_json:
        return jsonify(ok=True)
    flash("Thanks. We'll review this report.")
    return redirect(url_for("discover"))

def admin_check():
    if g.u["email"] not in ADMINS:
        abort(404)

@app.route("/admin")
@auth
def admin():
    admin_check()
    sus = q("SELECT id,name,email,school FROM users WHERE suspended=1")
    new = q("""SELECT s.name, s.domains, (SELECT email FROM users u WHERE u.school=s.name LIMIT 1) first
               FROM schools s WHERE reviewed=0""")
    return page(ADMIN, sus=sus, new=new, tab="me")

@app.post("/admin/do")
@auth
def admin_do():
    admin_check()
    act, i = request.form.get("act"), request.form.get("id", "")
    if act == "reinstate":
        run("UPDATE users SET suspended=0 WHERE id=?", i)
        run("DELETE FROM reports WHERE target=?", i)
    elif act == "remove":
        run("DELETE FROM users WHERE id=?", i)
        run("DELETE FROM photos WHERE uid=?", i)
    elif act == "approve":
        run("UPDATE schools SET reviewed=1 WHERE name=?", i)
    return redirect(url_for("admin"))

# ---------- communities ----------
def comm_or_404(cid):
    c = q1("SELECT * FROM communities WHERE id=? AND school=?", cid, g.u["school"])
    if not c:
        abort(404)
    return c

@app.route("/communities")
@auth
def communities():
    allc = q("""SELECT c.*, (SELECT COUNT(*) FROM members m WHERE m.cid=c.id) n,
                EXISTS(SELECT 1 FROM members m WHERE m.cid=c.id AND m.uid=?) joined
                FROM communities c WHERE c.school=? ORDER BY joined DESC, n DESC""", g.u["id"], g.u["school"])
    feed = q("""SELECT p.*, u.name AS author, c.name AS cname, c.emoji FROM posts p
                JOIN users u ON u.id=p.uid JOIN communities c ON c.id=p.cid
                WHERE p.cid IN (SELECT cid FROM members WHERE uid=?) ORDER BY p.ts DESC LIMIT 40""", g.u["id"])
    return page(COMMS, allc=allc, feed=feed, tab="communities")

@app.post("/communities/new")
@auth
def new_comm():
    f = request.form
    name = f.get("name", "").strip()[:40]
    if not name:
        return redirect(url_for("communities"))
    cid = run("INSERT INTO communities(school,name,about,emoji,owner) VALUES(?,?,?,?,?)", g.u["school"], name,
              f.get("about", "").strip()[:200], (f.get("emoji") or "✨").strip()[:4], g.u["id"])
    run("INSERT INTO members VALUES(?,?)", cid, g.u["id"])
    return redirect(url_for("community", cid=cid))

@app.route("/c/<int:cid>")
@auth
def community(cid):
    c = comm_or_404(cid)
    joined = bool(q1("SELECT 1 FROM members WHERE cid=? AND uid=?", cid, g.u["id"]))
    posts = q("SELECT p.*, u.name AS author FROM posts p JOIN users u ON u.id=p.uid WHERE p.cid=? ORDER BY p.ts DESC LIMIT 50", cid)
    n = q1("SELECT COUNT(*) n FROM members WHERE cid=?", cid)["n"]
    return page(COMM, c=c, joined=joined, posts=posts, n=n, events=upcoming(g.u["school"], g.u["id"], cid), back=f"/c/{cid}", tab="communities")

@app.post("/c/<int:cid>/join")
@auth
def join(cid):
    comm_or_404(cid)
    if q1("SELECT 1 FROM members WHERE cid=? AND uid=?", cid, g.u["id"]):
        run("DELETE FROM members WHERE cid=? AND uid=?", cid, g.u["id"])
    else:
        run("INSERT INTO members VALUES(?,?)", cid, g.u["id"])
    return redirect(url_for("community", cid=cid))

@app.post("/c/<int:cid>/post")
@auth
def post(cid):
    comm_or_404(cid)
    body = request.form.get("body", "").strip()[:500]
    if body and q1("SELECT 1 FROM members WHERE cid=? AND uid=?", cid, g.u["id"]):
        run("INSERT INTO posts(cid,uid,body,ts) VALUES(?,?,?,?)", cid, g.u["id"], body, time.time())
    return redirect(url_for("community", cid=cid))

# ---------- events ----------
def upcoming(school, uid, cid=None):
    sql = """SELECT e.*, c.name cname, c.emoji, u.name host,
             (SELECT COUNT(*) FROM rsvps r WHERE r.eid=e.id) going,
             EXISTS(SELECT 1 FROM rsvps r WHERE r.eid=e.id AND r.uid=?) mine
             FROM events e JOIN communities c ON c.id=e.cid JOIN users u ON u.id=e.uid
             WHERE c.school=? AND e.ts>=? AND u.suspended=0"""
    args = [uid, school, time.time() - 3 * 3600]
    if cid:
        sql += " AND e.cid=?"
        args.append(cid)
    return q(sql + " ORDER BY e.ts LIMIT 50", *args)

def back_to(default="/events"):
    b = request.form.get("back", default)
    return redirect(b if b.startswith("/") and not b.startswith(("//", "/\\")) else default)

@app.route("/events")
@auth
def events():
    mine_c = q("SELECT c.* FROM communities c JOIN members m ON m.cid=c.id WHERE m.uid=? AND c.school=?", g.u["id"], g.u["school"])
    return page(EVENTS, events=upcoming(g.u["school"], g.u["id"]), mine_c=mine_c, back="/events", tab="events")

@app.post("/events/new")
@auth
def new_event():
    f = request.form
    c = comm_or_404(int(f["cid"]) if f.get("cid", "").isdigit() else 0)
    title, place = f.get("title", "").strip()[:80], f.get("place", "").strip()[:100]
    try:
        ts = datetime.datetime.fromisoformat(f.get("when", "")).timestamp()
    except ValueError:
        ts = 0
    cap = int(f["cap"]) if f.get("cap", "").isdigit() else 0
    if not q1("SELECT 1 FROM members WHERE cid=? AND uid=?", c["id"], g.u["id"]):
        flash("Join that community before hosting an event for it.")
    elif title and place and ts > time.time():
        eid = run("INSERT INTO events(cid,uid,title,place,ts,cap) VALUES(?,?,?,?,?,?)", c["id"], g.u["id"], title, place, ts, min(cap, 500))
        run("INSERT INTO rsvps VALUES(?,?)", eid, g.u["id"])
        flash("Event posted. Pick a public spot, and bring a friend if you're new.")
    else:
        flash("Add a title, a place, and a future date and time.")
    return redirect(url_for("events"))

def event_or_404(eid):
    e = q1("SELECT e.* FROM events e JOIN communities c ON c.id=e.cid WHERE e.id=? AND c.school=?", eid, g.u["school"])
    if not e:
        abort(404)
    return e

@app.post("/event/<int:eid>/rsvp")
@auth
def rsvp(eid):
    e = event_or_404(eid)
    if q1("SELECT 1 FROM rsvps WHERE eid=? AND uid=?", eid, g.u["id"]):
        run("DELETE FROM rsvps WHERE eid=? AND uid=?", eid, g.u["id"])
    elif e["cap"] and q1("SELECT COUNT(*) n FROM rsvps WHERE eid=?", eid)["n"] >= e["cap"]:
        flash("That event is full.")
    else:
        run("INSERT INTO rsvps VALUES(?,?)", eid, g.u["id"])
    return back_to()

@app.post("/event/<int:eid>/cancel")
@auth
def cancel_event(eid):
    if event_or_404(eid)["uid"] == g.u["id"]:
        run("DELETE FROM rsvps WHERE eid=?", eid)
        run("DELETE FROM events WHERE id=?", eid)
        flash("Event canceled.")
    return back_to()

# ---------- chats (mutual connections only) ----------
MATCH = "SELECT 1 FROM swipes x JOIN swipes y ON x.a=y.b AND x.b=y.a WHERE x.a=? AND x.b=? AND x.liked=1 AND y.liked=1"

@app.route("/chats")
@auth
def chats():
    me = g.u["id"]
    rows = q("""SELECT u.id, u.name, (SELECT body FROM msgs WHERE (a=u.id AND b=?1) OR (a=?1 AND b=u.id)
                ORDER BY ts DESC LIMIT 1) last FROM users u WHERE u.id IN
                (SELECT x.b FROM swipes x JOIN swipes y ON x.a=y.b AND x.b=y.a
                 WHERE x.a=?1 AND x.liked=1 AND y.liked=1)""", me)
    return page(CHATS, rows=rows, tab="chats")

@app.route("/chat/<int:uid>", methods=["GET", "POST"])
@auth
def chat(uid):
    other = q1("SELECT * FROM users WHERE id=?", uid)
    if not other or not q1(MATCH, g.u["id"], uid):
        abort(404)
    if request.method == "POST":
        b = request.form.get("body", "").strip()[:1000]
        if b:
            run("INSERT INTO msgs(a,b,body,ts) VALUES(?,?,?,?)", g.u["id"], uid, b, time.time())
        return redirect(url_for("chat", uid=uid))
    ms = q("SELECT * FROM msgs WHERE (a=? AND b=?) OR (a=? AND b=?) ORDER BY ts", g.u["id"], uid, uid, g.u["id"])
    return page(CHAT, other=other, ms=ms, tab="chats")

# ---------- profile ----------
@app.route("/me", methods=["GET", "POST"])
@auth
def profile():
    if request.method == "POST":
        f = request.form
        run("UPDATE users SET year=?,major=?,bio=?,interests=? WHERE id=?", f.get("year", "")[:20],
            f.get("major", "")[:60], f.get("bio", "")[:300], f.get("interests", "")[:200], g.u["id"])
        flash("Saved")
        return redirect(url_for("profile"))
    return page(ME, has_photo=bool(q1("SELECT 1 FROM photos WHERE uid=?", g.u["id"])), tab="me")

# ---------- UI ----------
BASE = """<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1,viewport-fit=cover"><meta name=theme-color content="#2563eb">
<meta name=apple-mobile-web-app-capable content="yes"><meta name=apple-mobile-web-app-title content="Campus Circle">
<link rel=manifest href="{{url_for('static',filename='manifest.webmanifest')}}">
<link rel=apple-touch-icon href="{{url_for('static',filename='icon-192.png')}}">
<title>Campus Circle</title><style>
:root{--bg:#fff;--fg:#172033;--mut:#64748b;--card:#f1f5f9;--line:#dbe3ee;--accent:#2563eb;--grad:linear-gradient(135deg,#1d4ed8,#2563eb 55%,#60a5fa)}
@media(prefers-color-scheme:dark){:root{--bg:#0b1220;--fg:#e5eaf2;--mut:#94a3b8;--card:#172033;--line:#293548;--accent:#60a5fa}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.4 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
a{color:inherit}.mut{color:var(--mut)}.err{color:var(--accent);font-weight:600}.logo{background:var(--grad);-webkit-background-clip:text;background-clip:text;color:transparent}
.app{max-width:480px;margin:auto;min-height:100vh;padding:68px 16px 92px}
.top,.tabs{position:fixed;left:50%;transform:translateX(-50%);width:100%;max-width:480px;background:var(--bg);z-index:5}
.top{top:0;height:56px;display:flex;align-items:center;justify-content:center;border-bottom:1px solid var(--line);font-weight:800;font-size:22px;letter-spacing:-.5px}
.tabs{bottom:0;display:flex;border-top:1px solid var(--line);padding-bottom:env(safe-area-inset-bottom)}
.tabs a{flex:1;text-align:center;padding:9px 0 7px;color:var(--mut);text-decoration:none;font-size:11px}
.tabs b{display:block;font-size:22px;filter:grayscale(1);opacity:.65}.tabs .on{color:var(--fg);font-weight:600}.tabs .on b{filter:none;opacity:1}
input,select,textarea{width:100%;padding:12px 14px;margin:6px 0;border:1px solid var(--line);border-radius:12px;background:var(--card);color:var(--fg);font:inherit}
.btn{display:block;width:100%;padding:13px;border:0;border-radius:99px;background:var(--grad);color:#fff;font:700 16px inherit;text-align:center;text-decoration:none;cursor:pointer;margin:6px 0}
.btn.ghost{background:var(--card);color:var(--fg)}summary.btn{list-style:none}
.flash{background:var(--card);padding:10px 14px;border-radius:12px;margin-bottom:12px}
.stack{position:relative;height:min(66vh,560px);margin-top:6px}
.card{position:absolute;inset:0;border-radius:24px;overflow:hidden;color:#fff;touch-action:none;cursor:grab;display:flex;flex-direction:column;justify-content:flex-end;box-shadow:0 10px 30px #0004;user-select:none}
.initial{position:absolute;top:22%;width:100%;text-align:center;font-size:150px;font-weight:800;opacity:.3}
.info{position:relative;padding:70px 20px 20px;background:linear-gradient(transparent,#000b)}.info h2{margin:0;font-size:28px}.info p{margin:6px 0 10px}
.chip{display:inline-block;padding:3px 11px;margin:2px 4px 2px 0;border-radius:99px;background:#ffffff33;font-size:13px}.chip.s{background:var(--grad)}
.stamp{position:absolute;top:30px;padding:2px 12px;border:4px solid;border-radius:8px;font-weight:800;font-size:26px;opacity:0}
.stamp.like{left:20px;color:#60a5fa;transform:rotate(-14deg)}.stamp.nope{right:20px;color:#cbd5e1;transform:rotate(14deg)}
.btns{display:flex;justify-content:center;gap:30px;margin-top:22px}.btns button{width:66px;height:66px;border-radius:50%;border:0;background:var(--card);font-size:28px;box-shadow:0 4px 14px #0003;cursor:pointer}
#yes{color:var(--accent)}#no{color:var(--mut)}
.overlay{position:fixed;inset:0;background:#000e;color:#fff;z-index:20;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:12px;padding:30px;text-align:center}
.overlay[hidden]{display:none}.overlay .btn{max-width:280px}
.stories{display:flex;gap:14px;overflow-x:auto;padding:4px 0 14px}.story{flex:none;width:68px;text-align:center;font-size:12px;text-decoration:none}
.ring{width:64px;height:64px;border-radius:50%;padding:3px;background:var(--grad);margin:0 auto 4px}.ring.off{background:var(--line)}
.ring i{display:flex;align-items:center;justify-content:center;width:100%;height:100%;border-radius:50%;background:var(--bg);font-style:normal;font-size:28px}
.post{border-top:1px solid var(--line);padding:12px 0}.ph{display:flex;align-items:center;gap:10px}.ph p,.post p{margin:8px 0 0}
.av{flex:none;width:38px;height:38px;border-radius:50%;display:flex;align-items:center;justify-content:center;color:#fff;font-weight:700}
.row{display:flex;align-items:center;gap:12px;padding:10px 0;text-decoration:none}
.msgs{display:flex;flex-direction:column;gap:6px;margin-bottom:12px}.m{max-width:78%;padding:9px 14px;border-radius:18px;background:var(--card);word-wrap:break-word}
.m.me{align-self:flex-end;background:var(--grad);color:#fff}
.av{position:relative;overflow:hidden}.av img,.card .photo{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}.card .photo{pointer-events:none}
.lnk{background:none;border:0;color:var(--mut);font:inherit;cursor:pointer;padding:0}.info .flag{position:absolute;top:30px;right:16px;width:34px;height:34px;border-radius:50%;border:0;background:#0006;color:#fff;cursor:pointer}
.composer{position:sticky;bottom:70px;display:flex;gap:8px;background:var(--bg);padding:8px 0}.composer input{margin:0}.composer .btn{width:auto;padding:0 20px;margin:0}
</style></head><body>
<header class=top><span class=logo>campus circle</span></header>
<main class=app>{% for m in get_flashed_messages() %}<div class=flash>{{m}}</div>{% endfor %}{{ body|safe }}</main>
<details class="app-install" style="max-width:480px;margin:0 auto 78px;padding:0 16px">
<summary class=mut>Install Campus Circle</summary>
<p class=mut style="font-size:13px">On iPhone or iPad, open this page in Safari, tap Share, then choose <b>Add to Home Screen</b>. On other devices, use your browser's install option.</p>
<button id=install-app class=btn hidden>Install app</button></details>
{% if not bare %}<nav class=tabs>
<a href="/discover" class="{{'on' if tab=='discover'}}"><b>🔥</b>Discover</a>
<a href="/communities" class="{{'on' if tab=='communities'}}"><b>👥</b>Communities</a>
<a href="/events" class="{{'on' if tab=='events'}}"><b>📅</b>Events</a>
<a href="/chats" class="{{'on' if tab=='chats'}}"><b>💬</b>Chats</a>
<a href="/me" class="{{'on' if tab=='me'}}"><b>👤</b>Profile</a></nav>{% endif %}
<script>
if ('serviceWorker' in navigator) navigator.serviceWorker.register('/service-worker.js').catch(e => console.error('Service worker registration failed:', e));
let installPrompt;
addEventListener('beforeinstallprompt', e => {e.preventDefault();installPrompt=e;document.getElementById('install-app').hidden=false});
document.getElementById('install-app').addEventListener('click', async () => {
  if (!installPrompt) return;
  await installPrompt.prompt();
  installPrompt=null;
  document.getElementById('install-app').hidden=true;
});
if (matchMedia('(display-mode: standalone)').matches || navigator.standalone) document.querySelector('.app-install').hidden=true;
</script></body></html>"""

SIGNUP = """<h1 class=logo style="font-size:38px;margin:10px 0 4px">Find your people.</h1>
<p class=mut>Verified students only, from your own campus.</p>{% if err %}<p class=err>{{err}}</p>{% endif %}
<form method=post>@T<input name=name placeholder="First name" required>
<input name=school list=schools placeholder="Search your college or university" autocomplete=off required>
<datalist id=schools>{% for s in schools %}<option value="{{s}}">{% endfor %}</datalist>
<input name=email type=email placeholder="School email" required>
<select name=grad required><option value="">Expected graduation year</option>{% for y in years %}<option>{{y}}</option>{% endfor %}</select>
<p class=mut style="font-size:13px;margin:2px 0 8px">Not on the list? Type your school's name and use your .edu email. We'll add it.</p>
<input name=pw type=password placeholder="Password (8+ characters)" minlength=8 required>
<label class=mut style="display:flex;gap:8px;align-items:center"><input type=checkbox name=adult value=1 required style="width:auto;margin:0"> I'm 18 or older</label>
<button class=btn>Send verification code</button></form>
<p class=mut style="text-align:center">Already verified? <a href="/login">Log in</a></p>"""

VERIFY = """<h1 style="margin:10px 0 4px">Check your email</h1><p class=mut>We sent a 6-digit code to {{email}}.</p>
{% if err %}<p class=err>{{err}}</p>{% endif %}
<form method=post>@T<input name=code inputmode=numeric autocomplete=one-time-code maxlength=6 placeholder="000000" style="font-size:28px;text-align:center;letter-spacing:8px" required>
<button class=btn>Verify and join</button></form>"""

LOGIN = """<h1 class=logo style="font-size:38px;margin:10px 0 4px">Welcome back</h1>
{% if err %}<p class=err>{{err}}</p>{% endif %}
<form method=post>@T<input name=email type=email placeholder="School email" required>
<input name=pw type=password placeholder="Password" required><button class=btn>Log in</button></form>
<p class=mut style="text-align:center">New here? <a href="/signup">Create an account</a></p>"""

DISCOVER = """{% if cards %}<div class=stack id=stack>{% for c in cards|reverse %}
<div class=card data-id="{{c.r.id}}" style="background:linear-gradient(160deg,hsl({{hue(c.r.id)}} 75% 55%),hsl({{hue(c.r.id)+15}} 70% 35%))">
 n<div class=initial>{{c.r.name[0]|upper}}</div><img class=photo src="/photo/{{c.r.id}}" alt="" draggable=false onerror="this.remove()"><span class="stamp like">CONNECT</span><span class="stamp nope">PASS</span>
<div class=info><button class=flag title="Report this profile" aria-label=Report onpointerdown="event.stopPropagation()" onclick="reportCard(this.closest('.card'))">⚑</button><h2>{{c.r.name}}{% if c.r.year %}<span style="font-weight:400;font-size:20px"> {{c.r.year}}</span>{% endif %}</h2>
<div>{{c.r.major}}</div><p>{{c.r.bio}}</p>{% for t in c.tags %}<span class="chip {{'s' if t in c.shared}}">{{t}}</span>{% endfor %}</div></div>{% endfor %}</div>
<div class=btns id=btns><button id=no aria-label=Pass>✕</button><button id=yes aria-label=Connect>♥</button></div>{% endif %}
<div id=empty {{'hidden' if cards}} style="text-align:center;padding-top:80px"><h2>You're all caught up</h2>
<p class=mut>No new people right now. Join a community to meet more of your campus.</p><a class=btn href="/communities">Browse communities</a></div>
<div id=match class=overlay hidden><h1 class=logo style="font-size:44px;margin:0">It's a match!</h1>
<p>You and <b id=mname></b> both want to connect.</p><a id=mlink class=btn>Say hi</a>
<button class="btn ghost" onclick="this.parentNode.hidden=true">Keep swiping</button></div>
<script>const stack=document.getElementById('stack');if(stack){
const top=()=>stack.lastElementChild;
async function send(c,like){const r=await fetch('/swipe/'+c.dataset.id,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({like})});
const d=await r.json();if(d.match){mname.textContent=d.name;mlink.href='/chat/'+d.id;match.hidden=false}}
function drop(c){c.remove();if(!stack.children.length){empty.hidden=false;btns.hidden=true}}
async function reportCard(c){if(!confirm('Report this profile as not a student or abusive?'))return;await fetch('/report/'+c.dataset.id,{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});drop(c)}
function fly(c,like){c.style.transition='transform .3s';c.style.transform=`translate(${like?600:-600}px,40px) rotate(${like?30:-30}deg)`;send(c,like);
setTimeout(()=>drop(c),300)}
let sx=0,dx=0,drag=null;
stack.onpointerdown=e=>{drag=top();if(!drag)return;sx=e.clientX;dx=0;drag.style.transition='none';drag.setPointerCapture(e.pointerId)};
stack.onpointermove=e=>{if(!drag)return;dx=e.clientX-sx;drag.style.transform=`translateX(${dx}px) rotate(${dx/18}deg)`;
drag.querySelector('.like').style.opacity=Math.max(0,dx/100);drag.querySelector('.nope').style.opacity=Math.max(0,-dx/100)};
stack.onpointerup=stack.onpointercancel=()=>{if(!drag)return;const c=drag;drag=null;if(Math.abs(dx)>110)fly(c,dx>0);
else{c.style.transition='transform .25s';c.style.transform='';c.querySelectorAll('.stamp').forEach(s=>s.style.opacity=0)}};
yes.onclick=()=>top()&&fly(top(),true);no.onclick=()=>top()&&fly(top(),false);
addEventListener('keydown',e=>{if(e.key=='ArrowRight')yes.click();if(e.key=='ArrowLeft')no.click()})}</script>"""

POSTS = """{% for p in posts %}<article class=post><div class=ph>{{avatar(p.uid, p.author)}}
<div><b>{{p.author}}</b><div class=mut style="font-size:12px">{% if p.cname %}<a href="/c/{{p.cid}}" class=mut>{{p.emoji}} {{p.cname}}</a> · {% endif %}{{ago(p.ts)}}</div></div>{% if p.uid != u.id %}<form method=post action="/report/{{p.uid}}" style="margin-left:auto" onsubmit="return confirm('Report this person as not a student or abusive?')">@T<button class=lnk title=Report>⚑</button></form>{% endif %}</div><p>{{p.body}}</p></article>{% endfor %}"""

EVENT_ROW = """{% for e in events %}<article class=post><div class=ph><div class=av style="background:var(--grad);font-size:20px">{{e.emoji}}</div>
<div style="flex:1"><b>{{e.title}}</b><div style="font-size:14px">{{when(e.ts)}} · {{e.place}}</div>
<div class=mut style="font-size:12px"><a class=mut href="/c/{{e.cid}}">{{e.cname}}</a> · hosted by {{e.host}} · {{e.going}} going{% if e.cap %} of {{e.cap}}{% endif %}</div></div></div>
<form method=post action="/event/{{e.id}}/rsvp">@T<input type=hidden name=back value="{{back}}"><button class="btn {{'ghost' if e.mine}}" style="margin-top:10px">{{"You're going ✓" if e.mine else "I'm going"}}</button></form>
{% if e.uid == u.id %}<form method=post action="/event/{{e.id}}/cancel" onsubmit="return confirm('Cancel this event?')">@T<input type=hidden name=back value="{{back}}"><button class=lnk>Cancel event</button></form>{% endif %}</article>{% endfor %}"""

EVENTS = """<h2 style="margin:4px 0 10px">Happening on campus</h2>
<details style="margin-bottom:8px"><summary class=btn>Host an event</summary>
{% if mine_c %}<form method=post action="/events/new">@T<select name=cid>{% for c in mine_c %}<option value="{{c.id}}">{{c.emoji}} {{c.name}}</option>{% endfor %}</select>
<input name=title placeholder="What's the plan? (Board game night)" maxlength=80 required>
<input name=place placeholder="Where? Pick a public spot on campus" maxlength=100 required>
<input name=when type=datetime-local required><input name=cap type=number min=2 max=500 placeholder="Max people (optional)">
<button class=btn>Post event</button></form>{% else %}<p class=mut>Join a community first, then host an event for it. <a href="/communities">Browse communities</a></p>{% endif %}</details>
""" + EVENT_ROW + """{% if not events %}<p class=mut style="text-align:center;padding:30px 0">No events yet. Host the first one, or join a community to see what's planned.</p>{% endif %}"""

AGE = """<h1 style="margin:10px 0 4px">One last check</h1>
<p class=mut>Every member has to be 18 or older. Yoti runs a quick selfie age check, or you can use a photo ID. It takes about a minute and you only do it once. Yoti runs the check and sends us just the result.</p>
{% if mode == 'yoti' %}<form method=post action="/agecheck/start">@T<button class=btn>Verify my age</button></form>
{% else %}<form method=post action="/agecheck/dev">@T<button class=btn>Dev mode: simulate a pass</button></form>{% endif %}"""

COMMS = """<div class=stories><a class=story href="#new"><div class="ring off"><i>＋</i></div>New</a>
{% for c in allc %}<a class=story href="/c/{{c.id}}"><div class="ring {{'' if c.joined else 'off'}}"><i>{{c.emoji}}</i></div>{{c.name[:10]}}</a>{% endfor %}</div>
{% set posts=feed %}""" + POSTS + """{% if not feed %}<p class=mut style="text-align:center;padding:30px 0">Your feed is empty. Tap a community above and join it to see posts here.</p>{% endif %}
<details id=new style="margin-top:16px"><summary class=btn>Start a community</summary><form method=post action="/communities/new">@T
<input name=emoji placeholder="Emoji (🎨)" maxlength=4><input name=name placeholder="Community name" maxlength=40 required>
<textarea name=about placeholder="What's it about?" maxlength=200></textarea><button class=btn>Create community</button></form></details>"""

COMM = """<div style="text-align:center"><div class=ring style="width:88px;height:88px;margin:8px auto"><i style="font-size:42px">{{c.emoji}}</i></div>
<h2 style="margin:4px 0">{{c.name}}</h2><p class=mut>{{c.about}}<br>{{n}} member{{'' if n==1 else 's'}}</p>
<form method=post action="/c/{{c.id}}/join">@T<button class="btn {{'ghost' if joined}}">{{'Leave community' if joined else 'Join community'}}</button></form></div>
{% if joined %}<form method=post action="/c/{{c.id}}/post" style="margin:14px 0">@T<textarea name=body placeholder="Share something with the group" maxlength=500 required></textarea>
<button class=btn>Post</button></form>{% endif %}""" + EVENT_ROW + POSTS + """{% if not posts %}<p class=mut style="text-align:center">No posts yet. Be the first.</p>{% endif %}"""

CHATS = """<h2 style="margin:4px 0">Connections</h2>{% for r in rows %}<a class=row href="/chat/{{r.id}}">
{{avatar(r.id, r.name, 46)}}<div><b>{{r.name}}</b><div class=mut>{{r.last or 'Say hi'}}</div></div></a>
{% else %}<p class=mut>No connections yet. When you and another student both tap connect in Discover, they show up here.</p>{% endfor %}"""

CHAT = """<a href="/chats" class=mut style="text-decoration:none">‹ Chats</a><form method=post action="/report/{{other.id}}" style="float:right" onsubmit="return confirm('Report this person as not a student or abusive?')">@T<button class=lnk>Report</button></form><h2 style="margin:6px 0 14px">{{other.name}}</h2>
<div class=msgs>{% for m in ms %}<div class="m {{'me' if m.a==u.id}}">{{m.body}}</div>{% endfor %}</div>
<form method=post class=composer>@T<input name=body placeholder="Message" autocomplete=off required><button class=btn>Send</button></form>"""

ME = """<div style="text-align:center"><div style="width:96px;margin:auto">{{avatar(u.id, u.name, 96)}}</div>
<h2 style="margin:8px 0 0">{{u.name}}</h2><p class=mut style="margin:2px 0 14px">{{u.school}} ✓ verified student</p></div>
<form method=post action="/me/photo" enctype=multipart/form-data style="text-align:center">@T
<label class="btn ghost" style="display:inline-block;width:auto;padding:8px 18px;margin:0 0 12px">{{'Change' if has_photo else 'Add'}} photo<input type=file name=photo accept="image/*" hidden onchange="this.form.submit()"></label></form>
{% if has_photo %}<form method=post action="/me/photo/delete" style="text-align:center;margin-bottom:12px">@T<button class=lnk>Remove photo</button></form>{% endif %}
<form method=post>@T<input name=year placeholder="Year (Sophomore)" value="{{u.year}}"><input name=major placeholder="Major" value="{{u.major}}">
<textarea name=bio placeholder="A line about you" maxlength=300>{{u.bio}}</textarea>
<input name=interests placeholder="Interests, separated by commas (hiking, anime, chess)" value="{{u.interests}}"><button class=btn>Save profile</button></form>
{% if u.email in admins %}<a class="btn ghost" href="/admin">Admin</a>{% endif %}
<form method=post action="/logout" style="margin-top:10px">@T<button class="btn ghost">Log out</button></form>"""

ADMIN = """<h2 style="margin:4px 0">Suspended ({{sus|length}})</h2>{% for r in sus %}<div class=row><div style="flex:1"><b>{{r.name}}</b><div class=mut>{{r.email}}</div></div>
<form method=post action="/admin/do">@T<input type=hidden name=id value="{{r.id}}"><button class=lnk name=act value=reinstate>Reinstate</button> <button class=lnk name=act value=remove>Remove</button></form></div>
{% else %}<p class=mut>Nobody is suspended.</p>{% endfor %}
<h2 style="margin:18px 0 4px">Schools added by students</h2>{% for r in new %}<div class=row><div style="flex:1"><b>{{r.name}}</b><div class=mut>{{r.domains}} · {{r.first}}</div></div>
<form method=post action="/admin/do">@T<input type=hidden name=id value="{{r.name}}"><button class=lnk name=act value=approve>Approve</button></form></div>
{% else %}<p class=mut>Nothing to review.</p>{% endfor %}"""

init()
if __name__ == "__main__":
    app.run(debug=DEV, port=int(os.environ.get("PORT", 5000)))
