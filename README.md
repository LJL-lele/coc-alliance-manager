# ⚔️ 部落冲突联盟管理（CoC Alliance Manager）

一套为《部落冲突》联盟自建的成员管理网站 + QQ 机器人：多部落、多职位、联赛报名、村庄数据导入可视化、流派库、阵型库，以及升级完成 QQ 群提醒和 AI 聊天。

> 纯 Python 标准库实现，零第三方依赖，一台 1GB 内存的小服务器就能跑。

## ✨ 功能清单

### 网站

- **多部落管理**：联盟下任意多个部落，部落资料卡（等级 / 标签 / 联赛段位 / 首领 / 都城进度等，盟主和首领可编辑）
- **一人多部落任职**：同一账号可同时属于多个部落、在不同部落担任不同职位
- **五级权限**：联盟盟主 > 首领 > 副首领 > 长老 > 成员，职位由盟主统一分配；权限按所在部落判定
- **联赛报名**：按月赛季、历史保留；成员一键报名（多部落可选报哪个），首领/副首领管理名单
- **村庄管理**：导入游戏官方 JSON 导出数据，生成可视化面板
  - 完成度百分比（建筑 / 陷阱 / 英雄 / 实验室 / 战宠 / 装备 / 夜世界 / 城墙）
  - 升级倒计时：建筑工人 / 实验室 / 战宠屋 / 夜世界工人 / 星空实验室各队列忙碌与空闲一目了然
  - 建筑、兵种、法术、英雄、战宠、装备图标网格（本地图标缓存，满级绿框）
  - 升级计划建议（未满级项按完成度排序，附下一级时间与花费）
- **流派推荐**：7–19 本共 107 套流派（国服中文名核对），详情页含配兵图标、法术、攻城机器、分步打法，并提供官方一键配兵链接（CopyArmy）
- **阵型库**：按大本营 / 风格 / 服务器筛选，阵型图、复制阵型码、成员共建投稿
- **注册控制**：盟主可开关注册；注册时必须选择所在部落并导入村庄 JSON，玩家标签自动绑定防冒领
- 深色金色 UI，桌面左侧边栏 + 手机底部导航，页面返回栈

### QQ 机器人（官方 QQ 开放平台）
- **升级完成提醒**：村庄数据导入后，建筑/实验室/战宠升级完成自动 @成员（合并提醒、夜间免打扰、每日上限防刷屏）
- **工人闲置 / 联赛报名提醒**
- **指令**：`绑定 游戏名` 或 `绑定 #玩家标签`、`解绑`、`我的升级`、`查 游戏名`、`联赛`、`部落`、`联盟`、`流派 [大本营]`、`帮助`（防冒绑：账号被他人绑定不可抢绑）
- **AI 聊天**：接入 DeepSeek（OpenAI 兼容接口可换），上下文注入联盟实时数据（部落数、各部落人数、导入/报名统计、提问者与被问成员的村庄摘要），可自然语言问「乐之城导入数据了吗」「联盟有几个部落」
- **联网搜索**：AI 可自动搜索最新流派攻略（360 搜索为主、必应中国备用，带缓存）

## 🛠 技术栈

| 层 | 选型 |
|---|---|
| 后端 | Python 3 标准库（`http.server` + `sqlite3`），单文件 `app.py` |
| 前端 | 服务端内嵌 HTML/CSS/JS，无构建步骤 |
| 数据库 | SQLite（`league.db`，网站与机器人共享，机器人只读） |
| 部署 | systemd 守护 + nginx 反向代理 + HTTPS |
| 机器人 | 纯标准库手写 WebSocket 客户端连 QQ 开放平台网关 |
| 游戏数据 | ClashKing 公开静态数据（ID→名称/满级/升级时间），图标本地缓存 |

## 📁 目录结构

```
.
├── app.py                  # 网站全部后端+前端（单文件）
├── strategies.json         # 流派库数据（107 套，可直接编辑更新）
├── bases_import.json       # 阵型库导入数据（带来源标注）
├── fetch_icons.py          # 从 ClashKing CDN 拉取建筑/兵种图标到本地缓存
├── tutorial/               # JSON 导入教程截图（见该目录说明）
└── bot/
    ├── bot.py              # QQ 机器人（提醒+指令+AI聊天+联网搜索）
    ├── test_bot.py         # 机器人模拟测试
    ├── config.example.json # 机器人配置模板（复制为 config.json 填密钥）
    └── README.md           # 机器人单独说明
```

## 🚀 部署步骤

### 1. 服务器要求
- Linux（Ubuntu 22.04+ 验证过），Python 3.10+，内存 ≥ 512MB，磁盘 ≥ 1GB
- nginx（反向代理 + HTTPS）

