
const API_URL = ["localhost", "127.0.0.1"].includes(window.location.hostname)
    ? "http://127.0.0.1:8000"
    : "https://smartpick-ai-backend.onrender.com";

let authToken = sessionStorage.getItem("smartpickAccessToken");
let currentUser = null;
let firstRunSetup = false;
let currentOrderId = null;
let currentOrderStatus = "No active order";
let currentPickingList = [];
let totalItems = 0;
let pickedItems = 0;
let html5QrCode = null;
let scanInProgress = false;
let refillQrCode = null;
let refillScanInProgress = false;
let selectedRefillTask = null;
let refillBarcodeVerified = false;
let forecastProducts = [];
let currentForecastSku = null;

// --------------------------------------------------
// HELPERS
// --------------------------------------------------

function byId(id) {
    return document.getElementById(id);
}

function setText(id, value) {
    const el = byId(id);
    if (el) el.textContent = value ?? "";
}

function makeElement(tag, className, text) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (text !== undefined) el.textContent = text;
    return el;
}

function showMessage(message, type = "info", target = "scanResult") {
    const el = byId(target);
    if (!el) return;
    el.textContent = message;
    el.className = "inline-message " + type;
}

async function apiFetch(path, options = {}) {
    const headers = { ...(options.headers || {}) };
    if (authToken) headers.Authorization = `Bearer ${authToken}`;
    const response = await fetch(`${API_URL}${path}`, { ...options, headers });
    if (response.status === 401 && currentUser) {
        currentUser = null;
        authToken = null;
        sessionStorage.removeItem("smartpickAccessToken");
        byId("appRoot").classList.add("hidden");
        byId("authScreen").classList.remove("hidden");
        showMessage("Your session expired. Please sign in again.", "error", "authMessage");
    }
    return response;
}

function showAuthScreen(setupRequired) {
    firstRunSetup = setupRequired;
    byId("appRoot").classList.add("hidden");
    byId("authScreen").classList.remove("hidden");
    setText("authTitle", setupRequired ? "Create Manager Account" : "Sign in");
    setText(
        "authDescription",
        setupRequired
            ? "Create the first Admin / Manager account. Use a unique password of at least 12 characters."
            : "Use your warehouse account to continue."
    );
    setText("authSubmit", setupRequired ? "Create Manager Account" : "Sign in");
    byId("authPassword").minLength = setupRequired ? 12 : 1;
    byId("authPassword").setAttribute(
        "autocomplete",
        setupRequired ? "new-password" : "current-password"
    );
}

function configureNavigation(role) {
    document.querySelectorAll(".nav-link[data-roles]").forEach(button => {
        const allowedRoles = button.dataset.roles.split(",");
        button.hidden = !allowedRoles.includes(role);
    });
    document.querySelectorAll('[data-go="picking"]').forEach(button => {
        button.hidden = role !== "picker";
    });
    setText("currentUserLabel", `${currentUser.username} · ${role.replace("_", " ")}`);
    setText("pageTitle", role === "stock_filler" ? "Replenishment Dashboard" : "Dashboard");
}

async function enterApplication(user, token) {
    currentUser = user;
    authToken = token;
    sessionStorage.setItem("smartpickAccessToken", token);
    byId("authScreen").classList.add("hidden");
    byId("appRoot").classList.remove("hidden");
    configureNavigation(user.role);
    await checkBackend();

    if (user.role === "stock_filler") {
        showPage("replenishment");
        return;
    }
    if (user.role === "picker") {
        showPage("orders");
        await refreshOrderHistory();
        return;
    }

    showPage("dashboard");
    await Promise.all([
        refreshInventory(),
        refreshOrderHistory(),
        refreshReports(),
        refreshReplenishmentTasks(),
        refreshUsers(),
        refreshForecasting()
    ]);
}

byId("authForm")?.addEventListener("submit", async event => {
    event.preventDefault();
    const username = byId("authUsername").value.trim();
    const password = byId("authPassword").value;
    const endpoint = firstRunSetup ? "/auth/setup" : "/auth/login";

    try {
        const response = await fetch(`${API_URL}${endpoint}`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ username, password })
        });
        const data = await response.json();
        if (!response.ok) {
            showMessage(data.detail || "Unable to authenticate.", "error", "authMessage");
            return;
        }
        await enterApplication(data.user, data.access_token);
    } catch (error) {
        console.error("Authentication error:", error);
        showMessage(
            "Unable to connect to the backend. It may be waking up on Render (up to a minute) — please try again.",
            "error",
            "authMessage"
        );
    }
});

byId("logoutButton")?.addEventListener("click", async () => {
    try {
        if (authToken) await apiFetch("/auth/logout", { method: "POST" });
    } catch (error) {
        console.error("Logout error:", error);
    }
    currentUser = null;
    authToken = null;
    sessionStorage.removeItem("smartpickAccessToken");
    await stopScanner();
    await stopRefillScanner();
    showAuthScreen(false);
    byId("authPassword").value = "";
    setText("authMessage", "");
});

// --------------------------------------------------
// SIDEBAR NAVIGATION
// --------------------------------------------------

const pageInformation = {
    dashboard: ["Dashboard", "Warehouse overview and activity"],
    orders: ["Customer Orders", "Create and process customer orders"],
    route: ["Route Optimization", "Optimized warehouse picking route"],
    picking: ["Barcode Picking", "Scan and confirm warehouse products"],
    summary: ["Picking Summary", "Review current order progress"],
    history: ["Order History", "View and resume previous orders"],
    inventory: ["Inventory", "Warehouse stock and restocking"],
    reports: ["Reports", "Warehouse picking performance"],
    forecasting: ["AI Demand Forecast", "Historical demand and replenishment recommendations"],
    replenishment: ["Replenishment", "Low-stock refill tasks and verification"],
    users: ["User Accounts", "Manage role-based warehouse access"]
};

function showPage(pageName) {
    if (!pageInformation[pageName]) return;
    const navButton = document.querySelector(`.nav-link[data-page="${pageName}"]`);
    if (navButton?.hidden) return;

    document.querySelectorAll(".page").forEach(page => {
        page.classList.remove("active");
    });

    document.querySelectorAll(".nav-link").forEach(button => {
        button.classList.toggle(
            "active",
            button.dataset.page === pageName
        );
    });

    const page = byId(`page-${pageName}`);
    if (page) page.classList.add("active");

    setText("pageTitle", pageInformation[pageName][0]);
    setText("pageSubtitle", pageInformation[pageName][1]);

    byId("sidebar")?.classList.remove("open");

    if (pageName === "history") refreshOrderHistory();
    if (pageName === "inventory") refreshInventory();
    if (pageName === "reports") refreshReports();
    if (pageName === "dashboard") refreshDashboard();
    if (pageName === "summary") updateSummary();
    if (pageName === "replenishment") refreshReplenishmentTasks();
    if (pageName === "users") refreshUsers();
    if (pageName === "forecasting") refreshForecasting();

    window.scrollTo({ top: 0, behavior: "smooth" });
}

function goToPage(pageName) {
    showPage(pageName);
}

document.querySelectorAll(".nav-link").forEach(button => {
    button.addEventListener("click", () => {
        showPage(button.dataset.page);
    });
});

document.querySelectorAll("[data-go]").forEach(button => {
    button.addEventListener("click", () => {
        showPage(button.dataset.go);
    });
});

byId("menuToggle")?.addEventListener("click", () => {
    byId("sidebar")?.classList.toggle("open");
});

// --------------------------------------------------
// BACKEND CONNECTION
// --------------------------------------------------

function setConnectionStatus(text, className = "") {
    // Sidebar indicator (after sign-in) and login-screen indicator (before sign-in).
    ["connectionStatus", "authConnectionStatus"].forEach(id => {
        const el = byId(id);
        if (el) {
            el.textContent = text;
            el.className = className;
        }
    });
}

async function checkBackend(attempt = 0) {
    // Render free tier sleeps when idle; first request can take ~50s to wake.
    const TIMEOUT_MS = 60000;
    const MAX_ATTEMPTS = 3;

    if (attempt > 0) {
        setConnectionStatus(`Waking backend... (try ${attempt + 1})`);
    }

    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), TIMEOUT_MS);

    try {
        const response = await fetch(`${API_URL}/health`, { signal: controller.signal });
        clearTimeout(timer);
        if (!response.ok) throw new Error(`HTTP ${response.status}`);

        setConnectionStatus("Connected", "connection-good");
        return true;
    } catch (error) {
        clearTimeout(timer);
        if (attempt < MAX_ATTEMPTS - 1) {
            await new Promise(resolve => setTimeout(resolve, 5000));
            return checkBackend(attempt + 1);
        }
        setConnectionStatus("Disconnected — backend unreachable", "connection-bad");
        return false;
    }
}

// --------------------------------------------------
// DASHBOARD
// --------------------------------------------------

