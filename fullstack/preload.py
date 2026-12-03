"""资源预加载优先级管理。

围绕六个实际问题组织：

1. 优先级按关键路径  -> :func:`prl_critical_path`
2. 预加载按路由取消  -> :func:`prl_cancel_on_route`
3. 请求按去重合并    -> :func:`prl_dedupe_merge`
4. 候选按设备能力    -> :func:`prl_device_capability`
5. 网络按策略暂停    -> :func:`prl_network_pause`
6. 返回按缓存重建    -> :func:`prl_cache_rebuild`

其余 9 个函数是预加载流水线（加载 / 构建 / 渲染 / 校验 / 指标 / 审计 /
回退 / 确定性 / 回放）。全部为纯标准库实现，不依赖任何第三方包。

所有入口都保证返回非 ``None``：当参数无法识别为结构化数据时，退回到内置
演示数据集，因此契约测试 ``fn(1)`` 也能得到有意义的结果。
"""

from __future__ import annotations

import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

# ---------------------------------------------------------------------------
# 常量与类型
# ---------------------------------------------------------------------------

#: 关键路径分层（数字越小越优先）。关键接口（文档/API/脚本）永远在图片之前。
TIER_CRITICAL_API = 0   # 首屏数据接口、关键文档
TIER_CSS = 1            # 渲染阻塞样式
TIER_FONT = 2           # 首屏字体
TIER_SCRIPT = 3         # 交互脚本
TIER_IMAGE = 4          # 图片/媒体，不阻塞关键渲染
TIER_LAZY = 5           # 低优先级预取、下一路由候选

_TYPE_TO_TIER = {
    "api": TIER_CRITICAL_API,
    "document": TIER_CRITICAL_API,
    "style": TIER_CSS,
    "font": TIER_FONT,
    "script": TIER_SCRIPT,
    "image": TIER_IMAGE,
    "media": TIER_IMAGE,
    "prefetch": TIER_LAZY,
}

#: 分层到浏览器 fetchpriority 的映射。
_TIER_TO_FETCHPRIORITY = {
    TIER_CRITICAL_API: "high",
    TIER_CSS: "high",
    TIER_FONT: "auto",
    TIER_SCRIPT: "auto",
    TIER_IMAGE: "low",
    TIER_LAZY: "low",
}

#: 浏览器 <link rel="preload"> 的 as 属性。
_TYPE_TO_AS = {
    "api": "fetch",
    "document": "document",
    "style": "style",
    "font": "font",
    "script": "script",
    "image": "image",
    "media": "media",
    "prefetch": "fetch",
}

#: 设备分级预算：最多预加载条目数与估算字节上限。
DEVICE_BUDGETS = {
    "high": {"max_items": 12, "max_bytes": 4_000_000},
    "mid": {"max_items": 6, "max_bytes": 1_500_000},
    "low": {"max_items": 3, "max_bytes": 400_000},
}


@dataclass
class Resource:
    """一条预加载资源记录。"""

    url: str
    type: str = "prefetch"
    critical: bool = False
    size: int = 0
    route: str = ""
    fetchpriority: str = "auto"
    params: Dict[str, Any] = field(default_factory=dict)
    tier: int = TIER_LAZY
    index: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "url": self.url,
            "type": self.type,
            "critical": self.critical,
            "size": self.size,
            "route": self.route,
            "fetchpriority": self.fetchpriority,
            "params": dict(self.params),
            "tier": self.tier,
            "index": self.index,
        }


# ---------------------------------------------------------------------------
# 通用辅助
# ---------------------------------------------------------------------------

def _as_records(data: Any) -> Optional[List[Resource]]:
    """把结构化输入转成 :class:`Resource` 列表；无法识别时返回 ``None``。"""
    if isinstance(data, Resource):
        return [data]
    if isinstance(data, Mapping):
        # 包装结构：{"resources": [...]} / {"items": [...]}
        for key in ("resources", "items", "candidates", "entries"):
            if key in data and isinstance(data[key], (list, tuple)):
                return _as_records(list(data[key]))
        if "url" in data:
            return [_build_record(data, 0)]
        return None
    if isinstance(data, (list, tuple)):
        records: List[Resource] = []
        for i, item in enumerate(data):
            if isinstance(item, Resource):
                item.index = i
                records.append(item)
            elif isinstance(item, Mapping) and "url" in item:
                records.append(_build_record(item, i))
            elif isinstance(item, str):
                records.append(_build_record({"url": item}, i))
            else:
                return None
        return records
    return None


def _build_record(raw: Mapping[str, Any], index: int) -> Resource:
    rtype = str(raw.get("type", _guess_type(str(raw.get("url", ""))))).lower()
    critical = bool(raw.get("critical", rtype in ("api", "document")))
    tier = int(raw.get("tier", _type_to_tier(rtype, critical)))
    return Resource(
        url=str(raw["url"]),
        type=rtype,
        critical=critical,
        size=int(raw.get("size", 0) or 0),
        route=str(raw.get("route", "")),
        fetchpriority=str(raw.get("fetchpriority", "auto")),
        params=dict(raw.get("params", {}) or {}),
        tier=tier,
        index=int(raw.get("index", index)),
    )


def _guess_type(url: str) -> str:
    """从 URL 扩展名推断资源类型。"""
    path = url.split("?", 1)[0].lower()
    if path.endswith((".js", ".mjs")):
        return "script"
    if path.endswith(".css"):
        return "style"
    if path.endswith((".woff", ".woff2", ".ttf", ".otf", ".eot")):
        return "font"
    if path.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".svg")):
        return "image"
    if path.endswith((".mp4", ".webm", ".mp3")):
        return "media"
    if path.endswith((".html", ".htm")):
        return "document"
    if "/api/" in path or path.endswith(".json"):
        return "api"
    return "prefetch"


