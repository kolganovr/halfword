// Halfword: подсказки общей модели в браузере. Порт Predictor из halfword/model.py, только словарь:
// дописать слово, следующее слово, общая основа. Без опечаток, раскладки, личной модели и нейросети.
// Совпадение с Python проверяет tools/compare_web.py. Работает в браузере и в Node (ES-модуль).

const WORD_CH = "0-9A-Za-zÀ-ÿА-Яа-яЁё";
const WORD_RE = new RegExp("[" + WORD_CH + "]+(?:[-'’][" + WORD_CH + "]+)*", "g");
const TRAILING_WORD_RE = new RegExp("[" + WORD_CH + "]+(?:[-'’][" + WORD_CH + "]*)*$");
const SENT_SPLIT_RE = /[.!?…\n;:]+/;
const BOS = "<s>", NUM = "<num>";
const MAGIC = "HALFWORD-WEB-1\n";

const isDigits = (s) => /^[0-9]+$/.test(s);
const norm = (t) => (isDigits(t) ? NUM : t.toLowerCase());
const isUpper = (s) => s !== "" && s === s.toUpperCase() && s !== s.toLowerCase();
const isLower = (s) => s !== "" && s === s.toLowerCase() && s !== s.toUpperCase();

export function matchCase(word, prefix, capitalize) {
  if (prefix && prefix.length >= 2 && isUpper(prefix) && word.toLowerCase() === word) return word.toUpperCase();
  if ((isUpper(prefix.slice(0, 1)) || (capitalize && !prefix)) && isLower(word.slice(0, 1)))
    return word[0].toUpperCase() + word.slice(1);
  return word;
}

export function parseContext(text) {
  const tail = text.slice(-300);
  const parts = tail.split(SENT_SPLIT_RE);
  const sent = parts[parts.length - 1];
  const m = sent.match(TRAILING_WORD_RE);
  const prefix = m ? m[0] : "";
  const before = prefix ? sent.slice(0, sent.length - prefix.length) : sent;
  const words = (before.match(WORD_RE) || []).map(norm);
  const seq = [BOS, BOS, ...words];
  const endsSpace = text ? /\s/.test(text.slice(-1)) : true;
  return [seq[seq.length - 2], seq[seq.length - 1], prefix, words.length === 0, endsSpace];
}

function bisectLeft(arr, x, lo, hi) {
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    if (arr[mid] < x) lo = mid + 1; else hi = mid;
  }
  return lo;
}

function commonPrefix(ws) {
  if (!ws.length) return "";
  let p = ws[0];
  for (const w of ws) { let i = 0; while (i < p.length && i < w.length && p[i] === w[i]) i++; p = p.slice(0, i); }
  return p;
}

// --- модель: те же массивы, что в .hwc (tools/export_web_model.py) ---
export class Model {
  constructor(bytes) {
    const td = new TextDecoder();
    const nl1 = bytes.indexOf(10), nl2 = bytes.indexOf(10, nl1 + 1);
    if (td.decode(bytes.subarray(0, nl1 + 1)) !== MAGIC) throw new Error("не модель Halfword");
    const head = JSON.parse(td.decode(bytes.subarray(nl1 + 1, nl2)));
    const delta = new Set(head.delta || []);
    let pos = nl2 + 1;
    const a = {};
    for (const [name, code, n] of head.arrays) {
      pos += (4 - (pos % 4)) % 4;  // каждый массив с границы 4 байт (tools/export_web_model.py)
      if (code === "B") { a[name] = bytes.subarray(pos, pos + n); pos += n; }
      else {
        const arr = new Int32Array(bytes.buffer, bytes.byteOffset + pos, n);
        if (delta.has(name)) for (let i = 1; i < n; i++) arr[i] += arr[i - 1];
        a[name] = arr; pos += 4 * n;
      }
      if (code !== "B" && code !== "i") throw new Error("тип массива " + code);
    }
    this.meta = head.meta;
    this.words = td.decode(a.words).split("\n");
    this.nVocab = head.meta.n_vocab; this.nUni = head.meta.n_uni;
    this.vocab = this.words.slice(0, this.nVocab);
    this.counts = a.uni; this.cum = a.cum;
    this.bi = { keys: a.bi_keys, tot: a.bi_tot, off: a.bi_off, w: a.bi_w, n: a.bi_n };
    this.tri = { ka: a.tri_ka, kb: a.tri_kb, tot: a.tri_tot, off: a.tri_off, w: a.tri_w, n: a.tri_n };
    this.caseKeys = a.case_keys; this.caseVals = td.decode(a.case).split("\n");
    if (a.case.length === 0) this.caseVals = [];
  }

