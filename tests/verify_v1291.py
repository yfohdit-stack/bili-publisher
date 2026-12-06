#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v129.1 回归测试：
1) 投稿接口返回 137022（投稿过于频繁）时按最新稿件 + 24h 暂停并自动恢复；
2) 多账号队列隔离：账号一封禁/满额/封面冷却不影响账号二，手动暂停保持全局。
"""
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

ledger = importlib.import_module("app.ledger")
quota = importlib.import_module("app.quota")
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
            "quota_limit": 50,
            "quota_hours": 24,
            "quota_ban_until": 0.0,
            "quota_bans": {},
            "quota_paused": {},
            "paused_queue": False,
            "paused_reason": "",
            "active_account": "acc_1",
            "accounts": [
                {"id": "acc_1", "mid": 1, "uname": "账号一", "face": "",
                 "cookie": {"sessdata": "s1", "bili_jct": "j1", "buvid3": "", "dedeuserid": "1"}},
                {"id": "acc_2", "mid": 2, "uname": "账号二", "face": "",
                 "cookie": {"sessdata": "s2", "bili_jct": "j2", "buvid3": "", "dedeuserid": "2"}},
            ],
        })

        print("\n[1] 版本号检查")
        with open(os.path.join(_root, "app", "server.py"), encoding="utf-8") as f:
            srv_src = f.read()
        _ver = re.search(r"APP_VERSION = \"v([0-9.]+)\"", srv_src).group(1)
        _vnum = tuple(int(x) for x in _ver.split("."))
        check('APP_VERSION >= v129.1', _vnum >= (129, 1), _ver)

        print("\n[2] 137022 封禁错误识别")
        check("识别完整 JSON 文案",
              worker._is_submit_ban_error("ResponseCodeException: {'code': 137022, 'message': '投稿过于频繁，请稍后再试', 'ttl': 1}"))
        check("识别裸错误码 137022", worker._is_submit_ban_error("code=137022"))
        check("识别中文提示", worker._is_submit_ban_error("投稿过于频繁"))
        check("不误伤普通数字 1370220", not worker._is_submit_ban_error("aid=1370220"))
        check("不误伤普通 406 限流", not worker._is_submit_ban_error("NetworkException: 406"))

        print("\n[3] trigger_submit_ban 按全部稿件最新视频时间 + 24h 计算解封时刻（按账号隔离）")
        now = time.time()
        newest_ts = now - 3600
        older_ts = now - 7200
        orig_creator = quota._creator_items
        quota._creator_items = lambda cfg, hours: {
            "items": [
                {"title": "最新稿", "bvid": "BV1new", "aid": 2, "created": newest_ts, "status": "审核中"},
                {"title": "较早稿", "bvid": "BV1old", "aid": 1, "created": older_ts, "status": "已发布"},
            ],
            "warnings": [],
        }
        try:
            q = quota.trigger_submit_ban(store.account_cfg("acc_1"), account_key="acc_1")
            expected_until = newest_ts + 24 * 3600 + 15 * 60   # v131.4：24h15m 缓冲
            check("ban_until == newest + 24h15m", abs(q["quota_ban_until"] - expected_until) < 1.0,
                  f"diff={q['quota_ban_until'] - expected_until:.3f}")
            check("账号一 quota_bans 已落盘", abs(store.get_account_ban("acc_1") - expected_until) < 1.0)
            check("账号二未被连带封禁（ban == 0.0）", store.get_account_ban("acc_2") == 0.0)
            check("活跃封禁期内账号一 count=0 不提前清除",
                  abs(quota.quota_ban_until(store.account_cfg("acc_1"), [], 24, 0, 50,
                                            account_key="acc_1") - expected_until) < 1.0)
        finally:
            quota._creator_items = orig_creator

        print("\n[4] 多账号隔离：账号一触发 137022 后仅阻塞账号一，账号二正常投稿")
        vpath = os.path.join(tmp, "demo.mp4")
        cpath = os.path.join(tmp, "demo.jpg")
        with open(vpath, "wb") as f:
            f.write(b"fake")
        with open(cpath, "wb") as f:
            f.write(b"fake")

        t1 = store.create_task({
            "title": "账号一稿件", "tid": 36, "tag": "测试", "desc": "",
            "cover_path": cpath, "account_id": "acc_1",
            "files": [{"path": vpath, "title": "p1", "desc": ""}], "max_attempts": 2,
        })
        t2 = store.create_task({
            "title": "账号二稿件", "tid": 36, "tag": "测试", "desc": "",
            "cover_path": cpath, "account_id": "acc_2",
            "files": [{"path": vpath, "title": "p1", "desc": ""}], "max_attempts": 2,
        })

        orig_fresh = worker.fresh_quota
        orig_pub = worker.official.publish
        orig_notify = worker._notify
        orig_creator = quota._creator_items
        orig_check_quota = quota.check_quota

        worker.fresh_quota = lambda account_id=None: {
            "ok": True, "logged_in": True, "count": 10, "limit": 50, "hours": 24, "incomplete": False
        }
        quota._creator_items = lambda cfg, hours: {
            "items": [{"title": "最新稿", "bvid": "BV1new", "aid": 2, "created": newest_ts, "status": "已发布"}],
            "warnings": [],
        }

        def fake_publish(send_task, cfg, log_fn, stage_fn):
            if send_task.get("account_id") == "acc_1":
                stage_fn("提交稿件", 0.95)
                raise RuntimeError("{'code': 137022, 'message': '投稿过于频繁，请稍后再试', 'ttl': 1}")
            return {"bvid": "BV1acc2ok", "aid": 222}

        worker.official.publish = fake_publish
        worker._notify = lambda *a, **kw: None
        try:
            worker.pause(False)
            worker._quota_paused.clear()
            worker._cover_until.clear()
            store.set_account_ban("acc_1", 0.0)
            store.set_account_ban("acc_2", 0.0)

            # 执行账号一任务 → 触发 137022
            worker._handle(store.get_task(t1["id"]))
            t1_after = store.get_task(t1["id"])
            check("账号一任务保持 queued（未判 failed）", t1_after["status"] == "queued", t1_after["status"])
            check("账号一不消耗重试次数 attempts == 0", int(t1_after["attempts"]) == 0, t1_after["attempts"])
            check("账号一阶段标记为 封禁等待", t1_after["stage"] == "封禁等待", t1_after["stage"])
            check("已撤回账号一未发出稿件的账本占位", len(ledger.recent("acc_1", 24)) == 0)
            check("全局队列未被手动暂停（is_paused == False）", not worker.is_paused())
            check("账号一进入 _quota_paused 且预计恢复时刻为 newest + 24h15m",
                  abs(worker.quota_resume_at("acc_1") - (newest_ts + 24 * 3600 + 15 * 60)) < 2.0)
            check("账号二 quota_resume_at == 0", worker.quota_resume_at("acc_2") == 0.0)

            # _pick_pending 跳过账号一，取出账号二任务
            blocked = worker._blocked_accounts()
            check("blocked 包含 acc_1 且不包含 acc_2", "acc_1" in blocked and "acc_2" not in blocked, blocked)
            picked = worker._pick_pending(set(blocked))
            check("next_pending 跳过账号一并选中账号二", picked and picked["id"] == t2["id"],
                  picked["id"] if picked else None)

            # 账号二正常投递成功
            worker._handle(picked)
            t2_after = store.get_task(t2["id"])
            check("账号二任务投稿成功", t2_after["status"] == "success" and t2_after["bvid"] == "BV1acc2ok",
                  t2_after["status"])

            # 手动暂停保持全局
            worker.pause(True, "manual")
            check("手动暂停为全局暂停", worker.is_paused() and worker.pause_reason() == "manual")
            worker.pause(False)
            check("手动恢复解除全局暂停，且不误删账号一 24h15m 封禁",
                  not worker.is_paused() and abs(store.get_account_ban("acc_1") - (newest_ts + 24 * 3600 + 15 * 60)) < 2.0)

            # 24h 未到不恢复；过 24h 后仅恢复账号一
            check("24h 未到时不恢复账号一", not worker._maybe_resume_quota(newest_ts + 12 * 3600))
            expired_ts = time.time() - 10
            store.set_account_ban("acc_1", expired_ts)
            worker._quota_paused["acc_1"]["resume_at"] = expired_ts
            worker._quota_paused["acc_1"]["last_check"] = 0.0
            quota.check_quota = lambda cfg, account_key=None: {
                "ok": True, "logged_in": True, "count": 0, "limit": 50, "hours": 24,
                "incomplete": False, "quota_ban_until": 0.0, "next_release_at": 0.0,
            }
            resumed = worker._maybe_resume_quota(time.time())
            check("过 24h 后账号一自动恢复", resumed and "acc_1" not in worker._quota_paused)
        finally:
            worker.fresh_quota = orig_fresh
            worker.official.publish = orig_pub
            worker._notify = orig_notify
            quota._creator_items = orig_creator
            quota.check_quota = orig_check_quota
            worker.pause(False)

        print(f"\n通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
        return 1 if FAIL else 0
    finally:
        store.DATA_DIR = orig_data_dir
        store.DB_PATH = orig_db
        store.CONFIG_PATH = orig_cfg
        worker.HISTORY_FILE = orig_hist


if __name__ == "__main__":
    sys.exit(main())
