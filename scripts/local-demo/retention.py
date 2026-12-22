"""Transactional retention test on disposable data only."""
import asyncio
import os
from urllib.parse import urlsplit

if urlsplit(os.environ["DATABASE_URL"]).hostname != "markov-perf-db":
    raise RuntimeError("Run only inside the isolated benchmark")
from sqlalchemy import text
from app.main import app
from app.db import async_session_maker
from app.services.local_demo import expire


async def check():
    async with async_session_maker() as db:
        rows = (await db.execute(text("SELECT id FROM runs WHERE status='completed' "
                                      "AND demo_sequence=31 LIMIT 3"))).scalars().all()
        old, regular, fresh = rows
        await db.execute(text("UPDATE runs SET finished_at=now()-interval '8 days' "
                              "WHERE id IN (:a,:b)"), {"a": old, "b": regular})
        await db.execute(text("UPDATE runs SET demo_sequence=null WHERE id=:b"), {"b": regular})
        assert await expire(db) == 1
        for table in ["runs", "screens", "edges", "demo_previews"]:
            key = "id" if table == "runs" else "run_id"
            count = text(f"SELECT count(*) FROM {table} WHERE {key}=:id")
            assert not await db.scalar(count, {"id": old})
            assert await db.scalar(count, {"id": regular})
            assert await db.scalar(count, {"id": fresh})
        await db.rollback()
        print("PASS expired demo cascaded, regular and fresh data intact, rolled back")


asyncio.run(check())
