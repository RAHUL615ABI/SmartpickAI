
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer


from backend.forecast_engine import (
    calculate_accuracy,
    calculate_replenishment,
    classify_stockout_risk,
    generate_daily_forecast,
)
from backend.route_optimizer import optimize_picking_route


app = FastAPI(
    title="SmartPick AI",
    description="Smart Warehouse Picking System",
    version="4.0"
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://smartpickai-6n0j.netlify.app",
        "http://localhost:5500",
        "http://127.0.0.1:5500",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

DEFAULT_REFILL_QUANTITY = int(
    os.environ.get("SMARTPICK_DEFAULT_REFILL_QUANTITY", "10")
)
if DEFAULT_REFILL_QUANTITY <= 0:
    raise ValueError("SMARTPICK_DEFAULT_REFILL_QUANTITY must be positive")

PASSWORD_HASH_ITERATIONS = 600_000
SESSION_LIFETIME_SECONDS = 12 * 60 * 60
DB_PATH = Path(__file__).resolve().parent / "smartpick.db"
bearer_scheme = HTTPBearer(auto_error=False)
active_sessions: Dict[str, Dict[str, float]] = {}


# --------------------------------------------------
# INITIAL PRODUCT DATA
# --------------------------------------------------

INITIAL_PRODUCTS = [
    ("SKU001", "Amul Milk 1L", "A", 2, 4, 20, "8901262150012"),
    ("SKU002", "Bread", "B", 1, 3, 15, "8901234567890"),
    ("SKU003", "Eggs 6 Pack", "C", 2, 1, 12, "8901234567891"),
    ("SKU004", "Coke 500ml", "D", 1, 2, 25, "8901234567892"),
    ("SKU005", "Potato Chips", "A", 3, 2, 30, "8901234567893"),
]


# --------------------------------------------------
# DATABASE CONNECTION
# --------------------------------------------------

def get_connection():
    connection = sqlite3.connect(DB_PATH, timeout=10)
    connection.row_factory = sqlite3.Row
    return connection


# --------------------------------------------------
# DATABASE INITIALIZATION
# --------------------------------------------------

def initialize_database():
    with get_connection() as connection:

        connection.execute("""
            CREATE TABLE IF NOT EXISTS products (
                sku TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                aisle TEXT NOT NULL,
                rack INTEGER NOT NULL,
                bin INTEGER NOT NULL,
                stock INTEGER NOT NULL CHECK(stock >= 0),
                barcode TEXT UNIQUE NOT NULL,
                minimum_stock INTEGER NOT NULL DEFAULT 5
                    CHECK(minimum_stock >= 0),
                maximum_stock INTEGER
                    CHECK(maximum_stock IS NULL OR maximum_stock > 0)
            )
        """)

        connection.execute("""
            CREATE TABLE IF NOT EXISTS orders (
                order_id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                status TEXT NOT NULL DEFAULT 'PENDING'
            )
        """)

        connection.execute("""
            CREATE TABLE IF NOT EXISTS order_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL,
                sku TEXT NOT NULL,
                product_name TEXT NOT NULL,
                required_quantity INTEGER NOT NULL,
                picked_quantity INTEGER NOT NULL DEFAULT 0,
                aisle TEXT NOT NULL,
                rack INTEGER NOT NULL,
                bin INTEGER NOT NULL,
                FOREIGN KEY (order_id) REFERENCES orders(order_id),
                FOREIGN KEY (sku) REFERENCES products(sku),
                UNIQUE(order_id, sku)
            )
        """)

        product_columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(products)")
        }
        if "minimum_stock" not in product_columns:
            connection.execute(
                "ALTER TABLE products ADD COLUMN minimum_stock INTEGER NOT NULL DEFAULT 5 CHECK(minimum_stock >= 0)"
            )
        if "maximum_stock" not in product_columns:
            connection.execute(
                "ALTER TABLE products ADD COLUMN maximum_stock INTEGER CHECK(maximum_stock IS NULL OR maximum_stock > 0)"
            )

        connection.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL COLLATE NOCASE UNIQUE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('admin', 'picker', 'stock_filler')),
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)

        connection.execute("""
            CREATE TABLE IF NOT EXISTS replenishment_tasks (
                task_id INTEGER PRIMARY KEY AUTOINCREMENT,
                sku TEXT NOT NULL,
                product_name TEXT NOT NULL,
                expected_barcode TEXT NOT NULL,
                aisle TEXT NOT NULL,
                rack INTEGER NOT NULL,
                bin INTEGER NOT NULL,
                current_stock INTEGER NOT NULL,
                suggested_quantity INTEGER NOT NULL CHECK(suggested_quantity > 0),
                actual_quantity INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'PENDING'
                    CHECK(status IN ('PENDING', 'IN_PROGRESS', 'COMPLETED')),
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                assigned_user_id INTEGER,
                completed_at TEXT,
                operation_applied INTEGER NOT NULL DEFAULT 0
                    CHECK(operation_applied IN (0, 1)),
                source TEXT NOT NULL DEFAULT 'LOW_STOCK',
                forecast_recommendation_id INTEGER,
                FOREIGN KEY (sku) REFERENCES products(sku),
                FOREIGN KEY (assigned_user_id) REFERENCES users(user_id)
            )
        """)

        replenishment_columns = {
            row["name"]
            for row in connection.execute(
                "PRAGMA table_info(replenishment_tasks)"
            )
        }
        if "source" not in replenishment_columns:
            connection.execute(
                "ALTER TABLE replenishment_tasks "
                "ADD COLUMN source TEXT NOT NULL DEFAULT 'LOW_STOCK'"
            )
        if "forecast_recommendation_id" not in replenishment_columns:
            connection.execute(
                "ALTER TABLE replenishment_tasks "
                "ADD COLUMN forecast_recommendation_id INTEGER"
            )

        connection.execute("""
            CREATE TABLE IF NOT EXISTS product_daily_demand (
                sku TEXT NOT NULL,
                demand_date TEXT NOT NULL,
                demand_quantity INTEGER NOT NULL CHECK(demand_quantity >= 0),
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (sku, demand_date),
                FOREIGN KEY (sku) REFERENCES products(sku)
            )
        """)
        connection.execute("""
            CREATE INDEX IF NOT EXISTS idx_product_daily_demand_date
            ON product_daily_demand (demand_date, sku)
        """)

        connection.execute("""
            CREATE TABLE IF NOT EXISTS forecast_metadata (
                metadata_key TEXT PRIMARY KEY,
                metadata_value TEXT NOT NULL
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS forecast_settings (
                settings_id INTEGER PRIMARY KEY CHECK(settings_id = 1),
                minimum_history_days INTEGER NOT NULL DEFAULT 14
                    CHECK(minimum_history_days > 0),
                minimum_demand_days INTEGER NOT NULL DEFAULT 3
                    CHECK(minimum_demand_days > 0),
                weighted_window_days INTEGER NOT NULL DEFAULT 14
                    CHECK(weighted_window_days > 0),
                day_of_week_min_weeks INTEGER NOT NULL DEFAULT 4
                    CHECK(day_of_week_min_weeks > 0),
                forecast_window_days INTEGER NOT NULL DEFAULT 30
                    CHECK(forecast_window_days IN (7, 14, 30)),
                lead_time_days INTEGER NOT NULL DEFAULT 3
                    CHECK(lead_time_days > 0),
                safety_stock_days INTEGER NOT NULL DEFAULT 2
                    CHECK(safety_stock_days >= 0),
                refresh_interval_hours INTEGER NOT NULL DEFAULT 24
                    CHECK(refresh_interval_hours > 0),
                critical_days INTEGER NOT NULL DEFAULT 2
                    CHECK(critical_days > 0),
                high_days INTEGER NOT NULL DEFAULT 5
                    CHECK(high_days > 0),
                medium_days INTEGER NOT NULL DEFAULT 10
                    CHECK(medium_days > 0),
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_by INTEGER,
                FOREIGN KEY (updated_by) REFERENCES users(user_id)
            )
        """)
        connection.execute("""
            INSERT OR IGNORE INTO forecast_settings (settings_id)
            VALUES (1)
        """)

        connection.execute("""
            CREATE TABLE IF NOT EXISTS forecast_runs (
                run_id TEXT PRIMARY KEY,
                generated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                generated_by INTEGER,
                data_through_date TEXT,
                settings_json TEXT NOT NULL,
                FOREIGN KEY (generated_by) REFERENCES users(user_id)
            )
        """)
        connection.execute("""
            CREATE INDEX IF NOT EXISTS idx_forecast_runs_generated
            ON forecast_runs (generated_at DESC)
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS forecast_product_summaries (
                run_id TEXT NOT NULL,
                sku TEXT NOT NULL,
                status TEXT NOT NULL CHECK(
                    status IN ('READY', 'INSUFFICIENT_DATA')
                ),
                history_days INTEGER NOT NULL DEFAULT 0,
                demand_days INTEGER NOT NULL DEFAULT 0,
                forecast_method TEXT,
                confidence_level TEXT,
                confidence_score INTEGER,
                historical_average_daily_demand REAL,
                predicted_daily_demand REAL,
                predicted_7_day REAL,
                predicted_14_day REAL,
                predicted_30_day REAL,
                demand_trend TEXT,
                moving_averages_json TEXT NOT NULL DEFAULT '{}',
                estimated_days_until_stockout REAL,
                stockout_risk TEXT NOT NULL,
                stockout_estimate_message TEXT,
                lead_time_demand INTEGER,
                safety_stock INTEGER,
                reorder_point INTEGER,
                target_stock INTEGER,
                pending_replenishment_quantity INTEGER NOT NULL DEFAULT 0,
                recommended_replenishment_quantity INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (run_id, sku),
                FOREIGN KEY (run_id) REFERENCES forecast_runs(run_id),
                FOREIGN KEY (sku) REFERENCES products(sku)
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS forecast_results (
                result_id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                sku TEXT NOT NULL,
                forecast_date TEXT NOT NULL,
                horizon_day INTEGER NOT NULL CHECK(horizon_day > 0),
                predicted_quantity REAL NOT NULL
                    CHECK(predicted_quantity >= 0),
                UNIQUE (run_id, sku, forecast_date),
                FOREIGN KEY (run_id) REFERENCES forecast_runs(run_id),
                FOREIGN KEY (sku) REFERENCES products(sku)
            )
        """)
        connection.execute("""
            CREATE INDEX IF NOT EXISTS idx_forecast_results_run_sku
            ON forecast_results (run_id, sku, horizon_day)
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS forecast_recommendations (
                recommendation_id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                sku TEXT NOT NULL,
                recommended_quantity INTEGER NOT NULL
                    CHECK(recommended_quantity > 0),
                stockout_risk TEXT NOT NULL,
                estimated_days_until_stockout REAL,
                pending_replenishment_quantity INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'PENDING'
                    CHECK(status IN (
                        'PENDING', 'APPROVED', 'REJECTED', 'SUPERSEDED'
                    )),
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                approved_at TEXT,
                approved_by INTEGER,
                assigned_task_id INTEGER,
                review_note TEXT,
                FOREIGN KEY (run_id) REFERENCES forecast_runs(run_id),
                FOREIGN KEY (sku) REFERENCES products(sku),
                FOREIGN KEY (approved_by) REFERENCES users(user_id),
                FOREIGN KEY (assigned_task_id)
                    REFERENCES replenishment_tasks(task_id)
            )
        """)
        connection.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS
            idx_one_pending_forecast_recommendation_per_sku
            ON forecast_recommendations (sku)
            WHERE status = 'PENDING'
        """)
        connection.execute("""
            CREATE INDEX IF NOT EXISTS idx_forecast_recommendations_status
            ON forecast_recommendations (status, created_at DESC)
        """)
        connection.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS
            idx_replenishment_task_forecast_recommendation
            ON replenishment_tasks (forecast_recommendation_id)
            WHERE forecast_recommendation_id IS NOT NULL
        """)

        connection.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS
            idx_one_active_replenishment_per_sku_bin
            ON replenishment_tasks (sku, bin)
            WHERE status IN ('PENDING', 'IN_PROGRESS')
        """)
        connection.execute("""
            CREATE INDEX IF NOT EXISTS idx_replenishment_status
            ON replenishment_tasks (status, created_at)
        """)

        count = connection.execute(
            "SELECT COUNT(*) FROM products"
        ).fetchone()[0]

        if count == 0:
            connection.executemany("""
                INSERT INTO products
                (sku, name, aisle, rack, bin, stock, barcode)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, INITIAL_PRODUCTS)


