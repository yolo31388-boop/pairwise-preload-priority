import pytest
import fullstack.preload as mod

CASES = [
    ("prl_critical_path", (1,)),
    ("prl_cancel_on_route", (1,)),
    ("prl_dedupe_merge", (1,)),
    ("prl_device_capability", (1,)),
    ("prl_network_pause", (1,)),
    ("prl_cache_rebuild", (1,)),
    ("load_preload", (1,)),
    ("build_preload", (1,)),
    ("render_preload", (1,)),
    ("validate_preload", (1,)),
    ("metrics_preload", (1,)),
    ("audit_preload", (1,)),
    ("fallback_preload", (1,)),
    ("determinism_preload", (1,)),
    ("replay_preload", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
