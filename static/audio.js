// Shared by the rider and customer pages: mic → server, server audio → speakers, per-turn latency.
// on.event(ev) gets every JSON event; on.latency(ms) fires on the first audio chunk of each reply;
// on.speaking(bool) fires when the agent's audio starts and stops playing.
// The returned analyser (agent audio) and micLevel() (rider's mic RMS) are for visuals only.
async function startVoice(path, on) {
  const ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}${path}${location.search}`);
  ws.binaryType = "arraybuffer";
  await new Promise((resolve, reject) => { ws.onopen = resolve; ws.onerror = () => reject(new Error("WebSocket failed")); });

  // Playback: 24 kHz PCM chunks scheduled back to back.
  const out = new AudioContext({ sampleRate: 24000 });
  await out.resume();
  const analyser = out.createAnalyser(); // sits between the player and the speakers, for the voice orb
  analyser.fftSize = 256;
  analyser.connect(out.destination);
  let playHead = 0, sources = [];
  function play(buf) {
    const pcm = new Int16Array(buf), f = new Float32Array(pcm.length);
    for (let i = 0; i < pcm.length; i++) f[i] = pcm[i] / 32768;
    const audioBuf = out.createBuffer(1, f.length, 24000);
    audioBuf.copyToChannel(f, 0);
    const src = out.createBufferSource();
    src.buffer = audioBuf;
    src.connect(analyser);
    playHead = Math.max(out.currentTime, playHead);
    src.start(playHead);
    playHead += audioBuf.duration;
    if (!sources.length) on.speaking?.(true);
    sources.push(src);
    src.onended = () => { sources = sources.filter((s) => s !== src); if (!sources.length) on.speaking?.(false); };
  }
  function flush() { // barge-in: drop everything already queued
    sources.forEach((s) => { try { s.stop(); } catch {} });
    sources = []; playHead = 0;
    on.speaking?.(false);
  }

  // Latency: time from the end of the user's speech to the first reply audio.
  // Speech = louder than 3x an adaptive noise floor, so steady street noise doesn't count as talking.
  let floor = 0.005, lastSpeech = 0, newTurn = true, micRms = 0;
  function onMicChunk(rms) {
    micRms = rms;
    floor = rms < floor ? Math.max(rms, 0.002) : floor * 1.002; // drops fast, rises slowly (~2x in 14 s)
    if (rms > floor * 3 && rms > 0.01) lastSpeech = performance.now();
  }

  ws.onmessage = ({ data }) => {
    if (typeof data !== "string") {
      if (newTurn) {
        newTurn = false;
        const ms = Math.round(performance.now() - lastSpeech);
        // Skip replies nobody spoke just before (greetings, relayed updates): they have their own timing.
        if (lastSpeech && ms < 5000) {
          on.latency?.(ms);
          ws.send(JSON.stringify({ type: "latency", ms }));
        }
      }
      play(data);
      return;
    }
    const ev = JSON.parse(data);
    if (ev.type === "interrupted") { flush(); newTurn = true; }
    if (ev.type === "turn_complete") newTurn = true;
    if (ev.type === "server_turn") lastSpeech = 0; // next reply answers the server, not the user: skip its latency
    on.event?.(ev);
  };
  // Every way the call ends (tap, server error, session limit) goes through onclose: release mic + speakers once.
  let stream, mic;
  function release() { // safe to call twice
    stream?.getTracks().forEach((t) => t.stop());
    if (mic && mic.state !== "closed") mic.close();
    if (out.state !== "closed") out.close();
  }
  ws.onclose = () => { release(); on.event?.({ type: "closed" }); };

  // Mic: browser echo cancellation + noise suppression are the first defence against traffic noise.
  try {
    stream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 },
    });
    // The server may have closed the socket while the mic was starting (e.g. Answer tapped as the ring stopped).
    if (ws.readyState !== WebSocket.OPEN) throw new Error("connection closed before the mic started");
    mic = new AudioContext();
    await mic.audioWorklet.addModule("/static/mic-worklet.js");
    const node = new AudioWorkletNode(mic, "mic", { numberOfOutputs: 0 });
    mic.createMediaStreamSource(stream).connect(node);
    node.port.onmessage = ({ data }) => {
      onMicChunk(data.rms);
      if (ws.readyState === WebSocket.OPEN) ws.send(data.pcm);
    };
  } catch (e) {
    // Mic refused or failed: close the socket so the server ends its Gemini session; keep the caller's error message.
    ws.onclose = null; ws.close(); release();
    throw e;
  }

  return {
    stop() { ws.close(); },
    send(event) { ws.send(JSON.stringify(event)); }, // JSON control events, e.g. the customer's keypad press
    analyser,
    micLevel: () => micRms,
  };
}
