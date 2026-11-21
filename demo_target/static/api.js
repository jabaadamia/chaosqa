async function requestJson(url, options = {}) {
  const response = await fetch(url, {
    headers: {
      "Content-Type": "application/json",
      ...(options.headers || {}),
    },
    ...options,
  });

  let data = null;
  const text = await response.text();
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      data = { detail: text };
    }
  }

  if (!response.ok) {
    const message = (data && data.detail) || `Request failed with status ${response.status}`;
    const err = new Error(message);
    err.status = response.status;
    err.body = data;
    throw err;
  }

  return data;
}

export function fetchProducts() {
  return requestJson("/api/products");
}

export function fetchCart() {
  return requestJson("/api/cart");
}

export function fetchOrders() {
  return requestJson("/api/orders");
}

export function addItemToCart(productId, quantity = 1) {
  return requestJson("/api/cart/items", {
    method: "POST",
    body: JSON.stringify({ product_id: productId, quantity }),
  });
}

export function updateCartItemQuantity(productId, quantity) {
  return requestJson(`/api/cart/items/${productId}`, {
    method: "PATCH",
    body: JSON.stringify({ quantity }),
  });
}

export function removeCartItem(productId) {
  return requestJson(`/api/cart/items/${productId}`, {
    method: "DELETE",
  });
}

export function applyPromoCode(code) {
  return requestJson("/api/cart/apply-promo", {
    method: "POST",
    body: JSON.stringify({ code }),
  });
}

export function submitOrder(customerName) {
  return requestJson("/api/orders", {
    method: "POST",
    body: JSON.stringify({ customer_name: customerName }),
  });
}