async function refreshDashboard() {
    await Promise.all([
        refreshReports(),
        refreshLowStockAlerts(),
        refreshRecentOrders()
    ]);

    updateDashboardProgress();
}

function updateDashboardProgress() {
    const percentage = totalItems > 0
        ? Math.round(pickedItems / totalItems * 100)
        : 0;

    setText("dashPicked", `${pickedItems} picked`);
    setText("dashTotal", `${totalItems} total`);
    setText("dashboardOrderStatus", currentOrderStatus);
    setText("pickingProgressLabel", `${percentage}%`);

    const bar = byId("dashProgressBar");
    if (bar) bar.style.width = `${percentage}%`;
}

// --------------------------------------------------
// ORDER CREATION
// --------------------------------------------------

byId("processButton")?.addEventListener("click", processOrder);

async function processOrder() {
    let orderData;

    try {
        orderData = JSON.parse(byId("orderInput").value);
    } catch {
        showMessage("Invalid JSON. Please check your order.", "error", "orderMessage");
        return;
    }

    if (!Array.isArray(orderData.items) || orderData.items.length === 0) {
        showMessage(
            'Please enter an order containing an "items" array.',
            "error",
            "orderMessage"
        );
        return;
    }

    try {
        const response = await apiFetch("/orders", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ items: orderData.items })
        });

        const data = await response.json();

        if (!response.ok) {
            showMessage(
                data.detail || "Unable to process order.",
                "error",
                "orderMessage"
            );
            return;
        }

        currentOrderId = data.order_id;
        currentOrderStatus = data.status || "PENDING";

        if (!currentOrderId) {
            throw new Error("Backend did not return an order ID.");
        }

        if (currentUser?.role === "picker") {
            currentPickingList = data.picking_list || [];
            renderPickingList(currentPickingList);
            renderRoute(currentPickingList);
            setText("currentOrderId", `#${currentOrderId}`);
            showMessage(
                `Order #${currentOrderId} created successfully.`,
                "success",
                "orderMessage"
            );
            showPage("route");
        } else {
            currentPickingList = [];
            showMessage(
                `Order #${currentOrderId} created. It is ready for a picker.`,
                "success",
                "orderMessage"
            );
        }

        if (currentUser?.role === "admin") await refreshInventory();
        await refreshOrderHistory();
        if (currentUser?.role === "admin") await refreshReports();

    } catch (error) {
        console.error("Order creation error:", error);
        showMessage(
            "Could not connect to the backend. Check that FastAPI is running.",
            "error",
            "orderMessage"
        );
    }
}

// --------------------------------------------------
// ROUTE OPTIMIZATION DISPLAY
// --------------------------------------------------

function renderRoute(items) {
    const container = byId("routeList");
    if (!container) return;

    container.innerHTML = "";

    setText(
        "routeOrderLabel",
        currentOrderId ? `Picking route for Order #${currentOrderId}` : "No active order"
    );
    setText("routeStatus", items.length ? "Route ready" : "Waiting");

    if (!items.length) {
        container.appendChild(
            makeElement("p", "empty-state", "No route available.")
        );
        return;
    }

    items.forEach((item, index) => {
        const row = makeElement("div", "route-item");
        const number = makeElement("div", "route-number", index + 1);
        const details = makeElement("div");

        details.appendChild(
            makeElement("strong", "", item.product || item.product_name || item.sku)
        );

        details.appendChild(
            makeElement(
                "p",
                "",
                `SKU: ${item.sku} | Aisle: ${item.aisle} | Rack: ${item.rack} | Bin: ${item.bin} | Quantity: ${item.quantity ?? item.required_quantity}`
            )
        );

        row.append(number, details);
        container.appendChild(row);
    });
}

// --------------------------------------------------
// PICKING LIST
// --------------------------------------------------

function renderPickingList(items) {
    currentPickingList = items || [];

    const container = byId("pickingList");
    if (!container) return;

    container.innerHTML = "";
    totalItems = 0;
    pickedItems = 0;

    currentPickingList.forEach((item, index) => {
        const required = Number(
            item.quantity ?? item.required_quantity ?? 0
        );

        const picked = Number(item.picked_quantity ?? 0);

        totalItems += required;
        pickedItems += picked;

        const card = makeElement("div", "pick-card");

        card.dataset.sku = item.sku;
        card.dataset.required = required;
        card.dataset.picked = picked;

        const product = item.product || item.product_name || item.sku;

        card.appendChild(
            makeElement("h3", "", `${index + 1}. ${product}`)
        );

        card.appendChild(
            makeElement(
                "p",
                "location",
                `Aisle: ${item.aisle} | Rack: ${item.rack} | Bin: ${item.bin}`
            )
        );

        card.appendChild(
            makeElement("p", "", `Required Quantity: ${required}`)
        );

        card.appendChild(
            makeElement("p", "quantity-progress", `Picked: ${picked} / ${required}`)
        );

        const status = picked >= required
            ? "Completed"
            : picked > 0
                ? `${required - picked} Remaining`
                : "Pending";

        card.appendChild(makeElement("p", "pick-status", status));

        if (picked >= required) card.classList.add("completed");

        container.appendChild(card);
    });

    updateProgress();
}

// --------------------------------------------------
// PROGRESS AND SUMMARY
// --------------------------------------------------

function updateProgress() {
    const percentage = totalItems > 0
        ? Math.round(pickedItems / totalItems * 100)
        : 0;

    const bar = byId("progressBar");
    if (bar) bar.style.width = `${percentage}%`;

    setText("progressText", `${percentage}% Completed`);

    updateNextItem();
    updateWarehouseMap();
    updateSummary();
    updateDashboardProgress();

    if (totalItems > 0 && pickedItems === totalItems) {
        currentOrderStatus = "COMPLETED";
        showMessage("All items picked. Order completed!", "success");
    }
}

function updateSummary() {
    setText("summaryOrderId", currentOrderId ? `#${currentOrderId}` : "-");
    setText("summaryTotal", totalItems);
    setText("summaryPicked", pickedItems);
    setText("summaryPending", Math.max(0, totalItems - pickedItems));

    const container = byId("summaryList");
    if (!container) return;

    container.innerHTML = "";

    if (!currentPickingList.length) {
        container.appendChild(
            makeElement("p", "empty-state", "No active order.")
        );
        return;
    }

    currentPickingList.forEach(item => {
        const required = Number(item.quantity ?? item.required_quantity ?? 0);
        const picked = Number(item.picked_quantity ?? 0);

        const row = makeElement("div", "stack-item");
        const info = makeElement("div");

        info.appendChild(
            makeElement("strong", "", item.product || item.product_name || item.sku)
        );
        info.appendChild(
            makeElement("p", "", `SKU: ${item.sku}`)
        );

        row.append(
            info,
            makeElement("strong", "", `${picked} / ${required} picked`)
        );

        container.appendChild(row);
    });
}

// --------------------------------------------------
// NEXT ITEM
// --------------------------------------------------

function updateNextItem() {
    const cards = [...document.querySelectorAll(".pick-card")];

    const next = cards.find(card =>
        Number(card.dataset.picked) < Number(card.dataset.required)
    );

    if (!next) {
        setText("nextProductName", "All Items Picked!");
        setText("nextAisle", "-");
        setText("nextRack", "-");
        setText("nextBin", "-");
        setText("nextQuantity", "0");
        setText("nextInstruction", "Order completed.");
        return;
    }

    const location = next.querySelector(".location")?.textContent || "";

    const aisle = location.match(/Aisle:\s*([A-Z0-9]+)/);
    const rack = location.match(/Rack:\s*([A-Z0-9]+)/);
    const bin = location.match(/Bin:\s*([A-Z0-9]+)/);

    const remaining =
        Number(next.dataset.required) - Number(next.dataset.picked);

    setText("nextProductName", next.querySelector("h3")?.textContent || "-");
    setText("nextAisle", aisle?.[1] || "-");
    setText("nextRack", rack?.[1] || "-");
    setText("nextBin", bin?.[1] || "-");
    setText("nextQuantity", remaining);
    setText("nextInstruction", `Pick ${remaining} more unit(s).`);
}

// --------------------------------------------------
// WAREHOUSE MAP
// --------------------------------------------------

function updateWarehouseMap() {
    document.querySelectorAll(".bin").forEach(bin => {
        bin.classList.remove("active-bin");
    });

    const next = [...document.querySelectorAll(".pick-card")].find(card =>
        Number(card.dataset.picked) < Number(card.dataset.required)
    );

    if (!next) return;

    const location = next.querySelector(".location")?.textContent || "";

    const aisle = location.match(/Aisle:\s*([A-Z0-9]+)/);
    const rack = location.match(/Rack:\s*([A-Z0-9]+)/);
    const bin = location.match(/Bin:\s*([A-Z0-9]+)/);

    if (!aisle || !rack || !bin) return;

    byId(`bin-${aisle[1]}-${rack[1]}-${bin[1]}`)
        ?.classList.add("active-bin");
}

// --------------------------------------------------
// BARCODE SCANNER
// --------------------------------------------------

