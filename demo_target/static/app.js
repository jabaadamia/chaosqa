import {
  addItemToCart,
  applyPromoCode,
  fetchCart,
  fetchOrders,
  fetchProducts,
  removeCartItem,
  submitOrder,
  updateCartItemQuantity,
} from "./api.js";

const state = {
  products: [],
  cart: {
    items: [],
    item_count: 0,
    promo_code: null,
    discount_percent: 0,
    subtotal_gel: 0,
    discount_gel: 0,
    total_gel: 0,
  },
  orders: [],
};

const els = {
  productGrid: document.getElementById("product-grid"),
  cartItems: document.getElementById("cart-items"),
  cartBadge: document.getElementById("cart-badge"),
  cartSubtotal: document.getElementById("cart-subtotal"),
  cartDiscount: document.getElementById("cart-discount"),
  cartTotal: document.getElementById("cart-total"),
  activePromoLabel: document.getElementById("active-promo-label"),
  promoForm: document.getElementById("promo-form"),
  promoInput: document.getElementById("promo-input"),
  checkoutBtn: document.getElementById("checkout-btn"),
  checkoutPanel: document.getElementById("checkout-panel"),
  checkoutPreview: document.getElementById("checkout-preview"),
  customerNameInput: document.getElementById("customer-name-input"),
  placeOrderBtn: document.getElementById("place-order-btn"),
  ordersList: document.getElementById("orders-list"),
  statusBanner: document.getElementById("status-banner"),
};

function formatGel(amount) {
  return `${Number(amount).toFixed(2)} ₾`;
}

function showStatus(message, tone = "info") {
  const toneClasses = {
    info: "bg-amber-50 text-amber-900 border border-amber-200",
    success: "bg-emerald-50 text-emerald-900 border border-emerald-200",
    error: "bg-rose-50 text-rose-900 border border-rose-200",
  };
  els.statusBanner.className = `rounded-lg px-3 py-2 text-sm ${toneClasses[tone] || toneClasses.info}`;
  els.statusBanner.textContent = message;
  els.statusBanner.classList.remove("hidden");
}

function renderProducts() {
  els.productGrid.innerHTML = "";
  for (const product of state.products) {
    const card = document.createElement("article");
    card.className = "bg-white rounded-xl shadow-sm border border-stone-200 p-4 flex flex-col justify-between gap-3";
    card.innerHTML = `
      <div class="space-y-1">
        <div class="flex items-start justify-between gap-2">
          <div>
            <h3 class="font-semibold text-stone-900">${product.name_en}</h3>
            <p class="text-xs text-amber-800">${product.name_ka}</p>
          </div>
          <span class="text-xs bg-stone-100 text-stone-600 px-2 py-0.5 rounded">${product.category}</span>
        </div>
        <p class="text-sm text-stone-600">${product.description}</p>
      </div>
      <div class="flex items-center justify-between pt-2 border-t border-stone-100">
        <div>
          <span class="font-bold text-stone-900">${formatGel(product.price_gel)}</span>
          <span class="block text-xs text-stone-500">In stock: ${product.stock}</span>
        </div>
        <button
          type="button"
          data-product-id="${product.id}"
          aria-label="Add ${product.name_en} to Cart"
          class="add-to-cart-btn bg-stone-900 hover:bg-amber-700 text-white text-sm font-medium px-3 py-2 rounded-lg transition"
        >
          Add to Cart
        </button>
      </div>
    `;
    els.productGrid.appendChild(card);
  }
}

