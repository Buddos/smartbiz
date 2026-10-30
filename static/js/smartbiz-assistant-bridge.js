(() => {
    const assistantOrigin = "https://heartful-design-ai.lovable.app";
    const frames = Array.from(document.querySelectorAll("[data-smartbiz-assistant-frame]"));
    if (!frames.length) return;

    const frame = frames[0];
    const businessType = frame.dataset.businessType || "";
    const endpoints = {
        dashboard: "/analytics/api/dashboard-data/",
        salesStats: "/sales/api/stats/",
        inventoryStats: "/inventory/api/stats/",
    };
    if (businessType === "RESTAURANT") {
        endpoints.restaurant = "/analytics/api/restaurant-dashboard/";
    } else if (businessType === "WHOLESALE") {
        endpoints.wholesale = "/analytics/api/wholesale-dashboard/";
    }

    const metricFields = {
        dashboard: [
            "total_revenue",
            "total_sales",
            "average_order_value",
            "revenue_growth",
            "total_products",
            "low_stock_count",
            "out_of_stock_count",
            "total_customers",
            "new_customers",
            "total_expenses",
            "total_profit",
        ],
        inventoryStats: ["total_products", "low_stock", "out_of_stock", "stock_value"],
        restaurant: [
            "today_revenue",
            "completed_orders",
            "open_orders",
            "average_order",
            "menu_item_count",
            "low_stock_count",
        ],
        wholesale: [
            "today_sales",
            "orders_today",
            "outstanding_ar",
            "overdue_ar",
            "overdue_customers",
            "pending_orders",
            "out_for_delivery",
            "delivered_today",
            "low_stock_skus",
            "stock_value",
        ],
    };

    const pushInProgress = new WeakSet();
    const readyFrames = new WeakSet();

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
            if (response.status !== 403 && response.status !== 404) {
                console.error(`SmartBiz assistant data request failed (${response.status}): ${path}`);
            }
            return null;
        }
        if (!(response.headers.get("content-type") || "").includes("application/json")) {
            console.error(`SmartBiz assistant data request returned a non-JSON response: ${path}`);
            return null;
        }
        return response.json();
    }

    async function pushDashboardData(targetFrame) {
        if (
            document.hidden
            || !readyFrames.has(targetFrame)
            || pushInProgress.has(targetFrame)
            || !targetFrame.contentWindow
        ) return;

        pushInProgress.add(targetFrame);
        try {
            const entries = await Promise.all(
                Object.entries(endpoints).map(async ([key, path]) => {
                    try {
                        const responseData = await getJson(path);
                        if (responseData === null) return null;

                        if (key === "salesStats") {
                            const summary = Object.fromEntries(
                                ["today", "week", "month"].flatMap((period) => {
                                    const metrics = numericMetrics(responseData[period], ["count", "revenue"]);
                                    return Object.keys(metrics).length ? [[period, metrics]] : [];
                                }),
                            );
                            return Object.keys(summary).length ? [key, summary] : null;
                        }

                        const metrics = numericMetrics(responseData, metricFields[key] || []);
                        return Object.keys(metrics).length ? [key, metrics] : null;
                    } catch (error) {
                        console.error(`SmartBiz assistant data request failed: ${path}`, error);
                        return null;
                    }
                }),
            );

            const data = Object.fromEntries(entries.filter(Boolean));
            data.businessType = businessType;
            data.currency = frame.dataset.currency || "";
            data.period = "dashboard_summary";
            targetFrame.contentWindow.postMessage({ type: "smartbiz:data", data }, assistantOrigin);
        } finally {
            pushInProgress.delete(targetFrame);
        }
    }

    window.addEventListener("message", (event) => {
        const targetFrame = frames.find((candidate) => candidate.contentWindow === event.source);
        if (
            event.origin === assistantOrigin
            && targetFrame
            && event.data?.type === "smartbiz:ready"
        ) {
            readyFrames.add(targetFrame);
            pushDashboardData(targetFrame);
        }
    });

    frames.forEach((targetFrame) => {
        targetFrame.addEventListener("load", () => pushDashboardData(targetFrame));
    });
    window.setInterval(() => {
        frames.forEach((targetFrame) => pushDashboardData(targetFrame));
    }, 30000);
})();
