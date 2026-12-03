"""六个修复点与流水线行为的语义测试。"""

import pytest

from fullstack.preload import (
    PreloadManager,
    audit_preload,
    build_preload,
    determinism_preload,
    fallback_preload,
    load_preload,
    metrics_preload,
    prl_cancel_on_route,
    prl_cache_rebuild,
    prl_critical_path,
    prl_dedupe_merge,
    prl_device_capability,
    prl_network_pause,
    render_preload,
    replay_preload,
    validate_preload,
)


def _resources():
    return [
        {"url": "/img/hero.webp", "type": "image", "size": 320_000,
         "route": "home"},
        {"url": "/api/home-feed", "type": "api", "size": 18_000,
         "route": "home"},
        {"url": "/css/main.css", "type": "style", "size": 60_000,
         "route": "home"},
        {"url": "/js/app.js", "type": "script", "size": 210_000,
         "route": "home"},
        # 与 /api/home-feed 重复（同 URL/类型/参数）。
        {"url": "/api/home-feed", "type": "api", "size": 18_000,
         "route": "home"},
        {"url": "/api/other", "type": "api", "size": 9_000,
         "route": "profile", "params": {"page": 1}},
    ]


# --- 1. 优先级按关键路径 ---------------------------------------------------

def test_critical_path_orders_api_before_image():
    result = prl_critical_path(_resources())
    order = result["order"]
    assert order.index("/api/home-feed") < order.index("/img/hero.webp")
    assert result["invariant_holds"] is True
    first = result["ordered"][0]
    assert first["fetchpriority"] == "high"
    image = next(r for r in result["ordered"] if r["type"] == "image")
    assert image["fetchpriority"] == "low"


def test_critical_path_violation_detected():
    # 手工把图片标成 tier 0、关键接口标成 tier 4，不变式必须判失败。
    result = prl_critical_path(
        [
            {"url": "/img/x.png", "type": "image", "tier": 0},
            {"url": "/api/x", "type": "api", "tier": 4},
        ]
    )
    assert result["invariant_holds"] is False


# --- 2. 预加载按路由取消 ---------------------------------------------------

def test_cancel_on_route_abandons_previous_route_tasks():
    events = [
        {"event": "enqueue", "id": "t1", "url": "/api/home-feed",
         "route": "home"},
        {"event": "enqueue", "id": "t2", "url": "/img/hero.webp",
         "route": "home"},
        {"event": "complete", "id": "t1"},
        {"event": "navigate", "route": "profile"},
    ]
    result = prl_cancel_on_route(events)
    assert result["active_route"] == "profile"
    assert [c["id"] for c in result["cancelled"]] == ["t2"]
    assert "t1" in result["completed"]
    assert result["active"] == []


def test_manager_navigate_cancels_pending_only():
    manager = PreloadManager(route="home")
    manager.enqueue({"url": "/api/home-feed", "type": "api"})
    manager.enqueue({"url": "/img/hero.webp", "type": "image"})
    first_id = manager.active_tasks()[0]["id"]
    manager.complete(first_id)
    cancelled = manager.navigate("profile")
    assert len(cancelled) == 1
    assert cancelled[0]["url"] == "/img/hero.webp"
    # 已完成任务的缓存保留。
    assert "/api/home-feed" in manager.cache


# --- 3. 请求按去重合并 -----------------------------------------------------

def test_dedupe_merges_identical_requests():
    result = prl_dedupe_merge(_resources())
    assert result["requested"] == 6
    assert result["unique"] == 5
    assert result["duplicates_suppressed"] == 1
    feed = next(i for i in result["inflight"] if i["url"] == "/api/home-feed")
    assert feed["subscribers"] == 2
    assert result["bytes_saved"] == 18_000


def test_dedupe_priority_conflict_keeps_higher():
    result = prl_dedupe_merge(
        [
            {"url": "/api/x", "type": "api", "fetchpriority": "low"},
            {"url": "/api/x", "type": "api", "fetchpriority": "high"},
        ]
    )
    assert result["unique"] == 1
    assert result["warnings"][0]["code"] == "priority_conflict"
    assert result["inflight"][0]["fetchpriority"] == "high"


def test_manager_enqueue_dedupes_inflight():
    manager = PreloadManager()
    r1 = manager.enqueue({"url": "/api/x", "type": "api"})
    r2 = manager.enqueue({"url": "/api/x", "type": "api"})
    assert r1["status"] == "pending"
    assert r2["status"] == "merged"
    assert r1["task_id"] == r2["task_id"]


