// Песочница: поле ввода, подсказка серым в тексте, Tab или кнопка под полем принимает её.
import { loadModel, loadLexicons, Predictor } from "./hw.js";

const el = (id) => document.getElementById(id);
const input = el("input"), mirror = el("mirror"), hint = el("hint"), chips = el("chips");
const saved = el("saved"), savedN = el("savedN"), load = el("load"), fill = el("loadFill");
const coarse = matchMedia("(pointer: coarse)").matches;
const READY = coarse
  ? "Нажмите на вариант под полем, чтобы вставить слово. Жёлтый совпадает с подсказкой в тексте."
  : "Нажмите Tab, чтобы вставить подсказку, или выберите вариант под полем. Esc скрывает подсказку.";
const ZWSP = String.fromCharCode(0x200b);  // держит высоту последней пустой строки в зеркале

let pred = null, cur = null, dismissed = null, savedKeys = 0;
const esc = (s) => s.replace(/[&<>]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;" })[c]);
const mb = (n) => (n / 1e6).toFixed(1).replace(".", ",");

function render() {
  const v = input.value;
  const atEnd = input.selectionStart === v.length && input.selectionEnd === v.length;
  const ok = pred && atEnd;
  cur = ok && v !== dismissed ? pred.suggest(v) : null;
  const tab = coarse ? "" : '<span class="tabhint">Tab</span>';
  mirror.innerHTML = esc(v) + (cur ? '<span class="ghost">' + esc(cur.insert) + "</span>" + tab : "") + ZWSP;
  mirror.scrollTop = input.scrollTop;
  const list = ok ? pred.candidates(v, 3) : [];
  chips.replaceChildren(...list.map((c, i) => {
    const b = document.createElement("button");
    b.type = "button";
    const isMain = i === 0 && cur && c.word === cur.word;
    b.className = "chip" + (isMain ? " main" : "");
    b.textContent = c.wholeWord ? c.word : c.word + "…";
    const pc = document.createElement("small");  // уверенность модели в этом варианте
    pc.className = "p";
    pc.textContent = Math.round(100 * c.confidence) + "%";
    b.append(pc);
    if (isMain && !coarse) { const k = document.createElement("kbd"); k.textContent = "Tab"; b.append(k); }
    b.addEventListener("pointerdown", (e) => e.preventDefault());  // не уводить фокус и клавиатуру телефона
    b.addEventListener("click", () => put(c.word, c.replace, c.wholeWord));
    return b;
  }));
}

// заменить недописанное слово (replace символов перед курсором) словом целиком
function put(word, replace, whole) {
  const add = word + (whole ? " " : "");
  const end = input.value.length;
  input.focus();
  input.setSelectionRange(end - replace, end);
  // insertText оставляет вставку в истории отмены (Ctrl+Z); где его нет, вставляем напрямую
  if (!document.execCommand || !document.execCommand("insertText", false, add)) {
    input.setRangeText(add, end - replace, end, "end");
  }
  savedKeys += Math.max(0, add.length - replace - 1);  // одно нажатие вместо всех недостающих символов
  savedN.textContent = savedKeys;
  saved.hidden = false;
  render();
}

function take() {
  if (cur) put(cur.word, cur.word.length - cur.insert.length, cur.wholeWord);
}

input.addEventListener("input", () => { dismissed = null; render(); });
input.addEventListener("scroll", () => { mirror.scrollTop = input.scrollTop; });
document.addEventListener("selectionchange", () => { if (document.activeElement === input) render(); });
input.addEventListener("keydown", (e) => {
  if (e.key === "Tab" && cur && !e.shiftKey && !e.ctrlKey && !e.altKey) { e.preventDefault(); take(); }
  else if (e.key === "Escape" && cur) { dismissed = input.value; render(); }
});
for (const b of document.querySelectorAll(".try button")) {
  b.disabled = true;
  b.addEventListener("click", () => {
    input.value = b.dataset.text;
    dismissed = null;
    input.focus();
    input.setSelectionRange(input.value.length, input.value.length);
    render();
  });
}

(async () => {
  const t0 = performance.now();
  try {
    const man = await fetch("model/pub.json").then((r) => r.json()).catch(() => ({ file: "pub.hwm.gz", bytes: 0 }));
    const lexP = loadLexicons("model/");
    const model = await loadModel("model/" + man.file, (seen, total) => {
      const p = total ? Math.min(100, (100 * seen) / total) : 0;
      fill.style.width = p + "%";
      load.setAttribute("aria-valuenow", Math.round(p));
      hint.textContent = "Загружаю словарь: " + mb(seen) + (total ? " из " + mb(total) : "") + " МБ";
    }, man.bytes);
    hint.textContent = "Готовлю словарь…";
    pred = new Predictor(model, await lexP);
    pred.suggest("");  // прогрев: самый частый запрос по всему словарю
    window.__hw = { readyMs: Math.round(performance.now() - t0), words: model.words.length };
    load.classList.add("done");
    hint.textContent = READY;
    input.disabled = false;
    for (const b of document.querySelectorAll(".try button")) b.disabled = false;
    if (!coarse) input.focus();
    render();
  } catch (err) {
    console.error(err);
    hint.textContent = "Словарь не загрузился. Обновите страницу, а если не поможет, откройте её в свежем Chrome, Edge, Firefox или Safari.";
  }
})();
