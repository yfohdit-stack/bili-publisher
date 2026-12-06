"""v131.9 回归：上一轮封禁到点就直接放行，不再"复核一轮"把截止时间续成新的 24 小时。

现场：12-06 06:35 上一轮封禁到期、09:56~11:08 正常投了 21 篇；11:09 起 B站列表
只回部分数据，`quota_ban_until` 的「封禁中」分支把已过期的截止按
`newest + 24h + 15m` 重算，列表里只剩 2~22 篇（其中一部分是人工测试投的）也被
当成还在封禁，截止从 06:35 续到 12-07 06:31→06:34→06:38。

本测试全程用临时配置文件，不碰 data/config.json。

运行：python3 tests/verify_v1319.py
"""
import importlib
import json
import os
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

tmpdir = tempfile.mkdtemp(prefix="cfg1319-")
TMP_CFG = os.path.join(tmpdir, "config.json")
with open(store.CONFIG_PATH, "r", encoding="utf-8") as f:
    BASE_CFG = json.load(f)
store.CONFIG_PATH = TMP_CFG
store.invalidate_config_cache()

A = "acc_698095213"
NOW = time.time()


def write_cfg(**kw):
    cfg = json.loads(json.dumps(BASE_CFG))
    cfg.update({"active_account": A, "accounts": [
        {"id": A, "uname": "26craft", "mid": 698095213},
        {"id": "acc_323733627", "uname": "25craft", "mid": 323733627},
    ]})
    cfg.update(kw)
    with open(TMP_CFG, "w", encoding="utf-8") as f:
        json.dump(cfg, f)
    store.invalidate_config_cache()
    return store.load_config()


def items(n, newest_ago):
    """窗口里 n 篇稿件，最新一篇在 newest_ago 秒前"""
    base = NOW - newest_ago
    return [{"created": base - i * 600} for i in range(n)]


print("\n[1] 封禁已过期：即使列表里还有稿件也直接放行")
cfg = write_cfg(quota_bans={A: NOW - 3600})   # 一小时后之前就该解封
v = quota.quota_ban_until(cfg, items(22, 8 * 3600), hours=24, count=22, limit=49, account_key=A)
check("过期 + 22 篇（未超限）→ 0", v == 0.0, v)
check("落盘也清成 0", store.get_account_ban(A) == 0.0, store.get_account_ban(A))

# 再刷一次，最新稿件时间变了也不能"复活"
cfg = store.load_config()
v2 = quota.quota_ban_until(cfg, items(2, 8 * 3600 + 180), hours=24, count=2, limit=49, account_key=A)
check("连续刷新不会重新续期", v2 == 0.0, v2)

print("\n[2] 统计不完整（trustworthy=False）也照样到点放行")
cfg = write_cfg(quota_bans={A: NOW - 60})
v = quota.quota_ban_until(cfg, [], hours=24, count=0, limit=49, trustworthy=False, account_key=A)
check("信任标记为假 + 已过期 → 0", v == 0.0, v)

print("\n[3] 仍在封禁期内：保持原截止，不动")
future = NOW + 6 * 3600
cfg = write_cfg(quota_bans={A: future})
v = quota.quota_ban_until(cfg, items(5, 3600), hours=24, count=5, limit=49, account_key=A)
check("未到点 → 原值", abs(v - future) < 1, v)

print("\n[4] 真的还超限：照常写入新截止（newest + 24h + 15m）")
cfg = write_cfg(quota_bans={A: 0.0})
newest_ago = 3600
v = quota.quota_ban_until(cfg, items(60, newest_ago), hours=24, count=60, limit=49, account_key=A)
expect = (NOW - newest_ago) + 24 * 3600 + 900
check("超限触发封禁", v > NOW + 23 * 3600, v)
check("截止 = 最新一篇 + 24h15m（±120s）", abs(v - expect) < 120, f"{v} vs {expect}")

print("\n[5] worker：到点直接恢复，恢复前不再预查额度")
worker = importlib.import_module("app.worker")
worker._notify = lambda *a, **k: None
worker._save_quota_paused = lambda: None
calls = {"n": 0}
worker.cached_quota = lambda *a, **k: calls.__setitem__("n", calls["n"] + 1) or {"ok": True}

worker._quota_paused.clear()
worker._quota_paused[A] = {"resume_at": NOW - 10, "last_check": 0.0, "error": ""}
out = worker._maybe_resume_quota(NOW)
check("到期 → 已恢复", out is True)
check("到期不再调用 cached_quota", calls["n"] == 0, calls["n"])
check("暂停表已清空", A not in worker._quota_paused, worker._quota_paused)

worker._quota_paused.clear()
worker._quota_paused[A] = {"resume_at": NOW + 3600, "last_check": 0.0, "error": ""}
out = worker._maybe_resume_quota(NOW)
check("没到点 → 不恢复", out is False and A in worker._quota_paused)

calls["n"] = 0
worker._quota_paused.clear()
worker._quota_paused[A] = {"resume_at": 0.0, "last_check": 0.0, "error": ""}
worker._maybe_resume_quota(NOW)
check("无到期时刻 → 仍按兜底复查（会查一次额度）", calls["n"] == 1, calls["n"])

print("\n[6] 代码里不再有「封禁中顺延」分支 + 版本号")
QP = open(os.path.join(BASE, "app", "quota.py"), encoding="utf-8").read()
check("quota.py 无「封禁中但窗口还有稿件」注释", "封禁中但窗口还有稿件" not in QP)
check("quota.py 到点即清 0", "if saved > 0 and saved <= now:" in QP)
WP = open(os.path.join(BASE, "app", "worker.py"), encoding="utf-8").read()
check("worker 说明 v131.9 到点放行", "v131.9" in WP)
SRV = open(os.path.join(BASE, "app", "server.py"), encoding="utf-8").read()
ver = float(__import__("re").search(r'APP_VERSION = "v([\d.]+)"', SRV).group(1))
check("APP_VERSION ≥ v131.9", ver >= 131.9, ver)

print()
if FAIL:
    print("FAILED %d / %d" % (len(FAIL), len(FAIL) + len(PASS)))
    for f in FAIL:
        print(" - " + f)
    sys.exit(1)
print("v131.9 OK (%d 项)" % len(PASS))