initialize_database()


# --------------------------------------------------
# HELPER FUNCTIONS
# --------------------------------------------------

def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    password_hash = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, PASSWORD_HASH_ITERATIONS
    )
    return "pbkdf2_sha256${}${}${}".format(
        PASSWORD_HASH_ITERATIONS,
        salt.hex(),
        password_hash.hex()
    )


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        algorithm, iterations, salt_hex, hash_hex = stored_hash.split("$")
        if algorithm != "pbkdf2_sha256":
            return False
        expected_hash = bytes.fromhex(hash_hex)
        actual_hash = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            bytes.fromhex(salt_hex),
            int(iterations)
        )
        return hmac.compare_digest(actual_hash, expected_hash)
    except (ValueError, TypeError):
        return False


def public_user(user: sqlite3.Row) -> dict:
    return {
        "user_id": user["user_id"],
        "username": user["username"],
        "role": user["role"]
    }


def create_session(user: sqlite3.Row) -> dict:
    token = secrets.token_urlsafe(32)
    active_sessions[token] = {
        "user_id": user["user_id"],
        "expires_at": time.time() + SESSION_LIFETIME_SECONDS
    }
    return {"access_token": token, "token_type": "bearer", "user": public_user(user)}


def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme)
) -> dict:
    if credentials is None:
        raise HTTPException(
            status_code=401,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"}
        )

    session = active_sessions.get(credentials.credentials)
    if session is None or session["expires_at"] <= time.time():
        active_sessions.pop(credentials.credentials, None)
        raise HTTPException(
            status_code=401,
            detail="Session expired or invalid",
            headers={"WWW-Authenticate": "Bearer"}
        )

    with get_connection() as connection:
        user = connection.execute(
            "SELECT user_id, username, role FROM users WHERE user_id = ?",
            (session["user_id"],)
        ).fetchone()

    if user is None:
        active_sessions.pop(credentials.credentials, None)
        raise HTTPException(status_code=401, detail="Account no longer exists")
    return dict(user)


def require_roles(*allowed_roles: str):
    def role_dependency(user: dict = Depends(get_current_user)) -> dict:
        if user["role"] not in allowed_roles:
            raise HTTPException(status_code=403, detail="Insufficient permissions")
        return user
    return role_dependency


def assign_stock_filler(connection: sqlite3.Connection) -> Optional[int]:
    return_value = connection.execute("""
        SELECT u.user_id
        FROM users u
        LEFT JOIN replenishment_tasks t
            ON t.assigned_user_id = u.user_id
            AND t.status IN ('PENDING', 'IN_PROGRESS')
        WHERE u.role = 'stock_filler'
        GROUP BY u.user_id
        ORDER BY COUNT(t.task_id), u.user_id
        LIMIT 1
    """).fetchone()
    return return_value["user_id"] if return_value else None


def create_replenishment_tasks(connection: sqlite3.Connection) -> None:
    unassigned_tasks = connection.execute("""
        SELECT task_id FROM replenishment_tasks
        WHERE assigned_user_id IS NULL AND status = 'PENDING'
        ORDER BY created_at, task_id
    """).fetchall()
    for task in unassigned_tasks:
        assigned_user_id = assign_stock_filler(connection)
        if assigned_user_id is None:
            break
        connection.execute("""
            UPDATE replenishment_tasks
            SET assigned_user_id = ?
            WHERE task_id = ? AND assigned_user_id IS NULL
        """, (assigned_user_id, task["task_id"]))

    products = connection.execute("""
        SELECT sku, name, barcode, aisle, rack, bin, stock,
               minimum_stock, maximum_stock
        FROM products
        WHERE stock < minimum_stock
        ORDER BY sku
    """).fetchall()

    for product in products:
        target_stock = product["maximum_stock"]
        suggested_quantity = (
            target_stock - product["stock"]
            if target_stock is not None and target_stock > product["stock"]
            else DEFAULT_REFILL_QUANTITY
        )
        assigned_user_id = assign_stock_filler(connection)
        connection.execute("""
            INSERT INTO replenishment_tasks
                (sku, product_name, expected_barcode, aisle, rack, bin,
                 current_stock, suggested_quantity, assigned_user_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (sku, bin)
                WHERE status IN ('PENDING', 'IN_PROGRESS')
            DO NOTHING
        """, (
            product["sku"],
            product["name"],
            product["barcode"],
            product["aisle"],
            product["rack"],
            product["bin"],
            product["stock"],
            suggested_quantity,
            assigned_user_id
        ))


def can_access_task(task: sqlite3.Row, user: dict) -> bool:
    return (
        user["role"] == "admin"
        or task["assigned_user_id"] is None
        or task["assigned_user_id"] == user["user_id"]
    )


def get_all_products():
    with get_connection() as connection:
        rows = connection.execute(
            "SELECT * FROM products ORDER BY sku"
        ).fetchall()

    return {row["sku"]: dict(row) for row in rows}


def calculate_order_status(connection, order_id):
    row = connection.execute("""
        SELECT
            SUM(required_quantity) AS required,
            SUM(picked_quantity) AS picked
        FROM order_items
        WHERE order_id = ?
    """, (order_id,)).fetchone()

    required = row["required"] or 0
    picked = row["picked"] or 0

    if picked == required:
        status = "COMPLETED"
    elif picked > 0:
        status = "PARTIALLY PICKED"
    else:
        status = "PENDING"

    connection.execute(
        "UPDATE orders SET status = ? WHERE order_id = ?",
        (status, order_id)
    )

    return status


def get_order_details(order_id):
    with get_connection() as connection:

        order = connection.execute(
            "SELECT * FROM orders WHERE order_id = ?",
            (order_id,)
        ).fetchone()

        if order is None:
            return None

        items = connection.execute("""
            SELECT sku, product_name, required_quantity,
                   picked_quantity, aisle, rack, bin
            FROM order_items
            WHERE order_id = ?
            ORDER BY id
        """, (order_id,)).fetchall()

    result = dict(order)
    result["items"] = [dict(item) for item in items]
    result["total_required"] = sum(
        item["required_quantity"] for item in result["items"]
    )
    result["total_picked"] = sum(
        item["picked_quantity"] for item in result["items"]
    )

    return result


