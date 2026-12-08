let detector = null;
let decoderName = "native";
let supportedFormats = [];

const WANTED_FORMATS = [
    "ean_13",
    "ean_8",
    "upc_a",
    "upc_e",
    "code_128",
    "code_39",
    "itf",
    "qr_code",
    "data_matrix",
];

async function initialize({ polyfillUrl, wasmUrl }) {
    if (!("BarcodeDetector" in self)) {
        importScripts(polyfillUrl);
        const api = self.BarcodeDetectionAPI;
        if (!api || typeof api.prepareZXingModule !== "function") {
            throw new Error("The self-hosted barcode decoder could not be loaded.");
        }
        await api.prepareZXingModule({
            overrides: {
                locateFile: (path, prefix) => path.endsWith(".wasm") ? wasmUrl : `${prefix}${path}`,
            },
            fireImmediately: true,
        });
        decoderName = "wasm";
    }

    const available = await self.BarcodeDetector.getSupportedFormats();
    supportedFormats = WANTED_FORMATS.filter((format) => available.includes(format));
    if (!supportedFormats.length) throw new Error("No supported barcode formats are available.");
    detector = new self.BarcodeDetector({ formats: supportedFormats });
    self.postMessage({ type: "ready", decoder: decoderName, formats: supportedFormats });
}

function makeCanvas(width, height) {
    return new OffscreenCanvas(width, height);
}

function stretchGrayscale(context, width, height) {
    const image = context.getImageData(0, 0, width, height);
    let min = 255;
    let max = 0;
    for (let index = 0; index < image.data.length; index += 4) {
        const gray = Math.round(
            image.data[index] * 0.299
            + image.data[index + 1] * 0.587
            + image.data[index + 2] * 0.114,
        );
        image.data[index] = gray;
        image.data[index + 1] = gray;
        image.data[index + 2] = gray;
        min = Math.min(min, gray);
        max = Math.max(max, gray);
    }
    const range = Math.max(1, max - min);
    for (let index = 0; index < image.data.length; index += 4) {
        const value = Math.max(0, Math.min(255, ((image.data[index] - min) * 255) / range));
        image.data[index] = value;
        image.data[index + 1] = value;
        image.data[index + 2] = value;
    }
    context.putImageData(image, 0, 0);
}

function sharpen(context, width, height) {
    const image = context.getImageData(0, 0, width, height);
    const source = new Uint8ClampedArray(image.data);
    for (let y = 1; y < height - 1; y += 1) {
        for (let x = 1; x < width - 1; x += 1) {
            const pixel = (y * width + x) * 4;
            for (let channel = 0; channel < 3; channel += 1) {
                const neighbors = (
                    source[pixel - width * 4 + channel]
                    + source[pixel + width * 4 + channel]
                    + source[pixel - 4 + channel]
                    + source[pixel + 4 + channel]
                ) / 4;
                image.data[pixel + channel] = Math.max(
                    0,
                    Math.min(255, source[pixel + channel] * 1.65 - neighbors * 0.65),
                );
            }
        }
    }
    context.putImageData(image, 0, 0);
}

function invert(context, width, height) {
    const image = context.getImageData(0, 0, width, height);
    for (let index = 0; index < image.data.length; index += 4) {
        image.data[index] = 255 - image.data[index];
        image.data[index + 1] = 255 - image.data[index + 1];
        image.data[index + 2] = 255 - image.data[index + 2];
    }
    context.putImageData(image, 0, 0);
}

function makePassImage(bitmap, pass) {
    if (pass === 0) return bitmap;
    if (typeof OffscreenCanvas === "undefined") return bitmap;
    const rotate = pass === 4;
    const width = rotate ? bitmap.height : bitmap.width;
    const height = rotate ? bitmap.width : bitmap.height;
    const canvas = makeCanvas(width, height);
    const context = canvas.getContext("2d", { willReadFrequently: pass === 2 || pass === 3 || pass === 5 });
    if (!context) throw new Error("Could not prepare the barcode image.");

    if (pass === 1) {
        const bandHeight = bitmap.height * 0.56;
        context.drawImage(
            bitmap,
            0,
            (bitmap.height - bandHeight) / 2,
            bitmap.width,
            bandHeight,
            0,
            0,
            width,
            height,
        );
    } else if (pass === 4) {
        context.translate(width, 0);
        context.rotate(Math.PI / 2);
        context.drawImage(bitmap, 0, 0);
    } else if (pass === 6) {
        const cropWidth = bitmap.width / 1.5;
        const cropHeight = bitmap.height / 1.5;
        context.drawImage(
            bitmap,
            (bitmap.width - cropWidth) / 2,
            (bitmap.height - cropHeight) / 2,
            cropWidth,
            cropHeight,
            0,
            0,
            width,
            height,
        );
    } else {
        context.drawImage(bitmap, 0, 0, width, height);
        if (pass === 2) stretchGrayscale(context, width, height);
        if (pass === 3) sharpen(context, width, height);
        if (pass === 5) invert(context, width, height);
    }
    return canvas;
}

function averageBrightness(bitmap) {
    if (typeof OffscreenCanvas === "undefined") return null;
    const sample = makeCanvas(48, 27);
    const context = sample.getContext("2d", { willReadFrequently: true });
    if (!context) return null;
    context.drawImage(bitmap, 0, 0, sample.width, sample.height);
    const pixels = context.getImageData(0, 0, sample.width, sample.height).data;
    let total = 0;
    for (let index = 0; index < pixels.length; index += 4) {
        total += pixels[index] * 0.299 + pixels[index + 1] * 0.587 + pixels[index + 2] * 0.114;
    }
    return Math.round(total / (pixels.length / 4));
}

async function decodeFrame(bitmap, pass) {
    const startedAt = performance.now();
    let input = bitmap;
    try {
        const image = makePassImage(bitmap, pass);
        if (image !== bitmap) input = await createImageBitmap(image);
        const detections = await detector.detect(input);
        return {
            type: "result",
            detections: detections.map(({ rawValue, format }) => ({ rawValue, format })),
            pass,
            decoder: decoderName,
            elapsedMs: Math.round(performance.now() - startedAt),
            brightness: averageBrightness(bitmap),
        };
    } finally {
        if (input !== bitmap && typeof input.close === "function") input.close();
        if (typeof bitmap.close === "function") bitmap.close();
    }
}

self.addEventListener("message", async (event) => {
    const message = event.data || {};
    if (message.type === "init") {
        try {
            await initialize(message);
        } catch (error) {
            self.postMessage({
                type: "error",
                error: error instanceof Error ? error.message : "The barcode decoder could not start.",
            });
        }
        return;
    }
    if (message.type !== "frame" || !detector) return;
    try {
        self.postMessage(await decodeFrame(message.bitmap, message.pass || 0));
    } catch (error) {
        if (message.bitmap && typeof message.bitmap.close === "function") message.bitmap.close();
        self.postMessage({
            type: "error",
            pass: message.pass || 0,
            error: error instanceof Error ? error.message : "This image could not be decoded.",
        });
    }
});
