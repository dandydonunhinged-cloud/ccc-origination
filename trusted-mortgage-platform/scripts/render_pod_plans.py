"""Writes docs/pods/ from tmap/catalog.py. Run after changing the catalog."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tmap import catalog  # noqa: E402

RULES = """## Rules every pod follows

- **Contract.** A pod declares the events it consumes and emits. It may emit nothing else, and a test fails if it consumes an event no pod emits. That is how each pod is proven to work with the pod before and after it.
- **Finds its own faults.** Each pod ships self-checks that run every five minutes against live data.
- **Corrects what is safe to correct.** A failed check runs the pod's correction, then the check runs again. Operational faults (stuck work, missing tasks, stale data) are corrected automatically.
- **Escalates the rest, once.** A fault that is not corrected becomes one task for a person. Money, compliance wording, underwriting rules and credit decisions are never changed automatically.
- **Weekly review.** Every seven days each pod reports its numbers, its own findings and any dependency behind the latest release. Findings are proposals: an upgrade is applied as a tested change, not live in production.
- **Tests.** A pod is not done until its own tests and its contract tests with its neighbours pass.
"""


def bullets(items) -> str:
    return "\n".join(f"- {i}" for i in items) if items else "- None"


def pod_page(p: catalog.PodSpec) -> str:
    up, down = catalog.neighbours(p.key)
    parts = [
        f"# {p.title}\n",
        f"| | |\n|---|---|\n| Key | `{p.key}` |\n| Status | {p.status} |\n| Working with neighbours by | {p.target} |\n"
        f"| Layer | {p.layer} |\n| Section | {p.section} |\n",
        f"## Purpose\n\n{p.purpose}\n",
        f"## Scope\n\n{bullets(p.scope)}\n",
        f"## Pod before\n\n{bullets(f'`{k}`' for k in up)}\n\nConsumes:\n\n{bullets(f'`{e}`' for e in p.consumes)}\n",
        f"## Pod after\n\n{bullets(f'`{k}`' for k in down)}\n\nEmits:\n\n{bullets(f'`{e}`' for e in p.emits)}\n",
        f"## Finds its own faults\n\n{bullets(p.checks)}\n",
        f"## Corrects automatically\n\n{bullets(p.corrections)}\n",
        f"## Weekly review\n\n{bullets(p.weekly)}\n",
        f"## Done when\n\n{bullets(p.done_when)}\n",
    ]
    if p.carried_from:
        parts.append(f"## Carried over from\n\n{bullets(p.carried_from)}\n\n"
                     "Carried-over figures are unverified until checked against a current source.\n")
    return "\n".join(parts)


def index_page() -> str:
    rows = "\n".join(
        f"| {p.target} | [{p.title}]({p.key}.md) | {p.section} | {p.status} |"
        for p in sorted(catalog.PODS, key=lambda p: p.target))
    return (
        "# Pods\n\nThe system is built as pods. Each has its own plan, linked below, generated from "
        "`tmap/catalog.py`.\n\n## Schedule\n\n"
        "- **December 2026:** everything lead farming needs, ready for a month of testing in January.\n"
        "- **January 2027:** lead farming test month; lender data, intake and pricing are built alongside.\n"
        "- **February to early May 2027:** underwriting, portal, submission, disclosures, closing, funding, "
        "compensation, partners, post-close.\n"
        "- **May 2027:** security review, real services connected, full rehearsal. Operational in June 2027.\n\n"
        "| Working by | Pod | Section | Status |\n|---|---|---|---|\n" + rows + "\n\n" + RULES)


def render() -> dict[str, str]:
    pages = {"README.md": index_page()}
    pages.update({f"{p.key}.md": pod_page(p) for p in catalog.PODS})
    return pages


if __name__ == "__main__":
    out = ROOT / "docs" / "pods"
    out.mkdir(parents=True, exist_ok=True)
    for name, text in render().items():
        (out / name).write_text(text)
    print(f"wrote {len(render())} files to {out}")
