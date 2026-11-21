from __future__ import annotations

from fastapi.testclient import TestClient


def test_health_and_storefront_html(client: TestClient) -> None:
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"

    home = client.get("/")
    assert home.status_code == 200
    assert "Tbilisi Brew &amp; Gear" in home.text
    assert "თბილისის ყავა და ჩაი" in home.text


def test_list_products_seeded(client: TestClient) -> None:
    response = client.get("/api/products")
    assert response.status_code == 200
    products = response.json()["products"]
    assert len(products) == 5
    first = products[0]
    assert first["name_en"] == "Saperavi Espresso Roast"
    assert first["name_ka"] == "საფერავის ესპრესო"
    assert first["price_gel"] == 28.0
    assert first["stock"] == 15


def test_cart_add_update_remove_happy_path(client: TestClient) -> None:
    added = client.post("/api/cart/items", json={"product_id": 1, "quantity": 2})
    assert added.status_code == 200
    cart = added.json()
    assert cart["item_count"] == 2
    assert cart["subtotal_gel"] == 56.0
    assert cart["total_gel"] == 56.0

    updated = client.patch("/api/cart/items/1", json={"quantity": 3})
    assert updated.status_code == 200
    assert updated.json()["item_count"] == 3
    assert updated.json()["total_gel"] == 84.0

    removed = client.delete("/api/cart/items/1")
    assert removed.status_code == 200
    assert removed.json()["items"] == []
    assert removed.json()["total_gel"] == 0.0


def test_valid_promo_code_discount(client: TestClient) -> None:
    client.post("/api/cart/items", json={"product_id": 2, "quantity": 1})  # 64.00 GEL

    res = client.post("/api/cart/apply-promo", json={"code": "tbilisi10"})
    assert res.status_code == 200
    cart = res.json()
    assert cart["promo_code"] == "TBILISI10"
    assert cart["discount_percent"] == 10
    assert cart["subtotal_gel"] == 64.0
    assert cart["discount_gel"] == 6.4
    assert cart["total_gel"] == 57.6

    res2 = client.post("/api/cart/apply-promo", json={"code": "BREW20"})
    assert res2.status_code == 200
    assert res2.json()["total_gel"] == 51.2


def test_place_order_and_decrement_stock(client: TestClient) -> None:
    client.post("/api/cart/items", json={"product_id": 1, "quantity": 2})  # 56.00 GEL
    client.post("/api/cart/apply-promo", json={"code": "TBILISI10"})

    order_res = client.post("/api/orders", json={"customer_name": "Nino Beridze"})
    assert order_res.status_code == 201
    order = order_res.json()
    assert order["customer_name"] == "Nino Beridze"
    assert order["subtotal_gel"] == 56.0
    assert order["discount_gel"] == 5.6
    assert order["total_gel"] == 50.4
    assert order["order_number"].startswith("TBG-")

    # Cart cleared after order
    cart_after = client.get("/api/cart").json()
    assert cart_after["items"] == []
    assert cart_after["promo_code"] is None

    # Stock decremented from 15 to 13
    products = client.get("/api/products").json()["products"]
    espresso = next(p for p in products if p["id"] == 1)
    assert espresso["stock"] == 13

    # Order persisted in orders table
    orders = client.get("/api/orders").json()["orders"]
    assert len(orders) == 1
    assert orders[0]["order_number"] == order["order_number"]


def test_reset_restores_initial_state(client: TestClient) -> None:
    client.post("/api/cart/items", json={"product_id": 1, "quantity": 2})
    client.post("/api/orders", json={"customer_name": "Giorgi"})

    reset_res = client.post("/reset")
    assert reset_res.status_code == 200
    assert reset_res.json()["status"] == "reset"

    products = client.get("/api/products").json()["products"]
    espresso = next(p for p in products if p["id"] == 1)
    assert espresso["stock"] == 15
    assert client.get("/api/orders").json()["orders"] == []
    assert client.get("/api/cart").json()["items"] == []


def test_order_with_empty_cart_rejected(client: TestClient) -> None:
    res = client.post("/api/orders", json={"customer_name": "Nino"})
    assert res.status_code == 400
