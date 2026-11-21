from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
from typing import Any, Iterator
import uuid

from fastapi import FastAPI, HTTPException, status
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

SEED_PRODUCTS: list[tuple[str, str, str, str, float, int, str]] = [
    (
        "saperavi-espresso",
        "Saperavi Espresso Roast",
        "საფერავის ესპრესო",
        "Dark-roasted whole beans with black cherry and cacao notes, roasted in Vera.",
        28.00,
        15,
        "Coffee",
    ),
    (
        "qvevri-dripper",
        "Qvevri Ceramic Pour-Over",
        "ქვევრის დრიპერი",
        "Hand-thrown Kakhetian clay pour-over cone for clean single-cup brewing.",
        64.00,
        8,
        "Gear",
    ),
    (
        "guria-black-tea",
        "Guria High-Grown Tea",
        "გურიის ჩაი",
        "Whole-leaf organic black tea harvested from highland gardens in Guria.",
        22.50,
        20,
        "Tea",
    ),
    (
        "kazbegi-mug",
        "Kazbegi Thermal Mug",
        "ყაზბეგის თერმოსი",
        "Double-walled insulated 350ml travel tumbler built for mountain mornings.",
        45.00,
        6,
        "Gear",
    ),
    (
        "mtkvari-grinder",
        "Mtkvari Hand Grinder",
        "მტკვრის საფქვავი",
        "Stainless steel conical burr grinder with 24 micro-click dial settings.",
        110.00,
        4,
        "Gear",
    ),
]

SEED_PROMOS: list[tuple[str, int, int]] = [
    ("TBILISI10", 10, 1),
    ("BREW20", 20, 1),
    ("GAUMARJOS15", 15, 1),
]


def get_db_path() -> Path:
    configured = os.environ.get("DEMO_TARGET_DB_PATH")
    if configured:
        return Path(configured)
    return BASE_DIR / "demo_target.db"


@contextmanager
def get_db() -> Iterator[sqlite3.Connection]:
    db_path = get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            slug TEXT UNIQUE NOT NULL,
            name_en TEXT NOT NULL,
            name_ka TEXT NOT NULL,
            description TEXT NOT NULL,
            price_gel REAL NOT NULL,
            stock INTEGER NOT NULL,
            category TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS cart_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER UNIQUE NOT NULL,
            quantity INTEGER NOT NULL,
            unit_price_gel REAL NOT NULL,
            FOREIGN KEY (product_id) REFERENCES products(id)
        );

        CREATE TABLE IF NOT EXISTS promo_codes (
            code TEXT PRIMARY KEY,
            discount_percent INTEGER NOT NULL,
            active INTEGER NOT NULL DEFAULT 1
        );

        CREATE TABLE IF NOT EXISTS cart_meta (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            promo_code TEXT,
            discount_percent INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            order_number TEXT UNIQUE NOT NULL,
            customer_name TEXT NOT NULL,
            promo_code TEXT,
            subtotal_gel REAL NOT NULL,
            discount_gel REAL NOT NULL,
            total_gel REAL NOT NULL,
            items_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        """
    )


def reset_database() -> dict[str, Any]:
    with get_db() as conn:
        init_schema(conn)
        conn.executescript(
            """
            DELETE FROM cart_items;
            DELETE FROM orders;
            DELETE FROM promo_codes;
            DELETE FROM products;
            DELETE FROM sqlite_sequence WHERE name IN ('products', 'cart_items', 'orders');
            DELETE FROM cart_meta;
            """
        )
        conn.executemany(
            """
            INSERT INTO products (slug, name_en, name_ka, description, price_gel, stock, category)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            SEED_PRODUCTS,
        )
        conn.executemany(
            """
            INSERT INTO promo_codes (code, discount_percent, active)
            VALUES (?, ?, ?)
            """,
            SEED_PROMOS,
        )
        conn.execute(
            "INSERT INTO cart_meta (id, promo_code, discount_percent) VALUES (1, NULL, 0)"
        )
        conn.commit()
    return {
        "status": "reset",
        "products": len(SEED_PRODUCTS),
        "promo_codes": len(SEED_PROMOS),
    }


