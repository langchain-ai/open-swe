"""Each person's read position in a thread, independent of its shared metadata."""

from uuid import UUID

from sqlalchemy import cast, select, text, update
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from openswe.database import postgres
from openswe.users.records import UnknownUser, UserRecord, UserRecords, user_id_for_login
from openswe.utils.json_types import JsonObject


class ThreadReadStates(UserRecords):
    def __init__(self) -> None:
        super().__init__("thread_read_state")

    async def saved(self, login: str, thread_id: str) -> JsonObject | None:
        return await self.get(login, key=thread_id)

    async def for_threads(
        self, login: str, thread_ids: list[str], *, session: AsyncSession | None = None
    ) -> dict[str, JsonObject]:
        return await self.for_keys(login, thread_ids, session=session)

    @staticmethod
    def response_id(saved: JsonObject) -> str | None:
        response_id = saved.get("latest_response_id")
        return response_id if isinstance(response_id, str) else None

    @classmethod
    def viewed(cls, saved: JsonObject) -> bool:
        return saved.get("viewed") is not False and (
            cls.response_id(saved) is None
            or saved.get("last_viewed_response_id") == cls.response_id(saved)
        )

    async def asked(self, thread_id: str, user_id: UUID, run_id: str) -> None:
        """Note that ``user_id`` asked for ``run_id`` from the dashboard, so its reply is theirs
        to read (:meth:`record_reply`)."""
        value: JsonObject = {"asked_run_id": run_id}
        statement = insert(UserRecord).values(
            user_id=user_id, kind=self.kind, key=thread_id, value=value
        )
        async with postgres.transaction() as conn:
            await self._lock(conn, thread_id)
            await conn.execute(
                statement.on_conflict_do_update(
                    index_elements=[UserRecord.user_id, UserRecord.kind, UserRecord.key],
                    set_={
                        "value": UserRecord.value.op("||")(statement.excluded.value),
                        "updated_at": text("clock_timestamp()"),
                    },
                )
            )

    async def record_reply(self, thread_id: str, run_id: str, reply_id: str) -> bool:
        """Mark ``reply_id``, the newest reply of ``run_id``, unread for whoever asked for the
        run from the dashboard, and whether anyone did; a run no person asked for there marks
        nothing."""
        value: JsonObject = {"latest_response_id": f"message:{reply_id}"}
        async with postgres.transaction() as conn:
            await self._lock(conn, thread_id)
            result = await conn.execute(
                update(UserRecord)
                .where(
                    UserRecord.kind == self.kind,
                    UserRecord.key == thread_id,
                    UserRecord.value["asked_run_id"].astext == run_id,
                )
                .values(
                    value=UserRecord.value.op("||")(cast(value, JSONB)),
                    updated_at=text("clock_timestamp()"),
                )
            )
        return result.rowcount > 0

    @staticmethod
    async def _lock(conn: AsyncConnection, thread_id: str) -> None:
        """Serialize writes of one thread's read positions, which :meth:`set` reads and
        writes back whole."""
        await conn.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:thread_id))"), {"thread_id": thread_id}
        )

    async def set(
        self,
        login: str,
        thread_id: str,
        *,
        viewed: bool,
        run_id: str | None,
        viewed_at_ms: int,
        response_id: str | None = None,
        acknowledge_current: bool = True,
    ) -> None:
        async with postgres.transaction() as conn:
            await self._lock(conn, thread_id)
            user_id = await conn.scalar(select(user_id_for_login(login)))
            if user_id is None:
                raise UnknownUser(login)
            saved = (
                await conn.scalar(select(UserRecord.value).where(self._where(login, thread_id)))
                or {}
            )
            current = self.response_id(saved)
            if viewed and not acknowledge_current and response_id != current:
                return
            value: JsonObject = {
                **saved,
                "viewed": viewed,
                "last_viewed_response_id": current if viewed else None,
                "last_viewed_run_id": run_id if viewed else None,
                "last_viewed_at_ms": viewed_at_ms if viewed else None,
            }
            statement = insert(UserRecord).values(
                user_id=user_id, kind=self.kind, key=thread_id, value=value
            )
            await conn.execute(
                statement.on_conflict_do_update(
                    index_elements=[UserRecord.user_id, UserRecord.kind, UserRecord.key],
                    set_={"value": value, "updated_at": text("clock_timestamp()")},
                )
            )


THREAD_READ_STATES = ThreadReadStates()