# --- 4. 候选按设备能力 -----------------------------------------------------

def test_low_end_device_prunes_candidates():
    result = prl_device_capability(
        {"device_class": "low"}, _resources()
    )
    assert result["device_class"] == "low"
    assert len(result["selected_urls"]) <= result["budget"]["max_items"]
    # 关键接口必须保留，被裁剪的是低优先级资源。
    assert "/api/home-feed" in result["selected_urls"]
    assert all(d["reason"] in ("item_budget", "byte_budget")
               for d in result["dropped"])


def test_device_class_inferred_from_memory_and_cores():
    assert prl_device_capability({"memory": 1, "cores": 1},
                                 [{"url": "/x", "type": "prefetch"}]
                                 )["device_class"] == "low"
    assert prl_device_capability({"memory": 12, "cores": 12},
                                 [{"url": "/x", "type": "prefetch"}]
                                 )["device_class"] == "high"


def test_save_data_tightens_budget():
    normal = prl_device_capability({"device_class": "mid"}, _resources())
    saver = prl_device_capability(
        {"device_class": "mid", "saveData": True}, _resources()
    )
    assert saver["budget"]["max_items"] <= normal["budget"]["max_items"]
    assert saver["save_data"] is True


def test_manager_enforces_cumulative_item_budget():
    # 回归：逐条入队时 max_items 预算必须按累计负载生效，不能被绕过。
    manager = PreloadManager(device={"device_class": "low"})  # max_items=3
    results = [
        manager.enqueue({"url": f"/api/x{i}", "type": "api", "size": 100})
        for i in range(5)
    ]
    assert [r["status"] for r in results[:3]] == ["pending"] * 3
    assert all(r["status"] == "dropped" for r in results[3:])
    assert len(manager.active_tasks()) == 3


# --- 5. 网络按策略暂停 -----------------------------------------------------

def test_cellular_pauses_non_critical_but_keeps_api():
    result = prl_network_pause(
        {"effectiveType": "4g", "saveData": False,
         "connection": "cellular"},
        _resources(),
    )
    paused_urls = {p["url"] for p in result["paused_items"]}
    assert "/img/hero.webp" in paused_urls
    assert "/api/home-feed" not in paused_urls
    assert {r["url"] for r in result["running"]} >= {"/api/home-feed"}


def test_save_data_pauses_everything_including_critical():
    result = prl_network_pause(
        {"effectiveType": "4g", "saveData": True, "connection": "wifi"},
        _resources(),
    )
    assert result["paused"] is True
    assert {p["reason"] for p in result["paused_items"]} == {"save_data"}
    assert result["running"] == []


def test_wifi_resumes_paused_tasks():
    manager = PreloadManager(network={"connection": "wifi"})
    manager.enqueue({"url": "/img/hero.webp", "type": "image"})
    manager.apply_network(
        {"effectiveType": "4g", "saveData": False, "connection": "cellular"}
    )
    assert manager.active_tasks()[0]["status"] == "paused"
    manager.apply_network(
        {"effectiveType": "4g", "saveData": False, "connection": "wifi"}
    )
    assert manager.active_tasks()[0]["status"] == "pending"


# --- 6. 返回按缓存重建 -----------------------------------------------------

def test_cache_rebuild_uses_cache_without_network():
    cached = {"/api/home-feed": {"fresh": True},
              "/css/main.css": {"fresh": True}}
    result = prl_cache_rebuild({"cache": cached}, _resources())
    # /api/home-feed 在输入中出现两次，两次都命中，故命中数为 3。
    assert result["cache_hits"] == 3
    # 命中缓存的资源不应再出现在网络回源列表里。
    network_urls = {f["url"] for f in result["network_fetches"]}
    assert not network_urls.intersection(cached)
    restored_sources = {r["url"]: r["source"] for r in result["restored"]}
    assert restored_sources["/api/home-feed"] == "cache"
    assert result["white_screen"] is False


def test_bfcache_restores_everything_with_zero_network():
    result = prl_cache_rebuild({"bfcache": True}, _resources())
    assert result["source"] == "bfcache"
    assert result["network_fetches"] == []
    assert result["cache_misses"] == 0


