// Часть tools/compare_web.py: те же префиксы через docs/hw.js, сравнение с ответами Python.
import { readFileSync } from "node:fs";
import { gunzipSync } from "node:zlib";
import { fileURLToPath, pathToFileURL } from "node:url";
import path from "node:path";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const { Model, Predictor, Lexicon } = await import(pathToFileURL(path.join(root, "docs", "hw.js")).href);
const t0 = performance.now();
const raw = gunzipSync(readFileSync(path.join(root, "docs", "model", "pub.hwm.gz")));
const model = new Model(new Uint8Array(raw.buffer, raw.byteOffset, raw.length));
const tLoad = performance.now() - t0;
const lexs = ["ru", "en"].map((l) => new Lexicon(gunzipSync(readFileSync(path.join(root, "docs", "model", l + ".txt.gz"))).toString("utf8")));
const p = new Predictor(model, lexs);
const ref = JSON.parse(readFileSync(process.argv[2], "utf8"));
let same = 0, shown = 0, worst = 0;
const bad = [];
const times = [];
for (const [text, want] of ref) {
  const t = performance.now();
  const s = p.suggest(text);
  times.push(performance.now() - t);
  const got = s && [s.insert, s.word, s.level, s.wholeWord, s.confidence];
  if (want) shown++;
  let ok = (got === null) === (want === null);
  if (ok && got) {
    ok = got.slice(0, 4).every((v, i) => v === want[i]);
    worst = Math.max(worst, Math.abs(got[4] - want[4]));
  }
  if (ok) same++; else bad.push({ text, want, got });
}
times.sort((a, b) => a - b);
const phrases = new Set(ref.map(([t]) => t)).size;
console.log("шагов набора " + ref.length + ", с подсказкой (Python) " + shown + ", совпало " + same +
  " (" + (100 * same / ref.length).toFixed(2) + "%), макс. разница уверенности " + worst.toExponential(1));
console.log("загрузка модели в Node " + tLoad.toFixed(0) + " мс, suggest p50 " + times[times.length >> 1].toFixed(2) +
  " мс, p95 " + times[Math.floor(times.length * 0.95)].toFixed(2) + " мс");
for (const b of bad.slice(0, 15)) console.log("РАЗНИЦА", JSON.stringify(b));
process.exit(bad.length ? 1 : 0);
