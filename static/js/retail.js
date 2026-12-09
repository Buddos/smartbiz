document.addEventListener("DOMContentLoaded", () => {
    document.querySelectorAll("[data-order-row]").forEach((row) => {
        const open = () => window.location.assign(row.dataset.href);
        row.addEventListener("click", (event) => {
            if (!event.target.closest("a, button, form")) open();
        });
        row.addEventListener("keydown", (event) => {
            if (event.key === "Enter" && event.target === row) open();
        });
    });

    const shell = document.querySelector(".retail-app-shell");
    const menuButton = document.querySelector("[data-retail-menu]");
    if (shell && menuButton) {
        const setOpen = (open) => {
            shell.classList.toggle("is-menu-open", open);
            menuButton.setAttribute("aria-expanded", String(open));
            menuButton.setAttribute("aria-label", open ? "Close navigation" : "Open navigation");
        };
        menuButton.addEventListener("click", () => {
            setOpen(!shell.classList.contains("is-menu-open"));
        });
        document.addEventListener("click", (event) => {
            const clickedInMenu = event.target instanceof Element
                && event.target.closest("#retailSidebar, [data-retail-menu]");
            if (shell.classList.contains("is-menu-open") && !clickedInMenu) setOpen(false);
        });
        document.addEventListener("keydown", (event) => {
            if (event.key === "Escape") setOpen(false);
        });
    }

    document.querySelectorAll("[data-retail-order-form]").forEach((form) => {
        const lines = form.querySelector("[data-retail-order-lines]");
        const addButton = form.querySelector("[data-add-order-line]");
        const template = form.querySelector("[data-order-empty-form]");
        const totalForms = form.querySelector('input[name="items-TOTAL_FORMS"]');
        if (!lines || !addButton || !template || !totalForms) return;

        const supplier = form.querySelector('[name="order-supplier"]');
        const supplierPriceNode = document.getElementById("supplier-price-map");
        const defaultPriceNode = document.getElementById("default-price-map");
        const supplierPrices = supplierPriceNode ? JSON.parse(supplierPriceNode.textContent) : {};
        const defaultPrices = defaultPriceNode ? JSON.parse(defaultPriceNode.textContent) : {};
        const priceFor = (productId) => {
            const key = supplier && supplier.value ? supplier.value + ":" + productId : "";
            return supplierPrices[key] || defaultPrices[productId] || "";
        };
        const bindLine = (line) => {
            const product = line.querySelector('select[name$="-product"]');
            const cost = line.querySelector('input[name$="-unit_cost"]');
            if (!product || !cost) return;
            product.addEventListener("change", () => {
                cost.value = priceFor(product.value);
                cost.dataset.manual = "false";
            });
            cost.addEventListener("input", () => {
                cost.dataset.manual = "true";
            });
        };
        lines.querySelectorAll("[data-order-line]").forEach(bindLine);
        supplier?.addEventListener("change", () => {
            lines.querySelectorAll("[data-order-line]").forEach((line) => {
                const product = line.querySelector('select[name$="-product"]');
                const cost = line.querySelector('input[name$="-unit_cost"]');
                if (product && product.value && cost && cost.dataset.manual !== "true") {
                    cost.value = priceFor(product.value);
                }
            });
        });

        const addLine = () => {
            const index = Number(totalForms.value);
            const markup = template.innerHTML.replaceAll("__prefix__", String(index));
            lines.insertAdjacentHTML("beforeend", markup);
            totalForms.value = String(index + 1);
            bindLine(lines.lastElementChild);
            return lines.lastElementChild;
        };
        addButton.addEventListener("click", addLine);

        const search = form.querySelector("[data-product-search]");
        search?.addEventListener("input", () => {
            const term = search.value.trim().toLocaleLowerCase();
            lines.querySelectorAll('select[name$="-product"]').forEach((select) => {
                Array.from(select.options).forEach((option) => {
                    option.hidden = Boolean(term && option.value && !option.text.toLocaleLowerCase().includes(term));
                });
            });
        });

        const suggestButton = form.querySelector("[data-suggest-low-stock]");
        const suggestionStatus = form.querySelector("[data-suggestion-status]");
        suggestButton?.addEventListener("click", async () => {
            if (!supplier || !supplier.value) {
                suggestionStatus.textContent = "Choose a supplier first.";
                return;
            }
            suggestButton.disabled = true;
            suggestionStatus.textContent = "Finding products to reorder…";
            try {
                const response = await fetch(form.dataset.suggestionsUrl + "?supplier=" + encodeURIComponent(supplier.value), {
                    credentials: "same-origin",
                    headers: { "Accept": "application/json" }
                });
                if (!response.ok) throw new Error("Suggestions could not be loaded.");
                const data = await response.json();
                if (!data.items.length) {
                    suggestionStatus.textContent = "No low-stock products are assigned to this supplier.";
                    return;
                }
                data.items.forEach((item) => {
                    let line = Array.from(lines.querySelectorAll("[data-order-line]")).find((row) => {
                        const select = row.querySelector('select[name$="-product"]');
                        return select && select.value === item.product_id;
                    });
                    if (!line) {
                        line = Array.from(lines.querySelectorAll("[data-order-line]")).find((row) => {
                            const select = row.querySelector('select[name$="-product"]');
                            return select && !select.value;
                        }) || addLine();
                    }
                    const select = line.querySelector('select[name$="-product"]');
                    select.value = item.product_id;
                    select.dispatchEvent(new Event("change", { bubbles: true }));
                    const quantity = line.querySelector('input[name$="-quantity"]');
                    const cost = line.querySelector('input[name$="-unit_cost"]');
                    quantity.value = item.quantity;
                    if (cost && item.unit_cost) {
                        cost.value = item.unit_cost;
                        cost.dataset.manual = "false";
                    }
                });
                suggestionStatus.textContent = "Added " + data.items.length + " low-stock product(s) to this order.";
            } catch (error) {
                suggestionStatus.textContent = error.message || "Suggestions could not be loaded.";
            } finally {
                suggestButton.disabled = false;
            }
        });
    });

    document.addEventListener("smartbiz:barcode-found", (event) => {
        const detail = event.detail;
        if (!detail || !detail.scanner || detail.scanner.dataset.mode !== "purchase-order") return;
        const form = detail.scanner.closest("[data-retail-order-form]");
        if (!form) return;
        const lines = form.querySelector("[data-retail-order-lines]");
        const productId = String(detail.product.id);
        let line = Array.from(lines.querySelectorAll("[data-order-line]")).find((row) => {
            const select = row.querySelector('select[name$="-product"]');
            return select && select.value === productId;
        });
        if (!line) {
            line = Array.from(lines.querySelectorAll("[data-order-line]")).find((row) => {
                const select = row.querySelector('select[name$="-product"]');
                return select && !select.value;
            });
            if (!line) {
                form.querySelector("[data-add-order-line]").click();
                line = lines.lastElementChild;
            }
            const select = line.querySelector('select[name$="-product"]');
            if (!Array.from(select.options).some((option) => option.value === productId)) {
                const status = detail.scanner.querySelector("[data-scanner-status]");
                if (status) status.textContent = "This product is not available for this purchase order.";
                return;
            }
            select.value = productId;
            select.dispatchEvent(new Event("change", { bubbles: true }));
        }
        const quantity = line.querySelector('input[name$="-quantity"]');
        quantity.value = String((Number(quantity.value) || 0) + 1);
        const status = detail.scanner.querySelector("[data-scanner-status]");
        if (status) status.textContent = "Added one unit to the purchase order.";
    });

    // Prefetch same-origin sidebar pages on hover/touch for instant navigation
    const prefetched = new Set();
    const prefetchLink = (link) => {
        const href = link.getAttribute("href");
        if (!href || href.startsWith("#") || prefetched.has(href)) return;
        if (link.origin !== window.location.origin) return;
        prefetched.add(href);
        const hint = document.createElement("link");
        hint.rel = "prefetch";
        hint.href = href;
        hint.as = "document";
        document.head.appendChild(hint);
    };
    document.querySelectorAll(".retail-nav-link").forEach((link) => {
        link.addEventListener("pointerenter", () => prefetchLink(link), { passive: true, once: true });
        link.addEventListener("touchstart", () => prefetchLink(link), { passive: true, once: true });
    });
});
