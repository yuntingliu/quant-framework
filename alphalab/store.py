"""SQLite result store for the barebone framework."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import threading
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pandas as pd

from alphalab.utils.paths import APP_DATA_DIR, RUNTIME_APP_DIR

_SCHEMA_PATH = Path(__file__).with_name("schema.sql")
_SEED_DB = APP_DATA_DIR / "alphalab.db"
_DEFAULT_DB = RUNTIME_APP_DIR / "alphalab.db"


class PreviewAlreadyConsumed(ValueError):
    """The approved preview has already been applied once."""


class AccountStateChanged(ValueError):
    """The account moved between the evaluation and the application."""


def _uuid() -> str:
    return uuid4().hex[:12]


def _initialize_default_db(path: Path) -> None:
    """Seed the mutable runtime database without modifying the bundle."""

    if path.exists() or not _SEED_DB.is_file():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        shutil.copy2(_SEED_DB, temporary)
        os.replace(temporary, path)
        try:
            path.chmod(0o600)
        except OSError:
            pass
    finally:
        temporary.unlink(missing_ok=True)


def _git_hash() -> str | None:
    try:
        return (
            subprocess.check_output(
                ["git", "rev-parse", "--short", "HEAD"],
                cwd=Path(__file__).resolve().parents[1],
                stderr=subprocess.DEVNULL,
                timeout=3,
            )
            .decode("utf-8")
            .strip()
        )
    except Exception:
        return None


class ResultStore:
    """Thread-safe SQLite store for strategies, backtests, signals and notes."""

    def __init__(self, db_path: str | Path | None = None):
        self.path = Path(db_path) if db_path is not None else _DEFAULT_DB
        if db_path is None:
            _initialize_default_db(self.path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path), timeout=30, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout = 30000")
        self._lock = threading.Lock()
        self._conn.executescript(_SCHEMA_PATH.read_text(encoding="utf-8"))
        self._migrate()

    def _migrate(self) -> None:
        backtest_columns = {
            row["name"] for row in self._conn.execute("PRAGMA table_info(backtests)").fetchall()
        }
        if "provenance_json" not in backtest_columns:
            self._conn.execute("ALTER TABLE backtests ADD COLUMN provenance_json TEXT")
        if "execution_json" not in backtest_columns:
            self._conn.execute("ALTER TABLE backtests ADD COLUMN execution_json TEXT")
        if "event_json" not in backtest_columns:
            self._conn.execute("ALTER TABLE backtests ADD COLUMN event_json TEXT")
        if "attribution_json" not in backtest_columns:
            self._conn.execute("ALTER TABLE backtests ADD COLUMN attribution_json TEXT")
        for name, sql_type in (
            ("pipeline_project_id", "TEXT"),
            ("strategy_source", "TEXT"),
            ("component_manifest_json", "TEXT"),
            ("settings_json", "TEXT"),
            ("strategy_project_id", "TEXT"),
            ("project_strategy_id", "TEXT"),
            ("strategy_name", "TEXT"),
            ("batch_id", "TEXT"),
            ("strategy_revision", "INTEGER"),
            ("strategy_source_sha256", "TEXT"),
            ("strategy_manifest_json", "TEXT"),
            ("validation_source", "TEXT"),
            ("validation_revision", "INTEGER"),
            ("validation_source_sha256", "TEXT"),
            ("validation_output_json", "TEXT"),
            ("run_diagnostics_json", "TEXT"),
        ):
            if name not in backtest_columns:
                self._conn.execute(f"ALTER TABLE backtests ADD COLUMN {name} {sql_type}")
        backtest_job_columns = {
            row["name"] for row in self._conn.execute("PRAGMA table_info(backtest_jobs)").fetchall()
        }
        for name in ("error_code", "error_summary", "error_details_json", "log_reference"):
            if name not in backtest_job_columns:
                self._conn.execute(f"ALTER TABLE backtest_jobs ADD COLUMN {name} TEXT")
        order_columns = {
            row["name"] for row in self._conn.execute("PRAGMA table_info(orders)").fetchall()
        }
        if "account_id" not in order_columns:
            self._conn.execute("ALTER TABLE orders ADD COLUMN account_id TEXT")
        if "risk_evaluation_id" not in order_columns:
            self._conn.execute("ALTER TABLE orders ADD COLUMN risk_evaluation_id TEXT")
        account_columns = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(paper_accounts)").fetchall()
        }
        for name in ("paused_at", "pause_reason", "resume_reason", "resumed_at"):
            if name not in account_columns:
                self._conn.execute(f"ALTER TABLE paper_accounts ADD COLUMN {name} TEXT")
        risk_policy_columns = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(risk_policies)").fetchall()
        }
        if "transition_json" not in risk_policy_columns:
            self._conn.execute(
                "ALTER TABLE risk_policies ADD COLUMN transition_json TEXT NOT NULL DEFAULT '{}'"
            )
        signal_columns = {
            row["name"] for row in self._conn.execute("PRAGMA table_info(signals)").fetchall()
        }
        if "profile" not in signal_columns:
            self._conn.execute(
                "ALTER TABLE signals ADD COLUMN profile TEXT NOT NULL DEFAULT 'demo'"
            )
        self._migrate_legacy_paper_ledger()
        self._conn.commit()

    def _migrate_legacy_paper_ledger(self) -> None:
        """Materialize the bundled legacy fills into the new paper ledger once."""
        ledger_count = self._conn.execute("SELECT COUNT(*) FROM paper_fills").fetchone()[0]
        position_count = self._conn.execute("SELECT COUNT(*) FROM paper_positions").fetchone()[0]
        if ledger_count or position_count:
            return
        rows = self._conn.execute(
            """SELECT * FROM orders
               WHERE status = 'filled'
                 AND COALESCE(broker, 'paper') = 'paper'
               ORDER BY submitted_at, id"""
        ).fetchall()
        if not rows:
            return

        self._conn.execute(
            """INSERT OR IGNORE INTO paper_accounts
               (id, name, initial_cash, cash)
               VALUES ('paper', 'Paper Portfolio', 1000000, 1000000)"""
        )
        account = self._conn.execute(
            "SELECT initial_cash FROM paper_accounts WHERE id = 'paper'"
        ).fetchone()
        cash = float(account["initial_cash"])
        positions: dict[str, dict[str, float]] = {}
        fills: list[dict] = []
        for row in rows:
            symbol = str(row["symbol"]).upper()
            action = str(row["action"]).lower()
            quantity = float(row["fill_quantity"] or row["quantity"] or 0)
            price = float(row["fill_price"] or row["price"] or 0)
            commission = float(
                row["commission"] if row["commission"] is not None else quantity * price * 0.0003
            )
            if action not in {"buy", "sell"} or quantity <= 0 or price <= 0:
                return
            position = positions.setdefault(
                symbol,
                {"quantity": 0.0, "avg_cost": 0.0},
            )
            current_quantity = position["quantity"]
            current_cost = position["avg_cost"]
            realized = 0.0
            if action == "buy":
                required = quantity * price + commission
                if required > cash + 1e-9:
                    return
                new_quantity = current_quantity + quantity
                position["avg_cost"] = (current_quantity * current_cost + required) / new_quantity
                position["quantity"] = new_quantity
                cash -= required
            else:
                if quantity > current_quantity + 1e-9:
                    return
                realized = (price - current_cost) * quantity - commission
                position["quantity"] = current_quantity - quantity
                cash += quantity * price - commission
            position["price"] = price
            fills.append(
                {
                    "id": f"legacy-{row['id']}",
                    "order_id": row["id"],
                    "symbol": symbol,
                    "action": action,
                    "quantity": quantity,
                    "price": price,
                    "commission": commission,
                    "realized": realized,
                    "filled_at": row["filled_at"] or row["submitted_at"],
                }
            )

        self._conn.execute(
            """UPDATE orders
               SET account_id = COALESCE(account_id, 'paper'),
                   fill_quantity = COALESCE(fill_quantity, quantity),
                   filled_at = COALESCE(filled_at, submitted_at)
               WHERE status = 'filled'
                 AND COALESCE(broker, 'paper') = 'paper'"""
        )
        for fill in fills:
            self._conn.execute(
                """INSERT INTO paper_fills
                   (id, account_id, order_id, symbol, action, quantity,
                    price, commission, realized_pnl, filled_at)
                   VALUES (?, 'paper', ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    fill["id"],
                    fill["order_id"],
                    fill["symbol"],
                    fill["action"],
                    fill["quantity"],
                    fill["price"],
                    fill["commission"],
                    fill["realized"],
                    fill["filled_at"],
                ),
            )
        for symbol, position in positions.items():
            if position["quantity"] <= 1e-9:
                continue
            self._conn.execute(
                """INSERT INTO paper_positions
                   (account_id, symbol, quantity, avg_cost, market_price,
                    market_value, unrealized_pnl, price_date)
                   VALUES ('paper', ?, ?, ?, ?, ?, ?, ?)""",
                (
                    symbol,
                    position["quantity"],
                    position["avg_cost"],
                    position["price"],
                    position["quantity"] * position["price"],
                    position["quantity"] * (position["price"] - position["avg_cost"]),
                    str(fills[-1]["filled_at"])[:10],
                ),
            )
        market_value = sum(
            position["quantity"] * position["price"]
            for position in positions.values()
            if position["quantity"] > 1e-9
        )
        nav_date = str(fills[-1]["filled_at"])[:10]
        self._conn.execute(
            """UPDATE paper_accounts
               SET cash = ?, updated_at = datetime('now')
               WHERE id = 'paper'""",
            (cash,),
        )
        self._conn.execute(
            """INSERT OR REPLACE INTO paper_nav
               (account_id, date, cash, market_value, equity)
               VALUES ('paper', ?, ?, ?, ?)""",
            (nav_date, cash, market_value, cash + market_value),
        )

    def close(self) -> None:
        self._conn.close()

    def _write(self, fn) -> None:
        with self._lock:
            try:
                fn()
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def ensure_backtest_subject(
        self,
        subject_id: str,
        storage_ref: str,
        description: str = "",
    ) -> None:
        """Maintain the legacy foreign-key row required by upgraded databases."""

        def work() -> None:
            self._conn.execute(
                """INSERT INTO strategies (id, yaml_path, description)
                   VALUES (?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                     yaml_path = excluded.yaml_path,
                     description = excluded.description,
                     updated_at = datetime('now')""",
                (subject_id, storage_ref, description),
            )

        self._write(work)

    def save_backtest(
        self,
        returns: pd.Series,
        metrics: dict,
        *,
        strategy_id: str | None = None,
        benchmark: pd.Series | None = None,
        weights: pd.DataFrame | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        tags: list[str] | None = None,
        notes: str | None = None,
        provenance: dict | None = None,
        executions: list[dict] | tuple[dict, ...] | None = None,
        events: list[dict] | tuple[dict, ...] | None = None,
        persist_zero_weights: bool = False,
        strategy_source: str | None = None,
        settings: dict | None = None,
        attribution: dict | None = None,
        strategy_project_id: str | None = None,
        project_strategy_id: str | None = None,
        strategy_name: str | None = None,
        batch_id: str | None = None,
        strategy_revision: int | None = None,
        strategy_source_sha256: str | None = None,
        strategy_manifest: dict | list | None = None,
        validation_source: str | None = None,
        validation_revision: int | None = None,
        validation_source_sha256: str | None = None,
        validation_output: dict | None = None,
        run_diagnostics: dict | None = None,
        backtest_id: str | None = None,
    ) -> str:
        backtest_id = str(backtest_id).strip() if backtest_id is not None else _uuid()
        if not backtest_id:
            raise ValueError("backtest_id must not be empty")
        if start_date is None and not returns.empty:
            start_date = str(returns.index.min())[:10]
        if end_date is None and not returns.empty:
            end_date = str(returns.index.max())[:10]

        def work() -> None:
            # A background job uses its stable job id here. Replaying an
            # interrupted job replaces the same result atomically instead of
            # creating a second, indistinguishable backtest.
            self._conn.execute("DELETE FROM backtests WHERE id=?", (backtest_id,))
            self._conn.execute(
                """INSERT INTO backtests
                   (id, strategy_id, config_yaml, code_version, start_date, end_date,
                    total_return, annual_return, annual_vol, sharpe, max_drawdown,
                     n_periods, tags, notes, provenance_json, execution_json, event_json,
                    pipeline_project_id, strategy_source, component_manifest_json,
                    settings_json, attribution_json, strategy_project_id,
                    strategy_revision, strategy_source_sha256, strategy_manifest_json,
                    validation_source, validation_revision, validation_source_sha256,
                    validation_output_json, run_diagnostics_json, project_strategy_id, strategy_name, batch_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    backtest_id,
                    strategy_id,
                    "",
                    _git_hash(),
                    start_date,
                    end_date,
                    metrics.get("total_return"),
                    metrics.get("annual_return"),
                    metrics.get("annual_vol"),
                    metrics.get("sharpe"),
                    metrics.get("max_drawdown"),
                    metrics.get("n_periods", len(returns)),
                    json.dumps(tags) if tags else None,
                    notes,
                    json.dumps(provenance, sort_keys=True) if provenance else None,
                    json.dumps(list(executions), sort_keys=True) if executions else None,
                    json.dumps(list(events), sort_keys=True) if events else None,
                    None,
                    strategy_source,
                    None,
                    json.dumps(settings, sort_keys=True) if settings else None,
                    json.dumps(attribution, sort_keys=True) if attribution else None,
                    strategy_project_id,
                    strategy_revision,
                    strategy_source_sha256,
                    json.dumps(strategy_manifest, sort_keys=True) if strategy_manifest else None,
                    validation_source,
                    validation_revision,
                    validation_source_sha256,
                    json.dumps(validation_output, sort_keys=True) if validation_output else None,
                    json.dumps(run_diagnostics, sort_keys=True) if run_diagnostics else None,
                    project_strategy_id,
                    strategy_name,
                    batch_id,
                ),
            )
            rows = []
            for dt, value in returns.items():
                bench = (
                    float(benchmark.loc[dt])
                    if benchmark is not None and dt in benchmark.index
                    else None
                )
                rows.append((backtest_id, str(dt)[:10], float(value), bench))
            if rows:
                self._conn.executemany(
                    "INSERT INTO backtest_returns (backtest_id, date, strategy, benchmark) VALUES (?, ?, ?, ?)",
                    rows,
                )
            weight_rows = []
            if weights is not None and not weights.empty:
                for dt, row in weights.iterrows():
                    for symbol, weight in row.items():
                        if pd.notna(weight) and (
                            persist_zero_weights or abs(float(weight)) > 1e-12
                        ):
                            weight_rows.append(
                                (backtest_id, str(dt)[:10], str(symbol), float(weight))
                            )
            if weight_rows:
                self._conn.executemany(
                    "INSERT INTO backtest_weights (backtest_id, date, symbol, weight) VALUES (?, ?, ?, ?)",
                    weight_rows,
                )

        self._write(work)
        return backtest_id

    def create_backtest_job(self, request: dict) -> str:
        job_id = _uuid()

        def work() -> None:
            self._conn.execute(
                """INSERT INTO backtest_jobs
                   (id, status, request_json, message)
                   VALUES (?, 'queued', ?, 'Waiting to run')""",
                (job_id, json.dumps(request, sort_keys=True)),
            )

        self._write(work)
        return job_id

    def update_backtest_job(
        self,
        job_id: str,
        *,
        status: str | None = None,
        message: str | None = None,
        result: dict | None = None,
        result_id: str | None = None,
        error: str | None = None,
        error_code: str | None = None,
        error_summary: str | None = None,
        error_details: dict | None = None,
        log_reference: str | None = None,
        request: dict | None = None,
    ) -> None:
        values: dict[str, object] = {}
        if status is not None:
            values["status"] = status
            if status == "running":
                values["started_at"] = datetime.now().isoformat(timespec="seconds")
                values["finished_at"] = None
                values["result_json"] = None
                values["result_id"] = None
                values["error"] = None
                values["error_code"] = None
                values["error_summary"] = None
                values["error_details_json"] = None
                values["log_reference"] = None
            if status in {"succeeded", "failed", "interrupted"}:
                values["finished_at"] = datetime.now().isoformat(timespec="seconds")
            if status == "succeeded":
                values["error"] = None
                values["error_code"] = None
                values["error_summary"] = None
                values["error_details_json"] = None
                values["log_reference"] = None
            if status in {"failed", "interrupted"}:
                values["result_json"] = None
                values["result_id"] = None
        if message is not None:
            values["message"] = message
        if result is not None:
            values["result_json"] = json.dumps(result, default=str)
        if result_id is not None:
            values["result_id"] = result_id
        if error is not None:
            values["error"] = str(error)[:2000]
        if error_code is not None:
            values["error_code"] = str(error_code)[:100]
        if error_summary is not None:
            values["error_summary"] = str(error_summary)[:500]
        if error_details is not None:
            values["error_details_json"] = json.dumps(error_details, default=str)
        if log_reference is not None:
            values["log_reference"] = str(log_reference)[:200]
        if request is not None:
            values["request_json"] = json.dumps(request, sort_keys=True)
        if not values:
            return

        def work() -> None:
            assignments = ", ".join(f"{name}=?" for name in values)
            self._conn.execute(
                f"UPDATE backtest_jobs SET {assignments} WHERE id=?",
                (*values.values(), job_id),
            )

        self._write(work)

    def get_backtest_job(self, job_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM backtest_jobs WHERE id=?",
            (job_id,),
        ).fetchone()
        return self._backtest_job_dict(row) if row is not None else None

    def list_backtest_jobs(self, limit: int = 50) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM backtest_jobs ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [self._backtest_job_dict(row) for row in rows]

    def mark_backtest_jobs_interrupted(self) -> int:
        changed = 0

        def work() -> None:
            nonlocal changed
            cursor = self._conn.execute(
                """UPDATE backtest_jobs
                   SET status='interrupted', finished_at=datetime('now'),
                       message='Interrupted', error='Service restarted'
                   WHERE status IN ('queued', 'running')"""
            )
            changed = int(cursor.rowcount)

        self._write(work)
        return changed

    def list_pending_backtest_jobs(self) -> list[dict]:
        """Return unfinished jobs without changing state owned by another worker."""

        return [
            self._backtest_job_dict(row)
            for row in self._conn.execute(
                """SELECT * FROM backtest_jobs
                   WHERE status IN ('queued', 'running') ORDER BY created_at, id"""
            ).fetchall()
        ]

    @staticmethod
    def _backtest_job_dict(row: sqlite3.Row) -> dict:
        value = dict(row)
        value["request"] = json.loads(value.pop("request_json"))
        raw_result = value.pop("result_json")
        value["result"] = json.loads(raw_result) if raw_result else None
        raw_error_details = value.pop("error_details_json")
        value["error_details"] = json.loads(raw_error_details) if raw_error_details else {}
        return value

    def list_backtests(self, strategy_id: str | None = None, limit: int = 20) -> pd.DataFrame:
        columns = """id, strategy_id, code_version, start_date, end_date, run_at,
                     total_return, annual_return, annual_vol, sharpe, max_drawdown,
                     n_periods, tags, notes, strategy_project_id, project_strategy_id, strategy_name, batch_id"""
        if strategy_id:
            return pd.read_sql(
                f"SELECT {columns} FROM backtests WHERE strategy_id = ? ORDER BY run_at DESC LIMIT ?",
                self._conn,
                params=(strategy_id, limit),
            )
        return pd.read_sql(
            f"SELECT {columns} FROM backtests ORDER BY run_at DESC LIMIT ?",
            self._conn,
            params=(limit,),
        )

    def get_backtest_record(self, backtest_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM backtests WHERE id = ?",
            (backtest_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    def load_returns(self, backtest_id: str) -> pd.DataFrame:
        df = pd.read_sql(
            "SELECT date, strategy, benchmark FROM backtest_returns WHERE backtest_id = ? ORDER BY date",
            self._conn,
            params=(backtest_id,),
        )
        if not df.empty:
            df["date"] = pd.to_datetime(df["date"])
            df = df.set_index("date")
        return df

    def load_weights(self, backtest_id: str) -> pd.DataFrame:
        df = pd.read_sql(
            "SELECT date, symbol, weight FROM backtest_weights WHERE backtest_id = ? ORDER BY date, symbol",
            self._conn,
            params=(backtest_id,),
        )
        if not df.empty:
            df["date"] = pd.to_datetime(df["date"])
        return df

    def save_signal(
        self,
        strategy_id: str,
        signal_date: str,
        targets: dict[str, float],
        current_weights: dict[str, float] | None = None,
        status: str = "pending",
        profile: str = "demo",
    ) -> str:
        signal_id = _uuid()

        def work() -> None:
            self._conn.execute(
                """INSERT INTO signals
                   (id, strategy_id, profile, signal_date, status)
                   VALUES (?, ?, ?, ?, ?)""",
                (signal_id, strategy_id, profile, signal_date, status),
            )
            rows = [
                (signal_id, symbol, float(weight), (current_weights or {}).get(symbol))
                for symbol, weight in targets.items()
            ]
            if rows:
                self._conn.executemany(
                    "INSERT INTO signal_targets (signal_id, symbol, target_weight, current_weight) VALUES (?, ?, ?, ?)",
                    rows,
                )

        self._write(work)
        return signal_id

    def save_research_artifact(
        self,
        artifact_id: str,
        request_id: str,
        profile: str,
        title: str,
        payload: dict,
        provenance: dict,
    ) -> str:
        def work() -> None:
            self._conn.execute(
                """INSERT INTO research_artifacts
                   (id, request_id, profile, title, payload_json, provenance_json)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                     request_id=excluded.request_id,
                     profile=excluded.profile,
                     title=excluded.title,
                     payload_json=excluded.payload_json,
                     provenance_json=excluded.provenance_json,
                     updated_at=datetime('now')""",
                (
                    artifact_id,
                    request_id,
                    profile,
                    title,
                    json.dumps(payload, sort_keys=True),
                    json.dumps(provenance, sort_keys=True),
                ),
            )

        self._write(work)
        return artifact_id

    def list_research_artifacts(self, limit: int = 20) -> list[dict]:
        rows = self._conn.execute(
            """SELECT id, request_id, profile, title, payload_json,
                      provenance_json, created_at, updated_at
               FROM research_artifacts
               ORDER BY updated_at DESC LIMIT ?""",
            (limit,),
        ).fetchall()
        return [dict(row) for row in rows]

    def get_research_artifact(self, artifact_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM research_artifacts WHERE id = ?",
            (artifact_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    def get_latest_signal(
        self,
        strategy_id: str,
        profile: str = "demo",
    ) -> dict | None:
        row = self._conn.execute(
            """SELECT * FROM signals
               WHERE strategy_id = ? AND profile = ?
               ORDER BY signal_date DESC, generated_at DESC
               LIMIT 1""",
            (strategy_id, profile),
        ).fetchone()
        if row is None:
            return None
        result = dict(row)
        targets = self._conn.execute(
            "SELECT symbol, target_weight FROM signal_targets WHERE signal_id = ?",
            (result["id"],),
        ).fetchall()
        result["targets"] = {item["symbol"]: float(item["target_weight"]) for item in targets}
        return result

    def get_signal(self, signal_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM signals WHERE id = ?",
            (signal_id,),
        ).fetchone()
        if row is None:
            return None
        result = dict(row)
        targets = self._conn.execute(
            "SELECT symbol, target_weight FROM signal_targets WHERE signal_id = ?",
            (signal_id,),
        ).fetchall()
        result["targets"] = {item["symbol"]: float(item["target_weight"]) for item in targets}
        return result

    def save_paper_order(
        self,
        symbol: str,
        action: str,
        quantity: float,
        price: float,
        *,
        signal_id: str | None = None,
        account_id: str = "paper",
        risk_evaluation_id: str | None = None,
    ) -> str:
        result = self.apply_paper_orders(
            [
                {
                    "symbol": symbol,
                    "action": action,
                    "quantity": quantity,
                    "price": price,
                }
            ],
            account_id=account_id,
            signal_id=signal_id,
            risk_evaluation_id=risk_evaluation_id,
        )
        return result["order_ids"][0]

    def list_orders(
        self,
        limit: int = 100,
        *,
        account_id: str | None = None,
    ) -> pd.DataFrame:
        if account_id is not None:
            return pd.read_sql(
                """SELECT * FROM orders
                   WHERE account_id = ?
                   ORDER BY submitted_at DESC LIMIT ?""",
                self._conn,
                params=(account_id, limit),
            )
        return pd.read_sql(
            "SELECT * FROM orders ORDER BY submitted_at DESC LIMIT ?",
            self._conn,
            params=(limit,),
        )

    def ensure_paper_account(
        self,
        account_id: str = "paper",
        *,
        initial_cash: float = 1_000_000.0,
        name: str = "AlphaLab Paper",
    ) -> dict:
        def work() -> None:
            self._conn.execute(
                """INSERT OR IGNORE INTO paper_accounts
                   (id, name, initial_cash, cash)
                   VALUES (?, ?, ?, ?)""",
                (account_id, name, float(initial_cash), float(initial_cash)),
            )

        self._write(work)
        row = self._conn.execute(
            "SELECT * FROM paper_accounts WHERE id = ?",
            (account_id,),
        ).fetchone()
        assert row is not None
        return dict(row)

    def list_paper_positions(self, account_id: str = "paper") -> pd.DataFrame:
        self.ensure_paper_account(account_id)
        return pd.read_sql(
            """SELECT * FROM paper_positions
               WHERE account_id = ?
               ORDER BY market_value DESC, symbol""",
            self._conn,
            params=(account_id,),
        )

    def list_paper_fills(
        self,
        account_id: str = "paper",
        limit: int = 100,
    ) -> pd.DataFrame:
        self.ensure_paper_account(account_id)
        return pd.read_sql(
            """SELECT * FROM paper_fills
               WHERE account_id = ?
               ORDER BY filled_at DESC LIMIT ?""",
            self._conn,
            params=(account_id, limit),
        )

    def paper_nav(self, account_id: str = "paper", limit: int = 500) -> pd.DataFrame:
        self.ensure_paper_account(account_id)
        return pd.read_sql(
            """SELECT * FROM (
                 SELECT * FROM paper_nav
                 WHERE account_id = ?
                 ORDER BY date DESC LIMIT ?
               ) ORDER BY date""",
            self._conn,
            params=(account_id, limit),
        )

    def mark_paper_positions(
        self,
        prices: dict[str, float],
        price_date: str,
        *,
        account_id: str = "paper",
    ) -> dict:
        account = self.ensure_paper_account(account_id)

        def work() -> None:
            for symbol, price in prices.items():
                self._conn.execute(
                    """UPDATE paper_positions
                       SET market_price = ?,
                           market_value = quantity * ?,
                           unrealized_pnl = quantity * (? - avg_cost),
                           price_date = ?,
                           updated_at = datetime('now')
                       WHERE account_id = ? AND symbol = ?""",
                    (
                        float(price),
                        float(price),
                        float(price),
                        price_date,
                        account_id,
                        symbol,
                    ),
                )
            market_value = float(
                self._conn.execute(
                    """SELECT COALESCE(SUM(market_value), 0)
                       FROM paper_positions WHERE account_id = ?""",
                    (account_id,),
                ).fetchone()[0]
            )
            equity = float(account["cash"]) + market_value
            self._conn.execute(
                """INSERT INTO paper_nav (account_id, date, cash, market_value, equity)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(account_id, date) DO UPDATE SET
                     cash=excluded.cash,
                     market_value=excluded.market_value,
                     equity=excluded.equity""",
                (account_id, price_date, float(account["cash"]), market_value, equity),
            )

        self._write(work)
        return self.paper_account(account_id)

    def paper_account(self, account_id: str = "paper") -> dict:
        account = self.ensure_paper_account(account_id)
        market_value = float(
            self._conn.execute(
                """SELECT COALESCE(SUM(market_value), 0)
                   FROM paper_positions WHERE account_id = ?""",
                (account_id,),
            ).fetchone()[0]
        )
        realized = float(
            self._conn.execute(
                """SELECT COALESCE(SUM(realized_pnl), 0)
                   FROM paper_fills WHERE account_id = ?""",
                (account_id,),
            ).fetchone()[0]
        )
        equity = float(account["cash"]) + market_value
        return {
            **account,
            "market_value": market_value,
            "equity": equity,
            "total_return": equity / float(account["initial_cash"]) - 1.0,
            "realized_pnl": realized,
            "positions_count": int(
                self._conn.execute(
                    """SELECT COUNT(*) FROM paper_positions
                       WHERE account_id = ? AND quantity > 0""",
                    (account_id,),
                ).fetchone()[0]
            ),
        }

    def paper_account_revision(self, account_id: str = "paper") -> str:
        """Hash of the account facts an approval is bound to.

        Cash, quantities, average costs and the pause state -- not market prices,
        which come from the data rather than from the account. Two executions of
        the same approval see the same revision; any fill or pause in between
        changes it, which is how a stale approval is detected inside the writing
        transaction instead of before it.
        """
        row = self._conn.execute(
            "SELECT cash, status FROM paper_accounts WHERE id = ?", (account_id,)
        ).fetchone()
        positions = self._conn.execute(
            """SELECT symbol, quantity, avg_cost FROM paper_positions
               WHERE account_id = ? AND quantity > 0 ORDER BY symbol""",
            (account_id,),
        ).fetchall()
        body = {
            "cash": round(float(row["cash"]), 6) if row is not None else 0.0,
            "status": str(row["status"]) if row is not None else "missing",
            "positions": [
                [item["symbol"], round(float(item["quantity"]), 6), round(float(item["avg_cost"]), 6)]
                for item in positions
            ],
        }
        return hashlib.sha256(
            json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    def _claim_preview(self, account_id: str, claim: dict) -> None:
        """Claim an approval and verify the account still matches it.

        Runs inside the caller's transaction. Raising here rolls the claim back
        with the fills, so a refused execution leaves neither behind.
        """
        preview_id = str(claim["preview_id"])
        revision = str(claim["revision_sha256"])
        version = int(claim.get("policy_version") or 0)
        policy_id = str(claim.get("policy_id") or "")
        cursor = self._conn.execute(
            """INSERT INTO risk_preview_claims
               (account_id, preview_id, revision_sha256, policy_version)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(account_id, preview_id) DO NOTHING""",
            (account_id, preview_id, revision, version),
        )
        if cursor.rowcount == 0:
            raise PreviewAlreadyConsumed(
                f"preview {preview_id!r} was already executed for account {account_id!r}"
            )
        current = self.paper_account_revision(account_id)
        if current != revision:
            raise AccountStateChanged(
                f"account {account_id!r} changed after preview {preview_id!r} was approved"
            )
        if policy_id:
            still_active = self._conn.execute(
                """SELECT COUNT(*) FROM risk_policy_activation
                   WHERE account_id = ? AND policy_id = ? AND version = ?""",
                (account_id, policy_id, version),
            ).fetchone()[0]
            if int(still_active) == 0:
                raise AccountStateChanged(
                    f"the policy in force for account {account_id!r} changed after preview "
                    f"{preview_id!r} was approved"
                )

    def apply_paper_orders(
        self,
        orders: list[dict],
        *,
        account_id: str = "paper",
        signal_id: str | None = None,
        commission_rate: float = 0.0003,
        nav_date: str | None = None,
        risk_evaluation_id: str | None = None,
        claim: dict | None = None,
    ) -> dict:
        self.ensure_paper_account(account_id)
        order_ids: list[str] = []
        fill_ids: list[str] = []
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                if claim is not None:
                    self._claim_preview(account_id, claim)
                account = self._conn.execute(
                    "SELECT * FROM paper_accounts WHERE id = ?",
                    (account_id,),
                ).fetchone()
                assert account is not None
                cash = float(account["cash"])
                for item in sorted(
                    orders,
                    key=lambda value: 0 if value["action"] == "sell" else 1,
                ):
                    symbol = str(item["symbol"]).upper()
                    action = str(item["action"]).lower()
                    quantity = float(item["quantity"])
                    price = float(item["price"])
                    if action not in {"buy", "sell"}:
                        raise ValueError("paper action must be buy or sell")
                    if quantity <= 0 or price <= 0:
                        raise ValueError("paper quantity and price must be positive")
                    position = self._conn.execute(
                        """SELECT * FROM paper_positions
                           WHERE account_id = ? AND symbol = ?""",
                        (account_id, symbol),
                    ).fetchone()
                    current_quantity = float(position["quantity"]) if position else 0.0
                    average_cost = float(position["avg_cost"]) if position else 0.0
                    commission = quantity * price * commission_rate
                    realized = 0.0
                    if action == "sell":
                        if quantity > current_quantity + 1e-9:
                            raise ValueError(f"Insufficient paper position for {symbol}")
                        cash += quantity * price - commission
                        new_quantity = current_quantity - quantity
                        realized = (price - average_cost) * quantity - commission
                        if new_quantity <= 1e-9:
                            self._conn.execute(
                                """DELETE FROM paper_positions
                                   WHERE account_id = ? AND symbol = ?""",
                                (account_id, symbol),
                            )
                        else:
                            self._conn.execute(
                                """UPDATE paper_positions
                                   SET quantity = ?, market_price = ?,
                                       market_value = ? * ?,
                                       unrealized_pnl = ? * (? - avg_cost),
                                       updated_at = datetime('now')
                                   WHERE account_id = ? AND symbol = ?""",
                                (
                                    new_quantity,
                                    price,
                                    new_quantity,
                                    price,
                                    new_quantity,
                                    price,
                                    account_id,
                                    symbol,
                                ),
                            )
                    else:
                        required_cash = quantity * price + commission
                        if required_cash > cash + 1e-9:
                            raise ValueError("Insufficient paper cash")
                        cash -= required_cash
                        new_quantity = current_quantity + quantity
                        new_average = (
                            current_quantity * average_cost + required_cash
                        ) / new_quantity
                        self._conn.execute(
                            """INSERT INTO paper_positions
                               (account_id, symbol, quantity, avg_cost, market_price,
                                market_value, unrealized_pnl, price_date, updated_at)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
                               ON CONFLICT(account_id, symbol) DO UPDATE SET
                                 quantity=excluded.quantity,
                                 avg_cost=excluded.avg_cost,
                                 market_price=excluded.market_price,
                                 market_value=excluded.market_value,
                                 unrealized_pnl=excluded.unrealized_pnl,
                                 price_date=excluded.price_date,
                                 updated_at=datetime('now')""",
                            (
                                account_id,
                                symbol,
                                new_quantity,
                                new_average,
                                price,
                                new_quantity * price,
                                new_quantity * (price - new_average),
                                nav_date,
                            ),
                        )
                    order_id = _uuid()
                    fill_id = _uuid()
                    self._conn.execute(
                        """INSERT INTO orders
                           (id, account_id, signal_id, symbol, action, quantity,
                            price, fill_price, fill_quantity, commission, status,
                            broker, filled_at, risk_evaluation_id)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'filled',
                                   'paper', datetime('now'), ?)""",
                        (
                            order_id,
                            account_id,
                            signal_id,
                            symbol,
                            action,
                            quantity,
                            price,
                            price,
                            quantity,
                            commission,
                            risk_evaluation_id,
                        ),
                    )
                    self._conn.execute(
                        """INSERT INTO paper_fills
                           (id, account_id, order_id, symbol, action, quantity,
                            price, commission, realized_pnl)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            fill_id,
                            account_id,
                            order_id,
                            symbol,
                            action,
                            quantity,
                            price,
                            commission,
                            realized,
                        ),
                    )
                    order_ids.append(order_id)
                    fill_ids.append(fill_id)
                self._conn.execute(
                    """UPDATE paper_accounts
                       SET cash = ?, updated_at = datetime('now')
                       WHERE id = ?""",
                    (cash, account_id),
                )
                market_value = float(
                    self._conn.execute(
                        """SELECT COALESCE(SUM(market_value), 0)
                           FROM paper_positions WHERE account_id = ?""",
                        (account_id,),
                    ).fetchone()[0]
                )
                if nav_date:
                    self._conn.execute(
                        """INSERT INTO paper_nav
                           (account_id, date, cash, market_value, equity)
                           VALUES (?, ?, ?, ?, ?)
                           ON CONFLICT(account_id, date) DO UPDATE SET
                             cash=excluded.cash,
                             market_value=excluded.market_value,
                             equity=excluded.equity""",
                        (account_id, nav_date, cash, market_value, cash + market_value),
                    )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return {
            "account_id": account_id,
            "order_ids": order_ids,
            "fill_ids": fill_ids,
            "account": self.paper_account(account_id),
        }

    # -- risk policies -----------------------------------------------------

    def save_risk_policy(self, record: dict) -> dict:
        """Insert one immutable policy version.

        Re-inserting the same version with the same content is a no-op, so a
        retried request is safe. Inserting a *different* definition for a version
        that already exists is refused: history is never rewritten.
        """
        policy_id = str(record["policy_id"])
        version = int(record["version"])
        limits = dict(record["limits"])
        pause = dict(record["pause"])
        transition = dict(record.get("transition") or {})
        existing = self.get_risk_policy(policy_id, version)
        if existing is not None:
            same_limits = json.dumps(existing["limits"], sort_keys=True) == json.dumps(
                limits, sort_keys=True
            )
            same_pause = json.dumps(existing["pause"], sort_keys=True) == json.dumps(
                pause, sort_keys=True
            )
            same_transition = json.dumps(existing.get("transition") or {}, sort_keys=True) == json.dumps(
                transition, sort_keys=True
            )
            if same_limits and same_pause and same_transition:
                return existing
            raise ValueError(
                f"risk policy {policy_id} v{version} already exists with different content; "
                "publish a new version instead of editing this one"
            )

        def work() -> None:
            self._conn.execute(
                """INSERT INTO risk_policies
                   (policy_id, version, scope, scope_id, limits_json, pause_json,
                    transition_json, reason, author, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, datetime('now')))""",
                (
                    policy_id,
                    version,
                    str(record.get("scope") or "account"),
                    str(record.get("scope_id") or ""),
                    json.dumps(limits, sort_keys=True),
                    json.dumps(pause, sort_keys=True),
                    json.dumps(transition, sort_keys=True),
                    str(record.get("reason") or ""),
                    str(record.get("author") or ""),
                    record.get("created_at"),
                ),
            )

        self._write(work)
        stored = self.get_risk_policy(policy_id, version)
        assert stored is not None
        return stored

    def get_risk_policy(self, policy_id: str, version: int | None = None) -> dict | None:
        if version is None:
            row = self._conn.execute(
                """SELECT * FROM risk_policies WHERE policy_id = ?
                   ORDER BY version DESC LIMIT 1""",
                (policy_id,),
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT * FROM risk_policies WHERE policy_id = ? AND version = ?",
                (policy_id, int(version)),
            ).fetchone()
        return self._risk_policy_dict(row) if row is not None else None

    def list_risk_policy_versions(self, policy_id: str) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM risk_policies WHERE policy_id = ? ORDER BY version",
            (policy_id,),
        ).fetchall()
        return [self._risk_policy_dict(row) for row in rows]

    @staticmethod
    def _risk_policy_dict(row: sqlite3.Row) -> dict:
        return {
            "policy_id": row["policy_id"],
            "version": int(row["version"]),
            "scope": row["scope"],
            "scope_id": row["scope_id"],
            "limits": json.loads(row["limits_json"]),
            "pause": json.loads(row["pause_json"]),
            "transition": json.loads(row["transition_json"] or "{}"),
            "reason": row["reason"],
            "author": row["author"],
            "created_at": row["created_at"],
        }

    def activate_risk_policy(
        self,
        account_id: str,
        policy_id: str,
        version: int,
        *,
        scope: str = "account",
        scope_id: str = "",
        reason: str = "",
    ) -> dict:
        self.ensure_paper_account(account_id)

        def work() -> None:
            self._conn.execute(
                """INSERT INTO risk_policy_activation
                   (account_id, scope, scope_id, policy_id, version, reason, activated_at)
                   VALUES (?, ?, ?, ?, ?, ?, datetime('now'))
                   ON CONFLICT(account_id, scope, scope_id) DO UPDATE SET
                     policy_id = excluded.policy_id,
                     version = excluded.version,
                     reason = excluded.reason,
                     activated_at = excluded.activated_at""",
                (account_id, scope, scope_id, policy_id, int(version), reason),
            )

        self._write(work)
        return {
            "account_id": account_id,
            "scope": scope,
            "scope_id": scope_id,
            "policy_id": policy_id,
            "version": int(version),
            "reason": reason,
        }

    def active_risk_policy(self, account_id: str, strategy_id: str | None = None) -> dict | None:
        """The policy in force: a strategy override wins over the account policy."""
        rows: list[sqlite3.Row] = []
        if strategy_id:
            rows.append(
                self._conn.execute(
                    """SELECT * FROM risk_policy_activation
                       WHERE account_id = ? AND scope = 'strategy' AND scope_id = ?""",
                    (account_id, strategy_id),
                ).fetchone()
            )
        rows.append(
            self._conn.execute(
                """SELECT * FROM risk_policy_activation
                   WHERE account_id = ? AND scope = 'account'""",
                (account_id,),
            ).fetchone()
        )
        for row in rows:
            if row is None:
                continue
            policy = self.get_risk_policy(row["policy_id"], int(row["version"]))
            if policy is None:
                continue
            return {
                **policy,
                "activation": {
                    "account_id": row["account_id"],
                    "scope": row["scope"],
                    "scope_id": row["scope_id"],
                    "activated_at": row["activated_at"],
                    "reason": row["reason"],
                },
            }
        return None

    # -- risk snapshots, evaluations, analyses -----------------------------

    def save_risk_snapshot(self, record: dict) -> str:
        snapshot_id = str(record.get("id") or _uuid())

        def work() -> None:
            self._conn.execute(
                """INSERT INTO risk_snapshots
                   (id, account_id, taken_at, price_date, cash, equity, gross_exposure,
                    policy_id, policy_version, status, positions_json, prices_json, sha256)
                   VALUES (?, ?, COALESCE(?, datetime('now')), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    snapshot_id,
                    str(record["account_id"]),
                    record.get("taken_at"),
                    record.get("price_date"),
                    float(record["cash"]),
                    float(record["equity"]),
                    float(record["gross_exposure"]),
                    str(record["policy_id"]),
                    int(record["policy_version"]),
                    str(record.get("status") or "active"),
                    json.dumps(record.get("positions", []), sort_keys=True),
                    json.dumps(record.get("prices", {}), sort_keys=True),
                    str(record["sha256"]),
                ),
            )

        self._write(work)
        return snapshot_id

    def get_risk_snapshot(self, snapshot_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM risk_snapshots WHERE id = ?", (snapshot_id,)
        ).fetchone()
        return self._risk_snapshot_dict(row) if row is not None else None

    @staticmethod
    def _risk_snapshot_dict(row: sqlite3.Row) -> dict:
        return {
            "id": row["id"],
            "account_id": row["account_id"],
            "taken_at": row["taken_at"],
            "price_date": row["price_date"],
            "cash": float(row["cash"]),
            "equity": float(row["equity"]),
            "gross_exposure": float(row["gross_exposure"]),
            "policy_id": row["policy_id"],
            "policy_version": int(row["policy_version"]),
            "status": row["status"],
            "positions": json.loads(row["positions_json"]),
            "prices": json.loads(row["prices_json"]),
            "sha256": row["sha256"],
        }

    def save_risk_evaluation(self, record: dict) -> str:
        evaluation_id = str(record.get("id") or _uuid())

        def work() -> None:
            self._conn.execute(
                """INSERT INTO risk_evaluations
                   (id, account_id, door, strategy_id, signal_id, preview_id, snapshot_id,
                    policy_id, policy_version, verdict, findings_json, orders_json, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, COALESCE(?, datetime('now')))""",
                (
                    evaluation_id,
                    str(record["account_id"]),
                    str(record["door"]),
                    record.get("strategy_id"),
                    record.get("signal_id"),
                    record.get("preview_id"),
                    str(record["snapshot_id"]),
                    str(record["policy_id"]),
                    int(record["policy_version"]),
                    str(record["verdict"]),
                    json.dumps(record.get("findings", []), sort_keys=True),
                    json.dumps(record.get("orders", []), sort_keys=True),
                    record.get("created_at"),
                ),
            )

        self._write(work)
        return evaluation_id

    def get_risk_evaluation(self, evaluation_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM risk_evaluations WHERE id = ?", (evaluation_id,)
        ).fetchone()
        return self._risk_evaluation_dict(row) if row is not None else None

    def latest_risk_evaluation(
        self, account_id: str, *, preview_id: str | None = None
    ) -> dict | None:
        if preview_id is not None:
            row = self._conn.execute(
                """SELECT * FROM risk_evaluations
                   WHERE account_id = ? AND preview_id = ?
                   ORDER BY created_at DESC, rowid DESC LIMIT 1""",
                (account_id, preview_id),
            ).fetchone()
        else:
            row = self._conn.execute(
                """SELECT * FROM risk_evaluations WHERE account_id = ?
                   ORDER BY created_at DESC, rowid DESC LIMIT 1""",
                (account_id,),
            ).fetchone()
        return self._risk_evaluation_dict(row) if row is not None else None

    def list_risk_evaluations(self, account_id: str | None = None, limit: int = 50) -> list[dict]:
        if account_id is None:
            rows = self._conn.execute(
                "SELECT * FROM risk_evaluations ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        else:
            rows = self._conn.execute(
                """SELECT * FROM risk_evaluations WHERE account_id = ?
                   ORDER BY created_at DESC, rowid DESC LIMIT ?""",
                (account_id, int(limit)),
            ).fetchall()
        return [self._risk_evaluation_dict(row) for row in rows]

    @staticmethod
    def _risk_evaluation_dict(row: sqlite3.Row) -> dict:
        return {
            "id": row["id"],
            "account_id": row["account_id"],
            "door": row["door"],
            "strategy_id": row["strategy_id"],
            "signal_id": row["signal_id"],
            "preview_id": row["preview_id"],
            "snapshot_id": row["snapshot_id"],
            "policy_id": row["policy_id"],
            "policy_version": int(row["policy_version"]),
            "verdict": row["verdict"],
            "findings": json.loads(row["findings_json"]),
            "orders": json.loads(row["orders_json"]),
            "created_at": row["created_at"],
        }

    def save_risk_analysis(self, record: dict) -> dict:
        """Store one holdings-risk result against the hash of its frozen inputs."""
        input_hash = str(record["input_hash"])

        def work() -> None:
            self._conn.execute(
                """INSERT INTO risk_analyses
                   (input_hash, account_id, price_date, method, inputs_json, result_json, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, COALESCE(?, datetime('now')))
                   ON CONFLICT(input_hash) DO NOTHING""",
                (
                    input_hash,
                    str(record["account_id"]),
                    record.get("price_date"),
                    str(record.get("method") or "holdings_risk_v4"),
                    json.dumps(record.get("inputs", {}), sort_keys=True),
                    json.dumps(record.get("result", {}), sort_keys=True),
                    record.get("created_at"),
                ),
            )

        self._write(work)
        stored = self.get_risk_analysis(input_hash)
        assert stored is not None
        return stored

    def get_risk_analysis(self, input_hash: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM risk_analyses WHERE input_hash = ?", (input_hash,)
        ).fetchone()
        if row is None:
            return None
        return {
            "input_hash": row["input_hash"],
            "account_id": row["account_id"],
            "price_date": row["price_date"],
            "method": row["method"],
            "inputs": json.loads(row["inputs_json"]),
            "result": json.loads(row["result_json"]),
            "created_at": row["created_at"],
        }

    # -- risk audit retention ----------------------------------------------

    def risk_audit_counts(self, cutoff: str) -> dict:
        """Rows older than ``cutoff`` per risk-audit table, without changing anything.

        Evaluations referenced by an order are counted separately: the prune never
        deletes them, because they are the explanation of a fill that happened.
        """
        counts = {
            name: int(self._conn.execute(sql, (cutoff,)).fetchone()[0])
            for name, sql in (
                (
                    "risk_evaluations",
                    "SELECT COUNT(*) FROM risk_evaluations WHERE created_at < ?",
                ),
                (
                    "risk_snapshots",
                    "SELECT COUNT(*) FROM risk_snapshots WHERE taken_at < ?",
                ),
                (
                    "risk_analyses",
                    "SELECT COUNT(*) FROM risk_analyses WHERE created_at < ?",
                ),
                (
                    "risk_preview_claims",
                    "SELECT COUNT(*) FROM risk_preview_claims WHERE claimed_at < ?",
                ),
            )
        }
        counts["protected_evaluations"] = int(
            self._conn.execute(
                """SELECT COUNT(*) FROM risk_evaluations
                   WHERE created_at < ?
                     AND id IN (SELECT risk_evaluation_id FROM orders
                                WHERE risk_evaluation_id IS NOT NULL)""",
                (cutoff,),
            ).fetchone()[0]
        )
        return counts

    def prune_risk_audit(self, cutoff: str) -> dict:
        """Delete unreferenced audit rows older than ``cutoff`` in one transaction.

        An evaluation named by an order is never deleted, and a snapshot named by a
        surviving evaluation stays. Preview claims are kept: they are the
        double-execution guard, not an audit log.
        """
        deleted = {"risk_evaluations": 0, "risk_snapshots": 0, "risk_analyses": 0}

        def work() -> None:
            deleted["risk_evaluations"] = self._conn.execute(
                """DELETE FROM risk_evaluations
                   WHERE created_at < ?
                     AND id NOT IN (SELECT risk_evaluation_id FROM orders
                                    WHERE risk_evaluation_id IS NOT NULL)""",
                (cutoff,),
            ).rowcount
            deleted["risk_snapshots"] = self._conn.execute(
                """DELETE FROM risk_snapshots
                   WHERE taken_at < ?
                     AND id NOT IN (SELECT snapshot_id FROM risk_evaluations)""",
                (cutoff,),
            ).rowcount
            deleted["risk_analyses"] = self._conn.execute(
                "DELETE FROM risk_analyses WHERE created_at < ?", (cutoff,)
            ).rowcount

        self._write(work)
        return {**deleted, "cutoff": cutoff}

    # -- paper account pause state -----------------------------------------

    def pause_paper_account(self, account_id: str, reason: str) -> dict:
        self.ensure_paper_account(account_id)

        def work() -> None:
            self._conn.execute(
                """UPDATE paper_accounts
                   SET status = 'paused',
                       paused_at = COALESCE(paused_at, datetime('now')),
                       pause_reason = ?,
                       updated_at = datetime('now')
                   WHERE id = ?""",
                (str(reason), account_id),
            )

        self._write(work)
        return self.paper_account(account_id)

    def resume_paper_account(self, account_id: str, reason: str) -> dict:
        self.ensure_paper_account(account_id)

        def work() -> None:
            self._conn.execute(
                """UPDATE paper_accounts
                   SET status = 'active',
                       paused_at = NULL,
                       pause_reason = NULL,
                       resume_reason = ?,
                       resumed_at = datetime('now'),
                       updated_at = datetime('now')
                   WHERE id = ?""",
                (str(reason), account_id),
            )

        self._write(work)
        return self.paper_account(account_id)

    def create_research_run(self, request: dict) -> str:
        run_id = _uuid()
        steps = (
            "data_status",
            "strategy_validate",
            "backtest",
            "robustness",
            "signal",
            "risk_preview",
        )

        def work() -> None:
            self._conn.execute(
                """INSERT INTO research_runs
                   (id, strategy_id, profile, start_date, end_date, status,
                    request_json)
                   VALUES (?, ?, ?, ?, ?, 'queued', ?)""",
                (
                    run_id,
                    request["strategy_id"],
                    request["profile"],
                    request["start_date"],
                    request["end_date"],
                    json.dumps(request, sort_keys=True),
                ),
            )
            self._conn.executemany(
                """INSERT INTO research_run_steps
                   (run_id, name, position, status)
                   VALUES (?, ?, ?, 'pending')""",
                [(run_id, name, index) for index, name in enumerate(steps)],
            )

        self._write(work)
        return run_id

    def update_research_run(
        self,
        run_id: str,
        *,
        status: str | None = None,
        result: dict | None = None,
        error: str | None = None,
    ) -> None:
        values: dict[str, object] = {}
        if status is not None:
            values["status"] = status
            if status == "running":
                values["started_at"] = datetime.now().isoformat(timespec="seconds")
            if status in {"succeeded", "failed", "cancelled", "interrupted"}:
                values["finished_at"] = datetime.now().isoformat(timespec="seconds")
        if result is not None:
            values["result_json"] = json.dumps(result, default=str)
        if error is not None:
            values["error"] = str(error)[:2000]
        if not values:
            return

        def work() -> None:
            assignments = ", ".join(f"{name}=?" for name in values)
            self._conn.execute(
                f"UPDATE research_runs SET {assignments} WHERE id=?",
                (*values.values(), run_id),
            )

        self._write(work)

    def update_research_step(
        self,
        run_id: str,
        name: str,
        status: str,
        detail: dict | None = None,
    ) -> None:
        def work() -> None:
            started = datetime.now().isoformat(timespec="seconds") if status == "running" else None
            finished = (
                datetime.now().isoformat(timespec="seconds")
                if status in {"succeeded", "failed", "cancelled", "skipped"}
                else None
            )
            self._conn.execute(
                """UPDATE research_run_steps
                   SET status=?,
                       detail_json=COALESCE(?, detail_json),
                       started_at=COALESCE(?, started_at),
                       finished_at=COALESCE(?, finished_at)
                   WHERE run_id=? AND name=?""",
                (
                    status,
                    json.dumps(detail, default=str) if detail is not None else None,
                    started,
                    finished,
                    run_id,
                    name,
                ),
            )

        self._write(work)

    def get_research_run(self, run_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM research_runs WHERE id=?",
            (run_id,),
        ).fetchone()
        if row is None:
            return None
        steps = self._conn.execute(
            """SELECT * FROM research_run_steps
               WHERE run_id=? ORDER BY position""",
            (run_id,),
        ).fetchall()
        return self._research_run_dict(row, steps)

    def list_research_runs(self, limit: int = 50) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM research_runs ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [
            self._research_run_dict(
                row,
                self._conn.execute(
                    """SELECT * FROM research_run_steps
                       WHERE run_id=? ORDER BY position""",
                    (row["id"],),
                ).fetchall(),
            )
            for row in rows
        ]

    def request_research_cancel(self, run_id: str) -> bool:
        changed = False

        def work() -> None:
            nonlocal changed
            cursor = self._conn.execute(
                """UPDATE research_runs SET cancel_requested=1
                   WHERE id=? AND status IN ('queued', 'running')""",
                (run_id,),
            )
            changed = cursor.rowcount > 0

        self._write(work)
        return changed

    def research_cancel_requested(self, run_id: str) -> bool:
        row = self._conn.execute(
            "SELECT cancel_requested FROM research_runs WHERE id=?",
            (run_id,),
        ).fetchone()
        return bool(row and row[0])

    def mark_research_interrupted(self) -> int:
        changed = 0

        def work() -> None:
            nonlocal changed
            cursor = self._conn.execute(
                """UPDATE research_runs
                   SET status='interrupted', finished_at=datetime('now'),
                       error='Service restarted'
                   WHERE status IN ('queued', 'running')"""
            )
            changed = int(cursor.rowcount)

        self._write(work)
        return changed

    @staticmethod
    def _research_run_dict(
        row: sqlite3.Row,
        step_rows: list[sqlite3.Row],
    ) -> dict:
        result = dict(row)
        result["request"] = json.loads(result.pop("request_json"))
        raw_result = result.pop("result_json")
        result["result"] = json.loads(raw_result) if raw_result else None
        result["cancel_requested"] = bool(result["cancel_requested"])
        result["steps"] = []
        for step_row in step_rows:
            step = dict(step_row)
            raw_detail = step.pop("detail_json")
            step["detail"] = json.loads(raw_detail) if raw_detail else None
            result["steps"].append(step)
        return result

    def save_journal(
        self,
        date: str,
        content: str,
        *,
        title: str | None = None,
        strategy_id: str | None = None,
        tags: list[str] | None = None,
    ) -> str:
        journal_id = _uuid()

        def work() -> None:
            self._conn.execute(
                "INSERT INTO journal (id, date, strategy_id, title, content, tags) VALUES (?, ?, ?, ?, ?, ?)",
                (journal_id, date, strategy_id, title, content, json.dumps(tags) if tags else None),
            )

        self._write(work)
        return journal_id

    def stats(self) -> dict[str, int | str]:
        counts: dict[str, int | str] = {"path": str(self.path)}
        for table in (
            "strategies",
            "backtests",
            "backtest_jobs",
            "signals",
            "orders",
            "paper_accounts",
            "paper_positions",
            "paper_fills",
            "research_runs",
            "research_artifacts",
            "journal",
        ):
            counts[table] = int(self._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        counts["checked_at"] = datetime.now().isoformat(timespec="seconds")
        return counts