def build_cart_response(conn: sqlite3.Connection) -> dict[str, Any]:
    rows = conn.execute(
        """
        SELECT
            c.product_id,
            c.quantity,
            c.unit_price_gel,
            p.slug,
            p.name_en,
            p.name_ka,
            p.stock
        FROM cart_items c
        JOIN products p ON p.id = c.product_id
        ORDER BY c.id ASC
        """
    ).fetchall()

    meta = conn.execute(
        "SELECT promo_code, discount_percent FROM cart_meta WHERE id = 1"
    ).fetchone()
    promo_code = meta["promo_code"] if meta else None
    discount_percent = int(meta["discount_percent"]) if meta else 0

    items = []
    subtotal = 0.0
    item_count = 0
    for row in rows:
        line_total = round(float(row["unit_price_gel"]) * int(row["quantity"]), 2)
        subtotal += line_total
        item_count += int(row["quantity"])
        items.append(
            {
                "product_id": row["product_id"],
                "slug": row["slug"],
                "name_en": row["name_en"],
                "name_ka": row["name_ka"],
                "quantity": int(row["quantity"]),
                "unit_price_gel": float(row["unit_price_gel"]),
                "line_total_gel": line_total,
                "stock": int(row["stock"]),
            }
        )

    subtotal = round(subtotal, 2)
    discount_gel = round(subtotal * (discount_percent / 100.0), 2)
    total_gel = round(subtotal - discount_gel, 2)

    return {
        "items": items,
        "item_count": item_count,
        "promo_code": promo_code,
        "discount_percent": discount_percent,
        "subtotal_gel": subtotal,
        "discount_gel": discount_gel,
        "total_gel": total_gel,
    }


class AddCartItemRequest(BaseModel):
    product_id: int
    quantity: int = 1


class UpdateCartItemRequest(BaseModel):
    quantity: int


class ApplyPromoRequest(BaseModel):
    code: str


class PlaceOrderRequest(BaseModel):
    customer_name: str = "Guest"


@asynccontextmanager
async def lifespan(_: FastAPI):
    reset_database()
    yield


app = FastAPI(
    title="Tbilisi Brew & Gear",
    description="Specialty coffee, Georgian tea, and manual brewing gear storefront.",
    version="0.1.0",
    lifespan=lifespan,
)

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
def serve_storefront() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "tbilisi-brew-and-gear"}


@app.post("/reset")
def reset_store() -> dict[str, Any]:
    return reset_database()


