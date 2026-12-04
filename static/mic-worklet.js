// Runs on the audio thread: resample mic audio to 16 kHz mono int16 and post 40 ms chunks with their loudness.
class Mic extends AudioWorkletProcessor {
  constructor() {
    super();
    this.ratio = sampleRate / 16000; // input samples per output sample (3 at 48 kHz)
    this.pos = 0; this.acc = 0; this.cnt = 0;
    this.out = new Int16Array(640); this.n = 0; this.sumSq = 0;
  }
  process(inputs) {
    const ch = inputs[0][0];
    if (!ch) return true;
    for (let i = 0; i < ch.length; i++) {
      // Average each group of input samples: a crude low-pass, so the downsample doesn't alias.
      this.acc += ch[i]; this.cnt++; this.pos++;
      if (this.pos < this.ratio) continue;
      this.pos -= this.ratio;
      const s = Math.max(-1, Math.min(1, this.acc / this.cnt));
      this.acc = 0; this.cnt = 0;
      this.out[this.n++] = s * 0x7fff;
      this.sumSq += s * s;
      if (this.n === this.out.length) {
        this.port.postMessage({ pcm: this.out.buffer, rms: Math.sqrt(this.sumSq / this.n) }, [this.out.buffer]);
        this.out = new Int16Array(640); this.n = 0; this.sumSq = 0;
      }
    }
    return true;
  }
}
registerProcessor("mic", Mic);
