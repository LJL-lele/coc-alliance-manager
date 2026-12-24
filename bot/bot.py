#!/usr/bin/env python3
"""部落冲突联盟 QQ 官方机器人：升级完成提醒 / 工人闲置提醒 / 联赛报名提醒。

接入方式：QQ 开放平台官方机器人（q.qq.com），WebSocket 长连接收事件，
REST API 发消息。纯标准库实现（含手写 WebSocket 客户端），无第三方依赖。

未配置 AppID/AppSecret 时安静等待并定期打日志，不崩溃、不连 QQ。
配置：同目录 config.json（权限 600），见 config.example.json。
数据：只读联盟网站的 league.db；绑定与提醒去重状态存 bot.db。
"""
import base64
import hashlib
import json
import os
import re
import socket
import sqlite3
import ssl
import struct
import sys
import threading
import time
import urllib.request
import urllib.parse
import urllib.error
import html as _html
from datetime import datetime, timedelta

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE, "config.json")
BOT_DB = os.path.join(BASE, "bot.db")

DEFAULTS = {
    "appid": "",
    "secret": "",
    "api_base": "https://api.sgroup.qq.com",
    "league_db": "/opt/coc-league/league.db",
    "app_py": "/opt/coc-league/app.py",
    "strategies_json": "/opt/coc-league/strategies.json",
    "site_url": "https://your-server.example.com/coc/",
    "scan_interval_sec": 60,
    "quiet_start": 23,          # 夜间免打扰开始（时）
    "quiet_end": 8,             # 夜间免打扰结束（时），攒到此时合并发送
    "idle_remind": True,        # 工人闲置提醒开关
    "idle_hours": 12,           # 数据超过此小时未更新且有工人空闲才提醒
    "league_remind_day": 25,    # 每月几号发下月联赛报名提醒
    "league_remind_hour": 20,
    "proactive_daily_cap_per_group": 30,  # 每群每天主动消息上限（自保，防超平台额度）
    # AI 聊天（OpenAI 兼容接口，默认 DeepSeek；填 ai_api_key 后启用）
    "ai_enabled": True,
    "ai_base_url": "https://api.deepseek.com",
    "ai_api_key": "",
    "ai_model": "deepseek-chat",
    "ai_max_tokens": 500,
    "ai_daily_limit_per_user": 30,   # 每人每天 AI 回复上限
    "ai_daily_limit_global": 500,    # 全局每天 AI 回复上限
    "ai_timeout_sec": 30,
    "ai_history_rounds": 6,          # 每群保留最近几轮对话
    "ai_search_enabled": True,       # AI 联网搜索（工具调用+关键词预搜索）
    "ai_search_max": 2,              # 单次对话最多搜索次数
    "ai_search_timeout_sec": 8,
}

ITEM_KEYS = ["buildings", "traps", "heroes", "units", "siege_machines", "spells",
             "pets", "equipment", "helpers", "guardians",
             "buildings2", "traps2", "units2", "heroes2"]


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


def load_config():
    cfg = dict(DEFAULTS)
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg.update(json.load(f))
    except FileNotFoundError:
        pass
    except Exception as e:
        log("config.json 读取失败:", e)
    return cfg


# ---------- 游戏 ID 中文名（从网站 app.py 的 GD 表解析） ----------
_names = None


def item_name(cfg, data_id):
    global _names
    if _names is None:
        _names = {}
        try:
            src = open(cfg["app_py"], encoding="utf-8").read()
            m = re.search(r"const GD=(\{.*?\});", src, re.S)
            if m:
                gd = json.loads(m.group(1))
                _names = {k: v[0] for k, v in gd.items()}
        except Exception as e:
            log("解析 ID 名称表失败:", e)
    return _names.get(str(data_id), f"ID {data_id}")


# ---------- bot.db：绑定 / 去重 / 计数 ----------
def bot_db():
    c = sqlite3.connect(BOT_DB)
    c.row_factory = sqlite3.Row
    c.executescript("""
    CREATE TABLE IF NOT EXISTS bindings(
      member_openid TEXT PRIMARY KEY, group_openid TEXT, user_id INTEGER,
      username TEXT, bound_at INTEGER);
    CREATE TABLE IF NOT EXISTS reminded(
      key TEXT PRIMARY KEY, sent_at INTEGER);
    CREATE TABLE IF NOT EXISTS groups(
      group_openid TEXT PRIMARY KEY, seen_at INTEGER);
    CREATE TABLE IF NOT EXISTS send_counter(
      group_openid TEXT, day TEXT, n INTEGER, PRIMARY KEY(group_openid, day));
    CREATE TABLE IF NOT EXISTS ai_usage(
      member_openid TEXT, day TEXT, n INTEGER, PRIMARY KEY(member_openid, day));
    """)
    try:  # 防冒绑兜底：一个网站账号只能绑一个 QQ（已有重复数据时不强建）
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_bindings_user"
                  " ON bindings(user_id)")
        c.commit()
    except Exception:
        c.rollback()
    return c


def league_db(cfg):
    c = sqlite3.connect(f"file:{cfg['league_db']}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    return c


# ---------- 村庄数据 ----------
def latest_snapshot(cfg, user_id):
    c = league_db(cfg)
    try:
        row = c.execute(
            "SELECT data FROM snapshots WHERE user_id=? ORDER BY ts DESC LIMIT 1",
            (user_id,)).fetchone()
        return json.loads(row["data"]) if row else None
    finally:
        c.close()


def upgrading_items(data):
    """返回 [(data_id, lvl, finish_ts)]，finish = timestamp + timer。"""
    ts = data.get("timestamp") or 0
    out = []
    for key in ITEM_KEYS:
        for it in data.get(key) or []:
            if it.get("timer"):
                out.append((it.get("data"), it.get("lvl"), ts + it["timer"]))
    return out


def builder_status(data):
    """(工人总数, 忙碌数) 主世界粗估：建筑工人小屋数 + 1；忙碌=主世界建筑升级数。"""
    huts = sum((b.get("cnt") or 1) for b in data.get("buildings") or []
               if str(b.get("data")) in ("1000015", "1000064"))
    busy = sum(1 for b in data.get("buildings") or [] if b.get("timer"))
    return max(huts + 1, busy), busy


def fmt_remain(sec):
    sec = int(sec)
    if sec <= 0:
        return "已完成"
    d, sec = divmod(sec, 86400)
    h, sec = divmod(sec, 3600)
    m = sec // 60
    if d:
        return f"{d}天{h}小时"
    if h:
        return f"{h}小时{m}分"
    return f"{m}分钟"


# ---------- QQ 官方 API ----------
class QQApi:
    def __init__(self, cfg):
        self.cfg = cfg
        self.token = None
        self.token_exp = 0
        self.lock = threading.Lock()

    def _http(self, url, payload=None, headers=None, method=None):
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(url, data=data, method=method or ("POST" if data else "GET"))
        req.add_header("Content-Type", "application/json")
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode() or "{}")

    def access_token(self):
        with self.lock:
            if self.token and time.time() < self.token_exp - 60:
                return self.token
            d = self._http("https://bots.qq.com/app/getAppAccessToken",
                           {"appId": self.cfg["appid"], "clientSecret": self.cfg["secret"]})
            self.token = d["access_token"]
            self.token_exp = time.time() + int(d.get("expires_in", 7200))
            return self.token

    def auth_headers(self):
        return {"Authorization": f"QQBot {self.access_token()}",
                "X-Union-Appid": str(self.cfg["appid"])}

    def gateway_url(self):
        d = self._http(self.cfg["api_base"] + "/gateway/bot", headers=self.auth_headers())
        return d["url"]

    def send_group(self, group_openid, content, msg_id=None, markdown=False):
        """发群消息。markdown=True 时 msg_type=2（@成员需要）；失败自动降级纯文本。"""
        payload = {"msg_type": 2 if markdown else 0}
        if markdown:
            payload["markdown"] = {"content": content}
        else:
            payload["content"] = content
        if msg_id:
            payload["msg_id"] = msg_id
            payload["msg_seq"] = int(time.time() * 1000) % 100000
        url = f"{self.cfg['api_base']}/v2/groups/{group_openid}/messages"
        try:
            return self._http(url, payload, self.auth_headers())
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="ignore")
            if markdown:  # markdown 未开通等情况降级纯文本，去掉 @ 标签
                plain = re.sub(r'<qqbot-at-user id="[^"]*"\s*/>', "", content).strip()
                log("markdown 发送失败，降级纯文本:", e.code, body[:200])
                return self.send_group(group_openid, plain, msg_id, markdown=False)
            raise RuntimeError(f"send_group HTTP {e.code}: {body[:300]}")


def at(member_openid):
    return f'<qqbot-at-user id="{member_openid}" />'