def rebuild_completed_order_demand(connection: sqlite3.Connection) -> int:
    connection.execute("DELETE FROM product_daily_demand")
    cursor = connection.execute("""
        INSERT INTO product_daily_demand
            (sku, demand_date, demand_quantity)
        SELECT oi.sku, date(o.created_at), SUM(oi.picked_quantity)
        FROM orders o
        JOIN order_items oi ON oi.order_id = o.order_id
        WHERE o.status = 'COMPLETED'
            AND oi.picked_quantity > 0
        GROUP BY oi.sku, date(o.created_at)
        HAVING SUM(oi.picked_quantity) > 0
    """)
    return cursor.rowcount


def sync_completed_order_demand(
    connection: sqlite3.Connection,
    order_id: int,
) -> None:
    order = connection.execute("""
        SELECT date(created_at) AS demand_date
        FROM orders
        WHERE order_id = ?
    """, (order_id,)).fetchone()
    if order is None or order["demand_date"] is None:
        return

    skus = connection.execute("""
        SELECT DISTINCT sku
        FROM order_items
        WHERE order_id = ?
    """, (order_id,)).fetchall()
    for row in skus:
        demand = connection.execute("""
            SELECT COALESCE(SUM(oi.picked_quantity), 0) AS quantity
            FROM orders o
            JOIN order_items oi ON oi.order_id = o.order_id
            WHERE o.status = 'COMPLETED'
                AND date(o.created_at) = ?
                AND oi.sku = ?
        """, (order["demand_date"], row["sku"])).fetchone()["quantity"]
        if demand:
            connection.execute("""
                INSERT INTO product_daily_demand
                    (sku, demand_date, demand_quantity, updated_at)
                VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT (sku, demand_date)
                DO UPDATE SET
                    demand_quantity = excluded.demand_quantity,
                    updated_at = CURRENT_TIMESTAMP
            """, (row["sku"], order["demand_date"], demand))
        else:
            connection.execute("""
                DELETE FROM product_daily_demand
                WHERE sku = ? AND demand_date = ?
            """, (row["sku"], order["demand_date"]))


@app.on_event("startup")
def initialize_forecast_history() -> None:
    with get_connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        initialized = connection.execute("""
            SELECT 1
            FROM forecast_metadata
            WHERE metadata_key = 'completed_order_demand_backfill_v1'
        """).fetchone()
        if initialized is None:
            rebuild_completed_order_demand(connection)
            connection.execute("""
                INSERT INTO forecast_metadata (metadata_key, metadata_value)
                VALUES ('completed_order_demand_backfill_v1', CURRENT_TIMESTAMP)
            """)


# --------------------------------------------------
# DATA MODELS
# --------------------------------------------------

class OrderItem(BaseModel):
    sku: str
    quantity: int = Field(gt=0)


class CustomerOrder(BaseModel):
    items: List[OrderItem]


class BarcodeScan(BaseModel):
    barcode: str


class PickRequest(BaseModel):
    order_id: int = Field(gt=0)
    sku: str
    quantity: int = Field(default=1, gt=0)


class RestockRequest(BaseModel):
    sku: str
    quantity: int = Field(gt=0)


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=32)
    password: str = Field(min_length=1, max_length=128)


class SetupRequest(BaseModel):
    username: str = Field(min_length=3, max_length=32)
    password: str = Field(min_length=12, max_length=128)


class CreateUserRequest(BaseModel):
    username: str = Field(min_length=3, max_length=32)
    password: str = Field(min_length=12, max_length=128)
    role: str


class UpdateUserRequest(BaseModel):
    username: Optional[str] = Field(default=None, min_length=3, max_length=32)
    password: Optional[str] = Field(default=None, min_length=12, max_length=128)
    role: Optional[str] = None


class RefillRequest(BaseModel):
    barcode: str = Field(min_length=1, max_length=128)
    quantity: int = Field(gt=0, strict=True)


class ForecastSettingsUpdate(BaseModel):
    minimum_history_days: int = Field(gt=0, le=90)
    minimum_demand_days: int = Field(gt=0, le=90)
    weighted_window_days: int = Field(gt=0, le=90)
    day_of_week_min_weeks: int = Field(gt=0, le=52)
    forecast_window_days: int = Field(ge=7, le=30)
    lead_time_days: int = Field(gt=0, le=90)
    safety_stock_days: int = Field(ge=0, le=90)
    refresh_interval_hours: int = Field(gt=0, le=168)
    critical_days: int = Field(gt=0, le=365)
    high_days: int = Field(gt=0, le=365)
    medium_days: int = Field(gt=0, le=365)


class ForecastRecommendationReview(BaseModel):
    review_note: Optional[str] = Field(default=None, max_length=500)


def get_forecast_settings(connection: sqlite3.Connection) -> dict:
    row = connection.execute("""
        SELECT minimum_history_days, minimum_demand_days,
               weighted_window_days, day_of_week_min_weeks,
               forecast_window_days, lead_time_days, safety_stock_days,
               refresh_interval_hours, critical_days, high_days, medium_days,
               updated_at
        FROM forecast_settings
        WHERE settings_id = 1
    """).fetchone()
    return dict(row)


def get_latest_forecast_run(connection: sqlite3.Connection) -> Optional[dict]:
    row = connection.execute("""
        SELECT r.run_id, r.generated_at, r.generated_by,
               r.data_through_date, u.username AS generated_by_username
        FROM forecast_runs r
        LEFT JOIN users u ON u.user_id = r.generated_by
        ORDER BY r.generated_at DESC, r.run_id DESC
        LIMIT 1
    """).fetchone()
    return dict(row) if row else None


def get_forecast_accuracy(
    connection: sqlite3.Connection,
    sku: Optional[str] = None,
) -> dict:
    query = """
        SELECT r.sku, r.forecast_date, r.predicted_quantity
        FROM forecast_results r
        JOIN forecast_runs f ON f.run_id = r.run_id
        WHERE r.horizon_day = 1
            AND date(r.forecast_date) < date('now', 'localtime')
            AND date(f.generated_at) < date(r.forecast_date)
            AND date(r.forecast_date) >= date('now', '-90 day', 'localtime')
    """
    parameters: tuple = ()
    if sku is not None:
        query += " AND r.sku = ?"
        parameters = (sku,)
    query += """
        ORDER BY r.sku, r.forecast_date, f.generated_at DESC, f.run_id DESC
    """
    forecast_rows = connection.execute(query, parameters).fetchall()
    seen_dates = set()
    predictions = []
    actuals = []
    totals_by_date = {}
    for row in forecast_rows:
        key = (row["sku"], row["forecast_date"])
        if key in seen_dates:
            continue
        seen_dates.add(key)
        actual = connection.execute("""
            SELECT COALESCE(demand_quantity, 0)
            FROM product_daily_demand
            WHERE sku = ? AND demand_date = ?
        """, key).fetchone()
        predicted_quantity = float(row["predicted_quantity"])
        actual_quantity = float(actual[0]) if actual else 0.0
        if sku is None:
            totals = totals_by_date.setdefault(
                row["forecast_date"], [0.0, 0.0]
            )
            totals[0] += predicted_quantity
            totals[1] += actual_quantity
        else:
            predictions.append(predicted_quantity)
            actuals.append(actual_quantity)
    if sku is None:
        for forecast_date in sorted(totals_by_date):
            predictions.append(totals_by_date[forecast_date][0])
            actuals.append(totals_by_date[forecast_date][1])
    return calculate_accuracy(predictions, actuals)


