//! Halfword (T-086, T-122): оценка слов-кандидатов маленькой языковой моделью на уровне слов (GRU).
//! Python загружает библиотеку через ctypes (halfword/lm.py). Слова режет Python, сюда приходят готовые слова.
//!
//! Файл весов (tools/export_lm.py), всё little-endian:
//!   b"HWL1", u32 V, u32 E, u32 H, u32 vocab_bytes, vocab (слова через '\n', номер = строка),
//!   f16: emb[V*E], w_ih[3H*E], w_hh[3H*H], b_ih[3H], b_hh[3H], proj[E*H], proj_b[E], bias[V]
//! GRU как в PyTorch: строки весов в порядке r, z, n.

use half::f16;
use half::slice::HalfFloatSliceExt;
use std::collections::HashMap;

pub struct Model {
    v: usize,
    e: usize,
    h: usize,
    vocab: HashMap<Vec<u8>, u32>,
    emb: Vec<f16>,
    w_ih: Vec<f32>,
    w_hh: Vec<f32>,
    b_ih: Vec<f32>,
    b_hh: Vec<f32>,
    proj: Vec<f32>,
    proj_b: Vec<f32>,
    bias: Vec<f32>,
    // кэш: слова контекста и состояние после каждого из них
    ctx: Vec<u32>,
    states: Vec<Vec<f32>>,
    out: Vec<f32>,       // proj(h) последнего слова
    logz: Option<(usize, f32)>,   // (строк, нормировка softmax) для текущего контекста, считается по запросу
    row: Vec<f32>,
}

#[inline]
fn dot_plain(a: &[f32], b: &[f32]) -> f32 {
    let mut acc = [0f32; 8];
    let n = a.len() / 8 * 8;
    let mut i = 0;
    while i < n {
        for k in 0..8 {
            acc[k] += a[i + k] * b[i + k];
        }
        i += 8;
    }
    let mut s = acc.iter().sum::<f32>();
    for j in n..a.len() {
        s += a[j] * b[j];
    }
    s
}

#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx2,fma")]
unsafe fn dot_avx(a: &[f32], b: &[f32]) -> f32 {
    use std::arch::x86_64::*;
    let n = a.len() / 16 * 16;
    let mut s0 = _mm256_setzero_ps();
    let mut s1 = _mm256_setzero_ps();
    let pa = a.as_ptr();
    let pb = b.as_ptr();
    let mut i = 0;
    while i < n {
        s0 = _mm256_fmadd_ps(_mm256_loadu_ps(pa.add(i)), _mm256_loadu_ps(pb.add(i)), s0);
        s1 = _mm256_fmadd_ps(_mm256_loadu_ps(pa.add(i + 8)), _mm256_loadu_ps(pb.add(i + 8)), s1);
        i += 16;
    }
    let s = _mm256_add_ps(s0, s1);
    let mut t = [0f32; 8];
    _mm256_storeu_ps(t.as_mut_ptr(), s);
    let mut r = t.iter().sum::<f32>();
    for j in n..a.len() {
        r += a[j] * b[j];
    }
    r
}

/// Логиты всего словаря: lg[i] = emb[i]·o + bias[i]; emb в f16, преобразование прямо в регистрах (F16C).
#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "avx2,fma,f16c")]
unsafe fn all_logits_avx(emb: &[f16], e: usize, o: &[f32], bias: &[f32], lg: &mut [f32]) {
    use std::arch::x86_64::*;
    let pe = emb.as_ptr() as *const u16;
    let po = o.as_ptr();
    let nb = e / 8;
    for i in 0..lg.len() {
        let row = pe.add(i * e);
        let mut s0 = _mm256_setzero_ps();
        let mut s1 = _mm256_setzero_ps();
        let mut b = 0;
        while b + 1 < nb {
            let x0 = _mm256_cvtph_ps(_mm_loadu_si128(row.add(b * 8) as *const __m128i));
            let x1 = _mm256_cvtph_ps(_mm_loadu_si128(row.add(b * 8 + 8) as *const __m128i));
            s0 = _mm256_fmadd_ps(x0, _mm256_loadu_ps(po.add(b * 8)), s0);
            s1 = _mm256_fmadd_ps(x1, _mm256_loadu_ps(po.add(b * 8 + 8)), s1);
            b += 2;
        }
        if b < nb {
            let x0 = _mm256_cvtph_ps(_mm_loadu_si128(row.add(b * 8) as *const __m128i));
            s0 = _mm256_fmadd_ps(x0, _mm256_loadu_ps(po.add(b * 8)), s0);
        }
        let s = _mm256_add_ps(s0, s1);
        let mut t = [0f32; 8];
        _mm256_storeu_ps(t.as_mut_ptr(), s);
        let mut r = t.iter().sum::<f32>();
        for j in nb * 8..e {
            r += (*emb.get_unchecked(i * e + j)).to_f32() * o[j];
        }
        lg[i] = r + bias[i];
    }
}