# ---------- 手写 WebSocket 客户端（标准库） ----------
class WSClient:
    def __init__(self, url):
        m = re.match(r"wss://([^/]+)(/.*)?$", url)
        self.host, self.path = m.group(1), m.group(2) or "/"
        self.sock = None
        self.buf = b""

    def connect(self):
        raw = socket.create_connection((self.host, 443), timeout=20)
        self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=self.host)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET {self.path} HTTP/1.1\r\nHost: {self.host}\r\n"
               "Upgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        self.sock.sendall(req.encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("WS 握手被关闭")
            resp += chunk
        if b" 101" not in resp.split(b"\r\n")[0]:
            raise ConnectionError("WS 握手失败: " + resp[:200].decode(errors="ignore"))
        self.buf = resp.split(b"\r\n\r\n", 1)[1]
        self.sock.settimeout(90)

    def send_text(self, text):
        data = text.encode()
        mask = os.urandom(4)
        head = bytearray([0x81])
        n = len(data)
        if n < 126:
            head.append(0x80 | n)
        elif n < 65536:
            head.append(0x80 | 126)
            head += struct.pack(">H", n)
        else:
            head.append(0x80 | 127)
            head += struct.pack(">Q", n)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.sock.sendall(bytes(head) + mask + masked)

    def _read(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("WS 连接关闭")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def recv_text(self):
        """返回一条完整文本消息；自动回 pong。"""
        payload = b""
        while True:
            b0, b1 = self._read(2)
            fin, op = b0 & 0x80, b0 & 0x0F
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            if b1 & 0x80:
                mask = self._read(4)
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(self._read(n)))
            else:
                data = self._read(n)
            if op == 9:      # ping -> pong
                self._send_frame(0x8A, data)
                continue
            if op == 8:
                raise ConnectionError("WS 被服务端关闭")
            payload += data
            if fin:
                return payload.decode(errors="ignore")

    def _send_frame(self, first, data):
        mask = os.urandom(4)
        head = bytes([first, 0x80 | len(data)]) if len(data) < 126 else \
            bytes([first, 0x80 | 126]) + struct.pack(">H", len(data))
        self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


# ---------- 指令处理 ----------
HELP = ("⚔️ 部落冲突联盟机器人指令（@我 发送）：\n"
        "绑定 游戏名 —— 绑定网站账号（自己注册的/盟主建的都行，游戏名=网站用户名）\n"
        "绑定 #玩家标签 —— 也可以用标签绑定，如 绑定 #ABC123XYZ\n"
        "解绑 —— 解除绑定（换绑其他账号前先解绑）\n"
        "我的升级 —— 查看正在升级的项目和剩余时间\n"
        "联赛 —— 查看各部落下月联赛报名情况\n"
        "流派 —— 查看你大本营等级的流派推荐（流派 17 查17本）\n"
        "部落 —— 查看你所属部落资料（可多部落；部落 部落名 查指定部落）\n"
        "联盟 —— 查看联盟总览（几个部落/各部落成员与联赛报名）\n"
        "查 游戏名 —— 查任意成员：部落职位/是否导入数据/大本营/升级/联赛报名\n"
        "帮助 —— 显示本说明\n"
        "绑定后，建筑/英雄等升级完成时我会在群里 @你提醒。\n"
        "村庄 JSON 导入教程在网站「我的村庄」页，配图分步说明。\n"
        "也可以直接 @我 聊天，问攻略、阵型、升级顺序都行。")


def parse_command(content):
    """去掉 @机器人 前缀，返回 (指令, 参数)。"""
    text = re.sub(r"<@[^>]+>", "", content or "").strip()
    text = re.sub(r"^\S*机器人[:：\s]*", "", text).strip()
    m = re.match(r"^(绑定|解绑|我的升级|升级|联赛|报名|流派推荐|流派|部落资料|部落|联盟情况|联盟|查询|查|帮助|help)\s*(.*)$", text, re.I)
    if not m:
        return None, text
    return m.group(1).lower(), m.group(2).strip()


def next_league_ym(now=None):
    now = now or datetime.now()
    y, m = now.year, now.month
    if now.day > 7:
        m += 1
        if m > 12:
            m, y = 1, y + 1
    return y, m


def user_memberships(lc, user_id):
    """用户所有部落任职 [{clan_id,clan_name,role}];兼容未迁移旧库。"""
    try:
        rows = lc.execute(
            "SELECT uc.clan_id, uc.role, cl.name AS clan_name FROM user_clans uc"
            " JOIN clans cl ON cl.id=uc.clan_id WHERE uc.user_id=?"
            " ORDER BY uc.clan_id", (user_id,)).fetchall()
        out = [dict(r) for r in rows]
    except Exception:
        out = []
    if not out:
        u = lc.execute("SELECT u.clan_id, u.role, cl.name AS clan_name FROM users u"
                       " LEFT JOIN clans cl ON cl.id=u.clan_id WHERE u.id=?",
                       (user_id,)).fetchone()
        if u and u["clan_id"] and u["role"] != "alliance_leader":
            out = [{"clan_id": u["clan_id"], "role": u["role"],
                    "clan_name": u["clan_name"]}]
    return out


def league_status_text(cfg):
    y, m = next_league_ym()
    c = league_db(cfg)
    try:
        clans = c.execute("SELECT id,name FROM clans ORDER BY id").fetchall()
        lines = [f"⚔️ {y}年{m}月联赛报名（按部落）："]
        for clan in clans:
            rows = c.execute(
                """SELECT mb.name FROM members mb JOIN seasons s ON s.id=mb.season_id
                   WHERE s.year=? AND s.month=? AND s.clan_id=? AND mb.status='已报名'
                   ORDER BY mb.level DESC""",
                (y, m, clan["id"])).fetchall()
            names = [r["name"] for r in rows]
            lines.append(f"· {clan['name']} 已报名 {len(names)} 人"
                         + (f"：{'、'.join(names)}" if names else "")
                         + f"（距15人还差 {max(0, 15-len(names))}）")
        if not clans:
            lines.append("暂无部落")
    finally:
        c.close()
    lines.append(f"登录网站一键报名（多部落可选报名部落）：{cfg['site_url']}")
    return "\n".join(lines)



def clan_text(cfg, member_openid, arg=""):
    """部落资料摘要：优先提问者绑定账号所属部落，其次按名称查，默认今朝Ace。"""
    c = league_db(cfg)
    try:
        cols = [r[1] for r in c.execute("PRAGMA table_info(clans)")]
        if "level" not in cols:
            return "部落资料还没录入，去网站「我的部落」看看：" + cfg["site_url"]
        clans = []
        bc = bot_db()
        try:
            bind = bc.execute("SELECT user_id FROM bindings WHERE member_openid=?",
                              (member_openid,)).fetchone()
        finally:
            bc.close()
        if arg:
            row = c.execute("SELECT * FROM clans WHERE name LIKE ?",
                            ("%" + arg + "%",)).fetchone()
            clans = [row] if row else []
        elif bind:
            for ms in user_memberships(c, bind["user_id"]):
                row = c.execute("SELECT * FROM clans WHERE id=?",
                                (ms["clan_id"],)).fetchone()
                if row:
                    clans.append(row)
        if not clans:
            row = c.execute("SELECT * FROM clans ORDER BY id LIMIT 1").fetchone()
            clans = [row] if row else []
    finally:
        c.close()
    if not clans:
        return "还没录入部落资料，去网站看看：" + cfg["site_url"]
    if len(clans) > 1:
        parts = []
        for clan in clans:
            g = lambda k, clan=clan: clan[k] if k in clan.keys() else None
            parts.append(
                f"🛡️ {clan['name']} {g('tag') or ''} · {g('level') or '-'}级"
                f"｜联赛{g('war_league') or '未填'}"
                f"｜成员{g('member_count') or '-'}/{g('member_max') or 50}"
                f"｜首领{g('leader_name') or '未填'}")
        parts.append("你同时在以上部落任职，完整资料看网站「我的部落」：" + cfg["site_url"])
        return "\n".join(parts)
    clan = clans[0]
    g = lambda k: clan[k] if k in clan.keys() else None
    lines = [f"🛡️ {clan['name']} {g('tag') or ''} · {g('level') or '-'}级部落"]
    lines.append(f"部落对战联赛：{g('war_league') or '未填'}｜成员 "
                 f"{g('member_count') or '-'}/{g('member_max') or 50}｜首领 {g('leader_name') or '未填'}")
    lines.append(f"对战胜利 {g('war_wins') or 0}｜连胜 {g('war_streak') or 0}｜"
                 f"都城 {g('capital_level') or '-'}级｜{g('join_type') or ''}"
                 f"（{g('th_required') or '-'}本起）")
    if g("description"):
        lines.append("简介：" + g("description"))
    lines.append("完整资料看网站「我的部落」：" + cfg["site_url"])
    return "\n".join(lines)


