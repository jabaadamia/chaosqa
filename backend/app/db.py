from __future__ import annotations

import json
import logging
import os
from typing import Any

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from backend.app.config import Settings

logger = logging.getLogger("chaosqa.db")

APP_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS runs (
        id TEXT PRIMARY KEY,
        thread_id TEXT NOT NULL,
        mode TEXT NOT NULL,
        target_url TEXT NOT NULL,
        repo_path TEXT,
        goal TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'running',
        step_count INTEGER NOT NULL DEFAULT 0,
        total_input_tokens INTEGER NOT NULL DEFAULT 0,
        total_output_tokens INTEGER NOT NULL DEFAULT 0,
        total_cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0.0,
        error TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS findings (
        id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
        title TEXT NOT NULL,
        severity TEXT NOT NULL,
        category TEXT NOT NULL,
        summary TEXT NOT NULL,
        evidence JSONB NOT NULL DEFAULT '{}'::jsonb,
        repro_script TEXT,
        repro_output TEXT,
        status TEXT NOT NULL DEFAULT 'investigating',
        patch_diff TEXT,
        verify_output TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_findings_run_id ON findings(run_id)",
    "CREATE INDEX IF NOT EXISTS idx_runs_created_at ON runs(created_at DESC)",
)


class DatabaseManager:
    """Manages Psycopg 3 AsyncConnectionPool, app tables, and LangGraph Postgres checkpointer."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.pool: AsyncConnectionPool | None = None
        self.checkpointer: AsyncPostgresSaver | None = None

    async def init(self) -> None:
        if self.settings.langgraph_strict_msgpack:
            os.environ["LANGGRAPH_STRICT_MSGPACK"] = "true"

        self.pool = AsyncConnectionPool(
            conninfo=self.settings.database_url,
            min_size=1,
            max_size=10,
            max_idle=300.0,
            reconnect_timeout=30.0,
            check=AsyncConnectionPool.check_connection,
            open=False,
            kwargs={
                "autocommit": True,
                "prepare_threshold": 0,
                "row_factory": dict_row,
            },
        )
        await self.pool.open(wait=True)

        async with self.pool.connection() as conn:
            for statement in APP_SCHEMA_STATEMENTS:
                await conn.execute(statement)

        self.checkpointer = AsyncPostgresSaver(self.pool)
        await self.checkpointer.setup()

    async def close(self) -> None:
        if self.pool is not None:
            await self.pool.close()
            self.pool = None
            self.checkpointer = None

    async def ping(self) -> bool:
        if self.pool is None:
            return False
        async with self.pool.connection() as conn:
            cur = await conn.execute("SELECT 1 AS ok")
            row = await cur.fetchone()
            return bool(row and row["ok"] == 1)

    async def get_daily_spend_usd(self) -> float:
        """Sum total USD spend for all runs started since UTC midnight."""
        assert self.pool is not None
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """
                SELECT COALESCE(SUM(total_cost_usd), 0.0)::DOUBLE PRECISION AS total
                FROM runs
                WHERE created_at >= DATE_TRUNC('day', NOW() AT TIME ZONE 'UTC')
                """
            )
            row = await cur.fetchone()
            return float(row["total"]) if row and row.get("total") is not None else 0.0

    async def create_run(
        self,
        *,
        run_id: str,
        thread_id: str,
        mode: str,
        target_url: str,
        repo_path: str | None = None,
        goal: str = "",
        status: str = "running",
    ) -> dict[str, Any]:
        assert self.pool is not None
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """
                INSERT INTO runs (id, thread_id, mode, target_url, repo_path, goal, status)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                RETURNING *
                """,
                (run_id, thread_id, mode, target_url, repo_path, goal, status),
            )
            row = await cur.fetchone()
            assert row is not None
            return dict(row)

    async def update_run(
        self,
        run_id: str,
        *,
        status: str | None = None,
        step_count: int | None = None,
        total_input_tokens: int | None = None,
        total_output_tokens: int | None = None,
        total_cost_usd: float | None = None,
        error: str | None = None,
    ) -> dict[str, Any] | None:
        assert self.pool is not None
        updates: list[str] = ["updated_at = NOW()"]
        params: list[Any] = []

        if status is not None:
            updates.append("status = %s")
            params.append(status)
        if step_count is not None:
            updates.append("step_count = %s")
            params.append(step_count)
        if total_input_tokens is not None:
            updates.append("total_input_tokens = %s")
            params.append(total_input_tokens)
        if total_output_tokens is not None:
            updates.append("total_output_tokens = %s")
            params.append(total_output_tokens)
        if total_cost_usd is not None:
            updates.append("total_cost_usd = %s")
            params.append(total_cost_usd)
        if error is not None:
            updates.append("error = %s")
            params.append(error)

        params.append(run_id)
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                f"UPDATE runs SET {', '.join(updates)} WHERE id = %s RETURNING *",
                params,
            )
            row = await cur.fetchone()
            return dict(row) if row else None

    async def get_run(self, run_id: str) -> dict[str, Any] | None:
        assert self.pool is not None
        async with self.pool.connection() as conn:
            cur = await conn.execute("SELECT * FROM runs WHERE id = %s", (run_id,))
            row = await cur.fetchone()
            return dict(row) if row else None

    async def list_runs(self, limit: int = 50) -> list[dict[str, Any]]:
        assert self.pool is not None
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """
                SELECT
                    r.*,
                    COUNT(f.id) AS finding_count,
                    COUNT(f.id) FILTER (
                        WHERE f.status IN ('repro_verified', 'patching', 'fix_verified', 'approved', 'rejected')
                    ) AS verified_count,
                    COUNT(f.id) FILTER (WHERE f.status = 'approved') AS approved_count,
                    GREATEST(0.0, EXTRACT(EPOCH FROM (r.updated_at - r.created_at)))::DOUBLE PRECISION AS duration_seconds
                FROM runs r
                LEFT JOIN findings f ON f.run_id = r.id
                GROUP BY r.id
                ORDER BY r.created_at DESC
                LIMIT %s
                """,
                (limit,),
            )
            rows = await cur.fetchall()
            return [dict(r) for r in rows]

    async def get_analytics(self, days: int = 14) -> dict[str, Any]:
        """Aggregate run, finding, token, and USD spend metrics from Postgres."""
        assert self.pool is not None
        clamped_days = max(1, min(days, 90))
        async with self.pool.connection() as conn:
            run_cur = await conn.execute(
                """
                SELECT
                    COUNT(*)::INTEGER AS total_runs,
                    COUNT(*) FILTER (WHERE status = 'completed')::INTEGER AS completed_runs,
                    COUNT(*) FILTER (WHERE status = 'failed')::INTEGER AS failed_runs,
                    COUNT(*) FILTER (WHERE status = 'cancelled')::INTEGER AS cancelled_runs,
                    COUNT(*) FILTER (WHERE status IN ('running', 'awaiting_approval'))::INTEGER AS active_runs,
                    COUNT(*) FILTER (WHERE mode = 'whitebox')::INTEGER AS whitebox_runs,
                    COUNT(*) FILTER (WHERE mode = 'blackbox')::INTEGER AS blackbox_runs,
                    COALESCE(SUM(total_input_tokens), 0)::BIGINT AS total_input_tokens,
                    COALESCE(SUM(total_output_tokens), 0)::BIGINT AS total_output_tokens,
                    COALESCE(SUM(total_cost_usd), 0.0)::DOUBLE PRECISION AS total_cost_usd,
                    COALESCE(AVG(total_cost_usd), 0.0)::DOUBLE PRECISION AS avg_cost_usd,
                    COALESCE(AVG(step_count), 0.0)::DOUBLE PRECISION AS avg_steps,
                    COALESCE(
                        AVG(GREATEST(0.0, EXTRACT(EPOCH FROM (updated_at - created_at))))
                        FILTER (WHERE status IN ('completed', 'failed', 'cancelled')),
                        0.0
                    )::DOUBLE PRECISION AS avg_duration_seconds
                FROM runs
                """
            )
            run_summary = dict(await run_cur.fetchone() or {})

            finding_cur = await conn.execute(
                """
                SELECT
                    COUNT(*)::INTEGER AS total_findings,
                    COUNT(*) FILTER (
                        WHERE status IN ('repro_verified', 'patching', 'fix_verified', 'approved', 'rejected')
                    )::INTEGER AS verified_findings,
                    COUNT(*) FILTER (WHERE status IN ('fix_verified', 'approved'))::INTEGER AS fixed_findings,
                    COUNT(*) FILTER (WHERE status = 'approved')::INTEGER AS approved_findings,
                    COUNT(*) FILTER (WHERE status = 'discarded')::INTEGER AS discarded_findings
                FROM findings
                """
            )
            finding_summary = dict(await finding_cur.fetchone() or {})

            daily_cur = await conn.execute(
                """
                WITH run_days AS (
                    SELECT
                        TO_CHAR(created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD') AS day,
                        COUNT(*)::INTEGER AS total_runs,
                        COUNT(*) FILTER (WHERE mode = 'whitebox')::INTEGER AS whitebox_runs,
                        COUNT(*) FILTER (WHERE mode = 'blackbox')::INTEGER AS blackbox_runs,
                        COALESCE(SUM(total_cost_usd), 0.0)::DOUBLE PRECISION AS total_cost_usd,
                        COALESCE(SUM(total_input_tokens + total_output_tokens), 0)::BIGINT AS total_tokens
                    FROM runs
                    WHERE created_at >= NOW() - (%s || ' days')::INTERVAL
                    GROUP BY 1
                ),
                finding_days AS (
                    SELECT
                        TO_CHAR(r.created_at AT TIME ZONE 'UTC', 'YYYY-MM-DD') AS day,
                        COUNT(f.id) FILTER (
                            WHERE f.status IN ('repro_verified', 'patching', 'fix_verified', 'approved', 'rejected')
                        )::INTEGER AS verified_bugs
                    FROM runs r
                    LEFT JOIN findings f ON f.run_id = r.id
                    WHERE r.created_at >= NOW() - (%s || ' days')::INTERVAL
                    GROUP BY 1
                )
                SELECT
                    rd.day AS date,
                    rd.total_runs,
                    rd.whitebox_runs,
                    rd.blackbox_runs,
                    COALESCE(fd.verified_bugs, 0)::INTEGER AS verified_bugs,
                    rd.total_cost_usd,
                    rd.total_tokens
                FROM run_days rd
                LEFT JOIN finding_days fd ON fd.day = rd.day
                ORDER BY rd.day ASC
                """,
                (str(clamped_days), str(clamped_days)),
            )
            daily = [dict(r) for r in await daily_cur.fetchall()]

            recent_cur = await conn.execute(
                """
                SELECT * FROM (
                    SELECT
                        r.id,
                        r.mode,
                        r.status,
                        r.target_url,
                        r.step_count,
                        r.total_input_tokens AS input_tokens,
                        r.total_output_tokens AS output_tokens,
                        r.total_cost_usd AS cost_usd,
                        GREATEST(0.0, EXTRACT(EPOCH FROM (r.updated_at - r.created_at)))::DOUBLE PRECISION AS duration_seconds,
                        COUNT(f.id) FILTER (
                            WHERE f.status IN ('repro_verified', 'patching', 'fix_verified', 'approved', 'rejected')
                        )::INTEGER AS verified_count,
                        r.created_at
                    FROM runs r
                    LEFT JOIN findings f ON f.run_id = r.id
                    GROUP BY r.id
                    ORDER BY r.created_at DESC
                    LIMIT 20
                ) sub
                ORDER BY sub.created_at ASC
                """
            )
            recent_runs = [dict(r) for r in await recent_cur.fetchall()]

            cat_cur = await conn.execute(
                """
                SELECT category AS label, COUNT(*)::INTEGER AS count
                FROM findings
                WHERE status IN ('repro_verified', 'patching', 'fix_verified', 'approved', 'rejected')
                GROUP BY category
                ORDER BY count DESC, category ASC
                """
            )
            by_category = [dict(r) for r in await cat_cur.fetchall()]

            sev_cur = await conn.execute(
                """
                SELECT severity AS label, COUNT(*)::INTEGER AS count
                FROM findings
                WHERE status IN ('repro_verified', 'patching', 'fix_verified', 'approved', 'rejected')
                GROUP BY severity
                ORDER BY count DESC, severity ASC
                """
            )
            by_severity = [dict(r) for r in await sev_cur.fetchall()]

            status_cur = await conn.execute(
                """
                SELECT status AS label, COUNT(*)::INTEGER AS count
                FROM runs
                GROUP BY status
                ORDER BY count DESC, status ASC
                """
            )
            by_status = [dict(r) for r in await status_cur.fetchall()]

        return {
            "summary": {**run_summary, **finding_summary},
            "daily": daily,
            "recent_runs": recent_runs,
            "breakdowns": {
                "by_category": by_category,
                "by_severity": by_severity,
                "by_status": by_status,
            },
        }

    async def upsert_finding(self, run_id: str, finding: dict[str, Any]) -> dict[str, Any]:
        assert self.pool is not None
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """
                INSERT INTO findings (
                    id, run_id, title, severity, category, summary,
                    evidence, repro_script, repro_output, status, patch_diff, verify_output
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s)
                ON CONFLICT (id) DO UPDATE SET
                    title = EXCLUDED.title,
                    severity = EXCLUDED.severity,
                    category = EXCLUDED.category,
                    summary = EXCLUDED.summary,
                    evidence = EXCLUDED.evidence,
                    repro_script = EXCLUDED.repro_script,
                    repro_output = EXCLUDED.repro_output,
                    status = EXCLUDED.status,
                    patch_diff = EXCLUDED.patch_diff,
                    verify_output = EXCLUDED.verify_output,
                    updated_at = NOW()
                RETURNING *
                """,
                (
                    finding["id"],
                    run_id,
                    finding["title"],
                    finding["severity"],
                    finding["category"],
                    finding["summary"],
                    json.dumps(finding.get("evidence") or {}),
                    finding.get("repro_script"),
                    finding.get("repro_output"),
                    finding.get("status", "investigating"),
                    finding.get("patch_diff"),
                    finding.get("verify_output"),
                ),
            )
            row = await cur.fetchone()
            assert row is not None
            return dict(row)

    async def list_findings(self, run_id: str) -> list[dict[str, Any]]:
        assert self.pool is not None
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT * FROM findings WHERE run_id = %s ORDER BY created_at ASC",
                (run_id,),
            )
            rows = await cur.fetchall()
            return [dict(r) for r in rows]

    async def get_run_trace(self, thread_id: str) -> list[dict[str, Any]]:
        """Hydrate persisted Explorer action_history from the LangGraph Postgres checkpointer."""
        if self.checkpointer is None or not thread_id:
            return []
        try:
            tup = await self.checkpointer.aget_tuple(
                {"configurable": {"thread_id": thread_id}}
            )
        except Exception as exc:
            logger.warning("Failed to hydrate checkpoint trace for %s: %s", thread_id, exc)
            return []
        if tup is None:
            return []
        channel_values = tup.checkpoint.get("channel_values") or {}
        history = channel_values.get("action_history") or []
        return [dict(item) for item in history if isinstance(item, dict)]