byId("startScanner")?.addEventListener("click", startScanner);
byId("stopScanner")?.addEventListener("click", stopScanner);

async function startScanner() {
    if (scanInProgress) return;

    if (!currentOrderId) {
        showMessage("Create or resume an order before scanning.", "error");
        return;
    }

    if (pickedItems >= totalItems) {
        showMessage("This order is already completed.", "error");
        return;
    }

    try {
        if (!html5QrCode) {
            html5QrCode = new Html5Qrcode("reader");
        }

        scanInProgress = true;

        await html5QrCode.start(
            { facingMode: "environment" },
            { fps: 10, qrbox: { width: 250, height: 150 } },
            async decodedText => {
                if (!scanInProgress) return;

                await stopScanner();
                await verifyBarcode(decodedText);
            },
            () => {}
        );

        showMessage("Scanner started. Point camera at a barcode.");

    } catch (error) {
        scanInProgress = false;
        console.error(error);
        showMessage("Unable to start camera. Check camera permission.", "error");
    }
}

async function stopScanner() {
    if (!html5QrCode) {
        scanInProgress = false;
        return;
    }

    try {
        const state = html5QrCode.getState();

        if (state === Html5QrcodeScannerState.SCANNING) {
            await html5QrCode.stop();
        }
    } catch (error) {
        console.error("Scanner stop error:", error);
    }

    scanInProgress = false;
}

// --------------------------------------------------
// VERIFY BARCODE AND RECORD PICK
// --------------------------------------------------

async function verifyBarcode(barcode) {
    if (!currentOrderId) {
        showMessage("No active order.", "error");
        return;
    }

    try {
        const scanResponse = await apiFetch("/scan", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ barcode })
        });

        const scanData = await scanResponse.json();

        if (!scanResponse.ok) {
            showMessage(scanData.detail || "Barcode not recognized.", "error");
            return;
        }

        const card = [...document.querySelectorAll(".pick-card")]
            .find(item => item.dataset.sku === scanData.sku);

        if (!card) {
            showMessage(`${scanData.product} is not in this order.`, "error");
            return;
        }

        const required = Number(card.dataset.required);
        const picked = Number(card.dataset.picked);

        if (picked >= required) {
            showMessage("Required quantity already picked.", "error");
            return;
        }

        const pickResponse = await apiFetch("/pick", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                order_id: currentOrderId,
                sku: scanData.sku,
                quantity: 1
            })
        });

        const pickData = await pickResponse.json();

        if (!pickResponse.ok) {
            showMessage(pickData.detail || "Unable to confirm pick.", "error");
            if (currentUser?.role === "admin") await refreshInventory();
            return;
        }

        const newPicked = picked + 1;

        card.dataset.picked = newPicked;
        pickedItems++;

        const progress = card.querySelector(".quantity-progress");
        const status = card.querySelector(".pick-status");

        if (progress) {
            progress.textContent = `Picked: ${newPicked} / ${required}`;
        }

        if (newPicked >= required) {
            if (status) status.textContent = "Completed";
            card.classList.add("completed");
        } else {
            if (status) status.textContent = `${required - newPicked} Remaining`;
        }

        currentOrderStatus = pickData.status || (
            pickedItems === totalItems ? "COMPLETED" : "PARTIALLY PICKED"
        );

        showMessage(
            `${scanData.product} picked successfully. Stock remaining: ${pickData.remaining_stock}`,
            "success"
        );

        updateProgress();

        if (currentUser?.role === "admin") {
            await refreshInventory();
            await refreshReports();
        }
        await refreshOrderHistory();

    } catch (error) {
        console.error("Pick error:", error);
        showMessage("Backend connection error.", "error");
    }
}

// --------------------------------------------------
// ORDER HISTORY
// --------------------------------------------------

byId("refreshHistory")?.addEventListener("click", refreshOrderHistory);

async function refreshOrderHistory() {
    try {
        const response = await apiFetch("/orders");
        const data = await response.json();

        if (!response.ok) throw new Error(data.detail || "History unavailable");

        const container = byId("orderHistory");
        if (!container) return;

        container.innerHTML = "";

        const orders = data.orders || [];

        if (!orders.length) {
            container.appendChild(
                makeElement("p", "empty-state", "No orders recorded yet.")
            );
            return;
        }

        orders.forEach(order => {
            const orderId = order.order_id ?? order.id;

            const row = makeElement("div", "stack-item");
            const info = makeElement("div");

            info.appendChild(
                makeElement("strong", "", `Order #${orderId}`)
            );

            info.appendChild(
                makeElement("p", "", `Date: ${order.created_at || "-"}`)
            );

            info.appendChild(
                makeElement("p", "", `Status: ${order.status || "-"}`)
            );

            info.appendChild(
                makeElement(
                    "p",
                    "",
                    `Picked: ${order.picked_items ?? 0} / ${order.total_items ?? 0}`
                )
            );

            row.appendChild(info);
            if (currentUser?.role === "picker") {
                const button = makeElement("button", "secondary-button", "View / Resume");
                button.addEventListener("click", () => loadOrder(orderId));
                row.appendChild(button);
            }
            container.appendChild(row);
        });

    } catch (error) {
        console.error("Order history error:", error);
        const container = byId("orderHistory");
        if (container) container.textContent = "Unable to load order history.";
    }
}

// --------------------------------------------------
// LOAD AND RESUME AN EXISTING ORDER
// --------------------------------------------------

async function loadOrder(orderId) {
    if (currentUser?.role !== "picker") return;

    try {
        const response = await apiFetch(`/orders/${orderId}`);
        const data = await response.json();

        if (!response.ok) {
            showMessage(data.detail || "Unable to load order.", "error");
            return;
        }

        const order = data.order || data;
        const items = order.items || data.items || [];

        if (!items.length) {
            showMessage("No order items found.", "error");
            return;
        }

        currentOrderId = order.order_id ?? order.id ?? orderId;
        currentOrderStatus = order.status || "PENDING";

        // Convert saved order item fields into the picking-list format.
        currentPickingList = items.map(item => ({
            sku: item.sku,
            product: item.product || item.product_name || item.name || item.sku,
            quantity: Number(item.required_quantity ?? item.quantity ?? 0),
            picked_quantity: Number(item.picked_quantity ?? 0),
            aisle: item.aisle,
            rack: item.rack,
            bin: item.bin
        }));

        setText("currentOrderId", `#${currentOrderId}`);

        renderPickingList(currentPickingList);
        renderRoute(currentPickingList);

        const details = byId("orderDetails");
        if (details) {
            details.textContent =
                `Loaded Order #${currentOrderId} — ${currentOrderStatus}`;
        }

        showMessage(`Order #${currentOrderId} loaded successfully.`, "success");

        showPage("picking");
        if (currentUser?.role === "admin") await refreshInventory();

    } catch (error) {
        console.error("Load order error:", error);
        showMessage("Unable to load order from backend.", "error");
    }
}

// --------------------------------------------------
// INVENTORY
// --------------------------------------------------

async function refreshInventory() {
    try {
        const response = await apiFetch("/inventory");
        const data = await response.json();

        if (!response.ok) throw new Error("Inventory unavailable");

        const container = byId("inventoryList");
        if (!container) return;

        container.innerHTML = "";

        (data.inventory || []).forEach(product => {
            const row = makeElement("div", "inventory-item");
            const info = makeElement("div");

            info.appendChild(makeElement("strong", "", product.name));
            info.appendChild(makeElement(
                "p",
                "",
                `SKU: ${product.sku} · Aisle ${product.aisle} · Rack ${product.rack} · Bin ${product.bin}`
            ));
            info.appendChild(makeElement(
                "p",
                "",
                `Minimum: ${product.minimum_stock} · Maximum: ${product.maximum_stock ?? "Not set"}`
            ));

            const stock = makeElement("strong", "", `Stock: ${product.stock}`);
            stock.className = product.status === "LOW STOCK"
                ? "scan-error"
                : "scan-success";

            row.append(info, stock);
            container.appendChild(row);
        });

        await refreshLowStockAlerts();

    } catch (error) {
        console.error("Inventory error:", error);
        const container = byId("inventoryList");
        if (container) container.textContent = "Unable to load inventory.";
    }
}

// --------------------------------------------------
// LOW STOCK ALERTS
// --------------------------------------------------

async function refreshLowStockAlerts() {
    try {
        const response = await apiFetch("/low-stock");
        const data = await response.json();

        if (!response.ok) throw new Error("Low stock unavailable");

        const alerts = data.alerts || [];

        ["lowStockAlerts", "dashboardLowStock"].forEach(id => {
            const container = byId(id);
            if (!container) return;

            container.innerHTML = "";

            if (!alerts.length) {
                container.appendChild(
                    makeElement("p", "empty-state", "No low-stock products.")
                );
                return;
            }

            alerts.forEach(product => {
                container.appendChild(
                    makeElement(
                        "div",
                        "stack-item",
                        `⚠ ${product.name}: ${product.stock} units remaining`
                    )
                );
            });
        });

    } catch (error) {
        console.error("Low stock error:", error);
    }
}