def alliance_overview_text(cfg):
    """联盟总览：实时查询部落数、各部落资料/账号数/联赛报名人数。"""
    y, m = next_league_ym()
    c = league_db(cfg)
    try:
        cols = {r[1] for r in c.execute("PRAGMA table_info(clans)")}
        season_cols = {r[1] for r in c.execute("PRAGMA table_info(seasons)")}
        clans = c.execute("SELECT * FROM clans ORDER BY id").fetchall()
        total_users = c.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        lines = [f"🏰 今朝联盟总览：共 {len(clans)} 个部落，网站账号 {total_users} 个"]
        for clan in clans:
            g = lambda k, clan=clan: clan[k] if k in cols else None
            try:
                accounts = c.execute(
                    "SELECT COUNT(DISTINCT user_id) FROM user_clans WHERE clan_id=?",
                    (clan["id"],)).fetchone()[0]
                if not accounts:
                    raise ValueError
            except Exception:
                accounts = c.execute("SELECT COUNT(*) FROM users WHERE clan_id=?",
                                     (clan["id"],)).fetchone()[0]
            leader = g("leader_name")
            if not leader:
                try:
                    row = c.execute(
                        "SELECT u.display_name, u.username FROM user_clans uc"
                        " JOIN users u ON u.id=uc.user_id"
                        " WHERE uc.clan_id=? AND uc.role='clan_leader'"
                        " ORDER BY u.id LIMIT 1", (clan["id"],)).fetchone()
                except Exception:
                    row = None
                if not row:
                    row = c.execute(
                        "SELECT display_name, username FROM users "
                        "WHERE clan_id=? AND role='clan_leader' ORDER BY id LIMIT 1",
                        (clan["id"],)).fetchone()
                leader = (row["display_name"] or row["username"]) if row else None
            if "clan_id" in season_cols:
                signed = c.execute(
                    """SELECT COUNT(*) FROM members mb JOIN seasons s ON s.id=mb.season_id
                       WHERE s.year=? AND s.month=? AND s.clan_id=? AND mb.status='已报名'""",
                    (y, m, clan["id"])).fetchone()[0]
            else:
                signed = 0
            head = f"· {clan['name']}"
            if g("tag"):
                head += f" {g('tag')}"
            if g("level"):
                head += f" · {g('level')}级"
            parts = [head]
            if g("war_league"):
                parts.append(f"联赛{g('war_league')}")
            if leader:
                parts.append(f"首领{leader}")
            if g("member_count"):
                parts.append(f"游戏成员{g('member_count')}/{g('member_max') or 50}")
            parts.append(f"网站账号{accounts}个")
            parts.append(f"{y}年{m}月联赛报名{signed}人")
            lines.append("｜".join(parts))
    finally:
        c.close()
    if len(clans) == 0:
        lines.append("还没录入部落，去网站看看：" + cfg["site_url"])
    else:
        lines.append("详情看联盟网站：" + cfg["site_url"])
    return "\n".join(lines)


# ---------- 查任意成员 / 导入统计（AI 上下文 + 「查」指令） ----------
_GENERIC_NAMES = {"村庄", "成员", "部落", "联盟", "联赛", "数据", "导入", "升级",
                  "工人", "首领", "长老", "游戏", "账号", "机器人", "今朝",
                  "开心", "永恒", "流派", "阵型", "攻略", "帮助", "绑定"}


def _clean_name(s):
    """名字规范化：只留中英数字并小写，去掉 ✨⚡ 等符号和空格。"""
    return re.sub(r"[^0-9a-z一-鿿]", "", (s or "").lower())


def _bound_user_ids():
    try:
        c = bot_db()
        try:
            return {r[0] for r in c.execute(
                "SELECT user_id FROM bindings WHERE user_id IS NOT NULL")}
        finally:
            c.close()
    except Exception:
        return set()


def _user_select(lc):
    cols = {r[1] for r in lc.execute("PRAGMA table_info(users)")}
    return "id,username,display_name,role" + \
        (",player_tag" if "player_tag" in cols else ",'' AS player_tag")


def member_summary_text(cfg, lc, user, bound_ids=None):
    """单个成员公开摘要：部落职位/导入状态/大本营/升级/工人/联赛/绑定。"""
    if bound_ids is None:
        bound_ids = _bound_user_ids()
    name = user["display_name"] or user["username"]
    head = f"· {name}"
    if user["username"] != name:
        head += f"（用户名{user['username']}）"
    if user["role"] == "alliance_leader":
        where = "联盟盟主"
        ms = []
    else:
        ms = user_memberships(lc, user["id"])
        where = "；".join(f"{x['clan_name']}·{ROLE_CN.get(x['role'], x['role'])}"
                          for x in ms) if ms else "尚未分配部落"
    parts = [head + "：" + where]
    # 最新快照（导入状态）
    snap_cols = {r[1] for r in lc.execute("PRAGMA table_info(snapshots)")}
    created_sel = ",created" if "created" in snap_cols else ",NULL AS created"
    snap = lc.execute(
        f"SELECT tag,ts,data{created_sel} FROM snapshots WHERE user_id=?"
        " ORDER BY ts DESC LIMIT 1", (user["id"],)).fetchone()
    tag = normalize_tag(user["player_tag"] or "")
    if snap:
        try:
            data = json.loads(snap["data"])
        except Exception:
            data = {}
        tag = tag or normalize_tag(snap["tag"] or data.get("tag") or "")
        th = next((x.get("lvl") for x in data.get("buildings") or []
                   if str(x.get("data")) == "1000001"), None)
        imported_at = snap["created"] or snap["ts"]
        seg = f"已导入数据（最近导入{datetime.fromtimestamp(imported_at):%m-%d %H:%M}"
        if snap["ts"] and abs((snap["created"] or snap["ts"]) - snap["ts"]) > 600:
            seg += f"，数据导出{datetime.fromtimestamp(snap['ts']):%m-%d %H:%M}"
        seg += f"，{th}本）" if th else "）"
        parts.append(seg)
        now = time.time()
        ups = sorted((u for u in upgrading_items(data) if u[2] > now),
                     key=lambda x: x[2])
        if ups:
            did, lvl, fin = ups[0]
            parts.append(f"升级中{len(ups)}项，最快{item_name(cfg, did)}→{lvl}级"
                         f"剩{fmt_remain(fin - now)}完成")
        else:
            parts.append("当前无升级中项目")
        # 建筑工人：小屋数（含 B.O.B 小屋）为容量，建筑/陷阱/英雄/守护者队列忙碌
        total = sum((b.get("cnt") or 1) for b in data.get("buildings") or []
                    if str(b.get("data")) in ("1000015", "1000064"))
        ts0 = data.get("timestamp") or 0
        busy = sum(1 for key in ("buildings", "traps", "heroes", "guardians")
                   for it in data.get(key) or []
                   if it.get("timer") and ts0 + it["timer"] > now)
        total = max(total, busy)
        if total:
            parts.append(f"建筑工人空闲{total - busy}/{total}")
    else:
        parts.append("未导入村庄数据（大本营未知）")
    if tag:
        parts.append(f"标签{tag}")
    # 下月联赛报名（按所属部落）
    if ms:
        y, m = next_league_ym()
        # 联赛名单名只去 ✨/空格，保留 ⚡ 等区分同名小号（乐之城 vs 乐之城⚡⚡⚡）
        lclean = lambda s: re.sub(r"[✨\s]", "", s or "")
        names = {lclean(user["username"]), lclean(name)}
        stats = []
        for x in ms:
            status = None
            for r in lc.execute(
                    """SELECT mb.name,mb.status FROM members mb
                       JOIN seasons s ON s.id=mb.season_id
                       WHERE s.year=? AND s.month=? AND s.clan_id=?""",
                    (y, m, x["clan_id"])):
                if lclean(r["name"]) in names:
                    status = r["status"]
                    break
            stats.append(f"{x['clan_name']}{status or '未报名'}")
        parts.append(f"{y}年{m}月联赛：" + "；".join(stats))
    parts.append("已绑定QQ" if user["id"] in bound_ids else "未绑定QQ")
    return "｜".join(parts)


