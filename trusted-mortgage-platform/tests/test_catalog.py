import sys
from pathlib import Path

from tmap import bootstrap, catalog

ROOT = Path(__file__).resolve().parent.parent


def test_every_consumed_event_has_an_emitter():
    assert catalog.wiring_problems() == []


def test_every_pod_has_a_plan_with_checks_and_done_criteria():
    for p in catalog.PODS:
        assert p.checks and p.weekly and p.done_when and p.scope, p.key
        assert p.section in ("shared", "investor-commercial", "consumer"), p.key
    assert len({p.key for p in catalog.PODS}) == len(catalog.PODS)


def test_built_pods_keep_to_their_declared_contract():
    for pod in bootstrap.build_registry().pods():
        spec = catalog.BY_KEY[pod.name]
        assert spec.status in ("built", "partial"), pod.name
        assert set(pod.emits) <= set(spec.emits), pod.name
        assert set(pod.consumes()) <= set(spec.consumes), pod.name


def test_pod_plans_on_disk_match_the_catalog():
    sys.path.insert(0, str(ROOT / "scripts"))
    import render_pod_plans

    for name, text in render_pod_plans.render().items():
        assert (ROOT / "docs" / "pods" / name).read_text() == text, f"{name} is stale; re-run the script"