// --------------------------------------------------
// RESTOCK
// --------------------------------------------------

byId("restockButton")?.addEventListener("click", restockProduct);

async function restockProduct() {
    const sku = byId("restockSku")?.value.trim();
    const quantity = Number(byId("restockQuantity")?.value);

    if (!sku || !Number.isInteger(quantity) || quantity <= 0) {
        alert("Enter a valid SKU and quantity.");
        return;
    }

    try {
        const response = await apiFetch("/restock", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ sku, quantity })
        });

        const data = await response.json();

        if (!response.ok) {
            alert(data.detail || "Restocking failed.");
            return;
        }

        alert(
            `${data.product} restocked successfully. Current stock: ${data.current_stock}`
        );

        byId("restockSku").value = "";
        byId("restockQuantity").value = "";

        await refreshInventory();

    } catch (error) {
        console.error("Restock error:", error);
        alert("Unable to connect to backend.");
    }
}

// --------------------------------------------------
// REPORTS
// --------------------------------------------------

byId("refreshReports")?.addEventListener("click", refreshReports);

async function refreshReports() {
    try {
        const response = await apiFetch("/reports");
        const data = await response.json();

        if (!response.ok) throw new Error("Reports unavailable");

        setText("reportTotalOrders", data.total_orders ?? 0);
        setText("reportCompletedOrders", data.completed_orders ?? 0);
        setText("reportPendingOrders", data.pending_orders ?? 0);
        setText("reportPartialOrders", data.partially_picked_orders ?? 0);
        setText("reportTotalItems", data.total_items ?? 0);
        setText("reportPickedItems", data.picked_items ?? 0);
        setText("reportPendingItems", data.pending_items ?? 0);
        setText("reportPickingPercentage", `${data.picking_percentage ?? 0}%`);
        setText("reportReplenishmentTasks", data.total_replenishment_tasks ?? 0);
        setText("reportCompletedRefills", data.completed_replenishment_tasks ?? 0);
        setText("reportReplenishedUnits", data.replenished_units ?? 0);

        setText("dashOrders", data.total_orders ?? 0);
        setText("dashCompleted", data.completed_orders ?? 0);
        setText("dashPending", data.pending_orders ?? 0);
        setText("dashPercentage", `${data.picking_percentage ?? 0}%`);

    } catch (error) {
        console.error("Reports error:", error);
    }
}

// --------------------------------------------------
// RECENT ORDERS ON DASHBOARD
// --------------------------------------------------

async function refreshRecentOrders() {
    try {
        const response = await apiFetch("/orders");
        const data = await response.json();

        if (!response.ok) throw new Error("Orders unavailable");

        const container = byId("dashboardRecentOrders");
        if (!container) return;

        container.innerHTML = "";

        const orders = (data.orders || []).slice(0, 5);

        if (!orders.length) {
            container.appendChild(
                makeElement("p", "empty-state", "No orders recorded yet.")
            );
            return;
        }

        orders.forEach(order => {
            const id = order.order_id ?? order.id;
            const row = makeElement("div", "stack-item");
            const info = makeElement("div");

            info.appendChild(makeElement("strong", "", `Order #${id}`));
            info.appendChild(
                makeElement("p", "", `${order.status || "-"} | ${order.picked_items ?? 0}/${order.total_items ?? 0} picked`)
            );

            row.appendChild(info);
            if (currentUser?.role === "picker") {
                const button = makeElement("button", "text-button", "View");
                button.addEventListener("click", () => loadOrder(id));
                row.appendChild(button);
            }
            container.appendChild(row);
        });

    } catch (error) {
        console.error("Recent orders error:", error);
    }
}

// --------------------------------------------------
// REPLENISHMENT TASKS AND BARCODE-VERIFIED REFILLS
// --------------------------------------------------

byId("refreshReplenishment")?.addEventListener("click", refreshReplenishmentTasks);
byId("taskSearch")?.addEventListener("input", renderReplenishmentTasks);
byId("taskStatusFilter")?.addEventListener("change", renderReplenishmentTasks);
byId("startRefillScanner")?.addEventListener("click", startRefillScanner);
byId("stopRefillScanner")?.addEventListener("click", stopRefillScanner);
byId("confirmRefill")?.addEventListener("click", confirmRefill);

let replenishmentTasks = [];

async function refreshReplenishmentTasks() {
    try {
        const response = await apiFetch("/replenishment/tasks");
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || "Unable to load replenishment tasks");

        replenishmentTasks = data.tasks || [];
        const stats = data.stats || {};
        setText("refillPending", stats.pending ?? 0);
        setText("refillInProgress", stats.in_progress ?? 0);
        setText("refillCompletedToday", stats.completed_today ?? 0);
        setText("refillUnitsToday", stats.units_replenished_today ?? 0);
        setText(
            "replenishmentHeading",
            currentUser?.role === "stock_filler"
                ? "Stock Filler Dashboard"
                : "Replenishment Dashboard"
        );
        setText(
            "replenishmentDescription",
            currentUser?.role === "stock_filler"
                ? "Review assigned refill tasks, verify each barcode, and record the quantity added."
                : "Monitor automatically generated refill work and Stock Filler activity."
        );
        renderReplenishmentTasks();
    } catch (error) {
        console.error("Replenishment task error:", error);
        const container = byId("replenishmentTaskList");
        if (container) container.textContent = "Unable to load replenishment tasks.";
    }
}

function renderReplenishmentTasks() {
    const container = byId("replenishmentTaskList");
    if (!container) return;
    container.innerHTML = "";

    const search = (byId("taskSearch")?.value || "").trim().toLowerCase();
    const statusFilter = byId("taskStatusFilter")?.value || "ALL";
    const filteredTasks = replenishmentTasks.filter(task => {
        const searchable = [
            task.product_name, task.sku, task.expected_barcode, task.aisle,
            task.rack, task.bin, task.assigned_username
        ].join(" ").toLowerCase();
        return (statusFilter === "ALL" || task.status === statusFilter)
            && searchable.includes(search);
    });

    if (!filteredTasks.length) {
        container.appendChild(
            makeElement("p", "empty-state", "No replenishment tasks match this filter.")
        );
        return;
    }

    filteredTasks.forEach(task => {
        const card = makeElement("article", "task-card");
        const details = makeElement("div");
        const statusClass = task.status.toLowerCase().replace("_", "-");
        details.appendChild(makeElement("h3", "", task.product_name));
        details.appendChild(makeElement(
            "p",
            "",
            `Task #${task.task_id} · Created ${task.created_at}`
        ));
        details.appendChild(makeElement(
            "p",
            "",
            `SKU: ${task.sku} · Barcode: ${task.expected_barcode}`
        ));
        details.appendChild(makeElement(
            "p",
            "",
            `Aisle ${task.aisle} · Rack ${task.rack} · Bin ${task.bin}`
        ));
        details.appendChild(makeElement(
            "p",
            "",
            `Stock: ${task.current_stock} · Suggested refill: ${task.suggested_quantity} units`
        ));
        details.appendChild(makeElement(
            "p",
            "user-role-label",
            `Assigned to: ${task.assigned_username || "Unassigned"}`
        ));
        if (task.source === "FORECAST") {
            details.appendChild(makeElement(
                "p",
                "forecast-task-origin",
                "AI demand forecast recommendation"
            ));
        }

        const actions = makeElement("div", "task-card-actions");
        actions.appendChild(makeElement(
            "span",
            `task-status ${statusClass}`,
            task.status.replace("_", " ")
        ));
        if (task.status !== "COMPLETED") {
            const button = makeElement(
                "button",
                "primary-button",
                task.status === "PENDING" ? "Start Task" : "Continue Task"
            );
            button.type = "button";
            button.addEventListener("click", () => openReplenishmentTask(task));
            actions.appendChild(button);
        } else {
            actions.appendChild(makeElement(
                "span",
                "muted",
                `Added ${task.actual_quantity} units`
            ));
        }

        card.append(details, actions);
        container.appendChild(card);
    });
}

