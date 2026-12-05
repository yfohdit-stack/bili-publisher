# -*- coding: utf-8 -*-
"""消息中心优化回归测试（纯离线 mock B站接口与 Webhook）。

覆盖：
1. 配置规整 normalize（含 poll_all_accounts）
2. reply / at / chat 游标翻页（cursor -> next_cursor）
3. kind=all 并发聚合与多游标翻页
4. 私信用户卡片并发补齐与缓存复用
5. unread() 缓存与实时 enabled_total 重算、多账号隔离、缓存失效
6. SQLite 持久化推送去重水位线：首次静默基线、增量推送、重启后不重复推送
7. Flask API 路由（/api/messages/unread, /api/messages, /api/messages/push）
"""
import importlib
import json
import os
import sys
import tempfile
import types

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
os.chdir(BASE)

pkg = types.ModuleType("app")
pkg.__path__ = [os.path.join(BASE, "app")]
sys.modules["app"] = pkg

TMP = tempfile.mkdtemp(prefix="bili-msg-test-")
store = importlib.import_module("app.store")
store.DATA_DIR = TMP
store.DB_PATH = os.path.join(TMP, "publish.db")
store.CONFIG_PATH = os.path.join(TMP, "config.json")
store.init_db()

quota = importlib.import_module("app.quota")
notify = importlib.import_module("app.notify")
messages = importlib.import_module("app.messages")
try:
    server = importlib.import_module("app.server")
except ModuleNotFoundError:
    server = None

PASS, FAIL = [], []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
    else:
        FAIL.append((name, detail))
        print("FAIL:", name, detail)


# 1. normalize
n1 = messages.normalize(None)
check("normalize_defaults",
      n1["enabled"] is True and n1["poll_seconds"] == 120 and n1["poll_all_accounts"] is True,
      str(n1))
n2 = messages.normalize({"poll_seconds": 5, "page_size": 999, "poll_all_accounts": False,
                         "kinds": {"reply": False}})
check("normalize_clamping",
      n2["poll_seconds"] == 30 and n2["page_size"] == 50 and n2["poll_all_accounts"] is False
      and n2["kinds"] == {"reply": False, "at": True, "chat": True},
      str(n2))

# Mock http_raw
calls = []


def mock_http_raw(url, cookie="", timeout=12, referer="", retries=1):
    calls.append((url, cookie))
    if "/x/msgfeed/unread" in url:
        if "SESSDATA=acc2" in cookie:
            return json.dumps({"code": 0, "data": {"reply": 5, "at": 1, "like": 2}})
        return json.dumps({"code": 0, "data": {"reply": 2, "at": 3, "like": 10}})
    if "/session_svr/single_unread" in url:
        if "SESSDATA=acc2" in cookie:
            return json.dumps({"code": 0, "data": {"follow_unread": 1, "unfollow_unread": 0}})
        return json.dumps({"code": 0, "data": {"follow_unread": 1, "unfollow_unread": 3}})
    if "/x/msgfeed/reply" in url:
        if "id=100" in url and "reply_time=1700000100" in url:
            return json.dumps({"code": 0, "data": {
                "items": [{
                    "id": 99, "reply_time": 1700000050, "counts": 1,
                    "user": {"mid": 202, "nickname": "老王", "avatar": "http://i0.hdslb.com/b.jpg"},
                    "item": {"source_content": "第二页回复", "title": "稿件B", "business": "视频", "uri": "https://b23.tv/2"},
                }],
                "cursor": {"is_end": True, "id": 99, "time": 1700000050},
            }})
        return json.dumps({"code": 0, "data": {
            "items": [{
                "id": 100, "reply_time": 1700000100, "counts": 2,
                "user": {"mid": 201, "nickname": "小明", "avatar": "http://i0.hdslb.com/a.jpg"},
                "item": {"source_content": "第一页回复", "title": "稿件A", "business": "视频", "uri": "https://b23.tv/1"},
            }],
            "cursor": {"is_end": False, "id": 100, "time": 1700000100},
        }})
    if "/x/msgfeed/at" in url:
        return json.dumps({"code": 0, "data": {
            "items": [{
                "id": 300, "at_time": 1700000200, "counts": 1,
                "user": {"mid": 301, "nickname": "小红", "avatar": "http://i0.hdslb.com/c.jpg"},
                "item": {"source_content": "@了你", "title": "动态C", "business": "动态", "uri": "https://b23.tv/3"},
            }],
            "cursor": {"is_end": True, "id": 300, "time": 1700000200},
        }})
    if "/session_svr/get_sessions" in url:
        if "end_ts=1700000150000000" in url:
            return json.dumps({"code": 0, "data": {
                "has_more": False,
                "session_list": [{
                    "talker_id": 402, "unread_count": 0, "session_ts": 1700000080000000,
                    "last_msg": {"msg_key": 2, "msg_type": 1, "timestamp": 1700000080,
                                 "content": json.dumps({"content": "第二页私信"})},
                }],
            }})
        return json.dumps({"code": 0, "data": {
            "has_more": True,
            "session_list": [{
                "talker_id": 401, "unread_count": 2, "session_ts": 1700000150000000,
                "last_msg": {"msg_key": 1, "msg_type": 1, "timestamp": 1700000150,
                             "content": json.dumps({"content": "第一页私信"})},
            }],
        }})
    if "/svr_sync/fetch_session_msgs" in url:
        if "end_seqno=10" in url:
            return json.dumps({"code": 0, "data": {
                "has_more": 0, "min_seqno": 8,
                "messages": [
                    {"msg_key": 80, "msg_seqno": 8, "sender_uid": 401, "msg_type": 5, "timestamp": 1700000010, "content": ""},
                    {"msg_key": 90, "msg_seqno": 9, "sender_uid": 1001, "msg_type": 2, "timestamp": 1700000020,
                     "content": json.dumps({"url": "http://i0.hdslb.com/pic.jpg"})},
                ],
            }})
        return json.dumps({"code": 0, "data": {
            "has_more": 1, "min_seqno": 10,
            "messages": [
                {"msg_key": 110, "msg_seqno": 11, "sender_uid": 1001, "msg_type": 1, "timestamp": 1700000155,
                 "content": json.dumps({"content": "收到，马上处理"})},
                {"msg_key": 100, "msg_seqno": 10, "sender_uid": 401, "msg_type": 1, "timestamp": 1700000150,
                 "content": json.dumps({"content": "你好，请问什么时候更新？"})},
            ],
        }})
    if "/x/web-interface/card?mid=" in url:
        mid = url.split("mid=")[-1]
        return json.dumps({"code": 0, "data": {"card": {"name": "用户" + mid, "face": "http://i0.hdslb.com/u.jpg"}}})
    raise RuntimeError("unexpected url: " + url)


