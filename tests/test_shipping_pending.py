import sqlite3

from tiktok_shopify_reconcile.schema_extra import ensure_extended_schema
from tiktok_shopify_reconcile.shipping import list_shopify_orders_pending_shipping


def _seed(conn: sqlite3.Connection) -> None:
    ensure_extended_schema(conn)
    conn.execute(
        """
        CREATE TABLE shopify_orders (
          shopify_order_id INTEGER PRIMARY KEY,
          order_name TEXT,
          order_label TEXT,
          order_date TEXT,
          shipping_name TEXT,
          shipping_address1 TEXT,
          shipping_city TEXT,
          shipping_province TEXT,
          shipping_country TEXT,
          fulfillment_status TEXT,
          total_sales REAL
        )
        """
    )
    conn.executemany(
        """
        INSERT INTO shopify_orders VALUES (?,?,?,?,?,?,?,?,?,?,?)
        """,
        [
            (1, "#1", "#1", "2025-06-01", "Mario", "Via Roma 1", "Roma", "RM", "IT", "unfulfilled", 10.0),
            (2, "#2", "#2", "2025-06-02", "Luigi", "Via Verdi", "Milano", "MI", "IT", "fulfilled", 20.0),
            (3, "#3", "#3", "2025-06-03", "", "", "", "", "", "unfulfilled", 5.0),
        ],
    )
    conn.execute(
        """
        INSERT INTO shipping (shopify_order_id, order_name, colli, peso_reale_kg, peso_volume,
          is_international, status, created_at, updated_at)
        VALUES (2, '#2', 1, 1, 1, 0, 'bozza', '2025-01-01', '2025-01-01')
        """
    )
    conn.commit()


def test_pending_unfulfilled_only():
    conn = sqlite3.connect(":memory:")
    _seed(conn)
    rows = list_shopify_orders_pending_shipping(conn, unfulfilled_only=True)
    assert len(rows) == 1
    assert rows[0]["shopify_order_id"] == 1


def test_pending_all_without_shipping_row():
    conn = sqlite3.connect(":memory:")
    _seed(conn)
    rows = list_shopify_orders_pending_shipping(conn, unfulfilled_only=False)
    ids = {r["shopify_order_id"] for r in rows}
    assert ids == {1, 3}