  find(w) {  // номер слова или -1: три отсортированных куска словаря
    const W = this.words;
    for (const [lo, hi] of [[0, this.nVocab], [this.nVocab, this.nUni], [this.nUni, W.length]]) {
      const j = bisectLeft(W, w, lo, hi);
      if (j < hi && W[j] === w) return j;
    }
    return -1;
  }

  uni(w) { const i = this.find(w); return i >= 0 && i < this.nUni ? this.counts[i] : 0; }

  caseOf(w) {
    const i = this.find(w);
    if (i < 0) return null;
    const k = this.caseKeys;
    let lo = 0, hi = k.length;
    while (lo < hi) { const m = (lo + hi) >>> 1; if (k[m] < i) lo = m + 1; else hi = m; }
    return lo < k.length && k[lo] === i ? this.caseVals[lo] : null;
  }

  prefixRange(p) {
    return [bisectLeft(this.vocab, p, 0, this.nVocab), bisectLeft(this.vocab, p + "￿", 0, this.nVocab)];
  }

  topWords(lo, hi, k) {  // как heapq.nlargest: по счёту, при равенстве раньше по алфавиту
    const c = this.counts, top = [];
    for (let i = lo; i < hi; i++) {
      const v = c[i];
      if (top.length === k && v <= c[top[k - 1]]) continue;
      let j = top.length;
      while (j > 0 && c[top[j - 1]] < v) j--;
      top.splice(j, 0, i);
      if (top.length > k) top.pop();
    }
    return top.map((i) => this.words[i]);
  }

  row(order, key) {  // → [сумма, [слово], [счёт]] или null
    let j;
    if (order === 1) {
      const k = this.find(key);
      if (k < 0) return null;
      const keys = this.bi.keys;
      let lo = 0, hi = keys.length;
      while (lo < hi) { const m = (lo + hi) >>> 1; if (keys[m] < k) lo = m + 1; else hi = m; }
      if (lo >= keys.length || keys[lo] !== k) return null;
      j = lo;
    } else {
      const sp = key.indexOf(" ");
      if (sp < 0 || key.indexOf(" ", sp + 1) >= 0) return null;
      const ia = this.find(key.slice(0, sp)); if (ia < 0) return null;
      const ib = this.find(key.slice(sp + 1)); if (ib < 0) return null;
      const { ka, kb } = this.tri;
      let lo = 0, hi = ka.length;
      while (lo < hi) {
        const m = (lo + hi) >>> 1;
        if (ka[m] < ia || (ka[m] === ia && kb[m] < ib)) lo = m + 1; else hi = m;
      }
      if (lo >= ka.length || ka[lo] !== ia || kb[lo] !== ib) return null;
      j = lo;
    }
    const t = order === 1 ? this.bi : this.tri;
    const ws = [], ns = [];
    for (let i = t.off[j]; i < t.off[j + 1]; i++) { ws.push(this.words[t.w[i]]); ns.push(t.n[i]); }
    return [t.tot[j], ws, ns];
  }
}

