# Offline retail sales

The retail POS saves completed offline-ready sales in IndexedDB before attempting
to sync them. The queue is partitioned by business and cashier on the current
browser profile. Do not clear site data or uninstall the browser while sales are
pending. Keep the POS tab open while offline; the authenticated POS page itself
is not cached in a shared service-worker cache.

Offline checkout supports cash, manual M-Pesa references, and credit against the
last cached customer balance and limit. Live M-Pesa requests are not available
offline. The saved stock and prices are snapshots: the server accepts sales even
when stock is no longer available, records negative stock, and flags price or
total differences during sync. Offline credit can fail at sync if the current
balance has changed; use **Fix and retry** after resolving the reason.

## Manual test: low-end Android

1. Sign in as a retail cashier, open the POS, wait for the product catalogue and
   customer credit data to finish refreshing, and check that the pending count
   is visible.
2. Put Chrome into airplane mode (or disable Wi-Fi and mobile data). Confirm the
   POS reports offline and its standard online form is disabled.
3. Use product search or the camera scanner to add products. Complete five cash
   or manual-reference M-Pesa sales. Credit sales should only be used with a
   saved customer that has enough cached limit; the POS warns that the balance
   may be stale.
4. Open **View pending sales**. Confirm there are five queued receipts marked
   **Offline receipt**, with the expected items and totals. Print one receipt
   and confirm the offline label is printed.
5. Restore connectivity. Wait for automatic sync, or tap **Sync now**. Confirm
   the pending count returns to zero and each sale is marked synced.
6. Open each server sale/receipt and compare its lines, charged prices, total,
   payment reference, and receipt number with the offline copy. Confirm any
   changed price/total is flagged and any negative stock has a manager alert.
7. Submit the same queued sale twice in a test environment and confirm the
   server creates only one sale. Also test a mixed batch with one invalid item;
   the valid sale should still sync and the failed sale should remain available
   to fix and retry.
8. While a sale is pending, try to sign out. Cancel once and confirm the queue
   remains; sign out only after accepting the warning. Sign in as another
   cashier on the same device and confirm their local queue is separate.

Background Sync is browser-dependent. The open POS page also syncs on reconnect,
when opened, periodically while online, and when **Sync now** is tapped.