def find_members_in_text(cfg, text, limit=3):
    """从自然语言问题里匹配成员名（用户名/显示名/标签），返回 user dict 列表。
    长名优先且不重叠（如「乐之城小号」不误报「乐之城」），部落名内嵌的名字不算。"""
    cleaned = _clean_name(text)
    if len(cleaned) < 2:
        return []
    upper = (text or "").upper()
    lc = league_db(cfg)
    try:
        users = [dict(r) for r in lc.execute(
            f"SELECT {_user_select(lc)} FROM users").fetchall()]
        clan_spans = []
        for r in lc.execute("SELECT name FROM clans"):
            cn = _clean_name(r["name"])
            start = 0
            while cn and (i := cleaned.find(cn, start)) >= 0:
                clan_spans.append((i, i + len(cn)))
                start = i + 1
    finally:
        lc.close()
    cands = []  # (start, end, user)
    for u in users:
        tag = normalize_tag(u["player_tag"] or "")
        if tag and tag in upper:
            cands.append((0, len(cleaned), u))
            continue
        for raw in (u["username"], u["display_name"]):
            cn = _clean_name(raw)
            if len(cn) < 2 or cn in _GENERIC_NAMES:
                continue
            start = 0
            while (i := cleaned.find(cn, start)) >= 0:
                # 名字只是部落名的一部分（如欣欣向荣里的欣欣）不算提到该成员
                if not any(s <= i and i + len(cn) <= e and len(cn) < e - s
                           for s, e in clan_spans):
                    cands.append((i, i + len(cn), u))
                start = i + 1
    cands.sort(key=lambda x: (-(x[1] - x[0]), x[0]))
    picked, spans, seen = [], [], set()
    for s, e, u in cands:
        if u["id"] in seen:
            continue
        if any(s < e2 and s2 < e for s2, e2 in spans):
            continue
        picked.append((s, u))
        spans.append((s, e))
        seen.add(u["id"])
        if len(picked) >= limit:
            break
    return [u for _, u in sorted(picked)]


def mentioned_members_context(cfg, text):
    """问题中提到成员的实时摘要，注入 AI 上下文。"""
    users = find_members_in_text(cfg, text)
    if not users:
        return ""
    bound_ids = _bound_user_ids()
    lc = league_db(cfg)
    try:
        lines = ["问题中提到的成员实时数据（以此为准直接回答，不要说查不到）："]
        lines += [member_summary_text(cfg, lc, u, bound_ids) for u in users]
        return "\n".join(lines)
    finally:
        lc.close()


def import_stats_text(cfg, text=""):
    """各部落已导入人数/总人数/联赛报名数；问未导入名单时列前 20。"""
    y, m = next_league_ym()
    lc = league_db(cfg)
    try:
        clans = lc.execute("SELECT id,name FROM clans ORDER BY id").fetchall()
        total_users = lc.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        imported_users = lc.execute(
            "SELECT COUNT(DISTINCT user_id) FROM snapshots"
            " WHERE user_id IS NOT NULL").fetchone()[0]
        lines = [f"导入统计：联盟网站账号{total_users}个，已导入村庄数据"
                 f"{imported_users}个"]
        per_clan = []
        for clan in clans:
            try:
                total = lc.execute(
                    "SELECT COUNT(DISTINCT user_id) FROM user_clans"
                    " WHERE clan_id=?", (clan["id"],)).fetchone()[0]
                imported = lc.execute(
                    """SELECT COUNT(DISTINCT uc.user_id) FROM user_clans uc
                       JOIN snapshots sn ON sn.user_id=uc.user_id
                       WHERE uc.clan_id=?""", (clan["id"],)).fetchone()[0]
            except Exception:
                total = lc.execute("SELECT COUNT(*) FROM users WHERE clan_id=?",
                                   (clan["id"],)).fetchone()[0]
                imported = lc.execute(
                    """SELECT COUNT(DISTINCT u.id) FROM users u
                       JOIN snapshots sn ON sn.user_id=u.id
                       WHERE u.clan_id=?""", (clan["id"],)).fetchone()[0]
            signed = lc.execute(
                """SELECT COUNT(*) FROM members mb JOIN seasons s ON s.id=mb.season_id
                   WHERE s.year=? AND s.month=? AND s.clan_id=? AND mb.status='已报名'""",
                (y, m, clan["id"])).fetchone()[0]
            per_clan.append((clan, total, imported))
            lines.append(f"· {clan['name']} 已导入{imported}/{total}人"
                         f"｜{y}年{m}月联赛报名{signed}人")
        # 未导入名单：明确问「谁还没导入」类问题时列（指定部落优先）
        if any(k in (text or "") for k in
               ("没导入", "未导入", "还没导入", "没导", "未导", "谁还", "哪些")):
            targets = [(c, t, i) for c, t, i in per_clan if c["name"] in text]
            if targets:
                for clan, total, imported in targets:
                    if not total:
                        lines.append(f"{clan['name']}暂无网站账号"
                                     "（成员还没注册，注册时需导入JSON）")
                        continue
                    rows = lc.execute(
                        """SELECT u.display_name,u.username FROM user_clans uc
                           JOIN users u ON u.id=uc.user_id
                           LEFT JOIN snapshots sn ON sn.user_id=u.id
                           WHERE uc.clan_id=? AND sn.id IS NULL
                           ORDER BY CASE uc.role WHEN 'clan_leader' THEN 0
                             WHEN 'co_leader' THEN 1 WHEN 'elder' THEN 2
                             ELSE 3 END,u.id LIMIT 20""",
                        (clan["id"],)).fetchall()
                    names = [r["display_name"] or r["username"] for r in rows]
                    lines.append(
                        f"{clan['name']}未导入{total - imported}人"
                        + (f"（前{len(names)}：{'、'.join(names)}）" if names else ""))
            else:
                rows = lc.execute(
                    """SELECT u.display_name,u.username FROM users u
                       LEFT JOIN snapshots sn ON sn.user_id=u.id
                       WHERE sn.id IS NULL ORDER BY u.id LIMIT 20""").fetchall()
                names = [r["display_name"] or r["username"] for r in rows]
                lines.append(f"全联盟未导入{total_users - imported_users}人"
                             f"（前{len(names)}：{'、'.join(names)}）")
        return "\n".join(lines)
    finally:
        lc.close()


def query_member_text(cfg, arg):
    """「查 游戏名」指令：模糊匹配成员并回复摘要，不走 AI。"""
    arg = (arg or "").strip()
    if not arg:
        return "用法：@我 查 游戏名，如 查 乐之城（也可以查 #玩家标签）"
    lc = league_db(cfg)
    try:
        users = [dict(r) for r in lc.execute(
            f"SELECT {_user_select(lc)} FROM users").fetchall()]
        q = _clean_name(arg)
        tag = normalize_tag(arg) if arg.startswith("#") else ""
        # 用户名精确优先（查乐之城只出本尊，不带显示名同名的乐之城小号）
        exact = [u for u in users if _clean_name(u["username"]) == q
                 or (tag and normalize_tag(u["player_tag"] or "") == tag)]
        if not exact:
            exact = [u for u in users if _clean_name(u["display_name"]) == q]
        if exact:
            matched = exact
        else:
            matched = [u for u in users
                       if q and (q in _clean_name(u["username"])
                                 or q in _clean_name(u["display_name"]))]
            matched.sort(key=lambda u: (
                not _clean_name(u["username"]).startswith(q),
                len(_clean_name(u["username"]))))
        if not matched:  # 长句兜底：「查一下乐之城导入了吗」
            matched = find_members_in_text(cfg, arg)
        if not matched:
            return (f"没找到成员「{arg}」。确认游戏名无误，或发 查 #玩家标签；"
                    "还没网站账号的先去网站注册（注册时选部落+导入JSON）。")
        bound_ids = _bound_user_ids()
        if len(matched) > 5:
            names = "、".join(u["display_name"] or u["username"]
                              for u in matched[:10])
            return f"找到{len(matched)}个相近成员：{names}。说全名再查一次。"
        lines = [member_summary_text(cfg, lc, u, bound_ids) for u in matched]
        if any("未导入村庄数据" in x for x in lines):
            lines.append("没导入的去网站「我的村庄」点金色导入按钮，"
                         "教程在导入区：" + cfg["site_url"])
        return "\n".join(lines)
    finally:
        lc.close()


# ---------- 流派推荐 ----------
_strat_cache = {"mtime": 0, "data": None}


def load_strategies(cfg):
    path = cfg.get("strategies_json", "/opt/coc-league/strategies.json")
    try:
        mtime = os.path.getmtime(path)
        if _strat_cache["data"] is None or mtime != _strat_cache["mtime"]:
            with open(path, encoding="utf-8") as f:
                _strat_cache["data"] = json.load(f)
            _strat_cache["mtime"] = mtime
    except Exception:
        return None
    return _strat_cache["data"]


def strategies_for_th(cfg, th):
    data = load_strategies(cfg)
    if not data:
        return None
    for t in data.get("town_halls", []):
        if t.get("th") == th:
            return t
    return None


