(function () {
    const GTIN_FORMAT_LENGTHS = {
        ean_8: 8,
        upc_a: 12,
        ean_13: 13,
        gtin_14: 14,
    };

    function digitsOnly(value) {
        return /^\d+$/.test(String(value || ""));
    }

    function hasValidCheckDigit(value) {
        const digits = String(value || "");
        if (!digitsOnly(digits) || ![8, 12, 13, 14].includes(digits.length)) return false;
        const body = digits.slice(0, -1);
        const expected = Number(digits[digits.length - 1]);
        const sum = [...body]
            .reverse()
            .reduce((total, digit, index) => total + Number(digit) * (index % 2 === 0 ? 3 : 1), 0);
        return (10 - (sum % 10)) % 10 === expected;
    }

    function expandUpcE(value) {
        const digits = String(value || "");
        if (digits.length !== 8 || !digitsOnly(digits) || !["0", "1"].includes(digits[0])) return null;
        const [numberSystem, ...rest] = digits;
        const checkDigit = rest.pop();
        const [a, b, c, d, e, f] = rest;
        let body;
        if (["0", "1", "2"].includes(f)) body = `${numberSystem}${a}${b}${f}0000${c}${d}${e}`;
        else if (f === "3") body = `${numberSystem}${a}${b}${c}00000${d}${e}`;
        else if (f === "4") body = `${numberSystem}${a}${b}${c}${d}00000${e}`;
        else body = `${numberSystem}${a}${b}${c}${d}${e}0000${f}`;
        const expanded = `${body}${checkDigit}`;
        return hasValidCheckDigit(expanded) ? expanded : null;
    }

    function canonicalGtin(value, format = "") {
        const digits = String(value || "").trim();
        const normalizedFormat = String(format || "").toLowerCase();
        if (normalizedFormat === "upc_e") {
            const expanded = expandUpcE(digits);
            return expanded ? expanded.padStart(14, "0") : null;
        }
        const expectedLength = GTIN_FORMAT_LENGTHS[normalizedFormat];
        if (expectedLength && digits.length !== expectedLength) return null;
        if (!hasValidCheckDigit(digits)) return null;
        return digits.padStart(14, "0");
    }

    function validateDetection(value, format = "") {
        const code = String(value || "").trim();
        if (!code) return { valid: false, code: "", canonical: null, reason: "empty" };
        const normalizedFormat = String(format || "").toLowerCase();
        const retailFormat = normalizedFormat in GTIN_FORMAT_LENGTHS || normalizedFormat === "upc_e";
        const manualGtin = ["", "manual"].includes(normalizedFormat)
            && digitsOnly(code)
            && [8, 12, 13, 14].includes(code.length);
        const canonical = canonicalGtin(code, retailFormat ? normalizedFormat : "");
        if ((retailFormat || manualGtin) && !canonical) {
            return { valid: false, code, canonical: null, reason: "invalid-check-digit" };
        }
        return {
            valid: true,
            code: canonical || code,
            canonical,
            reason: null,
        };
    }

    function requiresTwoFrames(format) {
        return !Object.prototype.hasOwnProperty.call(
            GTIN_FORMAT_LENGTHS,
            String(format || "").toLowerCase(),
        ) && String(format || "").toLowerCase() !== "upc_e";
    }

    class FrameConfirmation {
        constructor() {
            this.candidate = "";
            this.count = 0;
        }

        observe(code, format) {
            const key = `${String(format || "").toLowerCase()}:${String(code || "")}`;
            if (!code) {
                this.reset();
                return false;
            }
            if (key === this.candidate) this.count += 1;
            else {
                this.candidate = key;
                this.count = 1;
            }
            if (this.count < 2) return false;
            this.reset();
            return true;
        }

        reset() {
            this.candidate = "";
            this.count = 0;
        }
    }

    class SameCodeGuard {
        constructor(ignoreMs = 1200, absentMs = 400) {
            this.ignoreMs = ignoreMs;
            this.absentMs = absentMs;
            this.lastCode = "";
            this.lastAcceptedAt = 0;
            this.absentSince = 0;
        }

        noDetection(now) {
            if (!this.lastCode) return;
            if (!this.absentSince) this.absentSince = now;
            if (now - this.absentSince >= this.absentMs) this.lastCode = "";
        }

        accept(code, now) {
            const value = String(code || "");
            if (!value) return false;
            const rearmedByAbsence = this.absentSince && now - this.absentSince >= this.absentMs;
            const sameCodeTooSoon = value === this.lastCode
                && now - this.lastAcceptedAt < this.ignoreMs
                && !rearmedByAbsence;
            if (sameCodeTooSoon) return false;
            this.lastCode = value;
            this.lastAcceptedAt = now;
            this.absentSince = 0;
            return true;
        }
    }

    function manualBarcodeState(value) {
        const code = String(value || "").trim();
        if (!code) return { valid: false, complete: false, canonical: null };
        if (!digitsOnly(code)) return { valid: false, complete: false, canonical: null };
        if ([8, 12, 13, 14].includes(code.length)) {
            const canonical = canonicalGtin(code);
            return { valid: Boolean(canonical), complete: true, canonical };
        }
        return { valid: code.length <= 14, complete: true, canonical: null };
    }

    function beepForResult(result) {
        if (result === "found") return "success";
        if (result === "unknown") return "unknown";
        return "error";
    }

    function shouldShowFallback(startedAt, now, delayMs = 6000) {
        return now - startedAt >= delayMs;
    }

    function cameraPermissionMessage(error, isSecureContext) {
        if (!isSecureContext) {
            return "Camera scanning requires HTTPS. Open SmartBiz over HTTPS or enter the barcode manually.";
        }
        if (error && error.name === "NotAllowedError") {
            return "Camera access was denied. Allow camera access in your browser settings, or enter the barcode manually.";
        }
        if (error && error.name === "NotFoundError") {
            return "No camera was found. Enter the barcode manually.";
        }
        return error && error.message
            ? `Camera could not start: ${error.message}`
            : "Camera could not start. Check browser permissions or enter the barcode manually.";
    }

    function playAudioFeedback(audioContext, result, volume) {
        if (!audioContext || audioContext.state !== "running" || volume <= 0) return [];
        const tones = result === "found"
            ? [{ frequency: 1800, offset: 0, duration: 0.09, type: "sine" }]
            : result === "unknown"
                ? [
                    { frequency: 430, offset: 0, duration: 0.11, type: "sine" },
                    { frequency: 350, offset: 0.15, duration: 0.11, type: "sine" },
                ]
                : [{ frequency: 145, offset: 0, duration: 0.2, type: "sawtooth" }];
        tones.forEach((tone) => {
            const oscillator = audioContext.createOscillator();
            const gain = audioContext.createGain();
            const startAt = audioContext.currentTime + tone.offset;
            oscillator.type = tone.type;
            oscillator.frequency.value = tone.frequency;
            gain.gain.setValueAtTime(Math.min(0.18, volume * 0.18), startAt);
            gain.gain.exponentialRampToValueAtTime(0.001, startAt + tone.duration);
            oscillator.connect(gain);
            gain.connect(audioContext.destination);
            oscillator.start(startAt);
            oscillator.stop(startAt + tone.duration);
            oscillator.onended = () => {
                oscillator.disconnect();
                gain.disconnect();
            };
        });
        return tones;
    }

    const host = typeof self !== "undefined"
        ? self
        : typeof window !== "undefined" ? window : globalThis;
    host.SmartBizBarcodeCore = {
        FrameConfirmation,
        SameCodeGuard,
        beepForResult,
        cameraPermissionMessage,
        canonicalGtin,
        hasValidCheckDigit,
        manualBarcodeState,
        playAudioFeedback,
        requiresTwoFrames,
        shouldShowFallback,
        validateDetection,
    };
})();