def generate_forecast_run(
    connection: sqlite3.Connection,
    generated_by: Optional[int],
) -> dict:
    settings = get_forecast_settings(connection)
    today = date.today()
    earliest_row = connection.execute("""
        SELECT MIN(demand_date) AS earliest_date
        FROM product_daily_demand
    """).fetchone()
    earliest_date = (
        date.fromisoformat(earliest_row["earliest_date"])
        if earliest_row["earliest_date"]
        else today
    )
    history_start = max(earliest_date, today - timedelta(days=89))
    data_rows = connection.execute("""
        SELECT sku, demand_date, demand_quantity
        FROM product_daily_demand
        WHERE demand_date BETWEEN ? AND ?
    """, (history_start.isoformat(), today.isoformat())).fetchall()
    demand_by_sku = {}
    for row in data_rows:
        demand_by_sku.setdefault(row["sku"], {})[
            date.fromisoformat(row["demand_date"])
        ] = row["demand_quantity"]

    run_id = uuid.uuid4().hex
    connection.execute("""
        INSERT INTO forecast_runs
            (run_id, generated_by, data_through_date, settings_json)
        VALUES (?, ?, ?, ?)
    """, (
        run_id,
        generated_by,
        today.isoformat(),
        json.dumps(settings, sort_keys=True),
    ))
    connection.execute("""
        UPDATE forecast_recommendations
        SET status = 'SUPERSEDED'
        WHERE status = 'PENDING'
    """)

    products = connection.execute("""
        SELECT sku, name, barcode, aisle, rack, bin, stock, maximum_stock
        FROM products
        ORDER BY sku
    """).fetchall()
    for product in products:
        sku = product["sku"]
        sku_demand = demand_by_sku.get(sku, {})
        history = [
            (
                history_start + timedelta(days=offset),
                float(sku_demand.get(history_start + timedelta(days=offset), 0)),
            )
            for offset in range((today - history_start).days + 1)
        ]
        forecast = generate_daily_forecast(
            history,
            today + timedelta(days=1),
            horizon_days=30,
            minimum_history_days=settings["minimum_history_days"],
            minimum_demand_days=settings["minimum_demand_days"],
            weighted_window_days=settings["weighted_window_days"],
            day_of_week_min_weeks=settings["day_of_week_min_weeks"],
        )
        pending_row = connection.execute("""
            SELECT COALESCE(SUM(suggested_quantity), 0) AS quantity
            FROM replenishment_tasks
            WHERE sku = ? AND status IN ('PENDING', 'IN_PROGRESS')
        """, (sku,)).fetchone()
        pending_quantity = int(pending_row["quantity"])
        sufficient_data = forecast["status"] == "READY"
        risk = classify_stockout_risk(
            product["stock"],
            forecast["predicted_daily_demand"],
            sufficient_data,
            critical_days=settings["critical_days"],
            high_days=settings["high_days"],
            medium_days=settings["medium_days"],
        )
        replenishment = calculate_replenishment(
            [
                point["predicted_quantity"]
                for point in forecast["daily_predictions"]
            ],
            current_stock=product["stock"],
            pending_replenishment_quantity=pending_quantity,
            lead_time_days=settings["lead_time_days"],
            safety_stock_days=settings["safety_stock_days"],
            forecast_window_days=settings["forecast_window_days"],
            maximum_stock=product["maximum_stock"],
        )
        predicted_demand = forecast["predicted_demand"]
        connection.execute("""
            INSERT INTO forecast_product_summaries (
                run_id, sku, status, history_days, demand_days,
                forecast_method, confidence_level, confidence_score,
                historical_average_daily_demand, predicted_daily_demand,
                predicted_7_day, predicted_14_day, predicted_30_day,
                demand_trend, moving_averages_json,
                estimated_days_until_stockout, stockout_risk,
                stockout_estimate_message, lead_time_demand, safety_stock,
                reorder_point, target_stock,
                pending_replenishment_quantity,
                recommended_replenishment_quantity
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?
            )
        """, (
            run_id,
            sku,
            forecast["status"],
            forecast["history_days"],
            forecast["demand_days"],
            forecast["forecast_method"],
            forecast["confidence_level"],
            forecast["confidence_score"],
            forecast["historical_average_daily_demand"],
            forecast["predicted_daily_demand"],
            predicted_demand.get("7"),
            predicted_demand.get("14"),
            predicted_demand.get("30"),
            forecast["demand_trend"],
            json.dumps(forecast["moving_averages"], sort_keys=True),
            risk["estimated_days_until_stockout"],
            risk["stockout_risk"],
            risk["stockout_estimate_message"],
            replenishment["lead_time_demand"],
            replenishment["safety_stock"],
            replenishment["reorder_point"],
            replenishment["target_stock"],
            pending_quantity,
            replenishment["recommended_replenishment_quantity"],
        ))
        if sufficient_data:
            connection.executemany("""
                INSERT INTO forecast_results (
                    run_id, sku, forecast_date, horizon_day,
                    predicted_quantity
                ) VALUES (?, ?, ?, ?, ?)
            """, [
                (
                    run_id,
                    sku,
                    point["forecast_date"],
                    point["horizon_day"],
                    point["predicted_quantity"],
                )
                for point in forecast["daily_predictions"]
            ])
            recommended_quantity = (
                replenishment["recommended_replenishment_quantity"]
            )
            if recommended_quantity > 0:
                connection.execute("""
                    INSERT INTO forecast_recommendations (
                        run_id, sku, recommended_quantity, stockout_risk,
                        estimated_days_until_stockout,
                        pending_replenishment_quantity
                    ) VALUES (?, ?, ?, ?, ?, ?)
                """, (
                    run_id,
                    sku,
                    recommended_quantity,
                    risk["stockout_risk"],
                    risk["estimated_days_until_stockout"],
                    pending_quantity,
                ))

    return {
        "run_id": run_id,
        "generated": True,
        "data_through_date": today.isoformat(),
        "products_analyzed": len(products),
        "products_with_sufficient_data": connection.execute("""
            SELECT COUNT(*) FROM forecast_product_summaries
            WHERE run_id = ? AND status = 'READY'
        """, (run_id,)).fetchone()[0],
        "recommendations_created": connection.execute("""
            SELECT COUNT(*) FROM forecast_recommendations
            WHERE run_id = ? AND status = 'PENDING'
        """, (run_id,)).fetchone()[0],
    }


def get_pending_forecast_recommendations(
    connection: sqlite3.Connection,
) -> List[dict]:
    rows = connection.execute("""
        SELECT r.recommendation_id, r.run_id, r.sku,
               r.recommended_quantity, r.stockout_risk,
               r.estimated_days_until_stockout,
               r.pending_replenishment_quantity, r.status, r.created_at,
               p.name AS product_name, p.barcode, p.aisle, p.rack, p.bin,
               p.stock AS current_stock, p.maximum_stock,
               (SELECT t.task_id
                FROM replenishment_tasks t
                WHERE t.sku = r.sku
                    AND t.status IN ('PENDING', 'IN_PROGRESS')
                ORDER BY t.created_at, t.task_id
                LIMIT 1) AS active_task_id
        FROM forecast_recommendations r
        JOIN products p ON p.sku = r.sku
        WHERE r.status = 'PENDING'
        ORDER BY CASE r.stockout_risk
            WHEN 'CRITICAL' THEN 0
            WHEN 'HIGH' THEN 1
            WHEN 'MEDIUM' THEN 2
            ELSE 3 END,
            r.created_at, r.recommendation_id
    """).fetchall()
    return [dict(row) for row in rows]


def get_forecast_product_rows(
    connection: sqlite3.Connection,
    run_id: Optional[str],
) -> List[dict]:
    rows = connection.execute("""
        SELECT p.sku, p.name, p.barcode, p.aisle, p.rack, p.bin,
               p.stock AS current_stock, p.minimum_stock, p.maximum_stock,
               s.status AS forecast_status, s.history_days, s.demand_days,
               s.forecast_method, s.confidence_level, s.confidence_score,
               s.historical_average_daily_demand,
               s.predicted_daily_demand, s.predicted_7_day,
               s.predicted_14_day, s.predicted_30_day, s.demand_trend,
               s.moving_averages_json, s.estimated_days_until_stockout,
               s.stockout_risk, s.stockout_estimate_message,
               s.lead_time_demand, s.safety_stock, s.reorder_point,
               s.target_stock, s.pending_replenishment_quantity,
               s.recommended_replenishment_quantity,
               r.recommendation_id,
               (SELECT t.task_id
                FROM replenishment_tasks t
                WHERE t.sku = p.sku
                    AND t.status IN ('PENDING', 'IN_PROGRESS')
                ORDER BY t.created_at, t.task_id
                LIMIT 1) AS active_task_id
        FROM products p
        LEFT JOIN forecast_product_summaries s
            ON s.sku = p.sku AND s.run_id = ?
        LEFT JOIN forecast_recommendations r
            ON r.sku = p.sku AND r.status = 'PENDING'
        ORDER BY p.name COLLATE NOCASE, p.sku
    """, (run_id,)).fetchall()
    products = []
    for row in rows:
        item = dict(row)
        item["forecast_status"] = item["forecast_status"] or (
            "NOT_GENERATED" if run_id is None else "INSUFFICIENT_DATA"
        )
        item["stockout_risk"] = (
            item["stockout_risk"] or "NO DEMAND DATA"
        )
        item["moving_averages"] = json.loads(
            item.pop("moving_averages_json") or "{}"
        )
        item["accuracy"] = get_forecast_accuracy(connection, item["sku"])
        products.append(item)
    return products


def build_forecast_dashboard(connection: sqlite3.Connection) -> dict:
    latest_run = get_latest_forecast_run(connection)
    run_id = latest_run["run_id"] if latest_run else None
    products = get_forecast_product_rows(connection, run_id)
    recommendations = get_pending_forecast_recommendations(connection)
    ready_products = [
        item for item in products if item["forecast_status"] == "READY"
    ]
    return {
        "latest_run": latest_run,
        "settings": get_forecast_settings(connection),
        "summary": {
            "products_analyzed": len(products),
            "products_with_sufficient_data": len(ready_products),
            "products_without_sufficient_data": (
                len(products) - len(ready_products)
            ),
            "products_increasing_demand": sum(
                item["demand_trend"] == "INCREASING"
                for item in ready_products
            ),
            "products_at_stockout_risk": sum(
                item["stockout_risk"] in ("CRITICAL", "HIGH", "MEDIUM")
                for item in ready_products
            ),
            "pending_recommendations": len(recommendations),
            "average_confidence_score": (
                round(sum(
                    item["confidence_score"] for item in ready_products
                ) / len(ready_products), 1)
                if ready_products else None
            ),
            "accuracy": get_forecast_accuracy(connection),
        },
        "products": products,
        "recommendations": recommendations,
        "demand_definition": (
            "Units picked for orders marked COMPLETED, grouped by the "
            "order's created date. Today's demand is cumulative so far."
        ),
    }


