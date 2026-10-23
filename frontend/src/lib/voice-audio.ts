export type VoiceAudioStats = {
  bufferedMs: number;
  targetMs: number;
  underruns: number;
  maxPacketGapMs: number;
};

export class VoiceAudio {
  private stream: MediaStream | null = null;
  private capture: AudioWorkletNode | null = null;
  private source: MediaStreamAudioSourceNode | null = null;
  private closed = false;
  private captureGeneration = 0;
  private lastPacketAt = 0;
  private maxPacketGapMs = 0;
  private drainWaiters: (() => void)[] = [];

  private constructor(private context: AudioContext, private playback: AudioWorkletNode) {}

  static async create(onStats: (stats: VoiceAudioStats) => void): Promise<VoiceAudio> {
    const context = new AudioContext({ latencyHint: "interactive" });
    try {
      // Resume during the start-button gesture, before asynchronous module loading.
      await context.resume();
      await context.audioWorklet.addModule("/audio/voice-audio-worklet.js");
      const playback = new AudioWorkletNode(context, "voice-playback", {
        numberOfInputs: 0, numberOfOutputs: 1, outputChannelCount: [1],
        processorOptions: { sourceSampleRate: 24000, bufferMs: 240 }
      });
      const audio = new VoiceAudio(context, playback);
      playback.port.onmessage = ({ data }) => {
        if (data.type === "stats") onStats({ ...data, maxPacketGapMs: audio.maxPacketGapMs });
        if (data.type === "drained") audio.resolveDrain();
      };
      playback.connect(context.destination);
      return audio;
    } catch (error) {
      await context.close();
      throw error;
    }
  }

  async startMicrophone(onFrame: (frame: ArrayBuffer) => void) {
    const generation = ++this.captureGeneration;
    const stream = await navigator.mediaDevices.getUserMedia({ audio: {
      channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true
    } });
    if (this.closed || generation !== this.captureGeneration) {
      stream.getTracks().forEach((track) => track.stop());
      return;
    }
    this.stream = stream;
    this.source = this.context.createMediaStreamSource(stream);
    this.capture = new AudioWorkletNode(this.context, "voice-capture", {
      numberOfInputs: 1, numberOfOutputs: 1, outputChannelCount: [1]
    });
    this.capture.port.onmessage = ({ data }) => {
      if (!this.closed && this.capture) onFrame(data);
    };
    this.source.connect(this.capture);
    // The capture processor outputs silence; connection keeps it rendering.
    this.capture.connect(this.context.destination);
  }

  pushAudio(buffer: ArrayBuffer) {
    if (this.closed || buffer.byteLength % 4) return;
    const now = performance.now();
    if (this.lastPacketAt) this.maxPacketGapMs = Math.max(this.maxPacketGapMs, now - this.lastPacketAt);
    this.lastPacketAt = now;
    this.playback.port.postMessage({ type: "audio", buffer }, [buffer]);
  }

  beginTurn() {
    this.lastPacketAt = 0;
    this.playback.port.postMessage({ type: "begin" });
  }

  endTurn() {
    this.playback.port.postMessage({ type: "end" });
  }

  interrupt() {
    this.lastPacketAt = 0;
    this.playback.port.postMessage({ type: "clear" });
    this.resolveDrain();
  }

  stopMicrophone() {
    this.captureGeneration++;
    if (this.capture) this.capture.port.onmessage = null;
    this.capture?.disconnect();
    this.source?.disconnect();
    this.stream?.getTracks().forEach((track) => track.stop());
    this.capture = this.source = this.stream = null;
  }

  drain(): Promise<void> {
    if (this.closed) return Promise.resolve();
    return new Promise((resolve) => {
      const timer = window.setTimeout(() => { this.resolveDrain(); }, 120_000);
      this.drainWaiters.push(() => { window.clearTimeout(timer); resolve(); });
      this.endTurn();
    });
  }

  private resolveDrain() {
    this.drainWaiters.splice(0).forEach((resolve) => resolve());
  }

  close() {
    if (this.closed) return;
    this.closed = true;
    this.stopMicrophone();
    this.playback.port.onmessage = null;
    this.playback.disconnect();
    this.playback.port.close();
    void this.context.close();
    this.resolveDrain();
  }
}
