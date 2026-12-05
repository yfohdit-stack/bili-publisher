#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v129.1 回归测试：投稿接口返回 137022（投稿过于频繁）时按最新稿件 + 24h 暂停并自动恢复。"""
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import ledger, quota, store, worker

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append((name, detail))
    print(f"  {'✓' if cond else '✗'} {name}" + (f"  [{detail}]" if detail else ""))


def main() -> int:
    tmp = tempfile.mkdtemp()
    orig_data_dir = store.DATA_DIR
    orig_db = store.DB_PATH
    orig_cfg = store.CONFIG_FILE
    orig_ledger = ledger.LEDGER_FILE
    orig_hist = worker.HISTORY_FILE
    try:
        store.DATA_DIR = tmp
        store.DB_PATH = os.path.join(tmp, "tasks.db")
        store.CONFIG_FILE = os.path.join(tmp, "config.json")
        ledger.LEDGER_FILE = os.path.join(tmp, "submit_ledger.json")
        worker.HISTORY_FILE = os.path.join(tmp, "upload_history.json")
        store.init_db()
        store.patch_config({
            "quota_limit": 50,
            "quota_hours": 24,
            "quota_ban_until": 0.0,
            "paused_queue": False,
            "paused_reason": "",
            "cookie": "SESSDATA=abc; bili_jct=xyz",
        })

        print("\n[1] 版本号检查")
        with open(os.path.join(os.path.dirname(os.path.dirname(__file__)), "app", "server.py"),
                  encoding="utf-8") as f:
            srv_src = f.read()
        check('APP_VERSION == "v129.1"', 'APP_VERSION = "v129.1"' in srv_src)

        print("\n[2] 137022 封禁错误识别")
        check("识别完整 JSON 文案",
              worker._is_submit_ban_error("ResponseCodeException: {'code': 137022, 'message': '投稿过于频繁，请稍后再试', 'ttl': 1}"))
        check("识别裸错误码 137022", worker._is_submit_ban_error("code=137022"))
        check("识别中文提示", worker._is_submit_ban_error("投稿过于频繁"))
        check("不误伤普通数字 1370220", not worker._is_submit_ban_error("aid=1370220"))
        check("不误伤普通 406 限流", not worker._is_submit_ban_error("NetworkException: 406"))

        print("\n[3] trigger_submit_ban 按全部稿件最新视频时间 + 24h 计算解封时刻")
        now = time.time()
        newest_ts = now - 3600  # 最新一条视频 1 小时前投稿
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
            q = quota.trigger_submit_ban(store.load_config())
            expected_until = newest_ts + 24 * 3600
            check("ban_until == newest + 24h", abs(q["quota_ban_until"] - expected_until) < 1.0,
                  f"diff={q['quota_ban_until'] - expected_until:.3f}")
            check("next_release_at 对齐 ban_until", abs(q["next_release_at"] - expected_until) < 1.0)
            check("quota_ban_until 已落盘", abs(store.load_config()["quota_ban_until"] - expected_until) < 1.0)
            check("活跃封禁期内 count=0 不提前清除",
                  abs(quota.quota_ban_until(store.load_config(), [], 24, 0, 50) - expected_until) < 1.0)
        finally:
            quota._creator_items = orig_creator

        print("\n[4] worker._handle 捕获 137022：不判 failed、撤占位、暂停并到点恢复")
        # 构造一个待投稿任务与临时视频/封面文件
        vpath = os.path.join(tmp, "demo.mp4")
        cpath = os.path.join(tmp, "demo.jpg")
        with open(vpath, "wb") as f:
            f.write(b"fake")
        with open(cpath, "wb") as f:
            f.write(b"fake")

        task = store.create_task({
            "title": "测试137022",
            "tid": 36,
            "tag": "测试",
            "desc": "",
            "cover_path": cpath,
            "files": [{"path": vpath, "title": "p1", "desc": ""}],
            "max_attempts": 2,
        })
        tid = task["id"]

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
            stage_fn("提交稿件", 0.95)
            raise RuntimeError("{'code': 137022, 'message': '投稿过于频繁，请稍后再试', 'ttl': 1}")

        worker.official.publish = fake_publish
        worker._notify = lambda *a, **kw: None
        try:
            worker.pause(False)
            store.patch_config({"quota_ban_until": 0.0})
            worker._handle(store.get_task(tid))

            t_after = store.get_task(tid)
            check("任务状态保持 queued（未判 failed）", t_after["status"] == "queued", t_after["status"])
            check("不消耗重试次数 attempts == 0", int(t_after["attempts"]) == 0, t_after["attempts"])
            check("阶段标记为 封禁等待", t_after["stage"] == "封禁等待", t_after["stage"])
            check("已撤回本次未发出稿件的账本占位", len(ledger.recent("", 24)) == 0, len(ledger.recent("", 24)))
            check("队列进入 quota 暂停", worker.is_paused() and worker.pause_reason() == "quota", worker.pause_reason())
            check("预计恢复时刻为 newest + 24h",
                  abs(worker.quota_resume_at() - (newest_ts + 24 * 3600)) < 2.0,
                  worker.quota_resume_at())

            # 未到 24h 时不自动恢复
            check("24h 未到时不恢复队列", not worker._maybe_resume_quota(newest_ts + 12 * 3600))
            check("队列仍处于暂停", worker.is_paused())

            # 过 24h 后（quota_ban_until 到期、24h 窗口归 0）自动恢复
            expired_ts = time.time() - 10
            store.patch_config({"quota_ban_until": expired_ts})
            worker._quota_resume_at = expired_ts
            worker._quota_last_check = 0.0
            quota.check_quota = lambda cfg, account_key=None: {
                "ok": True, "logged_in": True, "count": 0, "limit": 50, "hours": 24,
                "incomplete": False, "quota_ban_until": 0.0, "next_release_at": 0.0,
            }
            resumed = worker._maybe_resume_quota(time.time())
            check("过 24h 后 _maybe_resume_quota 自动恢复队列", resumed and not worker.is_paused())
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
        store.CONFIG_FILE = orig_cfg
        ledger.LEDGER_FILE = orig_ledger
        worker.HISTORY_FILE = orig_hist


if __name__ == "__main__":
    sys.exit(main())
