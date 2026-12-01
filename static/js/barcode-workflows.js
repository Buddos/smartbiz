document.addEventListener("smartbiz:barcode-found", (event) => {
    const detail = event.detail;
    const mode = detail.scanner.dataset.mode;
    if (mode === "receiving") {
        const form = detail.scanner.closest("[data-purchase-receive-form]");
        const quantity = Array.from(form.querySelectorAll("[data-product-id]"))
            .find((field) => field.dataset.productId === detail.product.id);
        if (!quantity) {
            detail.scanner.querySelector("[data-scanner-status]").textContent =
                "This product is not on this purchase order.";
            return;
        }
        const maximum = Number.parseInt(quantity.max || "0", 10);
        const current = Number.parseInt(quantity.value || "0", 10) || 0;
        if (current >= maximum) {
            detail.scanner.querySelector("[data-scanner-status]").textContent =
                "The full ordered quantity has already been received.";
            return;
        }
        quantity.value = String(current + 1);
        quantity.dispatchEvent(new Event("input", { bubbles: true }));
        return;
    }

    if (mode === "stock-count") {
        const form = detail.scanner.closest("form");
        const product = form.querySelector('[name="product"]');
        const quantity = form.querySelector('[name="counted_quantity"]');
        const option = Array.from(product.options).find((item) => item.value === detail.product.id);
        if (!option) {
            detail.scanner.querySelector("[data-scanner-status]").textContent =
                "This product is not available for this stock count.";
            return;
        }
        product.value = detail.product.id;
        quantity.focus();
    }
});