def get_product_forecast_detail(
    connection: sqlite3.Connection,
    sku: str,
) -> Optional[dict]:
    product = connection.execute(
        "SELECT sku FROM products WHERE sku = ?", (sku,)
    ).fetchone()
    if product is None:
        return None

    latest_run = get_latest_forecast_run(connection)
    products = get_forecast_product_rows(
        connection,
        latest_run["run_id"] if latest_run else None,
    )
    product_forecast = next(
        item for item in products if item["sku"] == sku
    )
    today = date.today()
    earliest_row = connection.execute("""
        SELECT MIN(demand_date) AS earliest_date
        FROM product_daily_demand
    """).fetchone()
    demand_history = []
    if earliest_row["earliest_date"]:
        history_start = max(
            date.fromisoformat(earliest_row["earliest_date"]),
            today - timedelta(days=89),
        )
        history_rows = connection.execute("""
            SELECT demand_date, demand_quantity
            FROM product_daily_demand
            WHERE sku = ? AND demand_date BETWEEN ? AND ?
            ORDER BY demand_date
        """, (sku, history_start.isoformat(), today.isoformat())).fetchall()
        demand_by_date = {
            date.fromisoformat(row["demand_date"]): row["demand_quantity"]
            for row in history_rows
        }
        demand_history = [
            {
                "date": (history_start + timedelta(days=offset)).isoformat(),
                "actual_demand": demand_by_date.get(
                    history_start + timedelta(days=offset), 0
                ),
            }
            for offset in range((today - history_start).days + 1)
        ]
    forecast_rows = []
    if latest_run:
        forecast_rows = connection.execute("""
            SELECT forecast_date, horizon_day, predicted_quantity
            FROM forecast_results
            WHERE run_id = ? AND sku = ?
            ORDER BY forecast_date
        """, (latest_run["run_id"], sku)).fetchall()
    return {
        "latest_run": latest_run,
        "product": product_forecast,
        "demand_history": demand_history,
        "daily_forecast": [
            {
                "date": row["forecast_date"],
                "horizon_day": row["horizon_day"],
                "predicted_demand": row["predicted_quantity"],
            }
            for row in forecast_rows
        ],
    }


# --------------------------------------------------
# HOME
# --------------------------------------------------

@app.get("/")
def home():
    return {
        "message": "Welcome to SmartPick AI!",
        "status": "System running",
        "database": "SQLite connected",
        "version": "4.0"
    }


# --------------------------------------------------
# HEALTH CHECK
# --------------------------------------------------

@app.get("/health")
def health():
    return {"status": "healthy"}


# --------------------------------------------------
# AUTHENTICATION AND USER MANAGEMENT
# --------------------------------------------------

@app.get("/auth/status")
def auth_status():
    with get_connection() as connection:
        count = connection.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    return {"setup_required": count == 0}


@app.post("/auth/setup")
def setup_admin(request: SetupRequest):
    username = request.username.strip()
    if not username:
        raise HTTPException(status_code=400, detail="Username cannot be blank")
    password_hash = hash_password(request.password)

    with get_connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        count = connection.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        if count:
            raise HTTPException(status_code=409, detail="Initial setup is already complete")
        cursor = connection.execute("""
            INSERT INTO users (username, password_hash, role)
            VALUES (?, ?, 'admin')
        """, (username, password_hash))
        user = connection.execute(
            "SELECT user_id, username, role FROM users WHERE user_id = ?",
            (cursor.lastrowid,)
        ).fetchone()
    return create_session(user)


@app.post("/auth/login")
def login(request: LoginRequest):
    with get_connection() as connection:
        user = connection.execute(
            "SELECT * FROM users WHERE username = ? COLLATE NOCASE",
            (request.username.strip(),)
        ).fetchone()
    if user is None or not verify_password(request.password, user["password_hash"]):
        raise HTTPException(status_code=401, detail="Invalid username or password")
    return create_session(user)


@app.get("/auth/me")
def get_me(user: dict = Depends(get_current_user)):
    return user


@app.post("/auth/logout")
def logout(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme),
    user: dict = Depends(get_current_user)
):
    del user
    if credentials:
        active_sessions.pop(credentials.credentials, None)
    return {"success": True}


@app.get("/users")
def get_users(user: dict = Depends(require_roles("admin"))):
    del user
    with get_connection() as connection:
        rows = connection.execute("""
            SELECT user_id, username, role, created_at
            FROM users
            ORDER BY user_id
        """).fetchall()
    return {"users": [dict(row) for row in rows]}


@app.post("/users")
def create_user(
    request: CreateUserRequest,
    user: dict = Depends(require_roles("admin"))
):
    del user
    username = request.username.strip()
    if not username:
        raise HTTPException(status_code=400, detail="Username cannot be blank")
    if request.role not in {"admin", "picker", "stock_filler"}:
        raise HTTPException(status_code=400, detail="Unsupported user role")
    try:
        with get_connection() as connection:
            cursor = connection.execute("""
                INSERT INTO users (username, password_hash, role)
                VALUES (?, ?, ?)
            """, (username, hash_password(request.password), request.role))
            created = connection.execute("""
                SELECT user_id, username, role, created_at
                FROM users WHERE user_id = ?
            """, (cursor.lastrowid,)).fetchone()
    except sqlite3.IntegrityError as error:
        if "users.username" in str(error).lower() or "unique" in str(error).lower():
            raise HTTPException(status_code=409, detail="Username already exists")
        raise
    return dict(created)


@app.put("/users/{user_id}")
def update_user(
    user_id: int,
    request: UpdateUserRequest,
    user: dict = Depends(require_roles("admin"))
):
    if user_id <= 0:
        raise HTTPException(status_code=404, detail="User not found")
    if request.username is None and request.role is None and request.password is None:
        raise HTTPException(status_code=400, detail="No user changes were provided")

    username = request.username.strip() if request.username is not None else None
    if request.username is not None and not username:
        raise HTTPException(status_code=400, detail="Username cannot be blank")
    if request.role is not None and request.role not in {
        "admin", "picker", "stock_filler"
    }:
        raise HTTPException(status_code=400, detail="Unsupported user role")
    if user_id == user["user_id"] and request.role not in (None, "admin"):
        raise HTTPException(status_code=400, detail="You cannot change your own admin role")

    updates = []
    values = []
    if username is not None:
        updates.append("username = ?")
        values.append(username)
    if request.role is not None:
        updates.append("role = ?")
        values.append(request.role)
    if request.password is not None:
        updates.append("password_hash = ?")
        values.append(hash_password(request.password))

    try:
        with get_connection() as connection:
            target = connection.execute(
                "SELECT user_id, username, role FROM users WHERE user_id = ?",
                (user_id,)
            ).fetchone()
            if target is None:
                raise HTTPException(status_code=404, detail="User not found")
            if target["role"] == "admin" and request.role not in (None, "admin"):
                admin_count = connection.execute(
                    "SELECT COUNT(*) FROM users WHERE role = 'admin'"
                ).fetchone()[0]
                if admin_count <= 1:
                    raise HTTPException(
                        status_code=409,
                        detail="At least one admin account must remain"
                    )

            values.append(user_id)
            connection.execute(
                f"UPDATE users SET {', '.join(updates)} WHERE user_id = ?",
                values
            )
            updated = connection.execute("""
                SELECT user_id, username, role, created_at
                FROM users WHERE user_id = ?
            """, (user_id,)).fetchone()
    except sqlite3.IntegrityError as error:
        if "users.username" in str(error).lower() or "unique" in str(error).lower():
            raise HTTPException(status_code=409, detail="Username already exists")
        raise

    if request.password is not None:
        for token, session in list(active_sessions.items()):
            if session["user_id"] == user_id:
                active_sessions.pop(token, None)

    return dict(updated)


# --------------------------------------------------
# GET ALL PRODUCTS
# --------------------------------------------------

@app.get("/products")
def get_products(user: dict = Depends(require_roles("admin", "picker"))):
    del user
    return get_all_products()


# --------------------------------------------------
# INVENTORY
# --------------------------------------------------

@app.get("/inventory")
def get_inventory(user: dict = Depends(require_roles("admin"))):
    del user
    with get_connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        create_replenishment_tasks(connection)
        products = connection.execute(
            "SELECT * FROM products ORDER BY sku"
        ).fetchall()
    inventory = []

    for product in products:
        stock = product["stock"]

        inventory.append({
            "sku": product["sku"],
            "name": product["name"],
            "stock": stock,
            "aisle": product["aisle"],
            "rack": product["rack"],
            "bin": product["bin"],
            "barcode": product["barcode"],
            "minimum_stock": product["minimum_stock"],
            "maximum_stock": product["maximum_stock"],
            "status": (
                "LOW STOCK"
                if stock < product["minimum_stock"]
                else "IN STOCK"
            )
        })

    return {
        "total_products": len(inventory),
        "inventory": inventory
    }


# --------------------------------------------------
# LOW STOCK ALERTS
# --------------------------------------------------

@app.get("/low-stock")
def get_low_stock(user: dict = Depends(require_roles("admin"))):
    del user
    with get_connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        create_replenishment_tasks(connection)
        products = connection.execute("""
            SELECT sku, name, stock, minimum_stock
            FROM products ORDER BY sku
        """).fetchall()

    alerts = [
        {
            "sku": product["sku"],
            "name": product["name"],
            "stock": product["stock"],
            "message": "Stock is running low!"
        }
        for product in products
        if product["stock"] < product["minimum_stock"]
    ]

    return {
        "low_stock_count": len(alerts),
        "alerts": alerts
    }


# --------------------------------------------------
# BARCODE SCANNING
# Scanning identifies a product only.
# It does not reduce inventory.
# --------------------------------------------------