quota.http_raw = mock_http_raw

cfg1 = {
    "active_account": "a1",
    "account": {"mid": 1001, "uname": "主号"},
    "cookie": {"sessdata": "acc1", "bili_jct": "j1", "dedeuserid": "1001"},
    "messages": {"enabled": True, "kinds": {"reply": True, "at": True, "chat": True}, "push": True},
    "notify": {"enabled": True, "url": "https://example.com/hook", "events": {"message": True}},
}
cfg2 = {
    "active_account": "a2",
    "account": {"mid": 1002, "uname": "副号"},
    "cookie": {"sessdata": "acc2", "bili_jct": "j2", "dedeuserid": "1002"},
    "messages": {"enabled": True, "kinds": {"reply": True, "at": True, "chat": True}, "push": True},
    "notify": {"enabled": True, "url": "https://example.com/hook", "events": {"message": True}},
}

# 2. Cursor pagination: reply
r1 = messages.list_messages(cfg1, "reply", ps=20)
check("reply_page1",
      len(r1["items"]) == 1 and r1["has_more"] is True and r1["next_cursor"] == "100:1700000100",
      str(r1))
r2 = messages.list_messages(cfg1, "reply", ps=20, cursor=r1["next_cursor"])
check("reply_page2",
      len(r2["items"]) == 1 and r2["items"][0]["content"] == "第二页回复" and r2["has_more"] is False,
      str(r2))

# 3. Cursor pagination: chat + concurrent user enrichment
c1 = messages.list_messages(cfg1, "chat", ps=20, enrich_all=True)
check("chat_page1_enriched",
      len(c1["items"]) == 1 and c1["items"][0]["user"]["nickname"] == "用户401"
      and c1["next_cursor"] == "1700000150000000" and c1["has_more"] is True,
      str(c1))
c2 = messages.list_messages(cfg1, "chat", ps=20, cursor=c1["next_cursor"], enrich_all=True)
check("chat_page2",
      len(c2["items"]) == 1 and c2["items"][0]["content"] == "第二页私信" and c2["has_more"] is False,
      str(c2))

# 4. kind=all aggregation & multi-cursor
a1 = messages.list_messages(cfg1, "all", ps=20, enrich_all=True)
check("all_page1_sorted",
      len(a1["items"]) == 3 and a1["items"][0]["kind"] == "at"
      and a1["items"][1]["kind"] == "chat" and a1["items"][2]["kind"] == "reply"
      and a1["has_more"] is True and "reply" in a1["next_cursor"] and "chat" in a1["next_cursor"],
      str(a1))
