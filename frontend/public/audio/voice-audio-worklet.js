/* Audio processing runs on the render thread, independent of React and layout. */
class VoicePlaybackProcessor extends AudioWorkletProcessor {
  constructor(options) {
    super();
    this.sourceRate = options.processorOptions?.sourceSampleRate || 24000;
    this.bufferMs = options.processorOptions?.bufferMs || 240;
    this.targetMs = this.bufferMs;
    this.chunks = [];
    this.offset = 0;
    this.queued = 0;
    this.phase = 0;
    this.playing = false;
    this.buffering = false;
    this.waitFrames = 0;
    this.ended = false;
    this.drained = false;
    this.underruns = 0;
    this.framesSinceStats = 0;
    this.port.onmessage = ({ data }) => {
      if (data.type === "audio") {
        const samples = new Float32Array(data.buffer);
        if (samples.length) {
          this.chunks.push(samples);
          this.queued += samples.length;
          this.drained = false;
        }
      } else if (data.type === "begin") {
        this.ended = false;
        this.drained = false;
      } else if (data.type === "end") {
        this.ended = true;
        this.drained = false;
      } else if (data.type === "clear") {
        this.chunks = [];
        this.offset = this.queued = this.phase = 0;
        this.playing = this.ended = this.drained = false;
        this.buffering = false;
        this.waitFrames = 0;
        this.targetMs = this.bufferMs;
      }
    };
  }

  peekNext() {
    const chunk = this.chunks[0];
    return this.offset + 1 < chunk.length
      ? chunk[this.offset + 1]
      : (this.chunks[1]?.[0] ?? chunk[this.offset]);
  }

  consume() {
    this.offset++;
    this.queued--;
    if (this.offset === this.chunks[0].length) {
      this.chunks.shift();
      this.offset = 0;
    }
  }

  process(_inputs, outputs) {
    const out = outputs[0][0];
    if (!out) return true;
    const threshold = Math.ceil(this.sourceRate * this.targetMs / 1000);
    if (!this.playing && this.queued) {
      if (!this.buffering) {
        this.buffering = true;
        this.waitFrames = Math.ceil(sampleRate * this.targetMs / 1000);
      }
      // A provider packet can itself contain 384 ms of speech. A real time
      // lead is still needed so a slightly late next packet doesn't cut it off.
      if (this.ended || (this.queued >= threshold && this.waitFrames <= 0)) {
        this.playing = true;
        this.buffering = false;
      } else {
        this.waitFrames -= out.length;
      }
    }
    for (let i = 0; i < out.length; i++) {
      if (!this.playing || !this.queued) {
        out[i] = 0;
        continue;
      }
      const value = this.chunks[0][this.offset];
      out[i] = value + (this.peekNext() - value) * this.phase;
      this.phase += this.sourceRate / sampleRate;
      while (this.phase >= 1 && this.queued) {
        this.consume();
        this.phase--;
      }
      if (!this.queued) {
        this.playing = false;
        this.buffering = false;
        this.phase = 0;
        if (!this.ended) {
          this.underruns++;
          this.targetMs = Math.min(600, this.targetMs + 120);
        }
      }
    }
    if (this.ended && !this.queued && !this.drained) {
      this.drained = true;
      this.targetMs = this.bufferMs;
      this.port.postMessage({ type: "drained" });
    }
    this.framesSinceStats += out.length;
    if (this.framesSinceStats >= sampleRate / 2) {
      this.framesSinceStats = 0;
      this.port.postMessage({ type: "stats", bufferedMs: this.queued / this.sourceRate * 1000,
        targetMs: this.targetMs, underruns: this.underruns });
    }
    return true;
  }
}

class VoiceCaptureProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.frame = new Int16Array(320); // 16 kHz PCM, 20 ms per message.
    this.index = 0;
    this.weight = 0;
    this.sum = 0;
    this.ratio = sampleRate / 16000;
  }

  process(inputs) {
    const channel = inputs[0]?.[0];
    if (!channel) return true;
    for (const sample of channel) {
      let remaining = 1;
      while (remaining > 1e-9) {
        const part = Math.min(remaining, this.ratio - this.weight);
        this.sum += sample * part;
        this.weight += part;
        remaining -= part;
        if (this.weight >= this.ratio - 1e-9) {
          const value = Math.max(-1, Math.min(1, this.sum / this.ratio));
          this.frame[this.index++] = Math.round(value * (value < 0 ? 32768 : 32767));
          this.sum = this.weight = 0;
          if (this.index === this.frame.length) {
            this.port.postMessage(this.frame.buffer, [this.frame.buffer]);
            this.frame = new Int16Array(320);
            this.index = 0;
          }
        }
      }
    }
    return true;
  }
}

registerProcessor("voice-playback", VoicePlaybackProcessor);
registerProcessor("voice-capture", VoiceCaptureProcessor);