// --- частотный словарь языка (halfword/lexicon, класс Lexicon в layout.py): слово → zipf·100 ---
export class Lexicon {
  constructor(text) {
    const freq = new Map();
    for (const line of text.split("\n")) {
      const t = line.indexOf("\t");
      const w = t < 0 ? line : line.slice(0, t);
      if (w) freq.set(w, parseInt(line.slice(t + 1), 10));
    }
    this.sorted = [...freq.keys()].sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
    this.z = Int32Array.from(this.sorted, (w) => freq.get(w));
    this.cum = new Float64Array(this.z.length + 1);  // накопленные 10^zipf, как lex_best в model.py
    for (let i = 0; i < this.z.length; i++) this.cum[i + 1] = this.cum[i] + 10 ** (this.z[i] / 100);
  }
}

const LEX_SCAN = 4000;
function lexBest(lex, prefix, top = 8) {
  const lo = bisectLeft(lex.sorted, prefix, 0, lex.sorted.length);
  const hi = bisectLeft(lex.sorted, prefix + "\u{ffff}", lo, lex.sorted.length);
  const mass = lex.cum[hi] - lex.cum[lo];
  if (hi <= lo || mass <= 0) return [];
  const z = lex.z, n = top + 4, ks = [];
  for (let i = lo; i < Math.min(hi, lo + LEX_SCAN); i++) {  // как heapq.nlargest по z
    const v = z[i];
    if (ks.length === n && v <= z[ks[n - 1]]) continue;
    let j = ks.length;
    while (j > 0 && z[ks[j - 1]] < v) j--;
    ks.splice(j, 0, i);
    if (ks.length > n) ks.pop();
  }
  const out = [];
  for (const k of ks) {
    const w = lex.sorted[k];
    if (!w.includes("ё")) out.push([w, 10 ** (z[k] / 100) / mass]);
  }
  return out.slice(0, top);
}

// --- предсказатель: Predictor общей модели без личной; пороги для песочницы ниже, чем в приложении (стенд 04.12) ---
export class Predictor {
  constructor(model, lexicons = null) {
    this.m = model;
    this.lexicons = lexicons;  // [ru, en] или null
    this.minConfWord = 0.25; this.minConfNext = 0.25; this.minSupport = 2;
    this.shortPenalty = 0.02; this.minInsert = 2; this.nextMinTri = 1;
    this.stemCover = 0.6; this.k = 6.0;
    this.lexMinPrefix = 3; this.lexMinConf = 0.5;
    this._uniCache = new Map(); this._lexCache = new Map();
  }

  uniTop(p) {
    let top = this._uniCache.get(p);
    if (!top) {
      const [lo, hi] = this.m.prefixRange(p);
      top = this.m.topWords(lo, hi, 40);
      if (this._uniCache.size > 5000) this._uniCache.clear();
      this._uniCache.set(p, top);
    }
    return top;
  }

  level(order, key, prefix) {
    const got = new Map();
    let mass = 0;
    const r = this.m.row(order, key);
    if (r) {
      const [total, ws, ns] = r;
      let stored = 0, matched = 0;
      for (let i = 0; i < ws.length; i++) {
        stored += ns[i];
        if (ws[i].startsWith(prefix)) { got.set(ws[i], (got.get(ws[i]) || 0) + ns[i]); }
      }
      for (const v of got.values()) matched += v;
      mass = matched + (total - stored) * (stored ? matched / stored : 0);
    }
    for (const w of [...got.keys()]) if (w.startsWith("<")) got.delete(w);
    return [got, mass];
  }