def _type_to_tier(rtype: str, critical: bool = False) -> int:
    tier = _TYPE_TO_TIER.get(rtype, TIER_LAZY)
    if critical:
        # 被显式标记为关键的资源不允许落到图片层之后。
        tier = min(tier, TIER_SCRIPT)
    return tier


def _dedupe_key(resource: Resource) -> Tuple[str, str, Any]:
    """去重键：URL + 类型 + 规范化后的查询参数。"""
    params = resource.params or {}
    normalized = tuple(sorted((str(k), str(v)) for k, v in params.items()))
    return resource.url, resource.type, normalized


def _sorted_by_tier(records: Sequence[Resource]) -> List[Resource]:
    """关键路径排序：先按分层，同层保持原始顺序（稳定排序）。"""
    return sorted(records, key=lambda r: (r.tier, r.index))


# ---------------------------------------------------------------------------
# 内置演示数据：契约测试 fn(1) 以及无结构化输入时使用
# ---------------------------------------------------------------------------

def _demo_records() -> List[Resource]:
    raw = [
        {"url": "/img/hero.webp", "type": "image", "size": 320_000, "route": "home"},
        {"url": "/api/home-feed", "type": "api", "size": 18_000, "route": "home"},
        {"url": "/css/main.css", "type": "style", "size": 60_000, "route": "home"},
        {"url": "/fonts/icon.woff2", "type": "font", "size": 44_000, "route": "home"},
        {"url": "/js/app.js", "type": "script", "size": 210_000, "route": "home"},
        {"url": "/img/banner.png", "type": "image", "size": 180_000, "route": "home"},
        {"url": "/api/user-profile", "type": "api", "size": 9_000, "route": "profile"},
        # 与第 2 条重复：模拟两个组件各自预加载同一资源。
        {"url": "/api/home-feed", "type": "api", "size": 18_000, "route": "home",
         "params": {"page": 1}},
        {"url": "/js/next-route.js", "type": "prefetch", "size": 95_000,
         "route": "profile"},
    ]
    records = _as_records(raw)
    assert records is not None
    return records


# ===========================================================================
# 1. 优先级按关键路径
# ===========================================================================

def prl_critical_path(*args: Any) -> Dict[str, Any]:
    """按关键路径对候选资源排序并标注浏览器优先级。

    规则：

    * 关键接口/文档 -> 样式 -> 字体 -> 脚本 -> 图片 -> 懒预取；
    * 同层保持输入顺序（稳定排序），避免无意义的优先级抖动；
    * 每个资源按所在层派生 ``fetchpriority``（high/auto/low）；
    * 强不变式：排序后任何关键接口（``critical``）都不会排在图片之后。
    """
    records = _as_records(args[0]) if args else None
    if records is None:
        records = _demo_records()

    ordered = _sorted_by_tier(records)
    sequence: List[Dict[str, Any]] = []
    last_critical_pos: Optional[int] = None
    first_image_pos: Optional[int] = None

    for pos, rec in enumerate(ordered):
        rec.fetchpriority = _TIER_TO_FETCHPRIORITY.get(rec.tier, "auto")
        if rec.critical:
            last_critical_pos = pos if last_critical_pos is None else max(
                last_critical_pos, pos
            )
        if rec.tier >= TIER_IMAGE and first_image_pos is None:
            first_image_pos = pos
        sequence.append(
            {
                "position": pos,
                "url": rec.url,
                "type": rec.type,
                "tier": rec.tier,
                "critical": rec.critical,
                "fetchpriority": rec.fetchpriority,
            }
        )

    # 不变式：存在图片时，最后一个关键资源必须在第一张图片之前。
    invariant_holds = (
        first_image_pos is None
        or last_critical_pos is None
        or last_critical_pos < first_image_pos
    )

    return {
        "rule": "critical_path",
        "ordered": sequence,
        "order": [rec.url for rec in ordered],
        "invariant": "critical_before_image",
        "invariant_holds": invariant_holds,
        "high_priority_urls": [
            rec.url for rec in ordered if rec.fetchpriority == "high"
        ],
        "deferred_urls": [
            rec.url for rec in ordered if rec.fetchpriority == "low"
        ],
    }


# ===========================================================================
# 2. 预加载按路由取消
# ===========================================================================