@app.post("/scan")
def scan_barcode(
    scan: BarcodeScan,
    user: dict = Depends(require_roles("picker"))
):
    del user

    with get_connection() as connection:
        row = connection.execute(
            "SELECT * FROM products WHERE barcode = ?",
            (scan.barcode,)
        ).fetchone()

    if row is None:
        raise HTTPException(
            status_code=404,
            detail="Barcode not recognized"
        )

    product = dict(row)

    return {
        "success": True,
        "message": "Product identified successfully",
        "sku": product["sku"],
        "product": product["name"],
        "barcode": product["barcode"],
        "aisle": product["aisle"],
        "rack": product["rack"],
        "bin": product["bin"],
        "stock": product["stock"]
    }


# --------------------------------------------------
# CREATE CUSTOMER ORDER
# Saves order and products in SQLite.
# Does not reduce or reserve stock.
# --------------------------------------------------

@app.post("/orders")
def create_order(
    order: CustomerOrder,
    user: dict = Depends(require_roles("admin", "picker"))
):
    if not order.items:
        raise HTTPException(
            status_code=400,
            detail="Order cannot be empty"
        )

    requested = {}

    for item in order.items:
        requested[item.sku] = (
            requested.get(item.sku, 0) + item.quantity
        )

    products = get_all_products()
    picking_list = []

    for sku, quantity in requested.items():

        product = products.get(sku)

        if product is None:
            raise HTTPException(
                status_code=404,
                detail=f"Product {sku} not found"
            )

        if product["stock"] < quantity:
            raise HTTPException(
                status_code=400,
                detail=f"Insufficient stock for {product['name']}. Available: {product['stock']}"
            )

        picking_list.append({
            "sku": sku,
            "product": product["name"],
            "quantity": quantity,
            "aisle": product["aisle"],
            "rack": product["rack"],
            "bin": product["bin"]
        })

    optimized_list = optimize_picking_route(picking_list)

    with get_connection() as connection:

        cursor = connection.execute("""
            INSERT INTO orders (status)
            VALUES ('PENDING')
        """)

        order_id = cursor.lastrowid

        for item in optimized_list:
            connection.execute("""
                INSERT INTO order_items
                (order_id, sku, product_name, required_quantity,
                 picked_quantity, aisle, rack, bin)
                VALUES (?, ?, ?, ?, 0, ?, ?, ?)
            """, (
                order_id,
                item["sku"],
                item["product"],
                item["quantity"],
                item["aisle"],
                item["rack"],
                item["bin"]
            ))

    result = {
        "success": True,
        "message": "Order processed and saved successfully",
        "order_id": order_id,
        "status": "PENDING",
        "total_products": len(optimized_list),
        "total_items": sum(item["quantity"] for item in optimized_list)
    }
    if user["role"] == "picker":
        result["picking_list"] = optimized_list
    return result


# --------------------------------------------------
# CONFIRM PICKING
# Requires the order ID.
# Reduces stock and records the picked quantity.
# --------------------------------------------------

@app.post("/pick")
def confirm_pick(
    pick: PickRequest,
    user: dict = Depends(require_roles("picker"))
):
    with get_connection() as connection:

        connection.execute("BEGIN IMMEDIATE")

        order = connection.execute(
            "SELECT * FROM orders WHERE order_id = ?",
            (pick.order_id,)
        ).fetchone()

        if order is None:
            raise HTTPException(
                status_code=404,
                detail="Order not found"
            )

        item = connection.execute("""
            SELECT * FROM order_items
            WHERE order_id = ? AND sku = ?
        """, (pick.order_id, pick.sku)).fetchone()

        if item is None:
            raise HTTPException(
                status_code=404,
                detail="Product is not part of this order"
            )

        remaining_to_pick = (
            item["required_quantity"] - item["picked_quantity"]
        )

        if pick.quantity > remaining_to_pick:
            raise HTTPException(
                status_code=400,
                detail=f"Only {remaining_to_pick} more unit(s) can be picked for this order"
            )

        product = connection.execute(
            "SELECT * FROM products WHERE sku = ?",
            (pick.sku,)
        ).fetchone()

        if product is None:
            raise HTTPException(
                status_code=404,
                detail="Product not found"
            )

        if product["stock"] < pick.quantity:
            raise HTTPException(
                status_code=400,
                detail=f"Insufficient stock for {product['name']}. Available: {product['stock']}"
            )

        new_stock = product["stock"] - pick.quantity
        new_picked = item["picked_quantity"] + pick.quantity

        connection.execute(
            "UPDATE products SET stock = ? WHERE sku = ?",
            (new_stock, pick.sku)
        )
        create_replenishment_tasks(connection)

        connection.execute("""
            UPDATE order_items
            SET picked_quantity = ?
            WHERE order_id = ? AND sku = ?
        """, (new_picked, pick.order_id, pick.sku))

        status = calculate_order_status(
            connection,
            pick.order_id
        )
        sync_completed_order_demand(connection, pick.order_id)
        forecast_update = (
            generate_forecast_run(connection, user["user_id"])
            if status == "COMPLETED"
            else None
        )

    return {
        "success": True,
        "message": "Product picked and order history updated",
        "order_id": pick.order_id,
        "sku": pick.sku,
        "product": product["name"],
        "picked_quantity": pick.quantity,
        "item_picked_total": new_picked,
        "remaining_to_pick": remaining_to_pick - pick.quantity,
        "remaining_stock": new_stock,
        "low_stock": new_stock < product["minimum_stock"],
        "order_status": status,
        "forecast_updated": forecast_update is not None
    }


# --------------------------------------------------
# RESTOCK PRODUCTS
# --------------------------------------------------

@app.post("/restock")
def restock_product(
    request: RestockRequest,
    user: dict = Depends(require_roles("admin"))
):
    del user

    with get_connection() as connection:

        connection.execute("BEGIN IMMEDIATE")

        product = connection.execute(
            "SELECT * FROM products WHERE sku = ?",
            (request.sku,)
        ).fetchone()

        if product is None:
            raise HTTPException(
                status_code=404,
                detail="Product not found"
            )

        new_stock = product["stock"] + request.quantity

        connection.execute(
            "UPDATE products SET stock = ? WHERE sku = ?",
            (new_stock, request.sku)
        )

    return {
        "success": True,
        "message": "Product restocked successfully",
        "sku": request.sku,
        "product": product["name"],
        "added_quantity": request.quantity,
        "current_stock": new_stock
    }


# --------------------------------------------------
# ORDER HISTORY
# --------------------------------------------------

@app.get("/orders")
def get_orders(user: dict = Depends(require_roles("admin", "picker"))):
    del user

    with get_connection() as connection:
        rows = connection.execute("""
            SELECT
                o.order_id,
                o.created_at,
                o.status,
                COALESCE(SUM(oi.required_quantity), 0) AS total_items,
                COALESCE(SUM(oi.picked_quantity), 0) AS picked_items
            FROM orders o
            LEFT JOIN order_items oi
                ON o.order_id = oi.order_id
            GROUP BY o.order_id
            ORDER BY o.order_id DESC
        """).fetchall()

    return {
        "total_orders": len(rows),
        "orders": [dict(row) for row in rows]
    }


# --------------------------------------------------
# INDIVIDUAL ORDER DETAILS
# --------------------------------------------------

@app.get("/orders/{order_id}")
def get_order(
    order_id: int,
    user: dict = Depends(require_roles("picker"))
):
    del user

    order = get_order_details(order_id)

    if order is None:
        raise HTTPException(
            status_code=404,
            detail="Order not found"
        )

    return order


# --------------------------------------------------
# PICKING REPORTS
# --------------------------------------------------

@app.get("/reports")
def get_reports(user: dict = Depends(require_roles("admin"))):
    del user

    with get_connection() as connection:

        summary = connection.execute("""
            SELECT
                COUNT(*) AS total_orders,
                SUM(CASE WHEN status = 'COMPLETED'
                    THEN 1 ELSE 0 END) AS completed_orders,
                SUM(CASE WHEN status = 'PENDING'
                    THEN 1 ELSE 0 END) AS pending_orders,
                SUM(CASE WHEN status = 'PARTIALLY PICKED'
                    THEN 1 ELSE 0 END) AS partially_picked_orders
            FROM orders
        """).fetchone()

        quantities = connection.execute("""
            SELECT
                COALESCE(SUM(required_quantity), 0) AS total_items,
                COALESCE(SUM(picked_quantity), 0) AS picked_items
            FROM order_items
        """).fetchone()

        task_summary = connection.execute("""
            SELECT
                COUNT(*) AS total_replenishment_tasks,
                SUM(CASE WHEN status = 'COMPLETED'
                    THEN 1 ELSE 0 END) AS completed_replenishment_tasks,
                COALESCE(SUM(CASE WHEN status = 'COMPLETED'
                    THEN actual_quantity ELSE 0 END), 0) AS replenished_units
            FROM replenishment_tasks
        """).fetchone()

    total_items = quantities["total_items"]
    picked_items = quantities["picked_items"]

    percentage = (
        round((picked_items / total_items) * 100, 2)
        if total_items else 0
    )

    return {
        "total_orders": summary["total_orders"] or 0,
        "completed_orders": summary["completed_orders"] or 0,
        "pending_orders": summary["pending_orders"] or 0,
        "partially_picked_orders": (
            summary["partially_picked_orders"] or 0
        ),
        "total_items": total_items,
        "picked_items": picked_items,
        "pending_items": total_items - picked_items,
        "picking_percentage": percentage,
        "total_replenishment_tasks": task_summary["total_replenishment_tasks"] or 0,
        "completed_replenishment_tasks": (
            task_summary["completed_replenishment_tasks"] or 0
        ),
        "replenished_units": task_summary["replenished_units"]
    }


