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
  activeCategory: "All",
};

const els = {
  productGrid: document.getElementById("product-grid"),
  catalogEmpty: document.getElementById("catalog-empty"),
  categoryTabs: document.getElementById("category-tabs"),
  cartItems: document.getElementById("cart-items"),
  cartBadge: document.getElementById("cart-badge"),
  bagLink: document.getElementById("bag-link"),
  bagCount: document.getElementById("bag-count"),
  cartSubtotal: document.getElementById("cart-subtotal"),
  cartDiscount: document.getElementById("cart-discount"),
  cartTotal: document.getElementById("cart-total"),
  activePromoLabel: document.getElementById("active-promo-label"),
  promoForm: document.getElementById("promo-form"),
  promoInput: document.getElementById("promo-input"),
  checkoutBtn: document.getElementById("checkout-btn"),
  checkoutPanel: document.getElementById("checkout-panel"),
  checkoutPreview: document.getElementById("checkout-preview"),
  cancelCheckoutBtn: document.getElementById("cancel-checkout-btn"),
  customerNameInput: document.getElementById("customer-name-input"),
  placeOrderBtn: document.getElementById("place-order-btn"),
  ordersList: document.getElementById("orders-list"),
  statusBanner: document.getElementById("status-banner"),
};

// Editorial metadata that the catalog API does not carry (origin, roast, format).
const PRODUCT_META = {
  "saperavi-espresso": { origin: "Huila, Colombia · Roasted in Vera", spec: "Dark roast · 250 g" },
  "qvevri-dripper": { origin: "Kakheti clay workshop", spec: "Hand-thrown · 1–2 cups" },
  "guria-black-tea": { origin: "Guria highlands, West Georgia", spec: "Whole leaf · 100 g" },
  "kazbegi-mug": { origin: "Designed in Stepantsminda", spec: "Double-wall · 350 ml" },
  "mtkvari-grinder": { origin: "Tbilisi workshop", spec: "Conical burr · 24 clicks" },
};

const ART_TONES = {
  Coffee: "#1F1915",
  Tea: "#191B15",
  Gear: "#1B1916",
};

const STROKE = 'fill="none" stroke="#C88A4B" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"';
const FAINT = 'fill="none" stroke="#4A4037" stroke-width="1.2" stroke-linecap="round"';

const ARTWORK = {
  coffee: `
    <svg viewBox="0 0 200 140" aria-hidden="true">
      <path d="M72 30h56l6 12v74a6 6 0 0 1-6 6H72a6 6 0 0 1-6-6V42l6-12Z" ${STROKE}/>
      <path d="M66 42h68" ${STROKE}/>
      <path d="M84 30v-6h32v6" ${FAINT}/>
      <ellipse cx="100" cy="80" rx="12" ry="17" ${STROKE}/>
      <path d="M100 63c-5 7 5 27 0 34" ${STROKE}/>
      <path d="M78 108h44" ${FAINT}/>
    </svg>`,
  tea: `
    <svg viewBox="0 0 200 140" aria-hidden="true">
      <path d="M80 44h40l-5 64a6 6 0 0 1-6 5h-18a6 6 0 0 1-6-5l-5-64Z" ${STROKE}/>
      <path d="M82 66h36" ${FAINT}/>
      <path d="M74 118h52" ${STROKE}/>
      <path d="M128 52c16-14 30-10 34 0-10 12-26 12-34 0Z" ${STROKE}/>
      <path d="M128 52c10-2 22-2 34 0" ${FAINT}/>
      <path d="M96 36c-3-6 3-10 0-16M106 36c-3-6 3-10 0-16" ${FAINT}/>
    </svg>`,
  dripper: `
    <svg viewBox="0 0 200 140" aria-hidden="true">
      <path d="M66 40h68l-22 44H88L66 40Z" ${STROKE}/>
      <path d="M58 40h84" ${STROKE}/>
      <path d="M84 52l6 20M100 52v20M116 52l-6 20" ${FAINT}/>
      <path d="M92 84v8h16v-8" ${STROKE}/>
      <path d="M76 98h48l-4 22H80l-4-22Z" ${STROKE}/>
      <path d="M100 96v4" ${FAINT}/>
    </svg>`,
  mug: `
    <svg viewBox="0 0 200 140" aria-hidden="true">
      <rect x="80" y="30" width="40" height="88" rx="8" ${STROKE}/>
      <path d="M78 42h44" ${STROKE}/>
      <path d="M86 30v-6h28v6" ${FAINT}/>
      <path d="M80 92l-10 14 10-2M120 92l10 14-10-2" ${FAINT}/>
      <path d="M90 60l10-10 10 10" ${FAINT}/>
    </svg>`,
  grinder: `
    <svg viewBox="0 0 200 140" aria-hidden="true">
      <path d="M84 52h32v62a4 4 0 0 1-4 4H88a4 4 0 0 1-4-4V52Z" ${STROKE}/>
      <path d="M80 52h40" ${STROKE}/>
      <path d="M100 52V34" ${STROKE}/>
      <path d="M100 34h34" ${STROKE}/>
      <circle cx="138" cy="34" r="5" ${STROKE}/>
      <path d="M84 72h32M84 84h32" ${FAINT}/>
    </svg>`,
};