static mut HAS_AVX: Option<bool> = None;

#[inline]
fn dot(a: &[f32], b: &[f32]) -> f32 {
    #[cfg(target_arch = "x86_64")]
    unsafe {
        let has = match HAS_AVX {
            Some(x) => x,
            None => {
                let x = is_x86_feature_detected!("avx2") && is_x86_feature_detected!("fma");
                HAS_AVX = Some(x);
                x
            }
        };
        if has {
            return dot_avx(a, b);
        }
    }
    dot_plain(a, b)
}

fn sigmoid(x: f32) -> f32 {
    1.0 / (1.0 + (-x).exp())
}

impl Model {
    fn parse(buf: &[u8]) -> Option<Model> {
        if buf.len() < 20 || &buf[0..4] != b"HWL1" {
            return None;
        }
        let u = |o: usize| u32::from_le_bytes([buf[o], buf[o + 1], buf[o + 2], buf[o + 3]]) as usize;
        let (v, e, h, vb) = (u(4), u(8), u(12), u(16));
        let mut pos = 20;
        let vtext = buf.get(pos..pos + vb)?;
        pos += vb;
        let mut vocab = HashMap::with_capacity(v);
        for (i, w) in vtext.split(|&c| c == b'\n').enumerate() {
            if i < v {
                vocab.entry(w.to_vec()).or_insert(i as u32);
            }
        }
        let mut take = |n: usize| -> Option<Vec<f16>> {
            let b = buf.get(pos..pos + 2 * n)?;
            pos += 2 * n;
            Some(b.chunks_exact(2).map(|c| f16::from_le_bytes([c[0], c[1]])).collect())
        };
        let f = |x: Vec<f16>| x.iter().map(|y| y.to_f32()).collect::<Vec<f32>>();
        let emb = take(v * e)?;
        let w_ih = f(take(3 * h * e)?);
        let w_hh = f(take(3 * h * h)?);
        let b_ih = f(take(3 * h)?);
        let b_hh = f(take(3 * h)?);
        let proj = f(take(e * h)?);
        let proj_b = f(take(e)?);
        let bias = f(take(v)?);
        if pos != buf.len() {
            return None;
        }
        Some(Model {
            v, e, h, vocab, emb, w_ih, w_hh, b_ih, b_hh, proj, proj_b, bias,
            ctx: Vec::new(), states: Vec::new(), out: vec![0.0; e], logz: None, row: vec![0.0; e],
        })
    }

    fn step(&mut self, prev: &[f32], id: u32) -> Vec<f32> {
        let (e, h) = (self.e, self.h);
        let x = &mut self.row;
        self.emb[id as usize * e..(id as usize + 1) * e].convert_to_f32_slice(x);
        let mut gi = vec![0f32; 3 * h];
        let mut gh = vec![0f32; 3 * h];
        for r in 0..3 * h {
            gi[r] = dot(&self.w_ih[r * e..(r + 1) * e], x) + self.b_ih[r];
            gh[r] = dot(&self.w_hh[r * h..(r + 1) * h], prev) + self.b_hh[r];
        }
        let mut nh = vec![0f32; h];
        for k in 0..h {
            let r = sigmoid(gi[k] + gh[k]);
            let z = sigmoid(gi[h + k] + gh[h + k]);
            let n = (gi[2 * h + k] + r * gh[2 * h + k]).tanh();
            nh[k] = (1.0 - z) * n + z * prev[k];
        }
        nh
    }