# --------------------------------------------------
# AI DEMAND FORECASTING
# --------------------------------------------------

@app.get("/forecast/dashboard")
def forecast_dashboard(user: dict = Depends(require_roles("admin"))):
    del user
    with get_connection() as connection:
        return build_forecast_dashboard(connection)


@app.get("/forecast/products")
def list_forecast_products(
    search: Optional[str] = None,
    risk: Optional[str] = None,
    forecast_period: int = 30,
    user: dict = Depends(require_roles("admin")),
):
    del user
    if forecast_period not in (7, 14, 30):
        raise HTTPException(
            status_code=422,
            detail="forecast_period must be 7, 14, or 30",
        )
    if risk and risk not in (
        "CRITICAL", "HIGH", "MEDIUM", "LOW", "NO DEMAND DATA"
    ):
        raise HTTPException(status_code=422, detail="Invalid risk category")
    with get_connection() as connection:
        latest_run = get_latest_forecast_run(connection)
        products = get_forecast_product_rows(
            connection,
            latest_run["run_id"] if latest_run else None,
        )
    if search:
        normalized_search = search.casefold()
        products = [
            item for item in products
            if normalized_search in item["name"].casefold()
            or normalized_search in item["sku"].casefold()
            or normalized_search in item["barcode"].casefold()
        ]
    if risk:
        products = [
            item for item in products if item["stockout_risk"] == risk
        ]
    forecast_key = "predicted_{}_day".format(forecast_period)
    for product in products:
        product["selected_horizon_demand"] = product[forecast_key]
    return {"products": products}


@app.get("/forecast/products/{sku}")
def forecast_product_detail(
    sku: str,
    user: dict = Depends(require_roles("admin")),
):
    del user
    with get_connection() as connection:
        detail = get_product_forecast_detail(connection, sku)
    if detail is None:
        raise HTTPException(status_code=404, detail="Product not found")
    return detail


@app.get("/forecast/recommendations")
def list_forecast_recommendations(
    user: dict = Depends(require_roles("admin")),
):
    del user
    with get_connection() as connection:
        return {
            "recommendations": get_pending_forecast_recommendations(connection)
        }


@app.get("/forecast/history")
def forecast_history(
    limit: int = 20,
    user: dict = Depends(require_roles("admin")),
):
    del user
    if limit < 1 or limit > 100:
        raise HTTPException(status_code=422, detail="limit must be from 1 to 100")
    with get_connection() as connection:
        runs = connection.execute("""
            SELECT r.run_id, r.generated_at, r.data_through_date,
                   u.username AS generated_by_username,
                   COUNT(s.sku) AS products_analyzed,
                   SUM(CASE WHEN s.status = 'READY' THEN 1 ELSE 0 END)
                       AS products_with_sufficient_data,
                   SUM(CASE WHEN s.status = 'INSUFFICIENT_DATA'
                       THEN 1 ELSE 0 END) AS products_without_sufficient_data
            FROM forecast_runs r
            LEFT JOIN users u ON u.user_id = r.generated_by
            LEFT JOIN forecast_product_summaries s ON s.run_id = r.run_id
            GROUP BY r.run_id
            ORDER BY r.generated_at DESC, r.run_id DESC
            LIMIT ?
        """, (limit,)).fetchall()
        recommendations = connection.execute("""
            SELECT r.recommendation_id, r.run_id, r.sku,
                   p.name AS product_name, r.recommended_quantity,
                   r.stockout_risk, r.status, r.created_at,
                   r.approved_at, r.review_note,
                   u.username AS approved_by_username,
                   r.assigned_task_id
            FROM forecast_recommendations r
            JOIN products p ON p.sku = r.sku
            LEFT JOIN users u ON u.user_id = r.approved_by
            ORDER BY r.created_at DESC, r.recommendation_id DESC
            LIMIT ?
        """, (limit,)).fetchall()
        return {
            "runs": [dict(row) for row in runs],
            "recommendations": [dict(row) for row in recommendations],
            "accuracy": get_forecast_accuracy(connection),
        }


@app.get("/forecast/settings")
def read_forecast_settings(user: dict = Depends(require_roles("admin"))):
    del user
    with get_connection() as connection:
        return get_forecast_settings(connection)


@app.put("/forecast/settings")
def update_forecast_settings(
    request: ForecastSettingsUpdate,
    user: dict = Depends(require_roles("admin")),
):
    if request.forecast_window_days not in (7, 14, 30):
        raise HTTPException(
            status_code=422,
            detail="forecast_window_days must be 7, 14, or 30",
        )
    if request.minimum_demand_days > request.minimum_history_days:
        raise HTTPException(
            status_code=422,
            detail=(
                "minimum_demand_days cannot exceed minimum_history_days"
            ),
        )
    if not (
        request.critical_days <= request.high_days <= request.medium_days
    ):
        raise HTTPException(
            status_code=422,
            detail="Risk thresholds must satisfy critical <= high <= medium",
        )
    values = request.model_dump()
    with get_connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("""
            UPDATE forecast_settings
            SET minimum_history_days = ?,
                minimum_demand_days = ?,
                weighted_window_days = ?,
                day_of_week_min_weeks = ?,
                forecast_window_days = ?,
                lead_time_days = ?,
                safety_stock_days = ?,
                refresh_interval_hours = ?,
                critical_days = ?,
                high_days = ?,
                medium_days = ?,
                updated_at = CURRENT_TIMESTAMP,
                updated_by = ?
            WHERE settings_id = 1
        """, (
            values["minimum_history_days"],
            values["minimum_demand_days"],
            values["weighted_window_days"],
            values["day_of_week_min_weeks"],
            values["forecast_window_days"],
            values["lead_time_days"],
            values["safety_stock_days"],
            values["refresh_interval_hours"],
            values["critical_days"],
            values["high_days"],
            values["medium_days"],
            user["user_id"],
        ))
        return get_forecast_settings(connection)


@app.post("/forecast/generate")
def create_forecast(
    force: bool = False,
    user: dict = Depends(require_roles("admin")),
):
    with get_connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        settings = get_forecast_settings(connection)
        latest_run = get_latest_forecast_run(connection)
        if latest_run and not force:
            generated_at = datetime.fromisoformat(
                latest_run["generated_at"]
            ).replace(tzinfo=timezone.utc)
            age = datetime.now(timezone.utc) - generated_at
            refresh_period = timedelta(
                hours=settings["refresh_interval_hours"]
            )
            if age < refresh_period:
                return {
                    "run_id": latest_run["run_id"],
                    "generated": False,
                    "message": (
                        "A recent forecast is still within the configured "
                        "refresh interval."
                    ),
                    "next_refresh_after": (
                        generated_at + refresh_period
                    ).isoformat(sep=" "),
                }
        return generate_forecast_run(connection, user["user_id"])


@app.post("/forecast/backfill")
def backfill_forecast_demand(user: dict = Depends(require_roles("admin"))):
    with get_connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        rows_rebuilt = rebuild_completed_order_demand(connection)
        connection.execute("""
            INSERT INTO forecast_metadata (metadata_key, metadata_value)
            VALUES ('completed_order_demand_backfill_v1', CURRENT_TIMESTAMP)
            ON CONFLICT (metadata_key)
            DO UPDATE SET metadata_value = excluded.metadata_value
        """)
        forecast = generate_forecast_run(connection, user["user_id"])
    return {
        "demand_rows_rebuilt": rows_rebuilt,
        "forecast": forecast,
    }