const ART_BY_SLUG = {
  "saperavi-espresso": "coffee",
  "guria-black-tea": "tea",
  "qvevri-dripper": "dripper",
  "kazbegi-mug": "mug",
  "mtkvari-grinder": "grinder",
};

function artworkFor(product) {
  const key =
    ART_BY_SLUG[product.slug] ||
    { Coffee: "coffee", Tea: "tea", Gear: "dripper" }[product.category] ||
    "coffee";
  return ARTWORK[key];
}

function formatGel(amount) {
  return `${Number(amount).toFixed(2)} ₾`;
}

function stockLabel(stock) {
  if (stock <= 0) return { text: "Sold out", tone: "text-[#C9705A]", dot: "bg-[#C9705A]" };
  if (stock <= 5) return { text: `Only ${stock} left`, tone: "text-copper", dot: "bg-copper" };
  return { text: `In stock · ${stock}`, tone: "text-muted", dot: "bg-[#7E9A6B]" };
}

function showStatus(message, tone = "info") {
  const toneClasses = {
    info: "bg-[#231F1B] text-parchment border border-[#3A322A]",
    success: "bg-[#16201A] text-[#A9CDB0] border border-[#2B4433]",
    error: "bg-[#2A1714] text-[#E7A595] border border-[#5A2A22]",
  };
  els.statusBanner.className = `rounded-lg px-3 py-2 text-[13px] ${toneClasses[tone] || toneClasses.info}`;
  els.statusBanner.textContent = message;
  els.statusBanner.classList.remove("hidden");
}

function renderProducts() {
  els.productGrid.innerHTML = "";
  const visible = state.products.filter(
    (p) => state.activeCategory === "All" || p.category === state.activeCategory
  );
  els.catalogEmpty.classList.toggle("hidden", visible.length > 0);

  for (const product of visible) {
    const meta = PRODUCT_META[product.slug] || { origin: product.category, spec: "" };
    const stock = stockLabel(product.stock);
    const card = document.createElement("article");
    card.className =
      "group rounded-2xl border border-line bg-surface overflow-hidden flex flex-col hover:border-[#433A31] transition-colors";
    card.innerHTML = `
      <div class="product-art relative h-40 border-b border-line" style="background:${ART_TONES[product.category] || "#1B1916"}">
        ${artworkFor(product)}
        <span class="absolute top-3 left-3 rounded-full border border-line bg-canvas/70 px-2.5 py-0.5 text-[11px] text-muted" aria-hidden="true">${product.category}</span>
      </div>
      <div class="p-5 flex flex-col gap-3 flex-1">
        <div>
          <h3 class="font-display text-[18px] leading-snug text-parchment">${product.name_en}</h3>
          <p class="font-ka text-[12.5px] text-copper mt-0.5">${product.name_ka}</p>
        </div>
        <p class="text-[13px] leading-relaxed text-muted">${product.description}</p>
        <p class="text-[11.5px] text-faint" aria-hidden="true">${meta.origin}${meta.spec ? ` · ${meta.spec}` : ""}</p>
        <div class="mt-auto pt-3 border-t border-line flex items-center justify-between gap-3">
          <div>
            <span class="block font-display text-[19px] tabular-nums text-parchment">${formatGel(product.price_gel)}</span>
            <span class="flex items-center gap-1.5 text-[11.5px] ${stock.tone}">
              <span class="w-1.5 h-1.5 rounded-full ${stock.dot}" aria-hidden="true"></span>${stock.text}
            </span>
          </div>
          <button
            type="button"
            data-product-id="${product.id}"
            aria-label="Add ${product.name_en} to Cart"
            class="add-to-cart-btn rounded-lg border border-line bg-raised hover:bg-parchment hover:text-canvas hover:border-parchment text-parchment text-[13px] font-medium px-3.5 py-2 transition-colors"
          >
            Add to Cart
          </button>
        </div>
      </div>
    `;
    els.productGrid.appendChild(card);
  }
}

