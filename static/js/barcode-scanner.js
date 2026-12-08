(() => {
    let successAudioContext = null;
    let coreLoadPromise = null;

    function setStatus(root, message) {
        const status = root.querySelector("[data-scanner-status]");
        if (status) status.textContent = message;
    }

    function cacheKey(root) {
        return `smartbiz-barcode-${root.dataset.businessId || "unknown"}`;
    }

    function readCache(root, barcode) {
        try {
            const cache = JSON.parse(window.localStorage.getItem(cacheKey(root)) || "{}");
            const entry = cache[barcode];
            if (entry && Date.now() - entry.savedAt < 30000) return entry.product;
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
            entries.slice(50).forEach((key) => delete cache[key]);
            window.localStorage.setItem(cacheKey(root), JSON.stringify(cache));
        } catch (error) {
            console.warn("Barcode cache could not be updated.", error);
        }
    }

    function prepareAudio() {
        const AudioContextClass = window.AudioContext || window.webkitAudioContext;
        if (!AudioContextClass) return;
        try {
            if (!successAudioContext || successAudioContext.state === "closed") {
                successAudioContext = new AudioContextClass();
            }
            if (successAudioContext.state === "suspended") {
                successAudioContext.resume().catch((error) => {
                    console.warn("Barcode sound could not be enabled.", error);
                });
            }
        } catch (error) {
            console.warn("Barcode sound could not be enabled.", error);
        }
    }

    function preferencesKey(root) {
        return `smartbiz-scanner-preferences-${root.dataset.userId || "anonymous"}`;
    }

    function loadPreferences(root) {
        const sound = root.querySelector("[data-sound-enabled]");
        const volume = root.querySelector("[data-sound-volume]");
        const vibration = root.querySelector("[data-vibration-enabled]");
        const continuous = root.querySelector("[data-continuous]");
        try {
            const preferences = JSON.parse(window.localStorage.getItem(preferencesKey(root)) || "{}");
            if (sound) sound.checked = preferences.sound !== false;
            if (volume) volume.value = String(preferences.volume ?? 70);
            if (vibration) vibration.checked = preferences.vibration !== false;
            if (continuous) continuous.checked = preferences.scanMode !== "single";
        } catch (error) {
            console.warn("Scanner preferences could not be read.", error);
        }
    }

    function savePreferences(root) {
        const sound = root.querySelector("[data-sound-enabled]");
        const volume = root.querySelector("[data-sound-volume]");
        const vibration = root.querySelector("[data-vibration-enabled]");
        const continuous = root.querySelector("[data-continuous]");
        try {
            window.localStorage.setItem(preferencesKey(root), JSON.stringify({
                sound: sound ? sound.checked : true,
                volume: volume ? Number(volume.value) : 70,
                vibration: vibration ? vibration.checked : true,
                scanMode: continuous && !continuous.checked ? "single" : "continuous",
            }));
        } catch (error) {
            console.warn("Scanner preferences could not be saved.", error);
        }
    }

    function playFeedback(root, result) {
        const sound = root.querySelector("[data-sound-enabled]");
        const volume = root.querySelector("[data-sound-volume]");
        const vibration = root.querySelector("[data-vibration-enabled]");
        const enabled = !sound || sound.checked;
        const level = (volume ? Number(volume.value) : 70) / 100;
        if (enabled) {
            prepareAudio();
            window.SmartBizBarcodeCore.playAudioFeedback(successAudioContext, result, level);
        }
        if (vibration && vibration.checked && navigator.vibrate) {
            navigator.vibrate(result === "found" ? 70 : result === "unknown" ? [35, 40, 35] : 150);
        }
        const cameraView = root.querySelector("[data-camera-view]");
        if (cameraView) {
            cameraView.classList.remove("is-success", "is-unknown", "is-error");
            cameraView.classList.add(result === "found" ? "is-success" : result === "unknown" ? "is-unknown" : "is-error");
            window.setTimeout(() => {
                cameraView.classList.remove("is-success", "is-unknown", "is-error");
            }, 320);
        }
    }

    function dispatch(name, root, barcode, product, identification = null) {
        document.dispatchEvent(new CustomEvent(name, {
            detail: { scanner: root, barcode, product, identification },
        }));
    }

    function csrfToken() {
        const match = document.cookie.match(/(?:^|; )csrftoken=([^;]+)/);
        return match ? decodeURIComponent(match[1]) : "";
    }

    function showIdentificationSuggestions(root, result) {
        const notice = root.querySelector("[data-not-found]");
        const list = root.querySelector("[data-identification-suggestions]");
        const attribution = root.querySelector("[data-identification-attribution]");
        const suggestions = result.suggestions || [];
        if (list) {
            list.replaceChildren();
            suggestions.slice(0, 3).forEach((suggestion) => {
                const item = document.createElement("li");
                const details = [
                    suggestion.name,
                    suggestion.brand,
                    suggestion.size,
                ].filter(Boolean).join(" · ");
                item.textContent = `${details || "Possible match"} (${Math.round((suggestion.confidence || 0) * 100)}% confidence)`;
                list.appendChild(item);
            });
        }
        if (attribution) {
            const source = result.suggestion && result.suggestion.attribution;
            attribution.textContent = source || "";
        }
        if (notice) notice.hidden = false;
    }

    async function pollExternalSuggestion(root, barcode) {
        for (let attempt = 0; attempt < 8; attempt += 1) {
            await new Promise((resolve) => window.setTimeout(resolve, 500));
            const response = await fetch(`${root.dataset.identifyUrl}?gtin=${encodeURIComponent(barcode)}`, {
                credentials: "same-origin",
                headers: { Accept: "application/json" },
                cache: "no-store",
            });
            if (!response.ok) return null;
            const result = await response.json();
            if (result.status === "found_external") return result;
            if (result.status === "found_in_directory") return result;
            if (!result.external_pending) return null;
        }
        return null;
    }

    function recordMetric(root, values) {
        document.dispatchEvent(new CustomEvent("smartbiz:scanner-metric", {
            detail: {
                timeToFirstDecodeMs: values.timeToFirstDecodeMs ?? null,
                lookupMs: values.lookupMs ?? null,
                pass: values.pass ?? null,
                decoder: values.decoder || "unknown",
                deviceClass: navigator.userAgentData && navigator.userAgentData.mobile
                    ? "mobile"
                    : window.matchMedia("(max-width: 760px)").matches ? "mobile" : "desktop",
                result: values.result || "error",
                failureReason: values.failureReason || null,
            },
        }));
    }

    function showNotFound(root, barcode, identification = null) {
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
        dispatch("smartbiz:barcode-not-found", root, barcode, null, identification);
    }

    async function lookup(root, value, metadata = {}) {
        const barcode = String(value || "").trim();
        if (!barcode) {
            setStatus(root, "Enter or scan a barcode.");
            return "error";
        }
        const lookupStartedAt = performance.now();
        const metric = (result, failureReason = null) => recordMetric(root, {
            ...metadata,
            lookupMs: Math.round(performance.now() - lookupStartedAt),
            result,
            failureReason,
        });
        root.querySelector("[data-not-found]").hidden = true;
        if (root.dataset.mode === "scanner-lab") return "found";

        try {
            if (!navigator.onLine && window.SmartBizOfflineSales) {
                const offlineProduct = await window.SmartBizOfflineSales.lookupBarcode(barcode);
                if (offlineProduct) {
                    setStatus(root, `Found ${offlineProduct.name} in the saved catalog.`);
                    dispatch("smartbiz:barcode-found", root, barcode, offlineProduct);
                    metric("found");
                    return Number(offlineProduct.current_stock) <= 0 ? "unknown" : "found";
                }
                showNotFound(root, barcode);
                metric("unknown", "not-in-offline-catalog");
                return "unknown";
            }

            const cached = readCache(root, barcode);
            if (cached) {
                setStatus(root, `Found ${cached.name}.`);
                dispatch("smartbiz:barcode-found", root, barcode, cached);
                metric("found");
                return Number(cached.current_stock) <= 0 ? "unknown" : "found";
            }

            setStatus(root, `Barcode scanned: ${barcode}. Checking the catalog…`);
            const url = new URL(root.dataset.identifyUrl, window.location.origin);
            url.searchParams.set("gtin", barcode);
            const response = await fetch(url.toString(), {
                credentials: "same-origin",
                headers: { Accept: "application/json" },
            });
            if (!response.ok) throw new Error(`Barcode lookup failed (${response.status}).`);
            const result = await response.json();
            if (result.status === "found_in_shop") {
                const product = result.product;
                writeCache(root, barcode, product);
                if (window.SmartBizOfflineSales && window.SmartBizOfflineSales.cacheBarcode) {
                    window.SmartBizOfflineSales.cacheBarcode(barcode, product).catch(() => {});
                }
                setStatus(root, `Found ${product.name}.`);
                dispatch("smartbiz:barcode-found", root, barcode, product);
                metric("found");
                return Number(product.current_stock) <= 0 ? "unknown" : "found";
            }
            showNotFound(root, barcode, result);
            if (result.status === "found_in_directory") {
                showIdentificationSuggestions(root, { suggestions: [result.suggestion] });
                setStatus(root, `Possible match: ${result.suggestion.name}. Confirm before adding.`);
            } else if (result.status === "found_external") {
                showIdentificationSuggestions(root, { suggestions: [result.suggestion], suggestion: result.suggestion });
                setStatus(root, `External suggestion: ${result.suggestion.name}. Confirm before adding.`);
            } else {
                showIdentificationSuggestions(root, result);
                if (result.external_pending) {
                    pollExternalSuggestion(root, barcode).then((external) => {
                        if (!external) return;
                        showIdentificationSuggestions(root, external);
                        setStatus(root, `Suggestion ready: ${external.suggestion.name}. Confirm before adding.`);
                    });
                }
            }
            metric("unknown", "not-in-shop-catalog");
            return "unknown";
        } catch (error) {
            console.error("Barcode lookup failed.", error);
            setStatus(root, `Barcode ${barcode} was scanned, but lookup failed. Check your connection and try again.`);
            metric("error", "lookup-failed");
            return "error";
        }
    }

    function makeWorker(root, onMessage) {
        const worker = new Worker(root.dataset.workerUrl);
        let resolveReady;
        let rejectReady;
        let initialized = false;
        const ready = new Promise((resolve, reject) => {
            resolveReady = resolve;
            rejectReady = reject;
        });
        worker.addEventListener("message", (event) => {
            if (!initialized && event.data.type === "ready") {
                initialized = true;
                resolveReady(event.data);
                return;
            }
            if (!initialized && event.data.type === "error") {
                rejectReady(new Error(event.data.error));
                return;
            }
            onMessage(event.data);
        });
        worker.addEventListener("error", (event) => {
            const error = new Error(event.message || "The barcode decoder worker failed.");
            if (!initialized) rejectReady(error);
            else onMessage({ type: "error", error: error.message });
        });
        worker.postMessage({
            type: "init",
            polyfillUrl: root.dataset.polyfillUrl,
            wasmUrl: root.dataset.wasmUrl,
        });
        return { worker, ready };
    }

    function sendFrame(worker, bitmap, pass) {
        return new Promise((resolve) => {
            const handleMessage = (event) => {
                if (event.data.type !== "result" && event.data.type !== "error") return;
                worker.removeEventListener("message", handleMessage);
                resolve(event.data);
            };
            worker.addEventListener("message", handleMessage);
            worker.postMessage({ type: "frame", bitmap, pass }, [bitmap]);
        });
    }

    function mount(root) {
        const core = window.SmartBizBarcodeCore;
        if (!core) {
            setStatus(root, "Barcode validation is unavailable. Reload the page and try again.");
            return;
        }

        const startButton = root.querySelector("[data-camera-start]");
        const stopButton = root.querySelector("[data-camera-stop]");
        const torchButton = root.querySelector("[data-torch-toggle]");
        const zoomControl = root.querySelector("[data-zoom-control]");
        const cameraView = root.querySelector("[data-camera-view]");
        const videoHost = root.querySelector("[data-video-host]");
        const manualForm = root.querySelector("[data-manual-form]");
        const manualInput = root.querySelector("[data-manual-input]");
        const manualSubmit = root.querySelector("[data-manual-submit]");
        const manualState = root.querySelector("[data-manual-state]");
        const continuousToggle = root.querySelector("[data-continuous]");
        const fallbackActions = root.querySelector("[data-fallback-actions]");
        const typeDigitsButton = root.querySelector("[data-type-digits]");
        const photoButton = root.querySelector("[data-photo-button]");
        const photoInput = root.querySelector("[data-photo-input]");
        const torchHint = root.querySelector("[data-torch-hint]");
        const scannerHint = root.querySelector("[data-scanner-hint]");
        const labResult = root.querySelector("[data-lab-result]");
        let stream = null;
        let track = null;
        let video = null;
        let worker = null;
        let workerBusy = false;
        let cameraRunning = false;
        let animationFrame = null;
        let noReadTimer = null;
        let fallbackTimer = null;
        let idleTimer = null;
        let lastFrameSentAt = 0;
        let noReadSince = 0;
        let measurementStartedAt = 0;
        let cameraStartedAt = 0;
        let passIndex = 0;
        let decoderName = "unknown";
        let torchEnabled = false;
        let lastInvalidBuzzAt = 0;
        let liveFailedAttempts = 0;
        let liveVisionInFlight = false;
        let frameConfirmation = new core.FrameConfirmation();
        let sameCodeGuard = new core.SameCodeGuard();

        loadPreferences(root);

        function resetIdleTimer() {
            window.clearTimeout(idleTimer);
            if (cameraRunning) {
                idleTimer = window.setTimeout(() => {
                    setStatus(root, "Camera paused after 60 seconds without activity.");
                    stopCamera();
                }, 60000);
            }
        }

        function showManualEntry() {
            manualForm.hidden = false;
            manualInput.focus();
        }

        function markRead() {
            noReadSince = Date.now();
            measurementStartedAt = noReadSince;
            cameraStartedAt = noReadSince;
            liveFailedAttempts = 0;
            passIndex = 0;
            window.clearTimeout(noReadTimer);
            window.clearTimeout(fallbackTimer);
            if (fallbackActions) fallbackActions.hidden = true;
            if (scannerHint) scannerHint.hidden = true;
            if (cameraRunning) {
                noReadTimer = window.setTimeout(onNoReadTimeout, 3000);
                fallbackTimer = window.setTimeout(showFallback, 6000);
            }
            resetIdleTimer();
        }

        function onNoReadTimeout() {
            if (!cameraRunning || noReadSince === 0) return;
            if (scannerHint) {
                scannerHint.hidden = false;
                scannerHint.textContent = "Move closer, tilt the pack slightly to avoid glare, or turn on the light.";
            }
        }

        function showFallback() {
            if (!cameraRunning) return;
            if (!core.shouldShowFallback(cameraStartedAt, Date.now())) {
                fallbackTimer = window.setTimeout(showFallback, 100);
                return;
            }
            if (fallbackActions) fallbackActions.hidden = false;
            if (manualForm) manualForm.hidden = false;
            setStatus(root, "No barcode read yet. Type the digits or take a photo to try again.");
            recordMetric(root, {
                timeToFirstDecodeMs: 6000,
                pass: passIndex,
                decoder: decoderName,
                result: "error",
                failureReason: "no-read-after-6s",
            });
        }

        function reportLab(data, totalMs, passes) {
            if (!labResult) return;
            const detection = data.detections[0];
            const checked = core.validateDetection(detection.rawValue, detection.format);
            labResult.textContent = [
                `Barcode: ${detection.rawValue}`,
                `Format: ${detection.format || "unknown"}`,
                `Canonical GTIN: ${checked.canonical || "not a GTIN"}`,
                `Decoder: ${data.decoder}`,
                `Passes tried: ${passes.join(", ")}`,
                `Elapsed: ${totalMs} ms`,
            ].join("\n");
        }

        async function completeDetection(value, format, metadata = {}) {
            const validation = core.validateDetection(value, format);
            if (!validation.valid) {
                setStatus(root, "Barcode check digit is invalid. Hold the barcode steady or type it again.");
                if (Date.now() - lastInvalidBuzzAt > 1200) {
                    playFeedback(root, "error");
                    lastInvalidBuzzAt = Date.now();
                }
                recordMetric(root, {
                    ...metadata,
                    result: "error",
                    failureReason: validation.reason || "invalid-barcode",
                });
                return false;
            }

            if (metadata.fromCamera && core.requiresTwoFrames(format)) {
                if (!frameConfirmation.observe(value, format)) return false;
            }
            if (metadata.fromCamera && !sameCodeGuard.accept(validation.code, Date.now())) return false;
            if (!metadata.fromCamera) frameConfirmation.reset();
            markRead();

            if (root.dataset.mode === "scanner-lab") {
                const passHistory = metadata.passes || [metadata.pass ?? 0];
                reportLab({
                    detections: [{ rawValue: value, format }],
                    decoder: metadata.decoder || decoderName,
                }, metadata.elapsedMs || 0, passHistory);
                setStatus(root, `Decoded ${value}. Image stayed in this browser.`);
                recordMetric(root, { ...metadata, result: "found" });
                return true;
            }

            dispatch("smartbiz:barcode-scanned", root, validation.code, null);
            const result = await lookup(root, validation.code, {
                ...metadata,
                timeToFirstDecodeMs: metadata.timeToFirstDecodeMs
                    ?? Math.max(0, Date.now() - measurementStartedAt),
            });
            playFeedback(root, core.beepForResult(result));
            if (!continuousToggle.checked) stopCamera();
            return true;
        }

        function handleDecodedFrame(data) {
            workerBusy = false;
            if (!cameraRunning && root.dataset.mode !== "scanner-lab") return;
            if (data.type === "error") {
                setStatus(root, `Barcode decoder error: ${data.error}`);
                if (cameraRunning) playFeedback(root, "error");
                return;
            }
            decoderName = data.decoder || decoderName;
            if (data.detections.length) {
                const detection = data.detections[0];
                const validation = core.validateDetection(detection.rawValue, detection.format);
                if (validation.valid) {
                    completeDetection(detection.rawValue, detection.format, {
                        fromCamera: true,
                        pass: data.pass,
                        decoder: data.decoder,
                        elapsedMs: data.elapsedMs,
                        timeToFirstDecodeMs: Math.max(0, Date.now() - measurementStartedAt),
                    });
                } else {
                    frameConfirmation.reset();
                    setStatus(root, "Barcode check digit is invalid. Hold the barcode steady or type it again.");
                    if (Date.now() - lastInvalidBuzzAt > 1200) {
                        playFeedback(root, "error");
                        lastInvalidBuzzAt = Date.now();
                    }
                    recordMetric(root, {
                        timeToFirstDecodeMs: Math.max(0, Date.now() - measurementStartedAt),
                        pass: data.pass,
                        decoder: data.decoder,
                        result: "error",
                        failureReason: "invalid-check-digit",
                    });
                }
                return;
            }
            frameConfirmation.reset();
            sameCodeGuard.noDetection(Date.now());
            liveFailedAttempts += 1;
            if (liveFailedAttempts === 2 && !liveVisionInFlight && video && video.readyState >= 2) {
                liveVisionInFlight = true;
                createImageBitmap(video).then(async (bitmap) => {
                    try {
                        const blob = await compressPhotoForVision(bitmap);
                        await identifyPhotoBlob(blob);
                    } catch (error) {
                        console.warn("Live photo rescue could not run.", error);
                    } finally {
                        liveVisionInFlight = false;
                        liveFailedAttempts = 0;
                    }
                }).catch((error) => {
                    liveVisionInFlight = false;
                    console.warn("Live photo rescue frame could not be prepared.", error);
                });
            }
            if (
                data.brightness !== null
                && data.brightness < 55
                && torchHint
                && torchButton
                && !torchButton.hidden
                && !torchEnabled
            ) {
                torchHint.hidden = false;
                torchHint.textContent = "Low light detected. Turn on the camera light if your device supports it.";
            }
            if (Date.now() - noReadSince >= 300) passIndex = (passIndex % 6) + 1;
            else passIndex = 0;
        }

        function scheduleFrames() {
            if (!cameraRunning) return;
            animationFrame = window.requestAnimationFrame(scheduleFrames);
            const now = performance.now();
            if (workerBusy || now - lastFrameSentAt < 66 || !video || video.readyState < 2) return;
            workerBusy = true;
            lastFrameSentAt = now;
            const pass = passIndex;
            createImageBitmap(video).then((bitmap) => {
                if (!cameraRunning || !worker) {
                    bitmap.close();
                    workerBusy = false;
                    return;
                }
                worker.postMessage({ type: "frame", bitmap, pass }, [bitmap]);
            }).catch((error) => {
                workerBusy = false;
                console.warn("Camera frame could not be prepared for decoding.", error);
            });
        }

        function hideZoom() {
            if (zoomControl) zoomControl.hidden = true;
        }

        async function startCamera() {
            prepareAudio();
            frameConfirmation.reset();
            if (!window.isSecureContext) {
                setStatus(root, core.cameraPermissionMessage(null, false));
                showManualEntry();
                return;
            }
            if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
                setStatus(root, core.cameraPermissionMessage(null, window.isSecureContext));
                showManualEntry();
                return;
            }

            startButton.hidden = true;
            stopButton.hidden = false;
            setStatus(root, "Starting rear camera and barcode decoder…");
            try {
                stream = await navigator.mediaDevices.getUserMedia({
                    audio: false,
                    video: {
                        facingMode: { ideal: "environment" },
                        width: { ideal: 1280 },
                        height: { ideal: 720 },
                        frameRate: { ideal: 30, max: 30 },
                    },
                });
                track = stream.getVideoTracks()[0];
                const capabilities = track.getCapabilities ? track.getCapabilities() : {};
                const settings = track.getSettings ? track.getSettings() : {};
                if (capabilities.focusMode && capabilities.focusMode.includes("continuous")) {
                    try {
                        await track.applyConstraints({ advanced: [{ focusMode: "continuous" }] });
                    } catch (error) {
                        console.warn("Continuous autofocus could not be enabled.", error);
                    }
                }
                torchButton.hidden = !capabilities.torch;
                if (capabilities.zoom && zoomControl) {
                    zoomControl.min = String(capabilities.zoom.min || 1);
                    zoomControl.max = String(capabilities.zoom.max || 1);
                    zoomControl.step = String(capabilities.zoom.step || 0.1);
                    zoomControl.value = String(settings.zoom || capabilities.zoom.min || 1);
                    zoomControl.parentElement.hidden = false;
                } else {
                    hideZoom();
                }
                video = document.createElement("video");
                video.autoplay = true;
                video.muted = true;
                video.playsInline = true;
                video.setAttribute("aria-label", "Rear camera barcode view. Tap to focus when supported.");
                videoHost.replaceChildren(video);
                cameraView.hidden = false;
                video.srcObject = stream;
                await video.play();

                cameraRunning = true;
                cameraStartedAt = Date.now();
                noReadSince = cameraStartedAt;
                measurementStartedAt = cameraStartedAt;
                passIndex = 0;
                noReadTimer = window.setTimeout(onNoReadTimeout, 3000);
                fallbackTimer = window.setTimeout(showFallback, 6000);
                resetIdleTimer();
                const decoder = makeWorker(root, handleDecodedFrame);
                worker = decoder.worker;
                await decoder.ready;
                setStatus(root, "Point the rear camera at a barcode.");
                resetIdleTimer();
                scheduleFrames();
            } catch (error) {
                console.error("Camera scanner could not start.", error);
                stopCamera();
                setStatus(root, core.cameraPermissionMessage(error, window.isSecureContext));
                showManualEntry();
            }
        }

        function stopCamera() {
            cameraRunning = false;
            workerBusy = false;
            frameConfirmation.reset();
            if (animationFrame) window.cancelAnimationFrame(animationFrame);
            if (worker) {
                worker.terminate();
                worker = null;
            }
            if (stream) {
                stream.getTracks().forEach((mediaTrack) => mediaTrack.stop());
                stream = null;
            }
            track = null;
            video = null;
            window.clearTimeout(noReadTimer);
            window.clearTimeout(fallbackTimer);
            window.clearTimeout(idleTimer);
            noReadTimer = null;
            fallbackTimer = null;
            idleTimer = null;
            cameraView.hidden = true;
            cameraView.replaceChildren();
            stopButton.hidden = true;
            startButton.hidden = false;
            torchButton.hidden = true;
            if (fallbackActions) fallbackActions.hidden = true;
            if (scannerHint) scannerHint.hidden = true;
            if (torchHint) torchHint.hidden = true;
            if (zoomControl) zoomControl.parentElement.hidden = true;
            if (root.dataset.mode !== "scanner-lab") manualForm.hidden = false;
        }

        async function toggleTorch() {
            if (!track) return;
            const next = !torchEnabled;
            try {
                await track.applyConstraints({ advanced: [{ torch: next }] });
                torchEnabled = next;
                torchButton.textContent = torchEnabled ? "Turn camera light off" : "Turn camera light on";
                torchButton.setAttribute("aria-pressed", String(torchEnabled));
                if (torchHint) torchHint.hidden = true;
                resetIdleTimer();
            } catch (error) {
                console.warn("Camera light is unavailable.", error);
                setStatus(root, "Camera light control is not available on this device.");
            }
        }

        async function setZoom() {
            if (!track || !zoomControl) return;
            try {
                await track.applyConstraints({ advanced: [{ zoom: Number(zoomControl.value) }] });
                resetIdleTimer();
            } catch (error) {
                console.warn("Camera zoom is unavailable.", error);
                setStatus(root, "Zoom control is not available on this camera.");
            }
        }

        async function tapToFocus(event) {
            if (!track || !video || !track.getCapabilities) return;
            const capabilities = track.getCapabilities();
            if (!capabilities.focusMode || !capabilities.focusMode.includes("manual")) return;
            const bounds = video.getBoundingClientRect();
            const x = Math.max(0, Math.min(1, (event.clientX - bounds.left) / bounds.width));
            const y = Math.max(0, Math.min(1, (event.clientY - bounds.top) / bounds.height));
            try {
                await track.applyConstraints({
                    advanced: [{ focusMode: "manual", pointsOfInterest: [{ x, y }] }],
                });
                resetIdleTimer();
                setStatus(root, "Camera focused. Keep the barcode steady.");
            } catch (error) {
                console.warn("Tap-to-focus is unavailable.", error);
            }
        }

        async function compressPhotoForVision(fileOrBitmap) {
            const bitmap = fileOrBitmap instanceof ImageBitmap
                ? fileOrBitmap
                : await createImageBitmap(fileOrBitmap);
            try {
                const scale = Math.min(1, 1280 / Math.max(bitmap.width, bitmap.height));
                const canvas = document.createElement("canvas");
                canvas.width = Math.max(1, Math.round(bitmap.width * scale));
                canvas.height = Math.max(1, Math.round(bitmap.height * scale));
                const context = canvas.getContext("2d", { alpha: false });
                if (!context) throw new Error("The photo could not be prepared.");
                context.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
                return await new Promise((resolve, reject) => {
                    canvas.toBlob((blob) => {
                        if (blob) resolve(blob);
                        else reject(new Error("The photo could not be compressed."));
                    }, "image/jpeg", 0.82);
                });
            } finally {
                if (typeof bitmap.close === "function" && !(fileOrBitmap instanceof ImageBitmap)) {
                    bitmap.close();
                } else if (typeof bitmap.close === "function") {
                    bitmap.close();
                }
            }
        }

        async function identifyPhotoBlob(blob) {
            prepareAudio();
            setStatus(root, "Checking the product photo locally. The image is resized before upload.");
            const form = new FormData();
            form.append("photo", blob, "product.jpg");
            try {
                const response = await fetch(root.dataset.identifyPhotoUrl, {
                    method: "POST",
                    credentials: "same-origin",
                    headers: {
                        "X-CSRFToken": csrfToken(),
                        Accept: "application/json",
                    },
                    body: form,
                });
                const result = await response.json();
                if (!response.ok) {
                    setStatus(root, result.error || "Photo identification is unavailable.");
                    playFeedback(root, "error");
                    return;
                }
                if (result.status === "found_in_shop") {
                    const product = result.product;
                    writeCache(root, product.gtin || "", product);
                    setStatus(root, `Found ${product.name}.`);
                    dispatch("smartbiz:barcode-found", root, product.gtin, product);
                    playFeedback(root, "found");
                    return;
                }
                showIdentificationSuggestions(root, result);
                setStatus(
                    root,
                    result.status === "unknown"
                        ? (result.message || "No verified barcode. Possible matches are shown.")
                        : "Possible product match.",
                );
                playFeedback(root, "unknown");
            } catch (error) {
                console.error("Product photo identification failed.", error);
                setStatus(root, "The product photo could not be identified. Try manual entry.");
                playFeedback(root, "error");
            }
        }

        async function decodePhoto(file) {
            if (!file) return;
            if (cameraRunning) stopCamera();
            prepareAudio();
            setStatus(root, "Decoding the photo locally. The image is not uploaded.");
            const startedAt = performance.now();
            const passes = [];
            let lastCandidate = "";
            let candidateCount = 0;
            let decoder = "unknown";
            let lastData = null;
            const decoderWorker = makeWorker(root, () => {});
            try {
                const ready = await decoderWorker.ready;
                decoder = ready.decoder;
                for (let pass = 0; pass <= 6; pass += 1) {
                    const bitmap = await createImageBitmap(file);
                    const data = await sendFrame(decoderWorker.worker, bitmap, pass);
                    passes.push(pass);
                    if (data.type === "error") throw new Error(data.error);
                    lastData = data;
                    if (!data.detections.length) continue;
                    const detection = data.detections[0];
                    const validation = core.validateDetection(detection.rawValue, detection.format);
                    if (!validation.valid) continue;
                    if (core.requiresTwoFrames(detection.format)) {
                        const key = `${detection.format}:${detection.rawValue}`;
                        candidateCount = key === lastCandidate ? candidateCount + 1 : 1;
                        lastCandidate = key;
                        if (candidateCount < 2) continue;
                    }
                    await completeDetection(detection.rawValue, detection.format, {
                        decoder,
                        pass,
                        elapsedMs: Math.round(performance.now() - startedAt),
                        timeToFirstDecodeMs: Math.round(performance.now() - startedAt),
                        passes,
                    });
                    return;
                }
                const elapsedMs = Math.round(performance.now() - startedAt);
                if (root.dataset.mode === "scanner-lab" && lastData) {
                    if (lastData.detections.length) reportLab(lastData, elapsedMs, passes);
                    else if (labResult) labResult.textContent = `No barcode found. Passes tried: ${passes.join(", ")}. Elapsed: ${elapsedMs} ms.`;
                }
                try {
                    const rescueBlob = await compressPhotoForVision(file);
                    await identifyPhotoBlob(rescueBlob);
                } catch (error) {
                    console.warn("Photo rescue preprocessing failed.", error);
                    setStatus(root, "No readable barcode found in the photo. Try better light or type the digits.");
                    playFeedback(root, "error");
                }
                recordMetric(root, {
                    timeToFirstDecodeMs: elapsedMs,
                    pass: passes[passes.length - 1],
                    decoder,
                    result: "error",
                    failureReason: "photo-no-read",
                });
            } catch (error) {
                setStatus(root, `Photo could not be decoded: ${error.message}`);
                playFeedback(root, "error");
                recordMetric(root, {
                    timeToFirstDecodeMs: Math.round(performance.now() - startedAt),
                    decoder,
                    result: "error",
                    failureReason: "photo-decode-error",
                });
            } finally {
                decoderWorker.worker.terminate();
                photoInput.value = "";
            }
        }

        startButton.addEventListener("click", startCamera);
        stopButton.addEventListener("click", stopCamera);
        torchButton.addEventListener("click", toggleTorch);
        if (zoomControl) zoomControl.addEventListener("input", setZoom);
        videoHost.addEventListener("click", tapToFocus);
        root.addEventListener("pointerdown", () => {
            prepareAudio();
            resetIdleTimer();
        }, { passive: true });
        document.addEventListener("visibilitychange", () => {
            if (document.hidden && cameraRunning) {
                setStatus(root, "Camera paused while this tab is hidden.");
                stopCamera();
            }
        });
        root.addEventListener("smartbiz:scanner-stop", stopCamera);
        if (typeDigitsButton) typeDigitsButton.addEventListener("click", showManualEntry);
        if (photoButton) photoButton.addEventListener("click", () => photoInput.click());
        if (photoInput) photoInput.addEventListener("change", () => decodePhoto(photoInput.files[0]));

        function submitManualCode() {
            const state = core.manualBarcodeState(manualInput.value);
            if (!state.valid) {
                manualState.textContent = "Enter a valid barcode. EAN/UPC values must have a valid check digit.";
                playFeedback(root, "error");
                return;
            }
            const value = state.canonical || manualInput.value.trim();
            manualState.textContent = "";
            manualInput.value = "";
            completeDetection(value, state.canonical ? "gtin_14" : "manual", {
                decoder: "manual",
                timeToFirstDecodeMs: 0,
            });
        }

        manualInput.addEventListener("input", () => {
            const state = core.manualBarcodeState(manualInput.value);
            manualState.textContent = state.valid || !manualInput.value
                ? ""
                : "Check the digits. EAN/UPC values require a valid check digit.";
            manualSubmit.disabled = Boolean(manualInput.value) && (!state.valid || !state.complete);
        });
        manualSubmit.addEventListener("click", submitManualCode);
        manualInput.addEventListener("keydown", (event) => {
            if (event.key === "Enter") {
                event.preventDefault();
                submitManualCode();
            }
        });
        const wedgeInput = root.querySelector("[data-barcode-wedge]");
        if (wedgeInput) {
            wedgeInput.addEventListener("keydown", (event) => {
                if (event.key === "Enter") {
                    event.preventDefault();
                    completeDetection(wedgeInput.value, "manual", {
                        decoder: "keyboard-wedge",
                        timeToFirstDecodeMs: 0,
                    });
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
        root.querySelectorAll("[data-scanner-preference]").forEach((control) => {
            control.addEventListener("change", () => savePreferences(root));
            control.addEventListener("input", () => savePreferences(root));
        });
        if (fallbackActions) fallbackActions.hidden = true;
        if (manualForm) manualForm.hidden = true;
        if (torchHint) torchHint.hidden = true;
        if (scannerHint) scannerHint.hidden = true;
    }

    function loadCore(root) {
        if (window.SmartBizBarcodeCore) return Promise.resolve();
        if (!coreLoadPromise) {
            coreLoadPromise = new Promise((resolve, reject) => {
                const script = document.createElement("script");
                script.src = root.dataset.coreUrl;
                script.onload = resolve;
                script.onerror = () => reject(new Error("Barcode validation could not be loaded."));
                document.head.appendChild(script);
            });
        }
        return coreLoadPromise;
    }

    document.addEventListener("DOMContentLoaded", () => {
        document.querySelectorAll("[data-barcode-scanner]").forEach((root) => {
            loadCore(root).then(() => mount(root)).catch((error) => {
                setStatus(root, error.message);
            });
        });
    });

    window.SmartBizBarcodeScanner = { lookup };
})();