@app.post("/forecast/recommendations/{recommendation_id}/approve")
def approve_forecast_recommendation(
    recommendation_id: int,
    user: dict = Depends(require_roles("admin")),
):
    with get_connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        recommendation = connection.execute("""
            SELECT * FROM forecast_recommendations
            WHERE recommendation_id = ?
        """, (recommendation_id,)).fetchone()
        if recommendation is None:
            raise HTTPException(
                status_code=404,
                detail="Forecast recommendation not found",
            )
        if recommendation["status"] != "PENDING":
            raise HTTPException(
                status_code=409,
                detail="Recommendation is no longer pending",
            )

        active_task = connection.execute("""
            SELECT task_id FROM replenishment_tasks
            WHERE sku = ? AND status IN ('PENDING', 'IN_PROGRESS')
            ORDER BY created_at, task_id
            LIMIT 1
        """, (recommendation["sku"],)).fetchone()
        if active_task:
            raise HTTPException(
                status_code=409,
                detail=(
                    "An active replenishment task already exists "
                    "for this product."
                ),
            )

        product = connection.execute("""
            SELECT sku, name, barcode, aisle, rack, bin, stock, maximum_stock
            FROM products
            WHERE sku = ?
        """, (recommendation["sku"],)).fetchone()
        if product is None:
            raise HTTPException(status_code=404, detail="Product not found")
        summary = connection.execute("""
            SELECT target_stock
            FROM forecast_product_summaries
            WHERE run_id = ? AND sku = ?
        """, (recommendation["run_id"], recommendation["sku"])).fetchone()
        if summary is None or summary["target_stock"] is None:
            raise HTTPException(
                status_code=409,
                detail="The forecast no longer has a replenishment target.",
            )
        target_stock = summary["target_stock"]
        if product["maximum_stock"] is not None:
            target_stock = min(target_stock, product["maximum_stock"])
        current_recommendation = max(0, target_stock - product["stock"])
        if current_recommendation != recommendation["recommended_quantity"]:
            raise HTTPException(
                status_code=409,
                detail=(
                    "Inventory changed since this forecast. Generate a new "
                    "forecast before approving."
                ),
            )

        assigned_user_id = assign_stock_filler(connection)
        if assigned_user_id is None:
            raise HTTPException(
                status_code=409,
                detail="Create a Stock Filler user before approving this task.",
            )
        cursor = connection.execute("""
            INSERT INTO replenishment_tasks (
                sku, product_name, expected_barcode, aisle, rack, bin,
                current_stock, suggested_quantity, assigned_user_id, source,
                forecast_recommendation_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'FORECAST', ?)
        """, (
            product["sku"],
            product["name"],
            product["barcode"],
            product["aisle"],
            product["rack"],
            product["bin"],
            product["stock"],
            recommendation["recommended_quantity"],
            assigned_user_id,
            recommendation_id,
        ))
        task_id = cursor.lastrowid
        connection.execute("""
            UPDATE forecast_recommendations
            SET status = 'APPROVED', approved_at = CURRENT_TIMESTAMP,
                approved_by = ?, assigned_task_id = ?
            WHERE recommendation_id = ? AND status = 'PENDING'
        """, (user["user_id"], task_id, recommendation_id))
    return {
        "success": True,
        "recommendation_id": recommendation_id,
        "task_id": task_id,
        "assigned_user_id": assigned_user_id,
        "suggested_quantity": recommendation["recommended_quantity"],
        "stock_updated": False,
        "message": (
            "Approved as a Stock Filler task. Inventory will change only "
            "after barcode verification and refill confirmation."
        ),
    }


@app.post("/forecast/recommendations/{recommendation_id}/reject")
def reject_forecast_recommendation(
    recommendation_id: int,
    request: ForecastRecommendationReview,
    user: dict = Depends(require_roles("admin")),
):
    del user
    with get_connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        cursor = connection.execute("""
            UPDATE forecast_recommendations
            SET status = 'REJECTED', review_note = ?
            WHERE recommendation_id = ? AND status = 'PENDING'
        """, (request.review_note, recommendation_id))
        if cursor.rowcount != 1:
            exists = connection.execute("""
                SELECT 1 FROM forecast_recommendations
                WHERE recommendation_id = ?
            """, (recommendation_id,)).fetchone()
            if exists is None:
                raise HTTPException(
                    status_code=404,
                    detail="Forecast recommendation not found",
                )
            raise HTTPException(
                status_code=409,
                detail="Recommendation is no longer pending",
            )
    return {"success": True, "status": "REJECTED"}


# --------------------------------------------------
# REPLENISHMENT TASKS
# --------------------------------------------------

def task_query(connection: sqlite3.Connection, task_id: int) -> Optional[sqlite3.Row]:
    return connection.execute("""
        SELECT t.*, u.username AS assigned_username
        FROM replenishment_tasks t
        LEFT JOIN users u ON u.user_id = t.assigned_user_id
        WHERE t.task_id = ?
    """, (task_id,)).fetchone()


@app.get("/replenishment/tasks")
def get_replenishment_tasks(
    user: dict = Depends(require_roles("admin", "stock_filler"))
):
    with get_connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        create_replenishment_tasks(connection)
        if user["role"] == "admin":
            rows = connection.execute("""
                SELECT t.*, u.username AS assigned_username
                FROM replenishment_tasks t
                LEFT JOIN users u ON u.user_id = t.assigned_user_id
                ORDER BY CASE t.status
                    WHEN 'PENDING' THEN 0
                    WHEN 'IN_PROGRESS' THEN 1
                    ELSE 2 END, t.created_at DESC
            """).fetchall()
        else:
            rows = connection.execute("""
                SELECT t.*, u.username AS assigned_username
                FROM replenishment_tasks t
                LEFT JOIN users u ON u.user_id = t.assigned_user_id
                WHERE t.assigned_user_id = ? OR t.assigned_user_id IS NULL
                ORDER BY CASE t.status
                    WHEN 'PENDING' THEN 0
                    WHEN 'IN_PROGRESS' THEN 1
                    ELSE 2 END, t.created_at DESC
            """, (user["user_id"],)).fetchall()

        task_scope = (
            "SELECT * FROM replenishment_tasks"
            if user["role"] == "admin"
            else "SELECT * FROM replenishment_tasks WHERE assigned_user_id = ? OR assigned_user_id IS NULL"
        )
        params = () if user["role"] == "admin" else (user["user_id"],)
        stats = connection.execute(f"""
            SELECT
                SUM(CASE WHEN status = 'PENDING' THEN 1 ELSE 0 END) AS pending,
                SUM(CASE WHEN status = 'IN_PROGRESS' THEN 1 ELSE 0 END) AS in_progress,
                SUM(CASE WHEN status = 'COMPLETED'
                    AND date(completed_at, 'localtime') = date('now', 'localtime')
                    THEN 1 ELSE 0 END) AS completed_today,
                COALESCE(SUM(CASE WHEN status = 'COMPLETED'
                    AND date(completed_at, 'localtime') = date('now', 'localtime')
                    THEN actual_quantity ELSE 0 END), 0) AS units_replenished_today
            FROM ({task_scope})
        """, params).fetchone()

    return {
        "stats": {
            "pending": stats["pending"] or 0,
            "in_progress": stats["in_progress"] or 0,
            "completed_today": stats["completed_today"] or 0,
            "units_replenished_today": stats["units_replenished_today"]
        },
        "tasks": [dict(row) for row in rows]
    }


@app.post("/replenishment/tasks/{task_id}/start")
def start_replenishment_task(
    task_id: int,
    user: dict = Depends(require_roles("admin", "stock_filler"))
):
    with get_connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        task = task_query(connection, task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="Replenishment task not found")
        if task["status"] == "COMPLETED":
            raise HTTPException(status_code=409, detail="Task is already completed")
        if not can_access_task(task, user):
            raise HTTPException(status_code=403, detail="Task is assigned to another user")
        if task["status"] == "PENDING":
            connection.execute("""
                UPDATE replenishment_tasks
                SET status = 'IN_PROGRESS',
                    assigned_user_id = COALESCE(assigned_user_id, ?)
                WHERE task_id = ?
            """, (user["user_id"], task_id))
        updated = task_query(connection, task_id)
    return {"success": True, "task": dict(updated)}


@app.post("/replenishment/tasks/{task_id}/verify")
def verify_replenishment_barcode(
    task_id: int,
    scan: BarcodeScan,
    user: dict = Depends(require_roles("admin", "stock_filler"))
):
    with get_connection() as connection:
        task = task_query(connection, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="Replenishment task not found")
    if task["status"] == "COMPLETED":
        raise HTTPException(status_code=409, detail="Task is already completed")
    if not can_access_task(task, user):
        raise HTTPException(status_code=403, detail="Task is assigned to another user")
    if scan.barcode != task["expected_barcode"]:
        raise HTTPException(status_code=400, detail="Barcode does not match this task")
    return {
        "success": True,
        "verified": True,
        "message": "Barcode verified. Enter the refill quantity."
    }


@app.post("/replenishment/tasks/{task_id}/confirm")
def confirm_replenishment(
    task_id: int,
    request: RefillRequest,
    user: dict = Depends(require_roles("admin", "stock_filler"))
):
    with get_connection() as connection:
        connection.execute("BEGIN IMMEDIATE")
        task = task_query(connection, task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="Replenishment task not found")
        if task["status"] == "COMPLETED" or task["operation_applied"]:
            raise HTTPException(status_code=409, detail="Task has already been completed")
        if task["status"] != "IN_PROGRESS":
            raise HTTPException(status_code=409, detail="Start the task before confirming a refill")
        if not can_access_task(task, user):
            raise HTTPException(status_code=403, detail="Task is assigned to another user")
        if request.barcode != task["expected_barcode"]:
            raise HTTPException(status_code=400, detail="Barcode does not match this task")
        if not isinstance(request.quantity, int) or request.quantity <= 0:
            raise HTTPException(status_code=422, detail="Quantity must be a positive integer")

        product = connection.execute(
            "SELECT stock FROM products WHERE sku = ?", (task["sku"],)
        ).fetchone()
        if product is None:
            raise HTTPException(status_code=404, detail="Product no longer exists")
        new_stock = product["stock"] + request.quantity
        connection.execute(
            "UPDATE products SET stock = ? WHERE sku = ?",
            (new_stock, task["sku"])
        )
        cursor = connection.execute("""
            UPDATE replenishment_tasks
            SET actual_quantity = ?, status = 'COMPLETED',
                completed_at = CURRENT_TIMESTAMP, operation_applied = 1
            WHERE task_id = ? AND status = 'IN_PROGRESS'
                AND operation_applied = 0
        """, (request.quantity, task_id))
        if cursor.rowcount != 1:
            raise HTTPException(status_code=409, detail="Task has already been completed")

    return {
        "success": True,
        "message": "Refill confirmed and inventory updated",
        "task_id": task_id,
        "sku": task["sku"],
        "actual_quantity": request.quantity,
        "current_stock": new_stock,
        "status": "COMPLETED"
    }
