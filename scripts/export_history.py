"""
Daily anonymized history exporter for TradeLab.

Reads ``DATABASE_URL`` from the environment and exports:
  - data/exports/paper_trades.csv
  - data/exports/mcx_debates.json
  - data/exports/daily_reports.json
  - data/exports/monitor_snapshots/<YYYY-MM-DD>.json
  - data/exports/README.md

Excludes all credentials, emails, usernames, password hashes, and user_ids.
"""

from __future__ import annotations

import asyncio
import csv
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from zoneinfo import ZoneInfo

import asyncpg

OUT = Path("data/exports")
MONITOR_DIR = OUT / "monitor_snapshots"
PII_COLS = {"user_id", "email", "username", "hashed_password", "password"}
IST = ZoneInfo("Asia/Kolkata")


def _serialize(value):
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


def _normalize_url(url: str) -> str:
    raw = url.strip()
    if raw.startswith("postgresql+asyncpg://"):
        raw = raw.replace("postgresql+asyncpg://", "postgresql://", 1)
    elif raw.startswith("postgres://"):
        raw = raw.replace("postgres://", "postgresql://", 1)
    return raw


async def export_all() -> None:
    db_url = os.environ.get("DATABASE_URL", "").strip()
    if not db_url:
        raise SystemExit("DATABASE_URL environment variable is required.")

    OUT.mkdir(parents=True, exist_ok=True)
    MONITOR_DIR.mkdir(parents=True, exist_ok=True)

    conn = await asyncpg.connect(_normalize_url(db_url), statement_cache_size=0, timeout=30)
    try:
        # 1. paper_trades -> CSV (no user PII)
        t_rows = await conn.fetch("SELECT * FROM paper_trades ORDER BY created_at ASC")
        if t_rows:
            t_cols = [k for k in t_rows[0].keys() if k not in PII_COLS]
            with (OUT / "paper_trades.csv").open("w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=t_cols)
                writer.writeheader()
                for row in t_rows:
                    writer.writerow({k: _serialize(row[k]) for k in t_cols})

        # 2. daily_reports -> JSON (no user PII)
        r_rows = await conn.fetch("SELECT * FROM daily_reports ORDER BY date ASC")
        reports = [{k: _serialize(r[k]) for k in r.keys() if k not in PII_COLS} for r in r_rows]
        (OUT / "daily_reports.json").write_text(
            json.dumps(reports, indent=2, ensure_ascii=False), encoding="utf-8"
        )

        # 3. mcx-paper:* debates -> compact JSON (strips bulky market_snapshot blobs)
        mcx_rows = await conn.fetch("SELECT key, value FROM app_kv WHERE key LIKE 'mcx-paper:%' ORDER BY key ASC")
        debates_compact = []
        for mr in mcx_rows:
            mcx_data = json.loads(mr["value"]) if mr["value"] else {}
            for d in mcx_data.get("debates") or []:
                debates_compact.append(
                    {
                        "id": d.get("id"),
                        "timestamp": d.get("timestamp"),
                        "future": d.get("future"),
                        "expiry": d.get("expiry"),
                        "spot_price": d.get("spot_price"),
                        "verdict": d.get("verdict"),
                        "recommended_strike": d.get("recommended_strike"),
                        "bull": d.get("bull"),
                        "bear": d.get("bear"),
                        "judge": d.get("judge"),
                        "quantitative_validation": d.get("quantitative_validation"),
                        "execution": d.get("execution"),
                        "auto_execution_enabled": d.get("auto_execution_enabled"),
                    }
                )
        (OUT / "mcx_debates.json").write_text(
            json.dumps(debates_compact, indent=2, ensure_ascii=False), encoding="utf-8"
        )

        # 4. market-monitor:YYYY-MM-DD -> per-day snapshot JSON files
        mon_rows = await conn.fetch(
            "SELECT key, value FROM app_kv WHERE key LIKE 'market-monitor:%' ORDER BY key ASC"
        )
        for row in mon_rows:
            day = str(row["key"]).split(":", 1)[1]
            payload = json.loads(row["value"]) if row["value"] else {"snapshots": []}
            (MONITOR_DIR / f"{day}.json").write_text(
                json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
            )

        # 5. README
        ts = datetime.now(timezone.utc).isoformat()
        ist_day = datetime.now(IST).strftime("%Y-%m-%d")
        readme = "\n".join(
            [
                "# TradeLab Historical Data Export",
                "",
                f"Last exported from PostgreSQL on `{ts}` (IST date `{ist_day}`, no credentials or user PII included).",
                "",
                f"- `paper_trades.csv`: **{len(t_rows)}** rows",
                f"- `mcx_debates.json`: **{len(debates_compact)}** MCX debates (compact, `market_snapshot` stripped)",
                f"- `daily_reports.json`: **{len(reports)}** daily reports",
                f"- `monitor_snapshots/`: **{len(mon_rows)}** daily 30-min live-market monitor files",
                "",
            ]
        )
        (OUT / "README.md").write_text(readme, encoding="utf-8")
        print(
            f"Exported trades={len(t_rows)}, mcx_debates={len(debates_compact)}, "
            f"reports={len(reports)}, monitor_days={len(mon_rows)}"
        )
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(export_all())
