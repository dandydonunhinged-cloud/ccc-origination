"""Background loop: deliver events, run self-checks, run the weekly review."""
from __future__ import annotations

import logging
import time

from tmap import bootstrap
from tmap.kernel import bus, sentinel, storage
from tmap.kernel.db import make_engine, make_session_factory
from tmap.kernel import readiness
from tmap.kernel.envfile import load_env

log = logging.getLogger("tmap.worker")
DISPATCH_EVERY, CHECK_EVERY, OPTIMIZE_POLL = 5, 300, 3600


def main() -> None:
    load_env()
    readiness.startup_check()
    logging.basicConfig(level=logging.INFO)
    storage.make_store()  # stop at start-up if storage is misconfigured
    engine = make_engine()
    bootstrap.init_db(engine)
    factory, registry = make_session_factory(engine), bootstrap.build_registry()
    last_check = last_opt = 0.0
    while True:
        with factory() as s:
            stats = bus.run_cycle(s, registry)
            if any(stats.values()):
                log.info("cycle %s", stats)
            if time.monotonic() - last_check >= CHECK_EVERY:
                log.info("checks %s", sentinel.run_checks(s, registry))
                last_check = time.monotonic()
            if time.monotonic() - last_opt >= OPTIMIZE_POLL:
                for run in sentinel.run_optimization(s, registry):
                    log.info("weekly review %s: %d findings", run.pod, len(run.findings))
                last_opt = time.monotonic()
        time.sleep(DISPATCH_EVERY)


if __name__ == "__main__":
    main()