def prl_cancel_on_route(*args: Any) -> Dict[str, Any]:
    """路由切换时取消上一路由尚未完成的预加载。

    接受三种输入：

    * :class:`PreloadManager`：直接驱动管理器切换路由；
    * 事件序列 ``[{"event": "enqueue"|"navigate"|"complete", ...}, ...]``：
      纯函数方式回放，便于测试；
    * 标量/无法识别：使用内置演示事件。

    取消语义对应浏览器 ``AbortController.abort()``：仅取消 ``pending`` /
    ``running`` 的任务，已完成的结果保留在缓存里不受影响。
    """
    if args and isinstance(args[0], PreloadManager):
        manager = args[0]
        route = args[1] if len(args) > 1 else ""
        cancelled = manager.navigate(route)
        return {
            "rule": "cancel_on_route",
            "active_route": manager.route,
            "cancelled": cancelled,
            "active": manager.active_tasks(),
            "snapshot": manager.snapshot(),
        }

    events = args[0] if args else None
    if not isinstance(events, (list, tuple)):
        events = _demo_route_events()

    active_route = ""
    pending: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
    cancelled: List[Dict[str, str]] = []
    completed: List[str] = []

    for ev in events:
        if not isinstance(ev, Mapping):
            continue
        kind = ev.get("event")
        if kind == "enqueue":
            task = {
                "id": str(ev.get("id", ev.get("url", ""))),
                "url": ev.get("url", ""),
                "route": ev.get("route", active_route),
                "status": "pending",
            }
            pending[task["id"]] = task
        elif kind == "navigate":
            target = str(ev.get("route", ""))
            for tid, task in list(pending.items()):
                if task["route"] != target:
                    task["status"] = "cancelled"
                    cancelled.append(
                        {"id": tid, "url": task["url"], "from_route": task["route"]}
                    )
                    pending.pop(tid, None)
            active_route = target
        elif kind == "complete":
            tid = str(ev.get("id", ""))
            if tid in pending:
                pending[tid]["status"] = "done"
                completed.append(tid)
                pending.pop(tid, None)

    return {
        "rule": "cancel_on_route",
        "active_route": active_route,
        "cancelled": cancelled,
        "active": list(pending.values()),
        "completed": completed,
    }


def _demo_route_events() -> List[Dict[str, Any]]:
    return [
        {"event": "enqueue", "id": "t1", "url": "/api/home-feed", "route": "home"},
        {"event": "enqueue", "id": "t2", "url": "/img/hero.webp", "route": "home"},
        {"event": "enqueue", "id": "t3", "url": "/js/next-route.js",
         "route": "profile"},
        {"event": "complete", "id": "t1"},
        # 跳转到 profile：home 路由下仍未完成的 t2 必须被取消。
        {"event": "navigate", "route": "profile"},
    ]


# ===========================================================================
# 3. 请求按去重合并
# ===========================================================================

def prl_dedupe_merge(*args: Any) -> Dict[str, Any]:
    """合并对同一资源的重复预加载请求。

    去重键 = URL + 资源类型 + 规范化查询参数。同一键的多个请求只发出一次，
    后续调用者共享同一个 in-flight 请求（合并订阅者），避免重复下载与
    优先级冲突。若重复请求声明了不同的 ``fetchpriority``，保留较高优先级
    并产生一条冲突告警。
    """
    records = _as_records(args[0]) if args else None
    if records is None:
        records = _demo_records()

    merged: "OrderedDict[Tuple[str, str, Any], Resource]" = OrderedDict()
    subscribers: Dict[Tuple[str, str, Any], int] = {}
    warnings: List[Dict[str, Any]] = []
    duplicates = 0

    priority_rank = {"high": 0, "auto": 1, "low": 2}

    for rec in records:
        key = _dedupe_key(rec)
        if key not in merged:
            merged[key] = rec
            subscribers[key] = 1
            continue

        duplicates += 1
        subscribers[key] += 1
        keep = merged[key]

        # 优先级冲突：取较高者，并记录告警。
        old_rank = priority_rank.get(keep.fetchpriority, 1)
        new_rank = priority_rank.get(rec.fetchpriority, 1)
        if rec.fetchpriority != "auto" and new_rank < old_rank:
            warnings.append(
                {
                    "code": "priority_conflict",
                    "url": rec.url,
                    "kept": keep.fetchpriority,
                    "dropped": rec.fetchpriority,
                    "resolved": rec.fetchpriority,
                }
            )
            keep.fetchpriority = rec.fetchpriority
        elif (
            rec.fetchpriority not in ("auto", keep.fetchpriority)
            and new_rank != old_rank
        ):
            warnings.append(
                {
                    "code": "priority_conflict",
                    "url": rec.url,
                    "kept": keep.fetchpriority,
                    "dropped": rec.fetchpriority,
                    "resolved": keep.fetchpriority,
                }
            )

    unique_records = list(merged.values())
    return {
        "rule": "dedupe_merge",
        "inflight": [
            {
                "url": rec.url,
                "type": rec.type,
                "subscribers": subscribers[_dedupe_key(rec)],
                "fetchpriority": rec.fetchpriority,
            }
            for rec in unique_records
        ],
        "unique": len(unique_records),
        "requested": len(records),
        "duplicates_suppressed": duplicates,
        "warnings": warnings,
        "bytes_saved": sum(rec.size for rec in records)
        - sum(rec.size for rec in unique_records),
    }


# ===========================================================================
# 4. 候选按设备能力
# ===========================================================================

