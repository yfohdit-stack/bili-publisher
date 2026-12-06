"""v132 回归：10 分钟窗口节流要出现在横幅/账号卡里，不能再「横幅消失像卡死」。

现场：14:49:13~14:51:12 连投 10 篇后 26craft 被 `_blocked_accounts()` 按
`WINDOW_SECS=600` / `WINDOW_MAX=10` 跳过，队列停在 queued；但
`account_blocks_snapshot()` 只汇总封禁/额度/封面/限流，`blocked_accounts` 是空对象，
顶部横幅整条 hidden，界面只剩「排队中」。

本测试全程用临时配置与临时历史文件，不碰 data/。

运行：python3 tests/verify_v132.py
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

tmpdir = tempfile.mkdtemp(prefix="cfg132-")
TMP_CFG = os.path.join(tmpdir, "config.json")
with open(store.CONFIG_PATH, "r", encoding="utf-8") as f:
    BASE_CFG = json.load(f)
store.CONFIG_PATH = TMP_CFG
store.invalidate_config_cache()

A = "acc_698095213"
B = "acc_323733627"
NOW = time.time()


def write_cfg(**kw):
    cfg = json.loads(json.dumps(BASE_CFG))
    cfg.update({"active_account": A, "accounts": [
        {"id": A, "uname": "26craft", "mid": 698095213},
        {"id": B, "uname": "25craft", "mid": 323733627},
    ], "quota_bans": {}, "quota_ban_until": 0, "quota_paused": {}, "paused_queue": False})
    cfg.update(kw)
    with open(TMP_CFG, "w", encoding="utf-8") as f:
        json.dump(cfg, f)
    store.invalidate_config_cache()
    return store.load_config()


worker = importlib.import_module("app.worker")
server = importlib.import_module("app.server")

TMP_HIST = os.path.join(tmpdir, "upload_history.json")
worker.HISTORY_FILE = TMP_HIST


def set_hist(times, acc=A):
    with open(TMP_HIST, "w", encoding="utf-8") as f:
        json.dump({"by": {acc: list(times)}}, f)


def put(n, newest_ago):
    """窗口内 n 篇，间隔 20 秒，最新一篇在 newest_ago 秒前"""
    return [NOW - newest_ago - i * 20 for i in range(n)][::-1]


print("\n— 1. 窗口满时 account_pause_info 报 window —")
cfg = write_cfg()
set_hist(put(10, 30))
worker._account_wait.clear()
info = worker.account_pause_info(A, cfg)
check("reason == window", info["reason"] == "window", info["reason"])
check("window_until 在将来", info["window_until"] > NOW, info["window_until"])
check("window_used == 10", info["window_used"] == 10, info["window_used"])
check("window_limit == 10", info["window_limit"] == 10, info["window_limit"])
check("window_secs == 600", info["window_secs"] == 600, info["window_secs"])
exp = min(put(10, 30)) + worker.WINDOW_SECS
check("window_until ≈ 最早一篇 + 600s", abs(info["window_until"] - exp) <= 2,
      f"{info['window_until'] - exp:.1f}")

print("\n— 2. 窗口未满不报 —")
set_hist(put(9, 30))
info = worker.account_pause_info(A, cfg)
check("9 篇时 reason 为空", info["reason"] == "", info["reason"])
check("9 篇时 window_until == 0", info["window_until"] == 0.0, info["window_until"])

print("\n— 3. 与 worker 主循环判定一致 —")
set_hist(put(10, 30))
check("_blocked_accounts 阻塞该账号", A in worker._blocked_accounts())
snap = worker.account_blocks_snapshot(cfg)
check("snapshot 里也有该账号", A in snap, list(snap))
check("snapshot 条目带 window_until", float(snap.get(A, {}).get("window_until") or 0) > NOW)
check("_blocked_accounts 只挡该账号，不牵连 25craft", B not in worker._blocked_accounts(),
      list(worker._blocked_accounts()))

print("\n— 4. 封禁优先于节流 —")
set_hist(put(10, 30))
cfg2 = write_cfg(quota_bans={A: NOW + 3600})
info2 = worker.account_pause_info(A, cfg2)
check("有封禁时 reason == quota", info2["reason"] == "quota", info2["reason"])
check("封禁时 ban_until 仍返回", info2["ban_until"] > NOW)

print("\n— 5. /api/tasks 的 queue 带窗口字段 —")
cfg3 = write_cfg()
set_hist(put(10, 30))
qp = server._queue_payload(cfg3, A)
for k in ("account_window_until", "window_used", "window_limit", "window_secs"):
    check(f"queue.{k} 存在", k in qp, list(qp))
check("queue.account_window_until > now", float(qp.get("account_window_until") or 0) > time.time())
check("queue.window_used == 10", qp.get("window_used") == 10, qp.get("window_used"))
check("blocked_accounts 非空", bool(qp.get("blocked_accounts")), qp.get("blocked_accounts"))

print("\n— 6. window_usage 独立可用 —")
u = worker.window_usage(A)
check("used == 10", u["used"] == 10, u["used"])
check("until > now", u["until"] > NOW, u["until"])

print("\n— 7. 前端资源 —")
js = open(os.path.join(BASE, "web", "app.js"), encoding="utf-8").read()
check("app.js 有节流横幅分支", 'box.dataset.mode = "window"' in js)
check("app.js 有「10 分钟投稿窗口已满」文案", "10 分钟投稿窗口已满" in js)
check("app.js 账号卡有「节流等待」标签", "节流等待" in js)
css = open(os.path.join(BASE, "web", "style.css"), encoding="utf-8").read()
check("style.css 有 window 模式配色", '.rate-banner[data-mode="window"]' in css)
idx = open(os.path.join(BASE, "web", "index.html"), encoding="utf-8").read()
check("index.html 静态资源版本 ?v=1320", "?v=1320" in idx)

print(f"\n结果：{len(PASS)} 通过 / {len(FAIL)} 失败")
sys.exit(1 if FAIL else 0)