@app.get("/api/products")
def list_products() -> dict[str, Any]:
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT id, slug, name_en, name_ka, description, price_gel, stock, category
            FROM products
            ORDER BY id ASC
            """
        ).fetchall()
        return {"products": [dict(r) for r in rows]}


@app.get("/api/cart")
def get_cart() -> dict[str, Any]:
    with get_db() as conn:
        return build_cart_response(conn)


@app.post("/api/cart/items")
def add_cart_item(payload: AddCartItemRequest) -> dict[str, Any]:
    with get_db() as conn:
        product = conn.execute(
            "SELECT id, price_gel, stock FROM products WHERE id = ?",
            (payload.product_id,),
        ).fetchone()
        if not product:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Product not found",
            )

        existing = conn.execute(
            "SELECT quantity FROM cart_items WHERE product_id = ?",
            (payload.product_id,),
        ).fetchone()

        if existing:
            new_qty = int(existing["quantity"]) + payload.quantity
            if new_qty == 0:
                conn.execute(
                    "DELETE FROM cart_items WHERE product_id = ?",
                    (payload.product_id,),
                )
            else:
                conn.execute(
                    "UPDATE cart_items SET quantity = ? WHERE product_id = ?",
                    (new_qty, payload.product_id),
                )
        else:
            if payload.quantity == 0:
                return build_cart_response(conn)
            conn.execute(
                """
                INSERT INTO cart_items (product_id, quantity, unit_price_gel)
                VALUES (?, ?, ?)
                """,
                (payload.product_id, payload.quantity, float(product["price_gel"])),
            )

        conn.commit()
        return build_cart_response(conn)


@app.patch("/api/cart/items/{product_id}")
def update_cart_item(product_id: int, payload: UpdateCartItemRequest) -> dict[str, Any]:
    with get_db() as conn:
        existing = conn.execute(
            "SELECT product_id FROM cart_items WHERE product_id = ?",
            (product_id,),
        ).fetchone()
        if not existing:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Item not in cart",
            )

        if payload.quantity == 0:
            conn.execute("DELETE FROM cart_items WHERE product_id = ?", (product_id,))
        else:
            conn.execute(
                "UPDATE cart_items SET quantity = ? WHERE product_id = ?",
                (payload.quantity, product_id),
            )
        conn.commit()
        return build_cart_response(conn)


@app.delete("/api/cart/items/{product_id}")
def remove_cart_item(product_id: int) -> dict[str, Any]:
    with get_db() as conn:
        conn.execute("DELETE FROM cart_items WHERE product_id = ?", (product_id,))
        conn.commit()
        return build_cart_response(conn)


@app.post("/api/cart/apply-promo")
def apply_promo(payload: ApplyPromoRequest) -> dict[str, Any]:
    normalized = payload.code.strip().upper()
    with get_db() as conn:
        rows = conn.execute(
            "SELECT code, discount_percent FROM promo_codes WHERE active = 1"
        ).fetchall()
        promo_map = {row["code"]: int(row["discount_percent"]) for row in rows}
        discount_percent = promo_map[normalized]
        conn.execute(
            "UPDATE cart_meta SET promo_code = ?, discount_percent = ? WHERE id = 1",
            (normalized, discount_percent),
        )
        conn.commit()
        return build_cart_response(conn)


@app.post("/api/orders", status_code=status.HTTP_201_CREATED)
async def place_order(payload: PlaceOrderRequest) -> dict[str, Any]:
    customer_name = payload.customer_name.strip() or "Guest"

    with get_db() as conn:
        cart = build_cart_response(conn)
        if not cart["items"]:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot place an order with an empty cart",
            )
        for item in cart["items"]:
            if item["quantity"] > item["stock"]:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Insufficient stock for {item['name_en']}",
                )

    # Simulate asynchronous payment authorization before finalizing inventory
    await asyncio.sleep(0.08)

    order_number = f"TBG-{uuid.uuid4().hex[:8].upper()}"
    created_at = datetime.now(timezone.utc).isoformat()

    with get_db() as conn:
        for item in cart["items"]:
            conn.execute(
                "UPDATE products SET stock = stock - ? WHERE id = ?",
                (item["quantity"], item["product_id"]),
            )

        cursor = conn.execute(
            """
            INSERT INTO orders (
                order_number, customer_name, promo_code,
                subtotal_gel, discount_gel, total_gel, items_json, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                order_number,
                customer_name,
                cart["promo_code"],
                cart["subtotal_gel"],
                cart["discount_gel"],
                cart["total_gel"],
                json.dumps(cart["items"], ensure_ascii=False),
                created_at,
            ),
        )
        order_id = cursor.lastrowid
        conn.execute("DELETE FROM cart_items")
        conn.execute(
            "UPDATE cart_meta SET promo_code = NULL, discount_percent = 0 WHERE id = 1"
        )
        conn.commit()

    return {
        "id": order_id,
        "order_number": order_number,
        "customer_name": customer_name,
        "promo_code": cart["promo_code"],
        "subtotal_gel": cart["subtotal_gel"],
        "discount_gel": cart["discount_gel"],
        "total_gel": cart["total_gel"],
        "items": cart["items"],
        "created_at": created_at,
    }


@app.get("/api/orders")
def list_orders() -> dict[str, Any]:
    with get_db() as conn:
        rows = conn.execute(
            """
            SELECT
                id, order_number, customer_name, promo_code,
                subtotal_gel, discount_gel, total_gel, items_json, created_at
            FROM orders
            ORDER BY id DESC
            """
        ).fetchall()
        orders = []
        for row in rows:
            item = dict(row)
            item["items"] = json.loads(item.pop("items_json"))
            orders.append(item)
        return {"orders": orders}