a2 = messages.list_messages(cfg1, "all", ps=20, cursor=a1["next_cursor"], enrich_all=True)
check("all_page2_no_at",
      len(a2["items"]) == 2 and all(x["kind"] != "at" for x in a2["items"]) and a2["has_more"] is False,
      str(a2))

# 5. unread caching + live kinds recalc + multi-account isolation
u1 = messages.unread(cfg1)
check("unread_acc1", u1["enabled_total"] == 9 and u1["cached"] is False, str(u1))
cfg1_no_chat = dict(cfg1, messages={"enabled": True, "kinds": {"reply": True, "at": True, "chat": False}})
u1_cached = messages.unread(cfg1_no_chat)
check("unread_cached_recalc",
      u1_cached["cached"] is True and u1_cached["enabled_total"] == 5,
      str(u1_cached))
u2 = messages.unread(cfg2)
check("unread_acc2_isolated", u2["enabled_total"] == 7 and u2["cached"] is False, str(u2))
messages.invalidate_unread_cache()
u1_after_inv = messages.unread(cfg1)
check("unread_invalidated", u1_after_inv["cached"] is False, str(u1_after_inv))

# 6. Persistent push deduplication & baseline
dispatched = []
notify.dispatch = lambda cfg, ev, title, body, level="info": (dispatched.append((title, body)) or {"sent": True})

p_base = messages.push_new(cfg1, messages=a1["items"], account_label="主号")
check("push_first_baseline_silent",
      p_base.get("baseline") is True and p_base.get("pushed") == 0 and len(dispatched) == 0,
      str(p_base))

# Simulate restart by clearing in-memory _pushed
messages._pushed.clear()
p_same = messages.push_new(cfg1, messages=a1["items"], account_label="主号")
check("push_after_restart_no_dup",
      p_same.get("pushed") == 0 and len(dispatched) == 0,
      str(p_same))

# New message arrives
new_msg = [{
    "id": "reply:999", "kind": "reply", "kind_label": "回复我的",
    "user": {"mid": 555, "nickname": "新粉丝"}, "content": "催更！", "title": "视频X",
    "uri": "https://b23.tv/x", "ts": 1700000999,
}]
p_new = messages.push_new(cfg1, messages=a1["items"] + new_msg, account_label="主号")
check("push_new_message_sent",
      p_new.get("pushed") == 1 and len(dispatched) == 1 and "主号" in dispatched[0][0],
      str(p_new))

# 6b. fetch_session_msgs inline chat detail + end_seqno pagination
sm1 = messages.fetch_session_msgs(cfg1, 401, size=20)
check("session_msgs_sorted_and_self",
      len(sm1["items"]) == 2 and sm1["items"][0]["seqno"] == 10 and sm1["items"][0]["is_self"] is False
      and sm1["items"][1]["seqno"] == 11 and sm1["items"][1]["is_self"] is True
      and sm1["has_more"] is True and sm1["next_seqno"] == 10,
      str(sm1))
sm2 = messages.fetch_session_msgs(cfg1, 401, size=20, end_seqno=sm1["next_seqno"])
check("session_msgs_older_page",
      len(sm2["items"]) == 2 and sm2["items"][0]["content"] == "[已撤回一条消息]"
      and sm2["items"][1]["image"] == "https://i0.hdslb.com/pic.jpg" and sm2["has_more"] is False,
      str(sm2))

# 7. Flask API routes (when flask is installed)
if server is not None:
    store.save_config({
        "active_account": "a1",
        "accounts": [{"id": "a1", "mid": 1001, "uname": "主号", "cookie": cfg1["cookie"]}],
        "cookie": cfg1["cookie"],
        "account": cfg1["account"],
        "messages": cfg1["messages"],
    })
    messages.invalidate_unread_cache()
    client = server.app.test_client()
    resp_u = client.get("/api/messages/unread")
    check("api_unread", resp_u.status_code == 200 and resp_u.get_json()["enabled_total"] == 9, resp_u.get_data(as_text=True))
    resp_all = client.get("/api/messages?kind=all&ps=20")
    check("api_messages_all", resp_all.status_code == 200 and len(resp_all.get_json()["items"]) == 3, resp_all.get_data(as_text=True))
    resp_bad = client.get("/api/messages?kind=invalid")
    check("api_messages_bad_kind", resp_bad.status_code == 400, str(resp_bad.status_code))

print(f"\nPassed {len(PASS)}/{len(PASS) + len(FAIL)} checks.")
if FAIL:
    sys.exit(1)