def user_th(cfg, member_openid):
    """绑定用户的大本营等级，未绑定/未导入返回 None。"""
    c = bot_db()
    try:
        b = c.execute("SELECT * FROM bindings WHERE member_openid=?",
                      (member_openid,)).fetchone()
    finally:
        c.close()
    if not b:
        return None, None
    data = latest_snapshot(cfg, b["user_id"])
    if not data:
        return b, None
    th = next((x.get("lvl") for x in data.get("buildings") or []
               if str(x.get("data")) == "1000001"), None)
    return b, th


def strategy_text(cfg, member_openid, arg):
    m = re.search(r"(\d{1,2})", arg or "")
    if m:
        th = int(m.group(1))
        note = ""
    else:
        b, th = user_th(cfg, member_openid)
        if th:
            note = f"（按你的村庄数据：{th}本）"
        else:
            th = 19
            note = "（未绑定或未导入村庄数据，默认19本；发「绑定 游戏名」或「绑定 #标签」后按你的本数推荐）"
    entry = strategies_for_th(cfg, th)
    if not entry:
        return f"暂无 {th} 本的流派资料，目前收录 7-19 本，发「流派 17」这样查。"
    lines = [f"🗡️ {th}本流派推荐{note}："]
    for x in entry["strategies"]:
        lines.append(f"· {x['name']}（{x['difficulty']}，{'/'.join(x['scenes'])}）：{x['idea']}")
    lines.append(f"配兵法术详情看网站「流派推荐」页：{cfg['site_url']}")
    return "\n".join(lines)


# ---------- AI 聊天（OpenAI 兼容接口） ----------
ROLE_CN = {"alliance_leader": "联盟盟主", "clan_leader": "首领", "co_leader": "副首领",
           "elder": "长老", "member": "成员"}

AI_SYSTEM = (
    "你是「今朝联盟」的部落冲突 QQ 群小助手，懂部落冲突：阵型、升级顺序、"
    "联赛、部落战、英雄装备、兵种搭配都能聊。说话简短有趣，像群友聊天，"
    "一般不超过 300 字，必要时分点但别长篇大论。"
    "你有联网搜索工具 web_search：涉及最新流派、版本更新、强度、攻略、配兵、"
    "阵型等时效性问题时，先搜索再回答，不要凭旧记忆瞎说，也不要推脱说不熟；"
    "搜索时在查询词里带上「部落冲突」和大本营等级。回答引用搜索到的信息时"
    "简短标注来源（如「据网上攻略」），搜索没结果就明说没查到，不要编造。"
    "结合下面提问者的联盟数据给针对性建议（如他的大本营等级、正在升级的建筑）。"
    "只聊游戏和联盟相关话题；遇到与游戏无关的敏感话题"
    "（政治、色情、赌博、代练买卖账号等）礼貌拒绝并带回游戏话题。"
    "回答涉及他个人进度、联赛人数、联盟有几个部落、各部落成员/报名情况时，"
    "以联盟数据里的实时总览为准，不要凭记忆猜。"
    "涉及具体成员（如问某人导入数据了吗、大本营几本、升级/联赛/绑定状态）时，"
    "先用联盟数据里注入的该成员实时摘要和导入统计直接回答，不要推说查不到、"
    "不要让用户自己去网站找；注入数据里确实没有才如实说没有，并引导他去网站"
    "「我的村庄」导入 JSON 或发「绑定 游戏名」。"
)

_ai_history = {}          # group_openid -> [{role, content}, ...] 内存上下文
_ai_lock = threading.Lock()


def user_context_text(cfg, member_openid, text=""):
    """提问者数据 + 问题中提到成员的摘要 + 导入统计 + 联盟总览，注入 AI 上下文。"""
    lines = []
    c = bot_db()
    try:
        b = c.execute("SELECT * FROM bindings WHERE member_openid=?",
                      (member_openid,)).fetchone()
    finally:
        c.close()
    if b:
        lines.append(f"提问者已绑定网站账号：{b['username']}")
        try:
            lc = league_db(cfg)
            try:
                u = lc.execute("SELECT display_name, role FROM users WHERE id=?",
                               (b["user_id"],)).fetchone()
                ms = user_memberships(lc, b["user_id"])
            finally:
                lc.close()
            if u and u["role"] == "alliance_leader":
                lines.append("职位：联盟盟主（管理全部部落）")
            elif ms:
                lines.append("所属部落与职位（可多部落任职）：" + "；".join(
                    f"{x['clan_name']}·{ROLE_CN.get(x['role'], x['role'])}" for x in ms))
            elif u:
                lines.append("尚未分配部落")
        except Exception:
            pass
        data = latest_snapshot(cfg, b["user_id"])
        if data:
            th = next((x.get("lvl") for x in data.get("buildings") or []
                       if str(x.get("data")) == "1000001"), None)
            if th:
                lines.append(f"大本营 {th} 本")
            now = time.time()
            ups = sorted(upgrading_items(data), key=lambda x: x[2])
            total, busy = builder_status(data)
            lines.append(f"建筑工人 {busy}/{total} 忙碌")
            if ups:
                desc = "；".join(
                    f"{item_name(cfg, did)}→{lvl}级 剩{fmt_remain(fin-now)}"
                    f"（{datetime.fromtimestamp(fin):%m-%d %H:%M}完成）"
                    for did, lvl, fin in ups[:8])
                lines.append(f"正在升级 {len(ups)} 项：{desc}")
            else:
                lines.append("当前没有正在升级的项目")
            lines.append("村庄数据更新于 "
                         f"{datetime.fromtimestamp(data.get('timestamp') or now):%Y-%m-%d %H:%M}")
        else:
            lines.append("提问者还没在网站导入村庄数据")
        # 联赛报名状态
        y, m = next_league_ym()
        try:
            lc = league_db(cfg)
            try:
                ms = user_memberships(lc, b["user_id"])
                stats = []
                for x in ms:
                    row = lc.execute(
                        """SELECT mb.status FROM members mb
                           JOIN seasons s ON s.id=mb.season_id
                           WHERE s.year=? AND s.month=? AND s.clan_id=?
                             AND replace(mb.name,'✨','')=?""",
                        (y, m, x["clan_id"], b["username"])).fetchone()
                    stats.append(f"{x['clan_name']}：" + (row["status"] if row else "未报名"))
            finally:
                lc.close()
            if stats:
                lines.append(f"提问者{y}年{m}月各部落联赛状态：" + "；".join(stats))
        except Exception:
            pass
    else:
        lines.append("提问者未绑定网站账号（可提醒他发「绑定 游戏名」或「绑定 #玩家标签」）")
    # 本地流派库优先：注入提问者大本营（或问题提到的本数）的流派摘要
    try:
        _, uth = user_th(cfg, member_openid)
        entry = strategies_for_th(cfg, uth or 19)
        if entry:
            lines.append(f"联盟流派库（{entry['th']}本，优先据此回答流派问题，"
                         "资料不足再联网搜索）：")
            for x in entry["strategies"]:
                lines.append(f"- {x['name']}（{x['difficulty']}）：配兵{x['troops']}；"
                             f"法术{x['spells']}；{x['idea']}")
    except Exception:
        pass
    # 问题中提到的任意成员 + 导入统计：能答「乐之城导入了吗」「多少人导入了」
    try:
        mentioned = mentioned_members_context(cfg, text)
        if mentioned:
            lines.append(mentioned)
    except Exception as e:
        log("成员匹配注入失败:", e)
    try:
        lines.append(alliance_overview_text(cfg))
    except Exception:
        lines.append(league_status_text(cfg).replace("\n", " "))
    try:
        lines.append(import_stats_text(cfg, text))
    except Exception as e:
        log("导入统计注入失败:", e)
    return "\n".join(lines)



SEARCH_KEYWORDS = ("流派", "攻略", "阵型", "版本", "更新", "最新", "强度", "配兵",
                   "打法", "阵容", "装备搭配", "英雄装备", "联赛怎么", "怎么打",
                   "推荐", "强不强", "削弱", "加强", "新兵", "新建筑", "活动")

WEB_SEARCH_TOOL = {
    "type": "function",
    "function": {
        "name": "web_search",
        "description": "搜索互联网，获取部落冲突最新流派、版本更新、攻略、阵型、"
                       "强度等时效性信息。查询词请带上「部落冲突」和相关大本营等级。",
        "parameters": {"type": "object",
                       "properties": {"query": {"type": "string",
                                                "description": "搜索关键词"}},
                       "required": ["query"]},
    },
}

_SEARCH_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                            "AppleWebKit/537.36 Chrome/124 Safari/537.36",
              "Accept-Language": "zh-CN,zh;q=0.9"}


def _clean_html(s):
    return _html.unescape(re.sub(r"<[^>]+>", "", s or "")).strip()