  dist(c2, c1, prefix, top) {
    const p = prefix.toLowerCase();
    const [g2, m2] = this.level(1, c1, p);
    const [g3, m3] = this.level(2, c2 + " " + c1, p);
    const [lo, hi] = this.m.prefixRange(p);
    const m1 = this.m.cum[hi] - this.m.cum[lo];
    const btopList = this.uniTop(p);
    const cand = new Set(btopList);
    for (const w of g2.keys()) cand.add(w);
    for (const w of g3.keys()) cand.add(w);
    const btop = new Set(btopList);
    const l2 = m2 / (m2 + this.k), l3 = m3 / (m3 + this.k);
    const items = [];
    for (const w of cand) {
      const g1 = btop.has(w) ? this.m.uni(w) : 0;
      const p1 = m1 ? g1 / m1 : 0.0;
      const p2 = l2 * (m2 ? (g2.get(w) || 0) / m2 : 0.0) + (1 - l2) * p1;
      items.push([w, l3 * (m3 ? (g3.get(w) || 0) / m3 : 0.0) + (1 - l3) * p2]);
    }
    items.sort((a, b) => (b[1] - a[1]) || (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0));
    const sup = (w) => (g2.get(w) || 0) + (g3.get(w) || 0);
    return [items.slice(0, top), sup, (w) => g3.get(w) || 0];
  }

  surface(w) { return this.m.caseOf(w) || w; }

  complete(c2, c1, prefix, sentStart) {
    const [dist, sup, sup3] = this.dist(c2, c1, prefix, 8);
    if (!dist.length) return null;
    const low = prefix.toLowerCase();
    const [w, pr] = dist[0];
    if (w === low) return null;
    if (!prefix && (pr < this.minConfNext || sup(w) < this.minSupport || sup3(w) < this.nextMinTri || w === NUM))
      return null;
    const need = prefix ? this.minConfWord + Math.max(0, 4 - prefix.length) * this.shortPenalty : this.minConfNext;
    if (pr >= need) {
      const word = matchCase(this.surface(w), prefix, sentStart);
      const insert = word.slice(prefix.length);
      if (insert.trim().length < Math.max(1, this.minInsert)) return null;
      return { insert, word, confidence: pr, level: sup(w) ? "tri" : "uni", wholeWord: true };
    }
    if (!prefix) return null;
    const group = [];
    let cover = 0.0;
    for (const [cand, cp] of dist.slice(0, 8)) {
      group.push(cand);
      cover += cp;
      if (cover >= this.stemCover) break;
    }
    if (cover < this.stemCover || group.includes(low)) return null;
    let stem = commonPrefix(group);
    if (stem.length - low.length < Math.max(2, this.minInsert)) return null;
    stem = matchCase(stem, prefix, sentStart);
    return { insert: stem.slice(prefix.length), word: stem, confidence: cover, level: "stem", wholeWord: false };
  }

  yoForm(w) {  // слово словаря с «е» пишем через «ё», если в модели так чаще
    if (!w.includes("е")) return w;
    let best = w, bn = this.m.uni(w);
    for (let i = 0; i < w.length; i++) {
      if (w[i] !== "е") continue;
      const v = w.slice(0, i) + "ё" + w.slice(i + 1);
      const n = this.m.uni(v);
      if (n > bn) { best = v; bn = n; }
    }
    return best;
  }

  lexGot(low) {
    let got = this._lexCache.get(low);
    if (!got) {
      const [ru, en] = this.lexicons;
      const lex = /[А-Яа-яЁё]$/.test(low.slice(-1)) ? ru : en || null;
      got = lex ? lexBest(lex, low) : [];
      if (this._lexCache.size > 5000) this._lexCache.clear();
      this._lexCache.set(low, got);
    }
    return got;
  }

  lex(prefix, sentStart) {
    const low = prefix.toLowerCase().replaceAll("ё", "е");
    if (low.length < this.lexMinPrefix || !/^\p{L}+$/u.test(low)) return null;
    const got = this.lexGot(low);
    if (!got.length) return null;
    const [w, share] = got[0];
    if (share >= this.lexMinConf) {
      if (w.length - low.length < Math.max(1, this.minInsert)) return null;
      const word = matchCase(this.surface(this.yoForm(w)), prefix, sentStart);
      return { insert: word.slice(prefix.length), word, confidence: share, level: "lex", wholeWord: true };
    }
    const group = [];
    let cover = 0.0;
    for (const [cand, cp] of got) {
      group.push(cand);
      cover += cp;
      if (cover >= this.stemCover) break;
    }
    if (cover < this.stemCover) return null;
    let stem = commonPrefix(group);
    if (stem.length - low.length < Math.max(2, this.minInsert)) return null;
    stem = matchCase(stem, prefix, sentStart);
    return { insert: stem.slice(prefix.length), word: stem, confidence: cover, level: "lex", wholeWord: false };
  }

