// Live data source. The research server pushes one rewritten commit to the separate repo chnetinc77/rsi-live-data every ~2 min (so Vercel never builds it)
// (python3 -m rsi run ... --live). Falls back to the bundled data/state.json if unreachable.
window.RSI_CONFIG = {
  liveUrl: "https://raw.githubusercontent.com/chnetinc77/rsi-live-data/main/state.json",
  pollSeconds: 20
};
