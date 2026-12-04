# %% [markdown]
# # Halfword: маленькая языковая модель на уровне слов (T-086, пункт 3)
#
# Только открытые корпуса: FineWeb-2 rus_Cyrl (ODC-By 1.0) и Tatoeba (CC BY 2.0 FR). Личных текстов нет.
#
# Запуск: Среда выполнения > Сменить среду > T4 GPU, потом Среда выполнения > Выполнить все, разрешить доступ к Google Диску.
# Всё пишется в Мой диск/halfword_lm. Если сессия оборвалась, снова "Выполнить все": блокнот продолжит с последнего чекпойнта.
# Учит по очереди три сети (small 3 ч, medium 4.5 ч, tiny 1.5 ч): 9 часов обучения плюс 30-60 минут на подготовку данных.
# Итог: Мой диск/halfword_lm/halfword_lm_result.zip

# %% 1. Настройки
SMOKE = False   # True: пробный прогон на крошечных данных за несколько минут

import os, sys, time, json, math, re, bz2, random, gc, shutil, zipfile, urllib.request
from collections import Counter
import numpy as np

SMOKE = SMOKE or os.environ.get('HWLM_SMOKE') == '1'
try:
    from google.colab import drive
    IN_COLAB = True
except ImportError:
    IN_COLAB = False
if IN_COLAB:
    drive.mount('/content/drive')
    OUT = '/content/drive/MyDrive/halfword_lm' + ('_smoke' if SMOKE else '')
    WORK = '/content/work'
else:
    OUT = os.environ.get('HWLM_OUT', os.path.abspath('hwlm_out'))
    WORK = os.environ.get('HWLM_WORK', os.path.abspath('hwlm_work'))
for d in (OUT, OUT + '/data', OUT + '/ckpt', OUT + '/models', WORK):
    os.makedirs(d, exist_ok=True)

V = 50_000                     # словарь: столько самых частых слов, остальные <unk>
FINEWEB_CHARS = 3_000_000_000  # символов FineWeb-2 (около 450 млн слов)
FILES = 10                     # из скольких файлов FineWeb-2 набирать (разные места списка)
VOCAB_CHARS = 300_000_000      # по скольким символам считать частоты для словаря
MIN_LANG_SCORE = 0.9
TATOEBA_REPEAT = 3             # короткие бытовые фразы Tatoeba повторяются втрое
HELD_EVERY = 100               # каждый сотый документ FineWeb в отложенную часть
HELD_TOK = 2_000_000           # сколько слов отложенной части FineWeb хватит
SEQ, BATCH = 64, 128           # длина куска и число параллельных потоков текста
LR, WARMUP = 2e-3, 300
CKPT_MIN = 15                  # чекпойнт и замер на отложенной части каждые 15 минут
SNAPS = (0.25, 0.5, 0.75)      # промежуточные копии весов: кривая "больше учили - лучше ли"
MODELS = [                     # порядок важен: самое нужное первым
    dict(name='small', emb=128, hid=256, layers=1, hours=3.0),   # кандидат в программу
    dict(name='medium', emb=256, hid=512, layers=2, hours=4.5),  # потолок: сколько вообще даёт модель
    dict(name='tiny', emb=64, hid=128, layers=1, hours=1.5),     # самая лёгкая для программы без numpy
]
if SMOKE:
    V, FINEWEB_CHARS, FILES, VOCAB_CHARS, HELD_EVERY, HELD_TOK = 3000, 3_000_000, 1, 1_000_000, 20, 20_000
    SEQ, BATCH, CKPT_MIN, WARMUP = 32, 16, float(os.environ.get('HWLM_CKPT_MIN', 0.2)), 20
    for m, s in zip(MODELS, (40, 40, 20)):
        m['hours'] = s / 3600
NPROC = 1 if os.name == 'nt' else (os.cpu_count() or 1)
print('SMOKE' if SMOKE else 'ПОЛНЫЙ ПРОГОН', '| папка', OUT, '| процессов', NPROC)

def jdump(obj, path):
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)

