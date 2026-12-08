(() => {
    const assistantOrigin = "https://heartful-design-ai.lovable.app";
    const frame = document.querySelector("[data-smartbiz-assistant-frame]");
    const status = document.querySelector("[data-smartbiz-assistant-data-status]");
    if (!frame || !status) return;

    let ready = false;
    let sending = false;

    function numericMetrics(source, fields) {
        if (!source || typeof source !== "object" || Array.isArray(source)) return {};

        return Object.fromEntries(fields.flatMap((field) => {
            const value = source[field];
            if (
                (typeof value !== "number" && typeof value !== "string")
                || (typeof value === "string" && !value.trim())
                || !Number.isFinite(Number(value))
            ) return [];
            return [[field, Number(value)]];
        }));
    }

    async function getJson(path) {
        const response = await fetch(path, {
            credentials: "same-origin",
            cache: "no-store",
            headers: { Accept: "application/json" },
        });
        if (!response.ok) {
            throw new Error(`Business summary request failed (${response.status}): ${path}`);
        }
        if (!(response.headers.get("content-type") || "").includes("application/json")) {
            throw new Error(`Business summary request returned a non-JSON response: ${path}`);
        }
        return response.json();
    }

    async function pushBusinessSummary() {
        if (document.hidden || !ready || sending || !frame.contentWindow) return;

        sending = true;
        try {
            const [dashboardData, salesData, inventoryData] = await Promise.all([
                getJson("/analytics/api/dashboard-data/?period=month"),
                getJson("/sales/api/stats/"),
                getJson("/inventory/api/stats/"),
            ]);
            const salesStats = Object.fromEntries(
                ["today", "week", "month"].flatMap((period) => {
                    const summary = numericMetrics(salesData[period], ["count", "revenue"]);
                    return Object.keys(summary).length ? [[period, summary]] : [];
                }),
            );
            const inventoryStats = numericMetrics(inventoryData, [
                "total_products",
                "low_stock",
                "out_of_stock",
                "stock_value",
            ]);
            const dashboard = numericMetrics(dashboardData, [
                "total_revenue",
                "revenue_change",
                "gross_profit",
                "total_expenses",
                "net",
                "total_customers",
                "new_customers",
            ]);
            const completedSales = Number(dashboardData.sales_breakdown?.completed);
            if (Number.isFinite(completedSales)) dashboard.total_sales = completedSales;
            if (dashboard.total_revenue !== undefined && completedSales > 0) {
                dashboard.average_order_value = dashboard.total_revenue / completedSales;
            }
            if (dashboard.revenue_change !== undefined) {
                dashboard.revenue_growth = dashboard.revenue_change;
                delete dashboard.revenue_change;
            }
            if (inventoryStats.total_products !== undefined) {
                dashboard.total_products = inventoryStats.total_products;
            }
            if (inventoryStats.low_stock !== undefined) {
                dashboard.low_stock_count = inventoryStats.low_stock;
            }
            if (inventoryStats.out_of_stock !== undefined) {
                dashboard.out_of_stock_count = inventoryStats.out_of_stock;
            }
            if (dashboard.net !== undefined) {
                dashboard.total_profit = dashboard.net;
                delete dashboard.net;
            }

            const payload = {
                type: "smartbiz:data",
                data: {
                    dashboard,
                    salesStats,
                    inventoryStats,
                    currency: frame.dataset.currency || "",
                    period: "dashboard_summary",
                    business: {
                        name: frame.dataset.businessName || "",
                    },
                    page: {
                        dashboardPath: frame.dataset.dashboardPath || "/",
                        assistantPath: frame.dataset.assistantPath || "/ai/assistant/",
                        path: window.location.pathname,
                        title: document.title,
                    },
                },
            };

            frame.contentWindow.postMessage(payload, assistantOrigin);
            frame.contentWindow.postMessage({
                type: "smartbiz:context",
                context: payload.data,
            }, assistantOrigin);
            if (status) status.textContent = "Connected. Dashboard summaries are available.";
        } catch (error) {
            console.error("Could not refresh external assistant business summaries.", error);
            if (status) status.textContent = "Business summaries could not be refreshed. The external assistant may have stale figures.";
        } finally {
            sending = false;
        }
    }

    window.addEventListener("message", (event) => {
        if (
            event.origin !== assistantOrigin
            || event.source !== frame.contentWindow
            || event.data?.type !== "smartbiz:ready"
        ) return;
        ready = true;
        pushBusinessSummary();
    });

    frame.addEventListener("load", pushBusinessSummary);
    window.setInterval(pushBusinessSummary, 30000);
})();