  suggest(text) {
    const [c2, c1, prefix, sentStart, endsSpace] = parseContext(text);
    if (prefix && ("-'’".includes(prefix[prefix.length - 1]) || isDigits(prefix))) return null;
    if (!prefix && text && !endsSpace) return null;
    let s = this.complete(c2, c1, prefix, sentStart);
    if (!s && this.lexicons && prefix) s = this.lex(prefix, sentStart);
    return s;
  }

  // Варианты под полем, как на клавиатуре телефона: подсказка первой, дальше самые вероятные слова модели и словаря
  candidates(text, n = 3) {
    const [c2, c1, prefix, sentStart, endsSpace] = parseContext(text);
    if (prefix && ("-'’".includes(prefix[prefix.length - 1]) || isDigits(prefix))) return [];
    if (!prefix && text && !endsSpace) return [];
    const low = prefix.toLowerCase();
    const out = [], seen = new Set([low]);
    const add = (word, whole, p) => {
      const k = word.toLowerCase();
      if (seen.has(k) || out.length >= n) return;
      seen.add(k);
      out.push({ word, wholeWord: whole, replace: prefix.length, confidence: p });
    };
    const s = this.suggest(text);
    if (s) add(s.word, s.wholeWord, s.confidence);
    for (const [w, p] of this.dist(c2, c1, prefix, 8)[0]) {
      if (!w.startsWith("<")) add(matchCase(this.surface(w), prefix, sentStart), true, p);
    }
    const ll = low.replaceAll("ё", "е");
    if (this.lexicons && prefix && ll.length >= 2 && /^\p{L}+$/u.test(ll)) {
      for (const [w, p] of this.lexGot(ll)) add(matchCase(this.surface(this.yoForm(w)), prefix, sentStart), true, p);
    }
    return out;
  }
}

// gzip-файл модели → Model. total — размер файла для прогресса, если сервер не прислал content-length.
// Сервер может сам распаковать gzip по дороге (Content-Encoding), поэтому смотрим на первые байты.
export async function loadModel(url, onProgress, total = 0) {
  const res = await fetch(url);
  if (!res.ok) throw new Error("модель не загрузилась: " + res.status);
  total = +res.headers.get("content-length") || total;
  const reader = res.body.getReader();
  const chunks = [];
  let seen = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    chunks.push(value);
    seen += value.length;
    if (onProgress) onProgress(seen, Math.max(total, seen));
  }
  let bytes = new Uint8Array(seen);
  let o = 0;
  for (const c of chunks) { bytes.set(c, o); o += c.length; }
  if (bytes[0] === 0x1f && bytes[1] === 0x8b) {
    const raw = await new Response(new Blob([bytes]).stream().pipeThrough(new DecompressionStream("gzip"))).arrayBuffer();
    bytes = new Uint8Array(raw);
  }
  return new Model(bytes);
}

async function fetchBytes(url) {
  const res = await fetch(url);
  if (!res.ok) throw new Error(url + ": " + res.status);
  let bytes = new Uint8Array(await res.arrayBuffer());
  if (bytes[0] === 0x1f && bytes[1] === 0x8b) {
    bytes = new Uint8Array(await new Response(new Blob([bytes]).stream().pipeThrough(new DecompressionStream("gzip"))).arrayBuffer());
  }
  return bytes;
}

export async function loadLexicons(base) {
  const td = new TextDecoder();
  const [ru, en] = await Promise.all(["ru", "en"].map((l) => fetchBytes(base + l + ".txt.gz")));
  return [new Lexicon(td.decode(ru)), new Lexicon(td.decode(en))];
}
