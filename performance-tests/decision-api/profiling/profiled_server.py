"""Start the Decision API with stage timers attached. Profiling stack only.

The server, its settings and the application code are the ones the image
ships. This entry point attaches the timers in stage_timers.py from outside
and then starts the server the way app/server.py does.

Environment: PERF_PROFILE_DIR, the directory the profiles are written to
(requests.jsonl, one line per Decision API request; memory.jsonl, the
process's resident memory over time).
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable

import stage_timers

# (target, kind, stage name). The service call of each endpoint the batch
# uses, and the steps of the assignment build that are functions of their
# own and touch no database. Per-row helpers are deliberately not wrapped:
# a timer around a call made once per user would cost more than the call.
STAGES = (
    ("app.decision.service:PromotionRunService.create_run", "service", "create_run"),
    (
        "app.decision.assignment_service:SegmentAssignmentService.build_assignments",
        "service",
        "build_assignments",
    ),
    ("app.decision.assignment_service:allocate_experiment_units", "python", "allocate_experiment_units"),
    ("app.decision.assignment_service:_build_uplift_ready_response", "python", "build response"),
)


def install(
    *,
    output_dir: Path,
    app_module: Any,
    setter: Callable[..., None] = setattr,
    memory: stage_timers.MemorySampler | None = None,
) -> stage_timers.MemorySampler:
    """Attach the timers and wrap app_module.app. Returns the memory sampler."""

    from app.decision import router

    stage_timers.patch_connection(router._DeferredConnection, setter=setter)

    create_client = router.create_clickhouse_client

    def create_timed_client(settings: Any) -> stage_timers.TimedClickHouseClient:
        return stage_timers.TimedClickHouseClient(create_client(settings))

    setter(router, "create_clickhouse_client", create_timed_client)

    for target, kind, name in STAGES:
        owner, attribute = stage_timers.resolve(target)
        stage_timers.wrap(owner, attribute, kind=kind, name=name, setter=setter)

    sampler = memory or stage_timers.MemorySampler(timeline=output_dir / "memory.jsonl")
    setter(
        app_module,
        "app",
        stage_timers.ProfileRequests(
            app_module.app, output=output_dir / "requests.jsonl", memory=sampler
        ),
    )
    return sampler


def main() -> None:
    import app.main
    from app.server import main as serve

    output_dir = Path(os.environ["PERF_PROFILE_DIR"])
    output_dir.mkdir(parents=True, exist_ok=True)
    install(output_dir=output_dir, app_module=app.main).start()
    # uvicorn imports "app.main:app" by name and finds the wrapped application.
    serve()


if __name__ == "__main__":
    main()
