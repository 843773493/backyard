"""本地 Workspace 代次的团队装配入口。"""

from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from functools import partial
from threading import RLock

from app.abstractions.session_subagent import OwnerThreadCreationFactoryProtocol
from app.abstractions.team import TeamCoordinationProtocol
from app.agents.policy.custom_tool_spec import ParsedCustomToolSpec
from app.services.business.job.service import JobService
from app.services.business.session_service import SessionService
from app.services.business.thread_deletion import ThreadDeletionService
from app.services.infrastructure.rollout_context.checkpoint.saver import (
    RolloutCheckpointSaver,
)
from app.services.orchestration.communication.service import SessionCommunicationService
from app.services.orchestration.resource_activation.coordinator import (
    ResourceActivationContribution,
)
from app.services.orchestration.runtime_source_dispatcher import RuntimeSourceDispatcher
from app.services.orchestration.session_stop import SessionStopService

from . import rules
from .fanout_service import TeamFanoutService
from .service import TeamCoordinationService
from .settlement import settle_disabled
from .store import TeamStore
from .tools import TEAM_TOOL_SPECS

__all__ = ["mount", "settle_disabled"]


@dataclass
class WorkspaceTeam:
    service: TeamCoordinationProtocol
    fanout: TeamFanoutService
    release: ExitStack

    def resource_contribution(self, session_id: str, thread_id: str) -> ResourceActivationContribution:
        return ResourceActivationContribution(
            capture=partial(self.fanout.capture_sources, session_id, thread_id),
            authorize=partial(self.fanout.authorized_sources, session_id, thread_id),
        )

    async def close_admission(self) -> None:
        await self.fanout.close_admission()

    def revoke_admission(self) -> None:
        self.fanout.revoke_admission()

    async def stop(self) -> None:
        try:
            await self.fanout.stop()
        finally:
            self.release.close()


def mount(
    *,
    sessions: SessionService,
    dispatcher: RuntimeSourceDispatcher,
    publication_lock: RLock,
    thread_factory: OwnerThreadCreationFactoryProtocol,
    saver: RolloutCheckpointSaver,
    jobs: JobService,
    controls: SessionStopService,
    thread_deletion: ThreadDeletionService,
    communication: SessionCommunicationService,
    publish_tools: Callable[[tuple[ParsedCustomToolSpec, ...], Callable[[], bool]], Callable[[], None]],
    publish_service: Callable[[TeamCoordinationProtocol], Callable[[], None]],
) -> WorkspaceTeam:
    fanout = TeamFanoutService(sessions=sessions, dispatcher=dispatcher, publication_lock=publication_lock)

    def assert_new_work(session_id: str, thread_id: str) -> None:
        fanout.require_open_admission()
        sessions.assert_new_work(session_id, thread_id)

    service = TeamCoordinationService(
        store=TeamStore(
            open_control=sessions.path_resolver.control_access.open,
            write_admission=sessions.session_write_admission,
            read_session_archive=sessions.latest_session_archive_sequence,
            assert_new_work=assert_new_work,
        ),
        session_service=sessions, fanout=fanout, thread_creation_factory=thread_factory,
        saver=saver, jobs=jobs, controls=controls,
    )
    fanout.bind_wakeup_finalizer(service.finalize_wakeup)

    async def settle_threads(session_id: str) -> None:
        await service.settle_thread_departures(session_id, read_committed=thread_deletion.committed_operations)
        await service.settle_thread_archives(session_id)

    def observe_archive(action: str, session_id: str) -> None:
        if action in {"archive_thread", "archive_session"}:
            fanout.observe_thread_lifecycle(session_id)

    fanout.bind_thread_lifecycle_settlement(settle_threads)
    with ExitStack() as release:
        release.callback(fanout.release_publication)
        release.callback(thread_deletion.register_commit_listener(fanout.observe_thread_lifecycle))
        release.callback(sessions.register_change_listener(observe_archive))
        release.callback(communication.bind_team_policy(rules, fanout.require_ready))
        release.callback(publish_tools(TEAM_TOOL_SPECS, lambda: fanout.status()[0] == "ready"))
        release.callback(publish_service(service))
        return WorkspaceTeam(service, fanout, release.pop_all())