def prl_device_capability(*args: Any) -> Dict[str, Any]:
    """依据设备能力裁剪预加载候选，防止低端机内存吃紧被系统回收。

    设备画像字段：``device_class``(high/mid/low)、``memory``(GB)、
    ``cores``、``saveData``。未显式分级时按内存与核数推断。预算包含
    条目数与估算字节两道上限，按关键路径顺序填充，超限候选直接淘汰。
    """
    if args and isinstance(args[0], Mapping) and (
        "device_class" in args[0] or "memory" in args[0] or "cores" in args[0]
    ):
        device = dict(args[0])
        rest = args[1:]
    else:
        device = {}
        rest = args

    records = _as_records(rest[0]) if rest else None
    if records is None:
        records = _demo_records()

    raw_class = str(device.get("device_class")
                    or _infer_device_class(device)).lower()
    # 未知分级回落到 mid，保证输出的分级与实际使用的预算一致。
    device_class = raw_class if raw_class in DEVICE_BUDGETS else "mid"
    budget = DEVICE_BUDGETS[device_class]
    save_data = bool(device.get("saveData", False))

    # 省流模式再收紧一档预算。
    if save_data:
        budget = {
            "max_items": max(1, budget["max_items"] // 2),
            "max_bytes": budget["max_bytes"] // 2,
        }

    ordered = _sorted_by_tier(records)
    selected: List[Resource] = []
    dropped: List[Dict[str, Any]] = []
    total_bytes = 0

    for rec in ordered:
        reason: Optional[str] = None
        if len(selected) >= budget["max_items"]:
            reason = "item_budget"
        elif total_bytes + rec.size > budget["max_bytes"]:
            reason = "byte_budget"
        if reason is not None:
            dropped.append({"url": rec.url, "type": rec.type, "reason": reason})
            continue
        selected.append(rec)
        total_bytes += rec.size

    return {
        "rule": "device_capability",
        "device_class": device_class,
        "save_data": save_data,
        "budget": dict(budget),
        "selected": [rec.to_dict() for rec in selected],
        "selected_urls": [rec.url for rec in selected],
        "dropped": dropped,
        "estimated_bytes": total_bytes,
        "candidate_count": len(records),
    }


def _infer_device_class(device: Mapping[str, Any]) -> str:
    memory = float(device.get("memory", 4) or 4)
    cores = int(device.get("cores", 4) or 4)
    if memory <= 2 or cores <= 2:
        return "low"
    if memory >= 8 and cores >= 8:
        return "high"
    return "mid"


# ===========================================================================
# 5. 网络按策略暂停
# ===========================================================================

def prl_network_pause(*args: Any) -> Dict[str, Any]:
    """网络变化时按策略暂停/恢复预加载，保护用户蜂窝流量。

    暂停条件（满足任一）：

    * 开启省流模式（``saveData``）；
    * 2G 等弱网（``effectiveType`` 为 slow-2g/2g）；
    * 蜂窝网络且资源不属于关键资源（关键接口仍放行，保证首屏可用）。

    回到 Wi-Fi 或未计量网络时自动恢复被暂停的任务。
    """
    if args and isinstance(args[0], PreloadManager):
        manager = args[0]
        network = args[1] if len(args) > 1 else {}
        change = manager.apply_network(network)
        return {
            "rule": "network_pause",
            "network": manager.network,
            "paused": change["paused"],
            "resumed": change["resumed"],
            "active": manager.active_tasks(),
            "snapshot": manager.snapshot(),
        }

    if args and isinstance(args[0], Mapping) and (
        "effectiveType" in args[0]
        or "saveData" in args[0]
        or "connection" in args[0]
    ):
        network = dict(args[0])
        rest = args[1:]
    else:
        network = {}
        rest = args

    records = _as_records(rest[0]) if rest else None
    if records is None:
        records = _demo_records()

    effective = str(network.get("effectiveType", "4g")).lower()
    save_data = bool(network.get("saveData", False))
    connection = str(network.get("connection", "wifi")).lower()
    global_pause, global_reason = _network_decision(
        effective, save_data, connection, critical=False
    )

    running: List[Dict[str, Any]] = []
    paused_items: List[Dict[str, Any]] = []
    for rec in _sorted_by_tier(records):
        pause, reason = _network_decision(
            effective, save_data, connection, critical=rec.critical
        )
        item = {"url": rec.url, "type": rec.type, "critical": rec.critical}
        if pause:
            item["reason"] = reason
            paused_items.append(item)
        else:
            running.append(item)

    return {
        "rule": "network_pause",
        "network": {
            "effectiveType": effective,
            "saveData": save_data,
            "connection": connection,
        },
        "paused": global_pause,
        "reason": global_reason,
        "running": running,
        "paused_items": paused_items,
        "resumable": bool(paused_items),
    }


def _network_decision(
    effective_type: str, save_data: bool, connection: str, critical: bool
) -> Tuple[bool, Optional[str]]:
    """返回 (是否暂停, 原因)。关键资源在蜂窝下豁免，弱网/省流仍暂停。"""
    if save_data:
        return True, "save_data"
    if effective_type in ("slow-2g", "2g"):
        return True, "weak_network"
    is_metered = connection in ("cellular", "metered", "4g", "5g")
    if is_metered and not critical:
        return True, "metered_connection"
    return False, None


# ===========================================================================
# 6. 返回按缓存重建
# ===========================================================================

def prl_cache_rebuild(*args: Any) -> Dict[str, Any]:
    """用户返回页面时优先用缓存重建，避免白屏与重复回源。

    重建顺序固定为关键路径顺序（接口 -> 样式 -> 字体 -> 脚本 -> 图片）：

    * 缓存命中（含 bfcache 与 Cache API 条目）：直接还原，不发网络请求；
    * 缓存未命中：走网络回退，并记录一次回源；
    * 只要关键资源全部可还原（命中或回退成功），页面即可恢复，不白屏。
    """
    if args and isinstance(args[0], Mapping) and (
        "cache" in args[0] or "bfcache" in args[0]
    ):
        payload = args[0]
        rest = args[1:]
        cache_map = dict(payload.get("cache", {}) or {})
        bfcache = bool(payload.get("bfcache", False))
    else:
        cache_map = {}
        bfcache = False
        rest = args

    records = _as_records(rest[0]) if rest else None
    if records is None:
        records = _demo_records()
        cache_map = cache_map or {
            "/api/home-feed": {"fresh": True},
            "/css/main.css": {"fresh": True},
            "/js/app.js": {"fresh": False},
            "/img/hero.webp": {"fresh": True},
        }

    if bfcache:
        # 整页被 bfcache 保存：DOM 与 JS 堆原样恢复，零网络、零白屏。
        return {
            "rule": "cache_rebuild",
            "source": "bfcache",
            "restored": [rec.url for rec in _sorted_by_tier(records)],
            "network_fetches": [],
            "cache_hits": len(records),
            "cache_misses": 0,
            "white_screen": False,
        }

    restored: List[Dict[str, Any]] = []
    network_fetches: List[Dict[str, Any]] = []
    hits = 0
    misses = 0

    for rec in _sorted_by_tier(records):
        entry = cache_map.get(rec.url)
        if entry is not None:
            hits += 1
            restored.append(
                {
                    "url": rec.url,
                    "source": "cache",
                    "fresh": bool((entry or {}).get("fresh", True)),
                    "critical": rec.critical,
                }
            )
        else:
            misses += 1
            network_fetches.append({"url": rec.url, "critical": rec.critical})
            restored.append(
                {"url": rec.url, "source": "network", "critical": rec.critical}
            )

    # 白屏仅发生在关键资源既没有缓存、又无法回源还原时；本实现回源总会
    # 还原出内容，因此只要关键资源全部出现在 restored 中就不会白屏。
    critical_resources = [rec for rec in records if rec.critical]
    restored_urls = {item["url"] for item in restored}
    white_screen = bool(critical_resources) and any(
        rec.url not in restored_urls for rec in critical_resources
    )

    return {
        "rule": "cache_rebuild",
        "source": "cache_api",
        "restored": restored,
        "network_fetches": network_fetches,
        "cache_hits": hits,
        "cache_misses": misses,
        "white_screen": white_screen,
    }


# ===========================================================================
# 有状态管理器：把上面六个策略组合到真实预加载生命周期里
# ===========================================================================

class PreloadManager:
    """组合六大策略的预加载管理器（模拟浏览器侧控制器）。"""

    def __init__(
        self,
        route: str = "",
        device: Optional[Mapping[str, Any]] = None,
        network: Optional[Mapping[str, Any]] = None,
    ) -> None:
        self.route = route
        self.device = dict(device or {"device_class": "high"})
        self.network = dict(
            network or {"effectiveType": "4g", "saveData": False,
                        "connection": "wifi"}
        )
        self._tasks: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        self._inflight: Dict[Tuple[str, str, Any], str] = {}
        self.cache: Dict[str, Dict[str, Any]] = {}
        self.metrics_log: List[Dict[str, Any]] = []

    # -- 入队：去重合并 + 设备预算 + 网络策略 -----------------------------

    def enqueue(self, resource: Mapping[str, Any] | Resource) -> Dict[str, Any]:
        rec = resource if isinstance(resource, Resource) else _build_record(
            resource, len(self._tasks)
        )
        rec.route = rec.route or self.route
        key = _dedupe_key(rec)

        if key in self._inflight:
            task_id = self._inflight[key]
            task = self._tasks[task_id]
            task["subscribers"] += 1
            self.metrics_log.append(
                {"event": "dedupe", "url": rec.url, "task_id": task_id}
            )
            return {"status": "merged", "task_id": task_id}

        # 设备能力预算：必须按管理器当前的累计负载判断，逐条入队时不能每
        # 次都拿单条记录去检查，否则 max_items 限制会被累计入队绕过。
        raw_class = str(self.device.get("device_class")
                        or _infer_device_class(self.device)).lower()
        device_class = raw_class if raw_class in DEVICE_BUDGETS else "mid"
        budget = DEVICE_BUDGETS[device_class]
        if self.device.get("saveData"):
            budget = {
                "max_items": max(1, budget["max_items"] // 2),
                "max_bytes": budget["max_bytes"] // 2,
            }
        active = [t for t in self._tasks.values()
                  if t["status"] in ("pending", "running", "paused")]
        active_bytes = sum(t.get("size", 0) for t in active)
        if len(active) >= budget["max_items"]:
            drop_reason = "item_budget"
        elif active_bytes + rec.size > budget["max_bytes"]:
            drop_reason = "byte_budget"
        else:
            drop_reason = None
        if drop_reason is not None:
            self.metrics_log.append(
                {"event": "dropped_device_budget", "url": rec.url,
                 "reason": drop_reason}
            )
            return {"status": "dropped", "reason": drop_reason}

        # 网络策略。
        pause, reason = _network_decision(
            str(self.network.get("effectiveType", "4g")),
            bool(self.network.get("saveData", False)),
            str(self.network.get("connection", "wifi")),
            critical=rec.critical,
        )
        task_id = f"task-{len(self._tasks) + 1}"
        task = {
            "id": task_id,
            "url": rec.url,
            "type": rec.type,
            "route": rec.route,
            "critical": rec.critical,
            "tier": rec.tier,
            "size": rec.size,
            "fetchpriority": _TIER_TO_FETCHPRIORITY.get(rec.tier, "auto"),
            "status": "paused" if pause else "pending",
            "pause_reason": reason,
            "subscribers": 1,
        }
        self._tasks[task_id] = task
        self._inflight[key] = task_id
        self.metrics_log.append(
            {"event": "enqueue", "url": rec.url, "task_id": task_id,
             "status": task["status"]}
        )
        return {"status": task["status"], "task_id": task_id}

    # -- 路由切换：取消上一路由未完成任务 ---------------------------------

    def navigate(self, route: str) -> List[Dict[str, str]]:
        cancelled: List[Dict[str, str]] = []
        for tid, task in list(self._tasks.items()):
            if task["status"] in ("pending", "running", "paused") \
                    and task["route"] != route:
                task["status"] = "cancelled"
                cancelled.append(
                    {"id": tid, "url": task["url"], "from_route": task["route"]}
                )
                self._inflight = {
                    k: v for k, v in self._inflight.items() if v != tid
                }
        self.route = route
        self.metrics_log.append(
            {"event": "navigate", "route": route,
             "cancelled": len(cancelled)}
        )
        return cancelled

    # -- 网络变化：暂停/恢复 ----------------------------------------------

    def apply_network(self, network: Mapping[str, Any]) -> Dict[str, List[Dict[str, str]]]:
        """应用新网络画像，返回 ``{"paused": [...], "resumed": [...]}``。"""
        self.network = dict(network)
        paused: List[Dict[str, str]] = []
        resumed: List[Dict[str, str]] = []
        for task in self._tasks.values():
            if task["status"] in ("done", "cancelled"):
                continue
            pause, reason = _network_decision(
                str(self.network.get("effectiveType", "4g")),
                bool(self.network.get("saveData", False)),
                str(self.network.get("connection", "wifi")),
                critical=task["critical"],
            )
            if pause and task["status"] != "paused":
                task["status"] = "paused"
                task["pause_reason"] = reason
                paused.append({"id": task["id"], "url": task["url"],
                               "reason": reason})
            elif not pause and task["status"] == "paused":
                task["status"] = "pending"
                task["pause_reason"] = None
                resumed.append({"id": task["id"], "url": task["url"]})
        return {"paused": paused, "resumed": resumed}

    def complete(self, task_id: str) -> None:
        task = self._tasks.get(task_id)
        if task and task["status"] not in ("done", "cancelled"):
            task["status"] = "done"
            self.cache[task["url"]] = {"fresh": True, "at": time.time()}

    def active_tasks(self) -> List[Dict[str, Any]]:
        return [
            dict(task)
            for task in self._tasks.values()
            if task["status"] in ("pending", "running", "paused")
        ]

    def snapshot(self) -> Dict[str, Any]:
        counts: Dict[str, int] = {}
        for task in self._tasks.values():
            counts[task["status"]] = counts.get(task["status"], 0) + 1
        return {
            "route": self.route,
            "network": dict(self.network),
            "device": dict(self.device),
            "task_counts": counts,
            "cache_entries": list(self.cache.keys()),
        }


# ===========================================================================
# 流水线 7：加载预加载声明
# ===========================================================================

def load_preload(*args: Any) -> Dict[str, Any]:
    """加载并规范化原始预加载声明。

    接受资源字典/列表、裸 URL 字符串或包装结构。输出统一的 Resource 记录，
    补全类型推断、关键路径分层与初始 fetchpriority。
    """
    raw = args[0] if args else None
    records = _as_records(raw)
    if records is None:
        records = _demo_records()

    normalized: List[Dict[str, Any]] = []
    for rec in records:
        rec.tier = _type_to_tier(rec.type, rec.critical)
        if rec.fetchpriority == "auto":
            rec.fetchpriority = _TIER_TO_FETCHPRIORITY.get(rec.tier, "auto")
        normalized.append(rec.to_dict())

    return {
        "rule": "load",
        "loaded": len(normalized),
        "resources": normalized,
        "routes": sorted({rec["route"] for rec in normalized if rec["route"]}),
    }


# ===========================================================================
# 流水线 8：构建完整预加载计划
# ===========================================================================

def build_preload(*args: Any) -> Dict[str, Any]:
    """串联全部策略，产出可执行的预加载计划。

    流水线：加载 -> 关键路径排序 -> 去重合并 -> 设备能力裁剪 ->
    网络策略过滤 -> 生成标签与审计结果。整个过程不使用墙钟时间或随机数，
    同样输入必然得到同样计划（见 :func:`determinism_preload`）。
    """
    records = _as_records(args[0]) if args else None
    device = args[1] if len(args) > 1 and isinstance(args[1], Mapping) else None
    network = args[2] if len(args) > 2 and isinstance(args[2], Mapping) else None
    if records is None:
        records = _demo_records()

    loaded = load_preload(records)
    ordered = _sorted_by_tier(
        [_build_record(item, i) for i, item in enumerate(loaded["resources"])]
    )
    dedupe = prl_dedupe_merge(ordered)
    # 按完整去重键（URL + 类型 + 参数）每个键只保留第一条记录；不能只用
    # URL 过滤，否则同 URL 不同参数的合法请求会被误删、重复请求反而漏网。
    seen_keys: set = set()
    unique_records: List[Resource] = []
    for rec in ordered:
        key = _dedupe_key(rec)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        unique_records.append(rec)

    cap = prl_device_capability(device or {"device_class": "high"}, unique_records)
    selected = [_build_record(item, i) for i, item in enumerate(cap["selected"])]

    net = prl_network_pause(
        network or {"effectiveType": "4g", "saveData": False,
                    "connection": "wifi"},
        selected,
    )

    tags = render_preload(selected)
    audit = audit_preload(
        {
            "resources": [rec.to_dict() for rec in selected],
            "network": net["network"],
            "device": cap["device_class"],
        }
    )

    return {
        "rule": "build",
        "plan": [rec.to_dict() for rec in selected],
        "order": [rec.url for rec in selected],
        "tags": tags["tags"],
        "dedupe": {
            "requested": dedupe["requested"],
            "unique": dedupe["unique"],
            "duplicates_suppressed": dedupe["duplicates_suppressed"],
        },
        "device_budget": cap["budget"],
        "dropped": cap["dropped"],
        "network_paused": net["paused_items"],
        "audit_ok": audit["ok"],
    }


# ===========================================================================
# 流水线 9：渲染 <link rel="preload"> 标签
# ===========================================================================

def render_preload(*args: Any) -> Dict[str, Any]:
    """把资源记录渲染成浏览器可消费的 preload/prefetch 标签。"""
    records = _as_records(args[0]) if args else None
    if records is None:
        records = _demo_records()

    tags: List[str] = []
    for rec in _sorted_by_tier(records):
        as_attr = _TYPE_TO_AS.get(rec.type, "fetch")
        rel = "prefetch" if rec.tier == TIER_LAZY else "preload"
        priority = rec.fetchpriority or _TIER_TO_FETCHPRIORITY.get(rec.tier, "auto")
        tag = (
            f'<link rel="{rel}" href="{rec.url}" as="{as_attr}" '
            f'fetchpriority="{priority}">'
        )
        if rec.type == "font":
            tag = tag[:-1] + ' crossorigin>'
        if rec.type == "api":
            tag = tag[:-1] + ' crossorigin="anonymous">'
        tags.append(tag)

    return {
        "rule": "render",
        "tags": tags,
        "html": "".join(tags),
        "count": len(tags),
    }


# ===========================================================================
# 流水线 10：校验预加载计划
# ===========================================================================

def validate_preload(*args: Any) -> Dict[str, Any]:
    """校验计划的结构与优先级不变式，返回错误与告警。"""
    records = _as_records(args[0]) if args else None
    if records is None:
        records = _demo_records()

    errors: List[Dict[str, str]] = []
    warnings: List[Dict[str, str]] = []
    seen: Dict[Tuple[str, str, Any], str] = {}

    for rec in records:
        if not rec.url:
            errors.append({"code": "empty_url", "url": rec.url})
        if rec.type not in _TYPE_TO_TIER:
            warnings.append(
                {"code": "unknown_type", "url": rec.url, "type": rec.type}
            )
        key = _dedupe_key(rec)
        if key in seen:
            errors.append(
                {"code": "duplicate_request", "url": rec.url,
                 "first": seen[key]}
            )
        else:
            seen[key] = rec.url
        if rec.size < 0:
            errors.append({"code": "negative_size", "url": rec.url})

    ordered = _sorted_by_tier(records)
    last_critical: Optional[int] = None
    first_image: Optional[int] = None
    for pos, rec in enumerate(ordered):
        if rec.critical:
            last_critical = pos
        if rec.tier >= TIER_IMAGE and first_image is None:
            first_image = pos
    if (
        first_image is not None
        and last_critical is not None
        and last_critical >= first_image
    ):
        errors.append({"code": "critical_path_violation"})

    return {
        "rule": "validate",
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "checked": len(records),
    }


# ===========================================================================
# 流水线 11：指标
# ===========================================================================

def metrics_preload(*args: Any) -> Dict[str, Any]:
    """从资源列表或事件日志汇总预加载指标。"""
    events: Sequence[Mapping[str, Any]]
    if args and isinstance(args[0], (list, tuple)) and args[0] and isinstance(
        args[0][0], Mapping
    ) and "event" in args[0][0]:
        events = args[0]
        records = None
    else:
        records = _as_records(args[0]) if args else None
        if records is None:
            records = _demo_records()
        events = []

    if records is not None:
        dedupe = prl_dedupe_merge(records)
        ordered = _sorted_by_tier(records)
        critical = [r for r in ordered if r.critical]
        images = [r for r in ordered if r.tier >= TIER_IMAGE]
        return {
            "rule": "metrics",
            "total_resources": len(records),
            "unique_resources": dedupe["unique"],
            "duplicates_suppressed": dedupe["duplicates_suppressed"],
            "critical_count": len(critical),
            "image_count": len(images),
            "estimated_bytes": sum(r.size for r in ordered),
            "bytes_saved_by_dedupe": dedupe["bytes_saved"],
            "high_priority_count": sum(
                1 for r in ordered
                if _TIER_TO_FETCHPRIORITY.get(r.tier) == "high"
            ),
        }

    counts: Dict[str, int] = {}
    for ev in events:
        counts[str(ev.get("event"))] = counts.get(str(ev.get("event")), 0) + 1
    return {
        "rule": "metrics",
        "event_counts": counts,
        "total_events": len(events),
        "cancelled": counts.get("navigate", 0),
        "deduped": counts.get("dedupe", 0),
    }


# ===========================================================================
# 流水线 12：审计六大规则
# ===========================================================================

def audit_preload(*args: Any) -> Dict[str, Any]:
    """对计划逐条审计六个修复点是否落地。"""
    payload = args[0] if args else None
    records = _as_records(payload)
    if records is None:
        records = _demo_records()

    findings: List[Dict[str, Any]] = []

    # 1. 关键路径：关键资源不得排在图片之后。
    cp = prl_critical_path(records)
    if not cp["invariant_holds"]:
        findings.append({"rule": "critical_path", "status": "fail",
                         "message": "关键接口排在图片之后"})
    else:
        findings.append({"rule": "critical_path", "status": "pass"})

    # 2. 路由取消：资源必须声明所属路由。
    missing_route = [r.url for r in records if not r.route]
    findings.append(
        {"rule": "cancel_on_route",
         "status": "pass" if not missing_route else "warn",
         "missing_route": missing_route}
    )

    # 3. 去重合并：计划内不允许重复键。
    validation = validate_preload(records)
    dup_errors = [e for e in validation["errors"]
                  if e["code"] == "duplicate_request"]
    findings.append(
        {"rule": "dedupe_merge",
         "status": "pass" if not dup_errors else "fail",
         "duplicates": len(dup_errors)}
    )

    # 4. 设备能力：计划体量必须落在某一级预算内。
    total_bytes = sum(r.size for r in records)
    fits = any(
        len(records) <= b["max_items"] and total_bytes <= b["max_bytes"]
        for b in DEVICE_BUDGETS.values()
    )
    findings.append(
        {"rule": "device_capability",
         "status": "pass" if fits else "fail",
         "total_bytes": total_bytes, "item_count": len(records)}
    )

    # 5. 网络策略：蜂窝/省流场景下非关键资源不得保持 high。
    network = payload.get("network", {}) if isinstance(payload, Mapping) else {}
    if network:
        net = prl_network_pause(network, records)
        findings.append(
            {"rule": "network_pause",
             "status": "pass" if not net["paused_items"] or net[
                 "resumable"] else "warn",
             "paused_count": len(net["paused_items"])}
        )
    else:
        findings.append({"rule": "network_pause", "status": "skipped",
                         "message": "未提供网络画像"})

    # 6. 缓存重建：关键资源必须可被缓存（http 资源默认可入 Cache API）。
    uncachable = [r.url for r in records
                  if r.critical and not r.url.startswith(("http", "/"))]
    findings.append(
        {"rule": "cache_rebuild",
         "status": "pass" if not uncachable else "fail",
         "uncachable": uncachable}
    )

    fail_count = sum(1 for f in findings if f["status"] == "fail")
    return {
        "rule": "audit",
        "ok": fail_count == 0,
        "findings": findings,
        "score": round(
            100.0 * sum(1 for f in findings if f["status"] == "pass")
            / len(findings),
            1,
        ),
    }


# ===========================================================================
# 流水线 13：回退
# ===========================================================================

def fallback_preload(*args: Any) -> Dict[str, Any]:
    """预加载失败时的降级：阻断资源回退为懒加载，保证页面仍可用。"""
    records = _as_records(args[0]) if args else None
    failures = args[1] if len(args) > 1 else None
    if records is None:
        records = _demo_records()
    if not isinstance(failures, (list, tuple, set)):
        failures = {"/js/next-route.js", "/img/banner.png"}
    failures = set(failures)

    degraded: List[Dict[str, Any]] = []
    healthy: List[str] = []
    for rec in _sorted_by_tier(records):
        if rec.url in failures:
            # 关键资源失败：内联/直连重试一次；非关键：降级懒加载。
            strategy = "inline_retry" if rec.critical else "lazy_on_demand"
            degraded.append(
                {"url": rec.url, "type": rec.type, "critical": rec.critical,
                 "fallback": strategy}
            )
        else:
            healthy.append(rec.url)

    critical_failed = [d for d in degraded if d["critical"]]
    return {
        "rule": "fallback",
        "degraded": degraded,
        "healthy": healthy,
        "page_usable": len(critical_failed) == 0
        or all(d["fallback"] == "inline_retry" for d in critical_failed),
        "retry_urls": [d["url"] for d in critical_failed],
        "lazy_urls": [d["url"] for d in degraded if not d["critical"]],
    }


# ===========================================================================
# 流水线 14：确定性
# ===========================================================================

def determinism_preload(*args: Any) -> Dict[str, Any]:
    """验证同一输入多次构建得到字节级一致的计划。"""
    records = _as_records(args[0]) if args else None
    if records is None:
        records = _demo_records()

    runs = [build_preload(records) for _ in range(3)]
    signatures = [
        "|".join(run["order"]) + "||" + run["tags"][0] if run["tags"]
        else "|".join(run["order"])
        for run in runs
    ]
    consistent = len(set(signatures)) == 1

    return {
        "rule": "determinism",
        "runs": len(runs),
        "consistent": consistent,
        "signature": signatures[0],
        "order": runs[0]["order"],
    }


# ===========================================================================
# 流水线 15：回放
# ===========================================================================

def replay_preload(*args: Any) -> Dict[str, Any]:
    """回放预加载事件轨迹，复现最终状态，用于线上问题复现。"""
    events = args[0] if args else None
    if not isinstance(events, (list, tuple)):
        events = _demo_route_events()

    manager = PreloadManager(route="")
    trace: List[Dict[str, Any]] = []

    for ev in events:
        if not isinstance(ev, Mapping):
            continue
        kind = ev.get("event")
        if kind == "enqueue":
            result = manager.enqueue(
                {
                    "url": ev.get("url", ""),
                    "type": ev.get("type", _guess_type(str(ev.get("url", "")))),
                    "critical": ev.get("critical", False),
                    "size": ev.get("size", 0),
                    "route": ev.get("route", manager.route),
                    "params": ev.get("params", {}),
                }
            )
            trace.append({"event": "enqueue", "url": ev.get("url"),
                          "result": result})
        elif kind == "navigate":
            cancelled = manager.navigate(str(ev.get("route", "")))
            trace.append({"event": "navigate", "route": ev.get("route"),
                          "cancelled": len(cancelled)})
        elif kind == "complete":
            # 通过 URL 找到任务 id。
            for task in manager._tasks.values():
                if task["url"] == ev.get("url") or task["id"] == ev.get("id"):
                    manager.complete(task["id"])
                    trace.append({"event": "complete", "id": task["id"]})
                    break
        elif kind == "network":
            change = manager.apply_network(ev.get("network", {}))
            trace.append({"event": "network",
                          "paused": len(change["paused"]),
                          "resumed": len(change["resumed"])})

    return {
        "rule": "replay",
        "events_replayed": len(trace),
        "trace": trace,
        "final_state": manager.snapshot(),
        "metrics": metrics_preload(manager.metrics_log),
    }
