#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v130 回归测试：多账号前后端联动状态与界面展示校验。"""
import importlib
import os
import re
import sys
import tempfile
import time
import types

_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _root)
if "app" not in sys.modules:
    _pkg = types.ModuleType("app")
    _pkg.__path__ = [os.path.join(_root, "app")]
    sys.modules["app"] = _pkg

store = importlib.import_module("app.store")
worker = importlib.import_module("app.worker")

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append((name, detail))
    print(f"  {'✓' if cond else '✗'} {name}" + (f"  [{detail}]" if detail else ""))


def main() -> int:
    tmp = tempfile.mkdtemp()
    orig_data_dir = store.DATA_DIR
    orig_db = store.DB_PATH
    orig_cfg = store.CONFIG_PATH
    try:
        store.DATA_DIR = tmp
        store.DB_PATH = os.path.join(tmp, "tasks.db")
        store.CONFIG_PATH = os.path.join(tmp, "config.json")
        store.init_db()
        store.patch_config({
            "active_account": "acc_1",
            "accounts": [
                {"id": "acc_1", "mid": 1, "uname": "账号一", "face": "",
                 "cookie": {"sessdata": "s1", "bili_jct": "j1", "buvid3": "", "dedeuserid": "1"}},
                {"id": "acc_2", "mid": 2, "uname": "账号二", "face": "",
                 "cookie": {"sessdata": "s2", "bili_jct": "j2", "buvid3": "", "dedeuserid": "2"}},
            ],
        })

        print("\n[1] 版本号与接口结构检查")
        with open(os.path.join(_root, "app", "server.py"), encoding="utf-8") as f:
            srv_src = f.read()
        _ver = re.search(r"APP_VERSION = \"v([0-9.]+)\"", srv_src).group(1)
        _vnum = tuple(int(x) for x in _ver.split("."))
        check('APP_VERSION >= v130', _vnum >= (130,), _ver)
        check("_queue_payload 已接入 /api/status /api/tasks /api/accounts/switch",
              srv_src.count("_queue_payload") >= 4)

        print("\n[2] worker.account_pause_info / account_blocks_snapshot 多账号隔离")
        now = time.time()
        worker._quota_paused.clear()
        worker._cover_until.clear()
        worker._rate_until.clear()
        ban_until = now + 3600
        store.set_account_ban("acc_1", ban_until)
        worker._quota_paused["acc_1"] = {
            "resume_at": ban_until,
            "last_check": now,
            "error": "投稿接口返回 137022（投稿过于频繁）",
        }

        info1 = worker.account_pause_info("acc_1")
        info2 = worker.account_pause_info("acc_2")
        snap = worker.account_blocks_snapshot()

        check("acc_1 返回 quota + ban_until + 137022 文案",
              info1["reason"] == "quota" and abs(info1["ban_until"] - ban_until) < 1.0
              and "137022" in info1["error"], info1)
        check("acc_2 完全不受影响（空状态）",
              info2["reason"] == "" and info2["ban_until"] == 0.0 and info2["quota_resume_at"] == 0.0, info2)
        check("blocked_accounts 仅包含 acc_1 不包含 acc_2",
              "acc_1" in snap and "acc_2" not in snap, list(snap.keys()))

        print("\n[3] 前端 web/app.js 联动逻辑检查")
        with open(os.path.join(_root, "web", "app.js"), encoding="utf-8") as f:
            js_src = f.read()
        check("存在 syncQueueState()", "function syncQueueState(" in js_src)
        check("renderRateBanner 独立处理 accountPauseReason / 137022",
              "accReason === \"quota\"" in js_src and "is137022" in js_src)
        check("renderAccounts 展示封禁中/额度满/冷却中标签",
              "封禁中" in js_src and "额度满" in js_src and "冷却中" in js_src)
        check("switchAccount 同步刷新 queue 与 renderRateBanner",
              "if (r.queue) syncQueueState(r.queue);" in js_src and "renderRateBanner();" in js_src)

        print(f"\n通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
        return 1 if FAIL else 0
    finally:
        worker._quota_paused.clear()
        worker._cover_until.clear()
        worker._rate_until.clear()
        store.DATA_DIR = orig_data_dir
        store.DB_PATH = orig_db
        store.CONFIG_PATH = orig_cfg


if __name__ == "__main__":
    sys.exit(main())
