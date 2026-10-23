const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");

function processor(name, rate = 48000, options = {}) {
  const processors = {};
  const sent = [];
  const context = vm.createContext({
    sampleRate: rate,
    AudioWorkletProcessor: class { constructor() { this.port = { postMessage: (data) => sent.push(data) }; } },
    registerProcessor: (name, value) => { processors[name] = value; }
  });
  vm.runInContext(fs.readFileSync(path.join(__dirname, "../public/audio/voice-audio-worklet.js"), "utf8"), context);
  const node = new processors[name]({ processorOptions: options });
  return { node, sent, message: (data) => node.port.onmessage({ data }) };
}

test("20 ms capture frames preserve duration at both 44.1 and 48 kHz across render blocks", () => {
  for (const rate of [44100, 48000]) {
    const { node, sent } = processor("voice-capture", rate);
    for (let offset = 0; offset < rate * 2; offset += 128) {
      node.process([[new Float32Array(Math.min(128, rate * 2 - offset)).fill(0.25)]]);
    }
    assert.equal(sent.length, 100);
    assert.ok(sent.every((frame) => frame.byteLength === 640));
    assert.ok(sent.every((frame) => new Int16Array(frame).every((s) => s === 8192)));
  }
});

test("playback absorbs variable packet arrival without gaps after initial buffering", () => {
  const { node, message } = processor("voice-playback");
  const arrivals = Array.from({ length: 100 }, (_, i) => i * 0.02 + (i % 4 === 3 ? 0.055 : 0));
  arrivals.sort((a, b) => a - b);
  let index = 0, started = false, gaps = 0, playingSamples = 0;
  for (let at = 0; at < 2.6; at += 128 / 48000) {
    while (index < arrivals.length && arrivals[index] <= at) {
      message({ type: "audio", buffer: new Float32Array(480).fill(0.5).buffer });
      index++;
      if (index === arrivals.length) message({ type: "end" });
    }
    const out = new Float32Array(128);
    node.process([], [[out]]);
    for (const value of out) {
      if (value) { started = true; playingSamples++; }
      else if (started && playingSamples < 96000) gaps++;
    }
  }
  assert.equal(playingSamples, 96000);
  assert.equal(gaps, 0);
  assert.equal(node.underruns, 0);
});

test("a short final audio packet flushes below the prebuffer threshold and drain can repeat", () => {
  const { node, sent, message } = processor("voice-playback");
  message({ type: "audio", buffer: new Float32Array(1200).fill(0.5).buffer });
  message({ type: "end" });
  let count = 0;
  for (let i = 0; i < 25; i++) {
    const out = new Float32Array(128); node.process([], [[out]]);
    count += out.filter((v) => v !== 0).length;
  }
  assert.equal(count, 2400);
  assert.equal(sent.filter((v) => v.type === "drained").length, 1);
  message({ type: "end" }); node.process([], [[new Float32Array(128)]]);
  assert.equal(sent.filter((v) => v.type === "drained").length, 2);
});

test("a large first packet still reserves a real jitter lead before playback", () => {
  const { node, message } = processor("voice-playback");
  message({ type: "audio", buffer: new Float32Array(9216).fill(0.5).buffer });
  let firstBlock = -1;
  for (let i = 0; i < 100; i++) {
    const out = new Float32Array(128); node.process([], [[out]]);
    if (firstBlock < 0 && out.some((v) => v !== 0)) firstBlock = i;
  }
  assert.ok(firstBlock * 128 / 48000 >= 0.24);
  assert.ok(firstBlock * 128 / 48000 < 0.244);
});

test("barge-in discards queued speech immediately", () => {
  const { node, message } = processor("voice-playback");
  message({ type: "audio", buffer: new Float32Array(24000).fill(0.5).buffer });
  message({ type: "end" });
  const playing = new Float32Array(128); node.process([], [[playing]]);
  assert.ok(playing.some((v) => v !== 0));
  message({ type: "clear" });
  const out = new Float32Array(128); node.process([], [[out]]);
  assert.ok(out.every((v) => v === 0));
  assert.equal(node.queued, 0);
});

test("microphone permission resolving after disconnect stops the new track instead of leaking it", async () => {
  const ts = require("typescript");
  let resolveMicrophone, stopped = 0, captures = 0, closed = 0;
  const context = vm.createContext({
    exports: {}, performance, window: { setTimeout, clearTimeout },
    navigator: { mediaDevices: { getUserMedia: () => new Promise((r) => { resolveMicrophone = r; }) } },
    AudioContext: class {
      constructor() { this.audioWorklet = { addModule: async () => {} }; }
      async resume() {}
      async close() { closed++; }
      createMediaStreamSource() { throw new Error("a disconnected microphone must not be connected"); }
    },
    AudioWorkletNode: class {
      constructor(_context, name) { if (name === "voice-capture") captures++; this.port = { close() {} }; }
      connect() {}
      disconnect() {}
    }
  });
  const source = fs.readFileSync(path.join(__dirname, "../src/lib/voice-audio.ts"), "utf8");
  vm.runInContext(ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 } }).outputText, context);
  const audio = await context.exports.VoiceAudio.create(() => {});
  const starting = audio.startMicrophone(() => {});
  audio.close(); audio.close();
  resolveMicrophone({ getTracks: () => [{ stop: () => { stopped++; } }] });
  await starting;
  assert.equal(stopped, 1);
  assert.equal(captures, 0);
  assert.equal(closed, 1);
});