def test_cache_miss_falls_back_to_network():
    result = prl_cache_rebuild({"cache": {}}, [
        {"url": "/api/x", "type": "api", "critical": True}
    ])
    assert result["cache_misses"] == 1
    assert result["network_fetches"][0]["url"] == "/api/x"
    assert result["white_screen"] is False


# --- 流水线 ----------------------------------------------------------------

def test_load_normalizes_bare_urls():
    result = load_preload(["/a/x.css", "/b/y.js"])
    types = {r["url"]: r["type"] for r in result["resources"]}
    assert types["/a/x.css"] == "style"
    assert types["/b/y.js"] == "script"


def test_build_plan_is_complete_and_auditable():
    plan = build_preload(_resources())
    assert plan["order"].index("/api/home-feed") < plan["order"].index(
        "/img/hero.webp"
    )
    assert plan["dedupe"]["duplicates_suppressed"] == 1
    # build 内部已完成去重，最终计划必须通过审计。
    assert plan["audit_ok"] is True
    assert plan["tags"], "计划应产出 preload 标签"


def test_render_emits_preload_and_prefetch_tags():
    result = render_preload(_resources())
    assert any('rel="preload"' in t for t in result["tags"])
    font_plan = render_preload([{"url": "/f.woff2", "type": "font"}])
    assert "crossorigin" in font_plan["tags"][0]


def test_validate_flags_duplicates_and_bad_url():
    result = validate_preload(
        [
            {"url": "/api/x", "type": "api"},
            {"url": "/api/x", "type": "api"},
            {"url": "", "type": "api"},
        ]
    )
    codes = {e["code"] for e in result["errors"]}
    assert "duplicate_request" in codes
    assert "empty_url" in codes
    assert result["ok"] is False


def test_metrics_reports_savings():
    result = metrics_preload(_resources())
    assert result["duplicates_suppressed"] == 1
    assert result["bytes_saved_by_dedupe"] == 18_000
    assert result["critical_count"] >= 1


def test_audit_covers_six_rules():
    # 审计原始输入：重复请求必须被识别为 fail。
    raw_audit = audit_preload(_resources())
    rules = {f["rule"] for f in raw_audit["findings"]}
    assert rules == {
        "critical_path", "cancel_on_route", "dedupe_merge",
        "device_capability", "network_pause", "cache_rebuild",
    }
    dedupe_finding = next(f for f in raw_audit["findings"]
                          if f["rule"] == "dedupe_merge")
    assert dedupe_finding["status"] == "fail"

    # 审计去重后的计划：六条规则全部通过。
    plan = build_preload(_resources())
    clean = audit_preload({"resources": plan["plan"],
                           "network": {"effectiveType": "4g",
                                       "saveData": False,
                                       "connection": "wifi"}})
    assert clean["ok"] is True
    assert all(f["status"] in ("pass", "skipped") for f in clean["findings"])


def test_fallback_degrades_lazy_and_retries_critical():
    result = fallback_preload(
        _resources(), ["/img/hero.webp", "/api/home-feed"]
    )
    by_url = {d["url"]: d["fallback"] for d in result["degraded"]}
    assert by_url["/img/hero.webp"] == "lazy_on_demand"
    assert by_url["/api/home-feed"] == "inline_retry"
    assert result["page_usable"] is True


def test_determinism_across_runs():
    result = determinism_preload(_resources())
    assert result["consistent"] is True


def test_replay_reproduces_final_state():
    result = replay_preload(
        [
            {"event": "enqueue", "url": "/api/home-feed", "type": "api",
             "route": "home"},
            {"event": "enqueue", "url": "/img/hero.webp", "type": "image",
             "route": "home"},
            {"event": "navigate", "route": "profile"},
        ]
    )
    assert result["events_replayed"] == 3
    # 两个任务都属于 home 路由，跳转 profile 时全部取消。
    assert result["final_state"]["task_counts"].get("cancelled") == 2
    assert result["final_state"]["route"] == "profile"


def test_all_contract_inputs_return_non_none():
    import fullstack.preload as mod
    names = [
        "prl_critical_path", "prl_cancel_on_route", "prl_dedupe_merge",
        "prl_device_capability", "prl_network_pause", "prl_cache_rebuild",
        "load_preload", "build_preload", "render_preload",
        "validate_preload", "metrics_preload", "audit_preload",
        "fallback_preload", "determinism_preload", "replay_preload",
    ]
    for name in names:
        assert getattr(mod, name)(1) is not None
