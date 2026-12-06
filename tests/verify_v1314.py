"""v131.4 回归：封禁归属不串号 + 等待时长 24h15m + 横幅仍是红色 ban 样式。

背景：v131.3 为修「一个号被封、另一个号也显示封禁」，把顶层 `quota_ban_until` 一律清零，
结果真被封那个号的封禁信息也丢了（`ban_until=0`），横幅从红色 `ban` 退化成蓝色 `quota`
（额度满样式）。这里同时锁三件事：
  1. 迁移必须按 `quota_paused` 的 resume_at 找到真正被封的账号写进桶；
  2. 未触发的账号读不到任何封禁；
  3. 封禁截止 = 窗口内最新一篇 + 24h + 15 分钟；前端据此走 ban（红色）分支。

全程用临时配置文件，不碰 data/config.json。

运行：python3 tests/verify_v1314.py
"""
import importlib
import json
import os
import subprocess
import sys
import tempfile
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✓ " if cond else "  ✗ ") + name + (f"   [{extra}]" if extra and not cond else ""))


store = importlib.import_module("app.store")
quota = importlib.import_module("app.quota")

tmpdir = tempfile.mkdtemp(prefix="cfg1314-")
TMP_CFG = os.path.join(tmpdir, "config.json")
with open(store.CONFIG_PATH, "r", encoding="utf-8") as f:
    base = json.load(f)
store.CONFIG_PATH = TMP_CFG

A, B = "acc_698095213", "acc_323733627"
NOW = time.time()
BAN = NOW + 20 * 3600          # 20 小时后解封
ACE = [{"id": A, "mid": 698095213, "uname": "26craft", "cookie": {}, "added_at": 1},
       {"id": B, "mid": 323733627, "uname": "25craft", "cookie": {}, "added_at": 2}]


def write_cfg(**kw):
    cfg = json.loads(json.dumps(base))
    cfg.update({"active_account": A, "accounts": ACE, "quota_bans": {},
                "quota_ban_until": 0.0, "quota_paused": {}})
    cfg.update(kw)
    with open(TMP_CFG, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    store.invalidate_config_cache()


print("\n[1] 迁移按 quota_paused 归位：封禁回到真正被封的号")
# A 被封，顶层与 A 的 resume_at 同源；active 已经切到 B
write_cfg(active_account=B, quota_ban_until=BAN,
          quota_paused={A: {"resume_at": BAN, "error": ""}})
cfg = store.load_config()
bans = cfg.get("quota_bans") or {}
check("A 拿到封禁", abs(float(bans.get(A) or 0) - BAN) < 1, str(bans))
check("B 没有被塞封禁", float(bans.get(B) or 0) == 0.0, str(bans))
check("顶层已清零", float(cfg.get("quota_ban_until") or 0) == 0.0)
check("get_account_ban(A) 读到", abs(store.get_account_ban(A) - BAN) < 1)
check("get_account_ban(B) 为 0", store.get_account_ban(B) == 0.0)

print("\n[2] 没有 quota_paused 线索时退回当前激活账号（仍然只写桶）")
write_cfg(active_account=A, quota_ban_until=BAN, quota_paused={})
cfg = store.load_config()
bans = cfg.get("quota_bans") or {}
check("归到当前激活账号 A", abs(float(bans.get(A) or 0) - BAN) < 1, str(bans))
check("B 仍然干净", float(bans.get(B) or 0) == 0.0)
check("顶层清零", float(cfg.get("quota_ban_until") or 0) == 0.0)

print("\n[3] 封禁截止 = 最新一篇 + 24h + 15 分钟")
write_cfg()
newest = NOW - 3600.0            # 最新一篇发布于 1 小时前
items = [{"created": newest, "status": "已发布"}]
items += [{"created": newest - i * 60, "status": "已发布"} for i in range(1, 52)]
ban = quota.quota_ban_until(store.load_config(), items, 24, 52, 50,
                            trustworthy=True, account_key=A)
expect = newest + 24 * 3600 + 15 * 60
check("截止时刻含 15 分钟缓冲", abs(ban - expect) < 2, f"{ban - expect:.1f}s")
check("缓冲常量是 15 分钟", quota.BAN_BUFFER_SECS == 900, str(quota.BAN_BUFFER_SECS))
check("写进了 A 的桶", abs(store.get_account_ban(A) - expect) < 2)
check("B 不受影响", store.get_account_ban(B) == 0.0)

print("\n[4] 前端：有 ban_until 时走红色 ban 分支")
app_js = open(os.path.join(BASE, "web", "app.js"), encoding="utf-8").read()


def extract(marker):
    i = app_js.index(marker)
    j = app_js.index("{", i)
    depth = 0
    while True:
        ch = app_js[j]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                break
        j += 1
    return app_js[i:j + 1]


harness = r"""
let els = {};
function $(id) { if (!els[id]) els[id] = {hidden: true, textContent: "", style: {width: ""}, dataset: {}}; return els[id]; }
function humanWait(s) { return Math.max(1, Math.round(s)) + " 分钟"; }
let state = {
  tasks: [{status: "queued"}],
  accounts: [{id: "acc_698095213", uname: "26craft", active: true},
             {id: "acc_323733627", uname: "25craft", active: false}],
  activeAccount: "acc_698095213",
  paused: false, pauseReason: "",
  accountPauseReason: "quota", accountPauseError: "",
  quotaResumeAt: __BAN__, quotaBanUntil: __BAN__, coverResumeAt: 0, accountRateUntil: 0,
  rateUntil: 0, rateWait: 60,
};
__HELPER__
__FN__
const box = $("rateBanner");
Date.now = () => __NOW__ * 1000;
renderRateBanner();
console.log(JSON.stringify({mode: box.dataset.mode, hidden: !!box.hidden,
  title: els["rateTitle"].textContent}));
"""
js = (harness.replace("__HELPER__", extract("  function activeAccountLabel() {"))
             .replace("__FN__", extract("  function renderRateBanner() {"))
             .replace("__BAN__", str(BAN)).replace("__NOW__", str(NOW)))
tmp = os.path.join(tmpdir, "b.js")
open(tmp, "w", encoding="utf-8").write(js)
r = subprocess.run(["node", tmp], capture_output=True, text=True, timeout=60)
if r.returncode != 0:
    print(r.stdout, r.stderr)
    sys.exit("node 跑横幅逻辑失败")
out = json.loads(r.stdout)
check("横幅可见", not out["hidden"], str(out))
check("dataset.mode = ban（红色样式）", out["mode"] == "ban", str(out["mode"]))
check("标题点名被封账号", "26craft" in out["title"], out["title"])

css = open(os.path.join(BASE, "web", "style.css"), encoding="utf-8").read()
check("CSS 里 ban 模式是红色系",
      '.rate-banner[data-mode="ban"]' in css and "#d9534f" in css)

print("\n[5] 版本")
srv = open(os.path.join(BASE, "app", "server.py"), encoding="utf-8").read()
ver = [ln.split('"')[1] for ln in srv.splitlines() if "APP_VERSION =" in ln][0]
check("版本 >= v131.4", tuple(int(x) for x in ver.lstrip("v").split(".")) >= (131, 4), ver)
html = open(os.path.join(BASE, "web", "index.html"), encoding="utf-8").read()
tag = ver.lstrip("v").replace(".", "")
check("?v= 同步", f"app.js?v={tag}" in html and f"style.css?v={tag}" in html, tag)

print("\n" + "=" * 56)
print(f"通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
if FAIL:
    print("失败：" + "、".join(FAIL))
    sys.exit(1)
