import asyncio
import json
import logging

from sqlalchemy import select, update, func

from app.core.database import AsyncSessionLocal
from app.models import OutboxEvent


logger = logging.getLogger(__name__)

outbox_wake = asyncio.Event()

async def relay_loop(redis_client):
    while True:
        try:
            outbox_wake.clear()     # clear the async event so it is not set. without it, the event is always set so .wait() does not do anything and the relay continuously polls

            async with AsyncSessionLocal() as db:
                rows = (await db.execute(
                    select(OutboxEvent.id, OutboxEvent.board_id, OutboxEvent.payload)
                    .where(OutboxEvent.published_at.is_(None))
                    .order_by(OutboxEvent.id)
                    .limit(20)
                )).all()
                # where(published_at is None) lets Postgres use the partial index

            for row in rows:    # loop over all pending tasks (not published)

                payload_str = row.payload if isinstance(row.payload, str) else json.dumps(row.payload)      # serialize the payload as Redis streams never understands python dictionary

                await redis_client.xadd(
                    "task:events",
                    {
                        "outbox_id": str(row.id),       # for future, so that the outbox record in DB can be traced
                        "board_id": str(row.board_id),
                        "payload": payload_str,
                    },
                    maxlen=10000,
                    approximate=True,
                )

                async with AsyncSessionLocal() as db:
                    await db.execute(update(OutboxEvent).where(OutboxEvent.id == row.id).values(published_at=func.now()))
                    await db.commit()

            if not rows:
                await outbox_wake.wait()    # stop without blocking the thread, until 'outbox_wake.set()' is called (when a task write happens)

        except Exception:
            logger.exception("relay iteration failed")
            await asyncio.sleep(60)