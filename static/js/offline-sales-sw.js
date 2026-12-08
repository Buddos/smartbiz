const OFFLINE_DB_PREFIX = "smartbiz-offline-retail-";
const SCANNER_CACHE = "smartbiz-scanner-assets-v2-1";
const SCANNER_ASSETS = [
    "/static/js/barcode-scanner.js",
    "/static/js/barcode-scanner-core.js",
    "/static/js/barcode-decoder-worker.js",
    "/static/vendor/barcode-detector/polyfill-3.2.5.js",
    "/static/vendor/barcode-detector/zxing-reader-3.1.8.wasm",
];

self.addEventListener("install", (event) => {
    event.waitUntil((async () => {
        const cache = await caches.open(SCANNER_CACHE);
        await cache.addAll(SCANNER_ASSETS);
        await self.skipWaiting();
    })());
});

self.addEventListener("activate", (event) => {
    event.waitUntil((async () => {
        const cacheNames = await caches.keys();
        await Promise.all(cacheNames
            .filter((name) => name.startsWith("smartbiz-scanner-assets-") && name !== SCANNER_CACHE)
            .map((name) => caches.delete(name)));
        await self.clients.claim();
    })());
});

self.addEventListener("fetch", (event) => {
    const requestUrl = new URL(event.request.url);
    if (event.request.method !== "GET" || requestUrl.origin !== self.location.origin) return;
    if (!SCANNER_ASSETS.includes(requestUrl.pathname)) return;
    event.respondWith((async () => {
        const cached = await caches.match(event.request);
        return cached || fetch(event.request);
    })());
});

self.addEventListener("sync", (event) => {
    if (!event.tag.startsWith("offline-sales-")) return;
    const partition = event.tag.slice("offline-sales-".length);
    event.waitUntil(syncPartition(partition));
});

function openDatabase(name) {
    return new Promise((resolve, reject) => {
        const request = indexedDB.open(name);
        request.onsuccess = () => resolve(request.result);
        request.onerror = () => reject(request.error || new Error("Offline sales storage is unavailable."));
    });
}

function getAll(store) {
    return new Promise((resolve, reject) => {
        const request = store.getAll();
        request.onsuccess = () => resolve(request.result);
        request.onerror = () => reject(request.error || new Error("Could not read the offline sales queue."));
    });
}

function getValue(store, key) {
    return new Promise((resolve, reject) => {
        const request = store.get(key);
        request.onsuccess = () => resolve(request.result ? request.result.value : null);
        request.onerror = () => reject(request.error || new Error("Could not read offline sync settings."));
    });
}

function saveRows(db, rows) {
    return new Promise((resolve, reject) => {
        const transaction = db.transaction("outbox", "readwrite");
        const store = transaction.objectStore("outbox");
        rows.forEach((row) => store.put(row));
        transaction.oncomplete = resolve;
        transaction.onerror = () => reject(transaction.error || new Error("Could not update the offline sales queue."));
        transaction.onabort = () => reject(transaction.error || new Error("Offline queue update was interrupted."));
    });
}

async function syncPartition(partition) {
    const db = await openDatabase(`${OFFLINE_DB_PREFIX}${partition}`);
    try {
        const readTransaction = db.transaction(["meta", "outbox"], "readonly");
        const [syncUrl, csrfToken, sales] = await Promise.all([
            getValue(readTransaction.objectStore("meta"), "sync_url"),
            getValue(readTransaction.objectStore("meta"), "csrf_token"),
            getAll(readTransaction.objectStore("outbox")),
        ]);
        if (!syncUrl) throw new Error("Offline sync endpoint is missing.");
        const now = Date.now();
        const queued = sales.filter((sale) =>
            (sale.status === "queued" || sale.status === "failed")
            && Number(sale.next_attempt_at || 0) <= now,
        ).slice(0, 25);
        if (!queued.length) return;
        const response = await fetch(syncUrl, {
            method: "POST",
            credentials: "same-origin",
            headers: {
                "Content-Type": "application/json",
                "X-CSRFToken": csrfToken || "",
                Accept: "application/json",
            },
            body: JSON.stringify({ sales: queued }),
        });
        if (!response.ok) throw new Error(`Offline sync failed (${response.status}).`);
        const body = await response.json();
        const results = new Map((body.results || []).map((result) => [result.client_sale_id, result]));
        for (const sale of queued) {
            const result = results.get(sale.client_sale_id);
            if (result && (result.status === "created" || result.status === "duplicate")) {
                sale.status = "synced";
                sale.server_sale_id = result.sale_id;
                sale.server_sale_number = result.sale_number;
                sale.total_mismatch = Boolean(result.total_mismatch);
                sale.price_mismatches = result.price_mismatches || [];
                sale.synced_at = new Date().toISOString();
                sale.error = "";
            } else {
                sale.status = "failed";
                sale.retry_count = Number(sale.retry_count || 0) + 1;
                sale.next_attempt_at = Date.now() + Math.min(300000, 2000 * (2 ** Math.min(sale.retry_count, 7)));
                sale.error = result ? result.reason : "The server did not return a result for this sale.";
            }
        }
        await saveRows(db, queued);
        if (sales.length > queued.length) {
            await self.registration.sync.register(`offline-sales-${partition}`);
        }
    } finally {
        db.close();
    }
}