def npsave(arr, path):
    tmp = path + '.tmp.npy'
    np.save(tmp, arr)
    os.replace(tmp, path)

# %% 2. Слова режутся так же, как в программе (halfword/model.py: WORD_RE, SENT_SPLIT_RE, norm)
WORD_CH = r"0-9A-Za-zÀ-ÿА-Яа-яЁё"
WORD_RE = re.compile(rf"[{WORD_CH}]+(?:[-'’][{WORD_CH}]+)*")
SENT_SPLIT_RE = re.compile(r"[.!?…\n;:]+")
MAX_WORD_LEN = 30
BOS, NUM, UNK = '<s>', '<num>', '<unk>'

def doc_words(text):
    """Документ -> слова; перед каждым предложением <s>, числа -> <num>, нижний регистр."""
    out = []
    for sent in SENT_SPLIT_RE.split(text):
        toks = [t for t in WORD_RE.findall(sent) if len(t) <= MAX_WORD_LEN]
        if toks:
            out.append(BOS)
            out.extend(NUM if t.isdigit() else t.lower() for t in toks)
    return out

def count_batch(texts):
    c = Counter()
    for t in texts:
        c.update(doc_words(t))
    return c

VOCAB = None
def encode_batch(texts):
    get = VOCAB.get
    ids = [get(w, 0) for t in texts for w in doc_words(t)]
    return np.asarray(ids, dtype=np.uint16)

def pmap(fn, batches):
    if NPROC == 1:
        for b in batches:
            yield fn(b)
    else:
        import multiprocessing as mp
        with mp.get_context('fork').Pool(NPROC) as pool:
            yield from pool.imap(fn, batches, chunksize=1)

def chunks(it, n):
    buf = []
    for x in it:
        buf.append(x)
        if len(buf) >= n:
            yield buf
            buf = []
    if buf:
        yield buf

# %% 3. Источники: Tatoeba и FineWeb-2 (только открытые корпуса)
import pyarrow.parquet as pq
from huggingface_hub import HfApi, hf_hub_download, HfFileSystem

TAT_URL = 'https://downloads.tatoeba.org/exports/per_language/rus/rus_sentences.tsv.bz2'
TAT_PATH = WORK + '/rus_sentences.tsv.bz2'

def tatoeba_lines():
    if not os.path.exists(TAT_PATH):
        urllib.request.urlretrieve(TAT_URL, TAT_PATH + '.part')
        os.replace(TAT_PATH + '.part', TAT_PATH)
    with bz2.open(TAT_PATH, 'rt', encoding='utf-8', errors='replace') as f:
        for i, ln in enumerate(f):
            if SMOKE and i >= 30_000:
                break
            yield i, ln.rstrip('\n').split('\t', 2)[-1]

FW_LIST = OUT + '/data/fineweb_files.json'
if os.path.exists(FW_LIST):
    PICK = json.load(open(FW_LIST, encoding='utf-8'))