function renderCart() {
  const { cart } = state;
  els.cartBadge.textContent = `Cart: ${cart.item_count} item${cart.item_count === 1 ? "" : "s"}`;
  els.cartSubtotal.textContent = formatGel(cart.subtotal_gel);
  els.cartDiscount.textContent = `-${formatGel(cart.discount_gel)}`;
  els.cartTotal.textContent = formatGel(cart.total_gel);
  els.activePromoLabel.textContent = cart.promo_code
    ? `(${cart.promo_code} -${cart.discount_percent}%)`
    : "";

  if (!cart.items.length) {
    els.cartItems.innerHTML = `<p class="text-sm text-stone-500">Your cart is empty.</p>`;
    return;
  }

  els.cartItems.innerHTML = "";
  for (const item of cart.items) {
    const row = document.createElement("div");
    row.className = "flex items-center justify-between gap-2 text-sm border-b border-stone-100 pb-2";
    row.innerHTML = `
      <div class="min-w-0 flex-1">
        <p class="font-medium text-stone-900 truncate">${item.name_en}</p>
        <p class="text-xs text-stone-500">${item.name_ka} · ${formatGel(item.unit_price_gel)}</p>
      </div>
      <div class="flex items-center gap-1.5">
        <input
          type="number"
          value="${item.quantity}"
          data-product-id="${item.product_id}"
          aria-label="Quantity for ${item.name_en}"
          class="qty-input w-16 rounded border border-stone-300 px-2 py-1 text-center text-sm"
        />
        <button
          type="button"
          data-product-id="${item.product_id}"
          aria-label="Remove ${item.name_en}"
          class="remove-item-btn text-xs text-rose-600 hover:text-rose-800 px-1.5 py-1"
        >
          Remove
        </button>
      </div>
    `;
    els.cartItems.appendChild(row);
  }
}

function renderOrders() {
  if (!state.orders.length) {
    els.ordersList.innerHTML = `<li class="text-stone-400">No orders placed yet.</li>`;
    return;
  }
  els.ordersList.innerHTML = state.orders
    .slice(0, 5)
    .map(
      (order) =>
        `<li class="flex justify-between"><span>${order.order_number} (${order.customer_name})</span><span class="font-medium">${formatGel(order.total_gel)}</span></li>`
    )
    .join("");
}

async function refreshAll() {
  const [productsRes, cartRes, ordersRes] = await Promise.all([
    fetchProducts(),
    fetchCart(),
    fetchOrders(),
  ]);
  state.products = productsRes.products;
  state.cart = cartRes;
  state.orders = ordersRes.orders;
  renderProducts();
  renderCart();
  renderOrders();
}

function openCheckoutPanel() {
  const firstItem = state.cart.items[0];
  const extraCount = state.cart.items.length - 1;
  const suffix = extraCount > 0 ? ` + ${extraCount} more` : "";
  els.checkoutPreview.textContent = `Ready to order: ${firstItem.name_en} (${firstItem.quantity}x)${suffix} — Total ${formatGel(state.cart.total_gel)}`;
  els.checkoutPanel.classList.remove("hidden");
}

els.productGrid.addEventListener("click", async (event) => {
  const button = event.target.closest(".add-to-cart-btn");
  if (!button) return;
  const productId = Number(button.dataset.productId);
  try {
    state.cart = await addItemToCart(productId, 1);
    renderCart();
    showStatus("Added item to cart.", "info");
  } catch (err) {
    showStatus(err.message, "error");
  }
});

els.cartItems.addEventListener("change", async (event) => {
  const input = event.target.closest(".qty-input");
  if (!input) return;
  const productId = Number(input.dataset.productId);
  const quantity = Number.parseInt(input.value, 10);
  if (Number.isNaN(quantity)) return;
  try {
    state.cart = await updateCartItemQuantity(productId, quantity);
    renderCart();
  } catch (err) {
    showStatus(err.message, "error");
  }
});

els.cartItems.addEventListener("click", async (event) => {
  const button = event.target.closest(".remove-item-btn");
  if (!button) return;
  const productId = Number(button.dataset.productId);
  try {
    state.cart = await removeCartItem(productId);
    renderCart();
  } catch (err) {
    showStatus(err.message, "error");
  }
});

els.promoForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    state.cart = await applyPromoCode(els.promoInput.value);
    renderCart();
    showStatus(`Promo ${state.cart.promo_code} applied (-${state.cart.discount_percent}%).`, "success");
  } catch (err) {
    showStatus(err.message, "error");
  }
});

els.checkoutBtn.addEventListener("click", () => {
  openCheckoutPanel();
});

els.placeOrderBtn.addEventListener("click", async () => {
  try {
    const order = await submitOrder(els.customerNameInput.value);
    els.checkoutPanel.classList.add("hidden");
    await refreshAll();
    showStatus(`Order ${order.order_number} confirmed for ${formatGel(order.total_gel)}!`, "success");
  } catch (err) {
    showStatus(err.message, "error");
  }
});

refreshAll().catch((err) => {
  showStatus(`Failed to load storefront: ${err.message}`, "error");
});
