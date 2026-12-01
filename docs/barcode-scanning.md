# Barcode scanning

The scanner is shared by the retail, hardware, and electronics POS screens, product create/edit, stock counts, and purchase-order receiving. It uses `BarcodeDetector` when available and loads the locally hosted `html5-qrcode` fallback only on browsers that need it. Its license is included in `static/vendor/html5-qrcode.LICENSE`.

Camera access requires HTTPS (or `localhost`) and browser permission. Manual barcode entry and USB/Bluetooth keyboard-wedge scanners do not need camera access. The POS keeps a focused, visually hidden input for wedge scanners; the scanner should send Enter after each code. Recent minimal product lookups are cached in browser storage per business for 30 seconds.

Each product has one barcode. Barcodes must be unique within a business, while another business may use the same code. Multiple barcodes per product are not supported yet.

## Manual test checklist

### Chrome on Android

1. Open SmartBiz over HTTPS, sign in, and open the retail, hardware, or electronics POS.
2. Tap **Use camera** and allow access. Confirm the rear camera opens; scan a stocked product and confirm it is added once.
3. Keep the same code in view briefly and confirm it is not added repeatedly without removing and showing it again. Scan it again and confirm cart quantity increments.
4. If the device supports a torch, toggle it on and off. Confirm the short sound and vibration on a successful scan.
5. Deny camera permission (or use an insecure HTTP address) and confirm the message explains the issue and manual entry still works.
6. Enter an unknown code and confirm **Product not found** and **Create product** opens the add-product form with that code filled in.
7. Open a stock count, scan a product, enter the physical count, and save it. Open a purchase order, scan a listed product, and verify each scan increases the quantity being received by one. Confirm a product not on that order does not change a line.
8. Create or edit a product, scan a code, and confirm the barcode field is filled.

### Desktop with a USB/Bluetooth scanner

1. Open a POS and connect a keyboard-wedge scanner configured to send Enter after each barcode.
2. Scan a stocked code without clicking an input first. Confirm the product is added and a second scan increases quantity.
3. Scan an unknown code and follow **Create product**; confirm the code is prefilled.
4. Use manual entry to verify the lookup path when no camera is available.

Also verify that the same barcode can be saved for two different businesses, but a duplicate within one business is rejected with a link to the existing product.