def _search_360(query, timeout):
    url = "https://www.so.com/s?q=" + urllib.parse.quote(query)
    req = urllib.request.Request(url, headers=_SEARCH_UA)
    body = urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "ignore")
    out, seen = [], set()
    for m in re.finditer(r"<h3[^>]*>\s*<a[^>]+href=\"([^\"]+)\"[^>]*>(.*?)</a>",
                         body, re.S):
        title = _clean_html(m.group(2))
        if not title or title in seen or "其他人还搜" in title:
            continue
        seg = body[m.end():m.end() + 1500]
        p = (re.search(r'class="res-desc[^"]*"[^>]*>(.*?)</p>', seg, re.S)
             or re.search(r"<p[^>]*>(.*?)</p>", seg, re.S))
        snip = _clean_html(p.group(1)) if p else ""
        seen.add(title)
        out.append({"title": title[:80], "snippet": snip[:220], "url": m.group(1)})
        if len(out) >= 5:
            break
    return out


def _search_bing(query, timeout):
    url = ("https://cn.bing.com/search?q=" + urllib.parse.quote(query)
           + "&count=5&setlang=zh-CN")
    req = urllib.request.Request(url, headers=_SEARCH_UA)
    body = urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "ignore")
    out = []
    for b in re.findall(r'<li class="b_algo".*?</li>', body, re.S)[:5]:
        m = re.search(r'<h2[^>]*><a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', b, re.S)
        p = re.search(r"<p[^>]*>(.*?)</p>", b, re.S)
        if m:
            out.append({"title": _clean_html(m.group(2))[:80],
                        "snippet": _clean_html(p.group(1))[:220] if p else "",
                        "url": m.group(1)})
    return out


_search_cache = {}   # query -> (ts, results)，6 小时缓存防搜索引擎限流
_SEARCH_JUNK = ("百度百科", "汉语词语", "魔兽世界", "其他人还搜")


def web_search(cfg, query):
    """联网搜索：360（国内）为主、必应中国备用，带 6 小时缓存。
    返回 [{title,snippet,url}]，失败返回 []。"""
    query = (query or "").strip()[:80]
    if not query:
        return []
    hit = _search_cache.get(query)
    if hit and time.time() - hit[0] < 6 * 3600:
        return hit[1]
    timeout = cfg.get("ai_search_timeout_sec", 8)
    for fn in (_search_360, _search_bing):
        try:
            res = [r for r in fn(query, timeout)
                   if not any(j in r["title"] for j in _SEARCH_JUNK)]
            if res:
                log("联网搜索", fn.__name__, query, "->", len(res), "条")
                _search_cache[query] = (time.time(), res)
                return res
        except Exception as e:
            log("联网搜索失败", fn.__name__, query, e)
    return []


def format_search_results(query, results):
    if not results:
        return f"（联网搜索「{query}」没有查到结果，请如实告诉用户没查到，不要编造。）"
    lines = [f"联网搜索「{query}」结果（回答时简短标注来源，如「据网上攻略」）："]
    for i, r in enumerate(results, 1):
        lines.append(f"{i}. {r['title']}" + (f"：{r['snippet']}" if r["snippet"] else ""))
    return "\n".join(lines)


def build_ai_messages(cfg, group_openid, member_openid, text):
    msgs = [{"role": "system", "content": AI_SYSTEM},
            {"role": "system", "content": "【联盟数据】\n" + user_context_text(cfg, member_openid, text)}]
    with _ai_lock:
        msgs += list(_ai_history.get(group_openid, []))
    msgs.append({"role": "user", "content": text[:500]})
    return msgs


def _ai_http(cfg, payload):
    """调用 OpenAI 兼容 chat/completions，返回 message dict（含 content/tool_calls）。
    单测时可 mock 本函数。"""
    url = cfg["ai_base_url"].rstrip("/") + "/chat/completions"
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("Authorization", f"Bearer {cfg['ai_api_key']}")
    with urllib.request.urlopen(req, timeout=cfg.get("ai_timeout_sec", 30)) as r:
        d = json.loads(r.read().decode())
    return d["choices"][0]["message"]


def _ai_usage_count(member_openid=None):
    day = datetime.now().strftime("%Y-%m-%d")
    c = bot_db()
    try:
        if member_openid:
            row = c.execute("SELECT n FROM ai_usage WHERE member_openid=? AND day=?",
                            (member_openid, day)).fetchone()
            return row["n"] if row else 0
        row = c.execute("SELECT COALESCE(SUM(n),0) AS s FROM ai_usage WHERE day=?",
                        (day,)).fetchone()
        return row["s"]
    finally:
        c.close()


def _ai_usage_add(member_openid, delta=1):
    day = datetime.now().strftime("%Y-%m-%d")
    c = bot_db()
    try:
        c.execute("INSERT INTO ai_usage VALUES(?,?,?) "
                  "ON CONFLICT(member_openid,day) DO UPDATE SET n=n+excluded.n",
                  (member_openid, day, delta))
        c.commit()
    finally:
        c.close()



def _ai_converse(cfg, group_openid, member_openid, text):
    """工具调用为主：模型决定是否 web_search（最多 ai_search_max 次）；
    模型没调工具但问题含时效关键词时，预搜索兜底再答。返回回复文本。"""
    msgs = build_ai_messages(cfg, group_openid, member_openid, text)
    search_on = cfg.get("ai_search_enabled", True)
    max_search = max(0, cfg.get("ai_search_max", 2)) if search_on else 0
    searches = 0
    base = {"model": cfg["ai_model"],
            "max_tokens": cfg.get("ai_max_tokens", 500),
            "temperature": 0.7}
    while True:
        payload = dict(base, messages=msgs)
        if searches < max_search:
            payload["tools"] = [WEB_SEARCH_TOOL]
        try:
            msg = _ai_http(cfg, payload)
        except Exception:
            if "tools" not in payload:
                raise
            # 模型/接口不支持工具调用：降级关键词预搜索
            log("AI 工具调用不受支持，降级预搜索")
            if search_on and any(k in text for k in SEARCH_KEYWORDS):
                q = "部落冲突 " + text[:40]
                msgs.append({"role": "system",
                             "content": format_search_results(q, web_search(cfg, q))})
            msg = _ai_http(cfg, dict(base, messages=msgs))
            return (msg.get("content") or "").strip()
        tool_calls = msg.get("tool_calls") or []
        if tool_calls and searches < max_search:
            msgs.append({"role": "assistant",
                         "content": msg.get("content") or "",
                         "tool_calls": tool_calls})
            for tc in tool_calls:
                if searches >= max_search:
                    result = "（已达本次搜索次数上限，请基于已有结果回答）"
                else:
                    try:
                        args = json.loads(tc["function"].get("arguments") or "{}")
                    except Exception:
                        args = {}
                    q = str(args.get("query") or text)[:80]
                    searches += 1
                    result = format_search_results(q, web_search(cfg, q))
                msgs.append({"role": "tool", "tool_call_id": tc.get("id", ""),
                             "content": result})
            continue
        reply = (msg.get("content") or "").strip()
        # 兜底：没调工具但问题明显时效性，预搜索后重答一次
        if (search_on and searches == 0 and max_search > 0
                and any(k in text for k in SEARCH_KEYWORDS)):
            q = "部落冲突 " + text[:40]
            results = web_search(cfg, q)
            if results:
                msgs.append({"role": "assistant", "content": reply})
                msgs.append({"role": "system",
                             "content": format_search_results(q, results)
                             + "\n请基于以上搜索结果重新回答用户问题，"
                               "结合他的联盟数据，不要推脱。"})
                msg2 = _ai_http(cfg, dict(base, messages=msgs))
                reply2 = (msg2.get("content") or "").strip()
                if reply2:
                    return reply2
        return reply


def ai_chat(cfg, group_openid, member_openid, text):
    """AI 聊天入口，返回回复文本（永不抛异常）。"""
    if not cfg.get("ai_enabled") or not cfg.get("ai_api_key"):
        return ("AI 聊天功能待盟主开启 🔧 先发「帮助」看看指令，"
                "绑定、我的升级、联赛都能用。")
    if _ai_usage_count(member_openid) >= cfg.get("ai_daily_limit_per_user", 30):
        return "你今天的 AI 聊天次数用完啦，明天再聊 😴 指令功能不受影响。"
    if _ai_usage_count() >= cfg.get("ai_daily_limit_global", 500):
        return "今天 AI 聊天总次数已达上限，明天再来吧 😴"
    _ai_usage_add(member_openid, 1)
    try:
        reply = _ai_converse(cfg, group_openid, member_openid, text)
    except Exception as e:
        _ai_usage_add(member_openid, -1)  # 失败不扣次数
        log("AI 调用失败:", e)
        return "AI 脑子卡了一下 🤖 稍后再试，或发「帮助」用指令功能。"
    if not reply:
        _ai_usage_add(member_openid, -1)
        return "AI 没想出回复，换个问法试试？"
    reply = reply[:800]
    with _ai_lock:
        hist = _ai_history.setdefault(group_openid, [])
        hist.append({"role": "user", "content": text[:500]})
        hist.append({"role": "assistant", "content": reply})
        keep = max(1, cfg.get("ai_history_rounds", 6)) * 2
        del hist[:-keep]
    return reply