async function openReplenishmentTask(task) {
    try {
        const response = await apiFetch(
            `/replenishment/tasks/${task.task_id}/start`,
            { method: "POST" }
        );
        const data = await response.json();
        if (!response.ok) {
            showMessage(data.detail || "Unable to start task.", "error", "replenishmentMessage");
            return;
        }

        showMessage("", "info", "replenishmentMessage");
        selectedRefillTask = data.task;
        refillBarcodeVerified = false;
        byId("refillWorkflow").hidden = false;
        setText("refillTaskStatus", selectedRefillTask.status);
        setText("refillProductName", selectedRefillTask.product_name);
        setText("refillProductSku", `SKU: ${selectedRefillTask.sku}`);
        setText("refillAisle", selectedRefillTask.aisle);
        setText("refillRack", selectedRefillTask.rack);
        setText("refillBin", selectedRefillTask.bin);
        setText("refillExpectedBarcode", selectedRefillTask.expected_barcode);
        setText("refillCurrentStock", selectedRefillTask.current_stock);
        setText("refillSuggestedQuantity", selectedRefillTask.suggested_quantity);
        byId("refillQuantity").value = "";
        byId("refillQuantity").disabled = true;
        byId("confirmRefill").disabled = true;
        showMessage("Scan the expected product barcode to enable refill confirmation.",
            "info", "refillScanResult");
        byId("refillWorkflow").scrollIntoView({ behavior: "smooth", block: "start" });
        await refreshReplenishmentTasks();
    } catch (error) {
        console.error("Starting replenishment task failed:", error);
        showMessage("Unable to start replenishment task.", "error", "replenishmentMessage");
    }
}

async function startRefillScanner() {
    if (refillScanInProgress) return;
    if (!selectedRefillTask) {
        showMessage("Start a task before scanning.", "error", "refillScanResult");
        return;
    }
    if (!window.Html5Qrcode) {
        showMessage("Barcode scanner library is unavailable.", "error", "refillScanResult");
        return;
    }

    try {
        if (!refillQrCode) refillQrCode = new Html5Qrcode("refillReader");
        refillScanInProgress = true;
        await refillQrCode.start(
            { facingMode: "environment" },
            { fps: 10, qrbox: { width: 250, height: 150 } },
            async decodedText => {
                if (!refillScanInProgress) return;
                await stopRefillScanner();
                await verifyRefillBarcode(decodedText);
            },
            () => {}
        );
        showMessage("Scanner started. Scan the expected product barcode.",
            "info", "refillScanResult");
    } catch (error) {
        refillScanInProgress = false;
        console.error("Refill scanner start error:", error);
        showMessage("Unable to start camera. Check camera permission.",
            "error", "refillScanResult");
    }
}

async function stopRefillScanner() {
    if (!refillQrCode) {
        refillScanInProgress = false;
        return;
    }
    try {
        if (refillQrCode.getState() === Html5QrcodeScannerState.SCANNING) {
            await refillQrCode.stop();
        }
    } catch (error) {
        console.error("Refill scanner stop error:", error);
    }
    refillScanInProgress = false;
}

async function verifyRefillBarcode(barcode) {
    if (!selectedRefillTask) return;
    refillBarcodeVerified = false;
    byId("refillQuantity").disabled = true;
    byId("refillQuantity").value = "";
    byId("confirmRefill").disabled = true;

    try {
        const response = await apiFetch(
            `/replenishment/tasks/${selectedRefillTask.task_id}/verify`,
            {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ barcode })
            }
        );
        const data = await response.json();
        if (!response.ok) {
            showMessage(data.detail || "Barcode does not match this task.",
                "error", "refillScanResult");
            return;
        }
        refillBarcodeVerified = true;
        byId("refillQuantity").disabled = false;
        byId("confirmRefill").disabled = false;
        showMessage(data.message || "Barcode verified. Enter the refill quantity.",
            "success", "refillScanResult");
        byId("refillQuantity").focus();
    } catch (error) {
        console.error("Refill barcode verification failed:", error);
        showMessage("Unable to verify barcode with the backend.",
            "error", "refillScanResult");
    }
}

async function confirmRefill() {
    if (!selectedRefillTask || !refillBarcodeVerified) {
        showMessage("Verify the product barcode before confirming.",
            "error", "refillScanResult");
        return;
    }
    const quantity = Number(byId("refillQuantity").value);
    if (!Number.isInteger(quantity) || quantity <= 0) {
        showMessage("Enter a positive whole-number refill quantity.",
            "error", "refillScanResult");
        return;
    }

    byId("confirmRefill").disabled = true;
    try {
        const response = await apiFetch(
            `/replenishment/tasks/${selectedRefillTask.task_id}/confirm`,
            {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    barcode: selectedRefillTask.expected_barcode,
                    quantity
                })
            }
        );
        const data = await response.json();
        if (!response.ok) {
            showMessage(data.detail || "Unable to confirm refill.",
                "error", "refillScanResult");
            byId("confirmRefill").disabled = false;
            return;
        }

        await stopRefillScanner();
        refillBarcodeVerified = false;
        selectedRefillTask = null;
        byId("refillWorkflow").hidden = true;
        await refreshReplenishmentTasks();
        showMessage(
            `${data.actual_quantity} units of ${data.sku} added. Current stock: ${data.current_stock}.`,
            "success",
            "replenishmentMessage"
        );
        if (currentUser?.role === "admin") await refreshInventory();
    } catch (error) {
        console.error("Refill confirmation failed:", error);
        showMessage("Unable to confirm refill with the backend.",
            "error", "refillScanResult");
        byId("confirmRefill").disabled = false;
    }
}

// --------------------------------------------------
// MANAGER DEMAND FORECASTING
// --------------------------------------------------

byId("generateForecast")?.addEventListener("click", generateForecast);
byId("backfillForecastDemand")?.addEventListener("click", backfillForecastDemand);
byId("refreshForecastRecommendations")?.addEventListener(
    "click",
    refreshForecastRecommendations
);
byId("refreshForecastHistory")?.addEventListener("click", refreshForecastHistory);
byId("forecastSearch")?.addEventListener("input", renderForecastProducts);
byId("forecastSkuFilter")?.addEventListener("input", renderForecastProducts);
byId("forecastRiskFilter")?.addEventListener("change", renderForecastProducts);
byId("forecastPeriod")?.addEventListener("change", renderForecastProducts);
byId("forecastSettingsForm")?.addEventListener("submit", saveForecastSettings);

async function refreshForecasting() {
    if (currentUser?.role !== "admin") return;
    await Promise.all([
        refreshForecastDashboard(),
        refreshForecastRecommendations(),
        refreshForecastHistory(),
        refreshForecastSettings()
    ]);
}

async function refreshForecastDashboard() {
    try {
        const response = await apiFetch("/forecast/dashboard");
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || "Forecast dashboard unavailable");

        forecastProducts = data.products || [];
        const summary = data.summary || {};
        setText("forecastDataDefinition", data.demand_definition || "");
        setText("forecastReadyCount", summary.products_with_sufficient_data ?? 0);
        setText("forecastInsufficientCount", summary.products_without_sufficient_data ?? 0);
        setText("forecastRiskCount", summary.products_at_stockout_risk ?? 0);
        setText("forecastTrendCount", summary.products_increasing_demand ?? 0);
        setText("forecastPendingCount", summary.pending_recommendations ?? 0);
        setText(
            "forecastConfidence",
            summary.average_confidence_score == null
                ? "—"
                : `${summary.average_confidence_score}%`
        );

        const accuracy = summary.accuracy || {};
        if (accuracy.available) {
            const wape = accuracy.wape == null
                ? "WAPE unavailable"
                : `WAPE ${accuracy.wape.toFixed(1)}%`;
            setText(
                "forecastAccuracy",
                `Accuracy: MAE ${accuracy.mae.toFixed(2)} · ${wape}`
            );
        } else {
            setText(
                "forecastAccuracy",
                `Accuracy: ${accuracy.message || "not enough data yet"}`
            );
        }

        const run = data.latest_run;
        setText(
            "forecastRunLabel",
            run
                ? `Latest run ${run.generated_at} by ${run.generated_by_username || "system"} · demand through ${run.data_through_date || "unknown"}`
                : "No forecast run yet. Generate one to see forecasts; insufficient history is reported without estimates."
        );
        renderForecastProducts();
        if (!forecastProducts.some(item => item.sku === currentForecastSku)) {
            currentForecastSku = forecastProducts.length
                ? forecastProducts[0].sku
                : null;
        }
        if (currentForecastSku) {
            await loadForecastProductDetail(currentForecastSku);
        } else {
            clearForecastDetail();
        }
    } catch (error) {
        console.error("Forecast dashboard error:", error);
        showMessage(error.message || "Unable to load forecast dashboard.", "error", "forecastMessage");
    }
}

