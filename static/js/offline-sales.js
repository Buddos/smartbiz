(() => {
    const context = document.querySelector("[data-offline-sales-context]");
    if (!context) return;

    const partition = `${context.dataset.businessId}-${context.dataset.userId}`;
    const databaseName = `smartbiz-offline-retail-${partition}`;
    const app = {
        catalog: [],
        customers: [],
        branches: [],
        pendingCreditSales: [],
        tax: { enabled: true, rate: "16", inclusive: true },
        currency: "KES",
        cashierName: "",
        deviceId: "",
        creditBaselineAt: "",
        cart: new Map(),
        editingSaleId: null,
        syncing: false,
        db: null,
        root: document.querySelector("[data-offline-sales-panel]"),
    };
    let initialization = null;
    let searchTimer = null;

    const requestResult = (request) => new Promise((resolve, reject) => {
        request.onsuccess = () => resolve(request.result);
        request.onerror = () => reject(request.error || new Error("Local storage request failed."));
    });

    function openDatabase() {
        return new Promise((resolve, reject) => {
            const request = indexedDB.open(databaseName, 2);
            request.onupgradeneeded = () => {
                const db = request.result;
                if (!db.objectStoreNames.contains("catalog")) db.createObjectStore("catalog", { keyPath: "id" });
                if (!db.objectStoreNames.contains("customers")) db.createObjectStore("customers", { keyPath: "id" });
                if (!db.objectStoreNames.contains("branches")) db.createObjectStore("branches", { keyPath: "id" });
                if (!db.objectStoreNames.contains("outbox")) db.createObjectStore("outbox", { keyPath: "client_sale_id" });
                if (!db.objectStoreNames.contains("meta")) db.createObjectStore("meta", { keyPath: "key" });
                if (!db.objectStoreNames.contains("barcodes")) db.createObjectStore("barcodes", { keyPath: "barcode" });
            };
            request.onsuccess = () => resolve(request.result);
            request.onerror = () => reject(request.error || new Error("Offline storage could not be opened."));
        });
    }

    async function readAll(storeName) {
        const transaction = app.db.transaction(storeName, "readonly");
        return requestResult(transaction.objectStore(storeName).getAll());
    }

    async function readMeta(key) {
        const transaction = app.db.transaction("meta", "readonly");
        const value = await requestResult(transaction.objectStore("meta").get(key));
        return value ? value.value : null;
    }

    function writeStores(entries) {
        return new Promise((resolve, reject) => {
            const names = [...new Set(entries.map(([name]) => name))];
            const transaction = app.db.transaction(names, "readwrite");
            for (const [name, value, clear] of entries) {
                const store = transaction.objectStore(name);
                if (clear) store.clear();
                if (value !== null) store.put(value);
            }
            transaction.oncomplete = () => resolve();
            transaction.onerror = () => reject(transaction.error || new Error("Offline data could not be saved."));
            transaction.onabort = () => reject(transaction.error || new Error("Offline data save was interrupted."));
        });
    }

    function setStatus(message) {
        const node = app.root && app.root.querySelector("[data-offline-status]");
        if (node) node.textContent = message;
    }

    function currency(value) {
        const amount = Number(value || 0);
        return `${app.currency} ${new Intl.NumberFormat(undefined, {
            minimumFractionDigits: 2,
            maximumFractionDigits: 2,
        }).format(Number.isFinite(amount) ? amount : 0)}`;
    }

    function money(value) {
        return (Math.round((Number(value) + Number.EPSILON) * 100) / 100).toFixed(2);
    }

    function totalForCart() {
        const subtotal = [...app.cart.values()]
            .reduce((sum, line) => sum + Number(line.product.selling_price) * line.quantity, 0);
        const discountField = app.root.querySelector("[data-offline-discount]");
        const discount = Math.max(0, Number(discountField.value) || 0);
        const taxable = [...app.cart.values()].reduce((sum, line) => {
            return sum + (line.product.is_taxable ? Number(line.product.selling_price) * line.quantity : 0);
        }, 0);
        const rate = Number(app.tax.rate || 0);
        const tax = app.tax.enabled && rate > 0
            ? taxable * rate / (app.tax.inclusive ? 100 + rate : 100)
            : 0;
        const total = subtotal + (!app.tax.inclusive && app.tax.enabled ? tax : 0) - discount;
        return { subtotal: Number(money(subtotal)), tax: Number(money(tax)), discount: Number(money(discount)), total: Number(money(total)) };
    }

    function renderCart() {
        if (!app.root) return;
        const cartNode = app.root.querySelector("[data-offline-cart]");
        cartNode.replaceChildren();
        if (!app.cart.size) {
            const empty = document.createElement("p");
            empty.className = "offline-empty-cart";
            empty.textContent = "No offline-ready items added yet.";
            cartNode.append(empty);
        } else {
            for (const [productId, line] of app.cart) {
                const row = document.createElement("div");
                row.className = "offline-cart-line";
                row.innerHTML = `<span><strong></strong><small></small></span><span class="flex items-center gap-2"><button type="button" aria-label="Decrease quantity">-</button><strong data-quantity></strong><button type="button" aria-label="Increase quantity">+</button><button type="button" aria-label="Remove item">Remove</button></span>`;
                row.querySelector("strong").textContent = line.product.name;
                row.querySelector("small").textContent = `${currency(line.product.selling_price)} each`;
                const buttons = row.querySelectorAll("button");
                buttons[0].addEventListener("click", () => changeQuantity(productId, -1));
                row.querySelector("[data-quantity]").textContent = line.quantity;
                buttons[1].addEventListener("click", () => changeQuantity(productId, 1));
                buttons[2].addEventListener("click", () => {
                    app.cart.delete(productId);
                    renderCart();
                });
                cartNode.append(row);
            }
        }
        const totals = totalForCart();
        app.root.querySelector("[data-offline-total]").textContent = currency(totals.total);
        app.root.querySelector("[data-offline-currency]").textContent = app.currency;
        validateCredit();
    }

    function changeQuantity(productId, difference) {
        const line = app.cart.get(productId);
        if (!line) return;
        line.quantity += difference;
        if (line.quantity < 1) app.cart.delete(productId);
        renderCart();
    }

    function addProduct(product) {
        if (!product || !product.id || !app.root) return;
        const existing = app.cart.get(String(product.id));
        if (existing) existing.quantity += 1;
        else app.cart.set(String(product.id), { product, quantity: 1 });
        renderCart();
    }

    function renderSearchResults(query) {
        if (!app.root) return;
        const list = app.root.querySelector("[data-offline-products]");
        list.replaceChildren();
        const normalized = query.trim().toLocaleLowerCase();
        if (!normalized) return;
        const matches = app.catalog.filter((product) =>
            [product.name, product.sku, product.barcode].some((value) =>
                String(value || "").toLocaleLowerCase().includes(normalized),
            ),
        ).slice(0, 20);
        for (const product of matches) {
            const row = document.createElement("div");
            row.className = "offline-product-option";
            const label = document.createElement("span");
            label.innerHTML = "<strong></strong><small></small>";
            label.querySelector("strong").textContent = product.name;
            label.querySelector("small").textContent = `${product.sku || product.barcode || "No SKU"} · ${currency(product.selling_price)} · cached stock ${product.current_stock}`;
            const button = document.createElement("button");
            button.type = "button";
            button.className = "btn-outline";
            button.textContent = "Add";
            button.addEventListener("click", () => addProduct(product));
            row.append(label, button);
            list.append(row);
        }
        if (!matches.length) {
            const empty = document.createElement("p");
            empty.className = "offline-empty-cart";
            empty.textContent = "No matching product in the saved catalog.";
            list.append(empty);
        }
    }

    function updateCustomerOptions() {
        if (!app.root) return;
        const select = app.root.querySelector("[data-offline-customer]");
        const selected = select.value;
        select.replaceChildren(new Option("Walk-in customer", ""));
        for (const customer of app.customers) {
            select.add(new Option(`${customer.name} · credit limit ${currency(customer.credit_limit)}`, customer.id));
        }
        select.value = app.customers.some((customer) => customer.id === selected) ? selected : "";
    }

    function updateBranchOptions() {
        if (!app.root) return;
        const select = app.root.querySelector("[data-offline-branch]");
        const wrapper = app.root.querySelector("[data-offline-branch-control]");
        if (!select || !wrapper) return;
        wrapper.hidden = !app.branches.length;
        select.replaceChildren();
        for (const branch of app.branches) {
            const option = new Option(branch.name, branch.id);
            if (branch.is_main) option.selected = true;
            select.add(option);
        }
    }

    function validateCredit() {
        if (!app.root) return;
        const warning = app.root.querySelector("[data-offline-credit-warning]");
        const customer = app.customers.find((item) => item.id === app.root.querySelector("[data-offline-customer]").value);
        const isCredit = app.root.querySelector("[data-offline-payment]").value === "CREDIT";
        const total = totalForCart().total;
        const pendingCredit = customer
            ? app.pendingCreditSales
                .filter((sale) => sale.customer_id === customer.id && sale.client_sale_id !== app.editingSaleId)
                .reduce((sum, sale) => sum + Number(sale.expected_total || 0), 0)
            : 0;
        const exceeds = Boolean(isCredit && customer
            && Number(customer.credit_balance || 0) + pendingCredit + total > Number(customer.credit_limit));
        warning.hidden = !isCredit;
        const submit = app.root.querySelector("[data-offline-checkout]");
        submit.disabled = !app.cart.size || (isCredit && (!customer || exceeds));
        submit.title = exceeds ? "This sale is over the customer's cached credit limit." : "";
        if (isCredit && !customer) warning.textContent = "Choose a saved customer with available credit. The balance may be out of date.";
        else warning.textContent = "Credit balance is from the last online refresh and may be out of date.";
    }

    async function countPending() {
        if (!app.db) return 0;
        const rows = await readAll("outbox");
        return rows.filter((sale) => sale.status === "queued" || sale.status === "failed").length;
    }

    function escapeHTML(value) {
        return String(value).replace(/[&<>"']/g, (character) => ({
            "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
        })[character]);
    }

    async function renderOutbox() {
        if (!app.root || !app.db) return;
        const rows = (await readAll("outbox")).sort((a, b) => b.created_at.localeCompare(a.created_at));
        const pending = rows.filter((sale) => sale.status === "queued" || sale.status === "failed").length;
        app.pendingCreditSales = rows.filter((sale) => {
            if (sale.payment_method !== "CREDIT" || !sale.customer_id) return false;
            if (sale.status === "queued" || sale.status === "failed") return true;
            return sale.status === "synced"
                && (!app.creditBaselineAt || new Date(sale.synced_at).getTime() > new Date(app.creditBaselineAt).getTime());
        });
        app.root.querySelector("[data-offline-pending-count]").textContent = `Pending sync (${pending})`;
        const list = app.root.querySelector("[data-offline-pending-list]");
        list.replaceChildren();
        for (const sale of rows.slice(0, 100)) {
            const row = document.createElement("div");
            row.className = "offline-pending-row";
            const details = document.createElement("span");
            details.innerHTML = `<strong></strong><small></small>`;
            details.querySelector("strong").textContent = `${sale.receipt_number} · ${currency(sale.expected_total)}`;
            const review = sale.total_mismatch || (sale.price_mismatches && sale.price_mismatches.length)
                ? " · Review price/total difference"
                : "";
            details.querySelector("small").textContent = `${sale.status === "synced" ? "Synced" : sale.status === "failed" ? `Failed: ${sale.error || "Needs attention"}` : "Waiting to sync"}${review} · ${new Date(sale.created_at).toLocaleString()}`;
            row.append(details);
            if (sale.status === "failed") {
                const fix = document.createElement("button");
                fix.type = "button";
                fix.className = "btn-outline";
                fix.textContent = "Fix and retry";
                fix.addEventListener("click", () => editFailedSale(sale));
                row.append(fix);
            }
            if (sale.status === "synced") {
                const receipt = document.createElement("button");
                receipt.type = "button";
                receipt.className = "btn-outline";
                receipt.textContent = "Receipt";
                receipt.addEventListener("click", () => printReceipt(sale));
                row.append(receipt);
                const share = document.createElement("button");
                share.type = "button";
                share.className = "btn-outline";
                share.textContent = "Share";
                share.addEventListener("click", () => shareReceipt(sale));
                row.append(share);
            }
            list.append(row);
        }
        list.hidden = !list.dataset.open;
        validateCredit();
        return pending;
    }

    function printReceipt(sale) {
        const popup = window.open("", "_blank");
        if (!popup) {
            setStatus("Allow pop-ups to print this offline receipt.");
            return;
        }
        popup.opener = null;
        const lines = sale.lines.map((line) => {
            return `<tr><td>${escapeHTML(line.product_name || "Product")}</td><td>${line.quantity}</td><td>${currency(line.unit_price)}</td><td>${currency(line.quantity * Number(line.unit_price))}</td></tr>`;
        }).join("");
        popup.document.write(`<!doctype html><title>${escapeHTML(sale.receipt_number)}</title><style>body{font:16px sans-serif;max-width:680px;margin:2rem auto}table{width:100%;border-collapse:collapse}td,th{padding:.5rem;border-bottom:1px solid #ccc;text-align:left}.label{font-weight:bold;color:#8a4b00}</style><h1>Receipt ${escapeHTML(sale.receipt_number)}</h1><p class="label">Offline receipt</p><p>${new Date(sale.created_at).toLocaleString()}</p><table><thead><tr><th>Item</th><th>Qty</th><th>Price</th><th>Total</th></tr></thead><tbody>${lines}</tbody></table><h2>Total: ${currency(sale.expected_total)}</h2><p>Payment: ${escapeHTML(sale.payment_method)}</p><button onclick="window.print()">Print</button>`);
        popup.document.close();
    }

    async function shareReceipt(sale) {
        const text = `Offline receipt ${sale.receipt_number}\nTotal: ${currency(sale.expected_total)}\nPayment: ${sale.payment_method}\nStatus: ${sale.status === "synced" ? "Synced" : "Pending sync"}`;
        if (navigator.share) {
            try {
                await navigator.share({ title: "Offline receipt", text });
            } catch (error) {
                if (error.name !== "AbortError") setStatus(`Receipt could not be shared: ${error.message}`);
            }
        } else if (navigator.clipboard && navigator.clipboard.writeText) {
            try {
                await navigator.clipboard.writeText(text);
                setStatus("Offline receipt details copied.");
            } catch (error) {
                setStatus(`Receipt could not be copied: ${error.message}`);
            }
        } else {
            setStatus("This browser cannot share or copy receipt details.");
        }
    }

    function editFailedSale(sale) {
        const missing = sale.lines.find((line) => !app.catalog.some((product) => product.id === line.product_id));
        if (missing) {
            setStatus("A product from this failed sale is no longer in the saved catalog. Refresh online or ask a manager before retrying.");
            return;
        }
        app.cart.clear();
        for (const line of sale.lines) {
            const product = app.catalog.find((item) => item.id === line.product_id);
            if (product) app.cart.set(product.id, { product: { ...product, selling_price: line.unit_price }, quantity: line.quantity });
        }
        app.editingSaleId = sale.client_sale_id;
        app.root.querySelector("[data-offline-discount]").value = sale.discount;
        app.root.querySelector("[data-offline-payment]").value = sale.payment_method;
        app.root.querySelector("[data-offline-reference]").value = sale.payment_reference || "";
        app.root.querySelector("[data-offline-customer]").value = sale.customer_id || "";
        app.root.querySelector("[data-offline-product-search]").focus();
        renderCart();
        setStatus(`Editing ${sale.receipt_number}. Save the corrected sale to retry it.`);
    }

    function uuid() {
        if (crypto.randomUUID) return crypto.randomUUID();
        return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, (character) => {
            const random = crypto.getRandomValues(new Uint8Array(1))[0] % 16;
            return (character === "x" ? random : (random & 3) | 8).toString(16);
        });
    }

    async function nextReceipt() {
        return new Promise((resolve, reject) => {
            const transaction = app.db.transaction("meta", "readwrite");
            const store = transaction.objectStore("meta");
            const request = store.get("receipt_counter");
            let counter;
            request.onsuccess = () => {
                counter = Number(request.result ? request.result.value : 0) + 1;
                store.put({ key: "receipt_counter", value: counter });
            };
            transaction.oncomplete = () => resolve(counter);
            transaction.onerror = () => reject(transaction.error || new Error("Could not allocate a local receipt number."));
            transaction.onabort = () => reject(transaction.error || new Error("Receipt number allocation was interrupted."));
        });
    }

    async function saveSale() {
        if (!app.cart.size) return;
        const paymentMethod = app.root.querySelector("[data-offline-payment]").value;
        const customerId = app.root.querySelector("[data-offline-customer]").value;
        const customer = app.customers.find((item) => item.id === customerId);
        const pendingCredit = customer
            ? app.pendingCreditSales
                .filter((sale) => sale.customer_id === customer.id && sale.client_sale_id !== app.editingSaleId)
                .reduce((sum, sale) => sum + Number(sale.expected_total || 0), 0)
            : 0;
        if (paymentMethod === "CREDIT" && (!customer || Number(customer.credit_balance || 0) + pendingCredit + totalForCart().total > Number(customer.credit_limit))) {
            setStatus("This customer does not have enough cached credit. Refresh the customer data online.");
            return;
        }
        const reference = app.root.querySelector("[data-offline-reference]").value.trim();
        if (paymentMethod === "M-PESA" && !reference) {
            setStatus("Enter the manual M-Pesa reference before saving.");
            app.root.querySelector("[data-offline-reference]").focus();
            return;
        }
        const totals = totalForCart();
        if (totals.discount > totals.subtotal) {
            setStatus("Discount cannot be greater than the subtotal.");
            return;
        }
        let previous = null;
        if (app.editingSaleId) {
            previous = (await readAll("outbox")).find((sale) => sale.client_sale_id === app.editingSaleId);
        }
        const counter = previous ? null : await nextReceipt();
        const receiptNumber = previous ? previous.receipt_number : `OFF-${app.deviceId}-${String(counter).padStart(6, "0")}`;
        const lines = [...app.cart.entries()].map(([productId, line]) => ({
            product_id: productId,
            product_name: line.product.name,
            quantity: line.quantity,
            unit_price: money(line.product.selling_price),
        }));
        const sale = {
            client_sale_id: previous ? previous.client_sale_id : uuid(),
            device_id: app.deviceId,
            receipt_number: receiptNumber,
            created_at: previous ? previous.created_at : new Date().toISOString(),
            cashier_id: context.dataset.userId,
            cashier_name: app.cashierName,
            branch_id: app.root.querySelector("[data-offline-branch]")?.value || null,
            customer_id: customerId || null,
            customer_name: customer ? customer.name : "",
            payment_method: paymentMethod,
            payment_reference: reference,
            discount: money(totals.discount),
            expected_total: money(totals.total),
            subtotal: money(totals.subtotal),
            tax: money(totals.tax),
            lines,
            status: "queued",
            retry_count: 0,
            next_attempt_at: 0,
            error: "",
            updated_at: new Date().toISOString(),
        };
        try {
            await writeStores([["outbox", sale, false]]);
            app.cart.clear();
            app.editingSaleId = null;
            app.root.querySelector("[data-offline-discount]").value = "0";
            app.root.querySelector("[data-offline-reference]").value = "";
            renderCart();
            await renderOutbox();
            setStatus(`${sale.receipt_number} saved as an Offline receipt. It is safe in this device's outbox.`);
            if (navigator.onLine) await syncOutbox(true);
        } catch (error) {
            console.error("Offline sale could not be persisted.", error);
            setStatus("Sale was not confirmed as saved. Do not close this page; check device storage and try again.");
        }
    }

    function csrfToken() {
        const formToken = document.querySelector("#saleForm input[name=csrfmiddlewaretoken]");
        if (formToken && formToken.value) return formToken.value;
        const match = document.cookie.match(/(?:^|; )csrftoken=([^;]+)/);
        return match ? decodeURIComponent(match[1]) : "";
    }

    async function syncOutbox(force) {
        if (app.syncing || !navigator.onLine || !app.db) return;
        app.syncing = true;
        try {
            const all = await readAll("outbox");
            const now = Date.now();
            const queued = all.filter((sale) =>
                (sale.status === "queued" || sale.status === "failed")
                && (force || Number(sale.next_attempt_at || 0) <= now),
            );
            for (let index = 0; index < queued.length; index += 25) {
                const batch = queued.slice(index, index + 25);
                const response = await fetch(context.dataset.syncUrl, {
                    method: "POST",
                    credentials: "same-origin",
                    headers: {
                        "Content-Type": "application/json",
                        "X-CSRFToken": csrfToken(),
                        Accept: "application/json",
                    },
                    body: JSON.stringify({ sales: batch }),
                });
                if (!response.ok) throw new Error(`Sync request failed (${response.status}).`);
                const body = await response.json();
                const results = new Map((body.results || []).map((result) => [result.client_sale_id, result]));
                for (const sale of batch) {
                    const result = results.get(sale.client_sale_id);
                    if (!result) {
                        await markFailed(sale, "The server did not return a result for this sale.");
                    } else if (result.status === "created" || result.status === "duplicate") {
                        sale.status = "synced";
                        sale.server_sale_id = result.sale_id;
                        sale.server_sale_number = result.sale_number;
                        sale.total_mismatch = Boolean(result.total_mismatch);
                        sale.price_mismatches = result.price_mismatches || [];
                        sale.synced_at = new Date().toISOString();
                        sale.error = "";
                        await writeStores([["outbox", sale, false]]);
                    } else {
                        await markFailed(sale, result.reason || "The sale needs attention before it can sync.");
                    }
                }
            }
            setStatus(navigator.onLine ? "Connected. Offline sales are synced when possible." : "Offline. New sales are saved on this device.");
        } catch (error) {
            console.warn("Offline sales sync is waiting for a retry.", error);
            setStatus(`Sync is waiting: ${error.message}. Your sales remain saved on this device.`);
            for (const sale of (await readAll("outbox")).filter((item) => item.status === "queued" || item.status === "failed")) {
                sale.retry_count = Number(sale.retry_count || 0) + 1;
                sale.next_attempt_at = Date.now() + Math.min(300000, 2000 * (2 ** Math.min(sale.retry_count, 7)));
                sale.error = error.message;
                await writeStores([["outbox", sale, false]]);
            }
        } finally {
            app.syncing = false;
            await renderOutbox();
        }
    }

    async function markFailed(sale, reason) {
        sale.status = "failed";
        sale.retry_count = Number(sale.retry_count || 0) + 1;
        sale.next_attempt_at = Date.now() + Math.min(300000, 2000 * (2 ** Math.min(sale.retry_count, 7)));
        sale.error = reason;
        await writeStores([["outbox", sale, false]]);
    }

    async function loadCachedData() {
        [app.catalog, app.customers, app.branches] = await Promise.all([
            readAll("catalog"), readAll("customers"), readAll("branches"),
        ]);
        const meta = await readMeta("context");
        if (meta) {
            app.currency = meta.currency || "KES";
            app.cashierName = meta.cashier_name || "";
            app.tax = meta.tax || app.tax;
            app.deviceId = meta.device_id || "";
            app.creditBaselineAt = meta.refreshed_at || "";
        }
        updateCustomerOptions();
        updateBranchOptions();
        renderCart();
        if (app.catalog.length) setStatus(`Saved catalog ready (${app.catalog.length} products).`);
        else if (!navigator.onLine) setStatus("Connect online once to save the catalogue before using offline checkout.");
    }

    async function refreshCatalog() {
        if (!navigator.onLine) return;
        try {
            const response = await fetch(context.dataset.catalogUrl, {
                credentials: "same-origin",
                headers: { Accept: "application/json" },
                cache: "no-store",
            });
            if (!response.ok) throw new Error(`Catalog refresh failed (${response.status}).`);
            const data = await response.json();
            if (String(data.business_id) !== context.dataset.businessId || String(data.user_id) !== context.dataset.userId) {
                throw new Error("The returned catalog belongs to a different account.");
            }
            if (!app.deviceId) {
                const stored = await readMeta("device_id");
                app.deviceId = stored || `DEV${crypto.getRandomValues(new Uint8Array(5)).reduce((value, byte) => value + byte.toString(16).padStart(2, "0"), "").toUpperCase()}`;
            }
            app.currency = data.currency || "KES";
            app.cashierName = data.cashier_name || "";
            app.tax = data.tax || app.tax;
            const barcodeIndex = new Map();
            for (const product of data.products) {
                for (const barcode of product.barcode_variants || []) {
                    if (!barcode) continue;
                    const existing = barcodeIndex.get(barcode);
                    if (existing && existing.product_id !== product.id) {
                        barcodeIndex.set(barcode, { barcode, ambiguous: true });
                    } else if (!existing) {
                        barcodeIndex.set(barcode, {
                            barcode,
                            product_id: product.id,
                            name: product.name,
                            price: product.selling_price,
                            stock: product.current_stock,
                            ambiguous: false,
                        });
                    }
                }
            }
            await writeStores([
                ["catalog", null, true],
                ...data.products.map((product) => ["catalog", product, false]),
                ["barcodes", null, true],
                ...[...barcodeIndex.values()].map((barcode) => ["barcodes", barcode, false]),
                ["customers", null, true],
                ...data.customers.map((customer) => ["customers", customer, false]),
                ["branches", null, true],
                ...data.branches.map((branch) => ["branches", branch, false]),
                ["meta", { key: "context", value: { currency: app.currency, cashier_name: app.cashierName, tax: app.tax, device_id: app.deviceId, refreshed_at: data.generated_at || new Date().toISOString() } }, false],
                ["meta", { key: "device_id", value: app.deviceId }, false],
                ["meta", { key: "sync_url", value: context.dataset.syncUrl }, false],
                ["meta", { key: "csrf_token", value: csrfToken() }, false],
            ]);
            await loadCachedData();
            setStatus(`Catalog refreshed. ${app.catalog.length} products ready for offline sales.`);
        } catch (error) {
            console.error("Offline catalog could not be refreshed.", error);
            setStatus(`Using saved catalog. ${error.message}`);
        }
    }

    async function lookupBarcode(barcode) {
        if (initialization) await initialization;
        const code = String(barcode || "").trim();
        if (!app.db || !code) return null;
        const transaction = app.db.transaction("barcodes", "readonly");
        const entry = await requestResult(transaction.objectStore("barcodes").get(code));
        if (!entry || entry.ambiguous) return null;
        const product = app.catalog.find((item) => item.id === entry.product_id);
        if (!product) return null;
        return {
            ...product,
            selling_price: entry.price,
            current_stock: entry.stock,
        };
    }

    async function cacheBarcode(barcode, product) {
        if (initialization) await initialization;
        if (!app.db || !product || !product.id || !barcode) return;
        const codes = new Set([
            String(barcode).trim(),
            ...(Array.isArray(product.barcode_variants) ? product.barcode_variants : []),
        ]);
        const entries = [];
        for (const code of codes) {
            if (!code) continue;
            const transaction = app.db.transaction("barcodes", "readonly");
            const existing = await requestResult(transaction.objectStore("barcodes").get(code));
            if (existing && existing.ambiguous) continue;
            if (existing && existing.product_id !== String(product.id)) {
                entries.push(["barcodes", { barcode: code, ambiguous: true }, false]);
                continue;
            }
            entries.push(["barcodes", {
                barcode: code,
                product_id: String(product.id),
                name: String(product.name || ""),
                price: String(product.selling_price || "0"),
                stock: Number(product.current_stock || 0),
                ambiguous: false,
            }, false]);
        }
        if (entries.length) await writeStores(entries);
    }

    function wirePanel() {
        if (!app.root) return;
        app.root.querySelector("[data-offline-product-search]").addEventListener("input", (event) => {
            window.clearTimeout(searchTimer);
            searchTimer = window.setTimeout(() => renderSearchResults(event.target.value), 120);
        });
        app.root.querySelector("[data-offline-customer]").addEventListener("change", validateCredit);
        app.root.querySelector("[data-offline-payment]").addEventListener("change", (event) => {
            const isReference = event.target.value === "M-PESA";
            app.root.querySelector("[data-offline-reference-field]").hidden = !isReference;
            app.root.querySelector("[data-offline-credit-warning]").hidden = event.target.value !== "CREDIT";
            validateCredit();
        });
        app.root.querySelector("[data-offline-discount]").addEventListener("input", renderCart);
        app.root.querySelector("[data-offline-checkout]").addEventListener("click", saveSale);
        app.root.querySelector("[data-offline-sync-now]").addEventListener("click", () => syncOutbox(true));
        app.root.querySelector("[data-offline-toggle-pending]").addEventListener("click", async () => {
            const list = app.root.querySelector("[data-offline-pending-list]");
            list.dataset.open = list.dataset.open ? "" : "1";
            await renderOutbox();
        });
        document.addEventListener("smartbiz:barcode-found", (event) => {
            if (event.detail.scanner.dataset.mode === "pos" && !navigator.onLine) {
                addProduct(event.detail.product);
            }
        });
    }

    async function registerWorker() {
        if (!("serviceWorker" in navigator)) return;
        try {
            const registration = await navigator.serviceWorker.register(context.dataset.workerUrl, { scope: "/sales/" });
            if (registration.sync) await registration.sync.register(`offline-sales-${partition}`);
        } catch (error) {
            console.warn("Background sync is unavailable; page sync will remain active.", error);
        }
    }

    async function init() {
        if (!("indexedDB" in window)) {
            if (app.root) {
                setStatus("This browser does not support local offline storage. Keep the device online to record sales.");
                app.root.querySelector("[data-offline-checkout]").disabled = true;
            }
            return;
        }
        try {
            app.db = await openDatabase();
            await loadCachedData();
            wirePanel();
            if (navigator.storage && navigator.storage.persist) await navigator.storage.persist();
            if (app.root) {
                app.root.querySelector("[data-offline-warning]").hidden = false;
                app.root.querySelector("[data-offline-warning]").textContent = "Offline credit is limited to the last saved balance. Stock and prices may be out of date.";
            }
            await refreshCatalog();
            await renderOutbox();
            await registerWorker();
            syncOutbox(false);
            window.setInterval(() => {
                if (navigator.onLine) syncOutbox(false);
            }, 180000);
            window.setInterval(() => {
                if (navigator.onLine) refreshCatalog();
            }, 900000);
            window.addEventListener("online", () => {
                setStatus("Connection restored. Refreshing catalog and syncing sales…");
                refreshCatalog();
                syncOutbox(true);
            });
            window.addEventListener("focus", () => {
                if (navigator.onLine) refreshCatalog();
            });
            document.addEventListener("visibilitychange", () => {
                if (!document.hidden && navigator.onLine) refreshCatalog();
            });
            window.addEventListener("offline", () => setStatus("Offline. New sales are saved on this device."));
            const regularSubmit = document.querySelector("#saleForm button[type=submit]");
            const updateConnectivity = () => {
                if (regularSubmit) regularSubmit.disabled = !navigator.onLine;
                if (!navigator.onLine) setStatus("Offline. Use the offline checkout above; your sale is saved on this device.");
            };
            updateConnectivity();
            document.addEventListener("click", async (event) => {
                const target = event.target instanceof Element ? event.target : null;
                const logoutLink = target && target.closest("a[href*='logout']");
                if (!logoutLink) return;
                event.preventDefault();
                const pending = await countPending();
                if (!pending || window.confirm(`You have ${pending} unsynced sale(s). They will stay on this device. Continue signing out?`)) {
                    window.location.assign(logoutLink.href);
                }
            });
            window.addEventListener("online", updateConnectivity);
            window.addEventListener("offline", updateConnectivity);
        } catch (error) {
            console.error("Offline sales could not start.", error);
            if (app.root) {
                setStatus(`Offline checkout could not start: ${error.message}`);
                app.root.querySelector("[data-offline-checkout]").disabled = true;
            }
        }
    }

    window.SmartBizOfflineSales = { cacheBarcode, lookupBarcode };
    document.addEventListener("DOMContentLoaded", () => {
        initialization = init();
    });
})();
