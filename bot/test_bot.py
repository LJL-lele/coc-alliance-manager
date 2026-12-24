#!/usr/bin/env python3
"""模拟数据测试：指令解析、提醒扫描/去重、夜间免打扰、绑定流程。不连 QQ。"""
import json
import os
import sqlite3
import sys
import tempfile
import time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot

tmp = tempfile.mkdtemp()
bot.BOT_DB = os.path.join(tmp, "bot.db")
league = os.path.join(tmp, "league.db")
c = sqlite3.connect(league)
c.executescript("""
CREATE TABLE users(id INTEGER PRIMARY KEY, username TEXT, display_name TEXT, role TEXT, clan_id INTEGER, player_tag TEXT);
CREATE TABLE clans(id INTEGER PRIMARY KEY, name TEXT, tag TEXT, level INTEGER,
  leader_name TEXT, member_count INTEGER, member_max INTEGER, war_league TEXT,
  war_wins INTEGER, war_streak INTEGER, capital_level INTEGER, join_type TEXT,
  th_required INTEGER, description TEXT);
CREATE TABLE seasons(id INTEGER PRIMARY KEY, year INTEGER, month INTEGER, clan_id INTEGER);
CREATE TABLE members(id INTEGER PRIMARY KEY, season_id INTEGER, name TEXT, level INTEGER, status TEXT);
CREATE TABLE snapshots(id INTEGER PRIMARY KEY, tag TEXT, ts INTEGER, data TEXT, user_id INTEGER);
CREATE TABLE user_clans(user_id INTEGER, clan_id INTEGER, role TEXT, PRIMARY KEY(user_id,clan_id));
INSERT INTO users VALUES(1,'乐之城','乐之城','clan_leader',1,'#LEZHI123'),(2,'芳菲尽','芳菲尽','member',1,''),
  (3,'小烨','小烨','clan_leader',2,''),(4,'杰杰','杰杰','member',2,''),
  (5,'飞蛾','飞蛾','co_leader',2,''),
  (6,'新成员甲','新成员甲','member',2,'#ABC123XYZ'),
  (7,'自注册乙','自注册乙','elder',1,'#DEF456UVW');
INSERT INTO user_clans VALUES(1,1,'clan_leader'),(2,1,'member'),(3,2,'clan_leader'),
  (4,2,'member'),(5,2,'co_leader'),(5,1,'co_leader'),(6,2,'member'),(7,1,'elder');
INSERT INTO clans VALUES(1,'今朝Ace','#2LU2UQQ80',25,'乐之城',50,50,'大师杯联赛2',195,1,10,'任何人可加入',13,''),
  (2,'开心一家人','#2YLJYQJJ9',21,'小烨',45,50,'水晶杯联赛1',158,0,10,'任何人可加入',8,'');
INSERT INTO seasons VALUES(1,2027,1,1),(2,2027,1,2);
INSERT INTO members VALUES(1,1,'乐之城',170,'已报名'),(2,1,'芳菲尽',131,'已报名'),
  (3,2,'小烨',128,'已报名');
""")
now = int(time.time())
# 乐之城：天鹰火炮(1000027?)用大本营1000001已到期 + 加农炮1000008未到期
data = {"timestamp": now - 3600,
        "buildings": [{"data": 1000001, "lvl": 19, "timer": 1800},      # 已到期
                      {"data": 1000008, "lvl": 21, "timer": 90000}],    # 未到期
        "heroes": [{"data": 28000000, "lvl": 100, "timer": 100}]}       # 已到期
c.execute("INSERT INTO snapshots VALUES(1,'#LEZHI123',?,?,1)", (now - 3600, json.dumps(data)))
data6 = {"timestamp": now - 600, "tag": "#ABC123XYZ",
         "buildings": [{"data": 1000001, "lvl": 17}]}
c.execute("INSERT INTO snapshots VALUES(2,'#ABC123XYZ',?,?,6)", (now - 600, json.dumps(data6)))
c.commit(); c.close()

