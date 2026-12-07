(() => {
    const CACHE_TTL_MS = 30000;
    const CACHE_LIMIT = 50;
    let successAudioContext = null;

    function setStatus(root, message) {
        root.querySelector("[data-scanner-status]").textContent = message;
    }

    function cacheKey(root) {
        return `smartbiz-barcode-${root.dataset.businessId || "unknown"}`;
    }

    function readCache(root, barcode) {
        try {
            const cache = JSON.parse(window.localStorage.getItem(cacheKey(root)) || "{}");
            const entry = cache[barcode];
            if (entry && Date.now() - entry.savedAt < CACHE_TTL_MS) return entry.product;
            return null;
        } catch (error) {
            console.warn("Barcode cache could not be read.", error);
            return null;
        }
    }

    function writeCache(root, barcode, product) {
        try {
            const cache = JSON.parse(window.localStorage.getItem(cacheKey(root)) || "{}");
            cache[barcode] = { product, savedAt: Date.now() };
            const entries = Object.keys(cache).sort((a, b) => cache[b].savedAt - cache[a].savedAt);
            entries.slice(CACHE_LIMIT).forEach((key) => delete cache[key]);
            window.localStorage.setItem(cacheKey(root), JSON.stringify(cache));
        } catch (error) {
            console.warn("Barcode cache could not be updated.", error);
        }
    }

    function signalSuccess() {
        if (navigator.vibrate) navigator.vibrate(70);
        if (!successAudioContext || successAudioContext.state !== "running") return;
        try {
            const audio = successAudioContext;
            const oscillator = audio.createOscillator();
            const gain = audio.createGain();
            oscillator.frequency.value = 880;
            gain.gain.value = 0.06;
            oscillator.connect(gain);
            gain.connect(audio.destination);
            oscillator.start();
            oscillator.stop(audio.currentTime + 0.09);
            oscillator.onended = () => {
                oscillator.disconnect();
                gain.disconnect();
            };
        } catch (error) {
            console.warn("Barcode success sound could not be played.", error);
        }
    }

    function prepareSuccessSound() {
        const AudioContextClass = window.AudioContext || window.webkitAudioContext;
        if (!AudioContextClass) return;
        try {
            if (!successAudioContext || successAudioContext.state === "closed") {
                successAudioContext = new AudioContextClass();
            }
            successAudioContext.resume().catch((error) => {
                console.warn("Barcode success sound could not be enabled.", error);
            });
        } catch (error) {
            console.warn("Barcode success sound could not be enabled.", error);
        }
    }

    function dispatch(name, root, barcode, product) {
        document.dispatchEvent(new CustomEvent(name, {
            detail: { scanner: root, barcode, product },
        }));
    }

    function showNotFound(root, barcode) {
        const notice = root.querySelector("[data-not-found]");
        const message = root.querySelector("[data-not-found-message]");
        const link = root.querySelector("[data-create-product-link]");
        const url = new URL(root.dataset.createUrl, window.location.origin);
        url.searchParams.set("barcode", barcode);
        link.href = url.toString();
        if (root.dataset.mode === "barcode-field") {
            notice.hidden = true;
            setStatus(root, `Barcode scanned: ${barcode}. Ready to add it to this product.`);
        } else {
            message.textContent = "No matching product is in the catalog.";
            notice.hidden = false;
            setStatus(root, `Barcode scanned: ${barcode}.`);
        }
        dispatch("smartbiz:barcode-not-found", root, barcode, null);
    }

    async function lookup(root, value) {
        const barcode = String(value || "").trim();
        if (!barcode) {
            setStatus(root, "Enter or scan a barcode.");
            return;
        }
        root.querySelector("[data-not-found]").hidden = true;
        if (!navigator.onLine && window.SmartBizOfflineSales) {
            const offlineProduct = await window.SmartBizOfflineSales.lookupBarcode(barcode);
            if (offlineProduct) {
                setStatus(root, `Found ${offlineProduct.name} in the saved catalog.`);
                dispatch("smartbiz:barcode-found", root, barcode, offlineProduct);
            } else {
                showNotFound(root, barcode);
            }
            return;
        }
        const cached = readCache(root, barcode);
        if (cached) {
            setStatus(root, `Found ${cached.name}.`);
            dispatch("smartbiz:barcode-found", root, barcode, cached);
            return;
        }

        setStatus(root, `Barcode scanned: ${barcode}. Checking the catalog…`);
        try {
            const url = new URL(root.dataset.apiUrl, window.location.origin);
            url.searchParams.set("barcode", barcode);
            const response = await fetch(url.toString(), {
                credentials: "same-origin",
                headers: { Accept: "application/json" },
            });
            if (response.status === 404) {
                showNotFound(root, barcode);
                return;
            }
            if (!response.ok) throw new Error(`Barcode lookup failed (${response.status}).`);
            const product = await response.json();
            writeCache(root, barcode, product);
            setStatus(root, `Found ${product.name}.`);
            dispatch("smartbiz:barcode-found", root, barcode, product);
        } catch (error) {
            console.error("Barcode lookup failed.", error);
            setStatus(root, `Barcode ${barcode} was scanned, but lookup failed. Check your connection and try again.`);
        }
    }

    function loadFallback(root) {
        return new Promise((resolve, reject) => {
            if (window.Html5Qrcode) {
                resolve();
                return;
            }
            const script = document.createElement("script");
            script.src = root.dataset.fallbackScript;
            script.onload = resolve;
            script.onerror = () => reject(new Error("The camera scanner library could not be loaded."));
            document.head.appendChild(script);
        });
    }

    function permissionMessage(error) {
        if (error && error.name === "NotAllowedError") {
            return "Camera access was denied. Allow camera access in your browser settings, or enter the barcode manually.";
        }
        if (error && error.name === "NotFoundError") {
            return "No camera was found. Enter the barcode manually.";
        }
        if (!window.isSecureContext) {
            return "Camera scanning needs HTTPS. Open this site over HTTPS or enter the barcode manually.";
        }
        return "Camera could not start. Check browser permissions or enter the barcode manually.";
    }

    function mount(root) {
        const startButton = root.querySelector("[data-camera-start]");
        const stopButton = root.querySelector("[data-camera-stop]");
        const torchButton = root.querySelector("[data-torch-toggle]");
        const cameraView = root.querySelector("[data-camera-view]");
        const manualInput = root.querySelector("[data-manual-input]");
        const wedgeInput = root.querySelector("[data-barcode-wedge]");
        const continuousToggle = root.querySelector("[data-continuous]");
        let stream = null;
        let detector = null;
        let fallbackScanner = null;
        let scanTimer = null;
        let lastScanned = "";
        let lastScannedAt = 0;
        let torchEnabled = false;

        function acceptBarcode(value, fromCamera) {
            const barcode = String(value || "").trim();
            if (!barcode) return;
            if (fromCamera && barcode === lastScanned && Date.now() - lastScannedAt < 1500) return;
            lastScanned = barcode;
            lastScannedAt = Date.now();
            signalSuccess();
            dispatch("smartbiz:barcode-scanned", root, barcode, null);
            lookup(root, barcode);
            if (!continuousToggle.checked) stopCamera();
        }

        function stopCamera() {
            if (scanTimer) window.clearTimeout(scanTimer);
            scanTimer = null;
            if (fallbackScanner) {
                const scanner = fallbackScanner;
                fallbackScanner = null;
                scanner.stop()
                    .then(() => scanner.clear())
                    .catch((error) => console.warn("Camera scanner did not stop cleanly.", error));
            }
            if (stream) {
                stream.getTracks().forEach((track) => track.stop());
                stream = null;
            }
            detector = null;
            cameraView.innerHTML = "";
            cameraView.hidden = true;
            stopButton.hidden = true;
            startButton.hidden = false;
            torchButton.hidden = true;
            torchEnabled = false;
        }

        async function startNativeCamera() {
            stream = await navigator.mediaDevices.getUserMedia({
                audio: false,
                video: { facingMode: { ideal: "environment" } },
            });
            const video = document.createElement("video");
            video.autoplay = true;
            video.muted = true;
            video.playsInline = true;
            cameraView.replaceChildren(video);
            cameraView.hidden = false;
            video.srcObject = stream;
            await video.play();
            const supportedFormats = await BarcodeDetector.getSupportedFormats();
            const wantedFormats = [
                "aztec", "codabar", "code_39", "code_93", "code_128", "data_matrix",
                "ean_13", "ean_8", "itf", "pdf417", "qr_code", "upc_a", "upc_e",
            ];
            const formats = wantedFormats.filter((format) => supportedFormats.includes(format));
            if (!formats.length) throw new Error("No supported barcode formats are available.");
            detector = new BarcodeDetector({ formats });
            const track = stream.getVideoTracks()[0];
            const capabilities = track.getCapabilities ? track.getCapabilities() : {};
            torchButton.hidden = !capabilities.torch;
            const scan = async () => {
                if (!detector || video.readyState < 2) {
                    scanTimer = window.setTimeout(scan, 180);
                    return;
                }
                try {
                    const detections = await detector.detect(video);
                    if (detections.length) {
                        acceptBarcode(detections[0].rawValue, true);
                    } else if (Date.now() - lastScannedAt > 900) {
                        lastScanned = "";
                    }
                } catch (error) {
                    console.warn("Camera frame could not be scanned.", error);
                }
                scanTimer = window.setTimeout(scan, 180);
            };
            scan();
        }

        async function startFallbackCamera() {
            await loadFallback(root);
            const container = document.createElement("div");
            container.id = `barcode-camera-${Math.random().toString(36).slice(2)}`;
            cameraView.replaceChildren(container);
            cameraView.hidden = false;
            const formats = window.Html5QrcodeSupportedFormats;
            const formatsToSupport = [
                "AZTEC",
                "CODABAR",
                "CODE_39",
                "CODE_93",
                "CODE_128",
                "DATA_MATRIX",
                "EAN_13",
                "EAN_8",
                "ITF",
                "MAXICODE",
                "PDF_417",
                "QR_CODE",
                "RSS_14",
                "RSS_EXPANDED",
                "UPC_A",
                "UPC_E",
                "UPC_EAN_EXTENSION",
            ].map((format) => formats[format]).filter((format) => format !== undefined);
            fallbackScanner = new window.Html5Qrcode(container.id, {
                formatsToSupport,
            });
            await fallbackScanner.start(
                { facingMode: "environment" },
                { fps: 8, aspectRatio: 1.4 },
                (decodedText) => acceptBarcode(decodedText, true),
                () => {
                    if (Date.now() - lastScannedAt > 900) lastScanned = "";
                },
            );
            const capabilities = fallbackScanner.getRunningTrackCapabilities
                ? fallbackScanner.getRunningTrackCapabilities()
                : {};
            torchButton.hidden = !capabilities.torch;
        }

        startButton.addEventListener("click", async () => {
            prepareSuccessSound();
            if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
                setStatus(root, permissionMessage());
                return;
            }
            startButton.hidden = true;
            stopButton.hidden = false;
            setStatus(root, "Starting camera…");
            try {
                if ("BarcodeDetector" in window) {
                    try {
                        await startNativeCamera();
                    } catch (nativeError) {
                        stopCamera();
                        if (nativeError.name === "NotAllowedError" || nativeError.name === "NotFoundError") {
                            throw nativeError;
                        }
                        await startFallbackCamera();
                    }
                } else {
                    await startFallbackCamera();
                }
                setStatus(root, "Point the rear camera at a barcode.");
            } catch (error) {
                console.error("Camera scanner could not start.", error);
                stopCamera();
                setStatus(root, permissionMessage(error));
            }
        });
        stopButton.addEventListener("click", stopCamera);
        torchButton.addEventListener("click", async () => {
            try {
                if (stream) {
                    const track = stream.getVideoTracks()[0];
                    torchEnabled = !torchEnabled;
                    await track.applyConstraints({ advanced: [{ torch: torchEnabled }] });
                } else if (fallbackScanner) {
                    torchEnabled = !torchEnabled;
                    await fallbackScanner.applyVideoConstraints({ advanced: [{ torch: torchEnabled }] });
                }
                torchButton.textContent = torchEnabled ? "Turn torch off" : "Turn torch on";
                torchButton.setAttribute("aria-pressed", String(torchEnabled));
            } catch (error) {
                console.warn("Torch control is unavailable.", error);
                setStatus(root, "Torch control is not available on this camera.");
            }
        });
        function submitManualCode() {
            acceptBarcode(manualInput.value, false);
            manualInput.value = "";
        }
        root.querySelector("[data-manual-submit]").addEventListener("click", submitManualCode);
        manualInput.addEventListener("keydown", (event) => {
            if (event.key === "Enter") {
                event.preventDefault();
                submitManualCode();
            }
        });
        if (wedgeInput) {
            wedgeInput.addEventListener("keydown", (event) => {
                if (event.key === "Enter") {
                    event.preventDefault();
                    acceptBarcode(wedgeInput.value, false);
                    wedgeInput.value = "";
                    wedgeInput.focus();
                }
            });
            if (root.dataset.mode !== "pos") {
                window.setTimeout(() => wedgeInput.focus(), 0);
                document.addEventListener("pointerup", (event) => {
                    const target = event.target;
                    const editable = target instanceof HTMLElement
                        && (target.isContentEditable || ["INPUT", "SELECT", "TEXTAREA"].includes(target.tagName));
                    if (!editable) window.setTimeout(() => wedgeInput.focus(), 0);
                });
            }
        }
        if (root.dataset.mode === "barcode-field") {
            document.addEventListener("smartbiz:barcode-scanned", (event) => {
                if (event.detail.scanner !== root) return;
                const field = document.getElementById("barcode");
                if (field) {
                    field.value = event.detail.barcode;
                    field.focus();
                }
            });
        }
        root.addEventListener("smartbiz:scanner-stop", stopCamera);
    }

    document.addEventListener("DOMContentLoaded", () => {
        document.querySelectorAll("[data-barcode-scanner]").forEach(mount);
    });

    window.SmartBizBarcodeScanner = { lookup };
})();
