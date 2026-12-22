/* AudioWorkletProcessor: resamples browser mic Float32 to 24 kHz mono s16le PCM16 in memory.
 * Zero audio persistence — frames are posted immediately to the main thread and discarded.
 */

const TARGET_SAMPLE_RATE = 24000;
const CHUNK_SAMPLES = 480; // 20 ms at 24 kHz

class Pcm24kCaptureProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this._ratio = sampleRate / TARGET_SAMPLE_RATE;
    this._phase = 0;
    this._out = new Int16Array(CHUNK_SAMPLES);
    this._outIndex = 0;
  }

  process(inputs) {
    const input = inputs[0];
    if (!input || !input[0] || input[0].length === 0) {
      return true;
    }

    const channel = input[0];
    const len = channel.length;

    while (this._phase < len) {
      const idx = Math.floor(this._phase);
      const frac = this._phase - idx;
      const s0 = channel[idx];
      const s1 = idx + 1 < len ? channel[idx + 1] : s0;
      const sample = s0 + (s1 - s0) * frac;
      const clamped = Math.max(-1, Math.min(1, sample));
      this._out[this._outIndex++] = clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff;

      if (this._outIndex >= CHUNK_SAMPLES) {
        const buffer = this._out.buffer.slice(0);
        this.port.postMessage(buffer, [buffer]);
        this._outIndex = 0;
      }
      this._phase += this._ratio;
    }

    this._phase -= len;
    return true;
  }
}

registerProcessor("pcm24k-capture-processor", Pcm24kCaptureProcessor);