cfg = dict(bot.DEFAULTS)
cfg.update({"league_db": league,
            "app_py": os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app.py")})

# 1. 指令解析
assert bot.parse_command("<@ABC123> 绑定 乐之城") == ("绑定", "乐之城")
assert bot.parse_command("我的升级") == ("我的升级", "")
assert bot.parse_command("<@X> 联赛") == ("联赛", "")
assert bot.parse_command("联盟") == ("联盟", "")
assert bot.parse_command("联盟情况") == ("联盟情况", "")
assert bot.parse_command("随便聊聊")[0] is None
print("指令解析 OK")

# 2. 名称映射
assert bot.item_name(cfg, 1000001) == "大本营", bot.item_name(cfg, 1000001)
print("ID 中文名 OK:", bot.item_name(cfg, 1000001), bot.item_name(cfg, 1000008))

# 3. 绑定 + 我的升级 + 联赛（假 api 捕获发送）
sent = []
class FakeApi:
    def send_group(self, g, content, msg_id=None, markdown=False):
        sent.append((g, content, msg_id, markdown))
api = FakeApi()
bot.handle_command(cfg, api, "group1", "memberA", "<@bot> 绑定 乐之城", "msg1")
assert "已绑定" in sent[-1][1], sent[-1]
bot.handle_command(cfg, api, "group1", "memberA", "我的升级", "msg2")
assert "大本营" in sent[-1][1] and "已完成" in sent[-1][1], sent[-1]
bot.handle_command(cfg, api, "group1", "memberB", "绑定 不存在的人", "msg3")
assert "没找到" in sent[-1][1]
bot.handle_command(cfg, api, "group1", "memberA", "联赛", "msg4")
assert "今朝Ace 已报名 2 人" in sent[-1][1] and "开心一家人 已报名 1 人" in sent[-1][1], sent[-1]
bot.handle_command(cfg, api, "group1", "memberA", "联盟", "msg4b")
assert "共 2 个部落" in sent[-1][1] and "今朝Ace" in sent[-1][1] \
    and "开心一家人" in sent[-1][1] and "网站账号 7 个" in sent[-1][1], sent[-1]
assert "联赛报名2人" in sent[-1][1] and "联赛报名1人" in sent[-1][1], sent[-1]
# 多部落任职：飞蛾双部落绑定/部落/上下文
bot.handle_command(cfg, api, "group1", "memberF", "绑定 飞蛾", "msg4c")
assert "开心一家人·副首领" in sent[-1][1] and "今朝Ace·副首领" in sent[-1][1], sent[-1]
bot.handle_command(cfg, api, "group1", "memberF", "部落", "msg4d")
assert "今朝Ace" in sent[-1][1] and "开心一家人" in sent[-1][1] and "同时在以上部落任职" in sent[-1][1], sent[-1]
ctx = bot.user_context_text(cfg, "memberF")
assert "所属部落与职位" in ctx and "各部落联赛状态" in ctx, ctx
print("多部落任职 OK")
print("绑定/查询/联赛/联盟指令 OK")

# 4. 提醒扫描：到期合并一条 + 去重
cfg["quiet_start"], cfg["quiet_end"] = 23, 8
# 强制非夜间：临时改免打扰为不可能区间
cfg["quiet_start"] = cfg["quiet_end"] = 0
sent.clear()
n = bot.scan_and_remind(cfg, api)
due_msgs = [s for s in sent if "升好了" in s[1]]
assert len(due_msgs) == 1, sent
assert "大本营 19级" in due_msgs[0][1] and '<qqbot-at-user id="memberA" />' in due_msgs[0][1], due_msgs
sent.clear()
bot.scan_and_remind(cfg, api)
assert not [s for s in sent if "升好了" in s[1]], "去重失败"
print("升级提醒合并+去重 OK:", due_msgs[0][1])

# 5. 夜间免打扰判断
cfg["quiet_start"], cfg["quiet_end"] = 23, 8
assert bot.in_quiet_hours(cfg, datetime(2026, 12, 24, 23, 30))
assert bot.in_quiet_hours(cfg, datetime(2026, 12, 25, 3, 0))
assert not bot.in_quiet_hours(cfg, datetime(2026, 12, 25, 8, 0))
assert not bot.in_quiet_hours(cfg, datetime(2026, 12, 24, 20, 0))
print("夜间免打扰 OK")

# 6. 解绑
bot.handle_command(cfg, api, "group1", "memberA", "解绑", "msg5")
assert "已解绑" in sent[-1][1]
assert bot.collect_due(cfg) == {}
print("解绑 OK")
# 7. AI 聊天：无 key 友好提示
bot.handle_command(cfg, api, "group1", "memberA", "天鹰火炮先升还是投石炮先升", "msg6")
assert "待盟主开启" in sent[-1][1], sent[-1]
print("AI 无 key 提示 OK")

# 8. AI 聊天：mock 接口，验证上下文注入/限流/历史
cfg["ai_api_key"] = "test-key"
cfg["ai_daily_limit_per_user"] = 2
bot.handle_command(cfg, api, "group1", "memberA", "绑定 乐之城", "msg7")
captured = {}
def fake_ai_http(c, payload):
    captured.update(payload)
    return {"content": "先升天鹰火炮，范围伤害更值。"}
bot._ai_http = fake_ai_http
bot.handle_command(cfg, api, "group1", "memberA", "我工人什么时候空闲", "msg8")
assert "先升天鹰火炮" in sent[-1][1], sent[-1]
sys_msgs = " ".join(m["content"] for m in captured["messages"] if m["role"] == "system")
assert "今朝Ace" in sys_msgs and "开心一家人" in sys_msgs and "共 2 个部落" in sys_msgs, sys_msgs
assert "乐之城" in sys_msgs and "大本营 19 本" in sys_msgs, sys_msgs
assert "已报名" in sys_msgs  # 联赛状态/人数注入
assert captured["model"] == "deepseek-chat" and captured["max_tokens"] == 500
print("AI 上下文注入 OK")
# 历史上下文带入第二轮
bot.handle_command(cfg, api, "group1", "memberA", "那投石炮呢", "msg9")
roles = [m["role"] for m in captured["messages"]]
assert roles.count("assistant") == 1 and roles.count("user") == 2, roles
print("AI 历史上下文 OK")
# 每人每天上限 2 次，第 3 次被限流
bot.handle_command(cfg, api, "group1", "memberA", "再问一个", "msg10")
assert "次数用完" in sent[-1][1], sent[-1]
print("AI 限流 OK")
# API 失败降级且不扣次数
cfg["ai_daily_limit_per_user"] = 30
def boom(c, payload):
    raise RuntimeError("mock down")
bot._ai_http = boom
before = bot._ai_usage_count("memberA")
bot.handle_command(cfg, api, "group1", "memberA", "还在吗", "msg11")
assert "卡了一下" in sent[-1][1], sent[-1]
assert bot._ai_usage_count("memberA") == before
print("AI 失败降级 OK")
# 指令优先，不走 AI
bot.handle_command(cfg, api, "group1", "memberA", "联赛", "msg12")
assert "今朝Ace 已报名 2 人" in sent[-1][1] and "开心一家人 已报名 1 人" in sent[-1][1], sent[-1]
print("指令优先于 AI OK")
# 9. 联网搜索：工具调用链路（mock 搜索+模型调工具）
cfg["ai_daily_limit_per_user"] = 30
bot.web_search = lambda c, q: [{"title": "19本流派攻略", "snippet": "锅炉弓箭流强势",
                                "url": "https://example.com"}]
calls = {"n": 0}
def tool_ai_http(c, payload):
    calls["n"] += 1
    if calls["n"] == 1:
        assert payload.get("tools"), "应带 web_search 工具"
        return {"content": "", "tool_calls": [
            {"id": "call1", "type": "function",
             "function": {"name": "web_search",
                          "arguments": '{"query": "部落冲突 19本 流派"}'}}]}
    tool_msgs = [m for m in payload["messages"] if m["role"] == "tool"]
    assert tool_msgs and "锅炉弓箭流" in tool_msgs[0]["content"], tool_msgs
    return {"content": "据网上攻略，19本锅炉弓箭流很强。"}
bot._ai_http = tool_ai_http
bot.handle_command(cfg, api, "group1", "memberA", "19本现在什么流派强", "msg13")
assert "据网上攻略" in sent[-1][1], sent[-1]
print("AI 联网搜索工具调用 OK")

# 10. 关键词预搜索兜底：模型没调工具时自动搜索重答
calls2 = {"n": 0}
def lazy_ai_http(c, payload):
    calls2["n"] += 1
    if calls2["n"] == 1:
        return {"content": "这个我不熟。"}
    assert any("锅炉弓箭流" in (m.get("content") or "")
               for m in payload["messages"]), payload["messages"]
    return {"content": "查到了，据网上攻略锅炉弓箭流强。"}
bot._ai_http = lazy_ai_http
bot.handle_command(cfg, api, "group1", "memberA", "19本配兵推荐一下", "msg14")
assert "查到了" in sent[-1][1], sent[-1]
print("AI 关键词预搜索兜底 OK")
# 11. 自注册账号绑定：标签绑定 / 用户名绑定 / 防冒绑 / 解绑重绑
bot.handle_command(cfg, api, "group2", "memberNew", "绑定 #abc123xyz", "msg15")
assert "已绑定「新成员甲」" in sent[-1][1], sent[-1]
assert "开心一家人·成员" in sent[-1][1] and "17本" in sent[-1][1] \
    and "#ABC123XYZ" in sent[-1][1], sent[-1]
print("标签绑定自注册账号 OK:", sent[-1][1])
# 冒绑：别人 QQ 绑同一账号（用户名方式）被拒
bot.handle_command(cfg, api, "group2", "memberEvil", "绑定 新成员甲", "msg16")
assert "已被其他 QQ 绑定" in sent[-1][1] and "盟主" in sent[-1][1], sent[-1]
# 冒绑：标签方式同样被拒
bot.handle_command(cfg, api, "group2", "memberEvil", "绑定 #ABC123XYZ", "msg16b")
assert "已被其他 QQ 绑定" in sent[-1][1], sent[-1]
print("防冒绑 OK")
# 同一 QQ 换绑其他账号：先解绑提示
bot.handle_command(cfg, api, "group2", "memberNew", "绑定 自注册乙", "msg17")
assert "先发「解绑」" in sent[-1][1], sent[-1]
# 解绑后可绑新账号（用户名方式，自注册）
bot.handle_command(cfg, api, "group2", "memberNew", "解绑", "msg18")
assert "已解绑" in sent[-1][1], sent[-1]
bot.handle_command(cfg, api, "group2", "memberNew", "绑定 自注册乙", "msg19")
assert "已绑定「自注册乙」" in sent[-1][1] and "今朝Ace·长老" in sent[-1][1] \
    and "#DEF456UVW" in sent[-1][1], sent[-1]
print("解绑重绑+用户名绑定自注册 OK")
# 同账号重复绑定幂等（更新提醒群）
bot.handle_command(cfg, api, "group3", "memberNew", "绑定 #DEF456UVW", "msg20")
assert "已绑定「自注册乙」" in sent[-1][1] and "提醒群已更新" in sent[-1][1], sent[-1]
# 不存在的标签
bot.handle_command(cfg, api, "group2", "memberX", "绑定 #ZZZ999", "msg21")
assert "没找到标签" in sent[-1][1], sent[-1]
# 帮助含两种绑定方式
bot.handle_command(cfg, api, "group2", "memberX", "帮助", "msg22")
assert "绑定 #玩家标签" in sent[-1][1] and "自己注册" in sent[-1][1], sent[-1]
print("帮助文案 OK")
# 12. 查任意成员：指令 / AI 上下文人名匹配 / 导入统计
assert bot.parse_command("<@X> 查 乐之城") == ("查", "乐之城")
bot.handle_command(cfg, api, "group2", "memberX", "查 乐之城", "msg23")
assert "今朝Ace·首领" in sent[-1][1] and "已导入数据" in sent[-1][1] \
    and "19本" in sent[-1][1] and "已报名" in sent[-1][1] \
    and "已绑定QQ" in sent[-1][1], sent[-1]
print("查已导入成员 OK:", sent[-1][1])
bot.handle_command(cfg, api, "group2", "memberX", "查 芳菲尽", "msg24")
assert "未导入村庄数据" in sent[-1][1] and "未绑定QQ" in sent[-1][1], sent[-1]
bot.handle_command(cfg, api, "group2", "memberX", "查 新成员", "msg25")  # 模糊
assert "新成员甲" in sent[-1][1] and "17本" in sent[-1][1], sent[-1]
bot.handle_command(cfg, api, "group2", "memberX", "查 不存在的人", "msg26")
assert "没找到成员" in sent[-1][1], sent[-1]
# 问题文本人名匹配：多人、上限、部落名不误报
found = bot.find_members_in_text(cfg, "乐之城和芳菲尽谁导入数据了")
assert [u["username"] for u in found] == ["乐之城", "芳菲尽"], found
assert bot.find_members_in_text(cfg, "今朝Ace多少人导入了") == []
stats = bot.import_stats_text(cfg, "今朝Ace多少人导入了")
assert "今朝Ace 已导入1/4人" in stats and "开心一家人 已导入1/4人" in stats, stats
stats2 = bot.import_stats_text(cfg, "今朝Ace谁还没导入")
assert "今朝Ace未导入3人" in stats2 and "芳菲尽" in stats2, stats2
print("导入统计/未导入名单 OK")
# AI 问任意成员：上下文注入该成员摘要+导入统计
captured2 = {}
def member_ai_http(c, payload):
    captured2.update(payload)
    return {"content": "乐之城已经导入了，19本。"}
bot._ai_http = member_ai_http
bot.handle_command(cfg, api, "group2", "memberF", "乐之城导入数据了吗", "msg27")
sys2 = " ".join(m["content"] for m in captured2["messages"] if m["role"] == "system")
assert "问题中提到的成员实时数据" in sys2 and "乐之城" in sys2 \
    and "已导入数据" in sys2 and "19本" in sys2, sys2
assert "导入统计" in sys2 and "今朝Ace 已导入1/4人" in sys2, sys2
assert "不要推说查不到" in sys2, sys2
print("AI 查任意成员上下文注入 OK")
print("ALL TESTS PASSED")
