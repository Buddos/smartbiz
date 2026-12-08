const assert = require("node:assert/strict");
const test = require("node:test");

require("../static/js/barcode-scanner-core.js");
const core = globalThis.SmartBizBarcodeCore;

test("validates and canonicalizes EAN-13, EAN-8, and UPC-A check digits", () => {
    assert.equal(core.hasValidCheckDigit("6161104401675"), true);
    assert.equal(core.hasValidCheckDigit("6161104401674"), false);
    assert.equal(core.hasValidCheckDigit("96385074"), true);
    assert.equal(core.hasValidCheckDigit("036000291452"), true);
    assert.equal(core.canonicalGtin("6161104401675"), "06161104401675");
    assert.equal(core.canonicalGtin("036000291452"), "00036000291452");
});

test("requires two matching frames for Code 128 reads", () => {
    const confirmation = new core.FrameConfirmation();
    assert.equal(core.requiresTwoFrames("code_128"), true);
    assert.equal(confirmation.observe("ABC123", "code_128"), false);
    assert.equal(confirmation.observe("ABC123", "code_128"), true);
    assert.equal(core.requiresTwoFrames("ean_13"), false);
});

test("same barcode is debounced and re-armed after 400ms out of frame", () => {
    const guard = new core.SameCodeGuard();
    assert.equal(guard.accept("ABC123", 1000), true);
    assert.equal(guard.accept("ABC123", 1500), false);
    guard.noDetection(1600);
    guard.noDetection(2000);
    assert.equal(guard.accept("ABC123", 2001), true);
});

test("selects confirmation sound and tone sequences from the lookup result", () => {
    const scheduled = [];
    const context = {
        state: "running",
        currentTime: 1,
        destination: {},
        createOscillator() {
            const oscillator = {
                frequency: { value: 0 },
                connect() {},
                start(at) { this.startedAt = at; },
                stop(at) { this.stoppedAt = at; },
                disconnect() {},
            };
            scheduled.push(oscillator);
            return oscillator;
        },
        createGain() {
            return {
                gain: {
                    setValueAtTime() {},
                    exponentialRampToValueAtTime() {},
                },
                connect() {},
                disconnect() {},
            };
        },
    };

    core.playAudioFeedback(context, core.beepForResult("found"), 0.7);
    assert.deepEqual(scheduled.map((tone) => tone.frequency.value), [1800]);
    scheduled.length = 0;
    core.playAudioFeedback(context, core.beepForResult("unknown"), 0.7);
    assert.deepEqual(scheduled.map((tone) => tone.frequency.value), [430, 350]);
    scheduled.length = 0;
    core.playAudioFeedback(context, core.beepForResult("error"), 0.7);
    assert.deepEqual(scheduled.map((tone) => tone.frequency.value), [145]);
    assert.equal(scheduled[0].type, "sawtooth");
});

test("shows manual fallback after six seconds and explains denied camera permission", () => {
    assert.equal(core.shouldShowFallback(1000, 6999), false);
    assert.equal(core.shouldShowFallback(1000, 7000), true);
    assert.match(
        core.cameraPermissionMessage({ name: "NotAllowedError" }, true),
        /Camera access was denied/,
    );
    assert.match(core.cameraPermissionMessage(null, false), /requires HTTPS/);
});

test("manual digit entry validates complete GTIN check digits", () => {
    assert.equal(core.manualBarcodeState("6161104401675").valid, true);
    assert.equal(core.manualBarcodeState("6161104401674").valid, false);
    assert.equal(core.validateDetection("036000291452", "manual").code, "00036000291452");
});