function renderForecastProducts() {
    const body = byId("forecastProductsBody");
    if (!body) return;
    body.replaceChildren();

    const search = (byId("forecastSearch")?.value || "").trim().toLowerCase();
    const skuSearch = (byId("forecastSkuFilter")?.value || "").trim().toLowerCase();
    const selectedRisk = byId("forecastRiskFilter")?.value || "ALL";
    const period = Number(byId("forecastPeriod")?.value || 30);
    const filtered = forecastProducts.filter(product => {
        const matchesSearch = [
            product.name, product.barcode
        ].join(" ").toLowerCase().includes(search);
        const matchesSku = product.sku.toLowerCase().includes(skuSearch);
        const matchesRisk = selectedRisk === "ALL"
            || product.stockout_risk === selectedRisk;
        return matchesSearch && matchesSku && matchesRisk;
    });

    if (!filtered.length) {
        const row = makeElement("tr");
        const cell = makeElement(
            "td",
            "empty-state",
            "No products match the current filters."
        );
        cell.colSpan = 7;
        row.appendChild(cell);
        body.appendChild(row);
        return;
    }

    filtered.forEach(product => {
        const row = makeElement("tr", "forecast-product-row");
        const identity = makeElement("td");
        const name = makeElement("button", "text-button forecast-product-name", product.name);
        name.type = "button";
        name.addEventListener("click", () => loadForecastProductDetail(product.sku));
        identity.append(name, makeElement("small", "forecast-sku", product.sku));

        const prediction = product[`predicted_${period}_day`];
        const riskClass = (product.stockout_risk || "NO DEMAND DATA")
            .toLowerCase().replaceAll(" ", "-");
        const method = product.forecast_method
            ? `${product.forecast_method.replaceAll("_", " ")} · ${product.confidence_level} (${product.confidence_score}%)`
            : "Insufficient data";
        const values = [
            identity,
            makeElement("td", "", product.current_stock),
            makeElement("td", "", prediction == null ? "—" : `${prediction} units`),
            makeElement(
                "td",
                "",
                product.estimated_days_until_stockout == null
                    ? "—"
                    : `${product.estimated_days_until_stockout} days`
            ),
            makeElement("td"),
            makeElement(
                "td",
                "",
                product.recommended_replenishment_quantity > 0
                    ? `${product.recommended_replenishment_quantity} units`
                    : "—"
            ),
            makeElement("td", "forecast-method", method)
        ];
        values[4].appendChild(
            makeElement("span", `forecast-risk forecast-risk-${riskClass}`, product.stockout_risk)
        );
        row.append(...values);
        row.addEventListener("click", event => {
            if (event.target.closest("button")) return;
            loadForecastProductDetail(product.sku);
        });
        body.appendChild(row);
    });
}

function clearForecastDetail() {
    setText("forecastDetailHeading", "Choose a product from the forecast table.");
    const detail = byId("forecastProductDetail");
    if (detail) detail.textContent = "Product forecast details will appear here.";
    drawDemandChart(byId("forecastDailyChart"), [], [], "Select a product to view demand.");
    drawWeeklyDemandChart(byId("forecastWeeklyChart"), [], [], "Select a product to view demand.");
}

async function loadForecastProductDetail(sku) {
    if (!sku) return;
    try {
        const response = await apiFetch(`/forecast/products/${encodeURIComponent(sku)}`);
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || "Product forecast unavailable");
        currentForecastSku = sku;
        renderForecastProductDetail(data);
    } catch (error) {
        console.error("Product forecast error:", error);
        showMessage(error.message || "Unable to load product forecast.", "error", "forecastMessage");
    }
}

function renderForecastProductDetail(data) {
    const product = data.product || {};
    const history = data.demand_history || [];
    const predictions = data.daily_forecast || [];
    setText(
        "forecastDetailHeading",
        `${product.name} · ${product.sku} · Aisle ${product.aisle}, Rack ${product.rack}, Bin ${product.bin}`
    );

    const detail = byId("forecastProductDetail");
    detail.replaceChildren();
    const grid = makeElement("div", "forecast-detail-grid");
    const items = [
        ["Forecast status", product.forecast_status],
        ["Forecast method", product.forecast_method?.replaceAll("_", " ") || "Not available"],
        ["Confidence", product.confidence_level
            ? `${product.confidence_level} (${product.confidence_score}%)`
            : "Not available"],
        ["Historical average", product.historical_average_daily_demand == null
            ? "Not available"
            : `${product.historical_average_daily_demand.toFixed(2)} units/day`],
        ["Predicted daily demand", product.predicted_daily_demand == null
            ? "Not available"
            : `${product.predicted_daily_demand.toFixed(2)} units/day`],
        ["Demand trend", product.demand_trend || "Not available"],
        ["Lead-time demand", product.lead_time_demand == null
            ? "Not available"
            : `${product.lead_time_demand} units`],
        ["Safety stock", product.safety_stock == null
            ? "Not available"
            : `${product.safety_stock} units`],
        ["Reorder point", product.reorder_point == null
            ? "Not available"
            : `${product.reorder_point} units`],
        ["Maximum stock", product.maximum_stock ?? "Not configured"],
        ["Pending replenishment", `${product.pending_replenishment_quantity ?? 0} units`],
        ["Demand observations", `${product.demand_days ?? 0} positive days across ${product.history_days ?? 0} days`]
    ];
    items.forEach(([label, value]) => {
        const item = makeElement("div", "forecast-detail-item");
        item.append(
            makeElement("span", "", label),
            makeElement("strong", "", value ?? "—")
        );
        grid.appendChild(item);
    });
    detail.appendChild(grid);
    if (product.forecast_status === "INSUFFICIENT_DATA") {
        detail.appendChild(makeElement(
            "p",
            "forecast-no-data",
            "Not enough historical demand is available for a reliable prediction. No forecast quantity is being estimated."
        ));
    }
    setText(
        "forecastDailyChartLabel",
        `${product.name}: historical daily demand and next 30 days`
    );
    drawDemandChart(byId("forecastDailyChart"), history, predictions);
    drawWeeklyDemandChart(byId("forecastWeeklyChart"), history, predictions);
}

function drawDemandChart(canvas, history, predictions, emptyMessage) {
    if (!canvas) return;
    const context = prepareForecastCanvas(canvas);
    const actualValues = history.map(point => point.actual_demand);
    const predictedValues = predictions.map(point => point.predicted_demand);
    if (!actualValues.length && !predictedValues.length) {
        drawChartMessage(context, canvas, emptyMessage || "No demand data is available.");
        return;
    }
    const totalLength = actualValues.length + predictedValues.length;
    const actual = actualValues.concat(Array(predictedValues.length).fill(null));
    const forecast = Array(actualValues.length).fill(null).concat(predictedValues);
    drawLineSeries(context, canvas, [
        { label: "Actual", color: "#2563eb", values: actual },
        { label: "Forecast", color: "#f59e0b", values: forecast }
    ], totalLength);
    drawChartDateLabels(context, canvas, history, predictions);
}

function drawWeeklyDemandChart(canvas, history, predictions, emptyMessage) {
    if (!canvas) return;
    const context = prepareForecastCanvas(canvas);
    const weeks = new Map();
    const addToWeek = (point, type) => {
        const dateValue = point.date || point.forecast_date;
        const week = mondayOfWeek(dateValue);
        if (!weeks.has(week)) weeks.set(week, { actual: 0, predicted: 0 });
        weeks.get(week)[type] += type === "actual"
            ? point.actual_demand
            : point.predicted_demand;
    };
    history.forEach(point => addToWeek(point, "actual"));
    predictions.forEach(point => addToWeek(point, "predicted"));
    const labels = Array.from(weeks.keys()).sort();
    if (!labels.length) {
        drawChartMessage(context, canvas, emptyMessage || "No demand data is available.");
        return;
    }

    const width = canvas.clientWidth;
    const height = canvas.clientHeight;
    const left = 38;
    const right = 12;
    const top = 18;
    const bottom = 34;
    const plotWidth = width - left - right;
    const plotHeight = height - top - bottom;
    const maxValue = Math.max(
        1,
        ...labels.flatMap(label => [
            weeks.get(label).actual,
            weeks.get(label).predicted
        ])
    );
    drawChartGrid(context, left, top, plotWidth, plotHeight, maxValue);
    const groupWidth = plotWidth / labels.length;
    const barWidth = Math.max(2, Math.min(12, groupWidth * 0.32));
    labels.forEach((label, index) => {
        const groupCenter = left + groupWidth * (index + 0.5);
        const values = weeks.get(label);
        const actualHeight = values.actual / maxValue * plotHeight;
        const predictedHeight = values.predicted / maxValue * plotHeight;
        context.fillStyle = "#2563eb";
        context.fillRect(
            groupCenter - barWidth - 1,
            top + plotHeight - actualHeight,
            barWidth,
            actualHeight
        );
        context.fillStyle = "#f59e0b";
        context.fillRect(
            groupCenter + 1,
            top + plotHeight - predictedHeight,
            barWidth,
            predictedHeight
        );
        if (index % Math.max(1, Math.ceil(labels.length / 6)) === 0) {
            context.fillStyle = "#64748b";
            context.font = "10px sans-serif";
            context.textAlign = "center";
            context.fillText(label.slice(5), groupCenter, height - 10);
        }
    });
    drawChartLegend(context, width);
}

function prepareForecastCanvas(canvas) {
    const width = canvas.clientWidth || 400;
    const height = canvas.clientHeight || 240;
    const pixelRatio = window.devicePixelRatio || 1;
    canvas.width = width * pixelRatio;
    canvas.height = height * pixelRatio;
    const context = canvas.getContext("2d");
    context.scale(pixelRatio, pixelRatio);
    context.clearRect(0, 0, width, height);
    return context;
}

