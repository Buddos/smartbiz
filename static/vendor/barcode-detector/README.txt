SmartBiz Scanner v2 uses self-hosted, pinned barcode decoder assets.

- barcode-detector 3.2.5 (MIT), polyfill-3.2.5.js
  https://www.npmjs.com/package/barcode-detector
  npm tarball integrity: sha512-TuJdsjU5U+b8+O5G1/ZgR8VeLHd1T/5GpjPDJLoafNZYuf438vVP6jriuvR1S9PWVbR2ZoOKleKEzG5ltdaM5g==
- zxing-wasm 3.1.8 (MIT), zxing-reader-3.1.8.wasm
  https://www.npmjs.com/package/zxing-wasm
  npm tarball integrity: sha512-FpxLK7/lfZrlnmqoRUZd+4qpVlYabsuPx6tRxzN7V/E9IwijQ1dOJSlJGHoA2Yc62hkdvzDD8+qjRPGUx+5j+g==

The worker overrides ZXing's default CDN path to this same-origin static directory.
Update the service-worker cache name when replacing either asset.
