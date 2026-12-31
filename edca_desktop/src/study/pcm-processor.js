// A 16 kHz AudioContext resamples the default microphone. Send one mono
// block every 40 ms. The output stays silent, including during monitoring.
class StudyMicrophone extends AudioWorkletProcessor {
  constructor() {
    super();
    this.block = new Float32Array(640);
    this.n = 0;
    this.port.onmessage = () => {
      if (this.n) this.port.postMessage(this.block.slice(0, this.n));
      this.port.postMessage(null);
      this.finished = true;
    };
  }
  process(inputs) {
    if (this.finished) return false;
    const data = inputs[0]?.[0];
    if (data) for (const sample of data) {
      this.block[this.n++] = sample;
      if (this.n === this.block.length) {
        this.port.postMessage(this.block, [this.block.buffer]);
        this.block = new Float32Array(640);
        this.n = 0;
      }
    }
    return true;
  }
}
registerProcessor("study-microphone", StudyMicrophone);