def normalize_tag(arg):
    """玩家标签规范化：去空格、大写、补 # 前缀。"""
    t = re.sub(r"\s+", "", (arg or "")).upper()
    if t and not t.startswith("#"):
        t = "#" + t
    return t


def find_bind_user(lc, arg):
    """按用户名/显示名/#玩家标签找网站账号。
    返回 (user_dict|None, 错误提示|None)。自己注册与预创建账号一视同仁。"""
    cols = {r[1] for r in lc.execute("PRAGMA table_info(users)")}
    sel = "id,username,display_name" + (",player_tag" if "player_tag" in cols else "")
    arg = (arg or "").strip()
    if arg.startswith("#"):
        tag = normalize_tag(arg)
        rows = []
        if "player_tag" in cols:
            rows = [dict(r) for r in lc.execute(
                f"SELECT {sel} FROM users WHERE player_tag IS NOT NULL"
                " AND player_tag<>''").fetchall()
                if normalize_tag(r["player_tag"]) == tag]
        if not rows:  # 兜底：导入过 JSON 的快照标签
            try:
                ids = [r[0] for r in lc.execute(
                    "SELECT DISTINCT user_id FROM snapshots WHERE UPPER(tag)=?"
                    " AND user_id IS NOT NULL", (tag,)).fetchall()]
            except Exception:
                ids = []
            rows = [dict(r) for r in lc.execute(
                f"SELECT {sel} FROM users WHERE id IN ({','.join('?' * len(ids))})",
                ids).fetchall()] if ids else []
        if len(rows) > 1:
            return None, f"标签 {tag} 对应多个网站账号，请找盟主核对后再绑定。"
        if rows:
            rows[0].setdefault("player_tag", tag)
            return rows[0], None
        return None, (f"没找到标签 {tag} 对应的网站账号。请确认标签无误，"
                      "且已在网站注册并导入 JSON（注册时标签会自动绑定）。")
    row = lc.execute(f"SELECT {sel} FROM users WHERE username=?", (arg,)).fetchone()
    if row:
        d = dict(row)
        d.setdefault("player_tag", "")
        return d, None
    rows = lc.execute(f"SELECT {sel} FROM users WHERE display_name=?",
                      (arg,)).fetchall()
    if len(rows) == 1:
        d = dict(rows[0])
        d.setdefault("player_tag", "")
        return d, None
    if len(rows) > 1:
        return None, (f"游戏名「{arg}」对应多个网站账号，"
                      "请用网站用户名或 绑定 #玩家标签 来绑定。")
    return None, (f"没找到网站账号「{arg}」。自己注册的用注册用户名绑定，"
                  "也可以发 绑定 #玩家标签；还没账号先去网站注册。")


def bind_reply_text(cfg, lc, user):
    """绑定成功回复：用户名、部落职位（多部落全列）、大本营、标签。"""
    ms = user_memberships(lc, user["id"])
    where = ("所属部落：" + "；".join(
        f"{x['clan_name']}·{ROLE_CN.get(x['role'], x['role'])}"
        for x in ms)) if ms else "尚未分配部落（找盟主分配）"
    data = latest_snapshot(cfg, user["id"])
    th = None
    tag = normalize_tag(user.get("player_tag") or "")
    if data:
        th = next((x.get("lvl") for x in data.get("buildings") or []
                   if str(x.get("data")) == "1000001"), None)
        tag = tag or normalize_tag(data.get("tag") or "")
    info = f"{th}本" if th else "大本营未知（未导入村庄数据）"
    info += f"｜标签 {tag}" if tag else "｜标签未绑定（导入 JSON 后自动记录）"
    return (f"✅ 已绑定「{user['username']}」。{where}｜{info}。"
            "升级完成时我会在这个群 @你提醒；"
            "记得在网站导入最新村庄 JSON，提醒才准；不会导入看网站「我的村庄」页的导入教程。")


def handle_command(cfg, api, group_openid, member_openid, content, msg_id):
    cmd, arg = parse_command(content)
    c = bot_db()
    try:
        c.execute("INSERT OR REPLACE INTO groups VALUES(?,?)", (group_openid, int(time.time())))
        c.commit()
        if cmd in ("帮助", "help"):
            reply = HELP
        elif cmd is None:
            reply = ai_chat(cfg, group_openid, member_openid, arg) if arg else HELP
        elif cmd == "绑定":
            if not arg:
                reply = ("用法：@我 绑定 游戏名（自己注册的用注册用户名，"
                         "盟主建的用游戏名）或 @我 绑定 #玩家标签")
            else:
                lc = league_db(cfg)
                try:
                    user, err = find_bind_user(lc, arg)
                    if err:
                        reply = err
                    else:
                        mine = c.execute(
                            "SELECT * FROM bindings WHERE member_openid=?",
                            (member_openid,)).fetchone()
                        other = c.execute(
                            "SELECT * FROM bindings WHERE user_id=?"
                            " AND member_openid<>?",
                            (user["id"], member_openid)).fetchone()
                        if other:  # 防冒绑：账号已被别的 QQ 绑走
                            reply = (f"⛔ 网站账号「{user['username']}」已被其他 QQ 绑定，"
                                     "不能重复绑定。如果这是你的账号，"
                                     "请找盟主解除原绑定后再绑。")
                        elif mine and mine["user_id"] != user["id"]:
                            reply = (f"你已绑定「{mine['username']}」，一个 QQ 只能绑一个账号。"
                                     "换绑请先发「解绑」，再绑定新账号。")
                        else:
                            c.execute(
                                "INSERT OR REPLACE INTO bindings VALUES(?,?,?,?,?)",
                                (member_openid, group_openid, user["id"],
                                 user["username"], int(time.time())))
                            c.commit()
                            reply = bind_reply_text(cfg, lc, user)
                            if mine:
                                reply += "（提醒群已更新为当前群）"
                finally:
                    lc.close()
        elif cmd == "解绑":
            cur = c.execute("DELETE FROM bindings WHERE member_openid=?", (member_openid,))
            c.commit()
            reply = "已解绑，不再发送提醒。" if cur.rowcount else "你还没有绑定过。"
        elif cmd in ("我的升级", "升级"):
            b = c.execute("SELECT * FROM bindings WHERE member_openid=?",
                          (member_openid,)).fetchone()
            if not b:
                reply = "你还没绑定，先发：@我 绑定 游戏名 或 @我 绑定 #玩家标签"
            else:
                data = latest_snapshot(cfg, b["user_id"])
                if not data:
                    reply = f"「{b['username']}」还没有村庄数据，去网站导入 JSON 后再查：{cfg['site_url']}"
                else:
                    now = time.time()
                    ups = sorted(upgrading_items(data), key=lambda x: x[2])
                    if not ups:
                        reply = f"「{b['username']}」当前没有正在升级的项目（数据更新于 " \
                                f"{datetime.fromtimestamp(data.get('timestamp') or now):%m-%d %H:%M}）。"
                    else:
                        lines = [f"🏰 {b['username']} 正在升级 {len(ups)} 项："]
                        for did, lvl, fin in ups:
                            lines.append(f"· {item_name(cfg, did)} → {lvl}级，"
                                         f"剩 {fmt_remain(fin-now)}"
                                         f"（{datetime.fromtimestamp(fin):%m-%d %H:%M} 完成）")
                        reply = "\n".join(lines)
        elif cmd in ("联赛", "报名"):
            reply = league_status_text(cfg)
        elif cmd in ("流派", "流派推荐"):
            reply = strategy_text(cfg, member_openid, arg)
        elif cmd in ("部落", "部落资料"):
            reply = clan_text(cfg, member_openid, arg)
        elif cmd in ("联盟", "联盟情况"):
            reply = alliance_overview_text(cfg)
        elif cmd in ("查", "查询"):
            reply = query_member_text(cfg, arg)
        else:
            reply = HELP
    finally:
        c.close()
    api.send_group(group_openid, f"{at(member_openid)} {reply}", msg_id=msg_id, markdown=True)


# ---------- 提醒扫描 ----------
def in_quiet_hours(cfg, now=None):
    h = (now or datetime.now()).hour
    s, e = cfg["quiet_start"], cfg["quiet_end"]
    return h >= s or h < e if s > e else s <= h < e