    /// Поставить контекст (номера слов): общий префикс с прошлым берётся из кэша.
    fn set_ctx(&mut self, ids: &[u32]) {
        let mut keep = 0;
        while keep < ids.len() && keep < self.ctx.len() && ids[keep] == self.ctx[keep] {
            keep += 1;
        }
        if keep == ids.len() && keep == self.ctx.len() {
            return;
        }
        self.ctx.truncate(keep);
        self.states.truncate(keep);
        for &id in &ids[keep..] {
            let prev = match self.states.last() {
                Some(s) => s.clone(),
                None => vec![0f32; self.h],
            };
            let nh = self.step(&prev, id);
            self.ctx.push(id);
            self.states.push(nh);
        }
        let hlast = match self.states.last() {
            Some(s) => s.clone(),
            None => vec![0f32; self.h],
        };
        for k in 0..self.e {
            self.out[k] = dot(&self.proj[k * self.h..(k + 1) * self.h], &hlast) + self.proj_b[k];
        }
        self.logz = None;
    }

    fn logit(&mut self, id: u32) -> f32 {
        let e = self.e;
        self.emb[id as usize * e..(id as usize + 1) * e].convert_to_f32_slice(&mut self.row);
        dot(&self.row, &self.out) + self.bias[id as usize]
    }

    /// Нормировка softmax по первым rows словам словаря (словарь отсортирован по частоте; rows = V — точная).
    fn logz(&mut self, rows: usize) -> f32 {
        let rows = rows.min(self.v);
        if let Some((r, z)) = self.logz {
            if r == rows {
                return z;
            }
        }
        let e = self.e;
        let mut lg = vec![0f32; rows];
        let mut mx = f32::NEG_INFINITY;
        #[allow(unused_mut)]
        let mut done = false;
        #[cfg(target_arch = "x86_64")]
        unsafe {
            if is_x86_feature_detected!("avx2") && is_x86_feature_detected!("fma") && is_x86_feature_detected!("f16c") {
                all_logits_avx(&self.emb[..rows * e], e, &self.out, &self.bias, &mut lg);
                done = true;
            }
        }
        if !done {
            const CH: usize = 1024;
            let mut blk = vec![0f32; CH * e];
            let mut i0 = 0;
            while i0 < rows {
                let n = CH.min(rows - i0);
                self.emb[i0 * e..(i0 + n) * e].convert_to_f32_slice(&mut blk[..n * e]);
                for j in 0..n {
                    lg[i0 + j] = dot_plain(&blk[j * e..(j + 1) * e], &self.out) + self.bias[i0 + j];
                }
                i0 += n;
            }
        }
        for &l in lg.iter() {
            if l > mx {
                mx = l;
            }
        }
        let s: f32 = lg.iter().map(|l| (l - mx).exp()).sum();
        let z = mx + s.ln();
        self.logz = Some((rows, z));
        z
    }
}

fn words(p: *const u8, n: usize) -> Vec<&'static [u8]> {
    if p.is_null() || n == 0 {
        return Vec::new();
    }
    let s: &'static [u8] = unsafe { std::slice::from_raw_parts(p, n) };
    s.split(|&c| c == b'\n').collect()
}

/// Загрузить модель из файла. Путь в UTF-8. null — ошибка.
#[no_mangle]
pub extern "C" fn hwlm_load(path: *const u8, len: usize) -> *mut Model {
    if path.is_null() {
        return std::ptr::null_mut();
    }
    let p = unsafe { std::slice::from_raw_parts(path, len) };
    let p = match std::str::from_utf8(p) {
        Ok(s) => s,
        Err(_) => return std::ptr::null_mut(),
    };
    match std::fs::read(p).ok().and_then(|b| Model::parse(&b)) {
        Some(m) => Box::into_raw(Box::new(m)),
        None => std::ptr::null_mut(),
    }
}

#[no_mangle]
pub extern "C" fn hwlm_free(m: *mut Model) {
    if !m.is_null() {
        unsafe { drop(Box::from_raw(m)) };
    }
}

#[no_mangle]
pub extern "C" fn hwlm_vocab_size(m: *const Model) -> u32 {
    if m.is_null() { 0 } else { unsafe { (*m).v as u32 } }
}