### 2. 网站
```bash
mkdir -p /opt/coc-league
cp app.py strategies.json bases_import.json fetch_icons.py /opt/coc-league/
cd /opt/coc-league
# 首次启动前写入盟主初始密码（admin 账号）
echo '你的强密码' > admin_password.txt && chmod 600 admin_password.txt
python3 fetch_icons.py   # 可选：拉取图标到 icons/ 本地缓存
python3 app.py           # 默认监听 127.0.0.1:8081
```
systemd 服务示例 `/etc/systemd/system/coc-league.service`：
```ini
[Unit]
Description=CoC Alliance Manager
After=network.target
[Service]
WorkingDirectory=/opt/coc-league
ExecStart=/usr/bin/python3 /opt/coc-league/app.py
Restart=always
[Install]
WantedBy=multi-user.target
```
```bash
systemctl enable --now coc-league
```

### 3. nginx 反向代理 + HTTPS
```nginx
location /coc/ {
    proxy_pass http://127.0.0.1:8081/;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
}
```
HTTPS 推荐用域名 + Let's Encrypt（certbot / acme.sh）；无域名时可用 IP 证书（Let's Encrypt shortlived profile，acme.sh 支持自动续期）。注意：服务器在国内时，域名指向需 ICP 备案，免费子域名通常无法备案。

### 4. QQ 机器人（可选）
1. 到 [QQ 开放平台](https://q.qq.com) 注册个人开发者（需实名），创建机器人，**类型选「公域」**，保存 AppID / AppSecret（只显示一次）
2. 沙箱阶段只能进 ≤20 人小群（群主需为机器人创建者）；成员分批进小群即可。正式发布审核后可进大群
3. 群设置里开启「机器人主动在群聊内发言」
4. 配置机器人：
```bash
mkdir -p /opt/coc-bot
cp bot/bot.py /opt/coc-bot/
cp bot/config.example.json /opt/coc-bot/config.json
# 编辑 config.json 填 appid / secret / site_url，AI 聊天填 ai_api_key
chmod 600 /opt/coc-bot/config.json
```
5. systemd 服务 `coc-bot` 同理守护 `bot.py`，`systemctl enable --now coc-bot`

AI 聊天用 DeepSeek：在 [platform.deepseek.com](https://platform.deepseek.com) 注册充值几元，创建 API Key 填入 `ai_api_key`；也可改 `ai_base_url` / `ai_model` 换其他 OpenAI 兼容服务。

## 📖 使用说明

1. **盟主**用 `admin` + 初始密码登录，在「联盟管理」创建部落、分配成员部落与职位、开关注册
2. **成员注册**：选所在部落 + 粘贴村庄 JSON（游戏内 设置 → 更多设置 → 数据导出 → 以 JSON 格式导出村庄数据 → 复制），注册即完成数据导入
3. **联赛**：首页一键报名当月/下月联赛（每月 7 号后报下月）
4. **QQ 绑定**：小群里 @机器人 发 `绑定 游戏名` 或 `绑定 #玩家标签`，之后升级完成会自动提醒；每次安排好升级后回网站重新导入 JSON，提醒才准
5. 导入的 JSON 只含村庄建筑等级与玩家标签，不含账号密码

## 🖼 截图

<img width="1280" height="658" alt="image" src="https://github.com/user-attachments/assets/a4a03da1-5fd6-4b6a-90d6-659483c21c81" />
<img width="1263" height="661" alt="image" src="https://github.com/user-attachments/assets/d8ed65d7-b203-4137-99cc-14081ec03976" />
<img width="1273" height="655" alt="image" src="https://github.com/user-attachments/assets/e88269b2-7a0c-46c5-9e53-c5e3065cc889" />
<img width="1271" height="668" alt="image" src="https://github.com/user-attachments/assets/1a6a1cfb-d216-4706-a93e-47a795e5837e" />
<img width="2560" height="1327" alt="image" src="https://github.com/user-attachments/assets/7d54db53-c02f-4b2f-9486-b146a6a977dd" />




## ⚠️ 注意事项

- **密钥安全**：`config.json`、`admin_password.txt`、数据库文件切勿提交到 Git（已在 `.gitignore` 中排除）；AppSecret / API Key 泄露后立即在平台轮换
- **数据合规**：流派与阵型数据来自公开攻略并标注来源；尊重各站点 robots 规则（如 coc.daozishule.cn 禁止 AI 抓取阵型页，本项目未抓取其内容，阵型库为成员共建 + 合规来源导入）
- 游戏图标与静态数据来自 ClashKing 公开资源，版权归 Supercell 与原作者所有；本项目为粉丝自用工具，与 Supercell 无关
- 村庄 JSON 导入依赖游戏官方导出功能；游戏大版本更新后，`strategies.json` 与图标/ID 数据表需同步更新

## 📄 License

MIT（游戏相关素材版权归其各自权利人）
