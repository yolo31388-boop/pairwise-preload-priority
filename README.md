# pairwise-preload-priority

## 领域

应用开发

## 主题

资源预加载优先级

## 说明

优先级按关键路径、预加载按路由取消、请求按去重合并。

## 目录

- `fullstack/__init__.py`
- `fullstack/preload.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_preload.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