function drawChartMessage(context, canvas, message) {
    context.fillStyle = "#64748b";
    context.font = "13px sans-serif";
    context.textAlign = "center";
    context.fillText(message, canvas.clientWidth / 2, canvas.clientHeight / 2);
}

function drawChartGrid(context, left, top, width, height, maxValue) {
    context.font = "10px sans-serif";
    context.textAlign = "right";
    for (let index = 0; index <= 4; index += 1) {
        const y = top + height * index / 4;
        const value = Math.round(maxValue * (4 - index) / 4);
        context.strokeStyle = "#e7edf5";
        context.beginPath();
        context.moveTo(left, y);
        context.lineTo(left + width, y);
        context.stroke();
        context.fillStyle = "#64748b";
        context.fillText(String(value), left - 6, y + 3);
    }
}

function drawLineSeries(context, canvas, series, totalLength) {
    const width = canvas.clientWidth;
    const height = canvas.clientHeight;
    const left = 38;
    const right = 12;
    const top = 28;
    const bottom = 28;
    const plotWidth = width - left - right;
    const plotHeight = height - top - bottom;
    const values = series.flatMap(item => item.values).filter(Number.isFinite);
    const maxValue = Math.max(1, ...values);
    drawChartGrid(context, left, top, plotWidth, plotHeight, maxValue);
    series.forEach(item => {
        context.strokeStyle = item.color;
        context.lineWidth = 2;
        context.beginPath();
        let isDrawing = false;
        item.values.forEach((value, index) => {
            if (!Number.isFinite(value)) {
                isDrawing = false;
                return;
            }
            const x = left + (totalLength <= 1
                ? 0
                : index / (totalLength - 1) * plotWidth);
            const y = top + plotHeight - value / maxValue * plotHeight;
            if (!isDrawing) {
                context.moveTo(x, y);
                isDrawing = true;
            } else {
                context.lineTo(x, y);
            }
        });
        context.stroke();
    });
    drawChartLegend(context, width);
}

function drawChartLegend(context, width) {
    context.font = "10px sans-serif";
    context.textAlign = "left";
    context.fillStyle = "#2563eb";
    context.fillRect(width - 144, 8, 8, 8);
    context.fillStyle = "#475569";
    context.fillText("Actual", width - 132, 16);
    context.fillStyle = "#f59e0b";
    context.fillRect(width - 82, 8, 8, 8);
    context.fillStyle = "#475569";
    context.fillText("Forecast", width - 70, 16);
}

function drawChartDateLabels(context, canvas, history, predictions) {
    const width = canvas.clientWidth;
    const height = canvas.clientHeight;
    const dates = [
        history[0]?.date,
        history[history.length - 1]?.date,
        predictions[predictions.length - 1]?.date
    ].filter(Boolean);
    context.fillStyle = "#64748b";
    context.font = "10px sans-serif";
    context.textAlign = "left";
    context.fillText(dates[0] || "", 38, height - 7);
    context.textAlign = "right";
    context.fillText(dates[dates.length - 1] || "", width - 12, height - 7);
}

function mondayOfWeek(value) {
    const dateValue = new Date(`${value}T00:00:00`);
    dateValue.setDate(dateValue.getDate() - ((dateValue.getDay() + 6) % 7));
    const year = dateValue.getFullYear();
    const month = String(dateValue.getMonth() + 1).padStart(2, "0");
    const day = String(dateValue.getDate()).padStart(2, "0");
    return `${year}-${month}-${day}`;
}

async function generateForecast() {
    const button = byId("generateForecast");
    button.disabled = true;
    try {
        const response = await apiFetch("/forecast/generate?force=true", { method: "POST" });
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || "Forecast generation failed");
        showMessage(
            `Forecast generated for ${data.products_analyzed} products; ${data.products_with_sufficient_data} have enough history and ${data.recommendations_created} recommendations need review.`,
            "success",
            "forecastMessage"
        );
        await Promise.all([
            refreshForecastDashboard(),
            refreshForecastRecommendations(),
            refreshForecastHistory()
        ]);
    } catch (error) {
        console.error("Forecast generation error:", error);
        showMessage(error.message || "Unable to generate forecast.", "error", "forecastMessage");
    } finally {
        button.disabled = false;
    }
}

async function backfillForecastDemand() {
    const button = byId("backfillForecastDemand");
    button.disabled = true;
    try {
        const response = await apiFetch("/forecast/backfill", { method: "POST" });
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || "Demand backfill failed");
        showMessage(
            `Historical demand rebuilt from completed orders (${data.demand_rows_rebuilt} product-days).`,
            "success",
            "forecastMessage"
        );
        await Promise.all([
            refreshForecastDashboard(),
            refreshForecastRecommendations(),
            refreshForecastHistory()
        ]);
    } catch (error) {
        console.error("Demand backfill error:", error);
        showMessage(error.message || "Unable to sync historical demand.", "error", "forecastMessage");
    } finally {
        button.disabled = false;
    }
}

async function refreshForecastRecommendations() {
    if (currentUser?.role !== "admin") return;
    try {
        const response = await apiFetch("/forecast/recommendations");
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || "Recommendations unavailable");
        renderForecastRecommendations(data.recommendations || []);
    } catch (error) {
        console.error("Forecast recommendations error:", error);
        const container = byId("forecastRecommendationList");
        if (container) container.textContent = "Unable to load recommendations.";
    }
}

function renderForecastRecommendations(recommendations) {
    const container = byId("forecastRecommendationList");
    if (!container) return;
    container.replaceChildren();
    setText("forecastPendingCount", recommendations.length);
    if (!recommendations.length) {
        container.appendChild(makeElement(
            "p",
            "empty-state",
            "No pending recommendations. Generate a forecast when new demand history is available."
        ));
        return;
    }
    recommendations.forEach(recommendation => {
        const card = makeElement("article", "forecast-recommendation-card");
        const info = makeElement("div");
        info.append(
            makeElement("h3", "", recommendation.product_name),
            makeElement(
                "p",
                "",
                `${recommendation.sku} · Barcode ${recommendation.barcode}`
            ),
            makeElement(
                "p",
                "",
                `Aisle ${recommendation.aisle} · Rack ${recommendation.rack} · Bin ${recommendation.bin}`
            ),
            makeElement(
                "p",
                "",
                `Current stock ${recommendation.current_stock} · Proposed refill ${recommendation.recommended_quantity} units · Pending refill ${recommendation.pending_replenishment_quantity} units`
            ),
            makeElement(
                "p",
                "forecast-recommendation-risk",
                `Stockout risk: ${recommendation.stockout_risk}`
            )
        );
        const actions = makeElement("div", "forecast-recommendation-actions");
        if (recommendation.active_task_id) {
            actions.appendChild(makeElement(
                "p",
                "muted",
                `Active task #${recommendation.active_task_id} must be completed first.`
            ));
        }
        const approve = makeElement(
            "button",
            "primary-button",
            recommendation.active_task_id ? "Task Already Active" : "Approve Task"
        );
        approve.type = "button";
        approve.disabled = Boolean(recommendation.active_task_id);
        approve.addEventListener("click", () => approveForecastRecommendation(
            recommendation.recommendation_id
        ));
        actions.appendChild(approve);
        card.append(info, actions);
        container.appendChild(card);
    });
}

async function approveForecastRecommendation(recommendationId) {
    try {
        const response = await apiFetch(
            `/forecast/recommendations/${recommendationId}/approve`,
            { method: "POST" }
        );
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || "Recommendation approval failed");
        showMessage(
            `Approved as Stock Filler task #${data.task_id}. Inventory is unchanged until refill confirmation.`,
            "success",
            "forecastMessage"
        );
        await Promise.all([
            refreshForecastDashboard(),
            refreshForecastRecommendations(),
            refreshForecastHistory(),
            refreshReplenishmentTasks()
        ]);
    } catch (error) {
        console.error("Recommendation approval error:", error);
        showMessage(error.message || "Unable to approve recommendation.", "error", "forecastMessage");
        await refreshForecastRecommendations();
    }
}

async function refreshForecastHistory() {
    if (currentUser?.role !== "admin") return;
    try {
        const response = await apiFetch("/forecast/history?limit=20");
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || "Forecast history unavailable");
        const container = byId("forecastHistoryList");
        if (!container) return;
        container.replaceChildren();
        if (!data.runs?.length) {
            container.appendChild(makeElement("p", "empty-state", "No forecast runs yet."));
            return;
        }
        data.runs.forEach(run => {
            const row = makeElement("div", "stack-item forecast-history-item");
            const info = makeElement("div");
            info.append(
                makeElement("strong", "", run.generated_at),
                makeElement(
                    "p",
                    "",
                    `Run ${run.run_id.slice(0, 10)} · ${run.products_with_sufficient_data ?? 0}/${run.products_analyzed ?? 0} products forecast · by ${run.generated_by_username || "system"}`
                ),
                makeElement("p", "muted", `Demand through ${run.data_through_date || "unknown"}`)
            );
            row.appendChild(info);
            container.appendChild(row);
        });
    } catch (error) {
        console.error("Forecast history error:", error);
        const container = byId("forecastHistoryList");
        if (container) container.textContent = "Unable to load forecast run history.";
    }
}