def collect_due(cfg, now=None):
    """扫描绑定成员的最新快照，返回 {member_openid: (binding, [(name,lvl,finish)...])}
    含已到期且未提醒的项目。不写状态，发送成功后由 mark_reminded 落盘。"""
    now = now or time.time()
    c = bot_db()
    try:
        bindings = c.execute("SELECT * FROM bindings").fetchall()
        done_keys = {r["key"] for r in c.execute("SELECT key FROM reminded")}
    finally:
        c.close()
    out = {}
    for b in bindings:
        data = latest_snapshot(cfg, b["user_id"])
        if not data:
            continue
        due = []
        for did, lvl, fin in upgrading_items(data):
            key = f"up:{b['user_id']}:{did}:{lvl}:{fin}"
            if fin <= now and key not in done_keys:
                due.append((item_name(cfg, did), lvl, fin, key))
        if due:
            out[b["member_openid"]] = (b, due)
    return out


def mark_reminded(keys):
    c = bot_db()
    try:
        c.executemany("INSERT OR IGNORE INTO reminded VALUES(?,?)",
                      [(k, int(time.time())) for k in keys])
        c.commit()
    finally:
        c.close()


def group_send_allowed(cfg, group_openid):
    day = datetime.now().strftime("%Y-%m-%d")
    c = bot_db()
    try:
        row = c.execute("SELECT n FROM send_counter WHERE group_openid=? AND day=?",
                        (group_openid, day)).fetchone()
        return (row["n"] if row else 0) < cfg["proactive_daily_cap_per_group"]
    finally:
        c.close()


def group_send_count(group_openid):
    day = datetime.now().strftime("%Y-%m-%d")
    c = bot_db()
    try:
        c.execute("INSERT INTO send_counter VALUES(?,?,1) "
                  "ON CONFLICT(group_openid,day) DO UPDATE SET n=n+1", (group_openid, day))
        c.commit()
    finally:
        c.close()


def scan_and_remind(cfg, api):
    if in_quiet_hours(cfg):
        return  # 夜间攒着，早上 quiet_end 后合并发送
    sent = 0
    for member_openid, (b, due) in collect_due(cfg).items():
        if not group_send_allowed(cfg, b["group_openid"]):
            log("群主动消息达今日自保上限，跳过", b["group_openid"])
            continue
        items = "、".join(f"{name} {lvl}级" for name, lvl, _, _ in due)
        text = f"{at(member_openid)} 🎉 {b['username']}，你的 {items} 已经升好了，快去安排下一项升级！"
        try:
            api.send_group(b["group_openid"], text, markdown=True)
            mark_reminded([k for *_, k in due])
            group_send_count(b["group_openid"])
            sent += 1
        except Exception as e:
            log("升级提醒发送失败:", e)
    # 工人闲置提醒（每天每人最多一次）
    if cfg.get("idle_remind"):
        c = bot_db()
        try:
            bindings = c.execute("SELECT * FROM bindings").fetchall()
        finally:
            c.close()
        today = datetime.now().strftime("%Y-%m-%d")
        for b in bindings:
            key = f"idle:{b['user_id']}:{today}"
            cc = bot_db()
            try:
                if cc.execute("SELECT 1 FROM reminded WHERE key=?", (key,)).fetchone():
                    continue
            finally:
                cc.close()
            data = latest_snapshot(cfg, b["user_id"])
            if not data:
                continue
            age_h = (time.time() - (data.get("timestamp") or 0)) / 3600
            total, busy = builder_status(data)
            if age_h >= cfg["idle_hours"] and busy < total \
                    and group_send_allowed(cfg, b["group_openid"]):
                text = (f"{at(b['member_openid'])} 🔨 {b['username']}，你的村庄数据已 "
                        f"{int(age_h)} 小时没更新，上次记录有 {total-busy} 个工人空闲。"
                        f"上线安排升级后，记得在网站更新 JSON：{cfg['site_url']}")
                try:
                    api.send_group(b["group_openid"], text, markdown=True)
                    mark_reminded([key])
                    group_send_count(b["group_openid"])
                    sent += 1
                except Exception as e:
                    log("闲置提醒发送失败:", e)
    # 联赛报名提醒：每月 league_remind_day 日 league_remind_hour 点后，每个已知群发一次
    now = datetime.now()
    if now.day == cfg["league_remind_day"] and now.hour >= cfg["league_remind_hour"]:
        y, m = now.year, now.month + 1
        if m > 12:
            m, y = 1, y + 1
        c = bot_db()
        try:
            groups = [r["group_openid"] for r in c.execute("SELECT group_openid FROM groups")]
        finally:
            c.close()
        for g in groups:
            key = f"league:{g}:{y}-{m}"
            cc = bot_db()
            try:
                if cc.execute("SELECT 1 FROM reminded WHERE key=?", (key,)).fetchone():
                    continue
            finally:
                cc.close()
            if not group_send_allowed(cfg, g):
                continue
            try:
                api.send_group(g, f"⚔️ {y}年{m}月联赛报名开始啦！\n" + league_status_text(cfg),
                               markdown=True)
                mark_reminded([key])
                group_send_count(g)
                sent += 1
            except Exception as e:
                log("联赛提醒发送失败:", e)
    return sent


# ---------- WebSocket 事件循环 ----------
INTENTS_GROUP_C2C = 1 << 25


def ws_loop(cfg, api):
    while True:
        ws = None
        try:
            url = api.gateway_url()
            ws = WSClient(url)
            ws.connect()
            session_id, seq, heartbeat = None, None, 30
            last_beat = 0
            while True:
                # 心跳用短超时轮询实现
                ws.sock.settimeout(5)
                try:
                    raw = ws.recv_text()
                except (socket.timeout, TimeoutError):
                    if time.time() - last_beat >= heartbeat:
                        ws.send_text(json.dumps({"op": 1, "d": seq}))
                        last_beat = time.time()
                    continue
                msg = json.loads(raw)
                op, t, d = msg.get("op"), msg.get("t"), msg.get("d") or {}
                if msg.get("s") is not None:
                    seq = msg["s"]
                if op == 10:  # Hello -> Identify
                    heartbeat = max(10, (d.get("heartbeat_interval") or 30000) // 1000 - 5)
                    ws.send_text(json.dumps({
                        "op": 2,
                        "d": {"token": f"QQBot {api.access_token()}",
                              "intents": INTENTS_GROUP_C2C,
                              "shard": [0, 1],
                              "properties": {"$os": "linux", "$browser": "coc-bot",
                                             "$device": "coc-bot"}}}))
                    last_beat = time.time()
                elif op == 0 and t == "READY":
                    session_id = d.get("session_id")
                    log("机器人已上线，session:", session_id)
                elif op == 0 and t in ("GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE"):
                    author = d.get("author") or {}
                    member_openid = author.get("member_openid") or author.get("id")
                    group_openid = d.get("group_openid")
                    # 全量消息模式下只处理 @机器人 的（mentions 里 is_you）
                    if t == "GROUP_MESSAGE_CREATE":
                        mentions = d.get("mentions") or []
                        if not any(m.get("is_you") for m in mentions):
                            continue
                    if group_openid and member_openid:
                        threading.Thread(
                            target=lambda: _safe_handle(cfg, api, group_openid,
                                                        member_openid,
                                                        d.get("content", ""), d.get("id")),
                            daemon=True).start()
                elif op == 7:  # 服务端要求重连
                    raise ConnectionError("服务端要求重连")
                elif op == 9:
                    raise ConnectionError("Identify 无效，检查凭据/意图权限")
        except Exception as e:
            log("WS 连接异常，10 秒后重连:", e)
            if ws:
                ws.close()
            time.sleep(10)


def _safe_handle(cfg, api, g, m, content, msg_id):
    try:
        handle_command(cfg, api, g, m, content, msg_id)
    except Exception as e:
        log("指令处理失败:", e)


def main():
    cfg = load_config()
    bot_db().close()
    if not cfg["appid"] or not cfg["secret"]:
        log("待配置：config.json 里 appid/secret 为空，机器人未启用。"
            "填入 QQ 开放平台的 AppID/AppSecret 后重启服务即可。")
        while True:
            time.sleep(3600)
            cfg = load_config()
            if cfg["appid"] and cfg["secret"]:
                log("检测到凭据已填入，开始连接 QQ…")
                break
    api = QQApi(cfg)
    threading.Thread(target=ws_loop, args=(cfg, api), daemon=True).start()
    log("提醒扫描启动，间隔", cfg["scan_interval_sec"], "秒；夜间免打扰",
        cfg["quiet_start"], "-", cfg["quiet_end"])
    while True:
        try:
            scan_and_remind(cfg, api)
        except Exception as e:
            log("扫描异常:", e)
        time.sleep(cfg["scan_interval_sec"])


if __name__ == "__main__":
    main()
