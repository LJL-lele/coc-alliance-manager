#!/usr/bin/env python3
"""Clash of Clans alliance manager: accounts, clans, roles, league sign-ups, village data.
Stdlib only, sqlite storage."""
import base64, hashlib, hmac, json, os, re, secrets, sqlite3, time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

BASE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(BASE, "league.db")
PW_FILE = os.path.join(BASE, "admin_password.txt")
CLAN = "我的部落"  # 首次启动创建的默认部落名，可改
STATUSES = ["已报名", "待确认", "替补", "请假"]
ROLES = ["首领", "副首领", "长老", "成员"]
ROLE_KEYS = ["alliance_leader", "clan_leader", "co_leader", "elder", "member"]
ROLE_CN = {"alliance_leader": "联盟盟主", "clan_leader": "首领", "co_leader": "副首领",
           "elder": "长老", "member": "成员"}
SESSION_DAYS = 30
BASE_TAGS = ["战争", "部落战", "防三", "家乡", "娱乐装饰"]
BASE_SERVERS = ["国服", "国际服"]
BASE_IMG_DIR = os.path.join(BASE, "bases")
BASE_IMG_MAX = 2 * 1024 * 1024

SEED = []  # 示例联赛名单（开源版已清空真实成员数据）

def db():
    c = sqlite3.connect(DB)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON")
    return c

def hash_pw(password, salt=None):
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 120000)
    return salt, dk.hex()

def check_pw(password, salt, expected):
    _, dk = hash_pw(password, salt)
    return hmac.compare_digest(dk, expected)

def admin_pw():
    try:
        return open(PW_FILE).read().strip()
    except OSError:
        return ""

def _cols(c, table):
    return [r[1] for r in c.execute(f"PRAGMA table_info({table})")]

def init():
    c = db()
    c.executescript("""
    CREATE TABLE IF NOT EXISTS clans(
      id INTEGER PRIMARY KEY, name TEXT UNIQUE, tag TEXT DEFAULT '', created INTEGER);
    CREATE TABLE IF NOT EXISTS users(
      id INTEGER PRIMARY KEY, username TEXT UNIQUE, pw_salt TEXT, pw_hash TEXT,
      display_name TEXT DEFAULT '', player_tag TEXT DEFAULT '',
      clan_id INTEGER REFERENCES clans(id), role TEXT DEFAULT 'member', created INTEGER);
    CREATE TABLE IF NOT EXISTS sessions(
      token TEXT PRIMARY KEY, user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
      expires INTEGER);
    CREATE TABLE IF NOT EXISTS seasons(
      id INTEGER PRIMARY KEY, year INTEGER, month INTEGER, clan_id INTEGER,
      UNIQUE(year,month,clan_id));
    CREATE TABLE IF NOT EXISTS snapshots(
      id INTEGER PRIMARY KEY, tag TEXT, ts INTEGER, data TEXT, created INTEGER, user_id INTEGER);
    CREATE TABLE IF NOT EXISTS members(
      id INTEGER PRIMARY KEY, season_id INTEGER REFERENCES seasons(id) ON DELETE CASCADE,
      name TEXT, level INTEGER, role TEXT, status TEXT DEFAULT '已报名',
      signup_text TEXT DEFAULT '', note TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS bases(
      id INTEGER PRIMARY KEY, title TEXT, th INTEGER, tags TEXT DEFAULT '[]',
      server TEXT DEFAULT '国服', link TEXT DEFAULT '', image TEXT DEFAULT '',
      image_is_url INTEGER DEFAULT 0, submitter_id INTEGER, submitter_name TEXT DEFAULT '',
      copies INTEGER DEFAULT 0, is_example INTEGER DEFAULT 0, created INTEGER);
    CREATE TABLE IF NOT EXISTS base_likes(
      base_id INTEGER REFERENCES bases(id) ON DELETE CASCADE, user_id INTEGER,
      PRIMARY KEY(base_id, user_id));
    CREATE TABLE IF NOT EXISTS settings(
      key TEXT PRIMARY KEY, value TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS user_clans(
      user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
      clan_id INTEGER REFERENCES clans(id) ON DELETE CASCADE,
      role TEXT DEFAULT 'member',
      PRIMARY KEY(user_id, clan_id));
    """)
    # registration closed by default; alliance leader can open it in 联盟管理
    c.execute("INSERT OR IGNORE INTO settings(key,value) VALUES('registration_open','0')")
    os.makedirs(BASE_IMG_DIR, exist_ok=True)
    if c.execute("SELECT COUNT(*) FROM bases").fetchone()[0] == 0:
        now = int(time.time())
        c.executemany(
            "INSERT INTO bases(title,th,tags,server,link,image,submitter_id,submitter_name,"
            "copies,is_example,created) VALUES(?,?,?,?,?,'',NULL,'系统示例',0,1,?)",
            [("【示例】17本战争阵 · 待成员提交真实阵型", 17, '["战争","部落战"]', "国服", "", now),
             ("【示例】18本防三阵 · 待成员提交真实阵型", 18, '["防三","部落战"]', "国服", "", now - 60),
             ("【示例】15本家乡阵 · 待成员提交真实阵型", 15, '["家乡"]', "国服", "", now - 120)])
    # migrate pre-existing tables
    if "clan_id" not in _cols(c, "seasons"):
        c.execute("ALTER TABLE seasons ADD COLUMN clan_id INTEGER")
    # old seasons table had UNIQUE(year,month); rebuild so each clan has its own months
    row = c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='seasons'").fetchone()
    if row and "UNIQUE(year,month)" in row[0].replace(" ", ""):
        c.execute("PRAGMA foreign_keys=OFF")
        c.executescript("""
        CREATE TABLE seasons_new(id INTEGER PRIMARY KEY, year INTEGER, month INTEGER,
          clan_id INTEGER, UNIQUE(year,month,clan_id));
        INSERT INTO seasons_new(id,year,month,clan_id) SELECT id,year,month,clan_id FROM seasons;
        DROP TABLE seasons;
        ALTER TABLE seasons_new RENAME TO seasons;
        """)
        c.execute("PRAGMA foreign_keys=ON")
    if "source_name" not in _cols(c, "bases"):
        c.execute("ALTER TABLE bases ADD COLUMN source_name TEXT DEFAULT ''")
    if "source_url" not in _cols(c, "bases"):
        c.execute("ALTER TABLE bases ADD COLUMN source_url TEXT DEFAULT ''")
    if "user_id" not in _cols(c, "snapshots"):
        c.execute("ALTER TABLE snapshots ADD COLUMN user_id INTEGER")
    # clan profile fields (部落资料卡)
    for col, typ in [("level", "INTEGER DEFAULT 0"), ("description", "TEXT DEFAULT ''"),
                     ("leader_name", "TEXT DEFAULT ''"), ("member_count", "INTEGER DEFAULT 0"),
                     ("member_max", "INTEGER DEFAULT 50"), ("war_league", "TEXT DEFAULT ''"),
                     ("builder_league", "TEXT DEFAULT ''"), ("league_min", "TEXT DEFAULT ''"),
                     ("location", "TEXT DEFAULT ''"), ("language", "TEXT DEFAULT ''"),
                     ("join_type", "TEXT DEFAULT ''"), ("th_required", "INTEGER DEFAULT 0"),
                     ("war_wins", "INTEGER DEFAULT 0"), ("war_streak", "INTEGER DEFAULT 0"),
                     ("war_frequency", "TEXT DEFAULT ''"), ("friendly_war", "TEXT DEFAULT ''"),
                     ("public_war_log", "TEXT DEFAULT ''"), ("capital_level", "INTEGER DEFAULT 0"),
                     ("capital_upgrades", "INTEGER DEFAULT 0"),
                     ("capital_progress", "INTEGER DEFAULT 0"),
                     ("capital_progress_max", "INTEGER DEFAULT 0"),
                     ("prosperity", "INTEGER DEFAULT 0"),
                     ("profile_updated_at", "INTEGER DEFAULT 0")]:
        if col not in _cols(c, "clans"):
            c.execute(f"ALTER TABLE clans ADD COLUMN {col} {typ}")
    # default clan carries existing league data
    row = c.execute("SELECT id FROM clans WHERE name=?", (CLAN,)).fetchone()
    if not row:
        cur = c.execute("INSERT INTO clans(name,created) VALUES(?,?)", (CLAN, int(time.time())))
        default_clan = cur.lastrowid
    else:
        default_clan = row[0]
    c.execute("UPDATE seasons SET clan_id=? WHERE clan_id IS NULL", (default_clan,))
    # seed default clan profile placeholder; only when not yet filled
    crow = c.execute("SELECT tag FROM clans WHERE id=?", (default_clan,)).fetchone()
    if crow and not (crow[0] or "").strip():
        c.execute(
            "UPDATE clans SET tag=?,level=?,description=?,leader_name=?,member_count=?,"
            "member_max=?,war_league=?,builder_league=?,league_min=?,location=?,language=?,"
            "join_type=?,th_required=?,war_wins=?,war_streak=?,war_frequency=?,friendly_war=?,"
            "public_war_log=?,capital_level=?,capital_upgrades=?,capital_progress=?,"
            "capital_progress_max=?,prosperity=?,profile_updated_at=? WHERE id=?",
            ("#YOURTAG", 1, "欢迎加入我们的联盟！", "", 0, 50, "", "木头5", "未进入联赛", "中国", "简体中文", "任何人可加入", 0, 0, 0, "始终", "是", "否", 0, 0, 0, 0, 0, int(time.time()), default_clan))
    if c.execute("SELECT COUNT(*) FROM seasons").fetchone()[0] == 0:
        cur = c.execute("INSERT INTO seasons(year,month,clan_id) VALUES(2027,1,?)", (default_clan,))
        sid = cur.lastrowid
        c.executemany(
            "INSERT INTO members(season_id,name,level,role,status,signup_text) VALUES(?,?,?,?, '已报名', ?)",
            [(sid, n, lv, r, s) for n, lv, r, s in SEED])
    # alliance leader account: admin, password from existing admin_password.txt
    if not c.execute("SELECT 1 FROM users WHERE username='admin'").fetchone():
        pw = admin_pw()
        if pw:
            salt, dk = hash_pw(pw)
            cur = c.execute(
                "INSERT INTO users(username,pw_salt,pw_hash,display_name,clan_id,role,created)"
                " VALUES('admin',?,?,'联盟盟主',?,'alliance_leader',?)",
                (salt, dk, default_clan, int(time.time())))
            # legacy village snapshots belong to the alliance leader
            c.execute("UPDATE snapshots SET user_id=? WHERE user_id IS NULL", (cur.lastrowid,))
    # multi-clan memberships: migrate legacy single clan_id/role (primary clan).
    # INSERT OR IGNORE so re-runs and externally created accounts are picked up,
    # without resurrecting memberships the alliance leader removed (primary
    # clan is kept in sync whenever memberships change).
    c.execute("""INSERT OR IGNORE INTO user_clans(user_id,clan_id,role)
        SELECT id,clan_id,role FROM users
        WHERE clan_id IS NOT NULL AND role!='alliance_leader'
          AND clan_id IN (SELECT id FROM clans)""")
    c.commit(); c.close()

def memberships_of(c, user_id):
    """All clan memberships of a user: [{clan_id,clan_name,tag,role,role_cn}].
    Falls back to legacy users.clan_id/role for accounts created outside the
    app before the next restart migration."""
    try:
        rows = c.execute(
            "SELECT uc.clan_id, uc.role, cl.name AS clan_name, cl.tag AS tag"
            " FROM user_clans uc JOIN clans cl ON cl.id=uc.clan_id"
            " WHERE uc.user_id=? ORDER BY uc.clan_id", (user_id,)).fetchall()
    except sqlite3.OperationalError:
        rows = []
    out = [{"clan_id": r["clan_id"], "clan_name": r["clan_name"], "tag": r["tag"],
            "role": r["role"], "role_cn": ROLE_CN.get(r["role"], r["role"])}
           for r in rows]
    if not out:
        u = c.execute("SELECT clan_id,role FROM users WHERE id=?", (user_id,)).fetchone()
        if u and u["clan_id"] and u["role"] != "alliance_leader":
            cl = c.execute("SELECT name,tag FROM clans WHERE id=?", (u["clan_id"],)).fetchone()
            if cl:
                out = [{"clan_id": u["clan_id"], "clan_name": cl["name"], "tag": cl["tag"],
                        "role": u["role"], "role_cn": ROLE_CN.get(u["role"], u["role"])}]
    return out

def role_in_clan(c, me, clan_id):
    """User's role in one clan, or None if not a member. Alliance leader is global."""
    if not me or clan_id is None:
        return None
    if me["role"] == "alliance_leader":
        return "alliance_leader"
    try:
        clan_id = int(clan_id)
    except (TypeError, ValueError):
        return None
    for m in memberships_of(c, me["id"]):
        if m["clan_id"] == clan_id:
            return m["role"]
    return None

def sync_primary(c, user_id):
    """Keep users.clan_id/role as the primary clan for legacy logic."""
    u = c.execute("SELECT clan_id,role FROM users WHERE id=?", (user_id,)).fetchone()
    if not u or u["role"] == "alliance_leader":
        return
    # read user_clans directly: memberships_of() falls back to legacy primary,
    # which would resurrect a just-removed last membership
    ms = [{"clan_id": r[0], "role": r[1]} for r in c.execute(
        "SELECT clan_id,role FROM user_clans WHERE user_id=? ORDER BY clan_id",
        (user_id,))]
    primary = next((m for m in ms if m["clan_id"] == u["clan_id"]), ms[0] if ms else None)
    if primary:
        c.execute("UPDATE users SET clan_id=?,role=? WHERE id=?",
                  (primary["clan_id"], primary["role"], user_id))
    else:
        c.execute("UPDATE users SET clan_id=NULL,role='member' WHERE id=?", (user_id,))

def user_public(c, u):
    clan = None
    if u["clan_id"]:
        r = c.execute("SELECT id,name,tag FROM clans WHERE id=?", (u["clan_id"],)).fetchone()
        clan = dict(r) if r else None
    # town hall level from latest snapshot
    th = None; hero_avg = None; upgrading = 0
    r = c.execute("SELECT data FROM snapshots WHERE user_id=? ORDER BY ts DESC LIMIT 1",
                  (u["id"],)).fetchone()
    if r:
        try:
            data = json.loads(r[0])
            for b in data.get("buildings", []):
                if b.get("data") == 1000001:
                    th = b.get("lvl"); break
            heroes = data.get("heroes") or []
            if heroes:
                hero_avg = round(sum(x.get("lvl", 0) for x in heroes) / len(heroes), 1)
            for k in ("buildings","traps","heroes","units","spells","pets","buildings2","traps2"):
                upgrading += sum(1 for x in (data.get(k) or []) if x.get("timer"))
        except Exception:
            pass
    ms = memberships_of(c, u["id"])
    for m in ms:
        m["is_primary"] = (m["clan_id"] == u["clan_id"])
    return {"id": u["id"], "username": u["username"], "display_name": u["display_name"],
            "player_tag": u["player_tag"], "clan_id": u["clan_id"], "clan": clan,
            "role": u["role"], "role_cn": ROLE_CN.get(u["role"], u["role"]), "th": th,
            "memberships": ms, "clans": ms,
            "hero_avg": hero_avg, "upgrading": upgrading}

def can_view_village(c, me, target):
    if not me:
        return False
    if me["id"] == target["id"] or me["role"] == "alliance_leader":
        return True
    target_clans = {m["clan_id"] for m in memberships_of(c, target["id"])}
    return any(m["clan_id"] in target_clans
               and m["role"] in ("clan_leader", "co_leader", "elder")
               for m in memberships_of(c, me["id"]))

def base_public(c, r, me):
    likes = c.execute("SELECT COUNT(*) FROM base_likes WHERE base_id=?", (r["id"],)).fetchone()[0]
    liked = bool(me and c.execute("SELECT 1 FROM base_likes WHERE base_id=? AND user_id=?",
                                   (r["id"], me["id"])).fetchone())
    try:
        tags = json.loads(r["tags"] or "[]")
    except Exception:
        tags = []
    img = r["image"] or ""
    return {"id": r["id"], "title": r["title"], "th": r["th"], "tags": tags,
            "server": r["server"], "link": r["link"],
            "image": img if (not img or r["image_is_url"]) else "bases-img/" + img,
            "submitter_id": r["submitter_id"], "submitter_name": r["submitter_name"],
            "copies": r["copies"] or 0, "likes": likes, "liked": liked,
            "source_name": (r["source_name"] if "source_name" in r.keys() else "") or "",
            "source_url": (r["source_url"] if "source_url" in r.keys() else "") or "",
            "heat": (r["copies"] or 0) + likes, "is_example": bool(r["is_example"]),
            "created": r["created"],
            "can_delete": bool(me and (me["id"] == r["submitter_id"]
                               or me["role"] == "alliance_leader"
                               or any(m["role"] in ("clan_leader", "co_leader")
                                      for m in memberships_of(c, me["id"]))))}

def can_manage_league(c, me, clan_id):
    if not me:
        return False
    if me["role"] == "alliance_leader":
        return True
    return role_in_clan(c, me, clan_id) in ("clan_leader", "co_leader")

def get_setting(c, key, default=""):
    try:
        r = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    except sqlite3.OperationalError:
        return default
    return r[0] if r else default

def registration_open(c):
    return get_setting(c, "registration_open", "0") == "1"


PAGE = r"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>部落冲突联盟管理 · __CLAN__</title>
<style>
:root{--bg:#12100d;--bg2:#1a1510;--card:#221a12;--card2:#2c2114;--line:#4a3820;--line2:#6b532e;--txt:#f5ecd7;--mut:#b8a888;--gold:#f5c542;--gold2:#ffdf8a;--green:#7ee787;--orange:#ffa657;--blue:#79c0ff;--grey:#8b949e;--red:#ff7b72;--r:16px;--shadow:0 6px 24px rgba(0,0,0,.45)}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html{scroll-behavior:smooth}
body{margin:0;font-family:system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;background:radial-gradient(900px 420px at 50% -120px,#3a2a12 0%,var(--bg) 60%);color:var(--txt);min-height:100vh}
.wrap{max-width:960px;margin:0 auto;padding:14px 14px 96px}
@media(min-width:760px){.wrap{padding-bottom:40px}}
h1{font-size:23px;margin:6px 0;color:var(--gold);letter-spacing:.5px}
h2{font-size:18px;margin:4px 0 10px}h3{margin:6px 0 10px}
a{color:var(--gold);text-decoration:none}
.card{background:linear-gradient(180deg,#261d13,#20180f);border:1px solid var(--line);border-radius:var(--r);padding:16px;margin:12px 0;box-shadow:var(--shadow)}
.card>h2,.card>b:first-child{font-size:16px}
button,select,input,textarea{background:#332619;color:var(--txt);border:1px solid var(--line2);border-radius:10px;padding:10px 14px;font-size:15px;min-height:42px;font-family:inherit}
button{cursor:pointer;transition:transform .08s,background .15s,box-shadow .15s}
button:active{transform:scale(.96)}
button:hover{border-color:var(--gold)}
button.gold{background:linear-gradient(180deg,var(--gold2),var(--gold));color:#241a08;font-weight:700;border:none;box-shadow:0 3px 12px rgba(245,197,66,.35)}
button.danger{border-color:#7a3a34;color:var(--red)}
button.ghost{background:transparent}
button:disabled{opacity:.55;pointer-events:none}
input:focus,select:focus,textarea:focus{outline:2px solid rgba(245,197,66,.55);border-color:var(--gold)}
table{width:100%;border-collapse:collapse}
td,th{padding:9px 6px;border-bottom:1px solid #3a2c1a;text-align:left;font-size:14px;vertical-align:middle}
th{color:var(--mut);font-weight:600;font-size:13px}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.muted{color:var(--mut);font-size:13px;line-height:1.55}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(158px,1fr));gap:10px}
@media(max-width:520px){.grid{grid-template-columns:repeat(auto-fill,minmax(128px,1fr))}}
.item{background:var(--card2);border:1px solid #3d2d18;border-radius:12px;padding:10px;font-size:14px;line-height:1.45;overflow:hidden}
.item b{color:var(--gold)}
.item img{width:42px;height:42px}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(118px,1fr));gap:10px}
.stat{text-align:center;background:var(--card2);border:1px solid #3d2d18;border-radius:14px;padding:14px 8px}
.stat b{font-size:30px;color:var(--gold);display:block;line-height:1.15}
.stat span{color:var(--mut);font-size:13px}
label{display:block;margin:12px 0 5px;font-size:13px;color:var(--mut)}
form input{width:100%}
.badge{display:inline-block;background:#4a3820;border:1px solid var(--line2);border-radius:999px;padding:2px 10px;font-size:12px;color:var(--gold2);vertical-align:middle}
.badge.leader{background:linear-gradient(180deg,#8a6a1c,#6b5210);color:#fff3cf}
.chip{display:inline-flex;align-items:center;gap:4px;border-radius:999px;padding:5px 12px;font-size:13px;border:1px solid var(--line2);background:#332619;cursor:pointer;min-height:34px}
.chip.on{background:var(--gold);color:#241a08;font-weight:700;border-color:var(--gold)}
.st{display:inline-block;border-radius:999px;padding:3px 11px;font-size:13px;font-weight:600;cursor:pointer;border:1px solid transparent;min-height:30px}
.st-已报名{background:rgba(126,231,135,.16);color:var(--green);border-color:rgba(126,231,135,.5)}
.st-待确认{background:rgba(245,197,66,.15);color:var(--gold2);border-color:rgba(245,197,66,.5)}
.st-替补{background:rgba(121,192,255,.15);color:var(--blue);border-color:rgba(121,192,255,.5)}
.st-请假{background:rgba(139,148,158,.16);color:var(--grey);border-color:rgba(139,148,158,.5)}
.bar{height:14px;background:#332619;border-radius:7px;overflow:hidden}
.bar i{display:block;height:100%;background:linear-gradient(90deg,#d9a521,var(--gold));border-radius:7px;transition:width .5s}
.topbar{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:6px 0 2px}
.nav{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0}
.nav button{border-radius:999px;padding:9px 16px}
.nav button.on{background:linear-gradient(180deg,var(--gold2),var(--gold));color:#241a08;font-weight:700;border:none}
.bottomnav{display:none}
@media(max-width:759px){
 .nav{display:none}
 .bottomnav{display:flex;position:fixed;left:0;right:0;bottom:0;z-index:50;background:rgba(24,18,11,.96);backdrop-filter:blur(8px);border-top:1px solid var(--line);padding:6px 4px calc(6px + env(safe-area-inset-bottom))}
 .bottomnav button{flex:1;background:none;border:none;color:var(--mut);font-size:11px;padding:5px 0 3px;min-height:50px;border-radius:12px;line-height:1.3}
 .bottomnav button .ic{display:block;font-size:20px;line-height:1.2}
 .bottomnav button.on{color:var(--gold);background:rgba(245,197,66,.12);font-weight:700}
}
.hero{display:flex;gap:14px;align-items:center}
.avatar{width:58px;height:58px;flex:none;border-radius:50%;background:linear-gradient(160deg,#8a6a1c,#4a3820);border:2px solid var(--gold);display:flex;align-items:center;justify-content:center;font-size:26px;font-weight:800;color:#fff3cf;overflow:hidden}
.avatar img{width:100%;height:100%;object-fit:contain}
.quick{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:10px;margin-top:14px}
.quick button{padding:16px 10px;font-size:16px;font-weight:700;border-radius:14px;background:var(--card2)}
.quick button .ic{display:block;font-size:24px;margin-bottom:5px}
.mcard{background:var(--card2);border:1px solid #3d2d18;border-radius:14px;padding:13px 14px;margin:10px 0}
.mcard .head{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.mcard .name{font-size:16px;font-weight:700}
dialog{background:#241b11;color:var(--txt);border:1px solid var(--line2);border-radius:18px;max-width:min(94vw,460px);width:100%;box-shadow:var(--shadow);padding:20px}
dialog::backdrop{background:rgba(0,0,0,.65)}
dialog label{display:block;margin:10px 0 4px;font-size:13px;color:var(--mut)}
dialog input,dialog select,dialog textarea{width:100%}
#toast{position:fixed;left:50%;bottom:96px;transform:translateX(-50%) translateY(16px);background:#2e5c34;color:#eaffea;padding:12px 20px;border-radius:999px;font-size:15px;font-weight:600;opacity:0;pointer-events:none;transition:.25s;z-index:99;box-shadow:var(--shadow);max-width:92vw;text-align:center}
#toast.show{opacity:1;transform:translateX(-50%) translateY(0)}
#toast.err{background:#7a2e28}
@media(min-width:760px){#toast{bottom:36px}}
.skel{border-radius:12px;background:linear-gradient(100deg,#2c2114 40%,#3d2d18 50%,#2c2114 60%);background-size:200% 100%;animation:sk 1.2s infinite;height:88px;margin:12px 0}
@keyframes sk{to{background-position:-200% 0}}
.spin{display:inline-block;width:16px;height:16px;border:2px solid rgba(245,197,66,.35);border-top-color:var(--gold);border-radius:50%;animation:sp .7s linear infinite;vertical-align:-3px;margin-right:6px}
@keyframes sp{to{transform:rotate(360deg)}}
.empty{text-align:center;padding:30px 16px;color:var(--mut)}
.empty .ic{font-size:40px;display:block;margin-bottom:8px}
details.sec>summary{cursor:pointer;font-size:16px;font-weight:700;padding:4px 0;list-style:none}
details.sec>summary::-webkit-details-marker{display:none}
details.sec>summary::after{content:'▾';float:right;color:var(--mut)}
details.sec:not([open])>summary::after{content:'▸'}
/* ===== 导入 JSON 大按钮 ===== */
details.sec.importwrap,details.importbar.importwrap{border:none;background:none;padding:0}
details.importwrap>summary.importbtn{display:flex;align-items:center;gap:12px;width:100%;box-sizing:border-box;min-height:66px;padding:14px 18px;border-radius:14px;background:linear-gradient(180deg,var(--gold2),var(--gold));color:#241a08;cursor:pointer;list-style:none;box-shadow:0 4px 16px rgba(245,197,66,.4);-webkit-tap-highlight-color:transparent}
details.importwrap>summary.importbtn::-webkit-details-marker{display:none}
details.importwrap>summary.importbtn::after{content:none}
details.importwrap>summary.importbtn:active{transform:scale(.99)}
.importbtn .ib-ic{font-size:27px;line-height:1;flex:none}
.importbtn .ib-tx{flex:1;min-width:0;text-align:left}
.importbtn .ib-t{display:block;font-size:19px;font-weight:800;line-height:1.25}
.importbtn .ib-s{display:block;font-size:13px;font-weight:600;opacity:.78;margin-top:2px}
.importbtn .ib-arrow{flex:none;font-size:20px;font-weight:800;transition:transform .25s}
details.importwrap[open]>summary.importbtn .ib-arrow{transform:rotate(180deg)}
.importbtn .ib-open{display:none}
details.importwrap[open]>summary.importbtn .ib-open{display:inline}
details.importwrap[open]>summary.importbtn .ib-closed{display:none}
@keyframes ibPulse{0%,100%{box-shadow:0 4px 16px rgba(245,197,66,.4)}50%{box-shadow:0 4px 30px rgba(245,197,66,.9)}}
details.importwrap:not([open])>summary.importbtn.pulse{animation:ibPulse 1.6s ease-in-out infinite}
@media(prefers-reduced-motion:reduce){details.importwrap>summary.importbtn.pulse{animation:none}}
details.importwrap .body{padding:14px 2px 4px}

.hist{display:flex;gap:8px;flex-wrap:wrap}
.hist button{border-radius:999px}
.hist button.on{background:linear-gradient(180deg,var(--gold2),var(--gold));color:#241a08;font-weight:700;border:none}
textarea{width:100%;line-height:1.5}
.searchbar{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0}
.searchbar input{flex:1;min-width:150px}
.ringwrap{display:flex;gap:16px;align-items:center;flex-wrap:wrap}
.err{color:var(--red);font-size:14px;min-height:20px}
.ok{color:var(--green)}

/* ===== sidebar layout ===== */
.sidebar{display:none}
.mgrid{display:grid;grid-template-columns:1fr;gap:10px;margin-top:10px}
.mgrid .mcard{margin:0}
#viz,#villageBody{display:grid;grid-template-columns:1fr;gap:0}
#authView{display:grid;grid-template-columns:1fr;gap:14px;align-items:start}
#authView .card{margin:0}
@media(min-width:768px) and (max-width:1023px){.wrap{max-width:1020px}}
@media(min-width:1024px){
 .sidebar{display:flex;flex-direction:column;position:fixed;left:0;top:0;bottom:0;width:230px;z-index:60;
  background:linear-gradient(180deg,#211809,#150e06);border-right:1px solid var(--line);padding:22px 14px 16px;overflow-y:auto}
 .sidebar .logo{font-size:19px;font-weight:800;color:var(--gold);line-height:1.35;padding:2px 8px 16px;border-bottom:1px solid var(--line);margin-bottom:14px}
 .sidebar .logo small{display:block;font-size:12px;color:var(--mut);font-weight:400;margin-top:3px}
 .snav{display:flex;flex-direction:column;gap:5px}
 .snav button,.snav a{display:flex;align-items:center;gap:11px;width:100%;text-align:left;background:transparent;border:1px solid transparent;
  color:var(--txt);border-radius:12px;padding:12px 13px;font-size:15px;min-height:46px;cursor:pointer;text-decoration:none}
 .snav button:hover,.snav a:hover{background:rgba(245,197,66,.08);border-color:var(--line)}
 .snav button.on,.snav a.on{background:linear-gradient(90deg,rgba(245,197,66,.22),rgba(245,197,66,.06));border-color:var(--line2);color:var(--gold2);font-weight:700}
 .snav .ic{font-size:19px;width:24px;text-align:center;flex:none}
 .side-user{margin-top:auto;border-top:1px solid var(--line);padding-top:14px}
 .side-user .who{display:flex;gap:10px;align-items:center;padding:0 6px 10px}
 .side-user .avatar{width:42px;height:42px;font-size:19px}
 .side-user .row button{flex:1;padding:8px 4px;font-size:13px;min-height:38px}
 .wrap{max-width:1440px;margin:0 0 0 230px;padding:24px 30px 52px}
 .nav{display:none!important}
 #topMe{display:none}
 .topbar h1{font-size:21px}
 .grid{grid-template-columns:repeat(auto-fill,minmax(134px,1fr))}
 .mgrid{grid-template-columns:repeat(auto-fill,minmax(min(330px,100%),1fr))}
 #homeStats{display:grid;grid-template-columns:1fr 1fr;gap:14px;align-items:start}
 #homeStats .card{margin:0}
 #authView{grid-template-columns:1fr 1fr;max-width:980px}
 #viz,#villageBody{grid-template-columns:1fr 1fr;gap:14px;align-items:start}
 #viz .card,#villageBody .card{margin:0}
 #viz .vsec,#viz .plancard,#villageBody .vsec,#villageBody .plancard{grid-column:1/-1}
 .league-cols{display:grid;grid-template-columns:400px 1fr;gap:14px;align-items:start}
 .league-cols .card{margin:0}
 .stats{grid-template-columns:repeat(auto-fit,minmax(150px,1fr))}
}
</style></head><body><aside class="sidebar"><div class="logo">⚔️ 部落冲突<br>联盟管理<small>今朝Ace · 联盟后台</small></div><nav class="snav"><a href="./" class=""><span class="ic">🏠</span>首页</a><a href="village" class=""><span class="ic">🏰</span>我的村庄</a><a href="league" class="on"><span class="ic">⚔️</span>联赛报名</a></nav><div class="side-user" id="sideUser"><a class="chip" href="./">👋 登录入口</a></div></aside><script>fetch("api/me").then(r=>r.ok?r.json():null).then(d=>{if(!d)return;const u=d.user;document.getElementById("sideUser").innerHTML='<div class="who"><div class="avatar">'+(u.display_name||u.username||"?").slice(0,1)+'</div><div><b>'+(u.display_name||u.username)+'</b><div><span class="badge">'+u.role_cn+'</span></div></div></div>'}).catch(()=>{})</script><div class="wrap">
<div class="topbar"><span class="row" style="align-items:center"><button class="chip" style="min-height:42px;font-size:15px;font-weight:700" onclick="if(history.length>1)history.back();else location.href='./'">← 返回</button><h1>⚔️ 联赛报名</h1></span><span class="row"><a class="chip" href="./">🏠 首页</a><a class="chip" href="village">🏰 村庄</a></span></div><div id="toast"></div>
<div class="card"><div class="row">
<select id="clanSel" onchange="clanId=+this.value;cur=null;load()"></select><select id="seasonSel"></select>
<button onclick="newSeason()">＋ 新建月份</button>
<button onclick="delSeason()">删除本月</button>
<button class="gold" style="font-size:16px" onclick="oneClickSignup()">⚔️ 一键报名</button>
<button class="gold" onclick="copyList()">📋 复制报名名单</button>
<span class="muted" id="lockState"></span>
<button onclick="unlock()" id="unlockBtn">🔓 管理员解锁</button>
</div><div class="hist" id="hist" style="margin-top:10px"></div></div>
<div class="league-cols"><div class="card"><div class="stats">
<div class="stat"><b id="sCount">-</b>报名人数</div>
<div class="stat"><b id="s15">-</b>距15人还差</div>
<div class="stat"><b id="s30">-</b>距30人还差</div>
<div class="stat"><b id="sStatus" style="font-size:15px;line-height:34px">-</b>状态分布</div>
</div><div class="bar" style="margin-top:12px"><i id="barFill" style="width:0%"></i></div>
<div class="muted" id="barText" style="margin-top:6px"></div></div>
<div class="card"><div class="row" style="justify-content:space-between">
<b>成员名单</b><span class="row">
<select id="sortSel" onchange="render()"><option value="level">按等级排序</option><option value="name">按名字排序</option></select>
<button class="gold" onclick="editMember()">＋ 添加成员</button></span></div>
<table><thead><tr><th>名字</th><th>等级</th><th>职位</th><th>状态</th><th>报名原文</th><th></th></tr></thead>
<tbody id="tbody"></tbody></table>
<p class="muted">每人一个出战账号，名字唯一，截图重复按名字去重；报名数字只是接龙。</p></div></div>
</div>
<dialog id="dlg"><form method="dialog" id="mform">
<h3 id="dlgTitle">成员</h3>
<label>名字</label><input id="fName" required>
<label>等级</label><input id="fLevel" type="number" min="1" max="300">
<label>职位</label><select id="fRole"><option>首领</option><option>副首领</option><option>长老</option><option>成员</option></select>
<label>状态</label><select id="fStatus"><option>已报名</option><option>待确认</option><option>替补</option><option>请假</option></select>
<label>报名原文</label><input id="fSignup">
<label>备注</label><input id="fNote">
<div class="row" style="margin-top:14px"><button class="gold" onclick="saveMember(event)">保存</button>
<button onclick="document.getElementById('dlg').close()">取消</button></div>
</form></dialog>
<script>
let seasons=[],cur=null,members=[],editId=null,pw=sessionStorage.getItem('cocPw')||'',clanId=new URLSearchParams(location.search).get('clan')||'',clanName='__CLAN__';
const $=id=>document.getElementById(id);
function toast(msg,err){const t=document.getElementById('toast');if(!t)return;t.textContent=msg;t.className='show'+(err?' err':'');clearTimeout(t._h);t._h=setTimeout(()=>t.className='',2600)}
async function api(path,opts={}){opts.headers={'Content-Type':'application/json','X-Admin-Password':pw};
 const r=await fetch(path,opts);const d=await r.json().catch(()=>({}));
 if(!r.ok){toast(d.error||('请求失败 '+r.status),true);throw new Error(r.status)}return d}
function seasonLabel(s){return s.year+'年'+s.month+'月'}
async function load(){const d=await api('api/state'+(clanId?'?clan='+clanId:''));seasons=d.seasons;clanId=d.clan_id;clanName=d.clan;document.getElementById('clanSel').innerHTML=(d.clans||[]).map(c=>`<option value="${c.id}" ${c.id==clanId?'selected':''}>${c.name}</option>`).join('');
 if(!cur||!seasons.find(s=>s.id==cur))cur=seasons.length?seasons[seasons.length-1].id:null;
 $('seasonSel').innerHTML=seasons.map(s=>`<option value="${s.id}" ${s.id==cur?'selected':''}>${seasonLabel(s)}联赛</option>`).join('');
 $('hist').innerHTML=seasons.map(s=>`<button class="${s.id==cur?'on':''}" onclick="cur=${s.id};load()">${seasonLabel(s)} · ${s.count}人${s.count>=30?' · 30人规模':s.count>=15?' · 15人规模':''}</button>`).join('');
 members=cur?(await api('api/members?season='+cur)).members:[];
 $('lockState').textContent=pw?'管理员已解锁':'登录后首领/副首领/盟主可编辑';
 $('unlockBtn').textContent=pw?'🔒 锁定':'🔓 管理员解锁';render()}
$('seasonSel').onchange=e=>{cur=+e.target.value;load()};
function render(){const signed=members.filter(m=>m.status=='已报名').length;
 $('sCount').textContent=signed;$('s15').textContent=Math.max(0,15-signed);$('s30').textContent=Math.max(0,30-signed);
 const dist={};members.forEach(m=>dist[m.status]=(dist[m.status]||0)+1);
 $('sStatus').textContent=Object.entries(dist).map(([k,v])=>k+v).join(' · ')||'无';
 $('barFill').style.width=Math.min(100,signed/15*100)+'%';
 $('barText').textContent=`15人联赛进度 ${signed}/15`+(signed>=15?'，已凑齐！':'');
 const list=[...members].sort((a,b)=>$('sortSel').value=='level'?(b.level||0)-(a.level||0):a.name.localeCompare(b.name,'zh'));
 $('tbody').innerHTML=list.map(m=>`<tr><td>${m.name}${m.note?`<div class="muted">${m.note}</div>`:''}</td><td>${m.level??'-'}</td><td>${m.role}</td>
 <td><span class="st st-${m.status}" title="点一下切换状态" onclick="cycleStatus(${m.id},'${m.status}')">${m.status}</span></td>
 <td>${m.signup_text||''}</td><td><button onclick="editMember(${m.id})">编辑</button> <button onclick="delMember(${m.id})">删除</button></td></tr>`).join('')||'<tr><td colspan="6" class="muted">本月还没有报名成员</td></tr>'}
async function oneClickSignup(){try{const r=await api('api/league/signup',{method:'POST',body:JSON.stringify({clan_id:clanId})});
 toast(r.already?`你已经报名${r.year}年${r.month}月联赛了（共${r.count}人）`:`报名成功！${r.year}年${r.month}月联赛共${r.count}人`);load()}
 catch(e){toast('报名失败：请先在首页登录，且已被分配部落',true)}}
function unlock(){if(pw){pw='';sessionStorage.removeItem('cocPw');load();return}
 const v=prompt('输入管理员密码');if(v){pw=v;sessionStorage.setItem('cocPw',v);load()}}
async function setStatus(id,status){await api('api/members/'+id,{method:'PUT',body:JSON.stringify({status})});toast('状态已改为「'+status+'」');load()}
function cycleStatus(id,cur){const order=['已报名','待确认','替补','请假'];setStatus(id,order[(order.indexOf(cur)+1)%4])}
function editMember(id){editId=id||null;const m=members.find(x=>x.id==id)||{};
 $('dlgTitle').textContent=id?'编辑成员':'添加成员';$('fName').value=m.name||'';$('fLevel').value=m.level||'';
 $('fRole').value=m.role||'成员';$('fStatus').value=m.status||'已报名';$('fSignup').value=m.signup_text||'';$('fNote').value=m.note||'';
 $('dlg').showModal()}
async function saveMember(e){e.preventDefault();const body={season_id:cur,name:$('fName').value.trim(),
 level:$('fLevel').value?+$('fLevel').value:null,role:$('fRole').value,status:$('fStatus').value,
 signup_text:$('fSignup').value,note:$('fNote').value};
 if(editId)await api('api/members/'+editId,{method:'PUT',body:JSON.stringify(body)});
 else await api('api/members',{method:'POST',body:JSON.stringify(body)});
 $('dlg').close();load()}
async function delMember(id){const m=members.find(x=>x.id==id);if(!confirm('删除 '+m.name+'？'))return;
 await api('api/members/'+id,{method:'DELETE'});load()}
async function newSeason(){const last=seasons[seasons.length-1];
 let y=last?last.year:new Date().getFullYear(),mo=last?last.month+1:new Date().getMonth()+1;
 if(mo>12){mo=1;y++}
 const inp=prompt('新建月份（格式 2027-2）',y+'-'+mo);if(!inp)return;
 const[yy,mm]=inp.split('-').map(Number);if(!yy||!mm||mm<1||mm>12)return toast('月份格式不对，如 2027-2',true);
 const copy=confirm('复制上月名单吗？\n确定=复制（状态重置为待确认）\n取消=空白开始');
 const d=await api('api/seasons',{method:'POST',body:JSON.stringify({year:yy,month:mm,clan_id:clanId,copy_from:copy&&last?last.id:null})});
 cur=d.id;load()}
async function delSeason(){const s=seasons.find(x=>x.id==cur);if(!s)return;
 if(!confirm('删除 '+seasonLabel(s)+' 整个月名单？此操作不可恢复。'))return;
 await api('api/seasons/'+cur,{method:'DELETE'});cur=null;load()}
async function copyList(){const s=seasons.find(x=>x.id==cur);
 const signed=members.filter(m=>m.status=='已报名').sort((a,b)=>(b.level||0)-(a.level||0));
 const text=`${clanName} · ${seasonLabel(s)}联赛报名名单（${signed.length}人）\n`+
  signed.map((m,i)=>`${i+1}. ${m.name}（${m.level??'?'}级 · ${m.role}）`).join('\n')+
  (signed.length<15?`\n距15人还差 ${15-signed.length} 人，继续报名！`:'\n已凑齐15人！');
 try{await navigator.clipboard.writeText(text);toast('名单已复制，去部落里粘贴吧')}catch(e){prompt('手动复制下面的名单',text)}}
load();
</script></body></html>"""

VILLAGE_PAGE = r"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>村庄管理 · __CLAN__</title>
<style>
:root{--bg:#12100d;--bg2:#1a1510;--card:#221a12;--card2:#2c2114;--line:#4a3820;--line2:#6b532e;--txt:#f5ecd7;--mut:#b8a888;--gold:#f5c542;--gold2:#ffdf8a;--green:#7ee787;--orange:#ffa657;--blue:#79c0ff;--grey:#8b949e;--red:#ff7b72;--r:16px;--shadow:0 6px 24px rgba(0,0,0,.45)}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html{scroll-behavior:smooth}
body{margin:0;font-family:system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;background:radial-gradient(900px 420px at 50% -120px,#3a2a12 0%,var(--bg) 60%);color:var(--txt);min-height:100vh}
.wrap{max-width:1100px;margin:0 auto;padding:14px 14px 96px}
@media(min-width:760px){.wrap{padding-bottom:40px}}
h1{font-size:23px;margin:6px 0;color:var(--gold);letter-spacing:.5px}
h2{font-size:18px;margin:4px 0 10px}h3{margin:6px 0 10px}
a{color:var(--gold);text-decoration:none}
.card{background:linear-gradient(180deg,#261d13,#20180f);border:1px solid var(--line);border-radius:var(--r);padding:16px;margin:12px 0;box-shadow:var(--shadow)}
.card>h2,.card>b:first-child{font-size:16px}
button,select,input,textarea{background:#332619;color:var(--txt);border:1px solid var(--line2);border-radius:10px;padding:10px 14px;font-size:15px;min-height:42px;font-family:inherit}
button{cursor:pointer;transition:transform .08s,background .15s,box-shadow .15s}
button:active{transform:scale(.96)}
button:hover{border-color:var(--gold)}
button.gold{background:linear-gradient(180deg,var(--gold2),var(--gold));color:#241a08;font-weight:700;border:none;box-shadow:0 3px 12px rgba(245,197,66,.35)}
button.danger{border-color:#7a3a34;color:var(--red)}
button.ghost{background:transparent}
button:disabled{opacity:.55;pointer-events:none}
input:focus,select:focus,textarea:focus{outline:2px solid rgba(245,197,66,.55);border-color:var(--gold)}
table{width:100%;border-collapse:collapse}
td,th{padding:9px 6px;border-bottom:1px solid #3a2c1a;text-align:left;font-size:14px;vertical-align:middle}
th{color:var(--mut);font-weight:600;font-size:13px}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.muted{color:var(--mut);font-size:13px;line-height:1.55}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(158px,1fr));gap:10px}
@media(max-width:520px){.grid{grid-template-columns:repeat(auto-fill,minmax(128px,1fr))}}
.item{background:var(--card2);border:1px solid #3d2d18;border-radius:12px;padding:10px;font-size:14px;line-height:1.45;overflow:hidden}
.item b{color:var(--gold)}
.item img{width:42px;height:42px}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(118px,1fr));gap:10px}
.stat{text-align:center;background:var(--card2);border:1px solid #3d2d18;border-radius:14px;padding:14px 8px}
.stat b{font-size:30px;color:var(--gold);display:block;line-height:1.15}
.stat span{color:var(--mut);font-size:13px}
label{display:block;margin:12px 0 5px;font-size:13px;color:var(--mut)}
form input{width:100%}
.badge{display:inline-block;background:#4a3820;border:1px solid var(--line2);border-radius:999px;padding:2px 10px;font-size:12px;color:var(--gold2);vertical-align:middle}
.badge.leader{background:linear-gradient(180deg,#8a6a1c,#6b5210);color:#fff3cf}
.chip{display:inline-flex;align-items:center;gap:4px;border-radius:999px;padding:5px 12px;font-size:13px;border:1px solid var(--line2);background:#332619;cursor:pointer;min-height:34px}
.chip.on{background:var(--gold);color:#241a08;font-weight:700;border-color:var(--gold)}
.st{display:inline-block;border-radius:999px;padding:3px 11px;font-size:13px;font-weight:600;cursor:pointer;border:1px solid transparent;min-height:30px}
.st-已报名{background:rgba(126,231,135,.16);color:var(--green);border-color:rgba(126,231,135,.5)}
.st-待确认{background:rgba(245,197,66,.15);color:var(--gold2);border-color:rgba(245,197,66,.5)}
.st-替补{background:rgba(121,192,255,.15);color:var(--blue);border-color:rgba(121,192,255,.5)}
.st-请假{background:rgba(139,148,158,.16);color:var(--grey);border-color:rgba(139,148,158,.5)}
.bar{height:14px;background:#332619;border-radius:7px;overflow:hidden}
.bar i{display:block;height:100%;background:linear-gradient(90deg,#d9a521,var(--gold));border-radius:7px;transition:width .5s}
.topbar{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:6px 0 2px}
.nav{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0}
.nav button{border-radius:999px;padding:9px 16px}
.nav button.on{background:linear-gradient(180deg,var(--gold2),var(--gold));color:#241a08;font-weight:700;border:none}
.bottomnav{display:none}
@media(max-width:759px){
 .nav{display:none}
 .bottomnav{display:flex;position:fixed;left:0;right:0;bottom:0;z-index:50;background:rgba(24,18,11,.96);backdrop-filter:blur(8px);border-top:1px solid var(--line);padding:6px 4px calc(6px + env(safe-area-inset-bottom))}
 .bottomnav button{flex:1;background:none;border:none;color:var(--mut);font-size:11px;padding:5px 0 3px;min-height:50px;border-radius:12px;line-height:1.3}
 .bottomnav button .ic{display:block;font-size:20px;line-height:1.2}
 .bottomnav button.on{color:var(--gold);background:rgba(245,197,66,.12);font-weight:700}
}
.hero{display:flex;gap:14px;align-items:center}
.avatar{width:58px;height:58px;flex:none;border-radius:50%;background:linear-gradient(160deg,#8a6a1c,#4a3820);border:2px solid var(--gold);display:flex;align-items:center;justify-content:center;font-size:26px;font-weight:800;color:#fff3cf;overflow:hidden}
.avatar img{width:100%;height:100%;object-fit:contain}
.quick{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:10px;margin-top:14px}
.quick button{padding:16px 10px;font-size:16px;font-weight:700;border-radius:14px;background:var(--card2)}
.quick button .ic{display:block;font-size:24px;margin-bottom:5px}
.mcard{background:var(--card2);border:1px solid #3d2d18;border-radius:14px;padding:13px 14px;margin:10px 0}
.mcard .head{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.mcard .name{font-size:16px;font-weight:700}
dialog{background:#241b11;color:var(--txt);border:1px solid var(--line2);border-radius:18px;max-width:min(94vw,460px);width:100%;box-shadow:var(--shadow);padding:20px}
dialog::backdrop{background:rgba(0,0,0,.65)}
dialog label{display:block;margin:10px 0 4px;font-size:13px;color:var(--mut)}
dialog input,dialog select,dialog textarea{width:100%}
#toast{position:fixed;left:50%;bottom:96px;transform:translateX(-50%) translateY(16px);background:#2e5c34;color:#eaffea;padding:12px 20px;border-radius:999px;font-size:15px;font-weight:600;opacity:0;pointer-events:none;transition:.25s;z-index:99;box-shadow:var(--shadow);max-width:92vw;text-align:center}
#toast.show{opacity:1;transform:translateX(-50%) translateY(0)}
#toast.err{background:#7a2e28}
@media(min-width:760px){#toast{bottom:36px}}
.skel{border-radius:12px;background:linear-gradient(100deg,#2c2114 40%,#3d2d18 50%,#2c2114 60%);background-size:200% 100%;animation:sk 1.2s infinite;height:88px;margin:12px 0}
@keyframes sk{to{background-position:-200% 0}}
.spin{display:inline-block;width:16px;height:16px;border:2px solid rgba(245,197,66,.35);border-top-color:var(--gold);border-radius:50%;animation:sp .7s linear infinite;vertical-align:-3px;margin-right:6px}
@keyframes sp{to{transform:rotate(360deg)}}
.empty{text-align:center;padding:30px 16px;color:var(--mut)}
.empty .ic{font-size:40px;display:block;margin-bottom:8px}
details.sec>summary{cursor:pointer;font-size:16px;font-weight:700;padding:4px 0;list-style:none}
details.sec>summary::-webkit-details-marker{display:none}
details.sec>summary::after{content:'▾';float:right;color:var(--mut)}
details.sec:not([open])>summary::after{content:'▸'}
/* ===== 导入 JSON 大按钮 ===== */
details.sec.importwrap,details.importbar.importwrap{border:none;background:none;padding:0}
details.importwrap>summary.importbtn{display:flex;align-items:center;gap:12px;width:100%;box-sizing:border-box;min-height:66px;padding:14px 18px;border-radius:14px;background:linear-gradient(180deg,var(--gold2),var(--gold));color:#241a08;cursor:pointer;list-style:none;box-shadow:0 4px 16px rgba(245,197,66,.4);-webkit-tap-highlight-color:transparent}
details.importwrap>summary.importbtn::-webkit-details-marker{display:none}
details.importwrap>summary.importbtn::after{content:none}
details.importwrap>summary.importbtn:active{transform:scale(.99)}
.importbtn .ib-ic{font-size:27px;line-height:1;flex:none}
.importbtn .ib-tx{flex:1;min-width:0;text-align:left}
.importbtn .ib-t{display:block;font-size:19px;font-weight:800;line-height:1.25}
.importbtn .ib-s{display:block;font-size:13px;font-weight:600;opacity:.78;margin-top:2px}
.importbtn .ib-arrow{flex:none;font-size:20px;font-weight:800;transition:transform .25s}
details.importwrap[open]>summary.importbtn .ib-arrow{transform:rotate(180deg)}
.importbtn .ib-open{display:none}
details.importwrap[open]>summary.importbtn .ib-open{display:inline}
details.importwrap[open]>summary.importbtn .ib-closed{display:none}
@keyframes ibPulse{0%,100%{box-shadow:0 4px 16px rgba(245,197,66,.4)}50%{box-shadow:0 4px 30px rgba(245,197,66,.9)}}
details.importwrap:not([open])>summary.importbtn.pulse{animation:ibPulse 1.6s ease-in-out infinite}
@media(prefers-reduced-motion:reduce){details.importwrap>summary.importbtn.pulse{animation:none}}
details.importwrap .body{padding:14px 2px 4px}

.hist{display:flex;gap:8px;flex-wrap:wrap}
.hist button{border-radius:999px}
.hist button.on{background:linear-gradient(180deg,var(--gold2),var(--gold));color:#241a08;font-weight:700;border:none}
textarea{width:100%;line-height:1.5}
.searchbar{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0}
.searchbar input{flex:1;min-width:150px}
.ringwrap{display:flex;gap:16px;align-items:center;flex-wrap:wrap}
.err{color:var(--red);font-size:14px;min-height:20px}
.ok{color:var(--green)}

.hero{position:relative;border:1px solid var(--line2);border-radius:20px;padding:20px;margin:12px 0;overflow:hidden;
 background:radial-gradient(560px 260px at 12% -40px,rgba(245,197,66,.28),transparent 65%),radial-gradient(420px 220px at 95% 0,rgba(121,192,255,.14),transparent 60%),linear-gradient(160deg,#2e2113,#1c140b 70%);box-shadow:var(--shadow)}
.hero .snap{position:absolute;top:14px;right:14px;max-width:46%}
.hero .snap select{width:100%;min-height:36px;padding:6px 10px;font-size:13px}
.hero-main{display:flex;gap:20px;align-items:center;flex-wrap:wrap}
.hero-th{text-align:center;min-width:118px}
.hero-th img{width:104px;height:104px;object-fit:contain;filter:drop-shadow(0 8px 18px rgba(0,0,0,.55))}
.hero-th b{display:block;font-size:26px;color:var(--gold);line-height:1.1}
.hero-mid{flex:1;min-width:220px}
.hero-tag{font-size:22px;font-weight:800;letter-spacing:.4px}
.hero-sub{color:var(--mut);font-size:13px;margin:4px 0 12px}
.hero-stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(104px,1fr));gap:10px}
.hero-stats .stat{background:rgba(0,0,0,.28)}
.ring{position:relative;width:118px;height:118px;flex:none}
.ring svg{transform:rotate(-90deg)}
.ring .rc{position:absolute;inset:0;display:flex;flex-direction:column;align-items:center;justify-content:center}
.ring .rc b{font-size:25px;color:var(--gold);line-height:1}
.ring .rc span{font-size:12px;color:var(--mut);margin-top:3px}
details.importbar{border:1px solid var(--line);border-radius:14px;background:linear-gradient(180deg,#261d13,#20180f);margin:12px 0;padding:0 16px}
details.importbar summary{cursor:pointer;padding:13px 0;font-weight:700;list-style:none}
details.importbar summary::-webkit-details-marker{display:none}
details.importbar .body{padding-bottom:16px}
.compgrid{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin-top:12px}
@media(max-width:760px){.compgrid{grid-template-columns:repeat(2,1fr)}}
.compcard{background:var(--card2);border:1px solid #3d2d18;border-radius:14px;padding:13px 14px}
.compcard .t{font-size:13px;color:var(--mut);display:flex;gap:6px;align-items:center;white-space:nowrap;overflow:hidden}
.compcard .p{font-size:27px;font-weight:800;color:var(--gold);line-height:1.25}
.compcard .bar{height:7px;margin-top:6px}
.herogrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(168px,1fr));gap:10px;margin-top:12px}
.herocard{background:var(--card2);border:1px solid #3d2d18;border-radius:14px;padding:13px;text-align:center}
.herocard img{width:62px;height:62px;object-fit:contain}
.herocard .hn{font-weight:700;margin:5px 0 2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.herocard .hl{color:var(--gold);font-weight:800}
.stickybar{position:sticky;top:0;z-index:40;background:rgba(18,16,13,.92);backdrop-filter:blur(6px);padding:10px 0;margin:0 0 4px}
.stickybar input{width:100%}
.sec-title{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.sec-title .badge{margin-left:auto}
@media(max-width:560px){.hero{padding:16px}.hero .snap{position:static;max-width:none;margin-bottom:12px}.hero-th img{width:82px;height:82px}}

/* ===== sidebar layout ===== */
.sidebar{display:none}
.mgrid{display:grid;grid-template-columns:1fr;gap:10px;margin-top:10px}
.mgrid .mcard{margin:0}
#viz,#villageBody{display:grid;grid-template-columns:1fr;gap:0}
#authView{display:grid;grid-template-columns:1fr;gap:14px;align-items:start}
#authView .card{margin:0}
@media(min-width:768px) and (max-width:1023px){.wrap{max-width:1020px}}
@media(min-width:1024px){
 .sidebar{display:flex;flex-direction:column;position:fixed;left:0;top:0;bottom:0;width:230px;z-index:60;
  background:linear-gradient(180deg,#211809,#150e06);border-right:1px solid var(--line);padding:22px 14px 16px;overflow-y:auto}
 .sidebar .logo{font-size:19px;font-weight:800;color:var(--gold);line-height:1.35;padding:2px 8px 16px;border-bottom:1px solid var(--line);margin-bottom:14px}
 .sidebar .logo small{display:block;font-size:12px;color:var(--mut);font-weight:400;margin-top:3px}
 .snav{display:flex;flex-direction:column;gap:5px}
 .snav button,.snav a{display:flex;align-items:center;gap:11px;width:100%;text-align:left;background:transparent;border:1px solid transparent;
  color:var(--txt);border-radius:12px;padding:12px 13px;font-size:15px;min-height:46px;cursor:pointer;text-decoration:none}
 .snav button:hover,.snav a:hover{background:rgba(245,197,66,.08);border-color:var(--line)}
 .snav button.on,.snav a.on{background:linear-gradient(90deg,rgba(245,197,66,.22),rgba(245,197,66,.06));border-color:var(--line2);color:var(--gold2);font-weight:700}
 .snav .ic{font-size:19px;width:24px;text-align:center;flex:none}
 .side-user{margin-top:auto;border-top:1px solid var(--line);padding-top:14px}
 .side-user .who{display:flex;gap:10px;align-items:center;padding:0 6px 10px}
 .side-user .avatar{width:42px;height:42px;font-size:19px}
 .side-user .row button{flex:1;padding:8px 4px;font-size:13px;min-height:38px}
 .wrap{max-width:1440px;margin:0 0 0 230px;padding:24px 30px 52px}
 .nav{display:none!important}
 #topMe{display:none}
 .topbar h1{font-size:21px}
 .grid{grid-template-columns:repeat(auto-fill,minmax(134px,1fr))}
 .mgrid{grid-template-columns:repeat(auto-fill,minmax(min(330px,100%),1fr))}
 #homeStats{display:grid;grid-template-columns:1fr 1fr;gap:14px;align-items:start}
 #homeStats .card{margin:0}
 #authView{grid-template-columns:1fr 1fr;max-width:980px}
 #viz,#villageBody{grid-template-columns:1fr 1fr;gap:14px;align-items:start}
 #viz .card,#villageBody .card{margin:0}
 #viz .vsec,#viz .plancard,#villageBody .vsec,#villageBody .plancard{grid-column:1/-1}
 .league-cols{display:grid;grid-template-columns:400px 1fr;gap:14px;align-items:start}
 .league-cols .card{margin:0}
 .stats{grid-template-columns:repeat(auto-fit,minmax(150px,1fr))}
}
</style></head><body><aside class="sidebar"><div class="logo">⚔️ 部落冲突<br>联盟管理<small>今朝Ace · 联盟后台</small></div><nav class="snav"><a href="./" class=""><span class="ic">🏠</span>首页</a><a href="village" class="on"><span class="ic">🏰</span>我的村庄</a><a href="league" class=""><span class="ic">⚔️</span>联赛报名</a></nav><div class="side-user" id="sideUser"><a class="chip" href="./">👋 登录入口</a></div></aside><script>fetch("api/me").then(r=>r.ok?r.json():null).then(d=>{if(!d)return;const u=d.user;document.getElementById("sideUser").innerHTML='<div class="who"><div class="avatar">'+(u.display_name||u.username||"?").slice(0,1)+'</div><div><b>'+(u.display_name||u.username)+'</b><div><span class="badge">'+u.role_cn+'</span></div></div></div>'}).catch(()=>{})</script><div class="wrap">
<div class="topbar"><span class="row" style="align-items:center"><button class="chip" style="min-height:42px;font-size:15px;font-weight:700" onclick="if(history.length>1)history.back();else location.href='./'">← 返回</button><h1>🏠 村庄管理</h1></span><span class="row"><a class="chip" href="./">🏠 首页</a><a class="chip" href="league">⚔️ 联赛</a></span></div>
<div class="hero">
 <div class="snap"><select id="snapSel" onchange="load(this.value)"></select></div>
 <div class="hero-main">
  <div class="hero-th"><span id="thIcon"></span><b id="th">-</b><span class="muted">大本营</span></div>
  <div class="hero-mid">
   <div class="hero-tag" id="tag">-</div>
   <div class="hero-sub" id="snapInfo">加载中…</div>
   <div class="hero-stats">
    <div class="stat"><b id="upCount">-</b><span>升级中</span></div>
    <div class="stat"><b id="soon" style="font-size:19px;line-height:36px">-</b><span>最快完成</span></div>
    <div class="stat"><b id="bh">-</b><span>夜世界大本营</span></div>
   </div>
  </div>
  <div class="ring" id="ring"></div>
 </div>
</div>
<details class="importbar importwrap" id="importWrap"><summary class="importbtn pulse" id="importBtn"><span class="ib-ic">📥</span><span class="ib-tx"><span class="ib-t">导入 / 更新村庄 JSON</span><span class="ib-s"><span class="ib-closed">点这里粘贴游戏导出的 JSON</span><span class="ib-open">粘贴后点「提交更新」· 点此收起</span></span></span><span class="ib-arrow">▾</span></summary>
<div class="body">
<p class="muted">登录后导入的数据归你自己；未登录需管理员解锁。</p>
<details class="importbar" open style="margin:10px 0"><summary>📖 导入教程（第一次导入先看这里）</summary><div class="body">
<ol style="margin:10px 0;padding-left:22px;line-height:1.9">
<li>游戏里点右上角<b>设置</b>（齿轮图标）</li>
<li>拉到最下面，点<b>「更多设置」</b><br><img loading="lazy" src="tutorial/step-more-settings.jpg" alt="设置页拉到最下面点更多设置" title="点击放大" style="width:100%;max-width:640px;border-radius:10px;border:1px solid var(--line);cursor:zoom-in;display:block;margin:6px 0" onclick="window.open(this.src,'_blank')"></li>
<li>找到<b>「数据导出」</b>，点「以JSON格式导出村庄数据」旁边的<b>「复制」</b><br><img loading="lazy" src="tutorial/step-export.jpg" alt="数据导出点复制" title="点击放大" style="width:100%;max-width:640px;border-radius:10px;border:1px solid var(--line);cursor:zoom-in;display:block;margin:6px 0" onclick="window.open(this.src,'_blank')"></li>
<li>回到本网站「我的村庄」，把复制的内容粘贴到下面的导入框，点<b>「提交更新」</b></li>
</ol>
<p class="muted">💡 每次安排好升级后重新导入一次，机器人提醒才准。导出数据只含村庄建筑/兵种等级，不含账号密码，放心导入。图片点一下可放大（需登录后查看）。</p>
</div></details>
<textarea id="jsonIn" rows="4" placeholder='粘贴 {"tag":"#...","buildings":[...]}'></textarea>
<div class="row" style="margin-top:8px"><button class="gold" onclick="importJson()">提交更新</button>
<input type="file" id="fileIn" accept=".json,.txt">
<button onclick="unlock()" id="unlockBtn">🔓 管理员解锁</button><span class="muted" id="msg"></span></div>
</div></details>
<div class="stickybar"><input id="vSearch" placeholder="🔍 搜索建筑 / 兵种 / 法术…" oninput="filterVillage(this.value)"></div>
<div id="viz"></div>
<p class="muted" style="text-align:center;margin:18px 0">游戏图标素材来源：<a href="https://assets.clashk.ing" target="_blank" rel="noopener">ClashKing Assets</a>（assets.clashk.ing）</p>
</div>
<script>
const GD={"1000000":["兵营","Army Camp",14,"军队","home"],"1000001":["大本营","Town Hall",19,"大本营","home"],"1000002":["圣水收集器","Elixir Collector",18,"资源","home"],"1000003":["圣水瓶","Elixir Storage",20,"资源","home"],"1000004":["金矿","Gold Mine",18,"资源","home"],"1000005":["金库","Gold Storage",20,"资源","home"],"1000006":["训练营","Barracks",19,"军队","home"],"1000007":["实验室","Laboratory",17,"军队","home"],"1000008":["加农炮","Cannon",21,"防御","home"],"1000009":["箭塔","Archer Tower",21,"防御","home"],"1000010":["城墙","Wall",20,"城墙","home"],"1000011":["法师塔","Wizard Tower",17,"防御","home"],"1000012":["防空火箭","Air Defense",17,"防御","home"],"1000013":["迫击炮","Mortar",18,"防御","home"],"1000014":["部落城堡","Clan Castle",15,"军队","home"],"1000015":["建筑工人小屋","Builder's Hut",9,"工人","home"],"1000019":["隐藏电磁塔","Hidden Tesla",18,"防御","home"],"1000020":["法术工厂","Spell Factory",10,"军队","home"],"1000021":["连弩","X-Bow",14,"防御","home"],"1000023":["黑油钻井","Dark Elixir Drill",12,"资源","home"],"1000024":["黑油罐","Dark Elixir Storage",14,"资源","home"],"1000026":["黑训练营","Dark Barracks",13,"军队","home"],"1000027":["地狱塔","Inferno Tower",12,"防御","home"],"1000028":["空气炮","Air Sweeper",7,"防御","home"],"1000029":["黑法术工厂","Dark Spell Factory",8,"军队","home"],"1000031":["天鹰火炮","Eagle Artillery",7,"防御","home"],"1000032":["炸弹塔","Bomb Tower",13,"防御","home"],"1000033":["城墙","Wall",10,"城墙","builderBase"],"1000034":["建筑大师大本营","Builder Hall",10,"大本营","builderBase"],"1000035":["圣水收集器","Elixir Collector",10,"资源","builderBase"],"1000036":["圣水瓶","Elixir Storage",10,"资源","builderBase"],"1000037":["金矿","Gold Mine",10,"资源","builderBase"],"1000038":["金库","Gold Storage",10,"资源","builderBase"],"1000039":["钟楼","Clock Tower",10,"资源","builderBase"],"1000040":["夜世界训练营","Builder Barracks",12,"军队","builderBase"],"1000041":["双管加农炮","Double Cannon",10,"防御","builderBase"],"1000042":["兵营","Army Camp",1,"军队","builderBase"],"1000043":["隐藏电磁塔","Hidden Tesla",10,"防御","builderBase"],"1000044":["加农炮","Cannon",10,"防御","builderBase"],"1000045":["多管迫击炮","Multi Mortar",10,"防御","builderBase"],"1000046":["星空实验室","Star Laboratory",10,"军队","builderBase"],"1000047":["B.O.T.O’s Shack","B.O.T.O’s Shack",1,"工人","builderBase"],"1000048":["箭塔","Archer Tower",10,"防御","builderBase"],"1000049":["增援兵营","Reinforcement Camp",1,"军队","builderBase"],"1000050":["烟花炮","Firecrackers",10,"防御","builderBase"],"1000051":["守卫哨所","Guard Post",10,"军队","builderBase"],"1000052":["超级电磁塔","Mega Tesla",10,"防御","builderBase"],"1000053":["战争机器","Battle Machine",1,"军队","builderBase"],"1000054":["Air Bombs","Air Bombs",10,"防御","builderBase"],"1000055":["粉碎机","Crusher",10,"防御","builderBase"],"1000056":["熔岩火炮","Roaster",10,"防御","builderBase"],"1000057":["巨型加农炮","Giant Cannon",10,"防御","builderBase"],"1000058":["宝石矿井","Gem Mine",10,"资源","builderBase"],"1000059":["攻城机器工坊","Workshop",9,"军队","home"],"1000063":["熔岩发射器","Lava Launcher",10,"防御","builderBase"],"1000064":["B.O.B小屋","B.O.B's Hut",1,"工人","home"],"1000065":["B.O.B控制台","B.O.B Control",5,"资源","builderBase"],"1000067":["投石炮","Scattershot",7,"防御","home"],"1000068":["战宠小屋","Pet House",12,"军队","home"],"1000070":["铁匠铺","Blacksmith",10,"军队","home"],"1000071":["英雄殿堂","Hero Hall",13,"军队","home"],"1000072":["法术塔","Spell Tower",4,"防御","home"],"1000077":["巨石碑","Monolith",5,"防御","home"],"1000078":["O.T.T.O前哨站","O.T.T.O's Outpost",10,"大本营","builderBase"],"1000079":["多重齿轮塔","Multi-Gear Tower",4,"防御","home"],"1000080":["战宠直升机","Battle Copter",1,"军队","builderBase"],"1000081":["连弩","X-Bow",5,"防御","builderBase"],"1000082":["治疗小屋","Healing Hut",6,"军队","builderBase"],"1000084":["多重箭塔","Multi-Archer Tower",5,"防御","home"],"1000085":["跳弹加农炮","Ricochet Cannon",5,"防御","home"],"1000086":["复仇塔","Revenge Tower",2,"防御","home"],"1000089":["火焰喷射塔","Firespitter",3,"防御","home"],"1000093":["助手小屋","Helper Hut",1,"助手","home"],"1000097":["合成防御工坊","Crafting Station",1,"防御","home"],"1000102":["超级法师塔","Super Wizard Tower",2,"防御","home"],"1000105":["守护者神殿","Guardian Shrine",1,"军队","home"],"1000106":["小队训练营","Squad Barracks",12,"军队","home"],"1000107":["尖刺塔","Spiky Tower",2,"防御","home"],"1000108":["爆竹塔","Firecracker Tower",2,"防御","home"],"12000000":["炸弹","Bomb",14,"陷阱","home"],"12000001":["弹簧陷阱","Spring Trap",14,"陷阱","home"],"12000005":["空中炸弹","Air Bomb",14,"陷阱","home"],"12000002":["巨型炸弹","Giant Bomb",12,"陷阱","home"],"12000006":["追踪空雷","Seeking Air Mine",8,"陷阱","home"],"12000008":["骷髅陷阱","Skeleton Trap",6,"陷阱","home"],"12000016":["龙卷风陷阱","Tornado Trap",3,"陷阱","home"],"12000020":["超级炸弹","Giga Bomb",4,"陷阱","home"],"12000011":["推力陷阱","Push Trap",10,"陷阱","builderBase"],"12000013":["地雷","Mine",10,"陷阱","builderBase"],"12000010":["弹簧陷阱","Spring Trap",5,"陷阱","builderBase"],"12000014":["超级地雷","Mega Mine",10,"陷阱","builderBase"],"4000000":["野蛮人","Barbarian",14,"兵种","home"],"4000001":["弓箭手","Archer",15,"兵种","home"],"4000002":["哥布林","Goblin",11,"兵种","home"],"4000003":["巨人","Giant",15,"兵种","home"],"4000004":["炸弹人","Wall Breaker",15,"兵种","home"],"4000005":["气球兵","Balloon",14,"兵种","home"],"4000006":["法师","Wizard",15,"兵种","home"],"4000007":["天使","Healer",12,"兵种","home"],"4000008":["飞龙","Dragon",14,"兵种","home"],"4000009":["皮卡超人","P.E.K.K.A",14,"兵种","home"],"4000010":["亡灵","Minion",15,"兵种","home"],"4000011":["野猪骑士","Hog Rider",16,"兵种","home"],"4000012":["瓦基丽武神","Valkyrie",13,"兵种","home"],"4000013":["戈仑石人","Golem",16,"兵种","home"],"4000015":["女巫","Witch",9,"兵种","home"],"4000017":["熔岩猎犬","Lava Hound",9,"兵种","home"],"4000022":["巨石投手","Bowler",11,"兵种","home"],"4000023":["飞龙宝宝","Baby Dragon",13,"兵种","home"],"4000024":["掘地矿工","Miner",13,"兵种","home"],"4000026":["超级野蛮人","Super Barbarian",10,"兵种","home"],"4000027":["超级弓箭手","Super Archer",11,"兵种","home"],"4000028":["超级炸弹人","Super Wall Breaker",11,"兵种","home"],"4000029":["超级巨人","Super Giant",11,"兵种","home"],"4000030":["冰雪法师","Ice Wizard",13,"兵种","home"],"4000031":["狂暴野蛮人","Raged Barbarian",20,"兵种","builderBase"],"4000032":["隐秘弓箭手","Sneaky Archer",20,"兵种","builderBase"],"4000033":["异变亡灵","Beta Minion",18,"兵种","builderBase"],"4000034":["拳击巨人","Boxer Giant",18,"兵种","builderBase"],"4000035":["炸弹兵","Bomber",16,"兵种","builderBase"],"4000036":["超级皮卡","Power P.E.K.K.A",8,"兵种","builderBase"],"4000037":["加农炮战车","Cannon Cart",14,"兵种","builderBase"],"4000038":["骷髅气球","Drop Ship",10,"兵种","builderBase"],"4000041":["飞龙宝宝","Baby Dragon",16,"兵种","builderBase"],"4000042":["暗夜女巫","Night Witch",12,"兵种","builderBase"],"4000045":["Battle Ram","Battle Ram",13,"兵种","home"],"4000047":["Royal Ghost","Royal Ghost",13,"兵种","home"],"4000048":["Pumpkin Barbarian","Pumpkin Barbarian",13,"兵种","home"],"4000050":["Giant Skeleton","Giant Skeleton",13,"兵种","home"],"4000051":["攻城车","Wall Wrecker",6,"攻城机器","home"],"4000052":["攻城飞艇","Battle Blimp",6,"攻城机器","home"],"4000053":["雪怪","Yeti",9,"兵种","home"],"4000055":["隐秘哥布林","Sneaky Goblin",7,"兵种","home"],"4000056":["超级矿工","Super Miner",13,"兵种","home"],"4000057":["火箭气球","Rocket Balloon",10,"兵种","home"],"4000058":["冰雪戈仑","Ice Golem",9,"兵种","home"],"4000059":["雷电飞龙","Electro Dragon",10,"兵种","home"],"4000061":["Skeleton Barrel","Skeleton Barrel",13,"兵种","home"],"4000062":["攻城气球","Stone Slammer",6,"攻城机器","home"],"4000063":["地狱飞龙","Inferno Dragon",13,"兵种","home"],"4000064":["超级瓦基丽","Super Valkyrie",13,"兵种","home"],"4000065":["龙骑士","Dragon Rider",7,"兵种","home"],"4000066":["超级女巫","Super Witch",9,"兵种","home"],"4000067":["M.E.C.H.A","M.E.C.H.A",13,"兵种","home"],"4000070":["野猪滑翔机","Hog Glider",6,"兵种","builderBase"],"4000072":["Party Wizard","Party Wizard",13,"兵种","home"],"4000075":["攻城训练营","Siege Barracks",6,"攻城机器","home"],"4000076":["寒冰猎犬","寒冰猎犬",9,"兵种","home"],"4000080":["超级巨石投手","Super Bowler",11,"兵种","home"],"4000081":["超级飞龙","Super Dragon",12,"兵种","home"],"4000082":["猎手","Headhunter",5,"兵种","home"],"4000083":["超级法师","Super Wizard",11,"兵种","home"],"4000084":["超级亡灵","Super Minion",12,"兵种","home"],"4000087":["滚木发射车","Log Launcher",6,"攻城机器","home"],"4000091":["烈焰投石车","Flame Flinger",6,"攻城机器","home"],"4000092":["攻城钻车","Battle Drill",6,"攻城机器","home"],"4000094":["Ram Rider","Ram Rider",13,"兵种","home"],"4000095":["雷电泰坦","Electro Titan",6,"兵种","home"],"4000097":["守护者学徒","Apprentice Warden",4,"兵种","home"],"4000098":["超级野猪骑士","Super Hog Rider",13,"兵种","home"],"4000101":["Barcher","Barcher",13,"兵种","home"],"4000102":["Witch Golem","Witch Golem",13,"兵种","home"],"4000103":["Hog Wizard","Hog Wizard",13,"兵种","home"],"4000104":["Lavaloon","Lavaloon",13,"兵种","home"],"4000106":["电火法师","Electrofire Wizard",4,"兵种","builderBase"],"4000109":["废墟女巫","废墟女巫",5,"兵种","home"],"4000110":["根蔓骑士","Root Rider",5,"兵种","home"],"4000118":["C.O.O.K.I.E","C.O.O.K.I.E",13,"兵种","home"],"4000119":["Firecracker","Firecracker",13,"兵种","home"],"4000120":["Azure Dragon","Azure Dragon",13,"兵种","home"],"4000121":["Barbarian Kicker","Barbarian Kicker",13,"兵种","home"],"4000122":["Giant Thrower","Giant Thrower",13,"兵种","home"],"4000123":["德鲁伊","Druid",7,"兵种","home"],"4000125":["Broom Witch","Broom Witch",13,"兵种","home"],"4000130":["Ice Minion","Ice Minion",13,"兵种","home"],"4000132":["投掷手","Thrower",5,"兵种","home"],"4000135":["部队发射车","Troop Launcher",4,"攻城机器","home"],"4000136":["Debt Collector","Debt Collector",13,"兵种","home"],"4000142":["Snake Barrel","Snake Barrel",13,"兵种","home"],"4000147":["超级雪怪","Super Yeti",9,"兵种","home"],"4000150":["熔炉","Furnace",4,"兵种","home"],"4000156":["Giant Giant","Giant Giant",16,"兵种","home"],"4000157":["K.A.N.E","K.A.N.E",16,"兵种","home"],"4000158":["The Disarmer","The Disarmer",13,"兵种","home"],"4000159":["YEETer","YEETer",16,"兵种","home"],"4000167":["陨石戈仑","陨石戈仑",13,"兵种","home"],"4000177":["陨石戈仑","陨石戈仑",4,"兵种","home"],"4000185":["Elephant Rider","Elephant Rider",18,"兵种","home"],"4000188":["天空马车","Sky Wagon",4,"攻城机器","home"],"4000190":["Yeti Undertaker","Yeti Undertaker",18,"兵种","home"],"4000194":["Totem Thrower","Totem Thrower",18,"兵种","home"],"4000195":["Barch Squad","Barch Squad",3,"小队","home"],"4000196":["巨人法师小队","巨人法师小队",3,"小队","home"],"4000197":["炸弹人小队","炸弹人小队",3,"小队","home"],"4000198":["亡灵小队","亡灵小队",3,"小队","home"],"4000199":["气球兵小队","气球兵小队",3,"小队","home"],"4000200":["女巫戈仑小队","女巫戈仑小队",3,"小队","home"],"4000201":["野猪骑士小队","野猪骑士小队",3,"小队","home"],"4000202":["掘地矿工小队","掘地矿工小队",3,"小队","home"],"4000203":["天使小队","天使小队",3,"小队","home"],"4000204":["皮卡泰坦小队","皮卡泰坦小队",3,"小队","home"],"4000205":["Dragons Squad","Dragons Squad",3,"小队","home"],"4000206":["飞龙宝宝小队","飞龙宝宝小队",3,"小队","home"],"26000000":["雷电法术","Lightning Spell",14,"法术","home"],"26000001":["疗伤法术","Healing Spell",13,"法术","home"],"26000002":["狂暴法术","Rage Spell",7,"法术","home"],"26000003":["弹跳法术","Jump Spell",5,"法术","home"],"26000005":["冰冻法术","Freeze Spell",8,"法术","home"],"26000006":["Santa's Surprise","Santa's Surprise",13,"法术","home"],"26000009":["毒药法术","Poison Spell",13,"法术","home"],"26000010":["地震法术","Earthquake Spell",8,"法术","home"],"26000011":["急速法术","Haste Spell",8,"法术","home"],"26000016":["克隆法术","Clone Spell",9,"法术","home"],"26000017":["骷髅法术","Skeleton Spell",8,"法术","home"],"26000028":["蝙蝠法术","Bat Spell",9,"法术","home"],"26000035":["隐形法术","Invisibility Spell",4,"法术","home"],"26000053":["召回法术","Recall Spell",7,"法术","home"],"26000070":["藤蔓法术","Overgrowth Spell",5,"法术","home"],"26000073":["Bag of Frostmites","Bag of Frostmites",13,"法术","home"],"26000098":["复苏法术","Revive Spell",5,"法术","home"],"26000109":["冰块法术","Ice Block Spell",6,"法术","home"],"26000120":["图腾法术","Totem Spell",5,"法术","home"],"26000123":["愤怒法术","Angry Spell",4,"法术","home"],"26000153":["英雄法术","Heroic Spell",4,"法术","home"],"28000000":["野蛮人之王","Barbarian King",115,"英雄","home"],"28000001":["弓箭女皇","Archer Queen",115,"英雄","home"],"28000002":["大守护者","Grand Warden",90,"英雄","home"],"28000003":["战争机器","Battle Machine",35,"英雄","builderBase"],"28000004":["飞盾战神","Royal Champion",60,"英雄","home"],"28000005":["战宠直升机","Battle Copter",21,"英雄","builderBase"],"28000006":["亡灵王子","Minion Prince",100,"英雄","home"],"28000007":["巨龙公爵","Dragon Duke",30,"英雄","home"],"73000000":["莱希","L.A.S.S.I",15,"战宠","home"],"73000001":["大牦牛","Mighty Yak",15,"战宠","home"],"73000002":["雷电猫头鹰","Electro Owl",15,"战宠","home"],"73000003":["独角兽","Unicorn",15,"战宠","home"],"73000004":["凤凰","Phoenix",10,"战宠","home"],"73000007":["剧毒蜥蜴","Poison Lizard",15,"战宠","home"],"73000008":["掘地鼠","Diggy",15,"战宠","home"],"73000009":["冰霜蜥蜴","Frosty",15,"战宠","home"],"73000010":["灵狐","Spirit Fox",10,"战宠","home"],"73000011":["愤怒水母","Angry Jelly",15,"战宠","home"],"73000016":["喷嚏兽","Sneezy",10,"战宠","home"],"73000017":["贪婪乌鸦","Greedy Raven",10,"战宠","home"],"106000000":["野蛮人玩偶","Barbarian Puppet",18,"装备","home"],"106000001":["狂暴药水瓶","Rage Vial",18,"装备","home"],"106000002":["弓箭手玩偶","Archer Puppet",18,"装备","home"],"106000003":["隐形药水瓶","Invisibility Vial",18,"装备","home"],"106000004":["永恒法典","Eternal Tome",18,"装备","home"],"106000005":["生命宝石","Life Gem",18,"装备","home"],"106000006":["追踪盾牌","Seeking Shield",18,"装备","home"],"106000007":["皇家宝石","Royal Gem",18,"装备","home"],"106000008":["地震靴","Earthquake Boots",18,"装备","home"],"106000009":["野猪骑士玩偶","Hog Rider Puppet",18,"装备","home"],"106000010":["巨人拳套","Giant Gauntlet",27,"装备","home"],"106000011":["吸血胡须","Vampstache",18,"装备","home"],"106000012":["急速药水瓶","Haste Vial",18,"装备","home"],"106000013":["火箭长矛","Rocket Spear",27,"装备","home"],"106000014":["尖刺球","Spiky Ball",27,"装备","home"],"106000015":["冰冻箭矢","Frozen Arrow",27,"装备","home"],"106000016":["巨石箭矢","Monolith Arrow",27,"装备","home"],"106000017":["巨型箭矢","Giant Arrow",18,"装备","home"],"106000019":["英雄火炬","Heroic Torch",27,"装备","home"],"106000020":["天使玩偶","Healer Puppet",18,"装备","home"],"106000022":["火球","Fireball",27,"装备","home"],"106000024":["狂暴宝石","Rage Gem",18,"装备","home"],"106000032":["蛇形手镯","Snake Bracelet",27,"装备","home"],"106000034":["疗伤法典","Healing Tome",18,"装备","home"],"106000035":["暗黑皇冠","Dark Crown",27,"装备","home"],"106000039":["魔镜","Magic Mirror",27,"装备","home"],"106000040":["雷电靴","Electro Boots",27,"装备","home"],"106000041":["熔岩气球玩偶","Lavaloon Puppet",27,"装备","home"],"106000042":["随从玩偶","Henchmen Puppet",18,"装备","home"],"106000043":["暗黑宝珠","Dark Orb",18,"装备","home"],"106000044":["金属裤","Metal Pants",18,"装备","home"],"106000047":["高贵铁器","Noble Iron",18,"装备","home"],"106000048":["动作人偶","Action Figure",27,"装备","home"],"106000049":["流星法杖","Meteor Staff",27,"装备","home"],"106000050":["冰霜雪花","Frost Flake",27,"装备","home"],"106000051":["木马","Stick Horse",27,"装备","home"],"106000052":["火焰之心","Fire Heart",18,"装备","home"],"106000053":["火箭背包","Rocket Backpack",27,"装备","home"],"106000056":["眩晕炮","Stun Blaster",18,"装备","home"],"106000057":["火焰喷射器","Flame Blower",18,"装备","home"],"106000059":["雷电獠牙","Electro Fangs",18,"装备","home"],"106000060":["复仇牌组","Revenge Deck",27,"装备","home"],"106000061":["传送门吊坠","Portal Pendant",27,"装备","home"],"124000000":["建筑工人学徒","Builder's Apprentice",8,"助手","home"],"124000001":["实验室助手","Lab Assistant",12,"助手","home"],"124000002":["炼金术士","Alchemist",7,"助手","home"],"124000003":["勘探者","Prospector",0,"助手","home"],"161000000":["远程守护者","Longshot",5,"守护者","home"],"161000001":["重锤守护者","Smasher",10,"守护者","home"],"161000008":["伐木守护者","Logger",5,"守护者","home"]};
const GL={"1000000":[[60,200,"圣水"],[300,2000,"圣水"],[1800,10000,"圣水"],[7200,100000,"圣水"],[21600,250000,"圣水"],[43200,500000,"圣水"],[172800,1500000,"圣水"],[259200,2500000,"圣水"],[302400,4200000,"圣水"],[345600,4500000,"圣水"],[388800,7000000,"圣水"],[432000,8500000,"圣水"],[604800,14500000,"圣水"],[1123200,24000000,"圣水"]],"1000001":[[0,0,"金币"],[10,1000,"金币"],[1800,4000,"金币"],[10800,25000,"金币"],[21600,150000,"金币"],[43200,500000,"金币"],[64800,1000000,"金币"],[86400,2000000,"金币"],[172800,2500000,"金币"],[259200,3500000,"金币"],[432000,4000000,"金币"],[518400,6000000,"金币"],[561600,9000000,"金币"],[604800,11500000,"金币"],[648000,13000000,"金币"],[734400,15000000,"金币"],[820800,16000000,"金币"],[864000,20000000,"金币"],[1123200,27000000,"金币"]],"1000002":[[5,150,"金币"],[15,300,"金币"],[60,700,"金币"],[120,1400,"金币"],[300,3000,"金币"],[900,7000,"金币"],[1800,14000,"金币"],[3600,28000,"金币"],[5400,56000,"金币"],[7200,75000,"金币"],[10800,85000,"金币"],[14400,170000,"金币"],[18000,400000,"金币"],[21600,800000,"金币"],[36000,1200000,"金币"],[86400,2000000,"金币"],[172800,4200000,"金币"],[259200,8500000,"金币"]],"1000003":[[10,300,"金币"],[120,750,"金币"],[300,1500,"金币"],[900,3000,"金币"],[1800,6000,"金币"],[3600,12000,"金币"],[7200,25000,"金币"],[10800,50000,"金币"],[14400,100000,"金币"],[18000,250000,"金币"],[21600,500000,"金币"],[43200,1000000,"金币"],[64800,1800000,"金币"],[86400,2800000,"金币"],[172800,3000000,"金币"],[259200,4000000,"金币"],[345600,5500000,"金币"],[367200,8500000,"金币"],[648000,12500000,"金币"],[950400,18000000,"金币"]],"1000004":[[5,150,"圣水"],[15,300,"圣水"],[60,700,"圣水"],[120,1400,"圣水"],[300,3000,"圣水"],[900,7000,"圣水"],[1800,14000,"圣水"],[3600,28000,"圣水"],[5400,56000,"圣水"],[7200,75000,"圣水"],[10800,85000,"圣水"],[14400,170000,"圣水"],[18000,400000,"圣水"],[21600,800000,"圣水"],[36000,1200000,"圣水"],[86400,2000000,"圣水"],[172800,4200000,"圣水"],[259200,8500000,"圣水"]],"1000005":[[10,300,"圣水"],[120,750,"圣水"],[300,1500,"圣水"],[900,3000,"圣水"],[1800,6000,"圣水"],[3600,12000,"圣水"],[7200,25000,"圣水"],[10800,50000,"圣水"],[14400,100000,"圣水"],[18000,250000,"圣水"],[21600,500000,"圣水"],[43200,1000000,"圣水"],[64800,1800000,"圣水"],[86400,2800000,"圣水"],[172800,3000000,"圣水"],[259200,4000000,"圣水"],[345600,5500000,"圣水"],[367200,8500000,"圣水"],[648000,12500000,"圣水"],[950400,18000000,"圣水"]],"1000006":[[10,100,"圣水"],[15,500,"圣水"],[120,2500,"圣水"],[1800,5000,"圣水"],[7200,20000,"圣水"],[14400,120000,"圣水"],[21600,270000,"圣水"],[43200,600000,"圣水"],[86400,1000000,"圣水"],[129600,1400000,"圣水"],[172800,2600000,"圣水"],[345600,3700000,"圣水"],[432000,5500000,"圣水"],[518400,7000000,"圣水"],[604800,9000000,"圣水"],[648000,11000000,"圣水"],[691200,12600000,"圣水"],[777600,15000000,"圣水"],[907200,18000000,"圣水"]],"1000007":[[60,5000,"圣水"],[1800,25000,"圣水"],[7200,50000,"圣水"],[14400,100000,"圣水"],[28800,200000,"圣水"],[57600,400000,"圣水"],[86400,800000,"圣水"],[151200,1300000,"圣水"],[237600,2100000,"圣水"],[345600,3800000,"圣水"],[518400,5500000,"圣水"],[604800,8100000,"圣水"],[691200,10800000,"圣水"],[777600,13000000,"圣水"],[864000,17000000,"圣水"],[1166400,25000000,"圣水"],[1296000,30500000,"圣水"]],"1000008":[[5,250,"金币"],[30,1000,"金币"],[120,4000,"金币"],[1200,16000,"金币"],[1800,50000,"金币"],[3600,60000,"金币"],[7200,100000,"金币"],[10800,160000,"金币"],[12600,250000,"金币"],[14400,330000,"金币"],[16200,500000,"金币"],[18000,600000,"金币"],[21600,660000,"金币"],[28800,1000000,"金币"],[36000,1200000,"金币"],[39600,1300000,"金币"],[43200,1500000,"金币"],[57600,1800000,"金币"],[72000,2000000,"金币"],[86400,2600000,"金币"],[129600,3000000,"金币"]],"1000009":[[15,1000,"金币"],[120,2000,"金币"],[1200,5000,"金币"],[3600,20000,"金币"],[5400,70000,"金币"],[7200,80000,"金币"],[10800,150000,"金币"],[14400,200000,"金币"],[18000,400000,"金币"],[21600,460000,"金币"],[25200,600000,"金币"],[28800,700000,"金币"],[36000,1000000,"金币"],[39600,1100000,"金币"],[43200,1300000,"金币"],[57600,1600000,"金币"],[72000,1800000,"金币"],[86400,2000000,"金币"],[108000,2200000,"金币"],[129600,3000000,"金币"],[172800,4000000,"金币"]],"1000010":[[0,0,"金币"],[0,1000,"金币"],[0,5000,"金币"],[0,10000,"金币"],[0,20000,"金币"],[0,30000,"金币"],[0,50000,"金币"],[0,75000,"金币"],[0,100000,"金币"],[0,200000,"金币"],[0,500000,"金币"],[0,1000000,"金币"],[0,1500000,"金币"],[0,2000000,"金币"],[0,3000000,"金币"],[0,4000000,"金币"],[0,5000000,"金币"],[0,6000000,"金币"],[0,8000000,"金币"],[0,10000000,"金币"]],"1000011":[[3600,100000,"金币"],[5400,150000,"金币"],[14400,250000,"金币"],[28800,400000,"金币"],[36000,550000,"金币"],[43200,660000,"金币"],[64800,1000000,"金币"],[72000,1100000,"金币"],[86400,1300000,"金币"],[108000,2000000,"金币"],[129600,2100000,"金币"],[151200,2600000,"金币"],[172800,2800000,"金币"],[216000,3800000,"金币"],[345600,5500000,"金币"],[388800,8000000,"金币"],[432000,12000000,"金币"]],"1000012":[[3600,22000,"金币"],[7200,90000,"金币"],[21600,210000,"金币"],[43200,500000,"金币"],[64800,800000,"金币"],[86400,1000000,"金币"],[172800,1750000,"金币"],[216000,2300000,"金币"],[259200,3400000,"金币"],[280800,3800000,"金币"],[302400,4000000,"金币"],[345600,5000000,"金币"],[432000,8000000,"金币"],[475200,8500000,"金币"],[604800,13500000,"金币"],[864000,18500000,"金币"],[1209600,28500000,"金币"]],"1000013":[[1800,5000,"金币"],[3600,25000,"金币"],[7200,90000,"金币"],[10800,180000,"金币"],[21600,300000,"金币"],[28800,500000,"金币"],[43200,900000,"金币"],[64800,1200000,"金币"],[72000,1600000,"金币"],[86400,1800000,"金币"],[108000,2000000,"金币"],[129600,2200000,"金币"],[172800,2800000,"金币"],[194400,3400000,"金币"],[259200,5000000,"金币"],[345600,7000000,"金币"],[367200,8500000,"金币"],[734400,15500000,"金币"]],"1000014":[[0,10000,"圣水"],[7200,50000,"圣水"],[43200,600000,"圣水"],[86400,1200000,"圣水"],[129600,2000000,"圣水"],[172800,3000000,"圣水"],[259200,5000000,"圣水"],[345600,5000000,"圣水"],[518400,8000000,"圣水"],[604800,10000000,"圣水"],[691200,12000000,"圣水"],[777600,14500000,"圣水"],[864000,17500000,"圣水"],[1123200,25500000,"圣水"],[1382400,31500000,"圣水"]],"1000015":[[0,0,"金币"],[172800,3000000,"金币"],[216000,3400000,"金币"],[302400,5000000,"金币"],[345600,5500000,"金币"],[388800,7000000,"金币"],[604800,13500000,"金币"],[950400,20000000,"金币"],[1209600,26000000,"金币"]],"1000019":[[7200,250000,"金币"],[10800,350000,"金币"],[14400,500000,"金币"],[21600,600000,"金币"],[43200,800000,"金币"],[86400,1200000,"金币"],[108000,1400000,"金币"],[129600,1600000,"金币"],[151200,2100000,"金币"],[172800,2500000,"金币"],[194400,2800000,"金币"],[216000,3000000,"金币"],[259200,4400000,"金币"],[345600,6500000,"金币"],[367200,7000000,"金币"],[604800,13500000,"金币"],[777600,16500000,"金币"],[1209600,27500000,"金币"]],"1000020":[[21600,150000,"圣水"],[43200,300000,"圣水"],[86400,600000,"圣水"],[172800,1200000,"圣水"],[259200,2000000,"圣水"],[432000,3500000,"圣水"],[604800,9000000,"圣水"],[691200,14000000,"圣水"],[777600,16000000,"圣水"],[907200,18500000,"圣水"]],"1000021":[[43200,1000000,"金币"],[86400,1200000,"金币"],[172800,2400000,"金币"],[216000,2500000,"金币"],[259200,3900000,"金币"],[280800,4300000,"金币"],[302400,4600000,"金币"],[324000,5500000,"金币"],[345600,7000000,"金币"],[388800,8000000,"金币"],[432000,8500000,"金币"],[604800,13000000,"金币"],[864000,18500000,"金币"],[1209600,28000000,"金币"]],"1000023":[[14400,180000,"圣水"],[21600,270000,"圣水"],[43200,540000,"圣水"],[64800,900000,"圣水"],[86400,1200000,"圣水"],[129600,1800000,"圣水"],[151200,2100000,"圣水"],[172800,2400000,"圣水"],[194400,3000000,"圣水"],[216000,4400000,"圣水"],[432000,8000000,"圣水"],[561600,12500000,"圣水"]],"1000024":[[28800,250000,"圣水"],[57600,500000,"圣水"],[86400,1000000,"圣水"],[129600,1500000,"圣水"],[144000,2000000,"圣水"],[172800,2400000,"圣水"],[216000,3200000,"圣水"],[237600,3800000,"圣水"],[302400,4800000,"圣水"],[324000,6000000,"圣水"],[345600,8000000,"圣水"],[604800,15000000,"圣水"],[864000,20000000,"圣水"],[1123200,24000000,"圣水"]],"1000026":[[28800,200000,"圣水"],[86400,600000,"圣水"],[129600,1000000,"圣水"],[172800,1600000,"圣水"],[216000,2200000,"圣水"],[259200,2900000,"圣水"],[432000,4000000,"圣水"],[518400,6000000,"圣水"],[604800,7200000,"圣水"],[648000,10000000,"圣水"],[691200,12000000,"圣水"],[777600,14000000,"圣水"],[864000,15500000,"圣水"]],"1000027":[[43200,1000000,"金币"],[86400,1200000,"金币"],[172800,2400000,"金币"],[216000,3400000,"金币"],[259200,4000000,"金币"],[280800,4500000,"金币"],[302400,5500000,"金币"],[432000,8000000,"金币"],[475200,8500000,"金币"],[604800,11000000,"金币"],[626400,13500000,"金币"],[907200,20000000,"金币"]],"1000028":[[14400,200000,"金币"],[21600,300000,"金币"],[28800,450000,"金币"],[43200,800000,"金币"],[86400,1200000,"金币"],[172800,1900000,"金币"],[259200,3400000,"金币"]],"1000029":[[21600,130000,"圣水"],[43200,260000,"圣水"],[172800,600000,"圣水"],[259200,1200000,"圣水"],[432000,2500000,"圣水"],[518400,4000000,"圣水"],[604800,11000000,"圣水"],[864000,18000000,"圣水"]],"1000031":[[345600,5000000,"金币"],[432000,6000000,"金币"],[518400,9000000,"金币"],[561600,10000000,"金币"],[604800,12000000,"金币"],[691200,13000000,"金币"],[777600,14000000,"金币"]],"1000032":[[43200,700000,"金币"],[64800,1000000,"金币"],[86400,1300000,"金币"],[129600,1800000,"金币"],[151200,1900000,"金币"],[172800,2000000,"金币"],[216000,3300000,"金币"],[237600,3600000,"金币"],[302400,5000000,"金币"],[324000,5500000,"金币"],[345600,7000000,"金币"],[604800,13500000,"金币"],[777600,16500000,"金币"]],"1000033":[[0,0,"夜世界金币"],[0,2000,"夜世界金币"],[0,10000,"夜世界金币"],[0,50000,"夜世界金币"],[0,150000,"夜世界金币"],[0,240000,"夜世界金币"],[0,400000,"夜世界金币"],[0,600000,"夜世界金币"],[0,800000,"夜世界金币"],[0,1000000,"夜世界金币"]],"1000034":[[0,0,"夜世界金币"],[5,3500,"夜世界金币"],[3600,30000,"夜世界金币"],[86400,200000,"夜世界金币"],[172800,400000,"夜世界金币"],[259200,1200000,"夜世界金币"],[345600,1800000,"夜世界金币"],[432000,2800000,"夜世界金币"],[518400,3800000,"夜世界金币"],[604800,4800000,"夜世界金币"]],"1000035":[[600,1000,"夜世界金币"],[1200,5000,"夜世界金币"],[2400,10000,"夜世界金币"],[7200,30000,"夜世界金币"],[21600,60000,"夜世界金币"],[86400,100000,"夜世界金币"],[129600,200000,"夜世界金币"],[172800,300000,"夜世界金币"],[216000,400000,"夜世界金币"],[259200,800000,"夜世界金币"]],"1000036":[[1800,20000,"夜世界金币"],[3600,80000,"夜世界金币"],[10800,200000,"夜世界金币"],[21600,300000,"夜世界金币"],[43200,600000,"夜世界金币"],[86400,1000000,"夜世界金币"],[172800,1500000,"夜世界金币"],[259200,2000000,"夜世界金币"],[345600,2500000,"夜世界金币"],[432000,3200000,"夜世界金币"]],"1000037":[[600,1000,"夜世界圣水"],[1200,5000,"夜世界圣水"],[2400,10000,"夜世界圣水"],[7200,30000,"夜世界圣水"],[21600,60000,"夜世界圣水"],[86400,100000,"夜世界圣水"],[129600,200000,"夜世界圣水"],[172800,300000,"夜世界圣水"],[216000,400000,"夜世界圣水"],[259200,800000,"夜世界圣水"]],"1000038":[[1800,20000,"夜世界圣水"],[3600,80000,"夜世界圣水"],[10800,200000,"夜世界圣水"],[21600,300000,"夜世界圣水"],[43200,600000,"夜世界圣水"],[86400,1000000,"夜世界圣水"],[172800,1500000,"夜世界圣水"],[259200,2000000,"夜世界圣水"],[345600,2500000,"夜世界圣水"],[432000,3200000,"夜世界圣水"]],"1000039":[[7200,150000,"夜世界金币"],[10800,180000,"夜世界金币"],[14400,220000,"夜世界金币"],[21600,300000,"夜世界金币"],[43200,700000,"夜世界金币"],[86400,1200000,"夜世界金币"],[172800,1700000,"夜世界金币"],[259200,2200000,"夜世界金币"],[345600,2700000,"夜世界金币"],[432000,3700000,"夜世界金币"]],"1000040":[[0,1000,"夜世界圣水"],[60,4000,"夜世界圣水"],[600,10000,"夜世界圣水"],[1800,25000,"夜世界圣水"],[10800,100000,"夜世界圣水"],[21600,150000,"夜世界圣水"],[32400,300000,"夜世界圣水"],[86400,500000,"夜世界圣水"],[172800,1000000,"夜世界圣水"],[259200,1500000,"夜世界圣水"],[345600,2000000,"夜世界圣水"],[432000,3000000,"夜世界圣水"]],"1000041":[[600,20000,"夜世界金币"],[3600,50000,"夜世界金币"],[10800,80000,"夜世界金币"],[43200,300000,"夜世界金币"],[86400,900000,"夜世界金币"],[172800,1400000,"夜世界金币"],[345600,2200000,"夜世界金币"],[518400,3200000,"夜世界金币"],[691200,4200000,"夜世界金币"],[864000,5200000,"夜世界金币"]],"1000042":[[0,0,"夜世界圣水"]],"1000043":[[1800,50000,"夜世界金币"],[10800,100000,"夜世界金币"],[18000,150000,"夜世界金币"],[36000,280000,"夜世界金币"],[86400,700000,"夜世界金币"],[172800,1300000,"夜世界金币"],[345600,2100000,"夜世界金币"],[518400,3100000,"夜世界金币"],[691200,4100000,"夜世界金币"],[864000,5100000,"夜世界金币"]],"1000044":[[60,10000,"夜世界金币"],[300,20000,"夜世界金币"],[7200,50000,"夜世界金币"],[28800,200000,"夜世界金币"],[86400,600000,"夜世界金币"],[172800,1000000,"夜世界金币"],[345600,1800000,"夜世界金币"],[518400,2500000,"夜世界金币"],[691200,3300000,"夜世界金币"],[777600,4500000,"夜世界金币"]],"1000045":[[28800,600000,"夜世界金币"],[43200,700000,"夜世界金币"],[86400,800000,"夜世界金币"],[172800,1000000,"夜世界金币"],[259200,1200000,"夜世界金币"],[432000,1600000,"夜世界金币"],[604800,2500000,"夜世界金币"],[777600,3500000,"夜世界金币"],[950400,4500000,"夜世界金币"],[1036800,5500000,"夜世界金币"]],"1000046":[[0,1000,"夜世界圣水"],[600,15000,"夜世界圣水"],[1800,50000,"夜世界圣水"],[28800,300000,"夜世界圣水"],[43200,700000,"夜世界圣水"],[172800,1000000,"夜世界圣水"],[345600,2000000,"夜世界圣水"],[518400,3000000,"夜世界圣水"],[691200,4000000,"夜世界圣水"],[864000,5000000,"夜世界圣水"]],"1000047":[[0,1000,"Gems"]],"1000048":[[300,12000,"夜世界金币"],[900,30000,"夜世界金币"],[7200,60000,"夜世界金币"],[28800,250000,"夜世界金币"],[86400,800000,"夜世界金币"],[172800,1200000,"夜世界金币"],[345600,2000000,"夜世界金币"],[518400,2800000,"夜世界金币"],[691200,3600000,"夜世界金币"],[777600,4600000,"夜世界金币"]],"1000049":[[0,1500000,"夜世界圣水"]],"1000050":[[900,40000,"夜世界金币"],[7200,80000,"夜世界金币"],[14400,120000,"夜世界金币"],[43200,300000,"夜世界金币"],[86400,800000,"夜世界金币"],[172800,1200000,"夜世界金币"],[345600,2000000,"夜世界金币"],[518400,3000000,"夜世界金币"],[691200,4000000,"夜世界金币"],[777600,5000000,"夜世界金币"]],"1000051":[[14400,200000,"夜世界金币"],[28800,240000,"夜世界金币"],[43200,280000,"夜世界金币"],[86400,320000,"夜世界金币"],[172800,1000000,"夜世界金币"],[345600,1400000,"夜世界金币"],[518400,2300000,"夜世界金币"],[691200,3200000,"夜世界金币"],[864000,4100000,"夜世界金币"],[1036800,5100000,"夜世界金币"]],"1000052":[[172800,3000000,"夜世界金币"],[259200,3100000,"夜世界金币"],[345600,3200000,"夜世界金币"],[432000,3300000,"夜世界金币"],[518400,3400000,"夜世界金币"],[604800,3600000,"夜世界金币"],[691200,3800000,"夜世界金币"],[864000,4000000,"夜世界金币"],[950400,4800000,"夜世界金币"],[1036800,5800000,"夜世界金币"]],"1000053":[[43200,900000,"夜世界圣水"]],"1000054":[[21600,300000,"夜世界金币"],[43200,320000,"夜世界金币"],[86400,340000,"夜世界金币"],[172800,360000,"夜世界金币"],[259200,1200000,"夜世界金币"],[432000,1500000,"夜世界金币"],[604800,2400000,"夜世界金币"],[691200,3400000,"夜世界金币"],[864000,4400000,"夜世界金币"],[1036800,5400000,"夜世界金币"]],"1000055":[[7200,120000,"夜世界金币"],[18000,180000,"夜世界金币"],[43200,220000,"夜世界金币"],[86400,350000,"夜世界金币"],[172800,1200000,"夜世界金币"],[345600,1500000,"夜世界金币"],[518400,2400000,"夜世界金币"],[691200,3400000,"夜世界金币"],[864000,4400000,"夜世界金币"],[1036800,5400000,"夜世界金币"]],"1000056":[[86400,1000000,"夜世界金币"],[172800,1200000,"夜世界金币"],[259200,1400000,"夜世界金币"],[345600,1500000,"夜世界金币"],[432000,1600000,"夜世界金币"],[518400,1700000,"夜世界金币"],[691200,2600000,"夜世界金币"],[864000,3600000,"夜世界金币"],[950400,4600000,"夜世界金币"],[1036800,5600000,"夜世界金币"]],"1000057":[[86400,2000000,"夜世界金币"],[172800,2100000,"夜世界金币"],[259200,2200000,"夜世界金币"],[345600,2300000,"夜世界金币"],[432000,2400000,"夜世界金币"],[518400,2500000,"夜世界金币"],[691200,2700000,"夜世界金币"],[864000,3800000,"夜世界金币"],[950400,4700000,"夜世界金币"],[1036800,5700000,"夜世界金币"]],"1000058":[[3600,120000,"夜世界圣水"],[7200,180000,"夜世界圣水"],[21600,240000,"夜世界圣水"],[28800,450000,"夜世界圣水"],[43200,1000000,"夜世界圣水"],[86400,1500000,"夜世界圣水"],[172800,2500000,"夜世界圣水"],[345600,3500000,"夜世界圣水"],[518400,4500000,"夜世界圣水"],[691200,5500000,"夜世界圣水"]],"1000059":[[172800,2400000,"圣水"],[216000,3100000,"圣水"],[237600,3600000,"圣水"],[259200,6500000,"圣水"],[388800,8000000,"圣水"],[410400,8500000,"圣水"],[432000,9500000,"圣水"],[604800,13000000,"圣水"],[907200,18500000,"圣水"]],"1000063":[[172800,3000000,"夜世界金币"],[259200,3100000,"夜世界金币"],[345600,3200000,"夜世界金币"],[432000,3400000,"夜世界金币"],[518400,3700000,"夜世界金币"],[604800,4000000,"夜世界金币"],[691200,4300000,"夜世界金币"],[864000,4600000,"夜世界金币"],[950400,4900000,"夜世界金币"],[1036800,5900000,"夜世界金币"]],"1000064":[[0,0,"金币"]],"1000065":[[0,100000,"夜世界金币"],[0,500000,"夜世界金币"],[0,1000000,"夜世界金币"],[0,2000000,"夜世界金币"],[0,3000000,"夜世界金币"]],"1000067":[[432000,8000000,"金币"],[604800,9000000,"金币"],[648000,11000000,"金币"],[691200,11500000,"金币"],[734400,12000000,"金币"],[777600,15500000,"金币"],[907200,19500000,"金币"]],"1000068":[[86400,3000000,"圣水"],[172800,4000000,"圣水"],[259200,5000000,"圣水"],[302400,6000000,"圣水"],[345600,7000000,"圣水"],[388800,8000000,"圣水"],[432000,9000000,"圣水"],[475200,10000000,"圣水"],[518400,11000000,"圣水"],[604800,12000000,"圣水"],[691200,15000000,"圣水"],[1080000,23000000,"圣水"]],"1000070":[[43200,600000,"圣水"],[86400,1200000,"圣水"],[172800,2300000,"圣水"],[259200,3000000,"圣水"],[345600,5000000,"圣水"],[388800,6200000,"圣水"],[432000,9200000,"圣水"],[518400,10000000,"圣水"],[604800,11000000,"圣水"],[864000,17000000,"圣水"]],"1000071":[[3600,30000,"圣水"],[172800,1600000,"圣水"],[259200,2300000,"圣水"],[345600,2500000,"圣水"],[388800,4500000,"圣水"],[432000,5500000,"圣水"],[518400,8500000,"圣水"],[561600,9500000,"圣水"],[604800,11000000,"圣水"],[691200,13000000,"圣水"],[777600,15500000,"圣水"],[1080000,23500000,"圣水"],[1339200,30500000,"圣水"]],"1000072":[[604800,9000000,"金币"],[648000,11000000,"金币"],[691200,12000000,"金币"],[864000,17000000,"金币"]],"1000077":[[604800,200000,"黑油"],[691200,250000,"黑油"],[777600,260000,"黑油"],[950400,300000,"黑油"],[1036800,405000,"黑油"]],"1000078":[[0,0,"夜世界金币"],[86400,1000000,"夜世界金币"],[172800,1250000,"夜世界金币"],[259200,1500000,"夜世界金币"],[345600,1750000,"夜世界金币"],[432000,2000000,"夜世界金币"],[604800,3000000,"夜世界金币"],[777600,4000000,"夜世界金币"],[864000,5000000,"夜世界金币"],[950400,6000000,"夜世界金币"]],"1000079":[[691200,17000000,"金币"],[777600,18000000,"金币"],[950400,23500000,"金币"],[1252800,30000000,"金币"]],"1000080":[[0,2500000,"夜世界圣水"]],"1000081":[[604800,4400000,"夜世界金币"],[691200,4800000,"夜世界金币"],[864000,5200000,"夜世界金币"],[950400,5600000,"夜世界金币"],[1036800,6000000,"夜世界金币"]],"1000082":[[108000,1500000,"夜世界圣水"],[172800,2000000,"夜世界圣水"],[259200,2500000,"夜世界圣水"],[345600,3250000,"夜世界圣水"],[432000,4000000,"夜世界圣水"],[518400,5000000,"夜世界圣水"]],"1000084":[[604800,12000000,"金币"],[691200,13000000,"金币"],[777600,17500000,"金币"],[950400,23000000,"金币"],[1252800,29000000,"金币"]],"1000085":[[604800,12000000,"金币"],[691200,13000000,"金币"],[777600,17500000,"金币"],[864000,22000000,"金币"],[1209600,28000000,"金币"]],"1000086":[[864000,335000,"黑油"],[950400,365000,"黑油"]],"1000089":[[734400,15500000,"金币"],[864000,17000000,"金币"],[950400,22500000,"金币"]],"1000093":[[0,1000000,"圣水"]],"1000097":[[0,0,"金币"]],"1000102":[[864000,24000000,"金币"],[950400,25500000,"金币"]],"1000105":[[0,0,"金币"]],"1000106":[[172800,1700000,"圣水"],[259200,3000000,"圣水"],[432000,3800000,"圣水"],[518400,6000000,"圣水"],[604800,7500000,"圣水"],[648000,10000000,"圣水"],[691200,12500000,"圣水"],[820800,15000000,"圣水"],[864000,16000000,"圣水"],[950400,20000000,"圣水"],[1166400,26000000,"圣水"],[1382400,32000000,"圣水"]],"1000107":[[1296000,500000,"黑油"],[1339200,510000,"黑油"]],"1000108":[[1252800,31000000,"金币"],[1296000,32000000,"金币"]],"12000000":[[0,400,"金币"],[60,1000,"金币"],[300,10000,"金币"],[1800,40000,"金币"],[3600,100000,"金币"],[7200,230000,"金币"],[10800,330000,"金币"],[14400,500000,"金币"],[21600,750000,"金币"],[43200,1300000,"金币"],[64800,2500000,"金币"],[86400,4000000,"金币"],[172800,6500000,"金币"],[432000,9000000,"金币"]],"12000001":[[0,2000,"金币"],[3600,130000,"金币"],[7200,240000,"金币"],[10800,350000,"金币"],[14400,800000,"金币"],[21600,1000000,"金币"],[28800,1700000,"金币"],[43200,2000000,"金币"],[64800,3000000,"金币"],[86400,4000000,"金币"],[172800,6000000,"金币"],[216000,7000000,"金币"],[432000,9500000,"金币"],[691200,17000000,"金币"]],"12000005":[[0,4000,"金币"],[1800,20000,"金币"],[3600,75000,"金币"],[14400,300000,"金币"],[28800,550000,"金币"],[43200,800000,"金币"],[50400,1000000,"金币"],[57600,1200000,"金币"],[86400,2000000,"金币"],[129600,3000000,"金币"],[172800,5000000,"金币"],[216000,6500000,"金币"],[432000,9000000,"金币"],[734400,17500000,"金币"]],"12000002":[[0,12500,"金币"],[3600,75000,"金币"],[10800,220000,"金币"],[14400,750000,"金币"],[36000,900000,"金币"],[39600,1300000,"金币"],[43200,1500000,"金币"],[86400,2000000,"金币"],[172800,3200000,"金币"],[216000,5500000,"金币"],[259200,7000000,"金币"],[432000,9000000,"金币"]],"12000006":[[0,12000,"金币"],[21600,600000,"金币"],[43200,1200000,"金币"],[129600,2500000,"金币"],[172800,5000000,"金币"],[259200,6500000,"金币"],[345600,7500000,"金币"],[604800,11500000,"金币"]],"12000008":[[0,6000,"金币"],[18000,250000,"金币"],[28800,400000,"金币"],[43200,1000000,"金币"],[475200,10500000,"金币"],[777600,18000000,"金币"]],"12000016":[[0,1000000,"金币"],[86400,2000000,"金币"],[172800,2500000,"金币"]],"12000020":[[0,4500000,"金币"],[345600,8500000,"金币"],[432000,12500000,"金币"],[648000,14000000,"金币"]],"12000011":[[120,1000,"夜世界金币"],[300,3000,"夜世界金币"],[1200,10000,"夜世界金币"],[7200,20000,"夜世界金币"],[14400,40000,"夜世界金币"],[43200,60000,"夜世界金币"],[57600,100000,"夜世界金币"],[86400,200000,"夜世界金币"],[129600,300000,"夜世界金币"],[172800,500000,"夜世界金币"]],"12000013":[[600,5000,"夜世界金币"],[1800,10000,"夜世界金币"],[3600,15000,"夜世界金币"],[7200,25000,"夜世界金币"],[21600,50000,"夜世界金币"],[43200,80000,"夜世界金币"],[86400,120000,"夜世界金币"],[129600,250000,"夜世界金币"],[172800,500000,"夜世界金币"],[216000,1500000,"夜世界金币"]],"12000010":[[1800,10000,"夜世界金币"],[3600,30000,"夜世界金币"],[86400,100000,"夜世界金币"],[172800,300000,"夜世界金币"],[259200,500000,"夜世界金币"]],"12000014":[[1800,30000,"夜世界金币"],[3600,40000,"夜世界金币"],[10800,50000,"夜世界金币"],[21600,80000,"夜世界金币"],[43200,120000,"夜世界金币"],[86400,300000,"夜世界金币"],[129600,600000,"夜世界金币"],[172800,1000000,"夜世界金币"],[259200,1400000,"夜世界金币"],[345600,2500000,"夜世界金币"]],"4000000":[[0,0,"圣水"],[0,10000,"圣水"],[3600,50000,"圣水"],[7200,130000,"圣水"],[14400,300000,"圣水"],[28800,800000,"圣水"],[43200,1000000,"圣水"],[86400,1500000,"圣水"],[129600,2500000,"圣水"],[172800,4300000,"圣水"],[216000,5000000,"圣水"],[259200,6000000,"圣水"],[777600,18000000,"圣水"],[1166400,30000000,"圣水"]],"4000001":[[0,0,"圣水"],[3600,20000,"圣水"],[7200,80000,"圣水"],[10800,200000,"圣水"],[28800,500000,"圣水"],[43200,1000000,"圣水"],[86400,1500000,"圣水"],[129600,2300000,"圣水"],[172800,3000000,"圣水"],[216000,3800000,"圣水"],[302400,5500000,"圣水"],[345600,8000000,"圣水"],[604800,11000000,"圣水"],[777600,19000000,"圣水"],[1209600,31000000,"圣水"]],"4000002":[[0,0,"圣水"],[7200,45000,"圣水"],[10800,100000,"圣水"],[21600,500000,"圣水"],[43200,700000,"圣水"],[86400,1600000,"圣水"],[129600,2200000,"圣水"],[172800,3300000,"圣水"],[302400,5500000,"圣水"],[734400,15000000,"圣水"],[907200,22000000,"圣水"]],"4000003":[[0,0,"圣水"],[7200,40000,"圣水"],[14400,150000,"圣水"],[21600,400000,"圣水"],[43200,800000,"圣水"],[86400,1500000,"圣水"],[129600,2300000,"圣水"],[172800,2600000,"圣水"],[194400,3400000,"圣水"],[237600,4600000,"圣水"],[302400,6500000,"圣水"],[345600,8000000,"圣水"],[561600,10500000,"圣水"],[691200,20000000,"圣水"],[1123200,29500000,"圣水"]],"4000004":[[0,0,"圣水"],[10800,80000,"圣水"],[14400,200000,"圣水"],[43200,450000,"圣水"],[57600,1000000,"圣水"],[86400,2400000,"圣水"],[129600,2800000,"圣水"],[172800,3200000,"圣水"],[216000,4300000,"圣水"],[345600,5000000,"圣水"],[388800,8000000,"圣水"],[432000,9000000,"圣水"],[561600,10000000,"圣水"],[777600,19000000,"圣水"],[1080000,29000000,"圣水"]],"4000005":[[0,0,"圣水"],[14400,100000,"圣水"],[21600,400000,"圣水"],[64800,720000,"圣水"],[86400,1300000,"圣水"],[259200,2750000,"圣水"],[280800,4400000,"圣水"],[302400,5000000,"圣水"],[345600,6000000,"圣水"],[604800,10000000,"圣水"],[691200,13000000,"圣水"],[864000,15500000,"圣水"],[993600,22500000,"圣水"],[1036800,28000000,"圣水"]],"4000006":[[0,0,"圣水"],[14400,120000,"圣水"],[18000,300000,"圣水"],[43200,600000,"圣水"],[64800,1200000,"圣水"],[129600,2000000,"圣水"],[172800,2500000,"圣水"],[194400,3100000,"圣水"],[216000,4000000,"圣水"],[259200,4700000,"圣水"],[388800,7000000,"圣水"],[604800,9000000,"圣水"],[648000,11500000,"圣水"],[777600,21000000,"圣水"],[1252800,32000000,"圣水"]],"4000007":[[0,0,"圣水"],[43200,450000,"圣水"],[86400,900000,"圣水"],[172800,2500000,"圣水"],[259200,4000000,"圣水"],[345600,5500000,"圣水"],[561600,9500000,"圣水"],[604800,11000000,"圣水"],[626400,13000000,"圣水"],[820800,15000000,"圣水"],[993600,20000000,"圣水"],[1123200,29500000,"圣水"]],"4000008":[[0,0,"圣水"],[64800,1000000,"圣水"],[129600,2000000,"圣水"],[172800,3000000,"圣水"],[259200,3800000,"圣水"],[345600,4900000,"圣水"],[388800,5000000,"圣水"],[432000,7500000,"圣水"],[604800,10500000,"圣水"],[648000,12000000,"圣水"],[691200,13500000,"圣水"],[734400,15500000,"圣水"],[993600,21000000,"圣水"],[1080000,28500000,"圣水"]],"4000009":[[0,0,"圣水"],[43200,600000,"圣水"],[64800,1300000,"圣水"],[86400,2000000,"圣水"],[129600,2100000,"圣水"],[172800,2500000,"圣水"],[259200,4500000,"圣水"],[302400,5000000,"圣水"],[345600,5800000,"圣水"],[432000,7500000,"圣水"],[604800,9500000,"圣水"],[648000,12000000,"圣水"],[864000,21000000,"圣水"],[993600,28000000,"圣水"]],"4000010":[[0,0,"黑油"],[21600,1000,"黑油"],[28800,2500,"黑油"],[43200,5000,"黑油"],[86400,10000,"黑油"],[129600,15000,"黑油"],[151200,31500,"黑油"],[172800,47500,"黑油"],[216000,60000,"黑油"],[302400,80000,"黑油"],[345600,100000,"黑油"],[388800,120000,"黑油"],[518400,150000,"黑油"],[734400,280000,"黑油"],[1080000,430000,"黑油"]],"4000011":[[0,0,"黑油"],[36000,2000,"黑油"],[64800,3500,"黑油"],[86400,5000,"黑油"],[172800,10000,"黑油"],[194400,18500,"黑油"],[216000,35000,"黑油"],[259200,47500,"黑油"],[302400,50000,"黑油"],[345600,85000,"黑油"],[388800,95000,"黑油"],[432000,115000,"黑油"],[475200,135000,"黑油"],[561600,155000,"黑油"],[907200,285000,"黑油"],[1166400,440000,"黑油"]],"4000012":[[0,0,"黑油"],[28800,3000,"黑油"],[86400,5000,"黑油"],[129600,10000,"黑油"],[151200,16000,"黑油"],[172800,31500,"黑油"],[194400,55000,"黑油"],[237600,70000,"黑油"],[345600,95000,"黑油"],[388800,110000,"黑油"],[432000,140000,"黑油"],[820800,235000,"黑油"],[907200,370000,"黑油"]],"4000013":[[0,0,"黑油"],[57600,4000,"黑油"],[129600,6000,"黑油"],[172800,10000,"黑油"],[194400,18500,"黑油"],[216000,26500,"黑油"],[237600,38500,"黑油"],[259200,50000,"黑油"],[302400,62500,"黑油"],[345600,80000,"黑油"],[388800,95000,"黑油"],[432000,110000,"黑油"],[475200,135000,"黑油"],[561600,160000,"黑油"],[907200,295000,"黑油"],[1209600,455000,"黑油"]],"4000015":[[0,0,"黑油"],[172800,20000,"黑油"],[259200,29000,"黑油"],[302400,45000,"黑油"],[345600,62500,"黑油"],[388800,125000,"黑油"],[604800,175000,"黑油"],[864000,300000,"黑油"],[1252800,460000,"黑油"]],"4000017":[[0,0,"黑油"],[172800,14000,"黑油"],[216000,21500,"黑油"],[259200,42500,"黑油"],[302400,50000,"黑油"],[604800,80000,"黑油"],[648000,190000,"黑油"],[907200,285000,"黑油"],[950400,375000,"黑油"]],"4000022":[[0,0,"黑油"],[172800,32500,"黑油"],[216000,44000,"黑油"],[259200,62500,"黑油"],[302400,75000,"黑油"],[475200,100000,"黑油"],[604800,145000,"黑油"],[648000,175000,"黑油"],[691200,205000,"黑油"],[777600,245000,"黑油"],[993600,385000,"黑油"]],"4000023":[[0,0,"圣水"],[86400,1500000,"圣水"],[129600,2000000,"圣水"],[172800,2800000,"圣水"],[237600,3700000,"圣水"],[259200,4800000,"圣水"],[302400,5500000,"圣水"],[475200,8500000,"圣水"],[604800,11000000,"圣水"],[626400,13500000,"圣水"],[648000,15000000,"圣水"],[950400,21000000,"圣水"],[1080000,29000000,"圣水"]],"4000024":[[0,0,"圣水"],[86400,1500000,"圣水"],[172800,2600000,"圣水"],[194400,3000000,"圣水"],[216000,4000000,"圣水"],[259200,4800000,"圣水"],[302400,5500000,"圣水"],[432000,7000000,"圣水"],[475200,9000000,"圣水"],[518400,10500000,"圣水"],[561600,12000000,"圣水"],[691200,19000000,"圣水"],[950400,28000000,"圣水"]],"4000026":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000027":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000028":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000029":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000030":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000031":[[0,0,"夜世界圣水"],[0,3500,"夜世界圣水"],[300,7000,"夜世界圣水"],[900,10000,"夜世界圣水"],[18000,90000,"夜世界圣水"],[36000,180000,"夜世界圣水"],[54000,300000,"夜世界圣水"],[72000,330000,"夜世界圣水"],[86400,700000,"夜世界圣水"],[129600,900000,"夜世界圣水"],[172800,1000000,"夜世界圣水"],[216000,1200000,"夜世界圣水"],[302400,2000000,"夜世界圣水"],[388800,2200000,"夜世界圣水"],[475200,3000000,"夜世界圣水"],[475200,3200000,"夜世界圣水"],[518400,3800000,"夜世界圣水"],[518400,4000000,"夜世界圣水"],[561600,4600000,"夜世界圣水"],[561600,5200000,"夜世界圣水"]],"4000032":[[0,0,"夜世界圣水"],[180,5000,"夜世界圣水"],[600,8000,"夜世界圣水"],[1800,12000,"夜世界圣水"],[21600,100000,"夜世界圣水"],[39600,200000,"夜世界圣水"],[57600,320000,"夜世界圣水"],[75600,350000,"夜世界圣水"],[86400,800000,"夜世界圣水"],[129600,1000000,"夜世界圣水"],[172800,1100000,"夜世界圣水"],[216000,1300000,"夜世界圣水"],[302400,2100000,"夜世界圣水"],[388800,2300000,"夜世界圣水"],[475200,3100000,"夜世界圣水"],[475200,3300000,"夜世界圣水"],[518400,3900000,"夜世界圣水"],[518400,4100000,"夜世界圣水"],[561600,4700000,"夜世界圣水"],[561600,5300000,"夜世界圣水"]],"4000033":[[0,0,"夜世界圣水"],[14400,50000,"夜世界圣水"],[28800,110000,"夜世界圣水"],[43200,220000,"夜世界圣水"],[64800,330000,"夜世界圣水"],[86400,360000,"夜世界圣水"],[129600,900000,"夜世界圣水"],[172800,1100000,"夜世界圣水"],[172800,1300000,"夜世界圣水"],[216000,1500000,"夜世界圣水"],[302400,2300000,"夜世界圣水"],[388800,2500000,"夜世界圣水"],[475200,3300000,"夜世界圣水"],[475200,3500000,"夜世界圣水"],[518400,4000000,"夜世界圣水"],[518400,4200000,"夜世界圣水"],[561600,4800000,"夜世界圣水"],[561600,5400000,"夜世界圣水"]],"4000034":[[0,0,"夜世界圣水"],[18000,60000,"夜世界圣水"],[36000,120000,"夜世界圣水"],[57600,240000,"夜世界圣水"],[72000,350000,"夜世界圣水"],[86400,380000,"夜世界圣水"],[129600,1000000,"夜世界圣水"],[172800,1200000,"夜世界圣水"],[172800,1300000,"夜世界圣水"],[216000,1500000,"夜世界圣水"],[302400,2300000,"夜世界圣水"],[388800,2500000,"夜世界圣水"],[475200,3300000,"夜世界圣水"],[475200,3500000,"夜世界圣水"],[518400,4000000,"夜世界圣水"],[518400,4200000,"夜世界圣水"],[561600,4800000,"夜世界圣水"],[561600,5400000,"夜世界圣水"]],"4000035":[[0,0,"夜世界圣水"],[57600,320000,"夜世界圣水"],[72000,340000,"夜世界圣水"],[86400,360000,"夜世界圣水"],[129600,900000,"夜世界圣水"],[172800,1000000,"夜世界圣水"],[172800,1200000,"夜世界圣水"],[216000,1400000,"夜世界圣水"],[302400,2200000,"夜世界圣水"],[388800,2400000,"夜世界圣水"],[475200,3200000,"夜世界圣水"],[475200,3400000,"夜世界圣水"],[518400,3900000,"夜世界圣水"],[518400,4100000,"夜世界圣水"],[561600,4700000,"夜世界圣水"],[561600,5300000,"夜世界圣水"]],"4000036":[[0,0,"夜世界圣水"],[388800,3600000,"夜世界圣水"],[475200,3800000,"夜世界圣水"],[475200,4000000,"夜世界圣水"],[518400,4600000,"夜世界圣水"],[518400,4800000,"夜世界圣水"],[561600,5600000,"夜世界圣水"],[561600,5800000,"夜世界圣水"]],"4000037":[[0,0,"夜世界圣水"],[86400,1000000,"夜世界圣水"],[129600,1100000,"夜世界圣水"],[172800,1200000,"夜世界圣水"],[172800,1400000,"夜世界圣水"],[216000,1600000,"夜世界圣水"],[302400,2400000,"夜世界圣水"],[388800,2600000,"夜世界圣水"],[475200,3400000,"夜世界圣水"],[475200,3600000,"夜世界圣水"],[518400,4100000,"夜世界圣水"],[518400,4300000,"夜世界圣水"],[561600,5300000,"夜世界圣水"],[561600,5700000,"夜世界圣水"]],"4000038":[[0,0,"夜世界圣水"],[216000,2400000,"夜世界圣水"],[302400,2600000,"夜世界圣水"],[388800,2800000,"夜世界圣水"],[475200,3600000,"夜世界圣水"],[475200,3800000,"夜世界圣水"],[518400,4300000,"夜世界圣水"],[518400,4500000,"夜世界圣水"],[561600,5500000,"夜世界圣水"],[561600,5700000,"夜世界圣水"]],"4000041":[[0,0,"夜世界圣水"],[57600,360000,"夜世界圣水"],[72000,380000,"夜世界圣水"],[86400,400000,"夜世界圣水"],[129600,1000000,"夜世界圣水"],[172800,1200000,"夜世界圣水"],[172800,1400000,"夜世界圣水"],[216000,1600000,"夜世界圣水"],[302400,2400000,"夜世界圣水"],[388800,2600000,"夜世界圣水"],[475200,3400000,"夜世界圣水"],[475200,3600000,"夜世界圣水"],[518400,4100000,"夜世界圣水"],[518400,4300000,"夜世界圣水"],[561600,5100000,"夜世界圣水"],[561600,5500000,"夜世界圣水"]],"4000042":[[0,0,"夜世界圣水"],[172800,1400000,"夜世界圣水"],[172800,1600000,"夜世界圣水"],[216000,1800000,"夜世界圣水"],[302400,2500000,"夜世界圣水"],[388800,2700000,"夜世界圣水"],[475200,3500000,"夜世界圣水"],[475200,3700000,"夜世界圣水"],[518400,4200000,"夜世界圣水"],[518400,4400000,"夜世界圣水"],[561600,5200000,"夜世界圣水"],[561600,5600000,"夜世界圣水"]],"4000045":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000047":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000048":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000050":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000051":[[0,0,"圣水"],[172800,2500000,"圣水"],[259200,3500000,"圣水"],[604800,6500000,"圣水"],[777600,10000000,"圣水"],[864000,17500000,"圣水"]],"4000052":[[0,0,"圣水"],[172800,2500000,"圣水"],[259200,3500000,"圣水"],[604800,6500000,"圣水"],[777600,10000000,"圣水"],[907200,18500000,"圣水"]],"4000053":[[0,0,"圣水"],[259200,5000000,"圣水"],[345600,6000000,"圣水"],[604800,10000000,"圣水"],[648000,12000000,"圣水"],[691200,14000000,"圣水"],[734400,15500000,"圣水"],[950400,19000000,"圣水"],[993600,25000000,"圣水"]],"4000055":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000056":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000057":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000058":[[0,0,"黑油"],[172800,27500,"黑油"],[216000,42500,"黑油"],[259200,50000,"黑油"],[302400,55000,"黑油"],[518400,100000,"黑油"],[604800,130000,"黑油"],[648000,170000,"黑油"],[734400,225000,"黑油"]],"4000059":[[0,0,"圣水"],[345600,6000000,"圣水"],[388800,7000000,"圣水"],[604800,9000000,"圣水"],[648000,10500000,"圣水"],[691200,13000000,"圣水"],[734400,15000000,"圣水"],[777600,18000000,"圣水"],[1036800,22500000,"圣水"],[1123200,29500000,"圣水"]],"4000061":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000062":[[0,0,"圣水"],[172800,2500000,"圣水"],[259200,3500000,"圣水"],[604800,6500000,"圣水"],[777600,10000000,"圣水"],[950400,19500000,"圣水"]],"4000063":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000064":[[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"]],"4000065":[[0,0,"圣水"],[475200,7000000,"圣水"],[648000,11000000,"圣水"],[734400,13500000,"圣水"],[820800,17500000,"圣水"],[993600,21000000,"圣水"],[1080000,28500000,"圣水"]],"4000066":[[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"]],"4000067":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000070":[[0,0,"夜世界圣水"],[475200,4000000,"夜世界圣水"],[518400,4200000,"夜世界圣水"],[518400,4400000,"夜世界圣水"],[561600,5400000,"夜世界圣水"],[561600,5800000,"夜世界圣水"]],"4000072":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000075":[[0,0,"圣水"],[259200,3500000,"圣水"],[345600,5000000,"圣水"],[604800,8000000,"圣水"],[734400,14500000,"圣水"],[993600,20500000,"圣水"]],"4000076":[[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"]],"4000080":[[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"]],"4000081":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000082":[[0,0,"黑油"],[345600,45000,"黑油"],[604800,90000,"黑油"],[864000,275000,"黑油"],[1080000,425000,"黑油"]],"4000083":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000084":[[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"]],"4000087":[[0,0,"圣水"],[259200,3200000,"圣水"],[345600,4500000,"圣水"],[604800,7500000,"圣水"],[734400,14500000,"圣水"],[1036800,21500000,"圣水"]],"4000091":[[0,0,"圣水"],[259200,5500000,"圣水"],[345600,8000000,"圣水"],[604800,10000000,"圣水"],[734400,14500000,"圣水"],[1296000,31000000,"圣水"]],"4000092":[[0,0,"圣水"],[345600,6000000,"圣水"],[432000,8500000,"圣水"],[691200,10000000,"圣水"],[777600,17000000,"圣水"],[1123200,24500000,"圣水"]],"4000094":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000095":[[0,0,"圣水"],[648000,11500000,"圣水"],[734400,13500000,"圣水"],[777600,15500000,"圣水"],[993600,18000000,"圣水"],[1036800,28000000,"圣水"]],"4000097":[[0,0,"黑油"],[432000,75000,"黑油"],[604800,125000,"黑油"],[648000,150000,"黑油"]],"4000098":[[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"]],"4000101":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000102":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000103":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000104":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000106":[[0,0,"夜世界圣水"],[518400,4400000,"夜世界圣水"],[561600,5400000,"夜世界圣水"],[561600,5800000,"夜世界圣水"]],"4000109":[[0,0,"黑油"],[950400,220000,"黑油"],[1036800,300000,"黑油"],[1123200,355000,"黑油"],[1166400,435000,"黑油"]],"4000110":[[0,0,"圣水"],[648000,14000000,"圣水"],[777600,16000000,"圣水"],[1080000,23000000,"圣水"],[1123200,29000000,"圣水"]],"4000118":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000119":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000120":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000121":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000122":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000123":[[0,0,"黑油"],[604800,110000,"黑油"],[648000,130000,"黑油"],[691200,150000,"黑油"],[734400,215000,"黑油"],[1080000,340000,"黑油"],[1123200,415000,"黑油"]],"4000125":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000130":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000132":[[0,0,"圣水"],[777600,15500000,"圣水"],[820800,16000000,"圣水"],[993600,20500000,"圣水"],[1123200,29500000,"圣水"]],"4000135":[[0,0,"圣水"],[518400,8500000,"圣水"],[691200,10000000,"圣水"],[777600,17000000,"圣水"]],"4000136":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000142":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000147":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000150":[[0,0,"黑油"],[734400,175000,"黑油"],[777600,200000,"黑油"],[993600,265000,"黑油"]],"4000156":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000157":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000158":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000159":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000167":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000177":[[0,0,"圣水"],[864000,20000000,"圣水"],[993600,22000000,"圣水"],[1080000,28000000,"圣水"]],"4000185":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000188":[[0,0,"圣水"],[864000,22000000,"圣水"],[1123200,25000000,"圣水"],[1166400,28000000,"圣水"]],"4000190":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000194":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000195":[[0,0,"圣水"],[950400,23500000,"圣水"],[1339200,32500000,"圣水"]],"4000196":[[0,0,"圣水"],[1036800,25000000,"圣水"],[1382400,32500000,"圣水"]],"4000197":[[0,0,"圣水"],[907200,23000000,"圣水"],[1209600,30500000,"圣水"]],"4000198":[[0,0,"黑油"],[993600,370000,"黑油"],[1209600,465000,"黑油"]],"4000199":[[0,0,"圣水"],[1166400,28500000,"圣水"],[1339200,32000000,"圣水"]],"4000200":[[0,0,"黑油"],[1123200,420000,"黑油"],[1382400,500000,"黑油"]],"4000201":[[0,0,"黑油"],[1080000,415000,"黑油"],[1296000,480000,"黑油"]],"4000202":[[0,0,"圣水"],[864000,21000000,"圣水"],[1166400,30500000,"圣水"]],"4000203":[[0,0,"圣水"],[1188000,29000000,"圣水"],[1360800,32000000,"圣水"]],"4000204":[[0,0,"圣水"],[1144800,28000000,"圣水"],[1317600,32000000,"圣水"]],"4000205":[[0,0,"圣水"],[1209600,29500000,"圣水"],[1382400,32000000,"圣水"]],"4000206":[[0,0,"圣水"],[1123200,27500000,"圣水"],[1296000,32000000,"圣水"]],"26000000":[[0,0,"圣水"],[7200,50000,"圣水"],[14400,100000,"圣水"],[21600,200000,"圣水"],[86400,600000,"圣水"],[129600,1500000,"圣水"],[259200,2500000,"圣水"],[302400,4200000,"圣水"],[432000,6300000,"圣水"],[475200,9000000,"圣水"],[604800,13500000,"圣水"],[799200,17000000,"圣水"],[950400,20000000,"圣水"],[1296000,31000000,"圣水"]],"26000001":[[0,0,"圣水"],[10800,75000,"圣水"],[21600,150000,"圣水"],[43200,300000,"圣水"],[86400,900000,"圣水"],[129600,1800000,"圣水"],[259200,3000000,"圣水"],[432000,6000000,"圣水"],[496800,10500000,"圣水"],[604800,14000000,"圣水"],[756000,16000000,"圣水"],[907200,19500000,"圣水"],[1252800,29500000,"圣水"]],"26000002":[[0,0,"圣水"],[21600,400000,"圣水"],[43200,800000,"圣水"],[86400,1000000,"圣水"],[172800,2000000,"圣水"],[345600,5000000,"圣水"],[1101600,24000000,"圣水"]],"26000003":[[0,0,"圣水"],[86400,1000000,"圣水"],[172800,2000000,"圣水"],[345600,5000000,"圣水"],[388800,7500000,"圣水"]],"26000005":[[0,0,"圣水"],[86400,1200000,"圣水"],[129600,1700000,"圣水"],[172800,3000000,"圣水"],[216000,4200000,"圣水"],[302400,6000000,"圣水"],[432000,7000000,"圣水"],[1015200,21500000,"圣水"]],"26000006":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"26000009":[[0,0,"黑油"],[21600,5000,"黑油"],[64800,10000,"黑油"],[172800,21500,"黑油"],[259200,35000,"黑油"],[345600,55000,"黑油"],[432000,77500,"黑油"],[496800,100000,"黑油"],[604800,135000,"黑油"],[626400,175000,"黑油"],[691200,200000,"黑油"],[864000,280000,"黑油"],[1166400,425000,"黑油"]],"26000010":[[0,0,"黑油"],[43200,6000,"黑油"],[86400,12000,"黑油"],[259200,25500,"黑油"],[302400,42000,"黑油"],[604800,110000,"黑油"],[734400,200000,"黑油"],[1036800,305000,"黑油"]],"26000011":[[0,0,"黑油"],[86400,8000,"黑油"],[172800,17000,"黑油"],[259200,30000,"黑油"],[345600,38500,"黑油"],[648000,165000,"黑油"],[799200,255000,"黑油"],[1123200,415000,"黑油"]],"26000016":[[0,0,"圣水"],[86400,1500000,"圣水"],[172800,2500000,"圣水"],[194400,3000000,"圣水"],[216000,4000000,"圣水"],[345600,5000000,"圣水"],[388800,7000000,"圣水"],[604800,9000000,"圣水"],[972000,21000000,"圣水"]],"26000017":[[0,0,"黑油"],[43200,11000,"黑油"],[86400,17000,"黑油"],[172800,25000,"黑油"],[216000,40000,"黑油"],[259200,50000,"黑油"],[345600,75000,"黑油"],[453600,120000,"黑油"]],"26000028":[[0,0,"黑油"],[64800,13000,"黑油"],[129600,25500,"黑油"],[194400,35000,"黑油"],[345600,47500,"黑油"],[604800,140000,"黑油"],[626400,190000,"黑油"],[799200,245000,"黑油"],[1123200,415000,"黑油"]],"26000035":[[0,0,"圣水"],[259200,5000000,"圣水"],[345600,6000000,"圣水"],[432000,7000000,"圣水"]],"26000053":[[0,0,"圣水"],[604800,7500000,"圣水"],[626400,8000000,"圣水"],[648000,9000000,"圣水"],[691200,13000000,"圣水"],[799200,17000000,"圣水"],[950400,19500000,"圣水"]],"26000070":[[0,0,"黑油"],[432000,62500,"黑油"],[604800,110000,"黑油"],[777600,175000,"黑油"],[972000,295000,"黑油"]],"26000073":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"26000098":[[0,0,"圣水"],[604800,18000000,"圣水"],[648000,18500000,"圣水"],[907200,19000000,"圣水"],[1101600,24000000,"圣水"]],"26000109":[[0,0,"黑油"],[604800,120000,"黑油"],[842400,200000,"黑油"],[864000,230000,"黑油"],[907200,250000,"黑油"],[950400,290000,"黑油"]],"26000120":[[0,0,"圣水"],[820800,18500000,"圣水"],[1036800,19000000,"圣水"],[1058400,22000000,"圣水"],[1296000,31000000,"圣水"]],"26000123":[[0,0,"黑油"],[777600,150000,"黑油"],[1036800,250000,"黑油"],[1123200,350000,"黑油"]],"26000153":[[0,0,"圣水"],[1123200,21000000,"圣水"],[1209600,25500000,"圣水"],[1339200,32000000,"圣水"]],"28000000":[[0,0,"黑油"],[7200,5000,"黑油"],[14400,5500,"黑油"],[28800,6000,"黑油"],[36000,6500,"黑油"],[43200,7000,"黑油"],[50400,7500,"黑油"],[57600,8000,"黑油"],[64800,8500,"黑油"],[72000,10000,"黑油"],[79200,10500,"黑油"],[86400,11000,"黑油"],[86400,11500,"黑油"],[86400,12000,"黑油"],[86400,12500,"黑油"],[86400,13000,"黑油"],[86400,13500,"黑油"],[86400,14000,"黑油"],[86400,14500,"黑油"],[86400,15000,"黑油"],[86400,17000,"黑油"],[86400,19000,"黑油"],[86400,21000,"黑油"],[86400,23000,"黑油"],[86400,25000,"黑油"],[172800,27000,"黑油"],[172800,29000,"黑油"],[172800,31000,"黑油"],[172800,33000,"黑油"],[172800,35000,"黑油"],[194400,37000,"黑油"],[194400,39000,"黑油"],[194400,41000,"黑油"],[194400,43000,"黑油"],[194400,45000,"黑油"],[216000,47000,"黑油"],[216000,49000,"黑油"],[216000,51000,"黑油"],[216000,53000,"黑油"],[216000,55000,"黑油"],[259200,58000,"黑油"],[259200,61000,"黑油"],[259200,64000,"黑油"],[259200,67000,"黑油"],[259200,70000,"黑油"],[259200,73000,"黑油"],[259200,76000,"黑油"],[259200,79000,"黑油"],[259200,82000,"黑油"],[259200,85000,"黑油"],[259200,86000,"黑油"],[259200,87000,"黑油"],[259200,88000,"黑油"],[259200,89000,"黑油"],[259200,90000,"黑油"],[259200,93000,"黑油"],[259200,96000,"黑油"],[259200,99000,"黑油"],[259200,102000,"黑油"],[259200,105000,"黑油"],[345600,107000,"黑油"],[345600,109000,"黑油"],[345600,111000,"黑油"],[345600,113000,"黑油"],[345600,115000,"黑油"],[345600,117000,"黑油"],[345600,119000,"黑油"],[345600,121000,"黑油"],[345600,123000,"黑油"],[345600,125000,"黑油"],[345600,130000,"黑油"],[345600,135000,"黑油"],[345600,140000,"黑油"],[345600,145000,"黑油"],[345600,150000,"黑油"],[345600,155000,"黑油"],[345600,160000,"黑油"],[345600,165000,"黑油"],[345600,170000,"黑油"],[345600,175000,"黑油"],[432000,180000,"黑油"],[432000,185000,"黑油"],[432000,190000,"黑油"],[432000,195000,"黑油"],[432000,200000,"黑油"],[518400,215000,"黑油"],[518400,225000,"黑油"],[518400,235000,"黑油"],[518400,245000,"黑油"],[518400,255000,"黑油"],[604800,280000,"黑油"],[604800,290000,"黑油"],[604800,300000,"黑油"],[604800,310000,"黑油"],[604800,320000,"黑油"],[604800,340000,"黑油"],[604800,350000,"黑油"],[604800,360000,"黑油"],[604800,370000,"黑油"],[604800,380000,"黑油"],[691200,400000,"黑油"],[691200,410000,"黑油"],[691200,420000,"黑油"],[691200,430000,"黑油"],[691200,440000,"黑油"],[691200,445000,"黑油"],[691200,450000,"黑油"],[691200,455000,"黑油"],[691200,460000,"黑油"],[691200,465000,"黑油"],[691200,500000,"黑油"],[691200,505000,"黑油"],[691200,510000,"黑油"],[691200,515000,"黑油"],[691200,520000,"黑油"]],"28000001":[[0,0,"黑油"],[7200,5000,"黑油"],[14400,5500,"黑油"],[28800,6000,"黑油"],[36000,6500,"黑油"],[43200,7000,"黑油"],[50400,7500,"黑油"],[57600,8000,"黑油"],[64800,8500,"黑油"],[72000,10000,"黑油"],[79200,10500,"黑油"],[86400,11000,"黑油"],[86400,11500,"黑油"],[86400,12000,"黑油"],[86400,12500,"黑油"],[86400,13000,"黑油"],[86400,13500,"黑油"],[86400,14000,"黑油"],[86400,14500,"黑油"],[86400,15000,"黑油"],[86400,17000,"黑油"],[86400,19000,"黑油"],[86400,21000,"黑油"],[86400,23000,"黑油"],[86400,25000,"黑油"],[172800,27000,"黑油"],[172800,29000,"黑油"],[172800,31000,"黑油"],[172800,33000,"黑油"],[172800,35000,"黑油"],[194400,37000,"黑油"],[194400,39000,"黑油"],[194400,41000,"黑油"],[194400,43000,"黑油"],[194400,45000,"黑油"],[216000,47000,"黑油"],[216000,49000,"黑油"],[216000,51000,"黑油"],[216000,53000,"黑油"],[216000,55000,"黑油"],[259200,58000,"黑油"],[259200,61000,"黑油"],[259200,64000,"黑油"],[259200,67000,"黑油"],[259200,70000,"黑油"],[259200,73000,"黑油"],[259200,76000,"黑油"],[259200,79000,"黑油"],[259200,82000,"黑油"],[259200,85000,"黑油"],[259200,86000,"黑油"],[259200,87000,"黑油"],[259200,88000,"黑油"],[259200,89000,"黑油"],[259200,90000,"黑油"],[259200,93000,"黑油"],[259200,96000,"黑油"],[259200,99000,"黑油"],[259200,102000,"黑油"],[259200,105000,"黑油"],[345600,107000,"黑油"],[345600,109000,"黑油"],[345600,111000,"黑油"],[345600,113000,"黑油"],[345600,115000,"黑油"],[345600,117000,"黑油"],[345600,119000,"黑油"],[345600,121000,"黑油"],[345600,123000,"黑油"],[345600,125000,"黑油"],[345600,130000,"黑油"],[345600,135000,"黑油"],[345600,140000,"黑油"],[345600,145000,"黑油"],[345600,150000,"黑油"],[345600,155000,"黑油"],[345600,160000,"黑油"],[345600,165000,"黑油"],[345600,170000,"黑油"],[345600,175000,"黑油"],[432000,180000,"黑油"],[432000,185000,"黑油"],[432000,190000,"黑油"],[432000,195000,"黑油"],[432000,200000,"黑油"],[518400,215000,"黑油"],[518400,225000,"黑油"],[518400,235000,"黑油"],[518400,245000,"黑油"],[518400,255000,"黑油"],[604800,280000,"黑油"],[604800,290000,"黑油"],[604800,300000,"黑油"],[604800,310000,"黑油"],[604800,320000,"黑油"],[604800,340000,"黑油"],[604800,350000,"黑油"],[604800,360000,"黑油"],[604800,370000,"黑油"],[604800,380000,"黑油"],[691200,400000,"黑油"],[691200,410000,"黑油"],[691200,420000,"黑油"],[691200,430000,"黑油"],[691200,440000,"黑油"],[691200,445000,"黑油"],[691200,450000,"黑油"],[691200,455000,"黑油"],[691200,460000,"黑油"],[691200,465000,"黑油"],[691200,500000,"黑油"],[691200,505000,"黑油"],[691200,510000,"黑油"],[691200,515000,"黑油"],[691200,520000,"黑油"]],"28000002":[[0,0,"圣水"],[7200,1000000,"圣水"],[14400,1100000,"圣水"],[28800,1200000,"圣水"],[36000,1400000,"圣水"],[43200,1500000,"圣水"],[50400,1700000,"圣水"],[57600,1800000,"圣水"],[64800,2000000,"圣水"],[72000,2300000,"圣水"],[86400,2700000,"圣水"],[86400,3000000,"圣水"],[86400,3400000,"圣水"],[86400,3700000,"圣水"],[86400,4100000,"圣水"],[86400,4400000,"圣水"],[86400,4800000,"圣水"],[86400,5100000,"圣水"],[86400,5500000,"圣水"],[86400,6000000,"圣水"],[86400,6100000,"圣水"],[86400,6200000,"圣水"],[86400,6300000,"圣水"],[86400,6400000,"圣水"],[86400,6500000,"圣水"],[129600,6600000,"圣水"],[129600,6700000,"圣水"],[129600,6800000,"圣水"],[129600,6900000,"圣水"],[129600,7000000,"圣水"],[172800,7100000,"圣水"],[172800,7200000,"圣水"],[172800,7300000,"圣水"],[172800,7400000,"圣水"],[172800,7500000,"圣水"],[172800,7600000,"圣水"],[172800,7700000,"圣水"],[172800,7800000,"圣水"],[172800,7900000,"圣水"],[172800,8000000,"圣水"],[259200,8300000,"圣水"],[259200,8600000,"圣水"],[259200,8900000,"圣水"],[259200,9200000,"圣水"],[259200,9500000,"圣水"],[259200,9800000,"圣水"],[259200,10100000,"圣水"],[259200,10400000,"圣水"],[259200,10700000,"圣水"],[259200,11000000,"圣水"],[345600,11400000,"圣水"],[345600,11800000,"圣水"],[345600,12200000,"圣水"],[345600,12600000,"圣水"],[345600,13000000,"圣水"],[345600,13400000,"圣水"],[345600,13800000,"圣水"],[345600,14200000,"圣水"],[345600,14600000,"圣水"],[345600,15000000,"圣水"],[518400,15500000,"圣水"],[518400,16000000,"圣水"],[518400,16500000,"圣水"],[518400,17000000,"圣水"],[518400,17500000,"圣水"],[604800,18000000,"圣水"],[604800,18500000,"圣水"],[604800,19000000,"圣水"],[604800,19500000,"圣水"],[604800,20000000,"圣水"],[604800,20500000,"圣水"],[604800,21000000,"圣水"],[604800,21500000,"圣水"],[604800,22000000,"圣水"],[604800,22500000,"圣水"],[691200,23000000,"圣水"],[691200,23500000,"圣水"],[691200,24000000,"圣水"],[691200,24500000,"圣水"],[691200,25500000,"圣水"],[691200,26500000,"圣水"],[691200,27500000,"圣水"],[691200,28500000,"圣水"],[691200,29000000,"圣水"],[691200,29500000,"圣水"],[691200,31000000,"圣水"],[691200,31250000,"圣水"],[691200,31500000,"圣水"],[691200,31750000,"圣水"],[691200,32000000,"圣水"]],"28000003":[[0,0,"夜世界圣水"],[43200,1000000,"夜世界圣水"],[43200,1100000,"夜世界圣水"],[86400,1200000,"夜世界圣水"],[86400,1300000,"夜世界圣水"],[129600,1500000,"夜世界圣水"],[129600,1600000,"夜世界圣水"],[172800,1700000,"夜世界圣水"],[172800,1800000,"夜世界圣水"],[216000,1900000,"夜世界圣水"],[216000,2100000,"夜世界圣水"],[259200,2200000,"夜世界圣水"],[259200,2300000,"夜世界圣水"],[302400,2400000,"夜世界圣水"],[302400,2500000,"夜世界圣水"],[345600,2600000,"夜世界圣水"],[345600,2700000,"夜世界圣水"],[345600,2800000,"夜世界圣水"],[345600,2900000,"夜世界圣水"],[345600,3000000,"夜世界圣水"],[432000,3100000,"夜世界圣水"],[432000,3200000,"夜世界圣水"],[432000,3300000,"夜世界圣水"],[432000,3400000,"夜世界圣水"],[432000,3500000,"夜世界圣水"],[518400,3600000,"夜世界圣水"],[518400,3700000,"夜世界圣水"],[518400,3800000,"夜世界圣水"],[518400,3900000,"夜世界圣水"],[518400,4000000,"夜世界圣水"],[604800,4100000,"夜世界圣水"],[604800,4200000,"夜世界圣水"],[604800,4300000,"夜世界圣水"],[604800,4400000,"夜世界圣水"],[604800,4500000,"夜世界圣水"]],"28000004":[[0,0,"黑油"],[14400,10000,"黑油"],[36000,15000,"黑油"],[43200,20000,"黑油"],[72000,25000,"黑油"],[86400,30000,"黑油"],[86400,35000,"黑油"],[86400,40000,"黑油"],[86400,45000,"黑油"],[86400,50000,"黑油"],[86400,53000,"黑油"],[86400,56000,"黑油"],[86400,59000,"黑油"],[86400,62000,"黑油"],[86400,65000,"黑油"],[129600,70000,"黑油"],[129600,75000,"黑油"],[129600,80000,"黑油"],[129600,85000,"黑油"],[129600,90000,"黑油"],[172800,95000,"黑油"],[172800,100000,"黑油"],[172800,105000,"黑油"],[172800,110000,"黑油"],[172800,115000,"黑油"],[259200,120000,"黑油"],[259200,125000,"黑油"],[259200,130000,"黑油"],[259200,135000,"黑油"],[259200,140000,"黑油"],[345600,145000,"黑油"],[345600,150000,"黑油"],[345600,155000,"黑油"],[345600,160000,"黑油"],[345600,165000,"黑油"],[432000,170000,"黑油"],[432000,175000,"黑油"],[432000,180000,"黑油"],[432000,200000,"黑油"],[432000,220000,"黑油"],[432000,240000,"黑油"],[518400,260000,"黑油"],[561600,280000,"黑油"],[604800,300000,"黑油"],[604800,320000,"黑油"],[604800,340000,"黑油"],[604800,350000,"黑油"],[604800,360000,"黑油"],[604800,370000,"黑油"],[604800,380000,"黑油"],[691200,400000,"黑油"],[691200,410000,"黑油"],[691200,420000,"黑油"],[691200,430000,"黑油"],[691200,450000,"黑油"],[691200,500000,"黑油"],[691200,505000,"黑油"],[691200,510000,"黑油"],[691200,515000,"黑油"],[691200,520000,"黑油"]],"28000005":[[0,0,"夜世界圣水"],[432000,2600000,"夜世界圣水"],[432000,2700000,"夜世界圣水"],[432000,2800000,"夜世界圣水"],[432000,2900000,"夜世界圣水"],[432000,3000000,"夜世界圣水"],[432000,3100000,"夜世界圣水"],[432000,3200000,"夜世界圣水"],[432000,3300000,"夜世界圣水"],[432000,3400000,"夜世界圣水"],[432000,3500000,"夜世界圣水"],[518400,3600000,"夜世界圣水"],[518400,3700000,"夜世界圣水"],[518400,3800000,"夜世界圣水"],[518400,3900000,"夜世界圣水"],[518400,4000000,"夜世界圣水"],[604800,4100000,"夜世界圣水"],[604800,4200000,"夜世界圣水"],[604800,4300000,"夜世界圣水"],[604800,4400000,"夜世界圣水"],[604800,4500000,"夜世界圣水"]],"28000006":[[0,0,"黑油"],[7200,5000,"黑油"],[14400,5500,"黑油"],[28800,6000,"黑油"],[36000,6500,"黑油"],[43200,7000,"黑油"],[50400,7500,"黑油"],[57600,8000,"黑油"],[64800,8500,"黑油"],[72000,10000,"黑油"],[79200,10500,"黑油"],[86400,11000,"黑油"],[86400,11500,"黑油"],[86400,12000,"黑油"],[86400,12500,"黑油"],[86400,13000,"黑油"],[86400,13500,"黑油"],[86400,14000,"黑油"],[86400,14500,"黑油"],[86400,15000,"黑油"],[86400,17000,"黑油"],[86400,19000,"黑油"],[86400,21000,"黑油"],[86400,23000,"黑油"],[86400,25000,"黑油"],[129600,27000,"黑油"],[129600,29000,"黑油"],[129600,31000,"黑油"],[129600,33000,"黑油"],[129600,35000,"黑油"],[172800,36000,"黑油"],[172800,37000,"黑油"],[172800,38000,"黑油"],[172800,39000,"黑油"],[172800,40000,"黑油"],[172800,41000,"黑油"],[172800,42000,"黑油"],[172800,43000,"黑油"],[172800,44000,"黑油"],[172800,45000,"黑油"],[194400,50000,"黑油"],[194400,55000,"黑油"],[194400,60000,"黑油"],[194400,65000,"黑油"],[194400,70000,"黑油"],[259200,75000,"黑油"],[259200,80000,"黑油"],[259200,85000,"黑油"],[259200,90000,"黑油"],[259200,95000,"黑油"],[345600,100000,"黑油"],[345600,105000,"黑油"],[345600,110000,"黑油"],[345600,115000,"黑油"],[345600,120000,"黑油"],[345600,125000,"黑油"],[345600,130000,"黑油"],[345600,135000,"黑油"],[345600,140000,"黑油"],[345600,145000,"黑油"],[432000,150000,"黑油"],[432000,155000,"黑油"],[432000,160000,"黑油"],[432000,165000,"黑油"],[432000,170000,"黑油"],[518400,175000,"黑油"],[518400,180000,"黑油"],[518400,185000,"黑油"],[518400,190000,"黑油"],[518400,195000,"黑油"],[604800,200000,"黑油"],[604800,205000,"黑油"],[604800,210000,"黑油"],[604800,220000,"黑油"],[604800,230000,"黑油"],[604800,240000,"黑油"],[604800,250000,"黑油"],[604800,260000,"黑油"],[604800,270000,"黑油"],[604800,280000,"黑油"],[604800,290000,"黑油"],[604800,300000,"黑油"],[604800,310000,"黑油"],[604800,320000,"黑油"],[604800,330000,"黑油"],[604800,340000,"黑油"],[604800,350000,"黑油"],[604800,360000,"黑油"],[604800,370000,"黑油"],[604800,380000,"黑油"],[691200,400000,"黑油"],[691200,410000,"黑油"],[691200,420000,"黑油"],[691200,430000,"黑油"],[691200,450000,"黑油"],[691200,500000,"黑油"],[691200,505000,"黑油"],[691200,510000,"黑油"],[691200,515000,"黑油"],[691200,520000,"黑油"]],"28000007":[[0,0,"黑油"],[21600,50000,"黑油"],[43200,60000,"黑油"],[86400,70000,"黑油"],[86400,80000,"黑油"],[172800,90000,"黑油"],[172800,100000,"黑油"],[172800,110000,"黑油"],[259200,120000,"黑油"],[259200,130000,"黑油"],[345600,150000,"黑油"],[432000,175000,"黑油"],[432000,200000,"黑油"],[518400,225000,"黑油"],[518400,250000,"黑油"],[604800,275000,"黑油"],[604800,300000,"黑油"],[604800,325000,"黑油"],[604800,350000,"黑油"],[604800,375000,"黑油"],[691200,400000,"黑油"],[691200,415000,"黑油"],[691200,430000,"黑油"],[691200,445000,"黑油"],[691200,460000,"黑油"],[691200,500000,"黑油"],[691200,505000,"黑油"],[691200,510000,"黑油"],[691200,515000,"黑油"],[691200,520000,"黑油"]],"73000000":[[0,0,"黑油"],[86400,20000,"黑油"],[129600,30000,"黑油"],[172800,40000,"黑油"],[216000,50000,"黑油"],[259200,60000,"黑油"],[302400,70000,"黑油"],[345600,80000,"黑油"],[388800,90000,"黑油"],[432000,100000,"黑油"],[475200,110000,"黑油"],[518400,120000,"黑油"],[561600,130000,"黑油"],[604800,140000,"黑油"],[648000,150000,"黑油"]],"73000001":[[0,0,"黑油"],[86400,40000,"黑油"],[129600,50000,"黑油"],[172800,60000,"黑油"],[216000,70000,"黑油"],[259200,80000,"黑油"],[302400,90000,"黑油"],[345600,100000,"黑油"],[388800,110000,"黑油"],[432000,120000,"黑油"],[475200,130000,"黑油"],[518400,140000,"黑油"],[561600,150000,"黑油"],[604800,160000,"黑油"],[648000,170000,"黑油"]],"73000002":[[0,0,"黑油"],[129600,30000,"黑油"],[172800,45000,"黑油"],[259200,60000,"黑油"],[345600,75000,"黑油"],[388800,90000,"黑油"],[432000,105000,"黑油"],[475200,120000,"黑油"],[518400,135000,"黑油"],[561600,150000,"黑油"],[604800,165000,"黑油"],[648000,180000,"黑油"],[648000,195000,"黑油"],[648000,210000,"黑油"],[648000,225000,"黑油"]],"73000003":[[0,0,"黑油"],[129600,50000,"黑油"],[172800,65000,"黑油"],[259200,80000,"黑油"],[345600,95000,"黑油"],[388800,110000,"黑油"],[432000,125000,"黑油"],[475200,140000,"黑油"],[518400,155000,"黑油"],[561600,170000,"黑油"],[604800,200000,"黑油"],[648000,230000,"黑油"],[648000,260000,"黑油"],[648000,290000,"黑油"],[648000,320000,"黑油"]],"73000004":[[0,0,"黑油"],[129600,80000,"黑油"],[172800,95000,"黑油"],[259200,110000,"黑油"],[345600,125000,"黑油"],[388800,140000,"黑油"],[432000,155000,"黑油"],[475200,170000,"黑油"],[518400,180000,"黑油"],[561600,190000,"黑油"]],"73000007":[[0,0,"黑油"],[86400,60000,"黑油"],[129600,75000,"黑油"],[172800,90000,"黑油"],[216000,100000,"黑油"],[259200,110000,"黑油"],[302400,120000,"黑油"],[345600,130000,"黑油"],[388800,140000,"黑油"],[432000,150000,"黑油"],[518400,180000,"黑油"],[604800,200000,"黑油"],[648000,220000,"黑油"],[648000,240000,"黑油"],[648000,260000,"黑油"]],"73000008":[[0,0,"黑油"],[129600,90000,"黑油"],[172800,105000,"黑油"],[259200,120000,"黑油"],[345600,130000,"黑油"],[388800,140000,"黑油"],[432000,150000,"黑油"],[475200,160000,"黑油"],[518400,170000,"黑油"],[561600,180000,"黑油"],[604800,220000,"黑油"],[648000,250000,"黑油"],[691200,280000,"黑油"],[691200,310000,"黑油"],[691200,350000,"黑油"]],"73000009":[[0,0,"黑油"],[129600,70000,"黑油"],[172800,85000,"黑油"],[259200,100000,"黑油"],[345600,115000,"黑油"],[388800,130000,"黑油"],[432000,145000,"黑油"],[475200,160000,"黑油"],[518400,170000,"黑油"],[561600,180000,"黑油"],[604800,200000,"黑油"],[648000,230000,"黑油"],[648000,260000,"黑油"],[648000,290000,"黑油"],[648000,320000,"黑油"]],"73000010":[[0,0,"黑油"],[259200,150000,"黑油"],[345600,160000,"黑油"],[432000,170000,"黑油"],[475200,180000,"黑油"],[518400,190000,"黑油"],[561600,200000,"黑油"],[604800,210000,"黑油"],[648000,220000,"黑油"],[648000,230000,"黑油"]],"73000011":[[0,0,"黑油"],[259200,150000,"黑油"],[345600,160000,"黑油"],[432000,170000,"黑油"],[518400,180000,"黑油"],[604800,190000,"黑油"],[604800,200000,"黑油"],[604800,210000,"黑油"],[648000,220000,"黑油"],[648000,230000,"黑油"],[648000,260000,"黑油"],[691200,290000,"黑油"],[691200,320000,"黑油"],[691200,350000,"黑油"],[691200,380000,"黑油"]],"73000016":[[0,0,"黑油"],[648000,200000,"黑油"],[648000,220000,"黑油"],[648000,240000,"黑油"],[648000,260000,"黑油"],[648000,280000,"黑油"],[648000,300000,"黑油"],[648000,320000,"黑油"],[648000,340000,"黑油"],[648000,360000,"黑油"]],"73000017":[[0,0,"黑油"],[691200,260000,"黑油"],[691200,280000,"黑油"],[691200,300000,"黑油"],[691200,320000,"黑油"],[691200,340000,"黑油"],[691200,360000,"黑油"],[691200,380000,"黑油"],[691200,400000,"黑油"],[691200,420000,"黑油"]],"106000000":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000001":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000002":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000003":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000004":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000005":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000006":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000007":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000008":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000009":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000010":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000011":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000012":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000013":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000014":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000015":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000016":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000017":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000019":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000020":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000022":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000024":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000032":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000034":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000035":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000039":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000040":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000041":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000042":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000043":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000044":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000047":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000048":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000049":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000050":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000051":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000052":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000053":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000056":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000057":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000059":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000060":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000061":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"124000000":[[0,0,"Gems"],[0,500,"Gems"],[0,500,"Gems"],[0,750,"Gems"],[0,750,"Gems"],[0,1000,"Gems"],[0,1000,"Gems"],[0,1000,"Gems"]],"124000001":[[0,0,"Gems"],[0,0,"Gems"],[0,500,"Gems"],[0,500,"Gems"],[0,500,"Gems"],[0,750,"Gems"],[0,750,"Gems"],[0,750,"Gems"],[0,750,"Gems"],[0,1000,"Gems"],[0,1000,"Gems"],[0,1000,"Gems"]],"124000002":[[0,0,"Gems"],[0,100,"Gems"],[0,250,"Gems"],[0,500,"Gems"],[0,1000,"Gems"],[0,1000,"Gems"],[0,1500,"Gems"]],"161000000":[[0,0,"圣水"],[604800,18000000,"圣水"],[777600,22000000,"圣水"],[950400,26000000,"圣水"],[1123200,28000000,"圣水"]],"161000001":[[0,0,"圣水"],[432000,13000000,"圣水"],[604800,16000000,"圣水"],[777600,19000000,"圣水"],[950400,21500000,"圣水"],[1036800,24000000,"圣水"],[1080000,25000000,"圣水"],[1123200,26000000,"圣水"],[1166400,27000000,"圣水"],[1209600,28000000,"圣水"]],"161000008":[[0,0,"圣水"],[604800,18000000,"圣水"],[777600,22000000,"圣水"],[950400,26000000,"圣水"],[1123200,28000000,"圣水"]]};
const nm=id=>GD[id]?GD[id][0]:('ID '+id);
const gmax=id=>GD[id]?GD[id][2]:0;
const gcat=id=>GD[id]?GD[id][3]:'其他';

const icon=(id,lvl,sz)=>{const p=String(id);const lv=(lvl&&(p.startsWith('100')||p.startsWith('120')))?('_'+lvl):'';
 return `<img loading="lazy" alt="" width="${sz||34}" height="${sz||34}" style="vertical-align:middle;object-fit:contain;margin-right:4px" src="icons/${id}${lv}.webp" onerror="if(!this.dataset.f){this.dataset.f=1;this.src='icons/${id}.webp'}else{this.style.display='none'}">`};

// ---- village visualization (Clash Ninja style) ----
function fmtT(sec){if(sec<=0)return'已完成';const d=Math.floor(sec/86400),h=Math.floor(sec%86400/3600),m=Math.floor(sec%3600/60);
 return (d?d+'天':'')+(h?h+'小时':'')+(m||(!d&&!h)?m+'分钟':'')}
function fmtCost(c){if(!c)return'';return c>=1e6?(c/1e6).toFixed(c%1e6?1:0)+'M':c>=1e3?Math.round(c/1e3)+'K':c}
function nextInfo(id,lvl){const a=GL[id];if(!a||lvl>=gmax(id))return null;const e=a[lvl]; // index lvl = reaching lvl+1
 if(!e)return null;return{time:e[0],cost:e[1],res:e[2]}}
function pctBar(p,color){p=Math.max(0,Math.min(100,p));
 return `<div style="height:10px;background:#332619;border-radius:5px;overflow:hidden;flex:1"><i style="display:block;height:100%;width:${p}%;background:${color||'#f5c542'}"></i></div>`}
function itemsOf(data,keys){const out=[];for(const k of keys)for(const it of(data[k]||[]))
 if(it&&it.data!=null)out.push({...it,_sec:k});return out}
function completion(data,keys){let cur=0,max=0;for(const it of itemsOf(data,keys)){
 const m=gmax(it.data);if(!m||it.lvl==null)continue;const cnt=it.cnt||1;
 cur+=Math.min(it.lvl,m)*cnt;max+=m*cnt}
 return max?{pct:cur/max*100,cur,max}:null}
function villageHTML(data){
 const ts=data.timestamp||0,elapsed=Math.max(0,Math.floor(Date.now()/1000)-ts);
 const th=(data.buildings||[]).find(b=>b.data==1000001);
 const bh=(data.buildings2||[]).find(b=>b.data==1000034);
 let h='';
 // upgrade timeline: countdown only + idle/busy per queue
 const cntOf=(arr,ids)=>(arr||[]).reduce((n,b)=>ids.includes(b.data)?n+(b.cnt||1):n,0);
 const hasB=(arr,id)=>(arr||[]).some(b=>b.data==id);
 const queues=[['🔨 建筑工人',['buildings','traps','heroes','guardians'],cntOf(data.buildings,[1000015,1000064])],
  ['🧪 实验室',['units','spells','siege_machines'],hasB(data.buildings,1000007)?1:0],
  ['🐾 战宠屋',['pets'],hasB(data.buildings,1000068)?1:0],
  ['🌙 夜世界工人',['buildings2','traps2','heroes2'],cntOf(data.buildings2,[1000047,1000065,1000078])],
  ['⭐ 星空实验室',['units2'],hasB(data.buildings2,1000046)?1:0]];
 const allUps=[];
 queues.forEach(([q,ks],qi)=>{for(const it of itemsOf(data,ks))if(it.timer)allUps.push({...it,_q:qi})});
 allUps.sort((a,b)=>a.timer-b.timer);
 const maxTimer=Math.max(...allUps.map(u=>u.timer-elapsed),1);
 const qstat=queues.map(([q,ks,cap],qi)=>{const ups=allUps.filter(u=>u._q==qi);
  const busy=ups.filter(u=>u.timer-elapsed>0).length;
  const total=Math.max(cap,busy);return{q,ups,busy,idle:total-busy}});
 const idleTotal=qstat.reduce((n,x)=>n+x.idle,0);
 h+=`<div class="card"><b>⏳ 升级倒计时</b> <span class="muted">共 ${allUps.length} 项升级中${idleTotal?` · <b style="color:#7ee787">空闲 ${idleTotal}</b>`:''} · 每分钟自动刷新</span>`;
 for(const{q,ups,busy,idle}of qstat){if(!ups.length&&!idle)continue;
  const soon=ups.find(u=>u.timer-elapsed>0);
  h+=`<p style="margin:14px 0 2px;display:flex;flex-wrap:wrap;gap:6px;align-items:center"><b>${q}</b>
   <span class="muted">忙碌 ${busy}</span>
   ${idle?`<span style="color:#7ee787;border:1px solid #7ee787;border-radius:999px;padding:0 8px;font-size:13px">空闲 ${idle} · 可安排升级</span>`:'<span class="muted">空闲 0</span>'}
   ${soon&&!idle?`<span class="muted">最快空闲 ${fmtT(soon.timer-elapsed)}后</span>`:''}</p>`;
  h+=ups.map(u=>{const left=u.timer-elapsed;
   return `<div style="margin:8px 0"><div style="display:flex;align-items:center;gap:6px">
    ${icon(u.data,u.lvl,26)}
    <span style="flex:1;min-width:0;overflow-wrap:anywhere">${nm(u.data)} <span class="muted">${u.lvl}→${u.lvl+1}级</span></span>
    <b style="white-space:nowrap;text-align:right;color:${left<=0?'#7ee787':'#f5c542'}">${fmtT(left)}</b></div>
    <div style="margin:4px 0 0 32px">${pctBar(Math.max(left,0)/maxTimer*100,left<=0?'#7ee787':'#f5c542')}</div></div>`}).join('')}
 if(!allUps.length)h+='<p class="muted">没有正在升级的项目，上面空闲的都可以安排起来。</p>';
 h+='</div>';
 // completion card grid
 const cats=[['🏰 建筑',['buildings']],['🪤 陷阱',['traps']],['👑 英雄',['heroes']],['🧪 实验室',['units','spells','siege_machines']],
  ['🐾 战宠',['pets']],['🛡️ 装备',['equipment']],['🌙 夜世界',['buildings2','traps2','units2','heroes2']]];
 const compCards=cats.map(([t,ks])=>{const c=completion(data,ks);if(!c)return'';
  return `<div class="compcard"><div class="t">${t}</div><div class="p">${c.pct.toFixed(1)}%</div>
   <div class="bar"><i style="width:${Math.min(100,c.pct)}%"></i></div></div>`}).join('');
 const walls=(data.buildings||[]).filter(b=>b.data==1000010);
 let wallCard='',wallNote='';
 if(walls.length){const tot=walls.reduce((s,w)=>s+(w.cnt||1),0);
  const wp=walls.reduce((s,w)=>s+w.lvl*(w.cnt||1),0)/(20*tot)*100;
  wallCard=`<div class="compcard"><div class="t">🧱 城墙</div><div class="p">${wp.toFixed(1)}%</div>
   <div class="bar"><i style="width:${Math.min(100,wp)}%;background:#9ecbff"></i></div></div>`;
  wallNote=`<p class="muted">城墙共 ${tot} 段：${walls.map(w=>w.lvl+'级×'+(w.cnt||1)).join('、')} · 完成度按当前等级/公开数据最高等级计算</p>`}
 h+=`<div class="card"><b>📊 村庄完成度</b><div class="compgrid">${compCards}${wallCard}</div>${wallNote}</div>`;
 // heroes horizontal cards
 const heroes=[...(data.heroes||[]),...(data.heroes2||[])];
 if(heroes.length)h+=`<div class="card"><b>👑 英雄</b><div class="herogrid">`+heroes.map(it=>{const m=gmax(it.data);
  const done=m&&it.lvl>=m;
  return `<div class="herocard" style="${done?'border-color:#7ee787':''}">${icon(it.data,it.lvl,62)}
   <div class="hn">${nm(it.data)}</div>
   <div class="hl">${it.lvl}${m?' / '+m:''} 级${done?' ✅':''}</div>
   ${it.timer?'<div style="color:#ffa657;font-size:13px">⏳ 升级中</div>':''}
   <div style="margin-top:7px">${pctBar(m?it.lvl/m*100:0,done?'#7ee787':'#c792ea')}</div></div>`}).join('')+'</div></div>';
 // helpers & guardians
 const hg=[...(data.helpers||[]),...(data.guardians||[])];
 if(hg.length)h+=`<div class="card"><b>🧑‍🔧 助手 / 守护者</b><div class="grid" style="margin-top:10px">`+
  hg.map(it=>`<div class="item">${icon(it.data,it.lvl)}${nm(it.data)} <b>${it.lvl}级</b>${gmax(it.data)?' / '+gmax(it.data):''}</div>`).join('')+'</div></div>';
 // grouped badge grids
 const badge=it=>{const m=gmax(it.data);const done=m&&it.lvl>=m;
  return `<div class="item" style="${done?'border:1px solid #7ee787':''}"><div style="display:flex;gap:8px;align-items:center">${icon(it.data,it.lvl,44)}<div style="min-width:0"><div style="font-weight:700;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${nm(it.data)}</div><div>
  <b>${it.lvl!=null?it.lvl+'级':''}</b>${m?`<span class="muted">/${m}</span>`:''}${it.cnt>1?' ×'+it.cnt:''}
  ${it.supercharge?' ⚡超充'+it.supercharge:''}${it.gear_up?' 🔧改装':''}${it.timer?' <span style="color:#ffa657">⏳升级中</span>':''}${done?' ✅':''}</div></div></div>
  ${m&&it.lvl!=null?`<div style="margin-top:5px">${pctBar(it.lvl/m*100,done?'#7ee787':'#f5c542')}</div>`:''}</div>`};
 const grid=(title,arr)=>{if(!arr||!arr.length)return'';
  let cur=0,mx=0;for(const it of arr){const m=gmax(it.data);if(m&&it.lvl!=null){cur+=Math.min(it.lvl,m)*(it.cnt||1);mx+=m*(it.cnt||1)}}
  const pct=mx?Math.round(cur/mx*100):null;
  return `<div class="card vsec"><div class="sec-title"><b>${title}</b>${pct!=null?`<span class="badge">完成度 ${pct}%</span>`:''}</div><div class="grid" style="margin-top:12px">${arr.map(badge).join('')}</div></div>`};
 const byCat={};for(const it of(data.buildings||[])){const c=gcat(it.data);(byCat[c]=byCat[c]||[]).push(it)}
 for(const c of['防御','资源','军队','城墙','工人','其他','大本营','助手'])
  if(byCat[c])h+=grid('🏰 建筑 · '+c,byCat[c]);
 h+=grid('🪤 陷阱',data.traps);
 h+=grid('⚔️ 兵种',data.units);h+=grid('🛒 攻城机器',data.siege_machines);
 h+=grid('🧪 法术',data.spells);h+=grid('🐾 战宠',data.pets);h+=grid('🛡️ 英雄装备',data.equipment);
 const byCat2={};for(const it of(data.buildings2||[])){const c=gcat(it.data);(byCat2[c]=byCat2[c]||[]).push(it)}
 for(const c of Object.keys(byCat2))h+=grid('🌙 夜世界 · '+c,byCat2[c]);
 h+=grid('🌙 夜世界陷阱',data.traps2);h+=grid('🌙 夜世界兵种',data.units2);
 // upgrade plan: not maxed, grouped, with next level time/cost from public game data
 const plan=[];
 for(const it of itemsOf(data,['buildings','traps','heroes','units','spells','siege_machines','pets','equipment','buildings2','traps2','units2','heroes2'])){
  const m=gmax(it.data);if(!m||it.lvl==null||it.lvl>=m||it.data==1000010)continue;
  plan.push(it)}
 const seen=new Set(),uniq=plan.filter(it=>{const k=it.data+'/'+it.lvl;if(seen.has(k))return false;seen.add(k);return true});
 uniq.sort((a,b)=>(a.lvl/gmax(a.data))-(b.lvl/gmax(b.data)));
 h+=`<div class="card plancard"><b>🗂️ 升级计划视角</b><p class="muted">未满级项目 ${uniq.length} 类，按完成比例从低到高；下一级时长/费用来自公开游戏数据（未计金卡/活动折扣）</p>
 <table><tr><th>项目</th><th>等级</th><th>完成度</th><th>下一级</th></tr>
 ${uniq.slice(0,60).map(it=>{const n=nextInfo(it.data,it.lvl);
  return `<tr><td>${icon(it.data,it.lvl,28)}${nm(it.data)}${it.cnt>1?' ×'+it.cnt:''}${it.timer?' ⏳':''}</td><td>${it.lvl}/${gmax(it.data)}</td>
  <td style="min-width:90px"><div class="row" style="flex-wrap:nowrap">${pctBar(it.lvl/gmax(it.data)*100)}<span class="muted">${Math.round(it.lvl/gmax(it.data)*100)}%</span></div></td>
  <td class="muted">${n?(n.time?fmtT(n.time):'')+(n.cost?' · '+fmtCost(n.cost)+' '+n.res:''):'-'}</td></tr>`}).join('')}
 </table>${uniq.length>60?'<p class="muted">仅显示前 60 项</p>':''}</div>`;
 h+=`<div class="card"><b>其他</b><p class="muted">装饰 ${(data.decos||[]).length} 类 · 皮肤 ${(data.skins||[]).length} · 场景 ${(data.sceneries||[]).length} · 表情 ${(data.emotes||[]).length}</p></div>`;
 return h;
}


let pw=sessionStorage.getItem('cocPw')||'',curData=null,snapTs=0;
const $=id=>document.getElementById(id);

function fmt(sec){if(sec<=0)return'已完成';const d=Math.floor(sec/86400),h=Math.floor(sec%86400/3600),m=Math.floor(sec%3600/60);
 return (d?d+'天':'')+(h?h+'小时':'')+m+'分钟'}
async function load(id){let d;const meR=await fetch('api/me');
 if(meR.ok){const me=(await meR.json()).user;const uid=new URLSearchParams(location.search).get('user')||me.id;
  const r=await fetch('api/village/user/'+uid+(id?'?id='+id:''));d=await r.json();
  if(!r.ok){document.getElementById('snapInfo').textContent=d.error||'无权查看';return}}
 else{const r=await fetch('api/village'+(id?'?id='+id:''));d=await r.json()}
 $('snapSel').innerHTML=d.snapshots.map(s=>`<option value="${s.id}">${new Date(s.ts*1000).toLocaleString('zh-CN')} · ${s.tag||''}</option>`).join('');
 if(id)$('snapSel').value=id;
 const iw=$('importWrap'),ib=$('importBtn');
 if(iw&&ib){if(d.snapshots&&d.snapshots.length){ib.classList.remove('pulse')}else{ib.classList.add('pulse');iw.open=true}}
 curData=d.data;render()}
function overallPct(d){let cur=0,mx=0;
 for(const k of['buildings','traps','heroes','units','spells','siege_machines','pets','equipment','buildings2','traps2','units2','heroes2'])
  for(const it of(d[k]||[])){const m=gmax(it.data);if(m&&it.lvl!=null&&it.data!=1000010){cur+=Math.min(it.lvl,m)*(it.cnt||1);mx+=m*(it.cnt||1)}}
 return mx?cur/mx*100:0}
function filterVillage(q){q=(q||'').trim();
 document.querySelectorAll('#viz .item,#viz .herocard').forEach(el=>{
  el.style.display=(!q||el.textContent.includes(q))?'':'none'});
 document.querySelectorAll('#viz .vsec').forEach(sec=>{
  const any=[...sec.querySelectorAll('.item')].some(el=>el.style.display!='none');
  sec.style.display=any?'':'none'})}
function render(){const d=curData;$('unlockBtn').textContent=pw?'🔒 锁定':'🔓 管理员解锁';
 if(!d){$('snapInfo').textContent='还没有数据，点上方金色导入按钮粘贴一份 JSON';return}
 snapTs=d.timestamp||0;
 $('snapInfo').textContent='数据导出于 '+new Date(snapTs*1000).toLocaleString('zh-CN');
 const th=(d.buildings||[]).find(b=>b.data==1000001);
 $('th').textContent=th?th.lvl+'本':'-';
 $('thIcon').innerHTML=th?icon(1000001,th.lvl,104):'';
 $('tag').textContent=d.tag||'-';
 const bh=(d.buildings2||[]).find(b=>b.data==1000034)||(d.buildings2||[])[0];
 $('bh').textContent=bh?bh.lvl+'级':'-';
 const ups=itemsOf(d,['buildings','traps','spells','pets','heroes','units','siege_machines','buildings2','traps2','units2','heroes2','guardians']).filter(it=>it.timer);
 ups.sort((a,b)=>a.timer-b.timer);$('upCount').textContent=ups.length;
 const elapsed=Math.max(0,Math.floor(Date.now()/1000)-snapTs);
 $('soon').textContent=ups.length?fmtT(ups[0].timer-elapsed):'—';
 const pct=overallPct(d),C=2*Math.PI*52;
 $('ring').innerHTML=`<svg width="118" height="118"><circle cx="59" cy="59" r="52" fill="none" stroke="#332619" stroke-width="11"/>
  <circle cx="59" cy="59" r="52" fill="none" stroke="#f5c542" stroke-width="11" stroke-linecap="round"
   stroke-dasharray="${C}" stroke-dashoffset="${C*(1-Math.min(100,pct)/100)}"/></svg>
  <div class="rc"><b>${pct.toFixed(1)}%</b><span>总完成度</span></div>`;
 document.getElementById('viz').innerHTML=villageHTML(d);
 const q=$('vSearch').value;if(q)filterVillage(q);
}
setInterval(()=>{if(curData)render()},60000);
function unlock(){if(pw){pw='';sessionStorage.removeItem('cocPw');render();return}
 const v=prompt('输入管理员密码');if(v){pw=v;sessionStorage.setItem('cocPw',v);render()}}
$('fileIn').onchange=async e=>{const f=e.target.files[0];if(f)$('jsonIn').value=await f.text()};
async function importJson(){let data;try{data=JSON.parse($('jsonIn').value)}
 catch(e){$('msg').textContent='JSON 格式不对，检查是否粘贴完整';return}
 const r=await fetch('api/village/import',{method:'POST',headers:{'Content-Type':'application/json','X-Admin-Password':pw},
  body:JSON.stringify({data})});const d=await r.json().catch(()=>({}));
 if(!r.ok){$('msg').textContent=d.error||'提交失败';return}
 $('msg').textContent='已更新：'+(d.tag||'')+' '+new Date(d.ts*1000).toLocaleString('zh-CN');
 $('jsonIn').value='';load(d.id)}
load();
</script></body></html>"""

APP_PAGE = r"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>部落冲突联盟管理</title>
<style>
:root{--bg:#12100d;--bg2:#1a1510;--card:#221a12;--card2:#2c2114;--line:#4a3820;--line2:#6b532e;--txt:#f5ecd7;--mut:#b8a888;--gold:#f5c542;--gold2:#ffdf8a;--green:#7ee787;--orange:#ffa657;--blue:#79c0ff;--grey:#8b949e;--red:#ff7b72;--r:16px;--shadow:0 6px 24px rgba(0,0,0,.45)}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html{scroll-behavior:smooth}
body{margin:0;font-family:system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;background:radial-gradient(900px 420px at 50% -120px,#3a2a12 0%,var(--bg) 60%);color:var(--txt);min-height:100vh}
.wrap{max-width:960px;margin:0 auto;padding:14px 14px 96px}
@media(min-width:760px){.wrap{padding-bottom:40px}}
h1{font-size:23px;margin:6px 0;color:var(--gold);letter-spacing:.5px}
h2{font-size:18px;margin:4px 0 10px}h3{margin:6px 0 10px}
a{color:var(--gold);text-decoration:none}
.card{background:linear-gradient(180deg,#261d13,#20180f);border:1px solid var(--line);border-radius:var(--r);padding:16px;margin:12px 0;box-shadow:var(--shadow)}
.card>h2,.card>b:first-child{font-size:16px}
button,select,input,textarea{background:#332619;color:var(--txt);border:1px solid var(--line2);border-radius:10px;padding:10px 14px;font-size:15px;min-height:42px;font-family:inherit}
button{cursor:pointer;transition:transform .08s,background .15s,box-shadow .15s}
button:active{transform:scale(.96)}
button:hover{border-color:var(--gold)}
button.gold{background:linear-gradient(180deg,var(--gold2),var(--gold));color:#241a08;font-weight:700;border:none;box-shadow:0 3px 12px rgba(245,197,66,.35)}
button.danger{border-color:#7a3a34;color:var(--red)}
button.ghost{background:transparent}
button:disabled{opacity:.55;pointer-events:none}
input:focus,select:focus,textarea:focus{outline:2px solid rgba(245,197,66,.55);border-color:var(--gold)}
table{width:100%;border-collapse:collapse}
td,th{padding:9px 6px;border-bottom:1px solid #3a2c1a;text-align:left;font-size:14px;vertical-align:middle}
th{color:var(--mut);font-weight:600;font-size:13px}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.muted{color:var(--mut);font-size:13px;line-height:1.55}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(158px,1fr));gap:10px}
@media(max-width:520px){.grid{grid-template-columns:repeat(auto-fill,minmax(128px,1fr))}}
.item{background:var(--card2);border:1px solid #3d2d18;border-radius:12px;padding:10px;font-size:14px;line-height:1.45;overflow:hidden}
.item b{color:var(--gold)}
.item img{width:42px;height:42px}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(118px,1fr));gap:10px}
.stat{text-align:center;background:var(--card2);border:1px solid #3d2d18;border-radius:14px;padding:14px 8px}
.stat b{font-size:30px;color:var(--gold);display:block;line-height:1.15}
.stat span{color:var(--mut);font-size:13px}
label{display:block;margin:12px 0 5px;font-size:13px;color:var(--mut)}
form input{width:100%}
.badge{display:inline-block;background:#4a3820;border:1px solid var(--line2);border-radius:999px;padding:2px 10px;font-size:12px;color:var(--gold2);vertical-align:middle}
.badge.leader{background:linear-gradient(180deg,#8a6a1c,#6b5210);color:#fff3cf}
.chip{display:inline-flex;align-items:center;gap:4px;border-radius:999px;padding:5px 12px;font-size:13px;border:1px solid var(--line2);background:#332619;cursor:pointer;min-height:34px}
.chip.on{background:var(--gold);color:#241a08;font-weight:700;border-color:var(--gold)}
.st{display:inline-block;border-radius:999px;padding:3px 11px;font-size:13px;font-weight:600;cursor:pointer;border:1px solid transparent;min-height:30px}
.st-已报名{background:rgba(126,231,135,.16);color:var(--green);border-color:rgba(126,231,135,.5)}
.st-待确认{background:rgba(245,197,66,.15);color:var(--gold2);border-color:rgba(245,197,66,.5)}
.st-替补{background:rgba(121,192,255,.15);color:var(--blue);border-color:rgba(121,192,255,.5)}
.st-请假{background:rgba(139,148,158,.16);color:var(--grey);border-color:rgba(139,148,158,.5)}
.bar{height:14px;background:#332619;border-radius:7px;overflow:hidden}
.bar i{display:block;height:100%;background:linear-gradient(90deg,#d9a521,var(--gold));border-radius:7px;transition:width .5s}
.topbar{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:6px 0 2px}
.nav{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0}
.nav button{border-radius:999px;padding:9px 16px}
.nav button.on{background:linear-gradient(180deg,var(--gold2),var(--gold));color:#241a08;font-weight:700;border:none}
.bottomnav{display:none}
@media(max-width:759px){
 .nav{display:none}
 .bottomnav{display:flex;position:fixed;left:0;right:0;bottom:0;z-index:50;background:rgba(24,18,11,.96);backdrop-filter:blur(8px);border-top:1px solid var(--line);padding:6px 4px calc(6px + env(safe-area-inset-bottom))}
 .bottomnav button{flex:1;background:none;border:none;color:var(--mut);font-size:11px;padding:5px 0 3px;min-height:50px;border-radius:12px;line-height:1.3}
 .bottomnav button .ic{display:block;font-size:20px;line-height:1.2}
 .bottomnav button.on{color:var(--gold);background:rgba(245,197,66,.12);font-weight:700}
}
.hero{display:flex;gap:14px;align-items:center}
.avatar{width:58px;height:58px;flex:none;border-radius:50%;background:linear-gradient(160deg,#8a6a1c,#4a3820);border:2px solid var(--gold);display:flex;align-items:center;justify-content:center;font-size:26px;font-weight:800;color:#fff3cf;overflow:hidden}
.avatar img{width:100%;height:100%;object-fit:contain}
.quick{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:10px;margin-top:14px}
.quick button{padding:16px 10px;font-size:16px;font-weight:700;border-radius:14px;background:var(--card2)}
.quick button .ic{display:block;font-size:24px;margin-bottom:5px}
.mcard{background:var(--card2);border:1px solid #3d2d18;border-radius:14px;padding:13px 14px;margin:10px 0}
.mcard .head{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.clanprofile{background:linear-gradient(160deg,#2e2110,#1d150b);border:1px solid var(--line2);border-radius:14px;padding:11px 12px;margin:8px 0;box-shadow:var(--shadow)}
.clan-cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(430px,100%),1fr));gap:10px;margin:8px 0;align-items:start}
.clan-cards .clanprofile{margin:0}
.clanprofile.sel{border-color:var(--gold);box-shadow:0 0 0 2px rgba(245,197,66,.35),var(--shadow)}
.clanprofile.clickable{cursor:pointer}
.mine-badge{background:linear-gradient(180deg,#f5c542,#d99a16);color:#2a1c05;font-weight:800;border-radius:999px;padding:1px 8px;font-size:11px;margin-left:6px;vertical-align:2px;white-space:nowrap}
.foldbar{width:100%;display:flex;align-items:center;justify-content:space-between;gap:10px;background:rgba(0,0,0,.28);border:1px solid #3d2d18;border-radius:10px;padding:9px 12px;margin:9px 0 0;color:var(--text);font-size:14px;font-weight:700;cursor:pointer;text-align:left;min-height:40px}
.foldbar .arr{color:var(--gold);font-size:16px;transition:transform .2s}
.foldbar.open .arr{transform:rotate(180deg)}
.foldbody{display:none}
.foldbody.open{display:block}
.clanprofile .cp-head{display:flex;gap:10px;align-items:center;flex-wrap:nowrap}
.clanbadge{width:50px;height:50px;flex:none;border-radius:12px;background:radial-gradient(circle at 50% 35%,#6b4d9e,#3a2a63 70%);border:2px solid var(--gold);display:flex;flex-direction:column;align-items:center;justify-content:center;color:#fff3cf}
.clanbadge b{font-size:20px;line-height:1.05}
.clanbadge span{font-size:10px;color:var(--gold2)}
.cp-main{flex:1;min-width:0}
.cp-name{font-size:17px;font-weight:800;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.cp-sub{color:var(--mut);font-size:12.5px;margin-top:2px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.cp-tag{cursor:pointer}
.cp-tag:hover{color:var(--gold)}
.cp-edit{flex:none;width:36px;height:36px;min-height:36px;padding:0;border-radius:10px;font-size:15px}
.cp-desc{margin:8px 0 0;font-size:13px;color:var(--mut);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;cursor:pointer}
.cp-desc.open{white-space:normal;line-height:1.6}
.cp-meta{margin-top:7px;font-size:12.5px;color:var(--mut);line-height:1.7}
.cp-meta b{color:var(--gold);font-weight:700}
.cp-capbar{height:4px;border-radius:99px;background:rgba(255,255,255,.12);margin-top:5px;overflow:hidden}
.cp-capbar i{display:block;height:100%;background:linear-gradient(90deg,#d99a16,#f5c542);border-radius:99px}
.cp-members{margin-top:2px}
.cp-mstat{font-size:12.5px;color:var(--mut);margin:9px 2px 2px;line-height:1.7}
.cp-mstat b{color:var(--gold)}
.mrow{display:flex;align-items:center;gap:9px;padding:7px 2px;border-bottom:1px solid rgba(255,255,255,.06)}
.mrow:last-child{border-bottom:none}
.mrow .avatar{width:34px;height:34px;font-size:15px;border-width:1.5px}
.mrow .mn{flex:1;min-width:0}
.mrow .mn .name{font-size:14.5px;font-weight:700}
.mrow .mn .muted{font-size:12px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.mrow button{flex:none;min-height:34px;padding:5px 11px;font-size:13px;border-radius:9px}

.mcard .name{font-size:16px;font-weight:700}
dialog{background:#241b11;color:var(--txt);border:1px solid var(--line2);border-radius:18px;max-width:min(94vw,460px);width:100%;box-shadow:var(--shadow);padding:20px}
dialog::backdrop{background:rgba(0,0,0,.65)}
dialog label{display:block;margin:10px 0 4px;font-size:13px;color:var(--mut)}
dialog input,dialog select,dialog textarea{width:100%}
#toast{position:fixed;left:50%;bottom:96px;transform:translateX(-50%) translateY(16px);background:#2e5c34;color:#eaffea;padding:12px 20px;border-radius:999px;font-size:15px;font-weight:600;opacity:0;pointer-events:none;transition:.25s;z-index:99;box-shadow:var(--shadow);max-width:92vw;text-align:center}
#toast.show{opacity:1;transform:translateX(-50%) translateY(0)}
#toast.err{background:#7a2e28}
@media(min-width:760px){#toast{bottom:36px}}
.skel{border-radius:12px;background:linear-gradient(100deg,#2c2114 40%,#3d2d18 50%,#2c2114 60%);background-size:200% 100%;animation:sk 1.2s infinite;height:88px;margin:12px 0}
@keyframes sk{to{background-position:-200% 0}}
.spin{display:inline-block;width:16px;height:16px;border:2px solid rgba(245,197,66,.35);border-top-color:var(--gold);border-radius:50%;animation:sp .7s linear infinite;vertical-align:-3px;margin-right:6px}
@keyframes sp{to{transform:rotate(360deg)}}
.empty{text-align:center;padding:30px 16px;color:var(--mut)}
.empty .ic{font-size:40px;display:block;margin-bottom:8px}
details.sec>summary{cursor:pointer;font-size:16px;font-weight:700;padding:4px 0;list-style:none}
details.sec>summary::-webkit-details-marker{display:none}
details.sec>summary::after{content:'▾';float:right;color:var(--mut)}
details.sec:not([open])>summary::after{content:'▸'}
/* ===== 导入 JSON 大按钮 ===== */
details.sec.importwrap,details.importbar.importwrap{border:none;background:none;padding:0}
details.importwrap>summary.importbtn{display:flex;align-items:center;gap:12px;width:100%;box-sizing:border-box;min-height:66px;padding:14px 18px;border-radius:14px;background:linear-gradient(180deg,var(--gold2),var(--gold));color:#241a08;cursor:pointer;list-style:none;box-shadow:0 4px 16px rgba(245,197,66,.4);-webkit-tap-highlight-color:transparent}
details.importwrap>summary.importbtn::-webkit-details-marker{display:none}
details.importwrap>summary.importbtn::after{content:none}
details.importwrap>summary.importbtn:active{transform:scale(.99)}
.importbtn .ib-ic{font-size:27px;line-height:1;flex:none}
.importbtn .ib-tx{flex:1;min-width:0;text-align:left}
.importbtn .ib-t{display:block;font-size:19px;font-weight:800;line-height:1.25}
.importbtn .ib-s{display:block;font-size:13px;font-weight:600;opacity:.78;margin-top:2px}
.importbtn .ib-arrow{flex:none;font-size:20px;font-weight:800;transition:transform .25s}
details.importwrap[open]>summary.importbtn .ib-arrow{transform:rotate(180deg)}
.importbtn .ib-open{display:none}
details.importwrap[open]>summary.importbtn .ib-open{display:inline}
details.importwrap[open]>summary.importbtn .ib-closed{display:none}
@keyframes ibPulse{0%,100%{box-shadow:0 4px 16px rgba(245,197,66,.4)}50%{box-shadow:0 4px 30px rgba(245,197,66,.9)}}
details.importwrap:not([open])>summary.importbtn.pulse{animation:ibPulse 1.6s ease-in-out infinite}
@media(prefers-reduced-motion:reduce){details.importwrap>summary.importbtn.pulse{animation:none}}
details.importwrap .body{padding:14px 2px 4px}

.hist{display:flex;gap:8px;flex-wrap:wrap}
.hist button{border-radius:999px}
.hist button.on{background:linear-gradient(180deg,var(--gold2),var(--gold));color:#241a08;font-weight:700;border:none}
textarea{width:100%;line-height:1.5}
.searchbar{display:flex;gap:8px;flex-wrap:wrap;margin:12px 0}
.searchbar input{flex:1;min-width:150px}
.ringwrap{display:flex;gap:16px;align-items:center;flex-wrap:wrap}
.err{color:var(--red);font-size:14px;min-height:20px}
.ok{color:var(--green)}

/* ===== sidebar layout ===== */
.sidebar{display:none}
.mgrid{display:grid;grid-template-columns:1fr;gap:10px;margin-top:10px}
.mgrid .mcard{margin:0}
#viz,#villageBody{display:grid;grid-template-columns:1fr;gap:0}
#authView{display:grid;grid-template-columns:1fr;gap:14px;align-items:start}
#authView .card{margin:0}
@media(min-width:768px) and (max-width:1023px){.wrap{max-width:1020px}}
@media(min-width:1024px){
 .sidebar{display:flex;flex-direction:column;position:fixed;left:0;top:0;bottom:0;width:230px;z-index:60;
  background:linear-gradient(180deg,#211809,#150e06);border-right:1px solid var(--line);padding:22px 14px 16px;overflow-y:auto}
 .sidebar .logo{font-size:19px;font-weight:800;color:var(--gold);line-height:1.35;padding:2px 8px 16px;border-bottom:1px solid var(--line);margin-bottom:14px}
 .sidebar .logo small{display:block;font-size:12px;color:var(--mut);font-weight:400;margin-top:3px}
 .snav{display:flex;flex-direction:column;gap:5px}
 .snav button,.snav a{display:flex;align-items:center;gap:11px;width:100%;text-align:left;background:transparent;border:1px solid transparent;
  color:var(--txt);border-radius:12px;padding:12px 13px;font-size:15px;min-height:46px;cursor:pointer;text-decoration:none}
 .snav button:hover,.snav a:hover{background:rgba(245,197,66,.08);border-color:var(--line)}
 .snav button.on,.snav a.on{background:linear-gradient(90deg,rgba(245,197,66,.22),rgba(245,197,66,.06));border-color:var(--line2);color:var(--gold2);font-weight:700}
 .snav .ic{font-size:19px;width:24px;text-align:center;flex:none}
 .side-user{margin-top:auto;border-top:1px solid var(--line);padding-top:14px}
 .side-user .who{display:flex;gap:10px;align-items:center;padding:0 6px 10px}
 .side-user .avatar{width:42px;height:42px;font-size:19px}
 .side-user .row button{flex:1;padding:8px 4px;font-size:13px;min-height:38px}
 .wrap{max-width:1440px;margin:0 0 0 230px;padding:24px 30px 52px}
 .nav{display:none!important}
 #topMe{display:none}
 .topbar h1{font-size:21px}
 .grid{grid-template-columns:repeat(auto-fill,minmax(134px,1fr))}
 .mgrid{grid-template-columns:repeat(auto-fill,minmax(min(330px,100%),1fr))}
 #homeStats{display:grid;grid-template-columns:1fr 1fr;gap:14px;align-items:start}
 #homeStats .card{margin:0}
 #authView{grid-template-columns:1fr 1fr;max-width:980px}
 #viz,#villageBody{grid-template-columns:1fr 1fr;gap:14px;align-items:start}
 #viz .card,#villageBody .card{margin:0}
 #viz .vsec,#viz .plancard,#villageBody .vsec,#villageBody .plancard{grid-column:1/-1}
 .league-cols{display:grid;grid-template-columns:400px 1fr;gap:14px;align-items:start}
 .league-cols .card{margin:0}
 .stats{grid-template-columns:repeat(auto-fit,minmax(150px,1fr))}
}
</style></head><body><aside class="sidebar" id="sidebar"></aside><div class="wrap">
<div class="topbar"><h1>⚔️ 部落冲突联盟管理</h1><span id="topMe"></span></div>
<div id="authView" style="display:none">
 <div class="card"><h2>👋 登录</h2>
  <form onsubmit="login(event)"><label>用户名</label><div style="position:relative"><input id="liUser" required autocomplete="off" placeholder="输入名字的一部分，如：乐之" oninput="suggestUser(this.value)" onfocus="suggestUser(this.value)"><div id="liSug" style="display:none;position:absolute;left:0;right:0;top:calc(100% + 4px);z-index:50;background:var(--card2);border:1px solid var(--line2);border-radius:12px;overflow:hidden;box-shadow:var(--shadow)"></div></div>
  <label>密码</label><input id="liPw" type="password" required autocomplete="current-password" placeholder="输入密码">
  <div class="err" id="liMsg"></div>
  <button class="gold" id="liBtn" style="width:100%;font-size:16px">登录</button></form>
  <p class="muted" id="regClosedNote" style="text-align:center;margin:12px 0 2px">账号由盟主统一创建，如需账号请联系盟主。</p></div>
 <div class="card" id="registerCard" style="display:none"><h2>📝 注册新账号</h2>
  <p class="muted">注册时必须选择你所在的部落，并导入游戏导出的村庄 JSON，注册成功直接加入该部落（普通成员，职位由盟主后续调整）。</p>
  <form onsubmit="register(event)"><label>用户名（登录用，建议用游戏名）</label><input id="rgUser" required autocomplete="username" placeholder="如 乐之城">
  <label>显示名（游戏昵称，可空）</label><input id="rgName" placeholder="如 乐之城">
  <label>所在部落（必选）</label><select id="rgClan" required style="width:100%"><option value="">— 请选择你所在的部落 —</option></select>
  <label>密码（至少6位）</label><input id="rgPw" type="password" required autocomplete="new-password" placeholder="至少6位">
  <label>确认密码</label><input id="rgPw2" type="password" required autocomplete="new-password" placeholder="再输入一次密码">
  <label>村庄 JSON（必填，游戏内导出后粘贴）</label>
  <details class="sec" style="margin:4px 0 10px;border:1px solid var(--line);border-radius:12px;padding:10px 12px"><summary>📖 怎么导出 JSON？点这里看教程</summary>
  <ol style="margin:10px 0;padding-left:22px;line-height:1.9">
  <li>游戏里点右上角<b>设置</b>（齿轮图标）</li>
  <li>拉到最下面，点<b>「更多设置」</b><br><img loading="lazy" src="tutorial/step-more-settings.jpg" alt="设置页拉到最下面点更多设置" title="点击放大" style="width:100%;max-width:640px;border-radius:10px;border:1px solid var(--line);cursor:zoom-in;display:block;margin:6px 0" onclick="window.open(this.src,'_blank')"></li>
  <li>找到<b>「数据导出」</b>，点「以JSON格式导出村庄数据」旁边的<b>「复制」</b><br><img loading="lazy" src="tutorial/step-export.jpg" alt="数据导出点复制" title="点击放大" style="width:100%;max-width:640px;border-radius:10px;border:1px solid var(--line);cursor:zoom-in;display:block;margin:6px 0" onclick="window.open(this.src,'_blank')"></li>
  <li>回到本页，把复制的内容粘贴到下面的框里</li>
  </ol>
  <p class="muted">导出数据只含村庄建筑/兵种等级和玩家标签，不含账号密码，放心粘贴。图片点一下可放大。</p>
  </details>
  <textarea id="rgJson" required style="height:130px" placeholder='粘贴 {"tag":"#...","buildings":[...]}'></textarea>
  <div class="row" style="margin-top:8px"><label style="margin:0"><span class="chip">📁 或选择 JSON 文件</span><input type="file" accept=".json,.txt" style="display:none" onchange="readRegFile(this)"></label>
  <span class="muted" id="rgJsonTip"></span></div>
  <div class="err" id="rgMsg"></div>
  <button class="gold" id="rgBtn" style="width:100%;font-size:16px">注册并进入</button></form></div>
</div>
<div id="mainView" style="display:none">
 <div class="nav" id="nav"></div>
 <div id="backBar"></div>
 <div id="view"></div>
</div>
<p class="muted" style="text-align:center;margin:22px 0 6px">游戏图标素材来源：<a href="https://assets.clashk.ing" target="_blank" rel="noopener">ClashKing Assets</a></p>
</div>
<nav class="bottomnav" id="bottomNav" style="display:none"></nav>
<div id="toast"></div>
<dialog id="modal"></dialog>
<script>
const GD={"1000000":["兵营","Army Camp",14,"军队","home"],"1000001":["大本营","Town Hall",19,"大本营","home"],"1000002":["圣水收集器","Elixir Collector",18,"资源","home"],"1000003":["圣水瓶","Elixir Storage",20,"资源","home"],"1000004":["金矿","Gold Mine",18,"资源","home"],"1000005":["金库","Gold Storage",20,"资源","home"],"1000006":["训练营","Barracks",19,"军队","home"],"1000007":["实验室","Laboratory",17,"军队","home"],"1000008":["加农炮","Cannon",21,"防御","home"],"1000009":["箭塔","Archer Tower",21,"防御","home"],"1000010":["城墙","Wall",20,"城墙","home"],"1000011":["法师塔","Wizard Tower",17,"防御","home"],"1000012":["防空火箭","Air Defense",17,"防御","home"],"1000013":["迫击炮","Mortar",18,"防御","home"],"1000014":["部落城堡","Clan Castle",15,"军队","home"],"1000015":["建筑工人小屋","Builder's Hut",9,"工人","home"],"1000019":["隐藏电磁塔","Hidden Tesla",18,"防御","home"],"1000020":["法术工厂","Spell Factory",10,"军队","home"],"1000021":["连弩","X-Bow",14,"防御","home"],"1000023":["黑油钻井","Dark Elixir Drill",12,"资源","home"],"1000024":["黑油罐","Dark Elixir Storage",14,"资源","home"],"1000026":["黑训练营","Dark Barracks",13,"军队","home"],"1000027":["地狱塔","Inferno Tower",12,"防御","home"],"1000028":["空气炮","Air Sweeper",7,"防御","home"],"1000029":["黑法术工厂","Dark Spell Factory",8,"军队","home"],"1000031":["天鹰火炮","Eagle Artillery",7,"防御","home"],"1000032":["炸弹塔","Bomb Tower",13,"防御","home"],"1000033":["城墙","Wall",10,"城墙","builderBase"],"1000034":["建筑大师大本营","Builder Hall",10,"大本营","builderBase"],"1000035":["圣水收集器","Elixir Collector",10,"资源","builderBase"],"1000036":["圣水瓶","Elixir Storage",10,"资源","builderBase"],"1000037":["金矿","Gold Mine",10,"资源","builderBase"],"1000038":["金库","Gold Storage",10,"资源","builderBase"],"1000039":["钟楼","Clock Tower",10,"资源","builderBase"],"1000040":["夜世界训练营","Builder Barracks",12,"军队","builderBase"],"1000041":["双管加农炮","Double Cannon",10,"防御","builderBase"],"1000042":["兵营","Army Camp",1,"军队","builderBase"],"1000043":["隐藏电磁塔","Hidden Tesla",10,"防御","builderBase"],"1000044":["加农炮","Cannon",10,"防御","builderBase"],"1000045":["多管迫击炮","Multi Mortar",10,"防御","builderBase"],"1000046":["星空实验室","Star Laboratory",10,"军队","builderBase"],"1000047":["B.O.T.O’s Shack","B.O.T.O’s Shack",1,"工人","builderBase"],"1000048":["箭塔","Archer Tower",10,"防御","builderBase"],"1000049":["增援兵营","Reinforcement Camp",1,"军队","builderBase"],"1000050":["烟花炮","Firecrackers",10,"防御","builderBase"],"1000051":["守卫哨所","Guard Post",10,"军队","builderBase"],"1000052":["超级电磁塔","Mega Tesla",10,"防御","builderBase"],"1000053":["战争机器","Battle Machine",1,"军队","builderBase"],"1000054":["Air Bombs","Air Bombs",10,"防御","builderBase"],"1000055":["粉碎机","Crusher",10,"防御","builderBase"],"1000056":["熔岩火炮","Roaster",10,"防御","builderBase"],"1000057":["巨型加农炮","Giant Cannon",10,"防御","builderBase"],"1000058":["宝石矿井","Gem Mine",10,"资源","builderBase"],"1000059":["攻城机器工坊","Workshop",9,"军队","home"],"1000063":["熔岩发射器","Lava Launcher",10,"防御","builderBase"],"1000064":["B.O.B小屋","B.O.B's Hut",1,"工人","home"],"1000065":["B.O.B控制台","B.O.B Control",5,"资源","builderBase"],"1000067":["投石炮","Scattershot",7,"防御","home"],"1000068":["战宠小屋","Pet House",12,"军队","home"],"1000070":["铁匠铺","Blacksmith",10,"军队","home"],"1000071":["英雄殿堂","Hero Hall",13,"军队","home"],"1000072":["法术塔","Spell Tower",4,"防御","home"],"1000077":["巨石碑","Monolith",5,"防御","home"],"1000078":["O.T.T.O前哨站","O.T.T.O's Outpost",10,"大本营","builderBase"],"1000079":["多重齿轮塔","Multi-Gear Tower",4,"防御","home"],"1000080":["战宠直升机","Battle Copter",1,"军队","builderBase"],"1000081":["连弩","X-Bow",5,"防御","builderBase"],"1000082":["治疗小屋","Healing Hut",6,"军队","builderBase"],"1000084":["多重箭塔","Multi-Archer Tower",5,"防御","home"],"1000085":["跳弹加农炮","Ricochet Cannon",5,"防御","home"],"1000086":["复仇塔","Revenge Tower",2,"防御","home"],"1000089":["火焰喷射塔","Firespitter",3,"防御","home"],"1000093":["助手小屋","Helper Hut",1,"助手","home"],"1000097":["合成防御工坊","Crafting Station",1,"防御","home"],"1000102":["超级法师塔","Super Wizard Tower",2,"防御","home"],"1000105":["守护者神殿","Guardian Shrine",1,"军队","home"],"1000106":["小队训练营","Squad Barracks",12,"军队","home"],"1000107":["尖刺塔","Spiky Tower",2,"防御","home"],"1000108":["爆竹塔","Firecracker Tower",2,"防御","home"],"12000000":["炸弹","Bomb",14,"陷阱","home"],"12000001":["弹簧陷阱","Spring Trap",14,"陷阱","home"],"12000005":["空中炸弹","Air Bomb",14,"陷阱","home"],"12000002":["巨型炸弹","Giant Bomb",12,"陷阱","home"],"12000006":["追踪空雷","Seeking Air Mine",8,"陷阱","home"],"12000008":["骷髅陷阱","Skeleton Trap",6,"陷阱","home"],"12000016":["龙卷风陷阱","Tornado Trap",3,"陷阱","home"],"12000020":["超级炸弹","Giga Bomb",4,"陷阱","home"],"12000011":["推力陷阱","Push Trap",10,"陷阱","builderBase"],"12000013":["地雷","Mine",10,"陷阱","builderBase"],"12000010":["弹簧陷阱","Spring Trap",5,"陷阱","builderBase"],"12000014":["超级地雷","Mega Mine",10,"陷阱","builderBase"],"4000000":["野蛮人","Barbarian",14,"兵种","home"],"4000001":["弓箭手","Archer",15,"兵种","home"],"4000002":["哥布林","Goblin",11,"兵种","home"],"4000003":["巨人","Giant",15,"兵种","home"],"4000004":["炸弹人","Wall Breaker",15,"兵种","home"],"4000005":["气球兵","Balloon",14,"兵种","home"],"4000006":["法师","Wizard",15,"兵种","home"],"4000007":["天使","Healer",12,"兵种","home"],"4000008":["飞龙","Dragon",14,"兵种","home"],"4000009":["皮卡超人","P.E.K.K.A",14,"兵种","home"],"4000010":["亡灵","Minion",15,"兵种","home"],"4000011":["野猪骑士","Hog Rider",16,"兵种","home"],"4000012":["瓦基丽武神","Valkyrie",13,"兵种","home"],"4000013":["戈仑石人","Golem",16,"兵种","home"],"4000015":["女巫","Witch",9,"兵种","home"],"4000017":["熔岩猎犬","Lava Hound",9,"兵种","home"],"4000022":["巨石投手","Bowler",11,"兵种","home"],"4000023":["飞龙宝宝","Baby Dragon",13,"兵种","home"],"4000024":["掘地矿工","Miner",13,"兵种","home"],"4000026":["超级野蛮人","Super Barbarian",10,"兵种","home"],"4000027":["超级弓箭手","Super Archer",11,"兵种","home"],"4000028":["超级炸弹人","Super Wall Breaker",11,"兵种","home"],"4000029":["超级巨人","Super Giant",11,"兵种","home"],"4000030":["冰雪法师","Ice Wizard",13,"兵种","home"],"4000031":["狂暴野蛮人","Raged Barbarian",20,"兵种","builderBase"],"4000032":["隐秘弓箭手","Sneaky Archer",20,"兵种","builderBase"],"4000033":["异变亡灵","Beta Minion",18,"兵种","builderBase"],"4000034":["拳击巨人","Boxer Giant",18,"兵种","builderBase"],"4000035":["炸弹兵","Bomber",16,"兵种","builderBase"],"4000036":["超级皮卡","Power P.E.K.K.A",8,"兵种","builderBase"],"4000037":["加农炮战车","Cannon Cart",14,"兵种","builderBase"],"4000038":["骷髅气球","Drop Ship",10,"兵种","builderBase"],"4000041":["飞龙宝宝","Baby Dragon",16,"兵种","builderBase"],"4000042":["暗夜女巫","Night Witch",12,"兵种","builderBase"],"4000045":["Battle Ram","Battle Ram",13,"兵种","home"],"4000047":["Royal Ghost","Royal Ghost",13,"兵种","home"],"4000048":["Pumpkin Barbarian","Pumpkin Barbarian",13,"兵种","home"],"4000050":["Giant Skeleton","Giant Skeleton",13,"兵种","home"],"4000051":["攻城车","Wall Wrecker",6,"攻城机器","home"],"4000052":["攻城飞艇","Battle Blimp",6,"攻城机器","home"],"4000053":["雪怪","Yeti",9,"兵种","home"],"4000055":["隐秘哥布林","Sneaky Goblin",7,"兵种","home"],"4000056":["超级矿工","Super Miner",13,"兵种","home"],"4000057":["火箭气球","Rocket Balloon",10,"兵种","home"],"4000058":["冰雪戈仑","Ice Golem",9,"兵种","home"],"4000059":["雷电飞龙","Electro Dragon",10,"兵种","home"],"4000061":["Skeleton Barrel","Skeleton Barrel",13,"兵种","home"],"4000062":["攻城气球","Stone Slammer",6,"攻城机器","home"],"4000063":["地狱飞龙","Inferno Dragon",13,"兵种","home"],"4000064":["超级瓦基丽","Super Valkyrie",13,"兵种","home"],"4000065":["龙骑士","Dragon Rider",7,"兵种","home"],"4000066":["超级女巫","Super Witch",9,"兵种","home"],"4000067":["M.E.C.H.A","M.E.C.H.A",13,"兵种","home"],"4000070":["野猪滑翔机","Hog Glider",6,"兵种","builderBase"],"4000072":["Party Wizard","Party Wizard",13,"兵种","home"],"4000075":["攻城训练营","Siege Barracks",6,"攻城机器","home"],"4000076":["寒冰猎犬","寒冰猎犬",9,"兵种","home"],"4000080":["超级巨石投手","Super Bowler",11,"兵种","home"],"4000081":["超级飞龙","Super Dragon",12,"兵种","home"],"4000082":["猎手","Headhunter",5,"兵种","home"],"4000083":["超级法师","Super Wizard",11,"兵种","home"],"4000084":["超级亡灵","Super Minion",12,"兵种","home"],"4000087":["滚木发射车","Log Launcher",6,"攻城机器","home"],"4000091":["烈焰投石车","Flame Flinger",6,"攻城机器","home"],"4000092":["攻城钻车","Battle Drill",6,"攻城机器","home"],"4000094":["Ram Rider","Ram Rider",13,"兵种","home"],"4000095":["雷电泰坦","Electro Titan",6,"兵种","home"],"4000097":["守护者学徒","Apprentice Warden",4,"兵种","home"],"4000098":["超级野猪骑士","Super Hog Rider",13,"兵种","home"],"4000101":["Barcher","Barcher",13,"兵种","home"],"4000102":["Witch Golem","Witch Golem",13,"兵种","home"],"4000103":["Hog Wizard","Hog Wizard",13,"兵种","home"],"4000104":["Lavaloon","Lavaloon",13,"兵种","home"],"4000106":["电火法师","Electrofire Wizard",4,"兵种","builderBase"],"4000109":["废墟女巫","废墟女巫",5,"兵种","home"],"4000110":["根蔓骑士","Root Rider",5,"兵种","home"],"4000118":["C.O.O.K.I.E","C.O.O.K.I.E",13,"兵种","home"],"4000119":["Firecracker","Firecracker",13,"兵种","home"],"4000120":["Azure Dragon","Azure Dragon",13,"兵种","home"],"4000121":["Barbarian Kicker","Barbarian Kicker",13,"兵种","home"],"4000122":["Giant Thrower","Giant Thrower",13,"兵种","home"],"4000123":["德鲁伊","Druid",7,"兵种","home"],"4000125":["Broom Witch","Broom Witch",13,"兵种","home"],"4000130":["Ice Minion","Ice Minion",13,"兵种","home"],"4000132":["投掷手","Thrower",5,"兵种","home"],"4000135":["部队发射车","Troop Launcher",4,"攻城机器","home"],"4000136":["Debt Collector","Debt Collector",13,"兵种","home"],"4000142":["Snake Barrel","Snake Barrel",13,"兵种","home"],"4000147":["超级雪怪","Super Yeti",9,"兵种","home"],"4000150":["熔炉","Furnace",4,"兵种","home"],"4000156":["Giant Giant","Giant Giant",16,"兵种","home"],"4000157":["K.A.N.E","K.A.N.E",16,"兵种","home"],"4000158":["The Disarmer","The Disarmer",13,"兵种","home"],"4000159":["YEETer","YEETer",16,"兵种","home"],"4000167":["陨石戈仑","陨石戈仑",13,"兵种","home"],"4000177":["陨石戈仑","陨石戈仑",4,"兵种","home"],"4000185":["Elephant Rider","Elephant Rider",18,"兵种","home"],"4000188":["天空马车","Sky Wagon",4,"攻城机器","home"],"4000190":["Yeti Undertaker","Yeti Undertaker",18,"兵种","home"],"4000194":["Totem Thrower","Totem Thrower",18,"兵种","home"],"4000195":["Barch Squad","Barch Squad",3,"小队","home"],"4000196":["巨人法师小队","巨人法师小队",3,"小队","home"],"4000197":["炸弹人小队","炸弹人小队",3,"小队","home"],"4000198":["亡灵小队","亡灵小队",3,"小队","home"],"4000199":["气球兵小队","气球兵小队",3,"小队","home"],"4000200":["女巫戈仑小队","女巫戈仑小队",3,"小队","home"],"4000201":["野猪骑士小队","野猪骑士小队",3,"小队","home"],"4000202":["掘地矿工小队","掘地矿工小队",3,"小队","home"],"4000203":["天使小队","天使小队",3,"小队","home"],"4000204":["皮卡泰坦小队","皮卡泰坦小队",3,"小队","home"],"4000205":["Dragons Squad","Dragons Squad",3,"小队","home"],"4000206":["飞龙宝宝小队","飞龙宝宝小队",3,"小队","home"],"26000000":["雷电法术","Lightning Spell",14,"法术","home"],"26000001":["疗伤法术","Healing Spell",13,"法术","home"],"26000002":["狂暴法术","Rage Spell",7,"法术","home"],"26000003":["弹跳法术","Jump Spell",5,"法术","home"],"26000005":["冰冻法术","Freeze Spell",8,"法术","home"],"26000006":["Santa's Surprise","Santa's Surprise",13,"法术","home"],"26000009":["毒药法术","Poison Spell",13,"法术","home"],"26000010":["地震法术","Earthquake Spell",8,"法术","home"],"26000011":["急速法术","Haste Spell",8,"法术","home"],"26000016":["克隆法术","Clone Spell",9,"法术","home"],"26000017":["骷髅法术","Skeleton Spell",8,"法术","home"],"26000028":["蝙蝠法术","Bat Spell",9,"法术","home"],"26000035":["隐形法术","Invisibility Spell",4,"法术","home"],"26000053":["召回法术","Recall Spell",7,"法术","home"],"26000070":["藤蔓法术","Overgrowth Spell",5,"法术","home"],"26000073":["Bag of Frostmites","Bag of Frostmites",13,"法术","home"],"26000098":["复苏法术","Revive Spell",5,"法术","home"],"26000109":["冰块法术","Ice Block Spell",6,"法术","home"],"26000120":["图腾法术","Totem Spell",5,"法术","home"],"26000123":["愤怒法术","Angry Spell",4,"法术","home"],"26000153":["英雄法术","Heroic Spell",4,"法术","home"],"28000000":["野蛮人之王","Barbarian King",115,"英雄","home"],"28000001":["弓箭女皇","Archer Queen",115,"英雄","home"],"28000002":["大守护者","Grand Warden",90,"英雄","home"],"28000003":["战争机器","Battle Machine",35,"英雄","builderBase"],"28000004":["飞盾战神","Royal Champion",60,"英雄","home"],"28000005":["战宠直升机","Battle Copter",21,"英雄","builderBase"],"28000006":["亡灵王子","Minion Prince",100,"英雄","home"],"28000007":["巨龙公爵","Dragon Duke",30,"英雄","home"],"73000000":["莱希","L.A.S.S.I",15,"战宠","home"],"73000001":["大牦牛","Mighty Yak",15,"战宠","home"],"73000002":["雷电猫头鹰","Electro Owl",15,"战宠","home"],"73000003":["独角兽","Unicorn",15,"战宠","home"],"73000004":["凤凰","Phoenix",10,"战宠","home"],"73000007":["剧毒蜥蜴","Poison Lizard",15,"战宠","home"],"73000008":["掘地鼠","Diggy",15,"战宠","home"],"73000009":["冰霜蜥蜴","Frosty",15,"战宠","home"],"73000010":["灵狐","Spirit Fox",10,"战宠","home"],"73000011":["愤怒水母","Angry Jelly",15,"战宠","home"],"73000016":["喷嚏兽","Sneezy",10,"战宠","home"],"73000017":["贪婪乌鸦","Greedy Raven",10,"战宠","home"],"106000000":["野蛮人玩偶","Barbarian Puppet",18,"装备","home"],"106000001":["狂暴药水瓶","Rage Vial",18,"装备","home"],"106000002":["弓箭手玩偶","Archer Puppet",18,"装备","home"],"106000003":["隐形药水瓶","Invisibility Vial",18,"装备","home"],"106000004":["永恒法典","Eternal Tome",18,"装备","home"],"106000005":["生命宝石","Life Gem",18,"装备","home"],"106000006":["追踪盾牌","Seeking Shield",18,"装备","home"],"106000007":["皇家宝石","Royal Gem",18,"装备","home"],"106000008":["地震靴","Earthquake Boots",18,"装备","home"],"106000009":["野猪骑士玩偶","Hog Rider Puppet",18,"装备","home"],"106000010":["巨人拳套","Giant Gauntlet",27,"装备","home"],"106000011":["吸血胡须","Vampstache",18,"装备","home"],"106000012":["急速药水瓶","Haste Vial",18,"装备","home"],"106000013":["火箭长矛","Rocket Spear",27,"装备","home"],"106000014":["尖刺球","Spiky Ball",27,"装备","home"],"106000015":["冰冻箭矢","Frozen Arrow",27,"装备","home"],"106000016":["巨石箭矢","Monolith Arrow",27,"装备","home"],"106000017":["巨型箭矢","Giant Arrow",18,"装备","home"],"106000019":["英雄火炬","Heroic Torch",27,"装备","home"],"106000020":["天使玩偶","Healer Puppet",18,"装备","home"],"106000022":["火球","Fireball",27,"装备","home"],"106000024":["狂暴宝石","Rage Gem",18,"装备","home"],"106000032":["蛇形手镯","Snake Bracelet",27,"装备","home"],"106000034":["疗伤法典","Healing Tome",18,"装备","home"],"106000035":["暗黑皇冠","Dark Crown",27,"装备","home"],"106000039":["魔镜","Magic Mirror",27,"装备","home"],"106000040":["雷电靴","Electro Boots",27,"装备","home"],"106000041":["熔岩气球玩偶","Lavaloon Puppet",27,"装备","home"],"106000042":["随从玩偶","Henchmen Puppet",18,"装备","home"],"106000043":["暗黑宝珠","Dark Orb",18,"装备","home"],"106000044":["金属裤","Metal Pants",18,"装备","home"],"106000047":["高贵铁器","Noble Iron",18,"装备","home"],"106000048":["动作人偶","Action Figure",27,"装备","home"],"106000049":["流星法杖","Meteor Staff",27,"装备","home"],"106000050":["冰霜雪花","Frost Flake",27,"装备","home"],"106000051":["木马","Stick Horse",27,"装备","home"],"106000052":["火焰之心","Fire Heart",18,"装备","home"],"106000053":["火箭背包","Rocket Backpack",27,"装备","home"],"106000056":["眩晕炮","Stun Blaster",18,"装备","home"],"106000057":["火焰喷射器","Flame Blower",18,"装备","home"],"106000059":["雷电獠牙","Electro Fangs",18,"装备","home"],"106000060":["复仇牌组","Revenge Deck",27,"装备","home"],"106000061":["传送门吊坠","Portal Pendant",27,"装备","home"],"124000000":["建筑工人学徒","Builder's Apprentice",8,"助手","home"],"124000001":["实验室助手","Lab Assistant",12,"助手","home"],"124000002":["炼金术士","Alchemist",7,"助手","home"],"124000003":["勘探者","Prospector",0,"助手","home"],"161000000":["远程守护者","Longshot",5,"守护者","home"],"161000001":["重锤守护者","Smasher",10,"守护者","home"],"161000008":["伐木守护者","Logger",5,"守护者","home"]};
const GL={"1000000":[[60,200,"圣水"],[300,2000,"圣水"],[1800,10000,"圣水"],[7200,100000,"圣水"],[21600,250000,"圣水"],[43200,500000,"圣水"],[172800,1500000,"圣水"],[259200,2500000,"圣水"],[302400,4200000,"圣水"],[345600,4500000,"圣水"],[388800,7000000,"圣水"],[432000,8500000,"圣水"],[604800,14500000,"圣水"],[1123200,24000000,"圣水"]],"1000001":[[0,0,"金币"],[10,1000,"金币"],[1800,4000,"金币"],[10800,25000,"金币"],[21600,150000,"金币"],[43200,500000,"金币"],[64800,1000000,"金币"],[86400,2000000,"金币"],[172800,2500000,"金币"],[259200,3500000,"金币"],[432000,4000000,"金币"],[518400,6000000,"金币"],[561600,9000000,"金币"],[604800,11500000,"金币"],[648000,13000000,"金币"],[734400,15000000,"金币"],[820800,16000000,"金币"],[864000,20000000,"金币"],[1123200,27000000,"金币"]],"1000002":[[5,150,"金币"],[15,300,"金币"],[60,700,"金币"],[120,1400,"金币"],[300,3000,"金币"],[900,7000,"金币"],[1800,14000,"金币"],[3600,28000,"金币"],[5400,56000,"金币"],[7200,75000,"金币"],[10800,85000,"金币"],[14400,170000,"金币"],[18000,400000,"金币"],[21600,800000,"金币"],[36000,1200000,"金币"],[86400,2000000,"金币"],[172800,4200000,"金币"],[259200,8500000,"金币"]],"1000003":[[10,300,"金币"],[120,750,"金币"],[300,1500,"金币"],[900,3000,"金币"],[1800,6000,"金币"],[3600,12000,"金币"],[7200,25000,"金币"],[10800,50000,"金币"],[14400,100000,"金币"],[18000,250000,"金币"],[21600,500000,"金币"],[43200,1000000,"金币"],[64800,1800000,"金币"],[86400,2800000,"金币"],[172800,3000000,"金币"],[259200,4000000,"金币"],[345600,5500000,"金币"],[367200,8500000,"金币"],[648000,12500000,"金币"],[950400,18000000,"金币"]],"1000004":[[5,150,"圣水"],[15,300,"圣水"],[60,700,"圣水"],[120,1400,"圣水"],[300,3000,"圣水"],[900,7000,"圣水"],[1800,14000,"圣水"],[3600,28000,"圣水"],[5400,56000,"圣水"],[7200,75000,"圣水"],[10800,85000,"圣水"],[14400,170000,"圣水"],[18000,400000,"圣水"],[21600,800000,"圣水"],[36000,1200000,"圣水"],[86400,2000000,"圣水"],[172800,4200000,"圣水"],[259200,8500000,"圣水"]],"1000005":[[10,300,"圣水"],[120,750,"圣水"],[300,1500,"圣水"],[900,3000,"圣水"],[1800,6000,"圣水"],[3600,12000,"圣水"],[7200,25000,"圣水"],[10800,50000,"圣水"],[14400,100000,"圣水"],[18000,250000,"圣水"],[21600,500000,"圣水"],[43200,1000000,"圣水"],[64800,1800000,"圣水"],[86400,2800000,"圣水"],[172800,3000000,"圣水"],[259200,4000000,"圣水"],[345600,5500000,"圣水"],[367200,8500000,"圣水"],[648000,12500000,"圣水"],[950400,18000000,"圣水"]],"1000006":[[10,100,"圣水"],[15,500,"圣水"],[120,2500,"圣水"],[1800,5000,"圣水"],[7200,20000,"圣水"],[14400,120000,"圣水"],[21600,270000,"圣水"],[43200,600000,"圣水"],[86400,1000000,"圣水"],[129600,1400000,"圣水"],[172800,2600000,"圣水"],[345600,3700000,"圣水"],[432000,5500000,"圣水"],[518400,7000000,"圣水"],[604800,9000000,"圣水"],[648000,11000000,"圣水"],[691200,12600000,"圣水"],[777600,15000000,"圣水"],[907200,18000000,"圣水"]],"1000007":[[60,5000,"圣水"],[1800,25000,"圣水"],[7200,50000,"圣水"],[14400,100000,"圣水"],[28800,200000,"圣水"],[57600,400000,"圣水"],[86400,800000,"圣水"],[151200,1300000,"圣水"],[237600,2100000,"圣水"],[345600,3800000,"圣水"],[518400,5500000,"圣水"],[604800,8100000,"圣水"],[691200,10800000,"圣水"],[777600,13000000,"圣水"],[864000,17000000,"圣水"],[1166400,25000000,"圣水"],[1296000,30500000,"圣水"]],"1000008":[[5,250,"金币"],[30,1000,"金币"],[120,4000,"金币"],[1200,16000,"金币"],[1800,50000,"金币"],[3600,60000,"金币"],[7200,100000,"金币"],[10800,160000,"金币"],[12600,250000,"金币"],[14400,330000,"金币"],[16200,500000,"金币"],[18000,600000,"金币"],[21600,660000,"金币"],[28800,1000000,"金币"],[36000,1200000,"金币"],[39600,1300000,"金币"],[43200,1500000,"金币"],[57600,1800000,"金币"],[72000,2000000,"金币"],[86400,2600000,"金币"],[129600,3000000,"金币"]],"1000009":[[15,1000,"金币"],[120,2000,"金币"],[1200,5000,"金币"],[3600,20000,"金币"],[5400,70000,"金币"],[7200,80000,"金币"],[10800,150000,"金币"],[14400,200000,"金币"],[18000,400000,"金币"],[21600,460000,"金币"],[25200,600000,"金币"],[28800,700000,"金币"],[36000,1000000,"金币"],[39600,1100000,"金币"],[43200,1300000,"金币"],[57600,1600000,"金币"],[72000,1800000,"金币"],[86400,2000000,"金币"],[108000,2200000,"金币"],[129600,3000000,"金币"],[172800,4000000,"金币"]],"1000010":[[0,0,"金币"],[0,1000,"金币"],[0,5000,"金币"],[0,10000,"金币"],[0,20000,"金币"],[0,30000,"金币"],[0,50000,"金币"],[0,75000,"金币"],[0,100000,"金币"],[0,200000,"金币"],[0,500000,"金币"],[0,1000000,"金币"],[0,1500000,"金币"],[0,2000000,"金币"],[0,3000000,"金币"],[0,4000000,"金币"],[0,5000000,"金币"],[0,6000000,"金币"],[0,8000000,"金币"],[0,10000000,"金币"]],"1000011":[[3600,100000,"金币"],[5400,150000,"金币"],[14400,250000,"金币"],[28800,400000,"金币"],[36000,550000,"金币"],[43200,660000,"金币"],[64800,1000000,"金币"],[72000,1100000,"金币"],[86400,1300000,"金币"],[108000,2000000,"金币"],[129600,2100000,"金币"],[151200,2600000,"金币"],[172800,2800000,"金币"],[216000,3800000,"金币"],[345600,5500000,"金币"],[388800,8000000,"金币"],[432000,12000000,"金币"]],"1000012":[[3600,22000,"金币"],[7200,90000,"金币"],[21600,210000,"金币"],[43200,500000,"金币"],[64800,800000,"金币"],[86400,1000000,"金币"],[172800,1750000,"金币"],[216000,2300000,"金币"],[259200,3400000,"金币"],[280800,3800000,"金币"],[302400,4000000,"金币"],[345600,5000000,"金币"],[432000,8000000,"金币"],[475200,8500000,"金币"],[604800,13500000,"金币"],[864000,18500000,"金币"],[1209600,28500000,"金币"]],"1000013":[[1800,5000,"金币"],[3600,25000,"金币"],[7200,90000,"金币"],[10800,180000,"金币"],[21600,300000,"金币"],[28800,500000,"金币"],[43200,900000,"金币"],[64800,1200000,"金币"],[72000,1600000,"金币"],[86400,1800000,"金币"],[108000,2000000,"金币"],[129600,2200000,"金币"],[172800,2800000,"金币"],[194400,3400000,"金币"],[259200,5000000,"金币"],[345600,7000000,"金币"],[367200,8500000,"金币"],[734400,15500000,"金币"]],"1000014":[[0,10000,"圣水"],[7200,50000,"圣水"],[43200,600000,"圣水"],[86400,1200000,"圣水"],[129600,2000000,"圣水"],[172800,3000000,"圣水"],[259200,5000000,"圣水"],[345600,5000000,"圣水"],[518400,8000000,"圣水"],[604800,10000000,"圣水"],[691200,12000000,"圣水"],[777600,14500000,"圣水"],[864000,17500000,"圣水"],[1123200,25500000,"圣水"],[1382400,31500000,"圣水"]],"1000015":[[0,0,"金币"],[172800,3000000,"金币"],[216000,3400000,"金币"],[302400,5000000,"金币"],[345600,5500000,"金币"],[388800,7000000,"金币"],[604800,13500000,"金币"],[950400,20000000,"金币"],[1209600,26000000,"金币"]],"1000019":[[7200,250000,"金币"],[10800,350000,"金币"],[14400,500000,"金币"],[21600,600000,"金币"],[43200,800000,"金币"],[86400,1200000,"金币"],[108000,1400000,"金币"],[129600,1600000,"金币"],[151200,2100000,"金币"],[172800,2500000,"金币"],[194400,2800000,"金币"],[216000,3000000,"金币"],[259200,4400000,"金币"],[345600,6500000,"金币"],[367200,7000000,"金币"],[604800,13500000,"金币"],[777600,16500000,"金币"],[1209600,27500000,"金币"]],"1000020":[[21600,150000,"圣水"],[43200,300000,"圣水"],[86400,600000,"圣水"],[172800,1200000,"圣水"],[259200,2000000,"圣水"],[432000,3500000,"圣水"],[604800,9000000,"圣水"],[691200,14000000,"圣水"],[777600,16000000,"圣水"],[907200,18500000,"圣水"]],"1000021":[[43200,1000000,"金币"],[86400,1200000,"金币"],[172800,2400000,"金币"],[216000,2500000,"金币"],[259200,3900000,"金币"],[280800,4300000,"金币"],[302400,4600000,"金币"],[324000,5500000,"金币"],[345600,7000000,"金币"],[388800,8000000,"金币"],[432000,8500000,"金币"],[604800,13000000,"金币"],[864000,18500000,"金币"],[1209600,28000000,"金币"]],"1000023":[[14400,180000,"圣水"],[21600,270000,"圣水"],[43200,540000,"圣水"],[64800,900000,"圣水"],[86400,1200000,"圣水"],[129600,1800000,"圣水"],[151200,2100000,"圣水"],[172800,2400000,"圣水"],[194400,3000000,"圣水"],[216000,4400000,"圣水"],[432000,8000000,"圣水"],[561600,12500000,"圣水"]],"1000024":[[28800,250000,"圣水"],[57600,500000,"圣水"],[86400,1000000,"圣水"],[129600,1500000,"圣水"],[144000,2000000,"圣水"],[172800,2400000,"圣水"],[216000,3200000,"圣水"],[237600,3800000,"圣水"],[302400,4800000,"圣水"],[324000,6000000,"圣水"],[345600,8000000,"圣水"],[604800,15000000,"圣水"],[864000,20000000,"圣水"],[1123200,24000000,"圣水"]],"1000026":[[28800,200000,"圣水"],[86400,600000,"圣水"],[129600,1000000,"圣水"],[172800,1600000,"圣水"],[216000,2200000,"圣水"],[259200,2900000,"圣水"],[432000,4000000,"圣水"],[518400,6000000,"圣水"],[604800,7200000,"圣水"],[648000,10000000,"圣水"],[691200,12000000,"圣水"],[777600,14000000,"圣水"],[864000,15500000,"圣水"]],"1000027":[[43200,1000000,"金币"],[86400,1200000,"金币"],[172800,2400000,"金币"],[216000,3400000,"金币"],[259200,4000000,"金币"],[280800,4500000,"金币"],[302400,5500000,"金币"],[432000,8000000,"金币"],[475200,8500000,"金币"],[604800,11000000,"金币"],[626400,13500000,"金币"],[907200,20000000,"金币"]],"1000028":[[14400,200000,"金币"],[21600,300000,"金币"],[28800,450000,"金币"],[43200,800000,"金币"],[86400,1200000,"金币"],[172800,1900000,"金币"],[259200,3400000,"金币"]],"1000029":[[21600,130000,"圣水"],[43200,260000,"圣水"],[172800,600000,"圣水"],[259200,1200000,"圣水"],[432000,2500000,"圣水"],[518400,4000000,"圣水"],[604800,11000000,"圣水"],[864000,18000000,"圣水"]],"1000031":[[345600,5000000,"金币"],[432000,6000000,"金币"],[518400,9000000,"金币"],[561600,10000000,"金币"],[604800,12000000,"金币"],[691200,13000000,"金币"],[777600,14000000,"金币"]],"1000032":[[43200,700000,"金币"],[64800,1000000,"金币"],[86400,1300000,"金币"],[129600,1800000,"金币"],[151200,1900000,"金币"],[172800,2000000,"金币"],[216000,3300000,"金币"],[237600,3600000,"金币"],[302400,5000000,"金币"],[324000,5500000,"金币"],[345600,7000000,"金币"],[604800,13500000,"金币"],[777600,16500000,"金币"]],"1000033":[[0,0,"夜世界金币"],[0,2000,"夜世界金币"],[0,10000,"夜世界金币"],[0,50000,"夜世界金币"],[0,150000,"夜世界金币"],[0,240000,"夜世界金币"],[0,400000,"夜世界金币"],[0,600000,"夜世界金币"],[0,800000,"夜世界金币"],[0,1000000,"夜世界金币"]],"1000034":[[0,0,"夜世界金币"],[5,3500,"夜世界金币"],[3600,30000,"夜世界金币"],[86400,200000,"夜世界金币"],[172800,400000,"夜世界金币"],[259200,1200000,"夜世界金币"],[345600,1800000,"夜世界金币"],[432000,2800000,"夜世界金币"],[518400,3800000,"夜世界金币"],[604800,4800000,"夜世界金币"]],"1000035":[[600,1000,"夜世界金币"],[1200,5000,"夜世界金币"],[2400,10000,"夜世界金币"],[7200,30000,"夜世界金币"],[21600,60000,"夜世界金币"],[86400,100000,"夜世界金币"],[129600,200000,"夜世界金币"],[172800,300000,"夜世界金币"],[216000,400000,"夜世界金币"],[259200,800000,"夜世界金币"]],"1000036":[[1800,20000,"夜世界金币"],[3600,80000,"夜世界金币"],[10800,200000,"夜世界金币"],[21600,300000,"夜世界金币"],[43200,600000,"夜世界金币"],[86400,1000000,"夜世界金币"],[172800,1500000,"夜世界金币"],[259200,2000000,"夜世界金币"],[345600,2500000,"夜世界金币"],[432000,3200000,"夜世界金币"]],"1000037":[[600,1000,"夜世界圣水"],[1200,5000,"夜世界圣水"],[2400,10000,"夜世界圣水"],[7200,30000,"夜世界圣水"],[21600,60000,"夜世界圣水"],[86400,100000,"夜世界圣水"],[129600,200000,"夜世界圣水"],[172800,300000,"夜世界圣水"],[216000,400000,"夜世界圣水"],[259200,800000,"夜世界圣水"]],"1000038":[[1800,20000,"夜世界圣水"],[3600,80000,"夜世界圣水"],[10800,200000,"夜世界圣水"],[21600,300000,"夜世界圣水"],[43200,600000,"夜世界圣水"],[86400,1000000,"夜世界圣水"],[172800,1500000,"夜世界圣水"],[259200,2000000,"夜世界圣水"],[345600,2500000,"夜世界圣水"],[432000,3200000,"夜世界圣水"]],"1000039":[[7200,150000,"夜世界金币"],[10800,180000,"夜世界金币"],[14400,220000,"夜世界金币"],[21600,300000,"夜世界金币"],[43200,700000,"夜世界金币"],[86400,1200000,"夜世界金币"],[172800,1700000,"夜世界金币"],[259200,2200000,"夜世界金币"],[345600,2700000,"夜世界金币"],[432000,3700000,"夜世界金币"]],"1000040":[[0,1000,"夜世界圣水"],[60,4000,"夜世界圣水"],[600,10000,"夜世界圣水"],[1800,25000,"夜世界圣水"],[10800,100000,"夜世界圣水"],[21600,150000,"夜世界圣水"],[32400,300000,"夜世界圣水"],[86400,500000,"夜世界圣水"],[172800,1000000,"夜世界圣水"],[259200,1500000,"夜世界圣水"],[345600,2000000,"夜世界圣水"],[432000,3000000,"夜世界圣水"]],"1000041":[[600,20000,"夜世界金币"],[3600,50000,"夜世界金币"],[10800,80000,"夜世界金币"],[43200,300000,"夜世界金币"],[86400,900000,"夜世界金币"],[172800,1400000,"夜世界金币"],[345600,2200000,"夜世界金币"],[518400,3200000,"夜世界金币"],[691200,4200000,"夜世界金币"],[864000,5200000,"夜世界金币"]],"1000042":[[0,0,"夜世界圣水"]],"1000043":[[1800,50000,"夜世界金币"],[10800,100000,"夜世界金币"],[18000,150000,"夜世界金币"],[36000,280000,"夜世界金币"],[86400,700000,"夜世界金币"],[172800,1300000,"夜世界金币"],[345600,2100000,"夜世界金币"],[518400,3100000,"夜世界金币"],[691200,4100000,"夜世界金币"],[864000,5100000,"夜世界金币"]],"1000044":[[60,10000,"夜世界金币"],[300,20000,"夜世界金币"],[7200,50000,"夜世界金币"],[28800,200000,"夜世界金币"],[86400,600000,"夜世界金币"],[172800,1000000,"夜世界金币"],[345600,1800000,"夜世界金币"],[518400,2500000,"夜世界金币"],[691200,3300000,"夜世界金币"],[777600,4500000,"夜世界金币"]],"1000045":[[28800,600000,"夜世界金币"],[43200,700000,"夜世界金币"],[86400,800000,"夜世界金币"],[172800,1000000,"夜世界金币"],[259200,1200000,"夜世界金币"],[432000,1600000,"夜世界金币"],[604800,2500000,"夜世界金币"],[777600,3500000,"夜世界金币"],[950400,4500000,"夜世界金币"],[1036800,5500000,"夜世界金币"]],"1000046":[[0,1000,"夜世界圣水"],[600,15000,"夜世界圣水"],[1800,50000,"夜世界圣水"],[28800,300000,"夜世界圣水"],[43200,700000,"夜世界圣水"],[172800,1000000,"夜世界圣水"],[345600,2000000,"夜世界圣水"],[518400,3000000,"夜世界圣水"],[691200,4000000,"夜世界圣水"],[864000,5000000,"夜世界圣水"]],"1000047":[[0,1000,"Gems"]],"1000048":[[300,12000,"夜世界金币"],[900,30000,"夜世界金币"],[7200,60000,"夜世界金币"],[28800,250000,"夜世界金币"],[86400,800000,"夜世界金币"],[172800,1200000,"夜世界金币"],[345600,2000000,"夜世界金币"],[518400,2800000,"夜世界金币"],[691200,3600000,"夜世界金币"],[777600,4600000,"夜世界金币"]],"1000049":[[0,1500000,"夜世界圣水"]],"1000050":[[900,40000,"夜世界金币"],[7200,80000,"夜世界金币"],[14400,120000,"夜世界金币"],[43200,300000,"夜世界金币"],[86400,800000,"夜世界金币"],[172800,1200000,"夜世界金币"],[345600,2000000,"夜世界金币"],[518400,3000000,"夜世界金币"],[691200,4000000,"夜世界金币"],[777600,5000000,"夜世界金币"]],"1000051":[[14400,200000,"夜世界金币"],[28800,240000,"夜世界金币"],[43200,280000,"夜世界金币"],[86400,320000,"夜世界金币"],[172800,1000000,"夜世界金币"],[345600,1400000,"夜世界金币"],[518400,2300000,"夜世界金币"],[691200,3200000,"夜世界金币"],[864000,4100000,"夜世界金币"],[1036800,5100000,"夜世界金币"]],"1000052":[[172800,3000000,"夜世界金币"],[259200,3100000,"夜世界金币"],[345600,3200000,"夜世界金币"],[432000,3300000,"夜世界金币"],[518400,3400000,"夜世界金币"],[604800,3600000,"夜世界金币"],[691200,3800000,"夜世界金币"],[864000,4000000,"夜世界金币"],[950400,4800000,"夜世界金币"],[1036800,5800000,"夜世界金币"]],"1000053":[[43200,900000,"夜世界圣水"]],"1000054":[[21600,300000,"夜世界金币"],[43200,320000,"夜世界金币"],[86400,340000,"夜世界金币"],[172800,360000,"夜世界金币"],[259200,1200000,"夜世界金币"],[432000,1500000,"夜世界金币"],[604800,2400000,"夜世界金币"],[691200,3400000,"夜世界金币"],[864000,4400000,"夜世界金币"],[1036800,5400000,"夜世界金币"]],"1000055":[[7200,120000,"夜世界金币"],[18000,180000,"夜世界金币"],[43200,220000,"夜世界金币"],[86400,350000,"夜世界金币"],[172800,1200000,"夜世界金币"],[345600,1500000,"夜世界金币"],[518400,2400000,"夜世界金币"],[691200,3400000,"夜世界金币"],[864000,4400000,"夜世界金币"],[1036800,5400000,"夜世界金币"]],"1000056":[[86400,1000000,"夜世界金币"],[172800,1200000,"夜世界金币"],[259200,1400000,"夜世界金币"],[345600,1500000,"夜世界金币"],[432000,1600000,"夜世界金币"],[518400,1700000,"夜世界金币"],[691200,2600000,"夜世界金币"],[864000,3600000,"夜世界金币"],[950400,4600000,"夜世界金币"],[1036800,5600000,"夜世界金币"]],"1000057":[[86400,2000000,"夜世界金币"],[172800,2100000,"夜世界金币"],[259200,2200000,"夜世界金币"],[345600,2300000,"夜世界金币"],[432000,2400000,"夜世界金币"],[518400,2500000,"夜世界金币"],[691200,2700000,"夜世界金币"],[864000,3800000,"夜世界金币"],[950400,4700000,"夜世界金币"],[1036800,5700000,"夜世界金币"]],"1000058":[[3600,120000,"夜世界圣水"],[7200,180000,"夜世界圣水"],[21600,240000,"夜世界圣水"],[28800,450000,"夜世界圣水"],[43200,1000000,"夜世界圣水"],[86400,1500000,"夜世界圣水"],[172800,2500000,"夜世界圣水"],[345600,3500000,"夜世界圣水"],[518400,4500000,"夜世界圣水"],[691200,5500000,"夜世界圣水"]],"1000059":[[172800,2400000,"圣水"],[216000,3100000,"圣水"],[237600,3600000,"圣水"],[259200,6500000,"圣水"],[388800,8000000,"圣水"],[410400,8500000,"圣水"],[432000,9500000,"圣水"],[604800,13000000,"圣水"],[907200,18500000,"圣水"]],"1000063":[[172800,3000000,"夜世界金币"],[259200,3100000,"夜世界金币"],[345600,3200000,"夜世界金币"],[432000,3400000,"夜世界金币"],[518400,3700000,"夜世界金币"],[604800,4000000,"夜世界金币"],[691200,4300000,"夜世界金币"],[864000,4600000,"夜世界金币"],[950400,4900000,"夜世界金币"],[1036800,5900000,"夜世界金币"]],"1000064":[[0,0,"金币"]],"1000065":[[0,100000,"夜世界金币"],[0,500000,"夜世界金币"],[0,1000000,"夜世界金币"],[0,2000000,"夜世界金币"],[0,3000000,"夜世界金币"]],"1000067":[[432000,8000000,"金币"],[604800,9000000,"金币"],[648000,11000000,"金币"],[691200,11500000,"金币"],[734400,12000000,"金币"],[777600,15500000,"金币"],[907200,19500000,"金币"]],"1000068":[[86400,3000000,"圣水"],[172800,4000000,"圣水"],[259200,5000000,"圣水"],[302400,6000000,"圣水"],[345600,7000000,"圣水"],[388800,8000000,"圣水"],[432000,9000000,"圣水"],[475200,10000000,"圣水"],[518400,11000000,"圣水"],[604800,12000000,"圣水"],[691200,15000000,"圣水"],[1080000,23000000,"圣水"]],"1000070":[[43200,600000,"圣水"],[86400,1200000,"圣水"],[172800,2300000,"圣水"],[259200,3000000,"圣水"],[345600,5000000,"圣水"],[388800,6200000,"圣水"],[432000,9200000,"圣水"],[518400,10000000,"圣水"],[604800,11000000,"圣水"],[864000,17000000,"圣水"]],"1000071":[[3600,30000,"圣水"],[172800,1600000,"圣水"],[259200,2300000,"圣水"],[345600,2500000,"圣水"],[388800,4500000,"圣水"],[432000,5500000,"圣水"],[518400,8500000,"圣水"],[561600,9500000,"圣水"],[604800,11000000,"圣水"],[691200,13000000,"圣水"],[777600,15500000,"圣水"],[1080000,23500000,"圣水"],[1339200,30500000,"圣水"]],"1000072":[[604800,9000000,"金币"],[648000,11000000,"金币"],[691200,12000000,"金币"],[864000,17000000,"金币"]],"1000077":[[604800,200000,"黑油"],[691200,250000,"黑油"],[777600,260000,"黑油"],[950400,300000,"黑油"],[1036800,405000,"黑油"]],"1000078":[[0,0,"夜世界金币"],[86400,1000000,"夜世界金币"],[172800,1250000,"夜世界金币"],[259200,1500000,"夜世界金币"],[345600,1750000,"夜世界金币"],[432000,2000000,"夜世界金币"],[604800,3000000,"夜世界金币"],[777600,4000000,"夜世界金币"],[864000,5000000,"夜世界金币"],[950400,6000000,"夜世界金币"]],"1000079":[[691200,17000000,"金币"],[777600,18000000,"金币"],[950400,23500000,"金币"],[1252800,30000000,"金币"]],"1000080":[[0,2500000,"夜世界圣水"]],"1000081":[[604800,4400000,"夜世界金币"],[691200,4800000,"夜世界金币"],[864000,5200000,"夜世界金币"],[950400,5600000,"夜世界金币"],[1036800,6000000,"夜世界金币"]],"1000082":[[108000,1500000,"夜世界圣水"],[172800,2000000,"夜世界圣水"],[259200,2500000,"夜世界圣水"],[345600,3250000,"夜世界圣水"],[432000,4000000,"夜世界圣水"],[518400,5000000,"夜世界圣水"]],"1000084":[[604800,12000000,"金币"],[691200,13000000,"金币"],[777600,17500000,"金币"],[950400,23000000,"金币"],[1252800,29000000,"金币"]],"1000085":[[604800,12000000,"金币"],[691200,13000000,"金币"],[777600,17500000,"金币"],[864000,22000000,"金币"],[1209600,28000000,"金币"]],"1000086":[[864000,335000,"黑油"],[950400,365000,"黑油"]],"1000089":[[734400,15500000,"金币"],[864000,17000000,"金币"],[950400,22500000,"金币"]],"1000093":[[0,1000000,"圣水"]],"1000097":[[0,0,"金币"]],"1000102":[[864000,24000000,"金币"],[950400,25500000,"金币"]],"1000105":[[0,0,"金币"]],"1000106":[[172800,1700000,"圣水"],[259200,3000000,"圣水"],[432000,3800000,"圣水"],[518400,6000000,"圣水"],[604800,7500000,"圣水"],[648000,10000000,"圣水"],[691200,12500000,"圣水"],[820800,15000000,"圣水"],[864000,16000000,"圣水"],[950400,20000000,"圣水"],[1166400,26000000,"圣水"],[1382400,32000000,"圣水"]],"1000107":[[1296000,500000,"黑油"],[1339200,510000,"黑油"]],"1000108":[[1252800,31000000,"金币"],[1296000,32000000,"金币"]],"12000000":[[0,400,"金币"],[60,1000,"金币"],[300,10000,"金币"],[1800,40000,"金币"],[3600,100000,"金币"],[7200,230000,"金币"],[10800,330000,"金币"],[14400,500000,"金币"],[21600,750000,"金币"],[43200,1300000,"金币"],[64800,2500000,"金币"],[86400,4000000,"金币"],[172800,6500000,"金币"],[432000,9000000,"金币"]],"12000001":[[0,2000,"金币"],[3600,130000,"金币"],[7200,240000,"金币"],[10800,350000,"金币"],[14400,800000,"金币"],[21600,1000000,"金币"],[28800,1700000,"金币"],[43200,2000000,"金币"],[64800,3000000,"金币"],[86400,4000000,"金币"],[172800,6000000,"金币"],[216000,7000000,"金币"],[432000,9500000,"金币"],[691200,17000000,"金币"]],"12000005":[[0,4000,"金币"],[1800,20000,"金币"],[3600,75000,"金币"],[14400,300000,"金币"],[28800,550000,"金币"],[43200,800000,"金币"],[50400,1000000,"金币"],[57600,1200000,"金币"],[86400,2000000,"金币"],[129600,3000000,"金币"],[172800,5000000,"金币"],[216000,6500000,"金币"],[432000,9000000,"金币"],[734400,17500000,"金币"]],"12000002":[[0,12500,"金币"],[3600,75000,"金币"],[10800,220000,"金币"],[14400,750000,"金币"],[36000,900000,"金币"],[39600,1300000,"金币"],[43200,1500000,"金币"],[86400,2000000,"金币"],[172800,3200000,"金币"],[216000,5500000,"金币"],[259200,7000000,"金币"],[432000,9000000,"金币"]],"12000006":[[0,12000,"金币"],[21600,600000,"金币"],[43200,1200000,"金币"],[129600,2500000,"金币"],[172800,5000000,"金币"],[259200,6500000,"金币"],[345600,7500000,"金币"],[604800,11500000,"金币"]],"12000008":[[0,6000,"金币"],[18000,250000,"金币"],[28800,400000,"金币"],[43200,1000000,"金币"],[475200,10500000,"金币"],[777600,18000000,"金币"]],"12000016":[[0,1000000,"金币"],[86400,2000000,"金币"],[172800,2500000,"金币"]],"12000020":[[0,4500000,"金币"],[345600,8500000,"金币"],[432000,12500000,"金币"],[648000,14000000,"金币"]],"12000011":[[120,1000,"夜世界金币"],[300,3000,"夜世界金币"],[1200,10000,"夜世界金币"],[7200,20000,"夜世界金币"],[14400,40000,"夜世界金币"],[43200,60000,"夜世界金币"],[57600,100000,"夜世界金币"],[86400,200000,"夜世界金币"],[129600,300000,"夜世界金币"],[172800,500000,"夜世界金币"]],"12000013":[[600,5000,"夜世界金币"],[1800,10000,"夜世界金币"],[3600,15000,"夜世界金币"],[7200,25000,"夜世界金币"],[21600,50000,"夜世界金币"],[43200,80000,"夜世界金币"],[86400,120000,"夜世界金币"],[129600,250000,"夜世界金币"],[172800,500000,"夜世界金币"],[216000,1500000,"夜世界金币"]],"12000010":[[1800,10000,"夜世界金币"],[3600,30000,"夜世界金币"],[86400,100000,"夜世界金币"],[172800,300000,"夜世界金币"],[259200,500000,"夜世界金币"]],"12000014":[[1800,30000,"夜世界金币"],[3600,40000,"夜世界金币"],[10800,50000,"夜世界金币"],[21600,80000,"夜世界金币"],[43200,120000,"夜世界金币"],[86400,300000,"夜世界金币"],[129600,600000,"夜世界金币"],[172800,1000000,"夜世界金币"],[259200,1400000,"夜世界金币"],[345600,2500000,"夜世界金币"]],"4000000":[[0,0,"圣水"],[0,10000,"圣水"],[3600,50000,"圣水"],[7200,130000,"圣水"],[14400,300000,"圣水"],[28800,800000,"圣水"],[43200,1000000,"圣水"],[86400,1500000,"圣水"],[129600,2500000,"圣水"],[172800,4300000,"圣水"],[216000,5000000,"圣水"],[259200,6000000,"圣水"],[777600,18000000,"圣水"],[1166400,30000000,"圣水"]],"4000001":[[0,0,"圣水"],[3600,20000,"圣水"],[7200,80000,"圣水"],[10800,200000,"圣水"],[28800,500000,"圣水"],[43200,1000000,"圣水"],[86400,1500000,"圣水"],[129600,2300000,"圣水"],[172800,3000000,"圣水"],[216000,3800000,"圣水"],[302400,5500000,"圣水"],[345600,8000000,"圣水"],[604800,11000000,"圣水"],[777600,19000000,"圣水"],[1209600,31000000,"圣水"]],"4000002":[[0,0,"圣水"],[7200,45000,"圣水"],[10800,100000,"圣水"],[21600,500000,"圣水"],[43200,700000,"圣水"],[86400,1600000,"圣水"],[129600,2200000,"圣水"],[172800,3300000,"圣水"],[302400,5500000,"圣水"],[734400,15000000,"圣水"],[907200,22000000,"圣水"]],"4000003":[[0,0,"圣水"],[7200,40000,"圣水"],[14400,150000,"圣水"],[21600,400000,"圣水"],[43200,800000,"圣水"],[86400,1500000,"圣水"],[129600,2300000,"圣水"],[172800,2600000,"圣水"],[194400,3400000,"圣水"],[237600,4600000,"圣水"],[302400,6500000,"圣水"],[345600,8000000,"圣水"],[561600,10500000,"圣水"],[691200,20000000,"圣水"],[1123200,29500000,"圣水"]],"4000004":[[0,0,"圣水"],[10800,80000,"圣水"],[14400,200000,"圣水"],[43200,450000,"圣水"],[57600,1000000,"圣水"],[86400,2400000,"圣水"],[129600,2800000,"圣水"],[172800,3200000,"圣水"],[216000,4300000,"圣水"],[345600,5000000,"圣水"],[388800,8000000,"圣水"],[432000,9000000,"圣水"],[561600,10000000,"圣水"],[777600,19000000,"圣水"],[1080000,29000000,"圣水"]],"4000005":[[0,0,"圣水"],[14400,100000,"圣水"],[21600,400000,"圣水"],[64800,720000,"圣水"],[86400,1300000,"圣水"],[259200,2750000,"圣水"],[280800,4400000,"圣水"],[302400,5000000,"圣水"],[345600,6000000,"圣水"],[604800,10000000,"圣水"],[691200,13000000,"圣水"],[864000,15500000,"圣水"],[993600,22500000,"圣水"],[1036800,28000000,"圣水"]],"4000006":[[0,0,"圣水"],[14400,120000,"圣水"],[18000,300000,"圣水"],[43200,600000,"圣水"],[64800,1200000,"圣水"],[129600,2000000,"圣水"],[172800,2500000,"圣水"],[194400,3100000,"圣水"],[216000,4000000,"圣水"],[259200,4700000,"圣水"],[388800,7000000,"圣水"],[604800,9000000,"圣水"],[648000,11500000,"圣水"],[777600,21000000,"圣水"],[1252800,32000000,"圣水"]],"4000007":[[0,0,"圣水"],[43200,450000,"圣水"],[86400,900000,"圣水"],[172800,2500000,"圣水"],[259200,4000000,"圣水"],[345600,5500000,"圣水"],[561600,9500000,"圣水"],[604800,11000000,"圣水"],[626400,13000000,"圣水"],[820800,15000000,"圣水"],[993600,20000000,"圣水"],[1123200,29500000,"圣水"]],"4000008":[[0,0,"圣水"],[64800,1000000,"圣水"],[129600,2000000,"圣水"],[172800,3000000,"圣水"],[259200,3800000,"圣水"],[345600,4900000,"圣水"],[388800,5000000,"圣水"],[432000,7500000,"圣水"],[604800,10500000,"圣水"],[648000,12000000,"圣水"],[691200,13500000,"圣水"],[734400,15500000,"圣水"],[993600,21000000,"圣水"],[1080000,28500000,"圣水"]],"4000009":[[0,0,"圣水"],[43200,600000,"圣水"],[64800,1300000,"圣水"],[86400,2000000,"圣水"],[129600,2100000,"圣水"],[172800,2500000,"圣水"],[259200,4500000,"圣水"],[302400,5000000,"圣水"],[345600,5800000,"圣水"],[432000,7500000,"圣水"],[604800,9500000,"圣水"],[648000,12000000,"圣水"],[864000,21000000,"圣水"],[993600,28000000,"圣水"]],"4000010":[[0,0,"黑油"],[21600,1000,"黑油"],[28800,2500,"黑油"],[43200,5000,"黑油"],[86400,10000,"黑油"],[129600,15000,"黑油"],[151200,31500,"黑油"],[172800,47500,"黑油"],[216000,60000,"黑油"],[302400,80000,"黑油"],[345600,100000,"黑油"],[388800,120000,"黑油"],[518400,150000,"黑油"],[734400,280000,"黑油"],[1080000,430000,"黑油"]],"4000011":[[0,0,"黑油"],[36000,2000,"黑油"],[64800,3500,"黑油"],[86400,5000,"黑油"],[172800,10000,"黑油"],[194400,18500,"黑油"],[216000,35000,"黑油"],[259200,47500,"黑油"],[302400,50000,"黑油"],[345600,85000,"黑油"],[388800,95000,"黑油"],[432000,115000,"黑油"],[475200,135000,"黑油"],[561600,155000,"黑油"],[907200,285000,"黑油"],[1166400,440000,"黑油"]],"4000012":[[0,0,"黑油"],[28800,3000,"黑油"],[86400,5000,"黑油"],[129600,10000,"黑油"],[151200,16000,"黑油"],[172800,31500,"黑油"],[194400,55000,"黑油"],[237600,70000,"黑油"],[345600,95000,"黑油"],[388800,110000,"黑油"],[432000,140000,"黑油"],[820800,235000,"黑油"],[907200,370000,"黑油"]],"4000013":[[0,0,"黑油"],[57600,4000,"黑油"],[129600,6000,"黑油"],[172800,10000,"黑油"],[194400,18500,"黑油"],[216000,26500,"黑油"],[237600,38500,"黑油"],[259200,50000,"黑油"],[302400,62500,"黑油"],[345600,80000,"黑油"],[388800,95000,"黑油"],[432000,110000,"黑油"],[475200,135000,"黑油"],[561600,160000,"黑油"],[907200,295000,"黑油"],[1209600,455000,"黑油"]],"4000015":[[0,0,"黑油"],[172800,20000,"黑油"],[259200,29000,"黑油"],[302400,45000,"黑油"],[345600,62500,"黑油"],[388800,125000,"黑油"],[604800,175000,"黑油"],[864000,300000,"黑油"],[1252800,460000,"黑油"]],"4000017":[[0,0,"黑油"],[172800,14000,"黑油"],[216000,21500,"黑油"],[259200,42500,"黑油"],[302400,50000,"黑油"],[604800,80000,"黑油"],[648000,190000,"黑油"],[907200,285000,"黑油"],[950400,375000,"黑油"]],"4000022":[[0,0,"黑油"],[172800,32500,"黑油"],[216000,44000,"黑油"],[259200,62500,"黑油"],[302400,75000,"黑油"],[475200,100000,"黑油"],[604800,145000,"黑油"],[648000,175000,"黑油"],[691200,205000,"黑油"],[777600,245000,"黑油"],[993600,385000,"黑油"]],"4000023":[[0,0,"圣水"],[86400,1500000,"圣水"],[129600,2000000,"圣水"],[172800,2800000,"圣水"],[237600,3700000,"圣水"],[259200,4800000,"圣水"],[302400,5500000,"圣水"],[475200,8500000,"圣水"],[604800,11000000,"圣水"],[626400,13500000,"圣水"],[648000,15000000,"圣水"],[950400,21000000,"圣水"],[1080000,29000000,"圣水"]],"4000024":[[0,0,"圣水"],[86400,1500000,"圣水"],[172800,2600000,"圣水"],[194400,3000000,"圣水"],[216000,4000000,"圣水"],[259200,4800000,"圣水"],[302400,5500000,"圣水"],[432000,7000000,"圣水"],[475200,9000000,"圣水"],[518400,10500000,"圣水"],[561600,12000000,"圣水"],[691200,19000000,"圣水"],[950400,28000000,"圣水"]],"4000026":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000027":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000028":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000029":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000030":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000031":[[0,0,"夜世界圣水"],[0,3500,"夜世界圣水"],[300,7000,"夜世界圣水"],[900,10000,"夜世界圣水"],[18000,90000,"夜世界圣水"],[36000,180000,"夜世界圣水"],[54000,300000,"夜世界圣水"],[72000,330000,"夜世界圣水"],[86400,700000,"夜世界圣水"],[129600,900000,"夜世界圣水"],[172800,1000000,"夜世界圣水"],[216000,1200000,"夜世界圣水"],[302400,2000000,"夜世界圣水"],[388800,2200000,"夜世界圣水"],[475200,3000000,"夜世界圣水"],[475200,3200000,"夜世界圣水"],[518400,3800000,"夜世界圣水"],[518400,4000000,"夜世界圣水"],[561600,4600000,"夜世界圣水"],[561600,5200000,"夜世界圣水"]],"4000032":[[0,0,"夜世界圣水"],[180,5000,"夜世界圣水"],[600,8000,"夜世界圣水"],[1800,12000,"夜世界圣水"],[21600,100000,"夜世界圣水"],[39600,200000,"夜世界圣水"],[57600,320000,"夜世界圣水"],[75600,350000,"夜世界圣水"],[86400,800000,"夜世界圣水"],[129600,1000000,"夜世界圣水"],[172800,1100000,"夜世界圣水"],[216000,1300000,"夜世界圣水"],[302400,2100000,"夜世界圣水"],[388800,2300000,"夜世界圣水"],[475200,3100000,"夜世界圣水"],[475200,3300000,"夜世界圣水"],[518400,3900000,"夜世界圣水"],[518400,4100000,"夜世界圣水"],[561600,4700000,"夜世界圣水"],[561600,5300000,"夜世界圣水"]],"4000033":[[0,0,"夜世界圣水"],[14400,50000,"夜世界圣水"],[28800,110000,"夜世界圣水"],[43200,220000,"夜世界圣水"],[64800,330000,"夜世界圣水"],[86400,360000,"夜世界圣水"],[129600,900000,"夜世界圣水"],[172800,1100000,"夜世界圣水"],[172800,1300000,"夜世界圣水"],[216000,1500000,"夜世界圣水"],[302400,2300000,"夜世界圣水"],[388800,2500000,"夜世界圣水"],[475200,3300000,"夜世界圣水"],[475200,3500000,"夜世界圣水"],[518400,4000000,"夜世界圣水"],[518400,4200000,"夜世界圣水"],[561600,4800000,"夜世界圣水"],[561600,5400000,"夜世界圣水"]],"4000034":[[0,0,"夜世界圣水"],[18000,60000,"夜世界圣水"],[36000,120000,"夜世界圣水"],[57600,240000,"夜世界圣水"],[72000,350000,"夜世界圣水"],[86400,380000,"夜世界圣水"],[129600,1000000,"夜世界圣水"],[172800,1200000,"夜世界圣水"],[172800,1300000,"夜世界圣水"],[216000,1500000,"夜世界圣水"],[302400,2300000,"夜世界圣水"],[388800,2500000,"夜世界圣水"],[475200,3300000,"夜世界圣水"],[475200,3500000,"夜世界圣水"],[518400,4000000,"夜世界圣水"],[518400,4200000,"夜世界圣水"],[561600,4800000,"夜世界圣水"],[561600,5400000,"夜世界圣水"]],"4000035":[[0,0,"夜世界圣水"],[57600,320000,"夜世界圣水"],[72000,340000,"夜世界圣水"],[86400,360000,"夜世界圣水"],[129600,900000,"夜世界圣水"],[172800,1000000,"夜世界圣水"],[172800,1200000,"夜世界圣水"],[216000,1400000,"夜世界圣水"],[302400,2200000,"夜世界圣水"],[388800,2400000,"夜世界圣水"],[475200,3200000,"夜世界圣水"],[475200,3400000,"夜世界圣水"],[518400,3900000,"夜世界圣水"],[518400,4100000,"夜世界圣水"],[561600,4700000,"夜世界圣水"],[561600,5300000,"夜世界圣水"]],"4000036":[[0,0,"夜世界圣水"],[388800,3600000,"夜世界圣水"],[475200,3800000,"夜世界圣水"],[475200,4000000,"夜世界圣水"],[518400,4600000,"夜世界圣水"],[518400,4800000,"夜世界圣水"],[561600,5600000,"夜世界圣水"],[561600,5800000,"夜世界圣水"]],"4000037":[[0,0,"夜世界圣水"],[86400,1000000,"夜世界圣水"],[129600,1100000,"夜世界圣水"],[172800,1200000,"夜世界圣水"],[172800,1400000,"夜世界圣水"],[216000,1600000,"夜世界圣水"],[302400,2400000,"夜世界圣水"],[388800,2600000,"夜世界圣水"],[475200,3400000,"夜世界圣水"],[475200,3600000,"夜世界圣水"],[518400,4100000,"夜世界圣水"],[518400,4300000,"夜世界圣水"],[561600,5300000,"夜世界圣水"],[561600,5700000,"夜世界圣水"]],"4000038":[[0,0,"夜世界圣水"],[216000,2400000,"夜世界圣水"],[302400,2600000,"夜世界圣水"],[388800,2800000,"夜世界圣水"],[475200,3600000,"夜世界圣水"],[475200,3800000,"夜世界圣水"],[518400,4300000,"夜世界圣水"],[518400,4500000,"夜世界圣水"],[561600,5500000,"夜世界圣水"],[561600,5700000,"夜世界圣水"]],"4000041":[[0,0,"夜世界圣水"],[57600,360000,"夜世界圣水"],[72000,380000,"夜世界圣水"],[86400,400000,"夜世界圣水"],[129600,1000000,"夜世界圣水"],[172800,1200000,"夜世界圣水"],[172800,1400000,"夜世界圣水"],[216000,1600000,"夜世界圣水"],[302400,2400000,"夜世界圣水"],[388800,2600000,"夜世界圣水"],[475200,3400000,"夜世界圣水"],[475200,3600000,"夜世界圣水"],[518400,4100000,"夜世界圣水"],[518400,4300000,"夜世界圣水"],[561600,5100000,"夜世界圣水"],[561600,5500000,"夜世界圣水"]],"4000042":[[0,0,"夜世界圣水"],[172800,1400000,"夜世界圣水"],[172800,1600000,"夜世界圣水"],[216000,1800000,"夜世界圣水"],[302400,2500000,"夜世界圣水"],[388800,2700000,"夜世界圣水"],[475200,3500000,"夜世界圣水"],[475200,3700000,"夜世界圣水"],[518400,4200000,"夜世界圣水"],[518400,4400000,"夜世界圣水"],[561600,5200000,"夜世界圣水"],[561600,5600000,"夜世界圣水"]],"4000045":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000047":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000048":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000050":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000051":[[0,0,"圣水"],[172800,2500000,"圣水"],[259200,3500000,"圣水"],[604800,6500000,"圣水"],[777600,10000000,"圣水"],[864000,17500000,"圣水"]],"4000052":[[0,0,"圣水"],[172800,2500000,"圣水"],[259200,3500000,"圣水"],[604800,6500000,"圣水"],[777600,10000000,"圣水"],[907200,18500000,"圣水"]],"4000053":[[0,0,"圣水"],[259200,5000000,"圣水"],[345600,6000000,"圣水"],[604800,10000000,"圣水"],[648000,12000000,"圣水"],[691200,14000000,"圣水"],[734400,15500000,"圣水"],[950400,19000000,"圣水"],[993600,25000000,"圣水"]],"4000055":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000056":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000057":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000058":[[0,0,"黑油"],[172800,27500,"黑油"],[216000,42500,"黑油"],[259200,50000,"黑油"],[302400,55000,"黑油"],[518400,100000,"黑油"],[604800,130000,"黑油"],[648000,170000,"黑油"],[734400,225000,"黑油"]],"4000059":[[0,0,"圣水"],[345600,6000000,"圣水"],[388800,7000000,"圣水"],[604800,9000000,"圣水"],[648000,10500000,"圣水"],[691200,13000000,"圣水"],[734400,15000000,"圣水"],[777600,18000000,"圣水"],[1036800,22500000,"圣水"],[1123200,29500000,"圣水"]],"4000061":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000062":[[0,0,"圣水"],[172800,2500000,"圣水"],[259200,3500000,"圣水"],[604800,6500000,"圣水"],[777600,10000000,"圣水"],[950400,19500000,"圣水"]],"4000063":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000064":[[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"]],"4000065":[[0,0,"圣水"],[475200,7000000,"圣水"],[648000,11000000,"圣水"],[734400,13500000,"圣水"],[820800,17500000,"圣水"],[993600,21000000,"圣水"],[1080000,28500000,"圣水"]],"4000066":[[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"]],"4000067":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000070":[[0,0,"夜世界圣水"],[475200,4000000,"夜世界圣水"],[518400,4200000,"夜世界圣水"],[518400,4400000,"夜世界圣水"],[561600,5400000,"夜世界圣水"],[561600,5800000,"夜世界圣水"]],"4000072":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000075":[[0,0,"圣水"],[259200,3500000,"圣水"],[345600,5000000,"圣水"],[604800,8000000,"圣水"],[734400,14500000,"圣水"],[993600,20500000,"圣水"]],"4000076":[[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"]],"4000080":[[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"]],"4000081":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000082":[[0,0,"黑油"],[345600,45000,"黑油"],[604800,90000,"黑油"],[864000,275000,"黑油"],[1080000,425000,"黑油"]],"4000083":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000084":[[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"]],"4000087":[[0,0,"圣水"],[259200,3200000,"圣水"],[345600,4500000,"圣水"],[604800,7500000,"圣水"],[734400,14500000,"圣水"],[1036800,21500000,"圣水"]],"4000091":[[0,0,"圣水"],[259200,5500000,"圣水"],[345600,8000000,"圣水"],[604800,10000000,"圣水"],[734400,14500000,"圣水"],[1296000,31000000,"圣水"]],"4000092":[[0,0,"圣水"],[345600,6000000,"圣水"],[432000,8500000,"圣水"],[691200,10000000,"圣水"],[777600,17000000,"圣水"],[1123200,24500000,"圣水"]],"4000094":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000095":[[0,0,"圣水"],[648000,11500000,"圣水"],[734400,13500000,"圣水"],[777600,15500000,"圣水"],[993600,18000000,"圣水"],[1036800,28000000,"圣水"]],"4000097":[[0,0,"黑油"],[432000,75000,"黑油"],[604800,125000,"黑油"],[648000,150000,"黑油"]],"4000098":[[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"],[0,0,"黑油"]],"4000101":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000102":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000103":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000104":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000106":[[0,0,"夜世界圣水"],[518400,4400000,"夜世界圣水"],[561600,5400000,"夜世界圣水"],[561600,5800000,"夜世界圣水"]],"4000109":[[0,0,"黑油"],[950400,220000,"黑油"],[1036800,300000,"黑油"],[1123200,355000,"黑油"],[1166400,435000,"黑油"]],"4000110":[[0,0,"圣水"],[648000,14000000,"圣水"],[777600,16000000,"圣水"],[1080000,23000000,"圣水"],[1123200,29000000,"圣水"]],"4000118":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000119":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000120":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000121":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000122":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000123":[[0,0,"黑油"],[604800,110000,"黑油"],[648000,130000,"黑油"],[691200,150000,"黑油"],[734400,215000,"黑油"],[1080000,340000,"黑油"],[1123200,415000,"黑油"]],"4000125":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000130":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000132":[[0,0,"圣水"],[777600,15500000,"圣水"],[820800,16000000,"圣水"],[993600,20500000,"圣水"],[1123200,29500000,"圣水"]],"4000135":[[0,0,"圣水"],[518400,8500000,"圣水"],[691200,10000000,"圣水"],[777600,17000000,"圣水"]],"4000136":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000142":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000147":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000150":[[0,0,"黑油"],[734400,175000,"黑油"],[777600,200000,"黑油"],[993600,265000,"黑油"]],"4000156":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000157":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000158":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000159":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000167":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000177":[[0,0,"圣水"],[864000,20000000,"圣水"],[993600,22000000,"圣水"],[1080000,28000000,"圣水"]],"4000185":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000188":[[0,0,"圣水"],[864000,22000000,"圣水"],[1123200,25000000,"圣水"],[1166400,28000000,"圣水"]],"4000190":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000194":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"4000195":[[0,0,"圣水"],[950400,23500000,"圣水"],[1339200,32500000,"圣水"]],"4000196":[[0,0,"圣水"],[1036800,25000000,"圣水"],[1382400,32500000,"圣水"]],"4000197":[[0,0,"圣水"],[907200,23000000,"圣水"],[1209600,30500000,"圣水"]],"4000198":[[0,0,"黑油"],[993600,370000,"黑油"],[1209600,465000,"黑油"]],"4000199":[[0,0,"圣水"],[1166400,28500000,"圣水"],[1339200,32000000,"圣水"]],"4000200":[[0,0,"黑油"],[1123200,420000,"黑油"],[1382400,500000,"黑油"]],"4000201":[[0,0,"黑油"],[1080000,415000,"黑油"],[1296000,480000,"黑油"]],"4000202":[[0,0,"圣水"],[864000,21000000,"圣水"],[1166400,30500000,"圣水"]],"4000203":[[0,0,"圣水"],[1188000,29000000,"圣水"],[1360800,32000000,"圣水"]],"4000204":[[0,0,"圣水"],[1144800,28000000,"圣水"],[1317600,32000000,"圣水"]],"4000205":[[0,0,"圣水"],[1209600,29500000,"圣水"],[1382400,32000000,"圣水"]],"4000206":[[0,0,"圣水"],[1123200,27500000,"圣水"],[1296000,32000000,"圣水"]],"26000000":[[0,0,"圣水"],[7200,50000,"圣水"],[14400,100000,"圣水"],[21600,200000,"圣水"],[86400,600000,"圣水"],[129600,1500000,"圣水"],[259200,2500000,"圣水"],[302400,4200000,"圣水"],[432000,6300000,"圣水"],[475200,9000000,"圣水"],[604800,13500000,"圣水"],[799200,17000000,"圣水"],[950400,20000000,"圣水"],[1296000,31000000,"圣水"]],"26000001":[[0,0,"圣水"],[10800,75000,"圣水"],[21600,150000,"圣水"],[43200,300000,"圣水"],[86400,900000,"圣水"],[129600,1800000,"圣水"],[259200,3000000,"圣水"],[432000,6000000,"圣水"],[496800,10500000,"圣水"],[604800,14000000,"圣水"],[756000,16000000,"圣水"],[907200,19500000,"圣水"],[1252800,29500000,"圣水"]],"26000002":[[0,0,"圣水"],[21600,400000,"圣水"],[43200,800000,"圣水"],[86400,1000000,"圣水"],[172800,2000000,"圣水"],[345600,5000000,"圣水"],[1101600,24000000,"圣水"]],"26000003":[[0,0,"圣水"],[86400,1000000,"圣水"],[172800,2000000,"圣水"],[345600,5000000,"圣水"],[388800,7500000,"圣水"]],"26000005":[[0,0,"圣水"],[86400,1200000,"圣水"],[129600,1700000,"圣水"],[172800,3000000,"圣水"],[216000,4200000,"圣水"],[302400,6000000,"圣水"],[432000,7000000,"圣水"],[1015200,21500000,"圣水"]],"26000006":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"26000009":[[0,0,"黑油"],[21600,5000,"黑油"],[64800,10000,"黑油"],[172800,21500,"黑油"],[259200,35000,"黑油"],[345600,55000,"黑油"],[432000,77500,"黑油"],[496800,100000,"黑油"],[604800,135000,"黑油"],[626400,175000,"黑油"],[691200,200000,"黑油"],[864000,280000,"黑油"],[1166400,425000,"黑油"]],"26000010":[[0,0,"黑油"],[43200,6000,"黑油"],[86400,12000,"黑油"],[259200,25500,"黑油"],[302400,42000,"黑油"],[604800,110000,"黑油"],[734400,200000,"黑油"],[1036800,305000,"黑油"]],"26000011":[[0,0,"黑油"],[86400,8000,"黑油"],[172800,17000,"黑油"],[259200,30000,"黑油"],[345600,38500,"黑油"],[648000,165000,"黑油"],[799200,255000,"黑油"],[1123200,415000,"黑油"]],"26000016":[[0,0,"圣水"],[86400,1500000,"圣水"],[172800,2500000,"圣水"],[194400,3000000,"圣水"],[216000,4000000,"圣水"],[345600,5000000,"圣水"],[388800,7000000,"圣水"],[604800,9000000,"圣水"],[972000,21000000,"圣水"]],"26000017":[[0,0,"黑油"],[43200,11000,"黑油"],[86400,17000,"黑油"],[172800,25000,"黑油"],[216000,40000,"黑油"],[259200,50000,"黑油"],[345600,75000,"黑油"],[453600,120000,"黑油"]],"26000028":[[0,0,"黑油"],[64800,13000,"黑油"],[129600,25500,"黑油"],[194400,35000,"黑油"],[345600,47500,"黑油"],[604800,140000,"黑油"],[626400,190000,"黑油"],[799200,245000,"黑油"],[1123200,415000,"黑油"]],"26000035":[[0,0,"圣水"],[259200,5000000,"圣水"],[345600,6000000,"圣水"],[432000,7000000,"圣水"]],"26000053":[[0,0,"圣水"],[604800,7500000,"圣水"],[626400,8000000,"圣水"],[648000,9000000,"圣水"],[691200,13000000,"圣水"],[799200,17000000,"圣水"],[950400,19500000,"圣水"]],"26000070":[[0,0,"黑油"],[432000,62500,"黑油"],[604800,110000,"黑油"],[777600,175000,"黑油"],[972000,295000,"黑油"]],"26000073":[[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"],[0,0,"圣水"]],"26000098":[[0,0,"圣水"],[604800,18000000,"圣水"],[648000,18500000,"圣水"],[907200,19000000,"圣水"],[1101600,24000000,"圣水"]],"26000109":[[0,0,"黑油"],[604800,120000,"黑油"],[842400,200000,"黑油"],[864000,230000,"黑油"],[907200,250000,"黑油"],[950400,290000,"黑油"]],"26000120":[[0,0,"圣水"],[820800,18500000,"圣水"],[1036800,19000000,"圣水"],[1058400,22000000,"圣水"],[1296000,31000000,"圣水"]],"26000123":[[0,0,"黑油"],[777600,150000,"黑油"],[1036800,250000,"黑油"],[1123200,350000,"黑油"]],"26000153":[[0,0,"圣水"],[1123200,21000000,"圣水"],[1209600,25500000,"圣水"],[1339200,32000000,"圣水"]],"28000000":[[0,0,"黑油"],[7200,5000,"黑油"],[14400,5500,"黑油"],[28800,6000,"黑油"],[36000,6500,"黑油"],[43200,7000,"黑油"],[50400,7500,"黑油"],[57600,8000,"黑油"],[64800,8500,"黑油"],[72000,10000,"黑油"],[79200,10500,"黑油"],[86400,11000,"黑油"],[86400,11500,"黑油"],[86400,12000,"黑油"],[86400,12500,"黑油"],[86400,13000,"黑油"],[86400,13500,"黑油"],[86400,14000,"黑油"],[86400,14500,"黑油"],[86400,15000,"黑油"],[86400,17000,"黑油"],[86400,19000,"黑油"],[86400,21000,"黑油"],[86400,23000,"黑油"],[86400,25000,"黑油"],[172800,27000,"黑油"],[172800,29000,"黑油"],[172800,31000,"黑油"],[172800,33000,"黑油"],[172800,35000,"黑油"],[194400,37000,"黑油"],[194400,39000,"黑油"],[194400,41000,"黑油"],[194400,43000,"黑油"],[194400,45000,"黑油"],[216000,47000,"黑油"],[216000,49000,"黑油"],[216000,51000,"黑油"],[216000,53000,"黑油"],[216000,55000,"黑油"],[259200,58000,"黑油"],[259200,61000,"黑油"],[259200,64000,"黑油"],[259200,67000,"黑油"],[259200,70000,"黑油"],[259200,73000,"黑油"],[259200,76000,"黑油"],[259200,79000,"黑油"],[259200,82000,"黑油"],[259200,85000,"黑油"],[259200,86000,"黑油"],[259200,87000,"黑油"],[259200,88000,"黑油"],[259200,89000,"黑油"],[259200,90000,"黑油"],[259200,93000,"黑油"],[259200,96000,"黑油"],[259200,99000,"黑油"],[259200,102000,"黑油"],[259200,105000,"黑油"],[345600,107000,"黑油"],[345600,109000,"黑油"],[345600,111000,"黑油"],[345600,113000,"黑油"],[345600,115000,"黑油"],[345600,117000,"黑油"],[345600,119000,"黑油"],[345600,121000,"黑油"],[345600,123000,"黑油"],[345600,125000,"黑油"],[345600,130000,"黑油"],[345600,135000,"黑油"],[345600,140000,"黑油"],[345600,145000,"黑油"],[345600,150000,"黑油"],[345600,155000,"黑油"],[345600,160000,"黑油"],[345600,165000,"黑油"],[345600,170000,"黑油"],[345600,175000,"黑油"],[432000,180000,"黑油"],[432000,185000,"黑油"],[432000,190000,"黑油"],[432000,195000,"黑油"],[432000,200000,"黑油"],[518400,215000,"黑油"],[518400,225000,"黑油"],[518400,235000,"黑油"],[518400,245000,"黑油"],[518400,255000,"黑油"],[604800,280000,"黑油"],[604800,290000,"黑油"],[604800,300000,"黑油"],[604800,310000,"黑油"],[604800,320000,"黑油"],[604800,340000,"黑油"],[604800,350000,"黑油"],[604800,360000,"黑油"],[604800,370000,"黑油"],[604800,380000,"黑油"],[691200,400000,"黑油"],[691200,410000,"黑油"],[691200,420000,"黑油"],[691200,430000,"黑油"],[691200,440000,"黑油"],[691200,445000,"黑油"],[691200,450000,"黑油"],[691200,455000,"黑油"],[691200,460000,"黑油"],[691200,465000,"黑油"],[691200,500000,"黑油"],[691200,505000,"黑油"],[691200,510000,"黑油"],[691200,515000,"黑油"],[691200,520000,"黑油"]],"28000001":[[0,0,"黑油"],[7200,5000,"黑油"],[14400,5500,"黑油"],[28800,6000,"黑油"],[36000,6500,"黑油"],[43200,7000,"黑油"],[50400,7500,"黑油"],[57600,8000,"黑油"],[64800,8500,"黑油"],[72000,10000,"黑油"],[79200,10500,"黑油"],[86400,11000,"黑油"],[86400,11500,"黑油"],[86400,12000,"黑油"],[86400,12500,"黑油"],[86400,13000,"黑油"],[86400,13500,"黑油"],[86400,14000,"黑油"],[86400,14500,"黑油"],[86400,15000,"黑油"],[86400,17000,"黑油"],[86400,19000,"黑油"],[86400,21000,"黑油"],[86400,23000,"黑油"],[86400,25000,"黑油"],[172800,27000,"黑油"],[172800,29000,"黑油"],[172800,31000,"黑油"],[172800,33000,"黑油"],[172800,35000,"黑油"],[194400,37000,"黑油"],[194400,39000,"黑油"],[194400,41000,"黑油"],[194400,43000,"黑油"],[194400,45000,"黑油"],[216000,47000,"黑油"],[216000,49000,"黑油"],[216000,51000,"黑油"],[216000,53000,"黑油"],[216000,55000,"黑油"],[259200,58000,"黑油"],[259200,61000,"黑油"],[259200,64000,"黑油"],[259200,67000,"黑油"],[259200,70000,"黑油"],[259200,73000,"黑油"],[259200,76000,"黑油"],[259200,79000,"黑油"],[259200,82000,"黑油"],[259200,85000,"黑油"],[259200,86000,"黑油"],[259200,87000,"黑油"],[259200,88000,"黑油"],[259200,89000,"黑油"],[259200,90000,"黑油"],[259200,93000,"黑油"],[259200,96000,"黑油"],[259200,99000,"黑油"],[259200,102000,"黑油"],[259200,105000,"黑油"],[345600,107000,"黑油"],[345600,109000,"黑油"],[345600,111000,"黑油"],[345600,113000,"黑油"],[345600,115000,"黑油"],[345600,117000,"黑油"],[345600,119000,"黑油"],[345600,121000,"黑油"],[345600,123000,"黑油"],[345600,125000,"黑油"],[345600,130000,"黑油"],[345600,135000,"黑油"],[345600,140000,"黑油"],[345600,145000,"黑油"],[345600,150000,"黑油"],[345600,155000,"黑油"],[345600,160000,"黑油"],[345600,165000,"黑油"],[345600,170000,"黑油"],[345600,175000,"黑油"],[432000,180000,"黑油"],[432000,185000,"黑油"],[432000,190000,"黑油"],[432000,195000,"黑油"],[432000,200000,"黑油"],[518400,215000,"黑油"],[518400,225000,"黑油"],[518400,235000,"黑油"],[518400,245000,"黑油"],[518400,255000,"黑油"],[604800,280000,"黑油"],[604800,290000,"黑油"],[604800,300000,"黑油"],[604800,310000,"黑油"],[604800,320000,"黑油"],[604800,340000,"黑油"],[604800,350000,"黑油"],[604800,360000,"黑油"],[604800,370000,"黑油"],[604800,380000,"黑油"],[691200,400000,"黑油"],[691200,410000,"黑油"],[691200,420000,"黑油"],[691200,430000,"黑油"],[691200,440000,"黑油"],[691200,445000,"黑油"],[691200,450000,"黑油"],[691200,455000,"黑油"],[691200,460000,"黑油"],[691200,465000,"黑油"],[691200,500000,"黑油"],[691200,505000,"黑油"],[691200,510000,"黑油"],[691200,515000,"黑油"],[691200,520000,"黑油"]],"28000002":[[0,0,"圣水"],[7200,1000000,"圣水"],[14400,1100000,"圣水"],[28800,1200000,"圣水"],[36000,1400000,"圣水"],[43200,1500000,"圣水"],[50400,1700000,"圣水"],[57600,1800000,"圣水"],[64800,2000000,"圣水"],[72000,2300000,"圣水"],[86400,2700000,"圣水"],[86400,3000000,"圣水"],[86400,3400000,"圣水"],[86400,3700000,"圣水"],[86400,4100000,"圣水"],[86400,4400000,"圣水"],[86400,4800000,"圣水"],[86400,5100000,"圣水"],[86400,5500000,"圣水"],[86400,6000000,"圣水"],[86400,6100000,"圣水"],[86400,6200000,"圣水"],[86400,6300000,"圣水"],[86400,6400000,"圣水"],[86400,6500000,"圣水"],[129600,6600000,"圣水"],[129600,6700000,"圣水"],[129600,6800000,"圣水"],[129600,6900000,"圣水"],[129600,7000000,"圣水"],[172800,7100000,"圣水"],[172800,7200000,"圣水"],[172800,7300000,"圣水"],[172800,7400000,"圣水"],[172800,7500000,"圣水"],[172800,7600000,"圣水"],[172800,7700000,"圣水"],[172800,7800000,"圣水"],[172800,7900000,"圣水"],[172800,8000000,"圣水"],[259200,8300000,"圣水"],[259200,8600000,"圣水"],[259200,8900000,"圣水"],[259200,9200000,"圣水"],[259200,9500000,"圣水"],[259200,9800000,"圣水"],[259200,10100000,"圣水"],[259200,10400000,"圣水"],[259200,10700000,"圣水"],[259200,11000000,"圣水"],[345600,11400000,"圣水"],[345600,11800000,"圣水"],[345600,12200000,"圣水"],[345600,12600000,"圣水"],[345600,13000000,"圣水"],[345600,13400000,"圣水"],[345600,13800000,"圣水"],[345600,14200000,"圣水"],[345600,14600000,"圣水"],[345600,15000000,"圣水"],[518400,15500000,"圣水"],[518400,16000000,"圣水"],[518400,16500000,"圣水"],[518400,17000000,"圣水"],[518400,17500000,"圣水"],[604800,18000000,"圣水"],[604800,18500000,"圣水"],[604800,19000000,"圣水"],[604800,19500000,"圣水"],[604800,20000000,"圣水"],[604800,20500000,"圣水"],[604800,21000000,"圣水"],[604800,21500000,"圣水"],[604800,22000000,"圣水"],[604800,22500000,"圣水"],[691200,23000000,"圣水"],[691200,23500000,"圣水"],[691200,24000000,"圣水"],[691200,24500000,"圣水"],[691200,25500000,"圣水"],[691200,26500000,"圣水"],[691200,27500000,"圣水"],[691200,28500000,"圣水"],[691200,29000000,"圣水"],[691200,29500000,"圣水"],[691200,31000000,"圣水"],[691200,31250000,"圣水"],[691200,31500000,"圣水"],[691200,31750000,"圣水"],[691200,32000000,"圣水"]],"28000003":[[0,0,"夜世界圣水"],[43200,1000000,"夜世界圣水"],[43200,1100000,"夜世界圣水"],[86400,1200000,"夜世界圣水"],[86400,1300000,"夜世界圣水"],[129600,1500000,"夜世界圣水"],[129600,1600000,"夜世界圣水"],[172800,1700000,"夜世界圣水"],[172800,1800000,"夜世界圣水"],[216000,1900000,"夜世界圣水"],[216000,2100000,"夜世界圣水"],[259200,2200000,"夜世界圣水"],[259200,2300000,"夜世界圣水"],[302400,2400000,"夜世界圣水"],[302400,2500000,"夜世界圣水"],[345600,2600000,"夜世界圣水"],[345600,2700000,"夜世界圣水"],[345600,2800000,"夜世界圣水"],[345600,2900000,"夜世界圣水"],[345600,3000000,"夜世界圣水"],[432000,3100000,"夜世界圣水"],[432000,3200000,"夜世界圣水"],[432000,3300000,"夜世界圣水"],[432000,3400000,"夜世界圣水"],[432000,3500000,"夜世界圣水"],[518400,3600000,"夜世界圣水"],[518400,3700000,"夜世界圣水"],[518400,3800000,"夜世界圣水"],[518400,3900000,"夜世界圣水"],[518400,4000000,"夜世界圣水"],[604800,4100000,"夜世界圣水"],[604800,4200000,"夜世界圣水"],[604800,4300000,"夜世界圣水"],[604800,4400000,"夜世界圣水"],[604800,4500000,"夜世界圣水"]],"28000004":[[0,0,"黑油"],[14400,10000,"黑油"],[36000,15000,"黑油"],[43200,20000,"黑油"],[72000,25000,"黑油"],[86400,30000,"黑油"],[86400,35000,"黑油"],[86400,40000,"黑油"],[86400,45000,"黑油"],[86400,50000,"黑油"],[86400,53000,"黑油"],[86400,56000,"黑油"],[86400,59000,"黑油"],[86400,62000,"黑油"],[86400,65000,"黑油"],[129600,70000,"黑油"],[129600,75000,"黑油"],[129600,80000,"黑油"],[129600,85000,"黑油"],[129600,90000,"黑油"],[172800,95000,"黑油"],[172800,100000,"黑油"],[172800,105000,"黑油"],[172800,110000,"黑油"],[172800,115000,"黑油"],[259200,120000,"黑油"],[259200,125000,"黑油"],[259200,130000,"黑油"],[259200,135000,"黑油"],[259200,140000,"黑油"],[345600,145000,"黑油"],[345600,150000,"黑油"],[345600,155000,"黑油"],[345600,160000,"黑油"],[345600,165000,"黑油"],[432000,170000,"黑油"],[432000,175000,"黑油"],[432000,180000,"黑油"],[432000,200000,"黑油"],[432000,220000,"黑油"],[432000,240000,"黑油"],[518400,260000,"黑油"],[561600,280000,"黑油"],[604800,300000,"黑油"],[604800,320000,"黑油"],[604800,340000,"黑油"],[604800,350000,"黑油"],[604800,360000,"黑油"],[604800,370000,"黑油"],[604800,380000,"黑油"],[691200,400000,"黑油"],[691200,410000,"黑油"],[691200,420000,"黑油"],[691200,430000,"黑油"],[691200,450000,"黑油"],[691200,500000,"黑油"],[691200,505000,"黑油"],[691200,510000,"黑油"],[691200,515000,"黑油"],[691200,520000,"黑油"]],"28000005":[[0,0,"夜世界圣水"],[432000,2600000,"夜世界圣水"],[432000,2700000,"夜世界圣水"],[432000,2800000,"夜世界圣水"],[432000,2900000,"夜世界圣水"],[432000,3000000,"夜世界圣水"],[432000,3100000,"夜世界圣水"],[432000,3200000,"夜世界圣水"],[432000,3300000,"夜世界圣水"],[432000,3400000,"夜世界圣水"],[432000,3500000,"夜世界圣水"],[518400,3600000,"夜世界圣水"],[518400,3700000,"夜世界圣水"],[518400,3800000,"夜世界圣水"],[518400,3900000,"夜世界圣水"],[518400,4000000,"夜世界圣水"],[604800,4100000,"夜世界圣水"],[604800,4200000,"夜世界圣水"],[604800,4300000,"夜世界圣水"],[604800,4400000,"夜世界圣水"],[604800,4500000,"夜世界圣水"]],"28000006":[[0,0,"黑油"],[7200,5000,"黑油"],[14400,5500,"黑油"],[28800,6000,"黑油"],[36000,6500,"黑油"],[43200,7000,"黑油"],[50400,7500,"黑油"],[57600,8000,"黑油"],[64800,8500,"黑油"],[72000,10000,"黑油"],[79200,10500,"黑油"],[86400,11000,"黑油"],[86400,11500,"黑油"],[86400,12000,"黑油"],[86400,12500,"黑油"],[86400,13000,"黑油"],[86400,13500,"黑油"],[86400,14000,"黑油"],[86400,14500,"黑油"],[86400,15000,"黑油"],[86400,17000,"黑油"],[86400,19000,"黑油"],[86400,21000,"黑油"],[86400,23000,"黑油"],[86400,25000,"黑油"],[129600,27000,"黑油"],[129600,29000,"黑油"],[129600,31000,"黑油"],[129600,33000,"黑油"],[129600,35000,"黑油"],[172800,36000,"黑油"],[172800,37000,"黑油"],[172800,38000,"黑油"],[172800,39000,"黑油"],[172800,40000,"黑油"],[172800,41000,"黑油"],[172800,42000,"黑油"],[172800,43000,"黑油"],[172800,44000,"黑油"],[172800,45000,"黑油"],[194400,50000,"黑油"],[194400,55000,"黑油"],[194400,60000,"黑油"],[194400,65000,"黑油"],[194400,70000,"黑油"],[259200,75000,"黑油"],[259200,80000,"黑油"],[259200,85000,"黑油"],[259200,90000,"黑油"],[259200,95000,"黑油"],[345600,100000,"黑油"],[345600,105000,"黑油"],[345600,110000,"黑油"],[345600,115000,"黑油"],[345600,120000,"黑油"],[345600,125000,"黑油"],[345600,130000,"黑油"],[345600,135000,"黑油"],[345600,140000,"黑油"],[345600,145000,"黑油"],[432000,150000,"黑油"],[432000,155000,"黑油"],[432000,160000,"黑油"],[432000,165000,"黑油"],[432000,170000,"黑油"],[518400,175000,"黑油"],[518400,180000,"黑油"],[518400,185000,"黑油"],[518400,190000,"黑油"],[518400,195000,"黑油"],[604800,200000,"黑油"],[604800,205000,"黑油"],[604800,210000,"黑油"],[604800,220000,"黑油"],[604800,230000,"黑油"],[604800,240000,"黑油"],[604800,250000,"黑油"],[604800,260000,"黑油"],[604800,270000,"黑油"],[604800,280000,"黑油"],[604800,290000,"黑油"],[604800,300000,"黑油"],[604800,310000,"黑油"],[604800,320000,"黑油"],[604800,330000,"黑油"],[604800,340000,"黑油"],[604800,350000,"黑油"],[604800,360000,"黑油"],[604800,370000,"黑油"],[604800,380000,"黑油"],[691200,400000,"黑油"],[691200,410000,"黑油"],[691200,420000,"黑油"],[691200,430000,"黑油"],[691200,450000,"黑油"],[691200,500000,"黑油"],[691200,505000,"黑油"],[691200,510000,"黑油"],[691200,515000,"黑油"],[691200,520000,"黑油"]],"28000007":[[0,0,"黑油"],[21600,50000,"黑油"],[43200,60000,"黑油"],[86400,70000,"黑油"],[86400,80000,"黑油"],[172800,90000,"黑油"],[172800,100000,"黑油"],[172800,110000,"黑油"],[259200,120000,"黑油"],[259200,130000,"黑油"],[345600,150000,"黑油"],[432000,175000,"黑油"],[432000,200000,"黑油"],[518400,225000,"黑油"],[518400,250000,"黑油"],[604800,275000,"黑油"],[604800,300000,"黑油"],[604800,325000,"黑油"],[604800,350000,"黑油"],[604800,375000,"黑油"],[691200,400000,"黑油"],[691200,415000,"黑油"],[691200,430000,"黑油"],[691200,445000,"黑油"],[691200,460000,"黑油"],[691200,500000,"黑油"],[691200,505000,"黑油"],[691200,510000,"黑油"],[691200,515000,"黑油"],[691200,520000,"黑油"]],"73000000":[[0,0,"黑油"],[86400,20000,"黑油"],[129600,30000,"黑油"],[172800,40000,"黑油"],[216000,50000,"黑油"],[259200,60000,"黑油"],[302400,70000,"黑油"],[345600,80000,"黑油"],[388800,90000,"黑油"],[432000,100000,"黑油"],[475200,110000,"黑油"],[518400,120000,"黑油"],[561600,130000,"黑油"],[604800,140000,"黑油"],[648000,150000,"黑油"]],"73000001":[[0,0,"黑油"],[86400,40000,"黑油"],[129600,50000,"黑油"],[172800,60000,"黑油"],[216000,70000,"黑油"],[259200,80000,"黑油"],[302400,90000,"黑油"],[345600,100000,"黑油"],[388800,110000,"黑油"],[432000,120000,"黑油"],[475200,130000,"黑油"],[518400,140000,"黑油"],[561600,150000,"黑油"],[604800,160000,"黑油"],[648000,170000,"黑油"]],"73000002":[[0,0,"黑油"],[129600,30000,"黑油"],[172800,45000,"黑油"],[259200,60000,"黑油"],[345600,75000,"黑油"],[388800,90000,"黑油"],[432000,105000,"黑油"],[475200,120000,"黑油"],[518400,135000,"黑油"],[561600,150000,"黑油"],[604800,165000,"黑油"],[648000,180000,"黑油"],[648000,195000,"黑油"],[648000,210000,"黑油"],[648000,225000,"黑油"]],"73000003":[[0,0,"黑油"],[129600,50000,"黑油"],[172800,65000,"黑油"],[259200,80000,"黑油"],[345600,95000,"黑油"],[388800,110000,"黑油"],[432000,125000,"黑油"],[475200,140000,"黑油"],[518400,155000,"黑油"],[561600,170000,"黑油"],[604800,200000,"黑油"],[648000,230000,"黑油"],[648000,260000,"黑油"],[648000,290000,"黑油"],[648000,320000,"黑油"]],"73000004":[[0,0,"黑油"],[129600,80000,"黑油"],[172800,95000,"黑油"],[259200,110000,"黑油"],[345600,125000,"黑油"],[388800,140000,"黑油"],[432000,155000,"黑油"],[475200,170000,"黑油"],[518400,180000,"黑油"],[561600,190000,"黑油"]],"73000007":[[0,0,"黑油"],[86400,60000,"黑油"],[129600,75000,"黑油"],[172800,90000,"黑油"],[216000,100000,"黑油"],[259200,110000,"黑油"],[302400,120000,"黑油"],[345600,130000,"黑油"],[388800,140000,"黑油"],[432000,150000,"黑油"],[518400,180000,"黑油"],[604800,200000,"黑油"],[648000,220000,"黑油"],[648000,240000,"黑油"],[648000,260000,"黑油"]],"73000008":[[0,0,"黑油"],[129600,90000,"黑油"],[172800,105000,"黑油"],[259200,120000,"黑油"],[345600,130000,"黑油"],[388800,140000,"黑油"],[432000,150000,"黑油"],[475200,160000,"黑油"],[518400,170000,"黑油"],[561600,180000,"黑油"],[604800,220000,"黑油"],[648000,250000,"黑油"],[691200,280000,"黑油"],[691200,310000,"黑油"],[691200,350000,"黑油"]],"73000009":[[0,0,"黑油"],[129600,70000,"黑油"],[172800,85000,"黑油"],[259200,100000,"黑油"],[345600,115000,"黑油"],[388800,130000,"黑油"],[432000,145000,"黑油"],[475200,160000,"黑油"],[518400,170000,"黑油"],[561600,180000,"黑油"],[604800,200000,"黑油"],[648000,230000,"黑油"],[648000,260000,"黑油"],[648000,290000,"黑油"],[648000,320000,"黑油"]],"73000010":[[0,0,"黑油"],[259200,150000,"黑油"],[345600,160000,"黑油"],[432000,170000,"黑油"],[475200,180000,"黑油"],[518400,190000,"黑油"],[561600,200000,"黑油"],[604800,210000,"黑油"],[648000,220000,"黑油"],[648000,230000,"黑油"]],"73000011":[[0,0,"黑油"],[259200,150000,"黑油"],[345600,160000,"黑油"],[432000,170000,"黑油"],[518400,180000,"黑油"],[604800,190000,"黑油"],[604800,200000,"黑油"],[604800,210000,"黑油"],[648000,220000,"黑油"],[648000,230000,"黑油"],[648000,260000,"黑油"],[691200,290000,"黑油"],[691200,320000,"黑油"],[691200,350000,"黑油"],[691200,380000,"黑油"]],"73000016":[[0,0,"黑油"],[648000,200000,"黑油"],[648000,220000,"黑油"],[648000,240000,"黑油"],[648000,260000,"黑油"],[648000,280000,"黑油"],[648000,300000,"黑油"],[648000,320000,"黑油"],[648000,340000,"黑油"],[648000,360000,"黑油"]],"73000017":[[0,0,"黑油"],[691200,260000,"黑油"],[691200,280000,"黑油"],[691200,300000,"黑油"],[691200,320000,"黑油"],[691200,340000,"黑油"],[691200,360000,"黑油"],[691200,380000,"黑油"],[691200,400000,"黑油"],[691200,420000,"黑油"]],"106000000":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000001":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000002":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000003":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000004":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000005":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000006":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000007":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000008":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000009":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000010":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000011":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000012":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000013":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000014":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000015":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000016":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000017":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000019":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000020":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000022":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000024":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000032":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000034":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000035":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000039":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000040":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000041":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000042":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000043":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000044":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000047":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000048":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000049":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000050":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000051":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000052":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000053":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000056":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000057":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000059":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000060":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"106000061":[[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""],[0,0,""]],"124000000":[[0,0,"Gems"],[0,500,"Gems"],[0,500,"Gems"],[0,750,"Gems"],[0,750,"Gems"],[0,1000,"Gems"],[0,1000,"Gems"],[0,1000,"Gems"]],"124000001":[[0,0,"Gems"],[0,0,"Gems"],[0,500,"Gems"],[0,500,"Gems"],[0,500,"Gems"],[0,750,"Gems"],[0,750,"Gems"],[0,750,"Gems"],[0,750,"Gems"],[0,1000,"Gems"],[0,1000,"Gems"],[0,1000,"Gems"]],"124000002":[[0,0,"Gems"],[0,100,"Gems"],[0,250,"Gems"],[0,500,"Gems"],[0,1000,"Gems"],[0,1000,"Gems"],[0,1500,"Gems"]],"161000000":[[0,0,"圣水"],[604800,18000000,"圣水"],[777600,22000000,"圣水"],[950400,26000000,"圣水"],[1123200,28000000,"圣水"]],"161000001":[[0,0,"圣水"],[432000,13000000,"圣水"],[604800,16000000,"圣水"],[777600,19000000,"圣水"],[950400,21500000,"圣水"],[1036800,24000000,"圣水"],[1080000,25000000,"圣水"],[1123200,26000000,"圣水"],[1166400,27000000,"圣水"],[1209600,28000000,"圣水"]],"161000008":[[0,0,"圣水"],[604800,18000000,"圣水"],[777600,22000000,"圣水"],[950400,26000000,"圣水"],[1123200,28000000,"圣水"]]};
const nm=id=>GD[id]?GD[id][0]:('ID '+id);
const gmax=id=>GD[id]?GD[id][2]:0;
const gcat=id=>GD[id]?GD[id][3]:'其他';

const icon=(id,lvl,sz)=>{const p=String(id);const lv=(lvl&&(p.startsWith('100')||p.startsWith('120')))?('_'+lvl):'';
 return `<img loading="lazy" alt="" width="${sz||34}" height="${sz||34}" style="vertical-align:middle;object-fit:contain;margin-right:4px" src="icons/${id}${lv}.webp" onerror="if(!this.dataset.f){this.dataset.f=1;this.src='icons/${id}.webp'}else{this.style.display='none'}">`};

const ROLE_CN={alliance_leader:'联盟盟主',clan_leader:'首领',co_leader:'副首领',elder:'长老',member:'成员'};
const $=id=>document.getElementById(id);
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
let me=null,curView='home';
async function api(path,opts={}){opts.headers={'Content-Type':'application/json',...(opts.headers||{})};
 const r=await fetch(path,opts);const d=await r.json().catch(()=>({}));
 if(!r.ok)throw new Error(d.error||('请求失败 '+r.status));return d}
function toast(msg,err){const t=$('toast');t.textContent=msg;t.className='show'+(err?' err':'');
 clearTimeout(t._h);t._h=setTimeout(()=>t.className='',2600)}
function loading(){return '<div class="skel"></div><div class="skel"></div><p class="muted" style="text-align:center"><span class="spin"></span>加载中…</p>'}
let _modalPushed=false,_suppressPop=false;
function openModal(html){const m=$('modal');m.innerHTML=html;if(!m.open){m.showModal();try{history.pushState({cocModal:1},'')}catch(e){}_modalPushed=true}}
function closeModal(){const m=$('modal');m.style.maxWidth='';if(m.open)m.close();if(_modalPushed){_modalPushed=false;_suppressPop=true;try{history.back()}catch(e){_suppressPop=false}}}
function zoomTutorial(src,title){openModal('<h3 style="margin:0 0 10px">'+esc(title)+'</h3><img src="'+src+'" style="width:100%;border-radius:12px;display:block"><div class="row" style="margin-top:12px"><button class="gold" onclick="closeModal()">关闭</button></div>');$('modal').style.maxWidth='min(96vw,1000px)'}
function myMs(){return me.memberships||[]}
function roleInClan(cid){if(me.role=='alliance_leader')return 'alliance_leader';
 const m=myMs().find(x=>x.clan_id==cid);return m?m.role:null}
function isMgrAny(){return me.role=='alliance_leader'||myMs().some(m=>['clan_leader','co_leader'].includes(m.role))}
function msBadges(u){const ms=u.memberships||[];
 if(u.role=='alliance_leader')return '<span class="badge leader">联盟盟主</span>';
 if(!ms.length)return '<span class="badge">未分配部落</span>';
 return ms.map(m=>`<span class="badge ${m.role=='clan_leader'?'leader':''}">${esc(m.clan_name)} · ${m.role_cn}${m.is_primary?' ★':''}</span>`).join(' ')}
function userRoleIn(u,cid){const m=(u.memberships||[]).find(x=>x.clan_id==cid);
 return m?m.role:(u.role=='alliance_leader'?'alliance_leader':'member')}
function navItems(){const items=[['home','🏠','首页'],['village','🏰','我的村庄'],['clan','🛡️','我的部落'],['league','⚔️','联赛'],['strategy','🗡️','流派'],['bases','🧱','阵型']];
 if(isMgrAny())items.push(['members','👥','成员']);
 if(me.role=='alliance_leader')items.push(['alliance','👑','联盟']);
 return items}
let _regOpen=false;
async function applyRegSetting(){try{_regOpen=!!(await api('api/site-settings')).registration_open}catch(e){_regOpen=false}
 const rc=$('registerCard'),note=$('regClosedNote'),av=$('authView');
 if(rc)rc.style.display=_regOpen?'':'none';
 if(note)note.style.display=_regOpen?'none':'';
 if(av){av.style.gridTemplateColumns=_regOpen?'':'minmax(0,520px)';av.style.justifyContent=_regOpen?'':'center'}
 if(_regOpen)loadRegClans()}
async function loadRegClans(){const sel=$('rgClan');if(!sel||sel.dataset.loaded)return;
 try{const d=await api('api/clans');
  sel.innerHTML='<option value="">— 请选择你所在的部落 —</option>'+d.clans.map(cl=>
   `<option value="${cl.id}">${esc(cl.name)}${cl.tag?' '+esc(cl.tag):''}${cl.war_league?' · '+esc(cl.war_league):''} · ${cl.member_count||0}/${cl.member_max||50}人</option>`).join('');
  sel.dataset.loaded='1'}catch(e){$('rgMsg').textContent='部落列表加载失败，刷新页面重试'}}
async function readRegFile(inp){const f=inp.files[0];if(f){$('rgJson').value=await f.text();checkRegJson();toast('文件已读取')}}
function checkRegJson(){const tip=$('rgJsonTip');if(!tip)return null;
 const raw=$('rgJson').value.trim();if(!raw){tip.textContent='';return null}
 try{const d=JSON.parse(raw);
  if(!d.buildings){tip.textContent='⚠️ 缺少 buildings 字段，不是完整的村庄导出';return null}
  if(!d.tag){tip.textContent='⚠️ 缺少玩家标签 tag，请重新导出';return null}
  const th=(d.buildings||[]).find(b=>b.data==1000001);
  tip.textContent='✅ 已识别：'+d.tag+(th?' · '+th.lvl+'本':'');return d}
 catch(e){tip.textContent='⚠️ JSON 格式不对，检查是否粘贴完整';return null}}
async function boot(){try{me=(await api('api/me')).user}catch(e){me=null}
 await applyRegSetting();
 $('authView').style.display=me?'none':'';$('mainView').style.display=me?'block':'none';renderSidebar();
 $('bottomNav').style.display=me?'':'none';
 $('topMe').innerHTML=me?`<button class="ghost" onclick="changePw()">改密码</button><button class="ghost" onclick="logout()">退出</button>`:'';
 if(me){_hist=[];_route=null;try{history.replaceState({cocRoute:1},'','#home')}catch(e){}renderNav();if(_afterRegister){_afterRegister=false;show('village')}else show('home')}}
const NAV_LABEL={home:'首页',village:'我的村庄',clan:'我的部落',league:'联赛报名',strategy:'流派推荐',bases:'阵型库',members:'成员管理',alliance:'联盟管理'};
function renderSidebar(){const sb=$('sidebar');if(!sb)return;
 const logo='<div class="logo">⚔️ 部落冲突<br>联盟管理<small>今朝Ace · 联盟后台</small></div>';
 if(!me){sb.innerHTML=logo+'<nav class="snav"><button class="on"><span class="ic">👋</span>登录</button></nav>'
  +'<div class="side-user"><p class="muted" style="padding:0 6px">登录后可管理村庄、联赛报名与部落成员。</p></div>';return}
 sb.innerHTML=logo+'<nav class="snav">'+navItems().map(([k,ic,t])=>
  `<button class="${curView==k?'on':''}" onclick="show('${k}')"><span class="ic">${ic}</span>${NAV_LABEL[k]||t}</button>`).join('')
  +'</nav><div class="side-user"><div class="who"><div class="avatar">'
  +esc((me.display_name||me.username||'?').slice(0,1))+'</div><div><b>'+esc(me.display_name||me.username)
  +'</b><div style="margin-top:3px">'+msBadges(me)+'</div></div></div>'
  +'<div class="row"><button class="ghost" onclick="changePw()">改密码</button>'
  +'<button class="ghost" onclick="logout()">退出</button></div></div>'}
function renderNav(){const items=navItems();renderSidebar();
 $('nav').innerHTML=items.map(([k,ic,t])=>`<button class="${curView==k?'on':''}" onclick="show('${k}')">${ic} ${t}</button>`).join('');
 $('bottomNav').innerHTML=items.map(([k,ic,t])=>`<button class="${curView==k?'on':''}" onclick="show('${k}')"><span class="ic">${ic}</span>${t}</button>`).join('')}
let _sugT=null;
async function suggestUser(q){q=(q||'').trim();const box=$('liSug');if(!box)return;
 clearTimeout(_sugT);
 if(q.length<1){box.style.display='none';return}
 _sugT=setTimeout(async()=>{try{
  const d=await api('api/auth/suggest?q='+encodeURIComponent(q));
  if(!d.users.length){box.style.display='none';return}
  box.innerHTML=d.users.map(u=>`<div style="padding:11px 14px;cursor:pointer;border-bottom:1px solid var(--line)" onclick="pickUser('${esc(u.username).replace(/'/g,"\\'")}')">
   <b>${esc(u.display_name||u.username)}</b> <span class="muted">@${esc(u.username)}${u.clan?' · '+esc(u.clan):''}</span></div>`).join('');
  box.style.display='block'}catch(e){box.style.display='none'}},180)}
function pickUser(name){$('liUser').value=name;$('liSug').style.display='none';$('liPw').focus()}
document.addEventListener('click',e=>{const b=$('liSug');if(b&&e.target.id!='liUser')b.style.display='none'});
async function login(e){e.preventDefault();const b=$('liBtn');b.disabled=true;b.innerHTML='<span class="spin"></span>登录中…';
 try{me=(await api('api/auth/login',{method:'POST',
 body:JSON.stringify({username:$('liUser').value.trim(),password:$('liPw').value})})).user;
 toast('欢迎回来，'+(me.display_name||me.username));boot()}
 catch(err){$('liMsg').textContent=err.message;b.disabled=false;b.textContent='登录'}}
let _afterRegister=false;
async function register(e){e.preventDefault();const msg=$('rgMsg');msg.textContent='';
 if(!$('rgUser').value.trim()){msg.textContent='请填写用户名';return}
 if(!$('rgClan').value){msg.textContent='请选择你所在的部落';$('rgClan').focus();return}
 if($('rgPw').value.length<6){msg.textContent='密码至少6位';return}
 if($('rgPw').value!==$('rgPw2').value){msg.textContent='两次输入的密码不一致';return}
 if(!$('rgJson').value.trim()){msg.textContent='必须粘贴村庄 JSON（游戏设置 → 更多设置 → 数据导出 → 复制）';return}
 const village=checkRegJson();
 if(!village){msg.textContent='村庄 JSON 不合法，请按教程重新导出后完整粘贴';return}
 const b=$('rgBtn');b.disabled=true;b.innerHTML='<span class="spin"></span>注册中…';
 try{me=(await api('api/auth/register',{method:'POST',
 body:JSON.stringify({username:$('rgUser').value.trim(),password:$('rgPw').value,
 display_name:$('rgName').value.trim(),clan_id:Number($('rgClan').value),village})})).user;
 _afterRegister=true;toast('注册成功，欢迎加入联盟！');boot()}
 catch(err){msg.textContent=err.message;b.disabled=false;b.textContent='注册并进入'}}
async function changePw(){const o=prompt('输入原密码');if(o===null)return;const n=prompt('输入新密码（至少6位）');if(n===null)return;const n2=prompt('再输入一次新密码');if(n!==n2){toast('两次新密码不一致');return}try{await api('api/auth/change-password',{method:'POST',body:JSON.stringify({old_password:o,new_password:n})});toast('密码修改成功')}catch(e){toast(e.message||'修改失败')}}
async function logout(){await api('api/auth/logout',{method:'POST',body:'{}'});me=null;toast('已退出登录');boot()}
/* ===== 页面历史栈 / 返回按钮 ===== */
let _hist=[],_route=null;
function routeLabel(r){if(!r)return'上一页';
 if(r.v=='villageUser')return r.own?'我的村庄':'成员村庄';
 if(r.v=='strategyDetail')return'流派详情';
 return NAV_LABEL[r.v]||'上一页'}
function renderBack(){const b=$('backBar');if(!b)return;
 if(!me||!_hist.length){b.innerHTML='';return}
 const prev=_hist[_hist.length-1];
 b.innerHTML='<div style="margin:2px 0 10px"><button onclick="goBack()" '
  +'style="min-height:44px;padding:10px 18px;font-size:16px;font-weight:700;border-radius:12px;'
  +'border:1px solid var(--gold);color:var(--gold);background:rgba(245,197,66,.1)">← 返回'+esc(routeLabel(prev))+'</button></div>'}
function applyRoute(r,scroll){
 curView=r.nav||(r.v=='villageUser'?'clan':r.v=='strategyDetail'?'strategy':r.v);
 renderNav();renderBack();window.scrollTo(0,0);
 const done=()=>{if(scroll>0)[60,350,900].forEach(t=>setTimeout(()=>window.scrollTo(0,scroll),t))};
 let pr;
 if(r.v=='villageUser')pr=vVillage(r.uid,r.own,r.snap);
 else if(r.v=='strategyDetail'){_stratTH=r.th;
   pr=_strat?Promise.resolve(renderStrategyDetail(r.idx,true))
     :vStrategy().then(()=>{if(_route===r)renderStrategyDetail(r.idx,true)})}
 else pr=({home:vHome,village:()=>vVillage(me.id,true),clan:vClan,league:vLeague,
   strategy:vStrategy,bases:vBases,members:vMembers,alliance:vAlliance}[r.v]||vHome)();
 Promise.resolve(pr).catch(()=>{}).then(done)}
function navTo(r){
 if(_route){_route.scroll=window.scrollY;_hist.push(_route);if(_hist.length>50)_hist.shift()}
 _route=r;
 try{history.pushState({cocRoute:1},'','#'+r.v)}catch(e){}
 applyRoute(r,0)}
function goBack(){if(_hist.length){try{history.back()}catch(e){popRoute()}}
 else if(_route&&_route.v!='home')navTo({v:'home'})}
function popRoute(){
 if(!_hist.length){if(_route&&_route.v!='home'){_route={v:'home'};applyRoute(_route,0)}return}
 _route=_hist.pop();applyRoute(_route,_route.scroll||0)}
window.addEventListener('popstate',()=>{
 if(_suppressPop){_suppressPop=false;return}
 const m=$('modal');
 if(m&&m.open){m.style.maxWidth='';m.close();_modalPushed=false;return}
 if(me)popRoute()});
function show(v){
 if(_route&&_route.v==v){applyRoute(_route,0);return}
 navTo({v})}
function openVillage(uid,own){navTo({v:'villageUser',uid:uid,own:!!own,nav:curView})}
function signupMonthLabel(){const d=new Date();let y=d.getFullYear(),m=d.getMonth()+1;if(d.getDate()>7){m++;if(m>12){m=1;y++}}return y+'年'+m+'月'}
function signupClanId(){const s=$('signupClan');return s?+s.value:(window._signupClan||me.clan_id||null)}
async function oneClickSignup(btn){btn.disabled=true;btn.textContent='报名中…';
 try{const r=await api('api/league/signup',{method:'POST',
   body:JSON.stringify({clan_id:signupClanId()})});
  toast(r.already?`你已经报名${r.clan} ${r.year}年${r.month}月联赛了（共${r.count}人）`
   :`报名成功！${r.clan} ${r.year}年${r.month}月联赛共${r.count}人`);
  btn.textContent='✅ 已报名'+r.year+'年'+r.month+'月联赛';vHome()}
 catch(e){btn.disabled=false;btn.textContent='⚔️ 一键报名'+signupMonthLabel()+'联赛';toast(e.message||'报名失败')}}
async function cancelSignup(btn){if(!confirm('确定取消你在所选部落的联赛报名？'))return;btn.disabled=true;
 try{const r=await api('api/league/signup',{method:'POST',
   body:JSON.stringify({cancel:true,clan_id:signupClanId()})});
  toast('已取消'+(r.clan||'')+'报名');vHome()}catch(e){btn.disabled=false;toast(e.message||'取消失败')}}

let _strat=null,_stratTH=null,_stratScene='全部',_stratUnits=null;
async function vStrategy(){
 $('view').innerHTML=loading();
 try{
  if(!_strat)_strat=await api('api/strategies');
  if(_stratUnits===null){
   _stratUnits={};
   try{const vd=await api('api/village/user/'+me.id);
    const d=vd&&vd.data;
    if(d){const name2id={};
     for(const id in GD){if(GD[id][4]=='home'&&!(GD[id][0] in name2id))name2id[GD[id][0]]=id}
     for(const k of ['units','siege_machines','spells','heroes','pets'])
      for(const it of (d[k]||[])){const nm2=GD[it.data]?GD[it.data][0]:null;
       if(nm2)_stratUnits[nm2]={lvl:it.lvl,max:gmax(it.data),id:it.data}}
    }}catch(e){}
  }
  if(!_stratTH)_stratTH=me.th||19;
  renderStrategy();
 }catch(e){$('view').innerHTML='<div class="card"><div class="empty">流派资料加载失败：'+esc(e.message)+'</div></div>'}
}
function setStratTH(th){_stratTH=th;renderStrategy()}
function setStratScene(sc){_stratScene=sc;renderStrategy()}
function stratDiffColor(d){return {'简单':'#7ee787','中等':'#ffa657','困难':'#ff7b72'}[d]||'#f5c542'}
function stratMineById(){const m={};if(_stratUnits)for(const n in _stratUnits)m[_stratUnits[n].id]=_stratUnits[n];return m}
function stratUnitTile(c,sz){
 const mine=stratMineById()[c.id];
 const full=mine&&mine.max&&mine.lvl>=mine.max;
 const lv=mine?('Lv.'+mine.lvl+(full?' ✅':'')):'未记录';
 return '<div style="position:relative;width:'+(sz+26)+'px;text-align:center;background:var(--card2);border:1px solid '+(full?'#7ee787':'var(--line)')+';border-radius:12px;padding:8px 2px 6px">'
  +(c.id?icon(c.id,mine?mine.lvl:0,sz):'<div style="font-size:'+(sz-8)+'px;line-height:'+sz+'px">❓</div>')
  +'<span style="position:absolute;top:2px;right:4px;background:var(--gold);color:#1a1206;font-weight:800;font-size:12px;border-radius:8px;padding:0 6px">×'+c.count+'</span>'
  +'<div style="font-size:12px;margin-top:2px">'+esc(c.name)+'</div>'
  +'<div style="font-size:11px;color:'+(full?'#7ee787':'var(--mut)')+'">'+lv+'</div></div>'}
function renderStrategy(){
 const ths=_strat.town_halls.map(t=>t.th);
 if(!ths.includes(_stratTH))_stratTH=19;
 const cur=_strat.town_halls.find(t=>t.th==_stratTH);
 const scenes=['全部','部落战','联赛','刷资源'];
 const list=cur.strategies.map((x,i)=>({x,i})).filter(o=>_stratScene=='全部'||o.x.scenes.includes(_stratScene));
 let h='<div class="card"><h2>🗡️ 流派推荐</h2>'
  +'<p class="muted">按大本营等级整理的主流进攻流派，默认显示你的大本营（'+(me.th?me.th+'本':'未导入数据，默认19本')+'）。点卡片看详情攻略与一键配兵；兵种等级来自你导入的村庄数据，满级指全游戏最高等级。</p>'
  +'<div class="row" style="flex-wrap:wrap;gap:6px;margin:10px 0">'
  +ths.map(t=>'<button class="chip" style="'+(t==_stratTH?'background:var(--gold);color:#1a1206;font-weight:700':'')+'" onclick="setStratTH('+t+')">'+t+'本</button>').join('')
  +'</div><div class="row" style="flex-wrap:wrap;gap:6px">'
  +scenes.map(sc=>'<button class="chip" style="'+(sc==_stratScene?'background:var(--gold);color:#1a1206;font-weight:700':'')+'" onclick="setStratScene(\''+sc+'\')">'+sc+'</button>').join('')
  +'</div></div>';
 h+='<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(min(330px,100%),1fr));gap:14px">'
  +list.map(o=>{const x=o.x;
   const head=(x.core_ids||[]).filter(Boolean).slice(0,4).map(id=>icon(id,0,64)).join('');
   const compIcons=(x.comp||[]).slice(0,8).map(c=>'<span style="position:relative;display:inline-block">'+(c.id?icon(c.id,0,40):'')
     +'<span style="position:absolute;bottom:-2px;right:0;background:rgba(0,0,0,.75);color:#ffdf8a;font-size:11px;font-weight:700;border-radius:6px;padding:0 4px">×'+c.count+'</span></span>').join('');
   return '<div class="card" style="margin:0;cursor:pointer;overflow:hidden" onclick="renderStrategyDetail('+o.i+')" onmouseover="this.style.borderColor=\'var(--gold)\'" onmouseout="this.style.borderColor=\'\'">'
    +'<div style="background:radial-gradient(420px 140px at 50% -40px,#5a3d12 0%,var(--card2) 70%);border-radius:12px;padding:14px 10px 8px;text-align:center">'+head+'</div>'
    +'<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-top:10px">'
    +'<b style="font-size:18px">'+esc(x.name)+'</b>'
    +'<span class="badge" style="color:'+stratDiffColor(x.difficulty)+';border-color:'+stratDiffColor(x.difficulty)+'">'+esc(x.difficulty)+'</span></div>'
    +'<div class="row" style="flex-wrap:wrap;gap:5px;margin:8px 0">'+x.scenes.map(sc=>'<span class="badge">'+esc(sc)+'</span>').join('')
    +(x.siege?'<span class="badge">'+icon(x.siege.id,0,16)+esc(x.siege.name)+'</span>':'')+'</div>'
    +'<div style="display:flex;flex-wrap:wrap;gap:4px;align-items:center">'+compIcons+'</div>'
    +'<p class="muted" style="margin:8px 0 2px">'+esc(x.idea)+'</p>'
    +'<div style="text-align:right;color:var(--gold);font-weight:700">查看攻略与配兵 →</div>'
    +'</div>'}).join('')
  +'</div>';
 if(!list.length)h+='<div class="card"><div class="empty">这个场景下暂无流派，换个筛选试试</div></div>';
 h+='<div class="card"><p class="muted">资料更新于 '+esc(_strat.updated)+'。'+esc(_strat.note||'')+'</p>'
  +'<p class="muted">本页来源：'+(cur.sources||[]).map(esc).join('；')+'</p></div>';
 $('view').innerHTML=h;
 window.scrollTo(0,0);
}
function renderStrategyDetail(idx,fromRoute){
 if(!fromRoute){navTo({v:'strategyDetail',idx:idx,th:_stratTH,nav:'strategy'});return}
 const cur=_strat.town_halls.find(t=>t.th==_stratTH);
 const x=cur.strategies[idx];if(!x)return renderStrategy();
 const head=(x.core_ids||[]).filter(Boolean).slice(0,4).map(id=>icon(id,0,84)).join('');
 const grid=(arr,sz)=>'<div style="display:flex;flex-wrap:wrap;gap:10px">'+arr.map(c=>stratUnitTile(c,sz)).join('')+'</div>';
 let h='<button class="chip" onclick="goBack()">← 返回流派列表</button>';
 h+='<div class="card" style="margin-top:12px">'
  +'<div style="background:radial-gradient(640px 200px at 50% -60px,#5a3d12 0%,var(--card2) 72%);border-radius:14px;padding:20px 12px 12px;text-align:center">'+head
  +'<div style="font-size:24px;font-weight:800;margin-top:6px">'+_stratTH+'本 · '+esc(x.name)+'</div>'
  +'<div class="row" style="justify-content:center;flex-wrap:wrap;gap:6px;margin-top:8px">'
  +'<span class="badge" style="color:'+stratDiffColor(x.difficulty)+';border-color:'+stratDiffColor(x.difficulty)+'">难度：'+esc(x.difficulty)+'</span>'
  +x.scenes.map(sc=>'<span class="badge">'+esc(sc)+'</span>').join('')
  +(x.housing_total?'<span class="badge">人口 '+x.housing_total+'/'+x.housing_cap+'</span>':'')
  +(x.spell_total?'<span class="badge">法术 '+x.spell_total+'/'+x.spell_cap+'格</span>':'')
  +'</div></div>'
  +'<p style="margin:14px 0 0;font-size:16px">'+esc(x.idea)+'</p>'
  +'<div class="row" style="flex-wrap:wrap;gap:10px;margin-top:16px">'
  +(x.army_link?'<a href="'+esc(x.army_link)+'" target="_blank" rel="noopener" style="flex:1;min-width:200px;text-align:center;background:var(--gold);color:#1a1206;font-weight:800;font-size:17px;border-radius:12px;padding:14px;text-decoration:none">⚔️ 一键配兵（打开游戏）</a>':'')
  +(x.guide_url?'<a href="'+esc(x.guide_url)+'" target="_blank" rel="noopener" style="flex:1;min-width:160px;text-align:center;border:1px solid var(--gold);color:var(--gold);font-weight:700;border-radius:12px;padding:14px;text-decoration:none">📖 攻略原文</a>':'')
  +'</div>'
  +(x.comp_note?'<p class="muted" style="margin-top:10px">ℹ️ '+esc(x.comp_note)+'</p>':'')
  +'</div>';
 h+='<div class="card"><h3>🪖 配兵</h3>'+grid(x.comp||[],62)
  +'<p class="muted" style="margin-top:10px">'+esc(x.troops)+'</p>'
  +(x.siege?'<h3 style="margin-top:16px">🏰 攻城机器</h3>'+grid([{name:x.siege.name,count:1,id:x.siege.id}],62):'')
  +(x.cc?'<p style="margin-top:12px"><b>援军建议：</b>'+esc(x.cc)+'</p>':'')
  +'</div>';
 h+='<div class="card"><h3>🔮 法术</h3>'+grid(x.spells_list||[],54)
  +'<p class="muted" style="margin-top:10px">'+esc(x.spells)+'</p>'
  +'<h3 style="margin-top:16px">🦸 英雄 / 战宠 / 装备</h3><p>'+esc(x.heroes)+'</p></div>';
 if(x.steps&&x.steps.length)
  h+='<div class="card"><h3>📋 分步打法</h3><ol style="line-height:1.9;padding-left:22px;margin:6px 0">'
   +x.steps.map(s=>'<li>'+esc(s)+'</li>').join('')+'</ol></div>';
 if((x.tips&&x.tips.length)||x.counters)
  h+='<div class="card"><h3>⚠️ 注意事项</h3>'
   +(x.tips?'<ul style="line-height:1.9;padding-left:22px;margin:6px 0">'+x.tips.map(s=>'<li>'+esc(s)+'</li>').join('')+'</ul>':'')
   +(x.counters?'<p><b>克制关系：</b>'+esc(x.counters)+'</p>':'')+'</div>';
 h+='<div class="card"><p class="muted">资料更新于 '+esc(_strat.updated)+'，配比为示例配置，实战前按自己兵种/法术等级与阵型微调。一键配兵链接为游戏官方 CopyArmy 链接，点开后在游戏内确认训练。</p>'
  +'<button class="chip" onclick="goBack()">← 返回流派列表</button></div>';
 $('view').innerHTML=h;
 window.scrollTo(0,0);
}

let _baseTH=null,_baseStyle='全部',_baseServer='国服',_baseSort='最新',_bases=[];
const BASE_STYLES=['全部','战争','部落战','防三','家乡','娱乐装饰'];
async function vBases(){
 if(_baseTH===null)_baseTH=(me.th&&me.th>=7&&me.th<=19)?me.th:'全部';
 $('view').innerHTML=loading();
 try{await loadBases()}catch(e){$('view').innerHTML='<div class="card"><div class="empty">阵型库加载失败：'+esc(e.message)+'</div></div>'}
}
async function loadBases(){
 const q=new URLSearchParams({th:_baseTH,style:_baseStyle,server:_baseServer,sort:_baseSort});
 _bases=(await api('api/bases?'+q)).bases;renderBases();
}
function setBaseTH(v){_baseTH=v;loadBases()}
function setBaseStyle(v){_baseStyle=v;loadBases()}
function setBaseServer(v){_baseServer=v;loadBases()}
function setBaseSort(v){_baseSort=v;loadBases()}
function showAllBases(){_baseTH='全部';_baseStyle='全部';_baseServer='全部';loadBases()}
function baseChip(on,label,fn){return '<button class="chip" style="'+(on?'background:var(--gold);color:#1a1206;font-weight:700':'')+'" onclick="'+fn+'">'+label+'</button>'}
function renderBases(){
 let h='<style>.bgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(262px,1fr));gap:14px}'
  +'@media(max-width:680px){.bgrid{grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}.bcard .btitle{font-size:14px!important}.bcard .bbtns button,.bcard .bbtns a{font-size:13px!important;padding:9px 4px!important}}'
  +'@media(max-width:400px){.bgrid{grid-template-columns:minmax(0,1fr)}}</style>';
 h+='<div class="card"><div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap">'
  +'<h2 style="margin:0">🧱 阵型库</h2><button class="gold" onclick="openBaseForm()">＋ 提交阵型</button></div>'
  +'<p class="muted">阵型由联盟成员共建分享：把你在游戏里复制的官方分享链接贴进来，大家一键复制/打开。'
  +'找阵型灵感可参考 <a href="https://coc.daozishule.cn/" target="_blank" rel="noopener">coc.daozishule.cn</a>，找到好阵记得回来分享给盟友。</p>'
  +'<div class="row" style="flex-wrap:wrap;gap:6px;margin:10px 0 6px"><span class="muted" style="min-width:38px">大本营</span>'
  +baseChip(_baseTH=='全部','全部本',"setBaseTH('全部')")
  +Array.from({length:13},(_,i)=>i+7).map(t=>baseChip(_baseTH==t,t+'本','setBaseTH('+t+')')).join('')+'</div>'
  +'<div class="row" style="flex-wrap:wrap;gap:6px;margin:6px 0"><span class="muted" style="min-width:38px">风格</span>'
  +BASE_STYLES.map(s2=>baseChip(_baseStyle==s2,s2,"setBaseStyle('"+s2+"')")).join('')+'</div>'
  +'<div class="row" style="flex-wrap:wrap;gap:6px;margin:6px 0 2px"><span class="muted" style="min-width:38px">服务器</span>'
  +['全部','国服','国际服'].map(s2=>baseChip(_baseServer==s2,s2,"setBaseServer('"+s2+"')")).join('')
  +'<span class="muted" style="margin-left:10px">排序</span>'
  +['最新','热度'].map(s2=>baseChip(_baseSort==s2,s2,"setBaseSort('"+s2+"')")).join('')+'</div></div>';
 if(!_bases.length){
  h+='<div class="card"><div class="empty"><span class="ic">🧱</span>当前筛选下还没有阵型<br>'
   +'<span class="muted">默认只看你的大本营 + 国服。点「全部」看看其他本的，或者把你的好阵分享出来，做第一个提交的人。</span><br><br>'
   +'<button class="chip" onclick="showAllBases()">查看全部阵型</button> '
   +'<button class="gold" onclick="openBaseForm()">＋ 提交阵型</button></div></div>';
 }else{
  h+='<div class="bgrid">'+_bases.map(b=>{
   const img=b.image?'<img loading="lazy" src="'+esc(b.image)+'" alt="'+esc(b.title)+'" title="点击放大看阵型图" style="width:100%;height:100%;object-fit:cover;display:block;cursor:zoom-in" onclick="zoomBaseImg('+b.id+')" onerror="this.parentNode.innerHTML=basePlaceholder('+b.th+')">'
    :basePlaceholder(b.th);
   return '<div class="card bcard" style="margin:0;padding:0;overflow:hidden;display:flex;flex-direction:column">'
    +'<div style="aspect-ratio:4/3;background:radial-gradient(420px 200px at 50% -40px,#5a3d12 0%,var(--card2) 72%);display:flex;align-items:center;justify-content:center;overflow:hidden">'+img+'</div>'
    +'<div style="padding:12px 14px 14px;display:flex;flex-direction:column;gap:8px;flex:1">'
    +'<b class="btitle" style="font-size:16px;line-height:1.35">'+esc(b.title)+'</b>'
    +'<div class="row" style="flex-wrap:wrap;gap:5px"><span class="badge">'+icon(1000001,b.th,16)+b.th+'本</span>'
    +'<span class="badge">'+esc(b.server)+'</span>'
    +b.tags.map(t=>'<span class="badge">'+esc(t)+'</span>').join('')
    +(b.is_example?'<span class="badge" style="color:var(--orange);border-color:var(--orange)">示例，待成员提交</span>':'')+'</div>'
    +'<div class="muted" style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap">'
    +'<span>🔥 热度 '+b.heat+' · 📋 复制 '+b.copies+'</span>'
    +'<button class="chip" style="min-height:30px;padding:2px 10px" onclick="likeBase('+b.id+')">'+(b.liked?'❤️':'🤍')+' '+b.likes+'</button></div>'
    +'<div class="muted">'+esc(b.submitter_name||'盟友')+' 分享 · '+new Date(b.created*1000).toLocaleDateString('zh-CN')+'</div>'
    +(b.source_url?'<div class="muted">来源：<a href="'+esc(b.source_url)+'" target="_blank" rel="noopener">'+esc(b.source_name||'原文')+'</a></div>':'')
    +'<div class="bbtns" style="display:flex;gap:8px;margin-top:auto">'
    +'<button class="gold" style="flex:1" onclick="copyBase('+b.id+')">📋 复制阵型码</button>'
    +(b.link?'<a href="'+esc(b.link)+'" target="_blank" rel="noopener" onclick="countBaseOpen('+b.id+')" style="flex:1;text-align:center;border:1px solid var(--gold);color:var(--gold);font-weight:700;border-radius:10px;padding:10px 6px;text-decoration:none">在 Clash 打开</a>'
      :'<button disabled style="flex:1">在 Clash 打开</button>')
    +'</div>'
    +(b.can_delete?'<button class="danger ghost" style="align-self:flex-end;min-height:32px;padding:4px 10px;font-size:13px" onclick="delBase('+b.id+')">🗑 删除</button>':'')
    +'</div></div>'}).join('')+'</div>';
 }
 $('view').innerHTML=h;
}
function zoomBaseImg(id){
 const b=_bases.find(x=>x.id==id);if(!b||!b.image)return;
 openModal('<h3 style="margin-top:0">'+esc(b.title)+'</h3>'
  +'<img src="'+esc(b.image)+'" alt="" style="width:100%;border-radius:12px;display:block">'
  +'<p class="muted">'+b.th+'本 · '+esc(b.server)+(b.source_url?' · 图片来源：<a href="'+esc(b.source_url)+'" target="_blank" rel="noopener">'+esc(b.source_name||'原文')+'</a>':'')+'</p>'
  +'<div style="display:flex;gap:8px"><button class="gold" style="flex:1" onclick="copyBase('+b.id+')">📋 复制阵型码</button>'
  +(b.link?'<a href="'+esc(b.link)+'" target="_blank" rel="noopener" onclick="countBaseOpen('+b.id+')" style="flex:1;text-align:center;border:1px solid var(--gold);color:var(--gold);font-weight:700;border-radius:10px;padding:10px 6px;text-decoration:none">在 Clash 打开</a>':'')
  +'<button style="flex:1" onclick="closeModal()">关闭</button></div>');
}
function basePlaceholder(th){return '<div style="text-align:center;padding:16px">'+icon(1000001,th,104)
 +'<div class="muted">'+th+'本 · 暂无阵型图</div></div>'}
async function copyBase(id){
 const b=_bases.find(x=>x.id==id);if(!b)return;
 if(!b.link){toast('这是示例条目，还没有真实阵型链接，快来提交你的阵型',true);return}
 try{await navigator.clipboard.writeText(b.link);toast('阵型链接已复制，去游戏里粘贴打开吧')}
 catch(e){prompt('手动复制下面的阵型链接',b.link)}
 try{const r=await api('api/bases/'+id+'/copy',{method:'POST',body:'{}'});b.copies=r.copies;b.heat=r.heat;renderBases()}catch(e){}
}
function countBaseOpen(id){api('api/bases/'+id+'/copy',{method:'POST',body:'{}'}).catch(()=>{})}
async function likeBase(id){
 try{const r=await api('api/bases/'+id+'/like',{method:'POST',body:'{}'});
  const b=_bases.find(x=>x.id==id);if(b){b.likes=r.likes;b.liked=r.liked;b.heat=r.heat}renderBases()}
 catch(e){toast(e.message,true)}
}
async function delBase(id){
 const b=_bases.find(x=>x.id==id);
 if(!confirm('删除阵型「'+(b?b.title:id)+'」？删了就没了。'))return;
 try{await api('api/bases/'+id,{method:'DELETE'});toast('已删除');loadBases()}
 catch(e){toast(e.message,true)}
}
let _baseFormTags=[];
function openBaseForm(){
 _baseFormTags=[];
 const thOpts=Array.from({length:13},(_,i)=>i+7).map(t=>'<option value="'+t+'"'+(((me.th||17)==t)?' selected':'')+'>'+t+'本</option>').join('');
 openModal('<h3>🧱 提交阵型</h3><p class="muted">在游戏里打开阵型 → 分享 → 复制链接，贴到下面即可。图片可选，截一张阵型全景图大家看得更清楚。</p>'
  +'<label>标题</label><input id="bfTitle" maxlength="60" placeholder="如：17本联赛防三阵，亲测好用">'
  +'<div style="display:flex;gap:10px"><div style="flex:1"><label>大本营</label><select id="bfTH">'+thOpts+'</select></div>'
  +'<div style="flex:1"><label>服务器</label><select id="bfServer"><option>国服</option><option>国际服</option></select></div></div>'
  +'<label>标签（可多选）</label><div class="row" style="flex-wrap:wrap;gap:6px" id="bfTags">'
  +BASE_STYLES.slice(1).map(t=>'<button type="button" class="chip" onclick="toggleBaseTag(this,\''+t+'\')">'+t+'</button>').join('')+'</div>'
  +'<label>官方分享链接</label><input id="bfLink" placeholder="https://link.clashofclans.com/...">'
  +'<label>阵型图（上传，≤2MB）</label><input id="bfFile" type="file" accept="image/png,image/jpeg,image/webp,image/gif">'
  +'<label>或图片 URL</label><input id="bfImgUrl" placeholder="https://...（与上传二选一）">'
  +'<div class="err" id="bfMsg"></div>'
  +'<div class="row" style="margin-top:8px"><button class="gold" id="bfBtn" style="flex:1" onclick="submitBase()">提交</button>'
  +'<button onclick="closeModal()">取消</button></div>');
}
function toggleBaseTag(btn,t){
 const i=_baseFormTags.indexOf(t);
 if(i>=0){_baseFormTags.splice(i,1);btn.classList.remove('on')}
 else{_baseFormTags.push(t);btn.classList.add('on')}
}
async function submitBase(){
 const title=$('bfTitle').value.trim(),link=$('bfLink').value.trim();
 const file=$('bfFile').files[0],imgUrl=$('bfImgUrl').value.trim();
 if(!title){$('bfMsg').textContent='标题不能为空';return}
 if(!link){$('bfMsg').textContent='请粘贴官方分享链接';return}
 if(file&&file.size>2*1024*1024){$('bfMsg').textContent='图片超过 2MB，压缩一下再传';return}
 const btn=$('bfBtn');btn.disabled=true;btn.textContent='提交中…';
 const send=async imageData=>{
  try{
   const thVal=+$('bfTH').value,serverVal=$('bfServer').value;
   await api('api/bases',{method:'POST',body:JSON.stringify({title,th:thVal,
    tags:_baseFormTags,server:serverVal,link,image_url:imgUrl,image_data:imageData||''})});
   closeModal();toast('阵型已提交，感谢分享！');
   _baseTH=thVal;_baseServer=serverVal;_baseStyle='全部';loadBases();
  }catch(e){$('bfMsg').textContent=e.message;btn.disabled=false;btn.textContent='提交'}
 };
 if(file){const r=new FileReader();r.onload=()=>send(r.result);r.onerror=()=>{$('bfMsg').textContent='图片读取失败'};r.readAsDataURL(file)}
 else send('');
}

async function vHome(){
 const name=esc(me.display_name||me.username);
 $('view').innerHTML=`<div class="card"><div class="hero">
  <div class="avatar">${esc((me.display_name||me.username||'?').slice(0,1))}</div>
  <div><div style="font-size:20px;font-weight:800">${name}</div>
  <div style="margin:5px 0">${msBadges(me)}</div>
  <div class="muted">玩家标签：${esc(me.player_tag||'未填')}</div></div></div>
  <div class="quick">
   <button onclick="show('village')"><span class="ic">🏰</span>我的村庄</button>
   <button onclick="show('clan')"><span class="ic">🛡️</span>我的部落</button>
   <button onclick="show('league')"><span class="ic">⚔️</span>联赛报名</button>
   <button onclick="show('bases')"><span class="ic">🧱</span>阵型库</button>
   ${isMgrAny()?'<button onclick="show(\'members\')"><span class="ic">👥</span>成员管理</button>':''}
   ${me.role=='alliance_leader'?'<button onclick="show(\'alliance\')"><span class="ic">👑</span>联盟管理</button>':''}
  </div></div><div id="homeStats">${loading()}</div>`;
 try{
  if(!window._signupClan||!(me.role=='alliance_leader'||myMs().some(m=>m.clan_id==window._signupClan)))
   window._signupClan=me.clan_id||(myMs()[0]&&myMs()[0].clan_id)||null;
  const [vd,sd,cd]=await Promise.all([api('api/village/user/'+me.id).catch(()=>null),
   api('api/state'+(window._signupClan?'?clan='+window._signupClan:'')).catch(()=>null),
   api('api/clans').catch(()=>null)]);
  window._clans=cd?cd.clans:window._clans;
  let h='';
  if(cd){const mine=me.role=='alliance_leader'?cd.clans.filter(c=>c.id==me.clan_id)
     :cd.clans.filter(c=>myMs().some(m=>m.clan_id==c.id));
   mine.sort((a,b)=>((b.id==me.clan_id)-(a.id==me.clan_id))||a.id-b.id);
   h+=mine.map(c=>clanProfileCard(c,0,{mine:true,home:true})).join('')}
  const data=vd&&vd.data;
  if(data){const th=(data.buildings||[]).find(b=>b.data==1000001);
   const ups=itemsOf(data,['buildings','traps','spells','pets','heroes','units','siege_machines','buildings2','traps2','units2','heroes2','guardians']).filter(it=>it.timer);
   const ts=data.timestamp||0,elapsed=Math.max(0,Math.floor(Date.now()/1000)-ts);
   const soon=ups.length?Math.min(...ups.map(u=>u.timer)):null;
   h+=`<div class="card"><h2>🏰 我的村庄概览</h2><div class="stats">
    <div class="stat"><b>${icon(1000001,th?th.lvl:0,34)}${th?th.lvl+'本':'-'}</b><span>大本营</span></div>
    <div class="stat"><b>${ups.length}</b><span>升级中</span></div>
    <div class="stat"><b style="font-size:19px;line-height:36px">${soon?fmtT(soon-elapsed):'—'}</b><span>最快完成</span></div></div>
    <button class="gold" style="width:100%;margin-top:12px" onclick="show('village')">查看村庄面板</button></div>`;
  }else{
   h+=`<div class="card"><div class="empty"><span class="ic">🏰</span>还没有村庄数据<br>
   <span class="muted">游戏内 设置 → 更多设置 → 数据导出 → 复制，粘贴进来即可</span><br><br>
   <button class="gold" onclick="show('village')">去导入村庄 JSON</button></div></div>`;
  }
  if(sd&&(myMs().length||me.role=='alliance_leader')){
   const s=(sd.seasons&&sd.seasons.length)?sd.seasons[sd.seasons.length-1]
    :(()=>{const d=new Date();let y=d.getFullYear(),m=d.getMonth()+1;
      if(d.getDate()>7){m++;if(m>12){m=1;y++}}return{year:y,month:m,count:0}})();
   h+=`<div class="card"><h2>⚔️ ${esc(sd.clan||'')} · ${s.year}年${s.month}月联赛</h2>
   <div class="stats"><div class="stat"><b>${s.count}</b><span>已报名</span></div>
   <div class="stat"><b>${Math.max(0,15-s.count)}</b><span>距15人还差</span></div>
   <div class="stat"><b>${Math.max(0,30-s.count)}</b><span>距30人还差</span></div></div>
   <div class="bar" style="margin-top:12px"><i style="width:${Math.min(100,s.count/15*100)}%"></i></div>
   ${(me.role=='alliance_leader'?(window._clans||[]).map(c=>({clan_id:c.id,clan_name:c.name,role_cn:''})):myMs()).length>1
     ?`<label>报名部落</label><select id="signupClan" onchange="window._signupClan=+this.value;vHome()">
       ${(me.role=='alliance_leader'?(window._clans||[]).map(c=>({clan_id:c.id,clan_name:c.name,role_cn:'盟主'})):myMs())
        .map(m=>`<option value="${m.clan_id}" ${m.clan_id==window._signupClan?'selected':''}>${esc(m.clan_name)}（${m.role_cn}）</option>`).join('')}</select>`:''}
   <button class="gold" style="width:100%;margin-top:12px;font-size:17px;padding:14px" onclick="oneClickSignup(this)">⚔️ 一键报名${signupMonthLabel()}联赛</button>
   <div class="row" style="margin-top:8px"><button style="flex:1" onclick="show('league')">查看报名名单</button>
   <button style="flex:1" onclick="cancelSignup(this)">取消我的报名</button></div></div>`;
  }
  if(!myMs().length&&me.role!='alliance_leader')
   h+=`<div class="card"><div class="empty"><span class="ic">🛡️</span>你还没有被分配部落<br><span class="muted">等待联盟盟主分配，期间可以先导入村庄数据</span></div></div>`;
  const el=$('homeStats');if(el&&curView=='home')el.innerHTML=h;
 }catch(e){const el=$('homeStats');if(el)el.innerHTML=''}
}
async function vVillage(uid,own,snapId){
 $('view').innerHTML=loading();
 let d;try{d=await api('api/village/user/'+uid+(snapId?'?id='+snapId:''))}
 catch(e){$('view').innerHTML=`<div class="card"><div class="empty"><span class="ic">😕</span>${esc(e.message)}<br><br><button onclick="goBack()">← 返回</button></div></div>`;return}
 const data=d.data,who=d.user;
 let h=`<div class="card"><div class="hero">
  <div class="avatar">${esc((who.display_name||who.username||'?').slice(0,1))}</div>
  <div><div style="font-size:19px;font-weight:800">${own?'我的村庄':esc(who.display_name||who.username)+' 的村庄'}</div>
  <div style="margin:4px 0">${msBadges(who)}</div></div></div>`;
 if(own)h+=`<details class="sec importwrap" ${data?'':'open'} style="margin-top:12px"><summary class="importbtn ${data?'':'pulse'}"><span class="ib-ic">📥</span><span class="ib-tx"><span class="ib-t">导入 / 更新村庄 JSON</span><span class="ib-s"><span class="ib-closed">点这里粘贴游戏导出的 JSON</span><span class="ib-open">粘贴后点「提交更新」· 点此收起</span></span></span><span class="ib-arrow">▾</span></summary>
 <p class="muted">游戏内：设置 → 更多设置 → 数据导出 → 复制，粘贴到下面提交即可更新。每次导入保存一份快照，可切换历史对比。</p>
 <details class="sec" ${data?'':'open'} style="margin:10px 0;border:1px solid var(--line);border-radius:12px;padding:10px 12px"><summary>📖 导入教程（第一次导入先看这里）</summary>
 <ol style="margin:10px 0;padding-left:22px;line-height:1.9">
 <li>游戏里点右上角<b>设置</b>（齿轮图标）</li>
 <li>拉到最下面，点<b>「更多设置」</b><br><img loading="lazy" src="tutorial/step-more-settings.jpg" alt="设置页拉到最下面点更多设置" title="点击放大" style="width:100%;max-width:640px;border-radius:10px;border:1px solid var(--line);cursor:zoom-in;display:block;margin:6px 0" onclick="zoomTutorial(this.src,'第 2 步：点「更多设置」')"></li>
 <li>找到<b>「数据导出」</b>，点「以JSON格式导出村庄数据」旁边的<b>「复制」</b><br><img loading="lazy" src="tutorial/step-export.jpg" alt="数据导出点复制" title="点击放大" style="width:100%;max-width:640px;border-radius:10px;border:1px solid var(--line);cursor:zoom-in;display:block;margin:6px 0" onclick="zoomTutorial(this.src,'第 3 步：数据导出点「复制」')"></li>
 <li>回到本网站「我的村庄」，把复制的内容粘贴到下面的导入框，点<b>「提交更新」</b></li>
 </ol>
 <p class="muted">💡 每次安排好升级后重新导入一次，机器人提醒才准。导出数据只含村庄建筑/兵种等级，不含账号密码，放心导入。图片点一下可放大。</p>
 </details>
 <textarea id="jsonIn" style="height:130px" placeholder='粘贴 {"tag":"#...","buildings":[...]}'></textarea>
 <div class="row" style="margin-top:10px"><button class="gold" id="impBtn" onclick="importJson()">提交更新</button>
 <label style="margin:0"><span class="chip">📁 选择文件</span><input type="file" accept=".json,.txt" style="display:none" onchange="readFile(this)"></label>
 <span class="err" id="impMsg"></span></div></details>`;
 if(d.snapshots.length)h+=`<div class="row" style="margin-top:12px"><b>快照</b><select onchange="if(_route&&_route.v=='villageUser')_route.snap=this.value;vVillage(${uid},${own},this.value)">
 ${d.snapshots.map(s=>`<option value="${s.id}" ${data&&s.id==d.current?'selected':''}>${new Date(s.ts*1000).toLocaleString('zh-CN')} · ${esc(s.tag||'')}</option>`).join('')}</select></div>`;
 h+='</div>';
 if(!data){h+=`<div class="card"><div class="empty"><span class="ic">🏰</span>还没有村庄数据${own?'<br><span class="muted">点上面金色「导入 / 更新村庄 JSON」按钮粘贴一份吧</span>':''}</div></div>`;
  $('view').innerHTML=h;return}
 const th=(data.buildings||[]).find(b=>b.data==1000001);
 const bh=(data.buildings2||[]).find(b=>b.data==1000034);
 const ups=itemsOf(data,['buildings','traps','spells','pets','heroes','units','siege_machines','buildings2','traps2','units2','heroes2','guardians']).filter(it=>it.timer);
 h+=`<div class="card"><div class="stats">
 <div class="stat"><b>${icon(1000001,th?th.lvl:0,34)}${th?th.lvl+'本':'-'}</b><span>大本营</span></div>
 <div class="stat"><b style="font-size:17px;line-height:38px">${esc(data.tag||'-')}</b><span>玩家标签</span></div>
 <div class="stat"><b>${ups.length}</b><span>升级中</span></div>
 <div class="stat"><b>${icon(1000034,bh?bh.lvl:0,34)}${bh?bh.lvl+'级':'-'}</b><span>夜世界大本营</span></div></div>
 <p class="muted" style="margin:10px 0 0">导出时间 ${new Date((data.timestamp||0)*1000).toLocaleString('zh-CN')}</p></div>`;
 h+=`<div class="card"><div class="searchbar" style="margin:0">
 <input id="vSearch" placeholder="🔍 搜索建筑 / 兵种 / 法术…" oninput="filterVillage()">
 <span class="chip on" data-f="all" onclick="setVFilter(this)">全部</span>
 <span class="chip" data-f="notmax" onclick="setVFilter(this)">未满级</span>
 <span class="chip" data-f="up" onclick="setVFilter(this)">升级中</span>
 <span class="chip" data-f="max" onclick="setVFilter(this)">已满级</span></div>
 <p class="muted" id="vFilterTip" style="margin:8px 0 0"></p></div><div id="villageBody">`;
 h+=villageHTML(data);
 h+='</div>';
 $('view').innerHTML=h;enhanceVillage()}
let _vFilter='all';
function setVFilter(el){_vFilter=el.dataset.f;
 document.querySelectorAll('[data-f]').forEach(c=>c.classList.toggle('on',c===el));filterVillage()}
function filterVillage(){const q=($('vSearch')?$('vSearch').value:'').trim();
 let shown=0,total=0;
 document.querySelectorAll('#villageBody .item').forEach(it=>{total++;
  const t=it.textContent;let ok=!q||t.includes(q);
  if(_vFilter=='max')ok=ok&&t.includes('✅');
  if(_vFilter=='notmax')ok=ok&&!t.includes('✅');
  if(_vFilter=='up')ok=ok&&t.includes('⏳');
  it.style.display=ok?'':'none';if(ok)shown++});
 document.querySelectorAll('#villageBody .card').forEach(c=>{
  const items=c.querySelectorAll('.item');if(!items.length)return;
  c.style.display=[...items].some(i=>i.style.display!='none')?'':'none'});
 const tip=$('vFilterTip');if(tip)tip.textContent=(q||_vFilter!='all')?`筛选结果 ${shown} / ${total} 项`:'';
}
function enhanceVillage(){
 document.querySelectorAll('#villageBody .card').forEach(c=>{
  const head=c.querySelector(':scope > b');if(!head)return;
  const det=document.createElement('details');det.className='sec';det.open=true;
  const sum=document.createElement('summary');sum.textContent=head.textContent;
  head.replaceWith(det);det.appendChild(sum);
  while(det.nextSibling)det.appendChild(det.nextSibling);
  c.appendChild(det)});
}

// ---- village visualization (Clash Ninja style) ----
function fmtT(sec){if(sec<=0)return'已完成';const d=Math.floor(sec/86400),h=Math.floor(sec%86400/3600),m=Math.floor(sec%3600/60);
 return (d?d+'天':'')+(h?h+'小时':'')+(m||(!d&&!h)?m+'分钟':'')}
function fmtCost(c){if(!c)return'';return c>=1e6?(c/1e6).toFixed(c%1e6?1:0)+'M':c>=1e3?Math.round(c/1e3)+'K':c}
function nextInfo(id,lvl){const a=GL[id];if(!a||lvl>=gmax(id))return null;const e=a[lvl]; // index lvl = reaching lvl+1
 if(!e)return null;return{time:e[0],cost:e[1],res:e[2]}}
function pctBar(p,color){p=Math.max(0,Math.min(100,p));
 return `<div style="height:10px;background:#332619;border-radius:5px;overflow:hidden;flex:1"><i style="display:block;height:100%;width:${p}%;background:${color||'#f5c542'}"></i></div>`}
function itemsOf(data,keys){const out=[];for(const k of keys)for(const it of(data[k]||[]))
 if(it&&it.data!=null)out.push({...it,_sec:k});return out}
function completion(data,keys){let cur=0,max=0;for(const it of itemsOf(data,keys)){
 const m=gmax(it.data);if(!m||it.lvl==null)continue;const cnt=it.cnt||1;
 cur+=Math.min(it.lvl,m)*cnt;max+=m*cnt}
 return max?{pct:cur/max*100,cur,max}:null}
function villageHTML(data){
 const ts=data.timestamp||0,elapsed=Math.max(0,Math.floor(Date.now()/1000)-ts);
 const th=(data.buildings||[]).find(b=>b.data==1000001);
 const bh=(data.buildings2||[]).find(b=>b.data==1000034);
 let h='';
 // summary completion bars (Clash Ninja overview)
 const cats=[['建筑',['buildings']],['陷阱',['traps']],['英雄',['heroes']],['实验室（兵种+法术）',['units','spells','siege_machines']],
  ['战宠',['pets']],['装备',['equipment']],['夜世界',['buildings2','traps2','units2','heroes2']]];
 h+=`<div class="card"><b>📊 村庄完成度</b><p class="muted">按当前等级/公开数据最高等级计算（城墙单独统计）</p>`+
  cats.map(([t,ks])=>{const c=completion(data,ks);if(!c)return'';
   return `<div class="row" style="margin:6px 0"><span style="width:130px">${t}</span>${pctBar(c.pct)}
   <b style="width:64px;text-align:right;color:#f5c542">${c.pct.toFixed(1)}%</b></div>`}).join('');
 const walls=(data.buildings||[]).filter(b=>b.data==1000010);
 if(walls.length){const tot=walls.reduce((s,w)=>s+(w.cnt||1),0);
  h+=`<div class="row" style="margin:6px 0"><span style="width:130px">城墙</span>${pctBar(completion(data,[])?0:
   walls.reduce((s,w)=>s+w.lvl*(w.cnt||1),0)/(20*tot)*100,'#9ecbff')}
   <b style="width:64px;text-align:right;color:#f5c542">${(walls.reduce((s,w)=>s+w.lvl*(w.cnt||1),0)/(20*tot)*100).toFixed(1)}%</b></div>
   <p class="muted">城墙共 ${tot} 段：${walls.map(w=>w.lvl+'级×'+(w.cnt||1)).join('、')}</p>`}
 h+='</div>';
 // upgrade timeline: countdown only + idle/busy per queue
 const cntOf=(arr,ids)=>(arr||[]).reduce((n,b)=>ids.includes(b.data)?n+(b.cnt||1):n,0);
 const hasB=(arr,id)=>(arr||[]).some(b=>b.data==id);
 const queues=[['🔨 建筑工人',['buildings','traps','heroes','guardians'],cntOf(data.buildings,[1000015,1000064])],
  ['🧪 实验室',['units','spells','siege_machines'],hasB(data.buildings,1000007)?1:0],
  ['🐾 战宠屋',['pets'],hasB(data.buildings,1000068)?1:0],
  ['🌙 夜世界工人',['buildings2','traps2','heroes2'],cntOf(data.buildings2,[1000047,1000065,1000078])],
  ['⭐ 星空实验室',['units2'],hasB(data.buildings2,1000046)?1:0]];
 const allUps=[];
 queues.forEach(([q,ks],qi)=>{for(const it of itemsOf(data,ks))if(it.timer)allUps.push({...it,_q:qi})});
 allUps.sort((a,b)=>a.timer-b.timer);
 const maxTimer=Math.max(...allUps.map(u=>u.timer-elapsed),1);
 const qstat=queues.map(([q,ks,cap],qi)=>{const ups=allUps.filter(u=>u._q==qi);
  const busy=ups.filter(u=>u.timer-elapsed>0).length;
  const total=Math.max(cap,busy);return{q,ups,busy,idle:total-busy}});
 const idleTotal=qstat.reduce((n,x)=>n+x.idle,0);
 h+=`<div class="card"><b>⏳ 升级倒计时</b> <span class="muted">共 ${allUps.length} 项升级中${idleTotal?` · <b style="color:#7ee787">空闲 ${idleTotal}</b>`:''} · 每分钟自动刷新</span>`;
 for(const{q,ups,busy,idle}of qstat){if(!ups.length&&!idle)continue;
  const soon=ups.find(u=>u.timer-elapsed>0);
  h+=`<p style="margin:14px 0 2px;display:flex;flex-wrap:wrap;gap:6px;align-items:center"><b>${q}</b>
   <span class="muted">忙碌 ${busy}</span>
   ${idle?`<span style="color:#7ee787;border:1px solid #7ee787;border-radius:999px;padding:0 8px;font-size:13px">空闲 ${idle} · 可安排升级</span>`:'<span class="muted">空闲 0</span>'}
   ${soon&&!idle?`<span class="muted">最快空闲 ${fmtT(soon.timer-elapsed)}后</span>`:''}</p>`;
  h+=ups.map(u=>{const left=u.timer-elapsed;
   return `<div style="margin:8px 0"><div style="display:flex;align-items:center;gap:6px">
    ${icon(u.data,u.lvl,26)}
    <span style="flex:1;min-width:0;overflow-wrap:anywhere">${nm(u.data)} <span class="muted">${u.lvl}→${u.lvl+1}级</span></span>
    <b style="white-space:nowrap;text-align:right;color:${left<=0?'#7ee787':'#f5c542'}">${fmtT(left)}</b></div>
    <div style="margin:4px 0 0 32px">${pctBar(Math.max(left,0)/maxTimer*100,left<=0?'#7ee787':'#f5c542')}</div></div>`}).join('')}
 if(!allUps.length)h+='<p class="muted">没有正在升级的项目，上面空闲的都可以安排起来。</p>';
 h+='</div>';
 // heroes progress
 const heroes=[...(data.heroes||[]),...(data.heroes2||[])];
 h+=`<div class="card"><b>👑 英雄</b>`+heroes.map(it=>{const m=gmax(it.data);
  return `<div class="row" style="margin:6px 0"><span style="width:140px">${icon(it.data,it.lvl,30)}${nm(it.data)}</span>${pctBar(m?it.lvl/m*100:0,'#c792ea')}
  <b style="width:86px;text-align:right;color:#f5c542">${it.lvl}${m?' / '+m:''} 级</b>${it.timer?'<span class="muted">⏳升级中</span>':''}</div>`}).join('')+'</div>';
 // helpers & guardians
 const hg=[...(data.helpers||[]),...(data.guardians||[])];
 if(hg.length)h+=`<div class="card"><b>🧑‍🔧 助手 / 守护者</b><div class="grid" style="margin-top:10px">`+
  hg.map(it=>`<div class="item">${icon(it.data,it.lvl)}${nm(it.data)} <b>${it.lvl}级</b>${gmax(it.data)?' / '+gmax(it.data):''}</div>`).join('')+'</div></div>';
 // grouped badge grids
 const badge=it=>{const m=gmax(it.data);const done=m&&it.lvl>=m;
  return `<div class="item" style="${done?'border:1px solid #7ee787':''}"><div style="display:flex;gap:8px;align-items:center">${icon(it.data,it.lvl,44)}<div style="min-width:0"><div style="font-weight:700;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${nm(it.data)}</div><div>
  <b>${it.lvl!=null?it.lvl+'级':''}</b>${m?`<span class="muted">/${m}</span>`:''}${it.cnt>1?' ×'+it.cnt:''}
  ${it.supercharge?' ⚡超充'+it.supercharge:''}${it.gear_up?' 🔧改装':''}${it.timer?' <span style="color:#ffa657">⏳升级中</span>':''}${done?' ✅':''}</div></div></div>
  ${m&&it.lvl!=null?`<div style="margin-top:5px">${pctBar(it.lvl/m*100,done?'#7ee787':'#f5c542')}</div>`:''}</div>`};
 const grid=(title,arr)=>arr&&arr.length?`<div class="card"><b>${title}</b><div class="grid" style="margin-top:10px">${arr.map(badge).join('')}</div></div>`:'';
 const byCat={};for(const it of(data.buildings||[])){const c=gcat(it.data);(byCat[c]=byCat[c]||[]).push(it)}
 for(const c of['防御','资源','军队','城墙','工人','其他','大本营','助手'])
  if(byCat[c])h+=grid('🏰 建筑 · '+c,byCat[c]);
 h+=grid('🪤 陷阱',data.traps);
 h+=grid('⚔️ 兵种',data.units);h+=grid('🛒 攻城机器',data.siege_machines);
 h+=grid('🧪 法术',data.spells);h+=grid('🐾 战宠',data.pets);h+=grid('🛡️ 英雄装备',data.equipment);
 const byCat2={};for(const it of(data.buildings2||[])){const c=gcat(it.data);(byCat2[c]=byCat2[c]||[]).push(it)}
 for(const c of Object.keys(byCat2))h+=grid('🌙 夜世界 · '+c,byCat2[c]);
 h+=grid('🌙 夜世界陷阱',data.traps2);h+=grid('🌙 夜世界兵种',data.units2);
 // upgrade plan: not maxed, grouped, with next level time/cost from public game data
 const plan=[];
 for(const it of itemsOf(data,['buildings','traps','heroes','units','spells','siege_machines','pets','equipment','buildings2','traps2','units2','heroes2'])){
  const m=gmax(it.data);if(!m||it.lvl==null||it.lvl>=m||it.data==1000010)continue;
  plan.push(it)}
 const seen=new Set(),uniq=plan.filter(it=>{const k=it.data+'/'+it.lvl;if(seen.has(k))return false;seen.add(k);return true});
 uniq.sort((a,b)=>(a.lvl/gmax(a.data))-(b.lvl/gmax(b.data)));
 h+=`<div class="card plancard"><b>🗂️ 升级计划视角</b><p class="muted">未满级项目 ${uniq.length} 类，按完成比例从低到高；下一级时长/费用来自公开游戏数据（未计金卡/活动折扣）</p>
 <table><tr><th>项目</th><th>等级</th><th>完成度</th><th>下一级</th></tr>
 ${uniq.slice(0,60).map(it=>{const n=nextInfo(it.data,it.lvl);
  return `<tr><td>${icon(it.data,it.lvl,28)}${nm(it.data)}${it.cnt>1?' ×'+it.cnt:''}${it.timer?' ⏳':''}</td><td>${it.lvl}/${gmax(it.data)}</td>
  <td style="min-width:90px"><div class="row" style="flex-wrap:nowrap">${pctBar(it.lvl/gmax(it.data)*100)}<span class="muted">${Math.round(it.lvl/gmax(it.data)*100)}%</span></div></td>
  <td class="muted">${n?(n.time?fmtT(n.time):'')+(n.cost?' · '+fmtCost(n.cost)+' '+n.res:''):'-'}</td></tr>`}).join('')}
 </table>${uniq.length>60?'<p class="muted">仅显示前 60 项</p>':''}</div>`;
 h+=`<div class="card"><b>其他</b><p class="muted">装饰 ${(data.decos||[]).length} 类 · 皮肤 ${(data.skins||[]).length} · 场景 ${(data.sceneries||[]).length} · 表情 ${(data.emotes||[]).length}</p></div>`;
 return h;
}


async function readFile(inp){const f=inp.files[0];if(f){$('jsonIn').value=await f.text();toast('文件已读取，点提交更新')}}
async function importJson(){let data;const raw=$('jsonIn').value.trim();
 if(!raw){$('impMsg').textContent='先粘贴 JSON 内容';return}
 try{data=JSON.parse(raw)}
 catch(e){$('impMsg').textContent='JSON 格式不对，检查是否粘贴完整（应以 { 开头、} 结尾）';return}
 if(!data.buildings){$('impMsg').textContent='这份 JSON 缺少 buildings 字段，请粘贴游戏完整数据导出';return}
 const b=$('impBtn');b.disabled=true;b.innerHTML='<span class="spin"></span>提交中…';
 try{const d=await api('api/village/import',{method:'POST',body:JSON.stringify({data})});
  if(data.tag&&!me.player_tag)me.player_tag=data.tag;
  toast('村庄数据已更新');vVillage(me.id,true,d.id)}
 catch(e){$('impMsg').textContent=e.message;b.disabled=false;b.textContent='提交更新'}}

function fmtNum(n){return (n==null||n==='')?'-':Number(n).toLocaleString('zh-CN')}
async function copyClanTag(tag){try{await navigator.clipboard.writeText(tag);toast('部落标签已复制：'+tag)}
 catch(e){prompt('手动复制部落标签',tag)}}
function canEditClan(c){return me.role=='alliance_leader'||roleInClan(c.id)=='clan_leader'}
function clanProfileCard(c,memberCount,opts){opts=opts||{};
 if(!c)return '';
 const capPct=c.capital_progress_max?Math.min(100,c.capital_progress/c.capital_progress_max*100):0;
 const members=(c.member_count||memberCount||0)+'/'+(c.member_max||50);
 const meta=[];
 if(c.war_wins||c.war_wins===0)meta.push('胜利 <b>'+c.war_wins+'</b>');
 if(c.war_streak||c.war_streak===0)meta.push('连胜 <b>'+c.war_streak+'</b>');
 if(c.capital_level)meta.push('都城 <b>'+c.capital_level+'级</b>'+(c.capital_progress_max?' '+fmtNum(c.capital_progress)+'/'+fmtNum(c.capital_progress_max):''));
 if(c.prosperity)meta.push('繁荣度 <b>'+fmtNum(c.prosperity)+'</b>');
 if(c.th_required)meta.push('<b>'+c.th_required+'本</b>起');
 if(c.join_type)meta.push(esc(c.join_type));
 if(c.war_frequency)meta.push('对战'+esc(c.war_frequency));
 if(c.builder_league)meta.push('夜世界 '+esc(c.builder_league));
 return `<div class="clanprofile${opts.selected?' sel':''}${opts.home?' clickable':''}"${opts.home?' onclick="show(\'clan\')" title="查看部落成员"':''}>
 <div class="cp-head"><div class="clanbadge"><b>${c.level||'-'}</b><span>级</span></div>
 <div class="cp-main"><div class="cp-name">🛡️ ${esc(c.name)}${opts.mine?'<span class="mine-badge">我的部落</span>':''}</div>
 <div class="cp-sub">${c.tag?`<span class="cp-tag" title="点击复制" onclick="event.stopPropagation();copyClanTag('${esc(c.tag)}')">${esc(c.tag)} 📋</span> · `:''}<span class="badge leader">${esc(c.war_league||'未填联赛')}</span> · ${members}人 · 首领 ${esc(c.leader_name||'未填')}${c.location?' · '+esc(c.location):''}</div></div>
 ${canEditClan(c)?`<button class="cp-edit" title="编辑资料" onclick="event.stopPropagation();editClanProfile(${c.id})">✏️</button>`:''}</div>
 ${c.description?`<div class="cp-desc" title="点击展开简介" onclick="event.stopPropagation();this.classList.toggle('open')">${esc(c.description)}</div>`:''}
 ${meta.length?`<div class="cp-meta">${meta.join(' · ')}</div>`:''}
 ${c.capital_progress_max?`<div class="cp-capbar"><i style="width:${capPct}%"></i></div>`:''}
 ${opts.membersHtml||''}
 </div>`}
function editClanProfile(id){const c=(window._clans||[]).find(x=>x.id==id);if(!c)return;
 const f=(k,label,val)=>`<label>${label}</label><input id="cp_${k}" value="${esc(val==null?'':String(val))}">`;
 openModal(`<h3>✏️ 编辑部落资料 · ${esc(c.name)}</h3>
 ${f('name','部落名称',c.name)}${f('tag','部落标签',c.tag)}${f('level','部落等级',c.level)}
 <label>部落简介</label><textarea id="cp_description" style="height:90px">${esc(c.description||'')}</textarea>
 ${f('leader_name','首领',c.leader_name)}${f('member_count','成员数',c.member_count)}
 ${f('member_max','成员上限',c.member_max)}${f('war_league','部落对战联赛',c.war_league)}
 ${f('builder_league','建筑大师基地联赛最低要求',c.builder_league)}
 ${f('league_min','联赛最低要求',c.league_min)}${f('location','部落位置',c.location)}
 ${f('language','聊天语言',c.language)}${f('join_type','加入类型',c.join_type)}
 ${f('th_required','所需大本营等级',c.th_required)}${f('war_wins','对战胜利',c.war_wins)}
 ${f('war_streak','对战连胜',c.war_streak)}${f('war_frequency','对战频率',c.war_frequency)}
 ${f('friendly_war','已启用部落友谊战',c.friendly_war)}
 ${f('public_war_log','公开对战日志',c.public_war_log)}
 ${f('capital_level','都城大本营等级',c.capital_level)}
 ${f('capital_upgrades','都城升级次数',c.capital_upgrades)}
 ${f('capital_progress','都城进度（当前）',c.capital_progress)}
 ${f('capital_progress_max','都城进度（上限）',c.capital_progress_max)}
 ${f('prosperity','繁荣度',c.prosperity)}
 <div class="err" id="cpMsg"></div>
 <div class="row" style="margin-top:8px"><button class="gold" style="flex:1" onclick="saveClanProfile(${id})">保存</button>
 <button style="flex:1" onclick="closeModal()">取消</button></div>`)}
async function saveClanProfile(id){
 const keys=['name','tag','level','description','leader_name','member_count','member_max',
 'war_league','builder_league','league_min','location','language','join_type','th_required',
 'war_wins','war_streak','war_frequency','friendly_war','public_war_log','capital_level',
 'capital_upgrades','capital_progress','capital_progress_max','prosperity'];
 const body={};keys.forEach(k=>{const el=$('cp_'+k);if(el)body[k]=el.value.trim()});
 try{await api('api/clans/'+id,{method:'PUT',body:JSON.stringify(body)});
  closeModal();toast('部落资料已更新');
  if(curView=='clan')vClan();else if(curView=='home')vHome();else vAlliance()}
 catch(e){$('cpMsg').textContent=e.message}}

function toggleMembers(id){
 const key='clanMembersOpen'+id;
 const open=sessionStorage.getItem(key)=='1';
 sessionStorage.setItem(key,open?'0':'1');
 const bar=$('foldbar'+id),body=$('foldbody'+id);
 if(bar)bar.classList.toggle('open',!open);
 if(body)body.classList.toggle('open',!open)}
function clanMembersHtml(c,us,canSee){
 const total=canSee?us.length:(c.member_count||0);
 const open=sessionStorage.getItem('clanMembersOpen'+c.id)=='1';
 let h=`<button class="foldbar${open?' open':''}" id="foldbar${c.id}" onclick="toggleMembers(${c.id})">
  <span>👥 成员（${total}人）</span><span class="arr">▾</span></button>
  <div class="foldbody${open?' open':''}" id="foldbody${c.id}"><div class="cp-members">`;
 if(!canSee){
   h+=`<div class="empty" style="padding:14px 0"><span class="ic">🔒</span>成员名单仅本部落成员和盟主可见</div>`;
 }else if(!us.length){
   h+=`<div class="empty" style="padding:14px 0"><span class="ic">👥</span>暂无成员账号</div>`;
 }else{
   const ths={};us.forEach(u=>{if(u.th)ths[u.th]=(ths[u.th]||0)+1});
   const hav=us.filter(u=>u.hero_avg);
   const hAvg=hav.length?(hav.reduce((a,u)=>a+u.hero_avg,0)/hav.length).toFixed(1):'-';
   const upN=us.filter(u=>u.upgrading>0).length;
   const order={alliance_leader:0,clan_leader:1,co_leader:2,elder:3,member:4};
   const sorted=us.slice().sort((a,b)=>(order[userRoleIn(a,c.id)]-order[userRoleIn(b,c.id)])||((b.th||0)-(a.th||0)));
   h+=`<div class="cp-mstat">英雄均级 <b>${hAvg}</b> · 升级中 <b>${upN}人</b>`
     +(Object.keys(ths).length?' · '+Object.entries(ths).sort((a,b)=>b[0]-a[0])
       .map(([t,n])=>t+'本×'+n).join(' '):'')+`</div>`;
   h+=sorted.map(u=>`<div class="mrow">
    <div class="avatar">${esc((u.display_name||u.username||'?').slice(0,1))}</div>
    <div class="mn"><span class="name">${esc(u.display_name||u.username)}</span>
    <span class="badge ${userRoleIn(u,c.id)=='clan_leader'?'leader':''}">${ROLE_CN[userRoleIn(u,c.id)]}</span>
    ${(u.memberships||[]).length>1?msBadges(u):''}
    <div class="muted">${u.th?u.th+'本':'未导入村庄'}${u.hero_avg?' · 英雄均级 '+u.hero_avg:''}${u.upgrading?' · ⏳'+u.upgrading+'项升级中':''} · ${esc(u.player_tag||'无标签')}</div></div>
    ${u.can_view_village?`<button onclick="openVillage(${u.id},${u.id==me.id})">看村庄</button>`:''}
   </div>`).join('');
 }
 return h+'</div></div>'}
async function vClan(){
 $('view').innerHTML=loading();
 const d=await api('api/users');window._clans=d.clans;
 const mineIds=new Set(myMs().map(m=>m.clan_id));
 const clans=(d.clans||[]).slice().sort((a,b)=>
   ((mineIds.has(b.id))-(mineIds.has(a.id)))||((b.id==me.clan_id)-(a.id==me.clan_id))||(a.id-b.id));
 if(!clans.length){$('view').innerHTML='<div class="card"><div class="empty"><span class="ic">🛡️</span>联盟暂无部落</div></div>';return}
 let h='';
 if(!me.clan&&me.role!='alliance_leader')
   h+=`<div class="card"><div class="empty"><span class="ic">🛡️</span>你还没有被分配部落<br>
   <span class="muted">等待联盟盟主分配，先看看联盟部落，或去导入自己的村庄数据</span><br><br>
   <button class="gold" onclick="show('village')">导入我的村庄</button></div></div>`;
 h+=`<h2 style="margin:6px 2px 0">🏰 联盟部落（${clans.length}）</h2>
 <div class="clan-cards">${clans.map(c=>{
   const us=d.users.filter(u=>(u.memberships||[]).some(m=>m.clan_id==c.id));
   const canSee=me.role=='alliance_leader'||mineIds.has(c.id);
   return clanProfileCard(c,us.length||c.member_count,
     {mine:mineIds.has(c.id),membersHtml:clanMembersHtml(c,us,canSee)})}).join('')}</div>`;
 $('view').innerHTML=h}
function vLeague(){const cid=me.clan_id||'';
 location.href='league'+(cid?'?clan='+cid:'')}
async function vMembers(){
 $('view').innerHTML=loading();
 const d=await api('api/users');window._users=d.users;window._clans=d.clans;
 const mgrClans=myMs().filter(m=>['clan_leader','co_leader'].includes(m.role)).map(m=>m.clan_id);
 const list=d.users.filter(u=>me.role=='alliance_leader'?true
   :(u.memberships||[]).some(m=>mgrClans.includes(m.clan_id)));
 $('view').innerHTML=`<div class="card"><h2>👥 成员管理</h2>
 <p class="muted">${me.role=='alliance_leader'?'盟主可分配部落和职位。':'可编辑显示名/玩家标签、把成员移出部落；职位由盟主分配。'}</p>
 <div class="mgrid">${list.map(u=>`<div class="mcard"><div class="head">
  <div class="avatar" style="width:44px;height:44px;font-size:19px">${esc((u.display_name||u.username||'?').slice(0,1))}</div>
  <div style="flex:1;min-width:130px"><span class="name">${esc(u.display_name||u.username)}</span>
  ${msBadges(u)}
  <div class="muted">@${esc(u.username)} · ${u.th?u.th+'本':'未导入'} · ${esc(u.player_tag||'无标签')}</div></div>
  <div class="row">${u.can_view_village?`<button onclick="openVillage(${u.id},${u.id==me.id})">村庄</button>`:''}
  <button class="gold" onclick="editUser(${u.id})">${me.role=='alliance_leader'&&u.role!='alliance_leader'?'分配':'编辑'}</button></div>
 </div></div>`).join('')||'<div class="empty"><span class="ic">👥</span>暂无成员</div>'}</div></div>`}
function editUser(id){const u=(window._users||[]).find(x=>x.id==id);if(!u)return;
 const isAdmin=me.role=='alliance_leader'&&u.role!='alliance_leader';
 const clans=window._clans||[];
 openModal(`<h3>${isAdmin?'分配成员':'编辑成员'} · ${esc(u.display_name||u.username)}</h3>
 <label>显示名</label><input id="euName" value="${esc(u.display_name||'')}">
 <label>玩家标签</label><input id="euTag" value="${esc(u.player_tag||'')}" placeholder="#XXXXXXXX">
 ${isAdmin?`<label>所属部落与职位（可多选任职，★为主部落）</label>
  ${clans.map(c=>{const m=(u.memberships||[]).find(x=>x.clan_id==c.id);return `
  <div class="row" style="align-items:center;margin:6px 0">
   <label style="display:flex;gap:6px;align-items:center;flex:1;margin:0">
    <input type="checkbox" id="euM_${c.id}" ${m?'checked':''} style="width:20px;height:20px;min-height:0">${esc(c.name)}</label>
   <select id="euR_${c.id}" style="flex:1">
    ${[['clan_leader','首领'],['co_leader','副首领'],['elder','长老'],['member','成员']]
     .map(([k,t])=>`<option value="${k}" ${m&&k==m.role?'selected':''}>${t}</option>`).join('')}</select>
   <label style="display:flex;gap:4px;align-items:center;margin:0" title="设为主部落">
    <input type="radio" name="euPrimary" value="${c.id}" ${c.id==u.clan_id?'checked':''}
     style="width:18px;height:18px;min-height:0">★</label>
  </div>`}).join('')}`:''}
 ${me.role!='alliance_leader'&&u.id!=me.id?`<label>移出部落</label>
  <select id="euRemoveClan"><option value="">不移出</option>
  ${(u.memberships||[]).filter(m=>['clan_leader','co_leader'].includes(roleInClan(m.clan_id)))
   .map(m=>`<option value="${m.clan_id}">移出 ${esc(m.clan_name)}（${m.role_cn}）</option>`).join('')}</select>`:''}
 <div class="err" id="euMsg"></div>
 <div class="row" style="margin-top:8px"><button class="gold" style="flex:1" onclick="saveUser(${id})">保存</button>
 <button style="flex:1" onclick="closeModal()">取消</button></div>`)}
async function saveUser(id){const body={display_name:$('euName').value.trim(),player_tag:$('euTag').value.trim()};
 const clans=window._clans||[];
 if(clans.some(c=>$('euM_'+c.id))){
  body.memberships=clans.filter(c=>$('euM_'+c.id)&&$('euM_'+c.id).checked)
   .map(c=>({clan_id:c.id,role:$('euR_'+c.id).value}));
  const pr=document.querySelector('input[name=euPrimary]:checked');
  if(pr)body.primary_clan_id=+pr.value}
 if($('euRemoveClan')&&$('euRemoveClan').value){
  if(!confirm('确定把该成员移出所选部落吗？其他部落任职不受影响。'))return;
  body.remove_from_clan=true;body.remove_clan_id=+$('euRemoveClan').value}
 try{await api('api/users/'+id,{method:'PUT',body:JSON.stringify(body)});
  closeModal();toast('已保存');
  if(curView=='alliance')vAlliance();else vMembers()}
 catch(e){$('euMsg').textContent=e.message}}
async function toggleRegistration(el){const open=el.checked;el.disabled=true;
 try{const r=await api('api/site-settings',{method:'PUT',body:JSON.stringify({registration_open:open})});
  _regOpen=!!r.registration_open;toast(_regOpen?'注册已开放，新成员可自行注册':'注册已关闭，登录页不再显示注册入口');
  const st=$('regState');if(st)st.textContent=_regOpen?'当前：已开放':'当前：已关闭（账号由盟主统一创建）'}
 catch(e){el.checked=!open;toast(e.message||'设置失败',true)}
 el.disabled=false}
async function vAlliance(){
 $('view').innerHTML=loading();
 const d=await api('api/users');window._users=d.users;window._clans=d.clans;
 try{_regOpen=!!(await api('api/site-settings')).registration_open}catch(e){}
 const unassigned=d.users.filter(u=>!(u.memberships||[]).length&&u.role!='alliance_leader');
 $('view').innerHTML=`<div class="card"><h2>👑 联盟管理</h2>
 <div class="stats"><div class="stat"><b>${d.clans.length}</b><span>部落</span></div>
 <div class="stat"><b>${d.users.length}</b><span>账号</span></div>
 <div class="stat"><b>${unassigned.length}</b><span>待分配</span></div></div>
 <div class="mcard" style="margin-top:12px"><div class="head">
  <div style="flex:1;min-width:180px"><span class="name">📝 开放注册</span>
  <div class="muted" id="regState">${_regOpen?'当前：已开放':'当前：已关闭（账号由盟主统一创建）'}</div>
  <div class="muted">关闭时登录页不显示注册入口，注册接口也会拒绝；打开后新成员可自行注册，等待你分配部落和职位。</div></div>
  <label style="display:flex;align-items:center;gap:8px;cursor:pointer;min-height:42px">
  <input type="checkbox" ${_regOpen?'checked':''} onchange="toggleRegistration(this)" style="width:22px;height:22px;min-height:22px;accent-color:var(--gold)">开放</label>
 </div></div>
 <button class="gold" style="width:100%;margin-top:12px" onclick="addClan()">＋ 新建部落</button>
 ${d.clans.map(c=>{const us=d.users.filter(u=>(u.memberships||[]).some(m=>m.clan_id==c.id));
  const leads=us.filter(u=>['clan_leader','co_leader'].includes(userRoleIn(u,c.id)))
   .map(u=>esc(u.display_name||u.username)+'('+ROLE_CN[userRoleIn(u,c.id)]+')').join('、')||'未设置首领';
  return `<div class="mcard"><div class="head"><div style="flex:1;min-width:150px">
   <span class="name">🛡️ ${esc(c.name)}</span> <span class="muted">${esc(c.tag||'')}</span>
   <div class="muted">${us.length} 名成员 · ${leads}</div></div>
   <div class="row"><button onclick="renameClan(${c.id})">改名</button>
   <button onclick="location.href='league?clan=${c.id}'">联赛</button>
   <button class="danger" onclick="delClan(${c.id})">删除</button></div></div></div>`}).join('')
  ||'<div class="empty"><span class="ic">🛡️</span>还没有部落，点上面新建</div>'}</div>
 <div class="card"><h2>全部成员与职位分配</h2>
 ${unassigned.length?`<p class="muted">⚠️ ${unassigned.length} 人待分配部落和职位</p>`:''}
 <div class="mgrid">${d.users.map(u=>`<div class="mcard"><div class="head">
  <div class="avatar" style="width:44px;height:44px;font-size:19px">${esc((u.display_name||u.username||'?').slice(0,1))}</div>
  <div style="flex:1;min-width:130px"><span class="name">${esc(u.display_name||u.username)}</span>
  ${msBadges(u)}
  <div class="muted">@${esc(u.username)} · ${u.th?u.th+'本':'未导入'} · ${esc(u.player_tag||'无标签')}</div></div>
  <div class="row"><button onclick="openVillage(${u.id},${u.id==me.id})">村庄</button>
  ${u.role!='alliance_leader'?`<button class="gold" onclick="editUser(${u.id})">分配</button>`:''}</div>
 </div></div>`).join('')}</div></div>`}
function addClan(){openModal(`<h3>＋ 新建部落</h3>
 <label>部落名称</label><input id="acName" placeholder="如 今朝Ace">
 <label>部落标签（可空）</label><input id="acTag" placeholder="#XXXXXXXX">
 <div class="err" id="acMsg"></div>
 <div class="row" style="margin-top:8px"><button class="gold" style="flex:1" onclick="saveClan()">创建</button>
 <button style="flex:1" onclick="closeModal()">取消</button></div>`)}
async function saveClan(){const name=$('acName').value.trim();
 if(!name){$('acMsg').textContent='先填部落名称';return}
 try{await api('api/clans',{method:'POST',body:JSON.stringify({name,tag:$('acTag').value.trim()})});
  closeModal();toast('部落已创建');vAlliance()}catch(e){$('acMsg').textContent=e.message}}
function renameClan(id){const c=(window._clans||[]).find(x=>x.id==id);if(!c)return;
 openModal(`<h3>编辑部落</h3>
 <label>部落名称</label><input id="rcName" value="${esc(c.name)}">
 <label>部落标签</label><input id="rcTag" value="${esc(c.tag||'')}">
 <div class="err" id="rcMsg"></div>
 <div class="row" style="margin-top:8px"><button class="gold" style="flex:1" onclick="saveRename(${id})">保存</button>
 <button style="flex:1" onclick="closeModal()">取消</button></div>`)}
async function saveRename(id){const name=$('rcName').value.trim();
 if(!name){$('rcMsg').textContent='名称不能为空';return}
 try{await api('api/clans/'+id,{method:'PUT',body:JSON.stringify({name,tag:$('rcTag').value.trim()})});
  closeModal();toast('已保存');vAlliance()}catch(e){$('rcMsg').textContent=e.message}}
async function delClan(id){const c=(window._clans||[]).find(x=>x.id==id);
 if(!confirm('删除部落「'+c.name+'」？成员会变成未分配，联赛数据保留但不再归属该部落。'))return;
 try{await api('api/clans/'+id,{method:'DELETE'});toast('部落已删除');vAlliance()}catch(e){toast(e.message,true)}}
boot();
</script></body></html>"""


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    # ---------- helpers ----------
    def send_json(self, obj, code=200, cookie=None):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Admin-Password")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_html(self, page):
        body = page.replace("__CLAN__", CLAN).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body_json(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        return json.loads(raw or b"{}")

    def legacy_admin(self):
        pw = admin_pw()
        return bool(pw) and self.headers.get("X-Admin-Password") == pw

    def session_user(self, c):
        cookie = SimpleCookie(self.headers.get("Cookie") or "")
        morsel = cookie.get("coc_session")
        if not morsel:
            return None
        r = c.execute(
            "SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id"
            " WHERE s.token=? AND s.expires>?", (morsel.value, int(time.time()))).fetchone()
        return r

    def make_session(self, c, user_id):
        token = secrets.token_urlsafe(32)
        c.execute("INSERT INTO sessions(token,user_id,expires) VALUES(?,?,?)",
                  (token, user_id, int(time.time()) + SESSION_DAYS * 86400))
        c.commit()
        return f"coc_session={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_DAYS*86400}"

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Admin-Password")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
        self.end_headers()

    # ---------- GET ----------
    def do_GET(self):
        u = urlparse(self.path)
        path = u.path.rstrip("/") or "/"
        q = parse_qs(u.query)
        if "/icons/" in path or path.endswith("/favicon.ico"):
            name = "1000001.webp" if path.endswith("/favicon.ico") else os.path.basename(path)
            if not re.fullmatch(r"[0-9_]+\.webp", name):
                self.send_response(404); self.end_headers(); return
            fp = os.path.join(BASE, "icons", name)
            if not os.path.isfile(fp):
                self.send_response(404); self.end_headers(); return
            body = open(fp, "rb").read()
            self.send_response(200)
            self.send_header("Content-Type", "image/webp")
            self.send_header("Cache-Control", "public, max-age=604800, immutable")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        c = db()
        try:
            if path.endswith("/api/auth/suggest"):
                q = (parse_qs(urlparse(self.path).query).get("q") or [""])[0].strip()
                if len(q) < 1:
                    return self.send_json({"users": []})
                like = "%" + q.replace("%", "").replace("_", "") + "%"
                rows = c.execute(
                    "SELECT u.id, u.username, u.display_name, u.role FROM users u"
                    " WHERE u.username LIKE ? OR u.display_name LIKE ?"
                    " ORDER BY (u.username LIKE ?) DESC, u.id LIMIT 8",
                    (like, like, q + "%")).fetchall()
                return self.send_json({"users": [
                    {"username": r["username"], "display_name": r["display_name"],
                     "role_cn": ROLE_CN.get(r["role"], r["role"]),
                     "clan": "、".join(m["clan_name"] + "·" + m["role_cn"]
                                        for m in memberships_of(c, r["id"]))}
                    for r in rows]})
            if path.endswith("/api/strategies"):
                fp = os.path.join(BASE, "strategies.json")
                try:
                    return self.send_json(json.load(open(fp, encoding="utf-8")))
                except Exception:
                    return self.send_json({"error": "流派资料暂未就绪"}, 404)
            if "/bases-img/" in path:
                me = self.session_user(c)
                if not me:
                    return self.send_json({"error": "未登录"}, 401)
                name = os.path.basename(path)
                if not re.fullmatch(r"[0-9a-f]{16}\.(png|jpg|webp|gif)", name):
                    self.send_response(404); self.end_headers(); return
                fp = os.path.join(BASE_IMG_DIR, name)
                if not os.path.isfile(fp):
                    self.send_response(404); self.end_headers(); return
                body = open(fp, "rb").read()
                self.send_response(200)
                self.send_header("Content-Type", "image/" + name.rsplit(".", 1)[-1].replace("jpg", "jpeg"))
                self.send_header("Cache-Control", "private, max-age=604800")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if "/tutorial/" in path:
                # 教程截图为游戏设置页图片，注册页未登录也要看，放行
                pass
                name = os.path.basename(path)
                if not re.fullmatch(r"step-[a-z-]+\.jpg", name):
                    self.send_response(404); self.end_headers(); return
                fp = os.path.join(BASE, "tutorial", name)
                if not os.path.isfile(fp):
                    self.send_response(404); self.end_headers(); return
                body = open(fp, "rb").read()
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Cache-Control", "private, max-age=604800")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path.endswith("/api/bases"):
                me = self.session_user(c)
                if not me:
                    return self.send_json({"error": "未登录"}, 401)
                rows = c.execute("SELECT * FROM bases ORDER BY created DESC, id DESC").fetchall()
                items = [base_public(c, r, me) for r in rows]
                th_q = q.get("th", ["全部"])[0]
                if th_q not in ("全部", "", None):
                    try:
                        items = [x for x in items if x["th"] == int(th_q)]
                    except ValueError:
                        pass
                style_q = q.get("style", ["全部"])[0]
                if style_q and style_q != "全部":
                    items = [x for x in items if style_q in x["tags"]]
                server_q = q.get("server", ["全部"])[0]
                if server_q and server_q != "全部":
                    items = [x for x in items if x["server"] == server_q]
                if q.get("sort", ["最新"])[0] == "热度":
                    items.sort(key=lambda x: (-x["heat"], -x["created"]))
                return self.send_json({"bases": items, "total": len(items)})
            if path.endswith("/api/site-settings"):
                return self.send_json({"registration_open": registration_open(c)})
            if path.endswith("/api/me"):
                me = self.session_user(c)
                if not me:
                    return self.send_json({"error": "未登录"}, 401)
                return self.send_json({"user": user_public(c, me)})
            if path.endswith("/api/clans"):
                rows = c.execute("SELECT * FROM clans ORDER BY id").fetchall()
                return self.send_json({"clans": [dict(r) for r in rows]})
            if path.endswith("/api/users"):
                me = self.session_user(c)
                if not me:
                    return self.send_json({"error": "未登录"}, 401)
                if me["role"] == "alliance_leader":
                    rows = c.execute("SELECT * FROM users ORDER BY clan_id, role, id").fetchall()
                else:
                    my_clans = [m["clan_id"] for m in memberships_of(c, me["id"])]
                    if my_clans:
                        marks = ",".join("?" * len(my_clans))
                        rows = c.execute(
                            "SELECT DISTINCT u.* FROM users u"
                            " LEFT JOIN user_clans uc ON uc.user_id=u.id"
                            f" WHERE uc.clan_id IN ({marks}) OR u.clan_id IN ({marks})"
                            " OR u.id=? ORDER BY u.role,u.id",
                            (*my_clans, *my_clans, me["id"])).fetchall()
                    else:
                        rows = c.execute("SELECT * FROM users WHERE id=?", (me["id"],)).fetchall()
                users = []
                for r in rows:
                    pub = user_public(c, r)
                    pub["can_view_village"] = can_view_village(c, me, r)
                    users.append(pub)
                clans = [dict(r) for r in c.execute("SELECT * FROM clans ORDER BY id")]
                return self.send_json({"users": users, "clans": clans})
            if "/api/village/user/" in path:
                me = self.session_user(c)
                if not me:
                    return self.send_json({"error": "未登录"}, 401)
                uid = int(path.rsplit("/", 1)[-1])
                target = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
                if not target:
                    return self.send_json({"error": "用户不存在"}, 404)
                if not can_view_village(c, me, target):
                    return self.send_json({"error": "没有权限查看该成员的村庄数据"}, 403)
                rows = c.execute("SELECT id,tag,ts,created FROM snapshots WHERE user_id=?"
                                 " ORDER BY ts DESC", (uid,)).fetchall()
                sid = q.get("id", [None])[0]
                snap, current = None, None
                pick = sid or (rows[0]["id"] if rows else None)
                if pick:
                    r = c.execute("SELECT id,data FROM snapshots WHERE id=? AND user_id=?",
                                  (pick, uid)).fetchone()
                    if r:
                        current, snap = r["id"], json.loads(r["data"])
                return self.send_json({"user": user_public(c, target),
                                       "snapshots": [dict(r) for r in rows],
                                       "current": current, "data": snap})
            if path.endswith("/api/state"):
                clan_id = q.get("clan", [None])[0]
                if clan_id:
                    clan = c.execute("SELECT * FROM clans WHERE id=?", (clan_id,)).fetchone()
                else:
                    clan = c.execute("SELECT * FROM clans WHERE name=?", (CLAN,)).fetchone()
                if not clan:
                    return self.send_json({"clan": CLAN, "clan_id": None, "seasons": [], "clans": []})
                rows = c.execute("""SELECT s.*, COUNT(m.id) AS count FROM seasons s
                    LEFT JOIN members m ON m.season_id=s.id AND m.status='已报名'
                    WHERE s.clan_id=? GROUP BY s.id ORDER BY s.year, s.month""",
                    (clan["id"],)).fetchall()
                clans = [dict(r) for r in c.execute("SELECT id,name,tag FROM clans ORDER BY id")]
                return self.send_json({"clan": clan["name"], "clan_id": clan["id"],
                                       "seasons": [dict(r) for r in rows], "clans": clans})
            if path.endswith("/api/members"):
                sid = q.get("season", [None])[0]
                rows = c.execute("SELECT * FROM members WHERE season_id=? ORDER BY level DESC",
                                 (sid,)).fetchall()
                return self.send_json({"members": [dict(r) for r in rows]})
            if path.endswith("/api/village"):
                # legacy public API for Muse space sync
                rows = c.execute("SELECT id,tag,ts,created FROM snapshots ORDER BY ts DESC").fetchall()
                sid = q.get("id", [None])[0]
                snap = None
                pick = sid or (rows[0]["id"] if rows else None)
                if pick:
                    r = c.execute("SELECT data FROM snapshots WHERE id=?", (pick,)).fetchone()
                    snap = json.loads(r[0]) if r else None
                return self.send_json({"snapshots": [dict(r) for r in rows], "data": snap})
            if path.endswith("/league"):
                return self.send_html(PAGE)
            if path.endswith("/village"):
                return self.send_html(VILLAGE_PAGE)
            return self.send_html(APP_PAGE)
        finally:
            c.close()

    # ---------- POST ----------
    def do_POST(self):
        path = urlparse(self.path).path.rstrip("/")
        try:
            d = self.body_json()
        except Exception:
            return self.send_json({"error": "请求格式错误"}, 400)
        c = db()
        try:
            if path.endswith("/api/auth/register"):
                if not registration_open(c):
                    return self.send_json({"error": "注册暂未开放，账号由盟主统一创建"}, 403)
                username = str(d.get("username", "")).strip()
                password = str(d.get("password", ""))
                if not username or len(username) > 30:
                    return self.send_json({"error": "用户名不能为空且不超过30字"}, 400)
                if len(password) < 6:
                    return self.send_json({"error": "密码至少6位"}, 400)
                # 必须选择所在部落
                try:
                    clan_id = int(d.get("clan_id"))
                except (TypeError, ValueError):
                    return self.send_json({"error": "请选择你所在的部落"}, 400)
                clan = c.execute("SELECT * FROM clans WHERE id=?", (clan_id,)).fetchone()
                if not clan:
                    return self.send_json({"error": "所选部落不存在，请重新选择"}, 400)
                # 必须导入村庄 JSON（village 对象或 village_json 字符串）
                village = d.get("village")
                if isinstance(village, str):
                    try:
                        village = json.loads(village)
                    except Exception:
                        village = None
                if not isinstance(village, dict) or not village:
                    return self.send_json(
                        {"error": "必须导入村庄 JSON（游戏设置 → 更多设置 → 数据导出 → 复制后粘贴）"}, 400)
                if not isinstance(village.get("buildings"), list) or not village["buildings"]:
                    return self.send_json(
                        {"error": "JSON 缺少 buildings 字段，请粘贴完整的游戏数据导出"}, 400)
                tag = str(village.get("tag", "")).strip()[:20]
                if not tag:
                    return self.send_json(
                        {"error": "JSON 缺少玩家标签 tag，请重新导出后完整粘贴"}, 400)
                if c.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
                    return self.send_json({"error": "用户名已被注册，换一个或直接登录"}, 409)
                # 玩家标签已被其他账号绑定则拒绝
                bound = c.execute(
                    "SELECT username FROM users WHERE player_tag<>'' AND UPPER(player_tag)=UPPER(?)",
                    (tag,)).fetchone()
                if not bound:
                    bound = c.execute(
                        "SELECT u.username FROM snapshots sn JOIN users u ON u.id=sn.user_id"
                        " WHERE UPPER(sn.tag)=UPPER(?) LIMIT 1", (tag,)).fetchone()
                if bound:
                    return self.send_json(
                        {"error": f"玩家标签 {tag} 已被账号「{bound['username']}」绑定，"
                                  "如是本人账号请直接登录，忘记密码或有疑问请联系盟主"}, 409)
                salt, dk = hash_pw(password)
                now = int(time.time())
                cur = c.execute(
                    "INSERT INTO users(username,pw_salt,pw_hash,display_name,player_tag,clan_id,role,created)"
                    " VALUES(?,?,?,?,?,?,'member',?)",
                    (username, salt, dk, str(d.get("display_name", ""))[:30] or username,
                     tag, clan_id, now))
                uid = cur.lastrowid
                c.execute("INSERT INTO user_clans(user_id,clan_id,role) VALUES(?,?,'member')",
                          (uid, clan_id))
                ts = int(village.get("timestamp") or now)
                c.execute(
                    "INSERT INTO snapshots(tag,ts,data,created,user_id) VALUES(?,?,?,?,?)",
                    (tag, ts, json.dumps(village, ensure_ascii=False), now, uid))
                c.commit()
                user = c.execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone()
                cookie = self.make_session(c, user["id"])
                return self.send_json({"user": user_public(c, user)}, cookie=cookie)
            if path.endswith("/api/auth/login"):
                user = c.execute("SELECT * FROM users WHERE username=?",
                                 (str(d.get("username", "")).strip(),)).fetchone()
                if not user or not check_pw(str(d.get("password", "")),
                                            user["pw_salt"], user["pw_hash"]):
                    return self.send_json({"error": "用户名或密码不对"}, 401)
                cookie = self.make_session(c, user["id"])
                return self.send_json({"user": user_public(c, user)}, cookie=cookie)
            if path.endswith("/api/auth/logout"):
                cookie = SimpleCookie(self.headers.get("Cookie") or "")
                morsel = cookie.get("coc_session")
                if morsel:
                    c.execute("DELETE FROM sessions WHERE token=?", (morsel.value,))
                    c.commit()
                return self.send_json({"ok": True},
                                      cookie="coc_session=; Path=/; HttpOnly; Max-Age=0")
            me = self.session_user(c)
            if path.endswith("/api/bases"):
                if not me:
                    return self.send_json({"error": "请先登录再提交阵型"}, 401)
                title = str(d.get("title", "")).strip()[:60]
                if not title:
                    return self.send_json({"error": "标题不能为空"}, 400)
                try:
                    th = int(d.get("th"))
                except (TypeError, ValueError):
                    return self.send_json({"error": "大本营等级不合法"}, 400)
                if not 7 <= th <= 19:
                    return self.send_json({"error": "大本营等级要在 7–19 本之间"}, 400)
                tags = [t for t in (d.get("tags") or []) if t in BASE_TAGS]
                server = d.get("server") if d.get("server") in BASE_SERVERS else "国服"
                link = str(d.get("link", "")).strip()[:500]
                if not (link.startswith("https://") or link.startswith("clashofclans://")):
                    return self.send_json({"error": "分享链接要以 https:// 开头（游戏内分享复制的官方链接）"}, 400)
                image, image_is_url = "", 0
                img_url = str(d.get("image_url", "")).strip()[:500]
                img_data = str(d.get("image_data", "") or "")
                if img_data:
                    m = re.match(r"data:image/(png|jpeg|webp|gif);base64,(.+)$", img_data, re.S)
                    if not m:
                        return self.send_json({"error": "图片格式只支持 PNG/JPG/WebP/GIF"}, 400)
                    try:
                        raw = base64.b64decode(m.group(2), validate=True)
                    except Exception:
                        return self.send_json({"error": "图片数据损坏，换一张试试"}, 400)
                    if len(raw) > BASE_IMG_MAX:
                        return self.send_json({"error": "图片超过 2MB，压缩一下再传"}, 400)
                    magic = {"png": raw[:4] == b"\x89PNG", "jpeg": raw[:2] == b"\xff\xd8",
                             "gif": raw[:4] == b"GIF8",
                             "webp": raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"}
                    if not magic.get(m.group(1)):
                        return self.send_json({"error": "图片内容与格式对不上，换一张试试"}, 400)
                    ext = "jpg" if m.group(1) == "jpeg" else m.group(1)
                    image = secrets.token_hex(8) + "." + ext
                    os.makedirs(BASE_IMG_DIR, exist_ok=True)
                    with open(os.path.join(BASE_IMG_DIR, image), "wb") as f:
                        f.write(raw)
                elif img_url:
                    if not img_url.startswith("https://"):
                        return self.send_json({"error": "图片 URL 要以 https:// 开头"}, 400)
                    image, image_is_url = img_url, 1
                cur = c.execute(
                    "INSERT INTO bases(title,th,tags,server,link,image,image_is_url,"
                    "submitter_id,submitter_name,copies,is_example,created)"
                    " VALUES(?,?,?,?,?,?,?,?,?,0,0,?)",
                    (title, th, json.dumps(tags, ensure_ascii=False), server, link,
                     image, image_is_url, me["id"],
                     me["display_name"] or me["username"], int(time.time())))
                c.commit()
                row = c.execute("SELECT * FROM bases WHERE id=?", (cur.lastrowid,)).fetchone()
                return self.send_json({"base": base_public(c, row, me)})
            m_base = re.search(r"/api/bases/(\d+)/(copy|like)$", path)
            if m_base:
                if not me:
                    return self.send_json({"error": "未登录"}, 401)
                bid, act = int(m_base.group(1)), m_base.group(2)
                row = c.execute("SELECT * FROM bases WHERE id=?", (bid,)).fetchone()
                if not row:
                    return self.send_json({"error": "阵型不存在"}, 404)
                if act == "copy":
                    c.execute("UPDATE bases SET copies=copies+1 WHERE id=?", (bid,))
                elif c.execute("SELECT 1 FROM base_likes WHERE base_id=? AND user_id=?",
                               (bid, me["id"])).fetchone():
                    c.execute("DELETE FROM base_likes WHERE base_id=? AND user_id=?", (bid, me["id"]))
                else:
                    c.execute("INSERT INTO base_likes(base_id,user_id) VALUES(?,?)", (bid, me["id"]))
                c.commit()
                row = c.execute("SELECT * FROM bases WHERE id=?", (bid,)).fetchone()
                pub = base_public(c, row, me)
                return self.send_json({"ok": True, "copies": pub["copies"],
                                       "likes": pub["likes"], "liked": pub["liked"],
                                       "heat": pub["heat"]})
            if path.endswith("/api/auth/change-password"):
                if not me:
                    return self.send_json({"error": "未登录"}, 401)
                if not check_pw(str(d.get("old_password", "")), me["pw_salt"], me["pw_hash"]):
                    return self.send_json({"error": "原密码不对"}, 400)
                npw = str(d.get("new_password", ""))
                if len(npw) < 6:
                    return self.send_json({"error": "新密码至少6位"}, 400)
                salt, dk = hash_pw(npw)
                c.execute("UPDATE users SET pw_salt=?, pw_hash=? WHERE id=?", (salt, dk, me["id"]))
                c.commit()
                return self.send_json({"ok": True})
            if path.endswith("/api/league/signup"):
                if not me:
                    return self.send_json({"error": "请先登录再报名"}, 401)
                clan_id = d.get("clan_id") or me["clan_id"]
                if not clan_id:
                    return self.send_json({"error": "你还没有被分配部落，先找盟主分配"}, 400)
                my_role = role_in_clan(c, me, clan_id)
                if me["role"] != "alliance_leader" and not my_role:
                    return self.send_json({"error": "只能报名自己所属部落的联赛"}, 403)
                clan_id = int(clan_id)
                clan_row = c.execute("SELECT name FROM clans WHERE id=?", (clan_id,)).fetchone()
                if not clan_row:
                    return self.send_json({"error": "部落不存在"}, 404)
                now = time.localtime()
                year, month = now.tm_year, now.tm_mon
                if now.tm_mday > 7:
                    month += 1
                    if month > 12:
                        month, year = 1, year + 1
                year = int(d.get("year") or year); month = int(d.get("month") or month)
                row = c.execute("SELECT id FROM seasons WHERE year=? AND month=? AND clan_id=?",
                                (year, month, clan_id)).fetchone()
                if row:
                    season_id = row[0]
                else:
                    season_id = c.execute("INSERT INTO seasons(year,month,clan_id) VALUES(?,?,?)",
                                          (year, month, clan_id)).lastrowid
                name = me["display_name"] or me["username"]
                plain = name.replace("✨", "")
                exist = None
                for m in c.execute("SELECT * FROM members WHERE season_id=?", (season_id,)):
                    if m["name"].replace("✨", "") == plain:
                        exist = m; break
                cancel = bool(d.get("cancel"))
                if cancel:
                    if exist:
                        c.execute("DELETE FROM members WHERE id=?", (exist["id"],))
                    c.commit()
                    cnt = c.execute("SELECT COUNT(*) FROM members WHERE season_id=? AND status='已报名'",
                                    (season_id,)).fetchone()[0]
                    return self.send_json({"ok": True, "signed": False, "year": year, "month": month,
                                           "count": cnt, "clan_id": clan_id, "clan": clan_row["name"]})
                role_cn = ROLE_CN.get(my_role or me["role"], "成员")
                if role_cn == "联盟盟主":
                    role_cn = "首领"
                already = bool(exist and exist["status"] == "已报名")
                if exist:
                    c.execute("UPDATE members SET status='已报名', role=? WHERE id=?", (role_cn, exist["id"]))
                else:
                    c.execute("INSERT INTO members(season_id,name,level,role,status,signup_text,note)"
                              " VALUES(?,?,NULL,?,'已报名','一键报名','')", (season_id, name, role_cn))
                c.commit()
                cnt = c.execute("SELECT COUNT(*) FROM members WHERE season_id=? AND status='已报名'",
                                (season_id,)).fetchone()[0]
                return self.send_json({"ok": True, "signed": True, "already": already,
                                       "year": year, "month": month, "count": cnt,
                                       "clan_id": clan_id, "clan": clan_row["name"]})
            if path.endswith("/api/clans"):
                if not me or me["role"] != "alliance_leader":
                    return self.send_json({"error": "只有联盟盟主可以新建部落"}, 403)
                name = str(d.get("name", "")).strip()
                if not name:
                    return self.send_json({"error": "部落名称不能为空"}, 400)
                try:
                    cur = c.execute("INSERT INTO clans(name,tag,created) VALUES(?,?,?)",
                                    (name, str(d.get("tag", ""))[:20], int(time.time())))
                    c.commit()
                except sqlite3.IntegrityError:
                    return self.send_json({"error": "已有同名部落"}, 409)
                return self.send_json({"id": cur.lastrowid})
            if path.endswith("/api/village/import"):
                if not me and not self.legacy_admin():
                    return self.send_json({"error": "请先登录再导入村庄数据"}, 401)
                data = d.get("data") or {}
                if not isinstance(data, dict) or "buildings" not in data:
                    return self.send_json({"error": "JSON 缺少 buildings 字段，请粘贴完整的游戏数据导出"}, 400)
                tag = str(data.get("tag", ""))[:20]
                ts = int(data.get("timestamp") or time.time())
                uid = me["id"] if me else None
                c.execute("DELETE FROM snapshots WHERE tag=? AND ts=? AND user_id IS ?",
                          (tag, ts, uid))
                cur = c.execute(
                    "INSERT INTO snapshots(tag,ts,data,created,user_id) VALUES(?,?,?,?,?)",
                    (tag, ts, json.dumps(data, ensure_ascii=False), int(time.time()), uid))
                if me and tag and not me["player_tag"]:
                    c.execute("UPDATE users SET player_tag=? WHERE id=?", (tag, uid))
                c.commit()
                return self.send_json({"id": cur.lastrowid, "tag": tag, "ts": ts})
            if path.endswith("/api/seasons"):
                clan_id = d.get("clan_id")
                if not clan_id:
                    r = c.execute("SELECT id FROM clans WHERE name=?", (CLAN,)).fetchone()
                    clan_id = r[0] if r else None
                if not self.legacy_admin() and not can_manage_league(c, me, clan_id):
                    return self.send_json({"error": "没有权限管理该部落的联赛"}, 403)
                try:
                    cur = c.execute("INSERT INTO seasons(year,month,clan_id) VALUES(?,?,?)",
                                    (d["year"], d["month"], clan_id))
                    sid = cur.lastrowid
                    if d.get("copy_from"):
                        c.execute("""INSERT INTO members(season_id,name,level,role,status,signup_text,note)
                            SELECT ?,name,level,role,'待确认','','' FROM members WHERE season_id=?""",
                            (sid, d["copy_from"]))
                    c.commit()
                except sqlite3.IntegrityError:
                    return self.send_json({"error": "该部落该月份已存在"}, 409)
                return self.send_json({"id": sid})
            if path.endswith("/api/members"):
                season = c.execute("SELECT * FROM seasons WHERE id=?",
                                   (d.get("season_id"),)).fetchone()
                if not season:
                    return self.send_json({"error": "联赛月份不存在"}, 404)
                if not self.legacy_admin() and not can_manage_league(c, me, season["clan_id"]):
                    return self.send_json({"error": "没有权限管理该部落的联赛报名"}, 403)
                if c.execute("SELECT 1 FROM members WHERE season_id=? AND name=?",
                             (d["season_id"], d["name"])).fetchone():
                    return self.send_json({"error": "本月已有同名成员，已按名字去重"}, 409)
                cur = c.execute("""INSERT INTO members(season_id,name,level,role,status,signup_text,note)
                    VALUES(?,?,?,?,?,?,?)""",
                    (d["season_id"], d["name"], d.get("level"), d.get("role", "成员"),
                     d.get("status", "已报名"), d.get("signup_text", ""), d.get("note", "")))
                c.commit()
                return self.send_json({"id": cur.lastrowid})
            return self.send_json({"error": "not found"}, 404)
        finally:
            c.close()

    # ---------- PUT ----------
    def do_PUT(self):
        path = urlparse(self.path).path.rstrip("/")
        try:
            d = self.body_json()
        except Exception:
            return self.send_json({"error": "请求格式错误"}, 400)
        c = db()
        try:
            me = self.session_user(c)
            if path.endswith("/api/site-settings"):
                if not me:
                    return self.send_json({"error": "未登录"}, 401)
                if me["role"] != "alliance_leader":
                    return self.send_json({"error": "只有联盟盟主可以修改注册开关"}, 403)
                if "registration_open" not in d:
                    return self.send_json({"error": "缺少 registration_open"}, 400)
                val = "1" if d["registration_open"] else "0"
                c.execute("INSERT INTO settings(key,value) VALUES('registration_open',?)"
                          " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (val,))
                c.commit()
                return self.send_json({"ok": True, "registration_open": val == "1"})
            if "/api/clans/" in path:
                cid = int(path.rsplit("/", 1)[-1])
                if not me:
                    return self.send_json({"error": "未登录"}, 401)
                can_edit = me["role"] == "alliance_leader" or \
                    role_in_clan(c, me, cid) == "clan_leader"
                if not can_edit:
                    return self.send_json({"error": "只有联盟盟主和本部落首领可以修改部落资料"}, 403)
                if not c.execute("SELECT 1 FROM clans WHERE id=?", (cid,)).fetchone():
                    return self.send_json({"error": "部落不存在"}, 404)
                text_fields = {"tag": 20, "description": 500, "leader_name": 30,
                               "war_league": 30, "builder_league": 30, "league_min": 30,
                               "location": 30, "language": 30, "join_type": 30,
                               "war_frequency": 20, "friendly_war": 10, "public_war_log": 10}
                int_fields = ["level", "member_count", "member_max", "th_required",
                              "war_wins", "war_streak", "capital_level", "capital_upgrades",
                              "capital_progress", "capital_progress_max", "prosperity"]
                sets, vals = [], []
                if "name" in d:
                    nm = str(d["name"]).strip()
                    if not nm:
                        return self.send_json({"error": "部落名称不能为空"}, 400)
                    sets.append("name=?"); vals.append(nm[:40])
                for k, lim in text_fields.items():
                    if k in d:
                        sets.append(k + "=?"); vals.append(str(d[k]).strip()[:lim])
                for k in int_fields:
                    if k in d:
                        try:
                            v = max(0, int(d[k]))
                        except (TypeError, ValueError):
                            return self.send_json({"error": k + " 必须是数字"}, 400)
                        sets.append(k + "=?"); vals.append(v)
                sets.append("profile_updated_at=?"); vals.append(int(time.time()))
                vals.append(cid)
                try:
                    c.execute("UPDATE clans SET " + ",".join(sets) + " WHERE id=?", vals)
                    c.commit()
                except sqlite3.IntegrityError:
                    return self.send_json({"error": "已有同名部落"}, 409)
                clan = c.execute("SELECT * FROM clans WHERE id=?", (cid,)).fetchone()
                return self.send_json({"ok": True, "clan": dict(clan)})
            if "/api/users/" in path:
                if not me:
                    return self.send_json({"error": "未登录"}, 401)
                uid = int(path.rsplit("/", 1)[-1])
                target = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
                if not target:
                    return self.send_json({"error": "用户不存在"}, 404)
                is_alliance = me["role"] == "alliance_leader"
                target_ms = memberships_of(c, uid)
                shared_mgr = [m["clan_id"] for m in memberships_of(c, me["id"])
                              if m["role"] in ("clan_leader", "co_leader")
                              and any(t["clan_id"] == m["clan_id"] for t in target_ms)]
                is_clan_mgr = bool(shared_mgr)
                if not (is_alliance or is_clan_mgr or me["id"] == uid):
                    return self.send_json({"error": "没有权限修改该成员"}, 403)
                if target["role"] == "alliance_leader" and not is_alliance:
                    return self.send_json({"error": "不能修改联盟盟主"}, 403)
                if "display_name" in d:
                    c.execute("UPDATE users SET display_name=? WHERE id=?",
                              (str(d["display_name"])[:30], uid))
                if "player_tag" in d:
                    c.execute("UPDATE users SET player_tag=? WHERE id=?",
                              (str(d["player_tag"])[:20], uid))
                if is_alliance and target["role"] != "alliance_leader":
                    if "memberships" in d:
                        want = []
                        for item in (d.get("memberships") or []):
                            try:
                                cid = int(item.get("clan_id"))
                            except (TypeError, ValueError, AttributeError):
                                return self.send_json({"error": "部落不合法"}, 400)
                            role = item.get("role") or "member"
                            if role not in ROLE_KEYS[1:]:
                                return self.send_json({"error": "职位不合法"}, 400)
                            if not c.execute("SELECT 1 FROM clans WHERE id=?", (cid,)).fetchone():
                                return self.send_json({"error": "部落不存在"}, 400)
                            if cid not in [w[0] for w in want]:
                                want.append((cid, role))
                        c.execute("DELETE FROM user_clans WHERE user_id=?", (uid,))
                        c.executemany("INSERT INTO user_clans(user_id,clan_id,role)"
                                      " VALUES(?,?,?)", [(uid, cid, role) for cid, role in want])
                        primary = d.get("primary_clan_id")
                        if primary and int(primary) in [w[0] for w in want]:
                            prole = dict(want)[int(primary)]
                            c.execute("UPDATE users SET clan_id=?,role=? WHERE id=?",
                                      (int(primary), prole, uid))
                        sync_primary(c, uid)
                    elif "clan_id" in d or "role" in d:
                        # legacy single-clan assignment keeps old replace semantics
                        cid = d.get("clan_id", target["clan_id"]) or None
                        role = d.get("role", target["role"])
                        if role not in ROLE_KEYS[1:]:
                            return self.send_json({"error": "职位不合法"}, 400)
                        if cid and not c.execute("SELECT 1 FROM clans WHERE id=?", (cid,)).fetchone():
                            return self.send_json({"error": "部落不存在"}, 400)
                        c.execute("DELETE FROM user_clans WHERE user_id=?", (uid,))
                        if cid:
                            c.execute("INSERT INTO user_clans(user_id,clan_id,role)"
                                      " VALUES(?,?,?)", (uid, cid, role))
                            c.execute("UPDATE users SET clan_id=?,role=? WHERE id=?",
                                      (cid, role, uid))
                        else:
                            c.execute("UPDATE users SET clan_id=NULL,role='member' WHERE id=?",
                                      (uid,))
                elif is_clan_mgr and d.get("remove_from_clan") and uid != me["id"]:
                    rid_clan = d.get("remove_clan_id") or shared_mgr[0]
                    if int(rid_clan) not in shared_mgr:
                        return self.send_json({"error": "没有权限管理该部落的成员"}, 403)
                    rid_clan = int(rid_clan)
                    t_role = next((t["role"] for t in target_ms
                                   if t["clan_id"] == rid_clan), None)
                    if t_role == "clan_leader" and role_in_clan(c, me, rid_clan) != "clan_leader":
                        return self.send_json({"error": "副首领不能移出首领"}, 403)
                    c.execute("DELETE FROM user_clans WHERE user_id=? AND clan_id=?",
                              (uid, rid_clan))
                    sync_primary(c, uid)
                c.commit()
                user = c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
                return self.send_json({"user": user_public(c, user)})
            if "/api/members/" in path:
                mid = int(path.rsplit("/", 1)[-1])
                row = c.execute("""SELECT s.clan_id FROM members m JOIN seasons s ON s.id=m.season_id
                                   WHERE m.id=?""", (mid,)).fetchone()
                if not row:
                    return self.send_json({"error": "成员不存在"}, 404)
                if not self.legacy_admin() and not can_manage_league(c, me, row["clan_id"]):
                    return self.send_json({"error": "没有权限管理该部落的联赛报名"}, 403)
                if set(d) == {"status"}:
                    c.execute("UPDATE members SET status=? WHERE id=?", (d["status"], mid))
                else:
                    c.execute("""UPDATE members SET name=?,level=?,role=?,status=?,signup_text=?,note=?
                        WHERE id=?""", (d["name"], d.get("level"), d["role"], d["status"],
                                        d.get("signup_text", ""), d.get("note", ""), mid))
                c.commit()
                return self.send_json({"ok": True})
            return self.send_json({"error": "not found"}, 404)
        finally:
            c.close()

    # ---------- DELETE ----------
    def do_DELETE(self):
        path = urlparse(self.path).path.rstrip("/")
        c = db()
        try:
            me = self.session_user(c)
            rid = path.rsplit("/", 1)[-1]
            if "/api/bases/" in path:
                if not me:
                    return self.send_json({"error": "未登录"}, 401)
                row = c.execute("SELECT * FROM bases WHERE id=?", (rid,)).fetchone()
                if not row:
                    return self.send_json({"error": "阵型不存在"}, 404)
                if not (me["id"] == row["submitter_id"]
                        or me["role"] == "alliance_leader"
                        or any(m["role"] in ("clan_leader", "co_leader")
                               for m in memberships_of(c, me["id"]))):
                    return self.send_json({"error": "只能删除自己提交的阵型（盟主/首领/副首领可删任意）"}, 403)
                c.execute("DELETE FROM base_likes WHERE base_id=?", (rid,))
                c.execute("DELETE FROM bases WHERE id=?", (rid,))
                c.commit()
                if row["image"] and not row["image_is_url"]:
                    try:
                        os.remove(os.path.join(BASE_IMG_DIR, os.path.basename(row["image"])))
                    except OSError:
                        pass
                return self.send_json({"ok": True})
            if "/api/clans/" in path:
                if not me or me["role"] != "alliance_leader":
                    return self.send_json({"error": "只有联盟盟主可以删除部落"}, 403)
                affected = [r[0] for r in c.execute(
                    "SELECT user_id FROM user_clans WHERE clan_id=?", (rid,))]
                affected += [r[0] for r in c.execute(
                    "SELECT id FROM users WHERE clan_id=? AND role!='alliance_leader'", (rid,))]
                c.execute("DELETE FROM user_clans WHERE clan_id=?", (rid,))
                c.execute("UPDATE users SET clan_id=NULL WHERE clan_id=?", (rid,))
                c.execute("UPDATE seasons SET clan_id=NULL WHERE clan_id=?", (rid,))
                c.execute("DELETE FROM clans WHERE id=?", (rid,))
                for auid in set(affected):
                    sync_primary(c, auid)
                c.commit()
                return self.send_json({"ok": True})
            if "/api/seasons/" in path:
                season = c.execute("SELECT * FROM seasons WHERE id=?", (rid,)).fetchone()
                if not season:
                    return self.send_json({"error": "联赛月份不存在"}, 404)
                if not self.legacy_admin() and not can_manage_league(c, me, season["clan_id"]):
                    return self.send_json({"error": "没有权限管理该部落的联赛"}, 403)
                c.execute("DELETE FROM members WHERE season_id=?", (rid,))
                c.execute("DELETE FROM seasons WHERE id=?", (rid,))
                c.commit()
                return self.send_json({"ok": True})
            if "/api/members/" in path:
                row = c.execute("""SELECT s.clan_id FROM members m JOIN seasons s ON s.id=m.season_id
                                   WHERE m.id=?""", (rid,)).fetchone()
                if not row:
                    return self.send_json({"error": "成员不存在"}, 404)
                if not self.legacy_admin() and not can_manage_league(c, me, row["clan_id"]):
                    return self.send_json({"error": "没有权限管理该部落的联赛报名"}, 403)
                c.execute("DELETE FROM members WHERE id=?", (rid,))
                c.commit()
                return self.send_json({"ok": True})
            return self.send_json({"error": "not found"}, 404)
        finally:
            c.close()

if __name__ == "__main__":
    init()
    port = int(os.environ.get("PORT", "8081"))
    ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