async function refreshForecastSettings() {
    if (currentUser?.role !== "admin") return;
    try {
        const response = await apiFetch("/forecast/settings");
        const settings = await response.json();
        if (!response.ok) throw new Error(settings.detail || "Forecast settings unavailable");
        const fields = {
            forecastMinimumHistory: settings.minimum_history_days,
            forecastMinimumDemand: settings.minimum_demand_days,
            forecastWeightedWindow: settings.weighted_window_days,
            forecastWeekdayWeeks: settings.day_of_week_min_weeks,
            forecastWindowDays: settings.forecast_window_days,
            forecastLeadTime: settings.lead_time_days,
            forecastSafetyDays: settings.safety_stock_days,
            forecastRefreshHours: settings.refresh_interval_hours,
            forecastCriticalDays: settings.critical_days,
            forecastHighDays: settings.high_days,
            forecastMediumDays: settings.medium_days
        };
        Object.entries(fields).forEach(([id, value]) => {
            if (byId(id)) byId(id).value = value;
        });
    } catch (error) {
        console.error("Forecast settings error:", error);
        showMessage(error.message || "Unable to load forecast settings.", "error", "forecastSettingsMessage");
    }
}

async function saveForecastSettings(event) {
    event.preventDefault();
    const request = {
        minimum_history_days: Number(byId("forecastMinimumHistory").value),
        minimum_demand_days: Number(byId("forecastMinimumDemand").value),
        weighted_window_days: Number(byId("forecastWeightedWindow").value),
        day_of_week_min_weeks: Number(byId("forecastWeekdayWeeks").value),
        forecast_window_days: Number(byId("forecastWindowDays").value),
        lead_time_days: Number(byId("forecastLeadTime").value),
        safety_stock_days: Number(byId("forecastSafetyDays").value),
        refresh_interval_hours: Number(byId("forecastRefreshHours").value),
        critical_days: Number(byId("forecastCriticalDays").value),
        high_days: Number(byId("forecastHighDays").value),
        medium_days: Number(byId("forecastMediumDays").value)
    };
    try {
        const response = await apiFetch("/forecast/settings", {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(request)
        });
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || "Unable to save settings");
        showMessage(
            "Forecast settings saved. Generate a forecast to apply them.",
            "success",
            "forecastSettingsMessage"
        );
        await refreshForecastSettings();
    } catch (error) {
        console.error("Saving forecast settings failed:", error);
        showMessage(error.message || "Unable to save forecast settings.", "error", "forecastSettingsMessage");
    }
}

// --------------------------------------------------
// ADMIN USER MANAGEMENT
// --------------------------------------------------

byId("refreshUsers")?.addEventListener("click", refreshUsers);
byId("createUserForm")?.addEventListener("submit", createUser);

async function refreshUsers() {
    if (currentUser?.role !== "admin") return;
    try {
        const response = await apiFetch("/users");
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || "Unable to load users");
        const container = byId("userList");
        container.replaceChildren();
        (data.users || []).forEach(user => {
            const row = makeElement("article", "stack-item user-account-item");
            const info = makeElement("div");
            info.appendChild(makeElement("strong", "", user.username));
            info.appendChild(makeElement(
                "p",
                "",
                `${user.role.replace("_", " ")} · Created ${user.created_at}`
            ));

            const form = makeElement("form", "user-edit-form");
            const usernameInput = document.createElement("input");
            usernameInput.type = "text";
            usernameInput.name = "username";
            usernameInput.value = user.username;
            usernameInput.required = true;
            usernameInput.minLength = 3;
            usernameInput.maxLength = 32;
            usernameInput.autocomplete = "off";

            const usernameField = makeElement("div", "user-edit-field");
            const usernameLabel = makeElement("label", "", "Username");
            usernameLabel.htmlFor = `editUsername-${user.user_id}`;
            usernameInput.id = usernameLabel.htmlFor;
            usernameField.append(usernameLabel, usernameInput);

            const roleSelect = document.createElement("select");
            roleSelect.name = "role";
            roleSelect.disabled = user.user_id === currentUser.user_id;
            [
                ["admin", "Admin / Manager"],
                ["picker", "Picker"],
                ["stock_filler", "Stock Filler"]
            ].forEach(([value, label]) => {
                const option = document.createElement("option");
                option.value = value;
                option.textContent = label;
                option.selected = user.role === value;
                roleSelect.appendChild(option);
            });
            const roleField = makeElement("div", "user-edit-field");
            const roleLabel = makeElement("label", "", "Role");
            roleLabel.htmlFor = `editRole-${user.user_id}`;
            roleSelect.id = roleLabel.htmlFor;
            roleField.append(roleLabel, roleSelect);

            const passwordInput = document.createElement("input");
            passwordInput.type = "password";
            passwordInput.name = "password";
            passwordInput.minLength = 12;
            passwordInput.maxLength = 128;
            passwordInput.autocomplete = "new-password";
            passwordInput.placeholder = "Leave blank to keep unchanged";
            const passwordField = makeElement("div", "user-edit-field");
            const passwordLabel = makeElement("label", "", "Set new password");
            passwordLabel.htmlFor = `editPassword-${user.user_id}`;
            passwordInput.id = passwordLabel.htmlFor;
            passwordField.append(passwordLabel, passwordInput);

            const actions = makeElement("div", "user-edit-actions");
            const saveButton = makeElement("button", "primary-button", "Save Changes");
            saveButton.type = "submit";
            const message = makeElement("div", "inline-message");
            message.id = `userEditMessage-${user.user_id}`;
            message.setAttribute("role", "status");
            actions.append(saveButton, message);

            form.append(usernameField, roleField, passwordField, actions);
            form.addEventListener("submit", event => updateUser(event, user));
            row.append(info, form);
            container.appendChild(row);
        });
        if (!data.users?.length) {
            container.appendChild(makeElement("p", "empty-state", "No user accounts found."));
        }
    } catch (error) {
        console.error("User list error:", error);
        const container = byId("userList");
        if (container) container.textContent = "Unable to load user accounts.";
    }
}

async function updateUser(event, user) {
    event.preventDefault();
    const form = event.currentTarget;
    const password = form.elements.namedItem("password").value;
    const request = {
        username: form.elements.namedItem("username").value.trim()
    };
    const role = form.elements.namedItem("role");
    if (!role.disabled) request.role = role.value;
    if (password) request.password = password;

    try {
        const response = await apiFetch(`/users/${user.user_id}`, {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(request)
        });
        const data = await response.json();
        if (!response.ok) {
            showMessage(
                data.detail || "Unable to update account.",
                "error",
                `userEditMessage-${user.user_id}`
            );
            return;
        }
        password && (form.elements.namedItem("password").value = "");
        await refreshUsers();
        showMessage(
            `Account ${data.username} updated.`,
            "success",
            "usersMessage"
        );
    } catch (error) {
        console.error("User update error:", error);
        showMessage(
            "Unable to update account.",
            "error",
            `userEditMessage-${user.user_id}`
        );
    }
}

async function createUser(event) {
    event.preventDefault();
    const request = {
        username: byId("newUsername").value.trim(),
        role: byId("newUserRole").value,
        password: byId("newUserPassword").value
    };
    try {
        const response = await apiFetch("/users", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(request)
        });
        const data = await response.json();
        if (!response.ok) {
            showMessage(data.detail || "Unable to create account.",
                "error", "userCreateMessage");
            return;
        }
        byId("createUserForm").reset();
        showMessage(`Account ${data.username} created.`, "success", "userCreateMessage");
        await refreshUsers();
        await refreshReplenishmentTasks();
    } catch (error) {
        console.error("User creation error:", error);
        showMessage("Unable to create account.", "error", "userCreateMessage");
    }
}

// --------------------------------------------------
// START APPLICATION
// --------------------------------------------------

document.addEventListener("DOMContentLoaded", async () => {
    // Show connection status on the login screen too, not only after sign-in.
    checkBackend();
    try {
        const statusResponse = await fetch(`${API_URL}/auth/status`);
        const status = await statusResponse.json();
        if (!statusResponse.ok) throw new Error("Unable to check authentication status");
        if (status.setup_required) {
            showAuthScreen(true);
            return;
        }
        if (authToken) {
            const response = await apiFetch("/auth/me");
            const user = await response.json();
            if (response.ok) {
                await enterApplication(user, authToken);
                return;
            }
            authToken = null;
            sessionStorage.removeItem("smartpickAccessToken");
        }
        showAuthScreen(false);
    } catch (error) {
        console.error("Application startup error:", error);
        showAuthScreen(false);
        showMessage("Unable to reach the backend. Start FastAPI and try again.",
            "error", "authMessage");
    }
});
