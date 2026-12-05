# -*- coding: utf-8 -*-
"""B站消息中心：回复 / @ / 私信 的读取与 Webhook 推送。

只做「读」与「推」，不发送、不删除、不标记已读（B站侧的已读接口已下线，
见 README 的接口说明），因此对账号零副作用。

三类来源：
- reply  回复我的      GET https://api.bilibili.com/x/msgfeed/reply
- at     @我的        GET https://api.bilibili.com/x/msgfeed/at
- chat   私信会话      GET https://api.vc.bilibili.com/session_svr/v1/session_svr/get_sessions

全部复用 quota.http_raw：浏览器 TLS 指纹 + 412/429 退避，与投稿侧同一套请求层，
不另起一套重试逻辑。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from . import quota, store

# ---- 消息类型与默认开关 -------------------------------------------------
KINDS = ("reply", "at", "chat")
ALL_KINDS = ("all",) + KINDS

KIND_LABELS = {
    "all": "全部",
    "reply": "回复我的",
    "at": "@我的",
    "chat": "私信",
}

DEFAULT_CONFIG: Dict[str, Any] = {
    "enabled": True,
    # 勾选接受哪几类通知；既是界面显示范围，也是 Webhook 推送范围
    "kinds": {"reply": True, "at": True, "chat": True},
    "poll_seconds": 120,     # 后台轮询间隔（秒）
    "page_size": 20,
    "push": True,            # 是否把新消息推到 Webhook
    "push_max_per_round": 5,  # 单轮最多推几条，避免一次刷屏
    "poll_all_accounts": True,  # 多账号时是否轮询所有已登录账号
}

_UNREAD_TTL = 60.0          # 未读数缓存秒数：顶栏角标轮询不必每次都打 B站
_unread_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_unread_lock = threading.Lock()

# 内存去重兜底（当测试未初始化数据库或快速连续调用时同步生效）
_pushed: set = set()
_pushed_lock = threading.Lock()
_PUSHED_MAX = 5000

# 私信会话列表不返回对端昵称/头像，按 mid 用 card 接口补齐（带长期缓存，
# 一个会话只查一次；查不到就仍显示 UID，不影响阅读）。
_user_cache: Dict[str, Dict[str, str]] = {}
_user_lock = threading.Lock()
_USER_CACHE_MAX = 2000
_USER_LOOKUP_BUDGET = 8   # 默认单次列表最多补齐几个，防多打接口触发风控


# ---- 配置 ---------------------------------------------------------------
def normalize(cfg: Any) -> Dict[str, Any]:
    """把 config['messages'] 规整成完整结构，容忍老配置/缺字段。"""
    opt = dict(DEFAULT_CONFIG)
    opt["kinds"] = dict(DEFAULT_CONFIG["kinds"])
    src = cfg if isinstance(cfg, dict) else {}
    opt["enabled"] = bool(src.get("enabled", True))
    kinds = src.get("kinds")
    if isinstance(kinds, dict):
        for k in KINDS:
            if k in kinds:
                opt["kinds"][k] = bool(kinds[k])
    try:
        opt["poll_seconds"] = max(30, min(3600, int(src.get("poll_seconds") or 120)))
    except (TypeError, ValueError):
        opt["poll_seconds"] = 120
    try:
        opt["page_size"] = max(5, min(50, int(src.get("page_size") or 20)))
    except (TypeError, ValueError):
        opt["page_size"] = 20
    opt["push"] = bool(src.get("push", True))
    try:
        opt["push_max_per_round"] = max(1, min(20, int(src.get("push_max_per_round") or 5)))
    except (TypeError, ValueError):
        opt["push_max_per_round"] = 5
    opt["poll_all_accounts"] = bool(src.get("poll_all_accounts", True))
    return opt


def enabled_kinds(opt: Dict[str, Any]) -> List[str]:
    return [k for k in KINDS if opt["kinds"].get(k)]


def _account_key(cfg: Dict[str, Any]) -> str:
    acc = cfg.get("account") if isinstance(cfg.get("account"), dict) else {}
    mid = acc.get("mid")
    if mid:
        return "mid:%s" % mid
    ck = cfg.get("cookie") if isinstance(cfg.get("cookie"), dict) else {}
    uid = ck.get("dedeuserid")
    if uid:
        return "uid:%s" % uid
    return str(cfg.get("active_account") or "_active")


def invalidate_unread_cache(account_key: Optional[str] = None) -> None:
    with _unread_lock:
        if account_key:
            _unread_cache.pop(account_key, None)
        else:
            _unread_cache.clear()


# ---- 底层请求 -----------------------------------------------------------
def _get_json(url: str, cfg: Dict[str, Any], referer: str = "https://message.bilibili.com/",
              timeout: int = 12) -> Dict[str, Any]:
    """打一次 B站 JSON 接口。失败抛异常，由调用方决定降级。"""
    cookie = quota.cookie_string(cfg)
    if not cookie or "SESSDATA=" not in cookie:
        raise RuntimeError("账号未登录，请先登录 B站")
    txt = quota.http_raw(url, cookie=cookie, timeout=timeout, referer=referer, retries=1)
    try:
        body = json.loads(txt)
    except Exception:  # noqa: BLE001
        raise RuntimeError("B站返回的不是 JSON：%s" % txt[:120])
    code = body.get("code")
    if code not in (0, None):
        if code in (-101, -400, -6):
            raise RuntimeError("账号未登录或登录已失效（code=%s）" % code)
        raise RuntimeError("B站接口返回 code=%s：%s" % (code, body.get("message") or ""))
    return body.get("data") if isinstance(body.get("data"), dict) else {}


# ---- 文本与图片清洗 -----------------------------------------------------
def _clean_text(s: Any, limit: int = 300) -> str:
    """去掉换行与多余空白，截断到 limit。"""
    t = " ".join(str(s or "").split())
    return t[:limit]


def _https_img(url: Any) -> str:
    """B站图片域名是 http，HTTPS 页面直接引用会混流报错，统一升 https。"""
    u = str(url or "").strip()
    if u.startswith("http://"):
        return "https://" + u[len("http://"):]
    return u


def _parse_content(raw: Any) -> Dict[str, Any]:
    """私信 content 是 JSON 字符串，解析失败就当纯文本。"""
    if isinstance(raw, dict):
        return raw
    try:
        d = json.loads(raw)
        return d if isinstance(d, dict) else {"content": str(raw)}
    except Exception:  # noqa: BLE001
        return {"content": str(raw)}


def _user_info(cfg: Dict[str, Any], mid: Any, timeout: int = 6) -> Dict[str, str]:
    """按 mid 取昵称/头像（带缓存）。失败返回空字典，绝不抛异常。"""
    key = str(mid or "").strip()
    if not key or key in ("0", "None"):
        return {}
    with _user_lock:
        hit = _user_cache.get(key)
    if hit is not None:
        return dict(hit)
    try:
        data = _get_json("https://api.bilibili.com/x/web-interface/card?mid=%s" % key,
                         cfg, timeout=timeout)
        card = data.get("card") or {}
        info = {
            "nickname": _clean_text(card.get("name"), 40),
            "avatar": _https_img(card.get("face")),
        }
    except Exception:  # noqa: BLE001  查不到就仍显示 UID
        info = {}
    with _user_lock:
        if len(_user_cache) >= _USER_CACHE_MAX:
            _user_cache.clear()
        _user_cache[key] = dict(info)
    return info


def _enrich_chat_users(cfg: Dict[str, Any], items: List[Dict[str, Any]],
                       enrich_all: bool) -> None:
    """并发补齐私信对端昵称/头像，避免冷启动时串行请求阻塞列表接口。"""
    budget = max(_USER_LOOKUP_BUDGET, len(items)) if enrich_all else _USER_LOOKUP_BUDGET
    targets: List[Tuple[Dict[str, Any], str]] = []
    uncached_mids: List[str] = []
    seen_mids = set()

    for it in items:
        if it["user"].get("nickname"):
            continue
        if not enrich_all and int(it.get("unread") or 0) <= 0:
            continue
        mid = str(it["user"].get("mid") or "").strip()
        if not mid or mid in ("0", "None"):
            continue
        with _user_lock:
            hit = _user_cache.get(mid)
        if hit is not None:
            if hit.get("nickname"):
                it["user"]["nickname"] = hit["nickname"]
                it["user"]["avatar"] = hit.get("avatar") or ""
            continue
        if budget <= 0:
            continue
        targets.append((it, mid))
        if mid not in seen_mids:
            seen_mids.add(mid)
            uncached_mids.append(mid)
            budget -= 1

    if not uncached_mids:
        return

    fetched: Dict[str, Dict[str, str]] = {}
    workers = min(4, len(uncached_mids))
    if workers <= 1:
        for mid in uncached_mids:
            fetched[mid] = _user_info(cfg, mid)
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {mid: pool.submit(_user_info, cfg, mid) for mid in uncached_mids}
            for mid, fut in futs.items():
                try:
                    fetched[mid] = fut.result()
                except Exception:  # noqa: BLE001
                    fetched[mid] = {}

    for it, mid in targets:
        info = fetched.get(mid) or {}
        if info.get("nickname"):
            it["user"]["nickname"] = info["nickname"]
            it["user"]["avatar"] = info.get("avatar") or ""


# ---- 三类消息的归一化 ---------------------------------------------------
def _norm_reply_or_at(it: Dict[str, Any], kind: str) -> Dict[str, Any]:
    """reply / at 两类结构一致：user + item。"""
    user = it.get("user") or {}
    item = it.get("item") or {}
    mid = str(it.get("id") or "")
    ts = it.get("reply_time") or it.get("at_time") or 0
    # 回复类：source_content 是对方说的话；@类：title/source_content 是动态正文
    content = _clean_text(item.get("source_content") or item.get("title") or "")
    return {
        "id": "%s:%s" % (kind, mid),
        "raw_id": mid,
        "kind": kind,
        "kind_label": KIND_LABELS[kind],
        "user": {
            "mid": user.get("mid"),
            "nickname": _clean_text(user.get("nickname"), 40),
            "avatar": _https_img(user.get("avatar")),
        },
        "content": content,
        "title": _clean_text(item.get("title"), 120),
        "business": item.get("business") or "",
        "uri": item.get("uri") or "",
        "image": _https_img(item.get("image")),
        "ts": int(ts or 0),
        "counts": int(it.get("counts") or 1),
    }


def _norm_chat_msg(sess: Dict[str, Any]) -> Dict[str, Any]:
    """私信会话：取 last_msg 作为摘要。"""
    lm = sess.get("last_msg") or {}
    talker = sess.get("talker_id")
    ts = lm.get("timestamp") or 0
    parsed = _parse_content(lm.get("content"))
    mtype = lm.get("msg_type")
    if mtype == 2 and parsed.get("url"):
        text = "[图片]"
        img_url = _https_img(parsed.get("url"))
    elif mtype in (10, 11, 12) or parsed.get("title"):
        text = _clean_text(parsed.get("title") or parsed.get("text") or "")
        img_url = _https_img(parsed.get("cover") or parsed.get("thumb") or "")
    else:
        text = _clean_text(parsed.get("content") or parsed.get("text") or "")
        img_url = ""
    return {
        "id": "chat:%s:%s" % (talker, lm.get("msg_key") or ts),
        "raw_id": str(lm.get("msg_key") or ""),
        "kind": "chat",
        "kind_label": KIND_LABELS["chat"],
        "talker_id": talker,
        "user": {
            "mid": talker,
            "nickname": "",
            "avatar": "",
        },
        "content": text,
        "title": "",
        "business": "私信",
        "uri": "https://message.bilibili.com/#/whisper/talk/%s" % talker,
        "image": img_url,
        "ts": int(ts or 0),
        "unread": int(sess.get("unread_count") or 0),
    }


def _sort_key(m: Dict[str, Any]) -> int:
    return int(m.get("ts") or 0)


# ---- 游标解析与生成 -----------------------------------------------------
def _parse_feed_cursor(cursor: str) -> Tuple[str, str]:
    """解析 reply/at 游标（格式：<id>:<time>）。"""
    c = str(cursor or "").strip()
    if ":" not in c:
        return "", ""
    cid, ctime = c.split(":", 1)
    if cid.isdigit() and ctime.isdigit():
        return cid, ctime
    return "", ""


def _build_feed_cursor(cur: Dict[str, Any], raw_items: List[Dict[str, Any]],
                       kind: str) -> Tuple[bool, str]:
    is_end = bool(cur.get("is_end"))
    if is_end or not raw_items:
        return False, ""
    cid = cur.get("id")
    ctime = cur.get("time")
    if not cid or not ctime:
        last = raw_items[-1]
        cid = last.get("id")
        ctime = last.get("reply_time") if kind == "reply" else last.get("at_time")
    if cid and ctime:
        return True, "%s:%s" % (cid, ctime)
    return False, ""


# ---- 对外接口 -----------------------------------------------------------
def unread(cfg: Dict[str, Any], force: bool = False) -> Dict[str, Any]:
    """未读数汇总：通知三类（at/reply/like…）+ 私信未读。带 60s 缓存。

    即使命中缓存，enabled_total 与 kinds 也会按当前配置实时计算，确保设置切换立即生效。
    """
    opt = normalize(cfg.get("messages"))
    key = _account_key(cfg)
    now = time.time()
    kinds = opt["kinds"]

    if not force:
        with _unread_lock:
            hit = _unread_cache.get(key)
            if hit and now - hit[0] < _UNREAD_TTL:
                res = dict(hit[1], cached=True)
                res["kinds"] = dict(kinds)
                res["enabled_total"] = (
                    (int(res.get("reply") or 0) if kinds.get("reply") else 0) +
                    (int(res.get("at") or 0) if kinds.get("at") else 0) +
                    (int(res.get("chat") or 0) if kinds.get("chat") else 0)
                )
                return res

    out: Dict[str, Any] = {"ok": True, "cached": False, "error": ""}
    # 1) 通知未读
    try:
        data = _get_json("https://api.bilibili.com/x/msgfeed/unread?build=0&mobi_app=web", cfg)
        out["reply"] = int(data.get("reply") or 0)
        out["at"] = int(data.get("at") or 0)
        out["like"] = int(data.get("like") or 0)
        out["coin"] = int(data.get("coin") or 0)
        out["favorite"] = int(data.get("favorite") or 0)
        out["danmu"] = int(data.get("danmu") or 0)
        out["sys_msg"] = int(data.get("sys_msg") or 0)
    except Exception as e:  # noqa: BLE001  未读数失败不影响主流程
        out.update({"ok": False, "error": str(e)[:200],
                    "reply": 0, "at": 0, "like": 0, "coin": 0,
                    "favorite": 0, "danmu": 0, "sys_msg": 0})
    # 2) 私信未读
    try:
        d2 = _get_json("https://api.vc.bilibili.com/session_svr/v1/session_svr/single_unread"
                       "?build=0&mobi_app=web", cfg)
        out["chat"] = int(d2.get("follow_unread") or 0) + int(d2.get("unfollow_unread") or 0)
    except Exception as e:  # noqa: BLE001
        out["chat"] = 0
        if not out.get("error"):
            out["error"] = str(e)[:200]

    out["enabled_total"] = (
        (out["reply"] if kinds.get("reply") else 0) +
        (out["at"] if kinds.get("at") else 0) +
        (out["chat"] if kinds.get("chat") else 0)
    )
    out["kinds"] = dict(kinds)
    out["checked_at"] = now
    if out["ok"]:
        with _unread_lock:
            _unread_cache[key] = (now, dict(out))
    return out


def list_messages(cfg: Dict[str, Any], kind: str = "reply", pn: int = 1,
                  ps: int = 20, cursor: str = "", enrich_all: bool = False) -> Dict[str, Any]:
    """拉取指定类型的消息列表。kind ∈ all / reply / at / chat。

    支持游标分页（cursor / next_cursor）：
    - reply / at: 透传 id 与 reply_time/at_time
    - chat: 透传 end_ts（上一页末尾会话的 session_ts）
    - all: 并发拉取各已启用类型的当前游标页并按时间倒序聚合
    """
    if kind not in ALL_KINDS:
        raise ValueError("未知的消息类型：%s" % kind)
    ps = max(1, min(50, int(ps or 20)))
    pn = max(1, int(pn or 1))

    if kind == "all":
        return _list_all_messages(cfg, ps=ps, cursor=cursor, enrich_all=enrich_all)

    items: List[Dict[str, Any]] = []
    has_more = False
    next_cursor = ""

    if kind in ("reply", "at"):
        url = ("https://api.bilibili.com/x/msgfeed/%s?ps=%d&type=all"
               "&build=0&mobi_app=web&platform=web" % (kind, ps))
        cid, ctime = _parse_feed_cursor(cursor)
        if cid and ctime:
            t_param = "reply_time" if kind == "reply" else "at_time"
            url += "&id=%s&%s=%s" % (cid, t_param, ctime)
        data = _get_json(url, cfg)
        raw_items = [it for it in (data.get("items") or []) if isinstance(it, dict)]
        for it in raw_items:
            items.append(_norm_reply_or_at(it, kind))
        cur = data.get("cursor") or {}
        has_more, next_cursor = _build_feed_cursor(cur, raw_items, kind)
    else:
        end_ts = str(cursor or "").strip()
        if not end_ts.isdigit():
            end_ts = "0"
        url = ("https://api.vc.bilibili.com/session_svr/v1/session_svr/get_sessions"
               "?session_type=1&group_fold=1&unfollow_fold=0&sort_rule=2"
               "&build=0&mobi_app=web&end_ts=%s&size=%d" % (end_ts, ps))
        data = _get_json(url, cfg, referer="https://message.bilibili.com/")
        raw_sessions = [s for s in (data.get("session_list") or []) if isinstance(s, dict)]
        for s in raw_sessions:
            items.append(_norm_chat_msg(s))
        has_more = bool(data.get("has_more"))
        if has_more and raw_sessions:
            last_s = raw_sessions[-1]
            last_ts = last_s.get("session_ts")
            if not last_ts:
                lm_ts = (last_s.get("last_msg") or {}).get("timestamp") or 0
                last_ts = int(lm_ts) * 1000000 if lm_ts else 0
            if last_ts:
                next_cursor = str(last_ts)
            else:
                has_more = False
        else:
            has_more = False
        _enrich_chat_users(cfg, items, enrich_all=enrich_all)

    items.sort(key=_sort_key, reverse=True)
    return {
        "ok": True,
        "kind": kind,
        "kind_label": KIND_LABELS[kind],
        "items": items,
        "pn": pn,
        "ps": ps,
        "has_more": has_more,
        "next_cursor": next_cursor,
    }


def _list_all_messages(cfg: Dict[str, Any], ps: int = 20, cursor: str = "",
                       enrich_all: bool = False) -> Dict[str, Any]:
    """并发拉取已启用的消息类型并按时间倒序聚合，支持多游标翻页。"""
    opt = normalize(cfg.get("messages"))
    kinds = enabled_kinds(opt)
    if not kinds:
        return {
            "ok": True, "kind": "all", "kind_label": KIND_LABELS["all"],
            "items": [], "pn": 1, "ps": ps, "has_more": False, "next_cursor": "",
        }

    cur_map: Dict[str, str] = {}
    is_next_page = False
    if cursor:
        try:
            parsed = json.loads(cursor)
            if isinstance(parsed, dict):
                cur_map = {str(k): str(v) for k, v in parsed.items() if v}
                is_next_page = True
        except Exception:  # noqa: BLE001
            cur_map = {}

    target_kinds = [k for k in kinds if (not is_next_page or k in cur_map)]
    if not target_kinds:
        return {
            "ok": True, "kind": "all", "kind_label": KIND_LABELS["all"],
            "items": [], "pn": 1, "ps": ps, "has_more": False, "next_cursor": "",
        }

    per_ps = max(5, min(20, ps))
    results: Dict[str, Dict[str, Any]] = {}
    errors: List[str] = []

    if len(target_kinds) == 1:
        k = target_kinds[0]
        results[k] = list_messages(cfg, k, pn=1, ps=per_ps,
                                   cursor=cur_map.get(k, ""), enrich_all=enrich_all)
    else:
        with ThreadPoolExecutor(max_workers=len(target_kinds)) as pool:
            futs = {
                k: pool.submit(list_messages, cfg, k, 1, per_ps,
                               cur_map.get(k, ""), enrich_all)
                for k in target_kinds
            }
            for k, fut in futs.items():
                try:
                    results[k] = fut.result()
                except Exception as e:  # noqa: BLE001
                    errors.append("%s: %s" % (KIND_LABELS.get(k, k), str(e)[:100]))

    if not results and errors:
        raise RuntimeError(errors[0])

    merged: List[Dict[str, Any]] = []
    next_map: Dict[str, str] = {}
    for k, res in results.items():
        merged.extend(res.get("items") or [])
        if res.get("has_more") and res.get("next_cursor"):
            next_map[k] = res["next_cursor"]

    merged.sort(key=_sort_key, reverse=True)
    next_cursor = json.dumps(next_map, ensure_ascii=False, separators=(",", ":")) if next_map else ""
    return {
        "ok": True,
        "kind": "all",
        "kind_label": KIND_LABELS["all"],
        "items": merged,
        "pn": 1,
        "ps": ps,
        "has_more": bool(next_map),
        "next_cursor": next_cursor,
        "partial_errors": errors,
    }


def _norm_session_msg(msg: Dict[str, Any], self_mid: int) -> Dict[str, Any]:
    """归一化单条私信会话记录。"""
    mtype = int(msg.get("msg_type") or 1)
    parsed = _parse_content(msg.get("content"))
    img_url = ""
    if mtype == 5:
        text = "[已撤回一条消息]"
    elif mtype == 2 and parsed.get("url"):
        text = ""
        img_url = _https_img(parsed.get("url"))
    elif mtype in (10, 11, 12, 13) or parsed.get("title"):
        text = _clean_text(parsed.get("title") or parsed.get("text") or parsed.get("content") or "", 600)
        img_url = _https_img(parsed.get("cover") or parsed.get("thumb") or "")
    else:
        text = _clean_text(parsed.get("content") or parsed.get("text") or "", 1000)

    sender = int(msg.get("sender_uid") or 0)
    seqno = int(msg.get("msg_seqno") or 0)
    ts = int(msg.get("timestamp") or 0)
    msg_key = str(msg.get("msg_key") or seqno or ts)
    return {
        "id": msg_key,
        "msg_key": msg_key,
        "seqno": seqno,
        "sender_uid": sender,
        "is_self": bool(self_mid and sender == self_mid),
        "msg_type": mtype,
        "content": text,
        "image": img_url,
        "ts": ts,
    }


def fetch_session_msgs(cfg: Dict[str, Any], talker_id: int, size: int = 20,
                       end_seqno: int = 0) -> Dict[str, Any]:
    """拉取指定私信对象的历史对话消息，供前端内嵌展开阅读。"""
    tid = int(talker_id or 0)
    if tid <= 0:
        raise ValueError("无效的私信对象 UID")
    sz = max(5, min(50, int(size or 20)))
    url = ("https://api.vc.bilibili.com/svr_sync/v1/svr_sync/fetch_session_msgs"
           "?talker_id=%d&session_type=1&size=%d&sender_device_id=1&build=0&mobi_app=web"
           % (tid, sz))
    if int(end_seqno or 0) > 0:
        url += "&end_seqno=%d" % int(end_seqno)

    data = _get_json(url, cfg, referer="https://message.bilibili.com/whisper/talk/%d" % tid)
    acc = cfg.get("account") if isinstance(cfg.get("account"), dict) else {}
    ck = cfg.get("cookie") if isinstance(cfg.get("cookie"), dict) else {}
    try:
        self_mid = int(acc.get("mid") or ck.get("dedeuserid") or 0)
    except (TypeError, ValueError):
        self_mid = 0

    raw_msgs = [m for m in (data.get("messages") or []) if isinstance(m, dict)]
    items = [_norm_session_msg(m, self_mid) for m in raw_msgs]
    # 按 seqno / ts 升序排列，符合对话阅读习惯（旧消息在上，新消息在下）
    items.sort(key=lambda x: (x["seqno"], x["ts"]))

    min_seqno = int(data.get("min_seqno") or 0)
    if not min_seqno and items:
        min_seqno = min(x["seqno"] for x in items if x["seqno"] > 0) if any(x["seqno"] > 0 for x in items) else 0
    has_more = bool(data.get("has_more")) and min_seqno > 0
    return {
        "ok": True,
        "talker_id": tid,
        "items": items,
        "has_more": has_more,
        "next_seqno": min_seqno if has_more else 0,
    }


def all_new(cfg: Dict[str, Any], ps: int = 20) -> List[Dict[str, Any]]:
    """按勾选类型拉一轮最新消息，供推送与聚合读取使用。"""
    opt = normalize(cfg.get("messages"))
    out: List[Dict[str, Any]] = []
    for kind in enabled_kinds(opt):
        try:
            res = list_messages(cfg, kind, 1, ps)
            out.extend(res["items"])
        except Exception:  # noqa: BLE001  单类失败不拖垮其余
            continue
    out.sort(key=_sort_key, reverse=True)
    return out


def mark_pushed(ids: List[str], account_key: str = "_active",
                items: Optional[List[Dict[str, Any]]] = None) -> None:
    with _pushed_lock:
        for i in ids:
            _pushed.add("%s|%s" % (account_key, i))
        if len(_pushed) > _PUSHED_MAX:
            _pushed.clear()
    ts_map = {str(m.get("id")): float(m.get("ts") or 0) for m in (items or [])}
    pairs = [(str(i), ts_map.get(str(i), 0.0)) for i in ids]
    try:
        store.msg_mark_pushed(account_key, pairs)
    except Exception:  # noqa: BLE001
        pass


def is_pushed(ids: List[str], account_key: str = "_active") -> List[bool]:
    with _pushed_lock:
        mem_hits = {i: ("%s|%s" % (account_key, i)) in _pushed for i in ids}
    try:
        unpushed = set(store.msg_filter_unpushed(account_key, ids))
        return [mem_hits.get(i, False) or (i not in unpushed) for i in ids]
    except Exception:  # noqa: BLE001
        return [mem_hits.get(i, False) for i in ids]


# ---- Webhook 推送 -------------------------------------------------------
def _fmt_push(m: Dict[str, Any], account_label: str = "") -> str:
    who = m["user"].get("nickname") or ("UID %s" % m["user"].get("mid"))
    prefix = "[%s] " % account_label if account_label else ""
    lines = ["%s[%s] %s" % (prefix, m["kind_label"], who)]
    if m.get("title"):
        lines.append("稿件：%s" % m["title"])
    lines.append("内容：%s" % (m.get("content") or "（无文本）"))
    if m.get("uri"):
        lines.append("链接：%s" % m["uri"])
    return "\n".join(lines)


def push_new(cfg: Dict[str, Any], messages: Optional[List[Dict[str, Any]]] = None,
             account_label: str = "") -> Dict[str, Any]:
    """把还没推过的消息推到 Webhook（走 notify.dispatch，复用现有平台适配）。"""
    from . import notify

    opt = normalize(cfg.get("messages"))
    if not opt["enabled"] or not opt["push"]:
        return {"pushed": 0, "reason": "消息推送未开启"}
    nopt = notify.normalize(cfg)
    if not nopt.get("enabled") or not nopt.get("url"):
        return {"pushed": 0, "reason": "未配置 Webhook 地址"}

    acc_key = _account_key(cfg)
    msgs = messages if messages is not None else all_new(cfg, opt["page_size"])

    # 首次为该账号建立静默基线：记录当前已有的消息但不刷屏推送，重启后也不会重复推送历史
    has_base = True
    try:
        has_base = store.msg_has_baseline(acc_key)
    except Exception:  # noqa: BLE001
        has_base = True

    if not has_base:
        try:
            store.msg_mark_baseline(acc_key)
        except Exception:  # noqa: BLE001
            pass
        if msgs:
            mark_pushed([m["id"] for m in msgs], account_key=acc_key, items=msgs)
        return {"pushed": 0, "skipped": 0, "baseline": True,
                "reason": "首次初始化基线，已跳过历史消息"}

    if not msgs:
        return {"pushed": 0, "reason": "没有新消息"}

    ids = [m["id"] for m in msgs]
    seen = is_pushed(ids, account_key=acc_key)
    fresh = [m for m, s in zip(msgs, seen) if not s]
    if not fresh:
        return {"pushed": 0, "reason": "本轮没有新消息"}

    # 只推最近的 N 条，避免积压后一次刷屏
    fresh.sort(key=_sort_key, reverse=True)
    batch = fresh[: opt["push_max_per_round"]]
    pushed_ids: List[str] = []
    title_prefix = "B站新消息" + ("（%s）" % account_label if account_label else "")
    for m in batch:
        try:
            res = notify.dispatch(cfg, "message",
                                  "%s：%s" % (title_prefix, m["kind_label"]),
                                  _fmt_push(m, account_label=account_label), "info")
            if res.get("sent"):
                pushed_ids.append(m["id"])
        except Exception:  # noqa: BLE001  推送失败绝不能影响主流程
            continue
    if pushed_ids:
        pushed_items = [m for m in batch if m["id"] in set(pushed_ids)]
        mark_pushed(pushed_ids, account_key=acc_key, items=pushed_items)
    return {"pushed": len(pushed_ids), "skipped": len(fresh) - len(batch),
            "reason": "" if pushed_ids else "推送失败"}