/// Оценка кандидатов. ctx и cands — слова через '\n' (UTF-8, уже в нижнем регистре, <s> и <num> как в обучении).
/// out[i] — логит кандидата минус нормировка по первым norm словам словаря (0 — без нормировки); не из словаря: NaN.
/// Возвращает число кандидатов или -1.
#[no_mangle]
pub extern "C" fn hwlm_score(m: *mut Model, ctx: *const u8, ctx_len: usize, cands: *const u8, cands_len: usize,
                             norm: i32, out: *mut f32, out_len: usize) -> i32 {
    if m.is_null() || out.is_null() {
        return -1;
    }
    let m = unsafe { &mut *m };
    let ids: Vec<u32> = words(ctx, ctx_len).iter().map(|w| *m.vocab.get(*w).unwrap_or(&0)).collect();
    m.set_ctx(&ids);
    let cw = words(cands, cands_len);
    if cw.len() > out_len {
        return -1;
    }
    let z = if norm > 0 { m.logz(norm as usize) } else { 0.0 };
    let o = unsafe { std::slice::from_raw_parts_mut(out, out_len) };
    for (i, w) in cw.iter().enumerate() {
        o[i] = match m.vocab.get(*w) {
            Some(&id) if id != 0 => m.logit(id) - z,
            _ => f32::NAN,
        };
    }
    cw.len() as i32
}


// ---------- деревья решающей модели (T-122): то же, что rerank_trees.py, но без интерпретатора ----------
// Узел i: если x[feat[i]] <= thr[i] — идём в left[i], иначе в right[i]; ребёнок < 0 — лист val[-c-1].
// Порядок суммирования листьев тот же, что в сгенерированном коде на Python, числа f64: результат совпадает.

pub struct Trees {
    feat: Vec<u32>,
    thr: Vec<f64>,
    left: Vec<i32>,
    right: Vec<i32>,
    val: Vec<f64>,
    roots: Vec<i32>,
    ncol: usize,
}

impl Trees {
    fn score(&self, x: &[f64]) -> f64 {
        let mut s = 0.0;
        for &r in &self.roots {
            let mut n = r;
            while n >= 0 {
                let i = n as usize;
                n = if x[self.feat[i] as usize] <= self.thr[i] { self.left[i] } else { self.right[i] };
            }
            s += self.val[(-n - 1) as usize];
        }
        s
    }
}

#[no_mangle]
pub extern "C" fn hwlm_trees_new(n_int: usize, feat: *const u32, thr: *const f64, left: *const i32, right: *const i32,
                                 n_leaf: usize, val: *const f64, n_trees: usize, roots: *const i32, ncol: usize) -> *mut Trees {
    if feat.is_null() || thr.is_null() || left.is_null() || right.is_null() || val.is_null() || roots.is_null() {
        return std::ptr::null_mut();
    }
    let t = unsafe {
        Trees {
            feat: std::slice::from_raw_parts(feat, n_int).to_vec(),
            thr: std::slice::from_raw_parts(thr, n_int).to_vec(),
            left: std::slice::from_raw_parts(left, n_int).to_vec(),
            right: std::slice::from_raw_parts(right, n_int).to_vec(),
            val: std::slice::from_raw_parts(val, n_leaf).to_vec(),
            roots: std::slice::from_raw_parts(roots, n_trees).to_vec(),
            ncol,
        }
    };
    // проверка ссылок: признак в пределах ncol, дети в пределах массивов, без циклов (дети только вперёд)
    for i in 0..n_int {
        if t.feat[i] as usize >= ncol {
            return std::ptr::null_mut();
        }
        for &c in &[t.left[i], t.right[i]] {
            if (c >= 0 && (c as usize >= n_int || c as usize <= i)) || (c < 0 && (-c - 1) as usize >= n_leaf) {
                return std::ptr::null_mut();
            }
        }
    }
    for &r in &t.roots {
        if (r >= 0 && r as usize >= n_int) || (r < 0 && (-r - 1) as usize >= n_leaf) {
            return std::ptr::null_mut();
        }
    }
    Box::into_raw(Box::new(t))
}

#[no_mangle]
pub extern "C" fn hwlm_trees_free(t: *mut Trees) {
    if !t.is_null() {
        unsafe { drop(Box::from_raw(t)) };
    }
}

/// Оценки rows вариантов: x — rows строк по ncol чисел подряд, out — rows логитов. 0 — ок, -1 — ошибка.
#[no_mangle]
pub extern "C" fn hwlm_trees_score(t: *const Trees, x: *const f64, rows: usize, ncol: usize, out: *mut f64) -> i32 {
    if t.is_null() || x.is_null() || out.is_null() {
        return -1;
    }
    let t = unsafe { &*t };
    if ncol != t.ncol {
        return -1;
    }
    let xs = unsafe { std::slice::from_raw_parts(x, rows * ncol) };
    let o = unsafe { std::slice::from_raw_parts_mut(out, rows) };
    for r in 0..rows {
        o[r] = t.score(&xs[r * ncol..(r + 1) * ncol]);
    }
    0
}