else:
    allf = sorted(f for f in HfApi().list_repo_files('HuggingFaceFW/fineweb-2', repo_type='dataset')
                  if f.startswith('data/rus_Cyrl/train/') and f.endswith('.parquet'))
    step = max(1, len(allf) // FILES)
    PICK = [allf[min(i * step, len(allf) - 1)] for i in range(FILES)]
    jdump(PICK, FW_LIST)
print('FineWeb-2 файлов:', len(PICK))

def open_parquet(name):
    if SMOKE:   # пробный прогон читает начало файла по сети, не скачивая файл целиком
        return pq.ParquetFile(HfFileSystem().open('datasets/HuggingFaceFW/fineweb-2/' + name, 'rb'))
    p = hf_hub_download('HuggingFaceFW/fineweb-2', name, repo_type='dataset', local_dir=WORK + '/fw2')
    return pq.ParquetFile(p)

def fineweb_docs(name, budget):
    """Документы одного файла (language_score >= порога), пока не набрано budget символов."""
    got = 0
    pf = open_parquet(name)
    for batch in pf.iter_batches(batch_size=500 if SMOKE else 2000, columns=['text', 'language_score']):
        for t, s in zip(batch.column('text').to_pylist(), batch.column('language_score').to_pylist()):
            if s is not None and s >= MIN_LANG_SCORE:
                got += len(t)
                yield t
                if got >= budget:
                    return

def drop_local(name):
    p = WORK + '/fw2/' + name
    if os.path.exists(p):
        os.remove(p)

# %% 4. Словарь и перевод текстов в номера слов (по файлу, с продолжением после обрыва)
t0 = time.time()
VOCAB_F = OUT + '/vocab.tsv'
if not os.path.exists(VOCAB_F):
    cnt = Counter()
    per = FINEWEB_CHARS // len(PICK)
    left = VOCAB_CHARS
    for name in PICK:
        take = min(per, left)
        for c in pmap(count_batch, chunks(fineweb_docs(name, take), 200)):
            cnt.update(c)
        left -= take
        if left <= 0:
            break
    for c in pmap(count_batch, chunks((t for i, t in tatoeba_lines() if i % 10), 2000)):
        for w, n in c.items():
            cnt[w] += n * TATOEBA_REPEAT
    total = sum(cnt.values())
    top = [w for w, _ in cnt.most_common(V - 1)]
    cover = sum(cnt[w] for w in top) / total
    with open(VOCAB_F + '.tmp', 'w', encoding='utf-8') as f:
        f.write(UNK + '\t0\n')
        for w in top:
            f.write(w + '\t' + str(cnt[w]) + '\n')
    os.replace(VOCAB_F + '.tmp', VOCAB_F)
    jdump(dict(words_counted=total, distinct=len(cnt), vocab=V, coverage=cover), OUT + '/data/vocab_stats.json')
    print(f'словарь {V}: покрывает {cover:.2%} слов, всего слов {total:,}, разных {len(cnt):,}, {time.time()-t0:.0f} с')
    del cnt
    gc.collect()
WORDS = [ln.split('\t')[0] for ln in open(VOCAB_F, encoding='utf-8').read().splitlines()]
assert len(WORDS) <= 65535
VOCAB = {w: i for i, w in enumerate(WORDS)}
V = len(WORDS)

def shard_path(k):
    return OUT + f'/data/fw_{k:02d}.npy'

for k, name in enumerate(PICK):
    if os.path.exists(shard_path(k)):
        continue
    t1 = time.time()
    held, parts, held_n = [], [], 0
    def route():
        global held_n
        for i, t in enumerate(fineweb_docs(name, FINEWEB_CHARS // len(PICK))):
            if i % HELD_EVERY == 0 and held_n < HELD_TOK / len(PICK):
                a = encode_batch([t])
                held.append(a)
                held_n += len(a)
            else:
                yield t
    for a in pmap(encode_batch, chunks(route(), 200)):
        parts.append(a)
    npsave(np.concatenate(held) if held else np.zeros(0, np.uint16), OUT + f'/data/fwheld_{k:02d}.npy')
    arr = np.concatenate(parts)
    npsave(arr, shard_path(k))
    drop_local(name)
    print(f'файл {k + 1}/{len(PICK)}: {len(arr):,} слов, отложено {held_n:,}, {time.time()-t1:.0f} с')
    del parts, arr
    gc.collect()

if not os.path.exists(OUT + '/data/tat_held.npy'):
    tr, he = [], []
    for i, t in tatoeba_lines():
        (he if i % 10 == 0 else tr).append(t)
    npsave(encode_batch(tr), OUT + '/data/tat_train.npy')
    npsave(encode_batch(he), OUT + '/data/tat_held.npy')

# поток для обучения: куски файлов FineWeb и Tatoeba x3 вперемешку (одинаково при каждом запуске)
TRAIN_F = WORK + '/train.u16'
pieces = []
for k in range(len(PICK)):
    a = np.load(shard_path(k), mmap_mode='r')
    pieces += [(shard_path(k), s, min(s + 2_000_000, len(a))) for s in range(0, len(a), 2_000_000)]
tat = np.load(OUT + '/data/tat_train.npy', mmap_mode='r')
pieces += [(OUT + '/data/tat_train.npy', 0, len(tat))] * TATOEBA_REPEAT
random.Random(0).shuffle(pieces)
N_TRAIN = sum(e - s for _, s, e in pieces)
if not (os.path.exists(TRAIN_F) and os.path.getsize(TRAIN_F) == 2 * N_TRAIN):
    mm = np.memmap(TRAIN_F, dtype=np.uint16, mode='w+', shape=(N_TRAIN,))
    pos = 0
    for p, s, e in pieces:
        mm[pos:pos + e - s] = np.load(p, mmap_mode='r')[s:e]
        pos += e - s
    mm.flush()
    del mm
TRAIN = np.memmap(TRAIN_F, dtype=np.uint16, mode='r')
HELD_FW = np.concatenate([np.load(OUT + f'/data/fwheld_{k:02d}.npy') for k in range(len(PICK))])
HELD_TAT = np.load(OUT + '/data/tat_held.npy')
stats = dict(train_tokens=int(N_TRAIN), held_fineweb=int(len(HELD_FW)), held_tatoeba=int(len(HELD_TAT)),
             unk_train_share=float((TRAIN[:5_000_000] == 0).mean()), vocab=V)
jdump(stats, OUT + '/data/stats.json')
print('данные готовы:', stats, f'{time.time()-t0:.0f} с')

# %% 5. Модель и обучение
import torch
import torch.nn as nn
import torch.nn.functional as F

DEV = 'cuda' if torch.cuda.is_available() else 'cpu'
if DEV == 'cpu' and not SMOKE:
    raise SystemExit('Нет GPU: Среда выполнения > Сменить среду выполнения > T4 GPU, потом снова Выполнить все')
print('устройство:', DEV, torch.cuda.get_device_name(0) if DEV == 'cuda' else '')

class LM(nn.Module):
    """Слова -> GRU -> проекция в размер вектора слова -> скалярное произведение с векторами всех слов (веса общие)."""
    def __init__(self, v, emb, hid, layers):
        super().__init__()
        self.emb = nn.Embedding(v, emb)
        self.rnn = nn.GRU(emb, hid, layers, batch_first=True)
        self.proj = nn.Linear(hid, emb)
        self.bias = nn.Parameter(torch.zeros(v))
        nn.init.normal_(self.emb.weight, std=0.05)

    def forward(self, x, h=None):
        o, h = self.rnn(self.emb(x), h)
        return self.proj(o) @ self.emb.weight.t() + self.bias, h

@torch.no_grad()
def evaluate(model, arr, max_tok=None):
    """Перплексия по всем словам; доли попаданий top-1/top-10 по словам из словаря (не <unk>)."""
    model.eval()
    arr = np.asarray(arr[:max_tok] if max_tok else arr, dtype=np.int64)
    B = 32
    n = (len(arr) - 1) // B // SEQ * SEQ
    if n == 0:
        model.train()
        return {}
    x_all = torch.from_numpy(arr[:B * n].reshape(B, n))
    y_all = torch.from_numpy(arr[1:B * n + 1].reshape(B, n))
    nll = tot = hit1 = hit10 = known = 0.0
    h = None
    for p in range(0, n, SEQ):
        x, y = x_all[:, p:p + SEQ].to(DEV), y_all[:, p:p + SEQ].to(DEV)
        with torch.autocast(DEV, dtype=torch.float16, enabled=DEV == 'cuda'):
            lg, h = model(x, h)
        lg = lg.float().reshape(-1, lg.shape[-1])
        y = y.reshape(-1)
        nll += F.cross_entropy(lg, y, reduction='sum').item()
        tot += y.numel()
        m = y != 0
        top = lg[m].topk(10, dim=-1).indices
        yy = y[m][:, None]
        hit1 += (top[:, :1] == yy).sum().item()
        hit10 += (top == yy).any(-1).sum().item()
        known += m.sum().item()
    model.train()
    return dict(ppl=round(math.exp(nll / tot), 2), acc1=round(hit1 / max(known, 1), 4), acc10=round(hit10 / max(known, 1), 4))

def save_weights(model, cfg, tag, state):
    sd = {k: v.detach().half().cpu() for k, v in model.state_dict().items()}
    tmp = OUT + f'/models/{tag}.pt.tmp'
    torch.save(dict(cfg=cfg, vocab=V, state=sd, step=state['step'], tokens=state['tokens']), tmp)
    os.replace(tmp, OUT + f'/models/{tag}.pt')

def train(cfg):
    name = cfg['name']
    ck = OUT + f'/ckpt/{name}.pt'
    torch.manual_seed(0)
    model = LM(V, cfg['emb'], cfg['hid'], cfg['layers']).to(DEV)
    opt = torch.optim.AdamW(model.parameters(), lr=LR, betas=(0.9, 0.99), weight_decay=0.0)
    scaler = torch.amp.GradScaler('cuda', enabled=DEV == 'cuda')
    st = dict(step=0, secs=0.0, pos=0, epoch=0, tokens=0, snaps=[], hist=[])
    if os.path.exists(ck):
        c = torch.load(ck, map_location=DEV, weights_only=False)
        model.load_state_dict(c['model']); opt.load_state_dict(c['opt']); scaler.load_state_dict(c['scaler'])
        st = c['st']
        print(f'[{name}] продолжаю с чекпойнта: шаг {st["step"]}, {st["secs"]/3600:.2f} ч из {cfg["hours"]}')
    else:
        print(f'[{name}] новая модель, параметров {sum(p.numel() for p in model.parameters()):,}')
    budget = cfg['hours'] * 3600
    per = (len(TRAIN) - 1) // BATCH
    starts = np.arange(BATCH, dtype=np.int64)[:, None] * per
    offs = np.arange(SEQ + 1, dtype=np.int64)[None, :]
    h, run_loss, run_n = None, torch.zeros((), device=DEV), 0
    last_ck = time.time()

    def checkpoint(final=False):
        nonlocal last_ck
        ev = dict(step=st['step'], hours=round(st['secs'] / 3600, 3), tokens=st['tokens'], epoch=st['epoch'],
                  train_loss=round(run_loss.item() / max(run_n, 1), 4), words_per_sec=round(BATCH * SEQ * run_n / max(time.time() - last_ck, 1e-9)),
                  fineweb=evaluate(model, HELD_FW, None if final else 300_000),
                  tatoeba=evaluate(model, HELD_TAT, None if final else 100_000))
        st['hist'].append(ev)
        tmp = ck + '.tmp'
        torch.save(dict(model=model.state_dict(), opt=opt.state_dict(), scaler=scaler.state_dict(), st=st, cfg=cfg), tmp)
        os.replace(tmp, ck)
        jdump(dict(cfg=cfg, hist=st['hist']), OUT + f'/log_{name}.json')
        print(f'[{name}] {time.strftime("%H:%M")} шаг {st["step"]} ({ev["hours"]:.2f} ч), слов {st["tokens"]/1e6:.0f} млн, '
              f'эпоха {st["epoch"]}, {ev["words_per_sec"]} слов/с, потеря {ev["train_loss"]}, FineWeb {ev["fineweb"]}, Tatoeba {ev["tatoeba"]}', flush=True)
        last_ck = time.time()

    t_mark = time.time()
    while st['secs'] < budget:
        if st['pos'] + SEQ + 1 > per:
            st['pos'], st['epoch'], h = 0, st['epoch'] + 1, None
        b = torch.from_numpy(TRAIN[starts + st['pos'] + offs].astype(np.int64)).to(DEV, non_blocking=True)
        x, y = b[:, :-1], b[:, 1:]
        prog = st['secs'] / budget
        lr = LR * min(1.0, (st['step'] + 1) / WARMUP) * (0.05 + 0.95 * 0.5 * (1 + math.cos(math.pi * prog)))
        for g in opt.param_groups:
            g['lr'] = lr
        with torch.autocast(DEV, dtype=torch.float16, enabled=DEV == 'cuda'):
            lg, h = model(x, h)
        loss = F.cross_entropy(lg.float().reshape(-1, V), y.reshape(-1))
        opt.zero_grad(set_to_none=True)
        scaler.scale(loss).backward()
        scaler.unscale_(opt)
        nn.utils.clip_grad_norm_(model.parameters(), 1.0)
        scaler.step(opt)
        scaler.update()
        h = h.detach()
        st['pos'] += SEQ; st['step'] += 1; st['tokens'] += BATCH * SEQ
        run_loss += loss.detach(); run_n += 1   # без .item(): не ждём GPU на каждом шаге
        now = time.time()
        st['secs'] += now - t_mark
        t_mark = now
        for f in SNAPS:
            if st['secs'] / budget >= f and f not in st['snaps']:
                save_weights(model, cfg, f'{name}_{int(f * 100)}', st)
                st['snaps'].append(f)
        if now - last_ck > CKPT_MIN * 60:
            checkpoint()
            run_loss, run_n = torch.zeros((), device=DEV), 0
            t_mark = time.time()   # время замера не считаем временем обучения
    checkpoint(final=True)
    save_weights(model, cfg, name, st)
    os.remove(ck)
    print(f'[{name}] готово: {st["hist"][-1]}')

for cfg in MODELS:
    if os.path.exists(OUT + f'/models/{cfg["name"]}.pt'):
        print(f'[{cfg["name"]}] уже обучена, пропускаю')
        continue
    train(cfg)
    gc.collect()
    if DEV == 'cuda':
        torch.cuda.empty_cache()

# %% 6. Итог: архив на Диске
SOURCES = '''Halfword: языковая модель на уровне слов (T-086). Содержит веса сети и словарь, текстов нет. Получена из:
1) Tatoeba, русские предложения, CC BY 2.0 FR (https://tatoeba.org), авторы предложений указаны на tatoeba.org;
2) FineWeb-2, подмножество rus_Cyrl (HuggingFaceFW/fineweb-2), ODC-By 1.0,
   использование также подчиняется Terms of Use CommonCrawl (https://commoncrawl.org/terms-of-use).
'''
with open(OUT + '/SOURCES.txt', 'w', encoding='utf-8') as f:
    f.write(SOURCES + f'Параметры: словарь {V}, FineWeb-2 {FINEWEB_CHARS:,} символов из {len(PICK)} файлов, '
            f'language_score >= {MIN_LANG_SCORE}, Tatoeba x{TATOEBA_REPEAT}.\n')
summary = {}
for cfg in MODELS:
    lf = OUT + f'/log_{cfg["name"]}.json'
    if os.path.exists(lf):
        summary[cfg['name']] = json.load(open(lf, encoding='utf-8'))['hist'][-1]
jdump(summary, OUT + '/summary.json')
zp = OUT + '/halfword_lm_result.zip'
with zipfile.ZipFile(zp + '.tmp', 'w', zipfile.ZIP_STORED) as z:
    for fn in sorted(os.listdir(OUT + '/models')):
        if fn.endswith('.pt'):
            z.write(OUT + '/models/' + fn, 'models/' + fn)
    for fn in ('vocab.tsv', 'SOURCES.txt', 'summary.json', 'data/stats.json', 'data/vocab_stats.json', 'data/fineweb_files.json'):
        if os.path.exists(OUT + '/' + fn):
            z.write(OUT + '/' + fn, fn)
    for cfg in MODELS:
        if os.path.exists(OUT + f'/log_{cfg["name"]}.json'):
            z.write(OUT + f'/log_{cfg["name"]}.json', f'log_{cfg["name"]}.json')
os.replace(zp + '.tmp', zp)
print('ГОТОВО:', zp, f'{os.path.getsize(zp) / 2**20:.0f} МБ')
for k, v in summary.items():
    print(k, v)