function renderCart() {
  const { cart } = state;
  const countLabel = `${cart.item_count} item${cart.item_count === 1 ? "" : "s"}`;
  els.cartBadge.textContent = String(cart.item_count);
  els.cartBadge.className = `min-w-[1.5rem] h-6 px-2 inline-flex items-center justify-center rounded-full text-[12px] font-medium tabular-nums ${
    cart.item_count ? "bg-copper text-canvas" : "bg-raised text-muted"
  }`;
  els.bagLink.setAttribute("aria-label", `Shopping bag, ${countLabel}`);
  els.bagCount.textContent = countLabel;
  els.cartSubtotal.textContent = formatGel(cart.subtotal_gel);
  els.cartDiscount.textContent = `-${formatGel(cart.discount_gel)}`;
  els.cartTotal.textContent = formatGel(cart.total_gel);
  els.activePromoLabel.textContent = cart.promo_code
    ? `(${cart.promo_code} -${cart.discount_percent}%)`
    : "";

  if (!cart.items.length) {
    els.cartItems.innerHTML = `<p class="py-6 text-center text-[13px] text-muted">Your cart is empty.</p>`;
    return;
  }

  els.cartItems.innerHTML = "";
  for (const item of cart.items) {
    const row = document.createElement("div");
    row.className = "flex items-center justify-between gap-3 py-3 first:pt-0";
    row.innerHTML = `
      <div class="min-w-0 flex-1">
        <p class="text-[13.5px] font-medium text-parchment truncate">${item.name_en}</p>
        <p class="text-[12px] text-muted truncate"><span class="font-ka">${item.name_ka}</span> · ${formatGel(item.unit_price_gel)}</p>
      </div>
      <div class="flex items-center gap-1">
        <input
          type="number"
          value="${item.quantity}"
          data-product-id="${item.product_id}"
          aria-label="Quantity for ${item.name_en}"
          class="qty-input w-14 rounded-md border border-line bg-raised px-1.5 py-1 text-center text-[13px] tabular-nums text-parchment focus:outline-none focus:border-copper"
        />
        <button
          type="button"
          data-product-id="${item.product_id}"
          aria-label="Remove ${item.name_en}"
          class="remove-item-btn rounded-md p-1.5 text-faint hover:text-[#E7A595] hover:bg-raised transition-colors"
        >
          <svg aria-hidden="true" viewBox="0 0 16 16" class="w-3.5 h-3.5" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"><path d="M4 4l8 8M12 4l-8 8"/></svg>
        </button>
      </div>
    `;
    els.cartItems.appendChild(row);
  }
}

function formatOrderTime(iso) {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  return date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

function renderOrders() {
  if (!state.orders.length) {
    els.ordersList.innerHTML = `<li class="text-faint">No orders placed yet.</li>`;
    return;
  }
  els.ordersList.innerHTML = state.orders
    .slice(0, 5)
    .map(
      (order) =>
        `<li class="flex items-center justify-between gap-3"><span class="min-w-0 truncate"><span class="font-mono text-[11.5px] text-parchment">${order.order_number}</span> <span class="text-muted">(${order.customer_name})</span> <span class="text-faint">${formatOrderTime(order.created_at)}</span></span><span class="tabular-nums text-parchment">${formatGel(order.total_gel)}</span></li>`
    )
    .join("");
}

function renderCategoryTabs() {
  for (const tab of els.categoryTabs.querySelectorAll("[data-category]")) {
    tab.setAttribute("aria-selected", String(tab.dataset.category === state.activeCategory));
  }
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

els.categoryTabs.addEventListener("click", (event) => {
  const tab = event.target.closest("[data-category]");
  if (!tab) return;
  state.activeCategory = tab.dataset.category;
  renderCategoryTabs();
  renderProducts();
});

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

els.cancelCheckoutBtn.addEventListener("click", () => {
  els.checkoutPanel.classList.add("hidden");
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
