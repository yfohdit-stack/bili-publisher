#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v131 回归测试：配置键彻底清除、历史未绑定任务跟随激活账号阻塞、样式与缓存指纹。"""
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
    orig_hist = worker.HISTORY_FILE
    try:
        store.DATA_DIR = tmp
        store.DB_PATH = os.path.join(tmp, "tasks.db")
        store.CONFIG_PATH = os.path.join(tmp, "config.json")
        worker.HISTORY_FILE = os.path.join(tmp, "upload_history.json")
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

        print("\n[1] 版本号与缓存指纹检查")
        with open(os.path.join(_root, "app", "server.py"), encoding="utf-8") as f:
            srv_src = f.read()
        _ver = re.search(r"APP_VERSION = \"v([0-9.]+)\"", srv_src).group(1)
        _vnum = tuple(int(x) for x in _ver.split("."))
        check('APP_VERSION >= v131', _vnum >= (131,), _ver)
        check("/api/tasks 指纹使用阻塞账号详情而非 len()",
              'len(qp["blocked_accounts"])' not in srv_src and 'sorted(qp["blocked_accounts"].items())' in srv_src)

        print("\n[2] set_account_ban(0) 与 _save_quota_paused() 彻底删掉已解除 key（不被 _merge 还原）")
        now = time.time()
        store.set_account_ban("acc_1", now + 3600)
        store.set_account_ban("acc_2", now + 7200)
        store.set_account_ban("acc_1", 0.0)
        store.invalidate_config_cache()
        cfg = store.load_config()
        check("acc_1 封禁已从 quota_bans 彻底删除", "acc_1" not in cfg.get("quota_bans", {}), cfg.get("quota_bans"))
        check("acc_2 封禁仍保留", "acc_2" in cfg.get("quota_bans", {}), cfg.get("quota_bans"))

        worker._quota_paused.clear()
        worker._quota_paused["acc_1"] = {"resume_at": now + 3600, "last_check": now, "error": "ban"}
        worker._quota_paused["acc_2"] = {"resume_at": now + 7200, "last_check": now, "error": "full"}
        worker._save_quota_paused()
        worker._quota_paused.pop("acc_1")
        worker._save_quota_paused()
        store.invalidate_config_cache()
        cfg2 = store.load_config()
        check("acc_1 已从 quota_paused 彻底删除", "acc_1" not in cfg2.get("quota_paused", {}), cfg2.get("quota_paused"))
        check("acc_2 仍保留在 quota_paused", "acc_2" in cfg2.get("quota_paused", {}), cfg2.get("quota_paused"))

        print("\n[3] 历史未绑定账号老任务（account_id==''）跟随当前激活账号阻塞")
        worker._quota_paused.clear()
        worker._quota_paused["acc_1"] = {"resume_at": now + 3600, "last_check": now, "error": "ban"}
        blocked = worker._blocked_accounts(now)
        check("acc_1 被阻塞时空账号键 '' 一并加入 blocked", "" in blocked and "acc_1" in blocked, blocked)

        print("\n[4] web/style.css 补齐 .pill.warn 样式")
        with open(os.path.join(_root, "web", "style.css"), encoding="utf-8") as f:
            css_src = f.read()
        check("亮色主题含 .pill.warn", ".pill.warn {" in css_src)
        check("暗色主题含 [data-theme=\"dark\"] .pill.warn", '[data-theme="dark"] .pill.warn {' in css_src)

        print(f"\n通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
        return 1 if FAIL else 0
    finally:
        worker._quota_paused.clear()
        store.DATA_DIR = orig_data_dir
        store.DB_PATH = orig_db
        store.CONFIG_PATH = orig_cfg
        worker.HISTORY_FILE = orig_hist


if __name__ == "__main__":
    sys.exit(main())
