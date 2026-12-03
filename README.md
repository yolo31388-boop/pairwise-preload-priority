# pairwise-preload-priority

## 领域

应用开发

## 主题

资源预加载优先级

## 说明

围绕首屏预加载的六个真实问题实现，全部为纯标准库：

| 问题 | 入口函数 | 机制 |
| --- | --- | --- |
| 关键接口被排在图片之后 | `prl_critical_path` | 关键路径分层（接口→样式→字体→脚本→图片→懒预取），派生 `fetchpriority`，强不变式：关键资源不晚于图片 |
| 跳转后预加载继续占用带宽 | `prl_cancel_on_route` | 路由作用域管理，切换路由时取消上一路由未完成任务（对应 `AbortController.abort()`），已完成缓存保留 |
| 两个组件重复预加载同一资源 | `prl_dedupe_merge` | 按 `URL + 类型 + 规范化参数` 去重，合并 in-flight 订阅者，优先级冲突取高优先级并告警 |
| 低端机全量预加载导致回收白屏 | `prl_device_capability` | 按内存/核数/saveData 分级，条目数与字节双预算裁剪，关键资源优先保留 |
| 切流量后预加载继续消耗流量 | `prl_network_pause` | 省流/2G 弱网/蜂窝计量网络暂停非关键资源，关键接口豁免，回 Wi-Fi 自动恢复 |
| 返回页面白屏 | `prl_cache_rebuild` | bfcache 整页恢复或 Cache API 命中免回源，未命中才网络回退，按关键路径顺序重建 |

另有 9 个流水线入口：`load_preload`、`build_preload`、`render_preload`、
`validate_preload`、`metrics_preload`、`audit_preload`、`fallback_preload`、
`determinism_preload`、`replay_preload`。

`PreloadManager` 把六个策略组合进完整预加载生命周期（入队去重 → 设备预算
→ 网络暂停 → 路由取消 → 完成入缓存 → 返回重建）。

## 目录

- `fullstack/__init__.py`
- `fullstack/preload.py`：15 个入口函数 + `PreloadManager`
- `tests/test_preload.py`：15 个契约用例
- `tests/test_preload_behavior.py`：六个修复点与流水线的行为用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```
