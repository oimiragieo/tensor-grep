//! Hyperflex (`arXiv:2512.07123`) SIMD-DFA fast path for CPU regex and multi-literal search.
//!
//! Architecture:
//! 1. **Byte Equivalence-Class Compression**: Partitions all 256 byte values into
//!    `num_classes <= 64` equivalence classes derived from the HIR's byte transitions so each
//!    DFA row fits compactly in L1 cache.
//! 2. **Dual Thompson-NFA -> Subset DFA**: Compiles bounded regex/multi-literal HIR trees into
//!    an *anchored* DFA (used at compile time to reject empty-matching patterns and derive exact
//!    start bytes) and an *unanchored* DFA (for strict O(n) single-pass `is_match` line/buffer
//!    evaluation).
//! 3. **SIMD Nibble-Mask Pre-filter (`SimdFirstBytePrefilter`)**: Uses `memchr`/`memchr2`/`memchr3`
//!    for <=3 start bytes and runtime-dispatched AVX2 (`vpshufb`, 32 bytes/iter) / SSSE3
//!    (`pshufb`, 16 bytes/iter) nibble-LUT masks for arbitrary start-byte sets, with a portable
//!    scalar fallback. Whenever the unanchored DFA returns to `START_STATE`, execution jumps back
//!    into the SIMD pre-filter.
//! 4. **Fail-Closed Parity (`HyperflexMatcher`)**: Unsupported HIR constructs (lookarounds,
//!    non-ASCII Unicode classes, state counts exceeding bounds) return `None` from `try_compile`
//!    and fall back transparently to `regex::bytes::Regex`. Span extraction (`find`, `find_spans`)
//!    gates on `HyperflexDfa::is_match` and delegates matching slices to `regex::bytes::Regex`,
//!    guaranteeing byte-identical leftmost-first match parity.

use regex::bytes::{Match, Regex, RegexBuilder};
use regex_syntax::hir::{Class, Hir, HirKind};
use regex_syntax::ParserBuilder;
use std::collections::{BTreeSet, HashMap, VecDeque};

/// Maximum equivalence classes supported in a Hyperflex compressed transition row.
pub const MAX_HYPERFLEX_EQ_CLASSES: usize = 64;
/// Maximum cumulative NFA states permitted before failing closed to `regex::bytes::Regex`.
pub const MAX_HYPERFLEX_NFA_STATES: usize = 4096;
/// Maximum DFA states permitted before failing closed to `regex::bytes::Regex`.
pub const MAX_HYPERFLEX_DFA_STATES: usize = 512;
/// Maximum total repetitions expanded for `{m,n}` bounds.
const MAX_HYPERFLEX_REPEAT_EXPANSION: usize = 32;

const DEAD_STATE: u16 = 0;
const START_STATE: u16 = 1;

/// Which SIMD/fast-scan strategy the Hyperflex pre-filter uses for candidate start bytes.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum HyperflexPrefilterKind {
    Memchr1,
    Memchr2,
    Memchr3,
    SimdNibbleMask,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct ByteSet256([u64; 4]);

impl ByteSet256 {
    const fn empty() -> Self {
        Self([0; 4])
    }

    const fn full() -> Self {
        Self([!0u64; 4])
    }

    #[inline]
    fn insert(&mut self, byte: u8) {
        let word = (byte >> 6) as usize;
        let bit = byte & 63;
        self.0[word] |= 1u64 << bit;
    }

    #[inline]
    fn contains(&self, byte: u8) -> bool {
        let word = (byte >> 6) as usize;
        let bit = byte & 63;
        (self.0[word] & (1u64 << bit)) != 0
    }

    fn iter(&self) -> impl Iterator<Item = u8> + '_ {
        (0u16..256).filter_map(|b| {
            let byte = b as u8;
            self.contains(byte).then_some(byte)
        })
    }

    fn count(&self) -> usize {
        self.0.iter().map(|w| w.count_ones() as usize).sum()
    }
}

#[derive(Debug, Clone)]
enum NfaState {
    Split(usize, usize),
    Step { bytes: ByteSet256, next: usize },
    Match,
}

struct NfaBuilder {
    states: Vec<NfaState>,
}

impl NfaBuilder {
    fn new() -> Self {
        Self { states: Vec::new() }
    }

    fn push(&mut self, state: NfaState) -> Option<usize> {
        if self.states.len() >= MAX_HYPERFLEX_NFA_STATES {
            return None;
        }
        let id = self.states.len();
        self.states.push(state);
        Some(id)
    }

    fn build_hir(&mut self, hir: &Hir, unicode_mode: bool) -> Option<(usize, usize)> {
        match hir.kind() {
            HirKind::Empty => {
                let s = self.push(NfaState::Match)?;
                Some((s, s))
            }
            HirKind::Literal(lit) => {
                if lit.0.is_empty() {
                    let s = self.push(NfaState::Match)?;
                    return Some((s, s));
                }
                let mut first = None;
                let mut prev_tail = None;
                for &b in lit.0.iter() {
                    let tail = self.push(NfaState::Match)?;
                    let mut bs = ByteSet256::empty();
                    bs.insert(b);
                    let head = self.push(NfaState::Step {
                        bytes: bs,
                        next: tail,
                    })?;
                    if first.is_none() {
                        first = Some(head);
                    }
                    if let Some(prev) = prev_tail {
                        self.states[prev] = NfaState::Split(head, head);
                    }
                    prev_tail = Some(tail);
                }
                Some((first?, prev_tail?))
            }
            HirKind::Class(class) => {
                let mut bs = ByteSet256::empty();
                match class {
                    Class::Bytes(bytes_cls) => {
                        for r in bytes_cls.ranges() {
                            for b in r.start()..=r.end() {
                                bs.insert(b);
                            }
                        }
                    }
                    Class::Unicode(uni_cls) => {
                        for r in uni_cls.ranges() {
                            if r.end() > '\x7f' {
                                // Non-ASCII Unicode classes can match multi-byte UTF-8 or
                                // Unicode case-folds (e.g. Kelvin sign); fail closed so
                                // `regex::bytes::Regex` handles them with exact UTF-8 semantics.
                                let _ = unicode_mode;
                                return None;
                            }
                            for b in (r.start() as u8)..=(r.end() as u8) {
                                bs.insert(b);
                            }
                        }
                    }
                }
                if bs.count() == 0 {
                    return None;
                }
                let tail = self.push(NfaState::Match)?;
                let head = self.push(NfaState::Step {
                    bytes: bs,
                    next: tail,
                })?;
                Some((head, tail))
            }
            HirKind::Look(_) => None,
            HirKind::Capture(cap) => self.build_hir(&cap.sub, unicode_mode),
            HirKind::Concat(subs) => {
                if subs.is_empty() {
                    let s = self.push(NfaState::Match)?;
                    return Some((s, s));
                }
                let mut iter = subs.iter();
                let first_sub = iter.next()?;
                let (head, mut cur_tail) = self.build_hir(first_sub, unicode_mode)?;
                for sub in iter {
                    let (sub_head, sub_tail) = self.build_hir(sub, unicode_mode)?;
                    self.states[cur_tail] = NfaState::Split(sub_head, sub_head);
                    cur_tail = sub_tail;
                }
                Some((head, cur_tail))
            }
            HirKind::Alternation(subs) => {
                if subs.is_empty() {
                    return None;
                }
                if subs.len() == 1 {
                    return self.build_hir(&subs[0], unicode_mode);
                }
                let end = self.push(NfaState::Match)?;
                let mut branch_heads = Vec::with_capacity(subs.len());
                for sub in subs {
                    let (b_head, b_tail) = self.build_hir(sub, unicode_mode)?;
                    self.states[b_tail] = NfaState::Split(end, end);
                    branch_heads.push(b_head);
                }
                let mut cur = *branch_heads.last()?;
                for &b_head in branch_heads[..branch_heads.len() - 1].iter().rev() {
                    cur = self.push(NfaState::Split(b_head, cur))?;
                }
                Some((cur, end))
            }
            HirKind::Repetition(rep) => {
                let min = rep.min as usize;
                let max = rep.max.map(|m| m as usize);
                if min > MAX_HYPERFLEX_REPEAT_EXPANSION
                    || max.is_some_and(|m| m > MAX_HYPERFLEX_REPEAT_EXPANSION)
                {
                    return None;
                }
                let mut head = None;
                let mut cur_tail = None;

                // Required `min` copies
                for _ in 0..min {
                    let (sub_head, sub_tail) = self.build_hir(&rep.sub, unicode_mode)?;
                    if head.is_none() {
                        head = Some(sub_head);
                    }
                    if let Some(prev) = cur_tail {
                        self.states[prev] = NfaState::Split(sub_head, sub_head);
                    }
                    cur_tail = Some(sub_tail);
                }

                match max {
                    None => {
                        // Tail is `sub*`
                        let (sub_head, sub_tail) = self.build_hir(&rep.sub, unicode_mode)?;
                        let after = self.push(NfaState::Match)?;
                        let split = self.push(NfaState::Split(sub_head, after))?;
                        self.states[sub_tail] = NfaState::Split(sub_head, after);
                        if let Some(prev) = cur_tail {
                            self.states[prev] = NfaState::Split(split, split);
                            Some((head?, after))
                        } else {
                            Some((split, after))
                        }
                    }
                    Some(max_val) => {
                        for _ in min..max_val {
                            let (sub_head, sub_tail) = self.build_hir(&rep.sub, unicode_mode)?;
                            let after = self.push(NfaState::Match)?;
                            let split = self.push(NfaState::Split(sub_head, after))?;
                            self.states[sub_tail] = NfaState::Split(after, after);
                            if let Some(prev) = cur_tail {
                                self.states[prev] = NfaState::Split(split, split);
                            } else {
                                head = Some(split);
                            }
                            cur_tail = Some(after);
                        }
                        match (head, cur_tail) {
                            (Some(h), Some(t)) => Some((h, t)),
                            _ => {
                                let s = self.push(NfaState::Match)?;
                                Some((s, s))
                            }
                        }
                    }
                }
            }
        }
    }

    fn epsilon_closure(&self, seeds: &[usize]) -> BTreeSet<usize> {
        let mut closure = BTreeSet::new();
        let mut stack: Vec<usize> = Vec::with_capacity(seeds.len());
        for &s in seeds {
            if closure.insert(s) {
                stack.push(s);
            }
        }
        while let Some(id) = stack.pop() {
            if let NfaState::Split(a, b) = self.states[id] {
                if closure.insert(a) {
                    stack.push(a);
                }
                if closure.insert(b) {
                    stack.push(b);
                }
            }
        }
        closure
    }
}

/// Partition all 256 byte values into equivalence classes based on NFA `Step` transitions.
fn compute_equivalence_classes(nfa: &NfaBuilder) -> Option<([u8; 256], usize, [u8; 256])> {
    let mut signatures: Vec<Vec<usize>> = vec![Vec::new(); 256];
    for (state_idx, state) in nfa.states.iter().enumerate() {
        if let NfaState::Step { bytes, .. } = state {
            for (byte_val, sig) in signatures.iter_mut().enumerate() {
                if bytes.contains(byte_val as u8) {
                    sig.push(state_idx);
                }
            }
        }
    }

    let mut eq_classes = [0u8; 256];
    let mut representatives = [0u8; 256];
    let mut sig_to_class: HashMap<Vec<usize>, u8> = HashMap::new();
    let mut num_classes = 0usize;

    for (byte_val, sig) in signatures.into_iter().enumerate() {
        if let Some(&class_id) = sig_to_class.get(&sig) {
            eq_classes[byte_val] = class_id;
        } else {
            if num_classes >= MAX_HYPERFLEX_EQ_CLASSES {
                return None;
            }
            let class_id = num_classes as u8;
            sig_to_class.insert(sig, class_id);
            eq_classes[byte_val] = class_id;
            representatives[num_classes] = byte_val as u8;
            num_classes += 1;
        }
    }

    Some((eq_classes, num_classes.max(1), representatives))
}

#[derive(Debug, Clone)]
struct CompactDfaTable {
    stride: usize,
    /// Flat row-major transition table: `transitions[state * stride + eq_class]`.
    transitions: Vec<u16>,
    accepting: Vec<bool>,
}

impl CompactDfaTable {
    #[inline(always)]
    fn next(&self, state: u16, eq_class: u8) -> u16 {
        let idx = (state as usize) * self.stride + (eq_class as usize);
        // SAFETY: `state` is always `< accepting.len()` and `eq_class < stride` by DFA construction.
        unsafe { *self.transitions.get_unchecked(idx) }
    }

    #[inline(always)]
    fn is_accepting(&self, state: u16) -> bool {
        // SAFETY: `state` is always `< accepting.len()` by DFA construction.
        unsafe { *self.accepting.get_unchecked(state as usize) }
    }
}

fn compile_subset_dfa(
    nfa: &NfaBuilder,
    start_nfa: usize,
    eq_classes: &[u8; 256],
    num_classes: usize,
    representatives: &[u8; 256],
) -> Option<CompactDfaTable> {
    let stride = num_classes.next_power_of_two();
    let mut state_map: HashMap<Vec<usize>, u16> = HashMap::new();
    let mut state_sets: Vec<Vec<usize>> = Vec::new();
    let mut transitions: Vec<u16> = Vec::new();
    let mut accepting: Vec<bool> = Vec::new();

    // State 0: explicit DEAD_STATE
    state_sets.push(Vec::new());
    accepting.push(false);
    transitions.resize(stride, DEAD_STATE);
    state_map.insert(Vec::new(), DEAD_STATE);

    // State 1: START_STATE
    let start_set: Vec<usize> = nfa.epsilon_closure(&[start_nfa]).into_iter().collect();
    let start_accepts = start_set
        .iter()
        .any(|&id| matches!(nfa.states[id], NfaState::Match));
    if start_accepts {
        // Empty-matching patterns are deferred to `regex::bytes::Regex` so start-byte prefiltering
        // stays sound and non-empty.
        return None;
    }
    state_map.insert(start_set.clone(), START_STATE);
    state_sets.push(start_set);
    accepting.push(false);
    transitions.resize(2 * stride, DEAD_STATE);

    let mut queue = VecDeque::new();
    queue.push_back(START_STATE);

    while let Some(dfa_state) = queue.pop_front() {
        let current_nfa_set = state_sets[dfa_state as usize].clone();
        for (class_idx, &rep_byte) in representatives.iter().take(num_classes).enumerate() {
            let mut move_seeds = Vec::new();
            for &nfa_id in &current_nfa_set {
                if let NfaState::Step { bytes, next } = nfa.states[nfa_id] {
                    if bytes.contains(rep_byte) {
                        move_seeds.push(next);
                    }
                }
            }

            let next_set: Vec<usize> = if move_seeds.is_empty() {
                Vec::new()
            } else {
                nfa.epsilon_closure(&move_seeds).into_iter().collect()
            };

            let target_state = if next_set.is_empty() {
                DEAD_STATE
            } else if let Some(&existing) = state_map.get(&next_set) {
                existing
            } else {
                let next_id = state_sets.len();
                if next_id >= MAX_HYPERFLEX_DFA_STATES {
                    return None;
                }
                let next_u16 = next_id as u16;
                let is_acc = next_set
                    .iter()
                    .any(|&id| matches!(nfa.states[id], NfaState::Match));
                state_map.insert(next_set.clone(), next_u16);
                state_sets.push(next_set);
                accepting.push(is_acc);
                transitions.resize((next_id + 1) * stride, DEAD_STATE);
                queue.push_back(next_u16);
                next_u16
            };

            transitions[(dfa_state as usize) * stride + class_idx] = target_state;
        }
    }

    let _ = eq_classes;
    Some(CompactDfaTable {
        stride,
        transitions,
        accepting,
    })
}

/// 256-byte exact nibble lookup tables for SIMD `pshufb` / `vpshufb` candidate pre-filtering.
///
/// Any subset `S` of bytes `[0..256)` is represented losslessly by splitting the high nibble
/// into `0..8` (`low` pair) and `8..16` (`high` pair). For any byte `b`:
/// `(lo_low[b & 0xf] & hi_low[b >> 4]) | (lo_high[b & 0xf] & hi_high[b >> 4]) != 0`
/// holds if and only if `b in S`.
// Only the x86 SIMD scan reads the nibble tables; other targets use `allowed`.
#[cfg_attr(
    not(any(target_arch = "x86", target_arch = "x86_64")),
    allow(dead_code)
)]
#[derive(Debug, Clone)]
struct NibbleLut256 {
    lo_low: [u8; 16],
    hi_low: [u8; 16],
    lo_high: [u8; 16],
    hi_high: [u8; 16],
    ascii_only: bool,
    allowed: ByteSet256,
}

impl NibbleLut256 {
    fn from_byte_set(allowed: ByteSet256) -> Self {
        let mut lo_low = [0u8; 16];
        let mut hi_low = [0u8; 16];
        let mut lo_high = [0u8; 16];
        let mut hi_high = [0u8; 16];
        let mut ascii_only = true;

        for h in 0u8..8 {
            hi_low[h as usize] = 1u8 << h;
            hi_high[(h + 8) as usize] = 1u8 << h;
        }

        for b in allowed.iter() {
            let lo = (b & 0x0f) as usize;
            let hi = b >> 4;
            if hi < 8 {
                lo_low[lo] |= 1u8 << hi;
            } else {
                ascii_only = false;
                lo_high[lo] |= 1u8 << (hi - 8);
            }
        }

        Self {
            lo_low,
            hi_low,
            lo_high,
            hi_high,
            ascii_only,
            allowed,
        }
    }

    #[inline]
    fn find_in_slice(&self, slice: &[u8]) -> Option<usize> {
        #[cfg(any(target_arch = "x86", target_arch = "x86_64"))]
        {
            if slice.len() >= 32 && std::arch::is_x86_feature_detected!("avx2") {
                // SAFETY: `is_x86_feature_detected!("avx2")` verified AVX2 support.
                return unsafe { self.find_avx2(slice) };
            }
            if slice.len() >= 16 && std::arch::is_x86_feature_detected!("ssse3") {
                // SAFETY: `is_x86_feature_detected!("ssse3")` verified SSSE3 support.
                return unsafe { self.find_ssse3(slice) };
            }
        }
        self.find_scalar(slice, 0)
    }

    #[inline]
    fn find_scalar(&self, slice: &[u8], start: usize) -> Option<usize> {
        for (idx, &b) in slice[start..].iter().enumerate() {
            if self.allowed.contains(b) {
                return Some(start + idx);
            }
        }
        None
    }

    #[cfg(any(target_arch = "x86", target_arch = "x86_64"))]
    #[target_feature(enable = "avx2")]
    unsafe fn find_avx2(&self, slice: &[u8]) -> Option<usize> {
        #[cfg(target_arch = "x86")]
        use std::arch::x86::*;
        #[cfg(target_arch = "x86_64")]
        use std::arch::x86_64::*;

        // SAFETY: AVX2 is enabled via `#[target_feature(enable = "avx2")]`, and all loads are
        // bounds-checked (`i + 32 <= slice.len()`).
        unsafe {
            let nibble_mask = _mm256_set1_epi8(0x0f);
            let zero = _mm256_setzero_si256();
            let lo_low_128 = _mm_loadu_si128(self.lo_low.as_ptr() as *const __m128i);
            let hi_low_128 = _mm_loadu_si128(self.hi_low.as_ptr() as *const __m128i);
            let lo_low = _mm256_broadcastsi128_si256(lo_low_128);
            let hi_low = _mm256_broadcastsi128_si256(hi_low_128);

            let mut i = 0usize;
            if self.ascii_only {
                while i + 32 <= slice.len() {
                    let chunk = _mm256_loadu_si256(slice.as_ptr().add(i) as *const __m256i);
                    let lo = _mm256_and_si256(chunk, nibble_mask);
                    let hi = _mm256_and_si256(_mm256_srli_epi16(chunk, 4), nibble_mask);
                    let hit = _mm256_and_si256(
                        _mm256_shuffle_epi8(lo_low, lo),
                        _mm256_shuffle_epi8(hi_low, hi),
                    );
                    let cmp_zero = _mm256_cmpeq_epi8(hit, zero);
                    let mask = (!_mm256_movemask_epi8(cmp_zero)) as u32;
                    if mask != 0 {
                        return Some(i + mask.trailing_zeros() as usize);
                    }
                    i += 32;
                }
            } else {
                let lo_high_128 = _mm_loadu_si128(self.lo_high.as_ptr() as *const __m128i);
                let hi_high_128 = _mm_loadu_si128(self.hi_high.as_ptr() as *const __m128i);
                let lo_high = _mm256_broadcastsi128_si256(lo_high_128);
                let hi_high = _mm256_broadcastsi128_si256(hi_high_128);
                while i + 32 <= slice.len() {
                    let chunk = _mm256_loadu_si256(slice.as_ptr().add(i) as *const __m256i);
                    let lo = _mm256_and_si256(chunk, nibble_mask);
                    let hi = _mm256_and_si256(_mm256_srli_epi16(chunk, 4), nibble_mask);
                    let hit_low = _mm256_and_si256(
                        _mm256_shuffle_epi8(lo_low, lo),
                        _mm256_shuffle_epi8(hi_low, hi),
                    );
                    let hit_high = _mm256_and_si256(
                        _mm256_shuffle_epi8(lo_high, lo),
                        _mm256_shuffle_epi8(hi_high, hi),
                    );
                    let hit = _mm256_or_si256(hit_low, hit_high);
                    let cmp_zero = _mm256_cmpeq_epi8(hit, zero);
                    let mask = (!_mm256_movemask_epi8(cmp_zero)) as u32;
                    if mask != 0 {
                        return Some(i + mask.trailing_zeros() as usize);
                    }
                    i += 32;
                }
            }

            self.find_scalar(slice, i)
        }
    }

    #[cfg(any(target_arch = "x86", target_arch = "x86_64"))]
    #[target_feature(enable = "ssse3")]
    unsafe fn find_ssse3(&self, slice: &[u8]) -> Option<usize> {
        #[cfg(target_arch = "x86")]
        use std::arch::x86::*;
        #[cfg(target_arch = "x86_64")]
        use std::arch::x86_64::*;

        // SAFETY: SSSE3 is enabled via `#[target_feature(enable = "ssse3")]`, and all loads are
        // bounds-checked (`i + 16 <= slice.len()`).
        unsafe {
            let nibble_mask = _mm_set1_epi8(0x0f);
            let zero = _mm_setzero_si128();
            let lo_low = _mm_loadu_si128(self.lo_low.as_ptr() as *const __m128i);
            let hi_low = _mm_loadu_si128(self.hi_low.as_ptr() as *const __m128i);
            let lo_high = _mm_loadu_si128(self.lo_high.as_ptr() as *const __m128i);
            let hi_high = _mm_loadu_si128(self.hi_high.as_ptr() as *const __m128i);

            let mut i = 0usize;
            while i + 16 <= slice.len() {
                let chunk = _mm_loadu_si128(slice.as_ptr().add(i) as *const __m128i);
                let lo = _mm_and_si128(chunk, nibble_mask);
                let hi = _mm_and_si128(_mm_srli_epi16(chunk, 4), nibble_mask);
                let hit = if self.ascii_only {
                    _mm_and_si128(_mm_shuffle_epi8(lo_low, lo), _mm_shuffle_epi8(hi_low, hi))
                } else {
                    let hit_low =
                        _mm_and_si128(_mm_shuffle_epi8(lo_low, lo), _mm_shuffle_epi8(hi_low, hi));
                    let hit_high =
                        _mm_and_si128(_mm_shuffle_epi8(lo_high, lo), _mm_shuffle_epi8(hi_high, hi));
                    _mm_or_si128(hit_low, hit_high)
                };
                let cmp_zero = _mm_cmpeq_epi8(hit, zero);
                let mask = ((!_mm_movemask_epi8(cmp_zero)) & 0xffff) as u32;
                if mask != 0 {
                    return Some(i + mask.trailing_zeros() as usize);
                }
                i += 16;
            }

            self.find_scalar(slice, i)
        }
    }
}

#[derive(Debug, Clone)]
enum SimdStartPrefilter {
    Memchr1(u8),
    Memchr2(u8, u8),
    Memchr3(u8, u8, u8),
    Nibble(Box<NibbleLut256>),
}

impl SimdStartPrefilter {
    fn from_byte_set(allowed: ByteSet256) -> Option<Self> {
        let bytes: Vec<u8> = allowed.iter().collect();
        match bytes.as_slice() {
            [] => None,
            [b0] => Some(Self::Memchr1(*b0)),
            [b0, b1] => Some(Self::Memchr2(*b0, *b1)),
            [b0, b1, b2] => Some(Self::Memchr3(*b0, *b1, *b2)),
            _ => Some(Self::Nibble(Box::new(NibbleLut256::from_byte_set(allowed)))),
        }
    }

    fn kind(&self) -> HyperflexPrefilterKind {
        match self {
            Self::Memchr1(_) => HyperflexPrefilterKind::Memchr1,
            Self::Memchr2(_, _) => HyperflexPrefilterKind::Memchr2,
            Self::Memchr3(_, _, _) => HyperflexPrefilterKind::Memchr3,
            Self::Nibble(_) => HyperflexPrefilterKind::SimdNibbleMask,
        }
    }

    #[inline]
    fn find_next(&self, haystack: &[u8], from: usize) -> Option<usize> {
        let slice = haystack.get(from..)?;
        let rel = match self {
            Self::Memchr1(b0) => memchr::memchr(*b0, slice)?,
            Self::Memchr2(b0, b1) => memchr::memchr2(*b0, *b1, slice)?,
            Self::Memchr3(b0, b1, b2) => memchr::memchr3(*b0, *b1, *b2, slice)?,
            Self::Nibble(lut) => lut.find_in_slice(slice)?,
        };
        Some(from + rel)
    }
}

/// Hyperflex compressed-alphabet SIMD-DFA compiled from a bounded regex or multi-literal query.
#[derive(Debug, Clone)]
pub struct HyperflexDfa {
    eq_classes: [u8; 256],
    num_classes: usize,
    prefilter: SimdStartPrefilter,
    unanchored: CompactDfaTable,
    anchored_state_count: usize,
}

impl HyperflexDfa {
    /// Compile a pattern using standard `regex::bytes::Regex` Unicode-default semantics.
    ///
    /// Returns `None` if the pattern uses unsupported features (lookarounds, non-ASCII Unicode
    /// classes, empty match, or exceeds the NFA/DFA state or equivalence-class limits).
    pub fn try_compile(pattern: &str, case_insensitive: bool) -> Option<Self> {
        Self::try_compile_with_mode(pattern, case_insensitive, true)
    }

    /// Compile a pattern in ASCII byte mode (`unicode = false`).
    pub fn try_compile_bytes(pattern: &str, case_insensitive: bool) -> Option<Self> {
        Self::try_compile_with_mode(pattern, case_insensitive, false)
    }

    /// Compile a multi-literal alternation (`p0|p1|...`) directly.
    pub fn try_compile_literals(literals: &[&str], case_insensitive: bool) -> Option<Self> {
        if literals.is_empty() || literals.iter().any(|lit| lit.is_empty()) {
            return None;
        }
        let escaped = literals
            .iter()
            .map(|lit| regex::escape(lit))
            .collect::<Vec<_>>()
            .join("|");
        Self::try_compile_with_mode(&escaped, case_insensitive, true)
    }

    fn try_compile_with_mode(
        pattern: &str,
        case_insensitive: bool,
        unicode_mode: bool,
    ) -> Option<Self> {
        let hir = ParserBuilder::new()
            .utf8(false)
            .unicode(unicode_mode)
            .case_insensitive(case_insensitive)
            .build()
            .parse(pattern)
            .ok()?;

        let mut nfa = NfaBuilder::new();
        let (start_nfa, _end_nfa) = nfa.build_hir(&hir, unicode_mode)?;
        let (eq_classes, num_classes, representatives) = compute_equivalence_classes(&nfa)?;
        let anchored =
            compile_subset_dfa(&nfa, start_nfa, &eq_classes, num_classes, &representatives)?;
        let anchored_state_count = anchored.accepting.len();
        let unanchored_start = nfa.push(NfaState::Match)?;
        let loop_step = nfa.push(NfaState::Step {
            bytes: ByteSet256::full(),
            next: unanchored_start,
        })?;
        nfa.states[unanchored_start] = NfaState::Split(start_nfa, loop_step);
        let unanchored = compile_subset_dfa(
            &nfa,
            unanchored_start,
            &eq_classes,
            num_classes,
            &representatives,
        )?;

        let mut start_bytes = ByteSet256::empty();
        for byte_val in 0u16..256 {
            let b = byte_val as u8;
            let cls = eq_classes[b as usize];
            if anchored.next(START_STATE, cls) != DEAD_STATE {
                start_bytes.insert(b);
            }
        }
        let prefilter = SimdStartPrefilter::from_byte_set(start_bytes)?;

        Some(Self {
            eq_classes,
            num_classes,
            prefilter,
            unanchored,
            anchored_state_count,
        })
    }

    /// Number of compressed byte equivalence classes (`1..=64`).
    pub fn num_equivalence_classes(&self) -> usize {
        self.num_classes
    }

    /// Number of states in the unanchored evaluation DFA.
    pub fn unanchored_state_count(&self) -> usize {
        self.unanchored.accepting.len()
    }

    /// Number of states in the anchored compile-time verification DFA.
    pub fn anchored_state_count(&self) -> usize {
        self.anchored_state_count
    }

    /// Which SIMD/memchr pre-filter strategy is active.
    pub fn prefilter_kind(&self) -> HyperflexPrefilterKind {
        self.prefilter.kind()
    }

    /// Fast O(n) SIMD-prefiltered unanchored `is_match` check.
    ///
    /// Whenever the unanchored DFA drops back to `START_STATE`, execution jumps immediately
    /// back into the SIMD pre-filter, avoiding scalar byte-by-byte scanning over non-matching
    /// stretches while guaranteeing every byte is examined at most once.
    #[inline]
    pub fn is_match(&self, haystack: &[u8]) -> bool {
        let mut pos = 0usize;
        while let Some(candidate) = self.prefilter.find_next(haystack, pos) {
            let mut state = self
                .unanchored
                .next(START_STATE, self.eq_classes[haystack[candidate] as usize]);
            if self.unanchored.is_accepting(state) {
                return true;
            }
            let mut idx = candidate + 1;
            while state != START_STATE && state != DEAD_STATE && idx < haystack.len() {
                let cls = self.eq_classes[haystack[idx] as usize];
                state = self.unanchored.next(state, cls);
                if self.unanchored.is_accepting(state) {
                    return true;
                }
                idx += 1;
            }
            pos = idx;
        }
        false
    }
}

/// CPU matcher combining Hyperflex SIMD-DFA fast evaluation with `regex::bytes::Regex`
/// fail-closed fallback, guaranteeing byte-identical match parity across all inputs.
#[derive(Debug, Clone)]
pub struct HyperflexMatcher {
    dfa: Option<HyperflexDfa>,
    regex: Regex,
}

impl HyperflexMatcher {
    /// Build a [`HyperflexMatcher`] from an already-compiled `regex::bytes::Regex` and source
    /// pattern flags.
    pub fn from_regex(pattern: &str, ignore_case: bool, fixed_strings: bool, regex: Regex) -> Self {
        let dfa = if fixed_strings {
            HyperflexDfa::try_compile_literals(&[pattern], ignore_case)
        } else {
            HyperflexDfa::try_compile(pattern, ignore_case)
        };
        Self { dfa, regex }
    }

    /// Build a [`HyperflexMatcher`] directly from a pattern string.
    pub fn new(
        pattern: &str,
        ignore_case: bool,
        fixed_strings: bool,
    ) -> Result<Self, regex::Error> {
        let source = if fixed_strings {
            regex::escape(pattern)
        } else {
            pattern.to_string()
        };
        let regex = RegexBuilder::new(&source)
            .case_insensitive(ignore_case)
            .build()?;
        Ok(Self::from_regex(pattern, ignore_case, fixed_strings, regex))
    }

    /// Build a multi-literal alternation matcher (`p0|p1|...`) with Hyperflex SIMD-DFA.
    pub fn from_literals(literals: &[&str], ignore_case: bool) -> Result<Self, regex::Error> {
        let source = literals
            .iter()
            .map(|lit| regex::escape(lit))
            .collect::<Vec<_>>()
            .join("|");
        let regex = RegexBuilder::new(&source)
            .case_insensitive(ignore_case)
            .build()?;
        let dfa = HyperflexDfa::try_compile_literals(literals, ignore_case);
        Ok(Self { dfa, regex })
    }

    /// Returns `true` when the Hyperflex SIMD-DFA fast path is active for this query.
    pub fn uses_hyperflex_dfa(&self) -> bool {
        self.dfa.is_some()
    }

    /// Access the underlying `HyperflexDfa` if active.
    pub fn dfa(&self) -> Option<&HyperflexDfa> {
        self.dfa.as_ref()
    }

    /// Access the fallback/reference `regex::bytes::Regex`.
    pub fn fallback_regex(&self) -> &Regex {
        &self.regex
    }

    /// Return whether `haystack` matches anywhere. Uses Hyperflex SIMD-DFA when active.
    #[inline]
    pub fn is_match(&self, haystack: &[u8]) -> bool {
        match &self.dfa {
            Some(dfa) => dfa.is_match(haystack),
            None => self.regex.is_match(haystack),
        }
    }

    /// Return all non-overlapping leftmost-first match byte spans `(start, end)`.
    ///
    /// Gates non-matching slices with the Hyperflex SIMD-DFA and delegates span extraction on
    /// matching slices to `regex::bytes::Regex` for exact leftmost-first parity.
    pub fn find_spans(&self, haystack: &[u8]) -> Vec<(usize, usize)> {
        if let Some(dfa) = &self.dfa {
            if !dfa.is_match(haystack) {
                return Vec::new();
            }
        }
        self.regex
            .find_iter(haystack)
            .map(|m| (m.start(), m.end()))
            .collect()
    }

    /// Return the first match using `regex::bytes::Match` parity semantics.
    pub fn find<'h>(&self, haystack: &'h [u8]) -> Option<Match<'h>> {
        if let Some(dfa) = &self.dfa {
            if !dfa.is_match(haystack) {
                return None;
            }
        }
        self.regex.find(haystack)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Instant;

    #[test]
    fn hyperflex_dfa_literal_and_multi_literal_parity() {
        let patterns = [
            "ERROR|WARN|FATAL",
            "panic!",
            "timeout_ms",
            "alpha|beta|gamma",
        ];
        let corpus = "\
INFO normal boot\n\
ERROR disk full\n\
WARN retry 1\n\
FATAL kernel panic!\n\
timeout_ms=42 alpha beta gamma\n\
plain line without matches\n";

        for pat in patterns {
            let matcher = HyperflexMatcher::new(pat, false, false).expect("valid pattern");
            assert!(
                matcher.uses_hyperflex_dfa(),
                "expected Hyperflex DFA to compile `{pat}`"
            );
            let re = matcher.fallback_regex();
            for line in corpus.split('\n') {
                assert_eq!(
                    matcher.is_match(line.as_bytes()),
                    re.is_match(line.as_bytes()),
                    "line parity mismatch for `{pat}` on `{line}`"
                );
                let expected_spans: Vec<(usize, usize)> = re
                    .find_iter(line.as_bytes())
                    .map(|m| (m.start(), m.end()))
                    .collect();
                assert_eq!(
                    matcher.find_spans(line.as_bytes()),
                    expected_spans,
                    "span parity mismatch for `{pat}` on `{line}`"
                );
            }
        }
    }

    #[test]
    fn hyperflex_dfa_char_classes_and_repetitions_parity() {
        let patterns = [
            "err_[0-9]{2,4}",
            "[A-Z]+_[a-z]+",
            "id=[0-9]+",
            "(foo|bar)[0-9]?baz",
            "req-[a-f0-9]{4,8}",
        ];
        let lines = [
            "ok id=0 id=12345",
            "err_0 err_12 err_9999 err_12345",
            "FOO_bar BAZ_qux a_b",
            "foobaz foo1baz barbaz bar9baz baz",
            "req-deadbeef req-123 req-cafe0001",
            "no match here at all with lots of filler bytes 0123456789",
        ];

        for pat in patterns {
            let matcher = HyperflexMatcher::new(pat, false, false).expect("valid pattern");
            assert!(matcher.uses_hyperflex_dfa(), "expected DFA for `{pat}`");
            let re = matcher.fallback_regex();
            for line in lines {
                assert_eq!(
                    matcher.is_match(line.as_bytes()),
                    re.is_match(line.as_bytes()),
                    "is_match mismatch for `{pat}` on `{line}`"
                );
                let expected_spans: Vec<(usize, usize)> = re
                    .find_iter(line.as_bytes())
                    .map(|m| (m.start(), m.end()))
                    .collect();
                assert_eq!(
                    matcher.find_spans(line.as_bytes()),
                    expected_spans,
                    "span mismatch for `{pat}` on `{line}`"
                );
            }
        }
    }

    #[test]
    fn hyperflex_dfa_case_insensitive_ascii_and_unicode_guard() {
        // Digits + symbols + non-k/s letters stay strictly ASCII-only even in unicode case-insensitive mode.
        let ci_ascii = HyperflexMatcher::new("ERR_[0-9]+|WARN", true, false).expect("valid ci");
        assert!(ci_ascii.uses_hyperflex_dfa());
        for line in ["err_42", "ERR_7", "warn", "WaRn", "info"] {
            assert_eq!(
                ci_ascii.is_match(line.as_bytes()),
                ci_ascii.fallback_regex().is_match(line.as_bytes())
            );
        }

        // `k` with unicode=true case_insensitive=true expands to U+212A (Kelvin sign), so
        // HyperflexDfa fails closed to regex::bytes::Regex rather than silently missing `K`.
        let kelvin = HyperflexMatcher::new("ok", true, false).expect("valid kelvin");
        assert!(!kelvin.uses_hyperflex_dfa());
        assert!(kelvin.is_match("o\u{212a}".as_bytes()));
    }

    #[test]
    fn hyperflex_simd_prefilter_avx2_ssse3_scalar_parity() {
        // Construct >3 ASCII start bytes AND >0x80 non-ASCII start bytes to cover all LUT paths
        // across every buffer alignment and tail length (0..=96).
        let mut ascii_set = ByteSet256::empty();
        for b in [b'A', b'E', b'F', b'W', b'z', b'9'] {
            ascii_set.insert(b);
        }
        let ascii_lut = NibbleLut256::from_byte_set(ascii_set);
        assert!(ascii_lut.ascii_only);

        let mut mixed_set = ascii_set;
        mixed_set.insert(0xc3);
        mixed_set.insert(0xff);
        let mixed_lut = NibbleLut256::from_byte_set(mixed_set);
        assert!(!mixed_lut.ascii_only);

        for len in 0..=96 {
            let mut buf = vec![b'.'; len];
            for pos in [0usize, 15, 16, 31, 32, 63, 64, len.saturating_sub(1)] {
                if pos < len {
                    buf[pos] = if pos % 2 == 0 { b'E' } else { 0xff };
                    assert_eq!(
                        ascii_lut.find_in_slice(&buf),
                        ascii_lut.find_scalar(&buf, 0),
                        "ascii_lut mismatch at len={len} pos={pos}"
                    );
                    assert_eq!(
                        mixed_lut.find_in_slice(&buf),
                        mixed_lut.find_scalar(&buf, 0),
                        "mixed_lut mismatch at len={len} pos={pos}"
                    );
                    buf[pos] = b'.';
                }
            }
            assert_eq!(ascii_lut.find_in_slice(&buf), None);
            assert_eq!(mixed_lut.find_in_slice(&buf), None);
        }
    }

    #[test]
    fn hyperflex_matcher_leftmost_first_ambiguous_alternation_parity() {
        // `a|ab` must return `"a"` (0..1), NOT greedy `"ab"` (0..2), matching regex::bytes::Regex.
        let matcher = HyperflexMatcher::new("a|ab", false, false).expect("valid");
        assert!(matcher.uses_hyperflex_dfa());
        assert_eq!(matcher.find_spans(b"ab"), vec![(0, 1)]);

        // `a+(ab)?` on `aaab` must consume all three `a`s in `a+` (span `(0, 3)`), NOT `(0, 4)`.
        let backtrack_span = HyperflexMatcher::new("a+(ab)?", false, false).expect("valid");
        assert!(backtrack_span.uses_hyperflex_dfa());
        let expected_aaab: Vec<(usize, usize)> = backtrack_span
            .fallback_regex()
            .find_iter(b"aaab")
            .map(|m| (m.start(), m.end()))
            .collect();
        assert_eq!(expected_aaab, vec![(0, 3)]);
        assert_eq!(backtrack_span.find_spans(b"aaab"), expected_aaab);
        assert_eq!(
            backtrack_span.find(b"aaab").map(|m| (m.start(), m.end())),
            Some((0, 3))
        );
        assert_eq!(
            backtrack_span.find_spans(b"zz aaab aaabab"),
            backtrack_span
                .fallback_regex()
                .find_iter(b"zz aaab aaabab")
                .map(|m| (m.start(), m.end()))
                .collect::<Vec<_>>()
        );

        // Lazy repetition must also preserve exact leftmost-first spans.
        let lazy = HyperflexMatcher::new("a+?", false, false).expect("valid lazy");
        assert_eq!(lazy.find_spans(b"aaa"), vec![(0, 1), (1, 2), (2, 3)]);

        // Anchors fail closed cleanly and still match via fallback regex.
        let anchored = HyperflexMatcher::new("^ERROR$", false, false).expect("valid anchor");
        assert!(!anchored.uses_hyperflex_dfa());
        assert!(anchored.is_match(b"ERROR"));
        assert!(!anchored.is_match(b"XERROR"));
    }

    #[test]
    fn hyperflex_dfa_nullable_expressions_parity() {
        let patterns = [
            "",
            "a*",
            "a?",
            "(a|)",
            "a{0,3}",
            "a?b",
            "(a|)b",
            "(foo|)?bar",
        ];
        let inputs: [&[u8]; 7] = [b"", b"b", b"ab", b"aaab", b"bar", b"foobar", b"xyz"];

        for pat in patterns {
            let matcher = HyperflexMatcher::new(pat, false, false).expect("valid nullable pattern");
            let re = matcher.fallback_regex();
            for input in inputs {
                assert_eq!(
                    matcher.is_match(input),
                    re.is_match(input),
                    "nullable is_match parity mismatch for `{pat}` on {:?}",
                    input
                );
                assert_eq!(
                    matcher.find(input).map(|m| (m.start(), m.end())),
                    re.find(input).map(|m| (m.start(), m.end())),
                    "nullable find parity mismatch for `{pat}` on {:?}",
                    input
                );
                let expected_spans: Vec<(usize, usize)> =
                    re.find_iter(input).map(|m| (m.start(), m.end())).collect();
                assert_eq!(
                    matcher.find_spans(input),
                    expected_spans,
                    "nullable span parity mismatch for `{pat}` on {:?}",
                    input
                );
            }
        }
    }

    #[test]
    fn hyperflex_dfa_invalid_utf8_bytes_across_modes_parity() {
        let inputs: [&[u8]; 5] = [
            b"",
            b"normal ascii line",
            b"\xff\xfeERROR\x80",
            b"ok\xc3\x28\xff\xfeok",
            b"a\xff\xfe\x80a\nb",
        ];

        for (pat, ignore_case) in [
            ("ERROR", false),
            ("error", true),
            ("(?-u)[\\x80-\\xff]+", false),
        ] {
            let matcher = HyperflexMatcher::new(pat, ignore_case, false).expect("valid pattern");
            let re = matcher.fallback_regex();
            for input in inputs {
                assert_eq!(matcher.is_match(input), re.is_match(input));
                assert_eq!(
                    matcher.find_spans(input),
                    re.find_iter(input)
                        .map(|m| (m.start(), m.end()))
                        .collect::<Vec<_>>()
                );
            }
        }

        // Byte mode (`unicode = false`): non-ASCII bytes match `.` and negated ASCII classes.
        for pat in ["[^a]+", "a.b", "[\\x80-\\xff]+"] {
            let dfa = HyperflexDfa::try_compile_bytes(pat, false).expect("byte-mode DFA");
            let re = RegexBuilder::new(pat)
                .unicode(false)
                .build()
                .expect("byte-mode regex");
            for input in inputs {
                assert_eq!(
                    dfa.is_match(input),
                    re.is_match(input),
                    "byte-mode is_match mismatch for `{pat}` on {:?}",
                    input
                );
            }
        }
    }

    #[test]
    fn hyperflex_simd_prefilter_unaligned_offsets_0_to_64() {
        let mut ascii_set = ByteSet256::empty();
        for b in [b'A', b'E', b'F', b'W', b'z', b'9'] {
            ascii_set.insert(b);
        }
        let ascii_lut = NibbleLut256::from_byte_set(ascii_set);
        let mut mixed_set = ascii_set;
        mixed_set.insert(0xc3);
        mixed_set.insert(0xff);
        let mixed_lut = NibbleLut256::from_byte_set(mixed_set);

        let matcher = HyperflexMatcher::new("ERR|WARN|FATAL|PANIC", false, false).expect("valid");
        assert!(matcher.uses_hyperflex_dfa());

        let mut base = [b'.'; 192];
        base[110] = b'W';
        base[111] = b'A';
        base[112] = b'R';
        base[113] = b'N';
        base[150] = 0xff;

        for offset in 0..64 {
            let slice = &base[offset..];
            assert_eq!(
                ascii_lut.find_in_slice(slice),
                ascii_lut.find_scalar(slice, 0),
                "ascii_lut unaligned mismatch at offset={offset}"
            );
            assert_eq!(
                mixed_lut.find_in_slice(slice),
                mixed_lut.find_scalar(slice, 0),
                "mixed_lut unaligned mismatch at offset={offset}"
            );
            assert_eq!(
                matcher.is_match(slice),
                matcher.fallback_regex().is_match(slice),
                "matcher unaligned is_match mismatch at offset={offset}"
            );
            assert_eq!(
                matcher.find_spans(slice),
                matcher
                    .fallback_regex()
                    .find_iter(slice)
                    .map(|m| (m.start(), m.end()))
                    .collect::<Vec<_>>(),
                "matcher unaligned span mismatch at offset={offset}"
            );
        }
    }

    #[test]
    fn hyperflex_nfa_state_cap_falls_back_cleanly_without_oom() {
        // Direct NfaBuilder cap check at MAX_HYPERFLEX_NFA_STATES.
        let mut builder = NfaBuilder::new();
        for _ in 0..MAX_HYPERFLEX_NFA_STATES {
            assert!(builder.push(NfaState::Match).is_some());
        }
        assert!(builder.push(NfaState::Match).is_none());

        // Nested bounded repetitions exceeding MAX_HYPERFLEX_NFA_STATES (4096) and/or DFA cap
        // abort compilation before equivalence-class/DFA construction and match regex identically.
        for pat in ["a{16}{16}{16}", "a{10}{10}{10}", "(a|b){12}{12}{12}"] {
            let matcher = HyperflexMatcher::new(pat, false, false).expect("valid regex");
            assert!(
                !matcher.uses_hyperflex_dfa(),
                "expected `{pat}` to fall back cleanly instead of compiling Hyperflex DFA"
            );
            assert!(!matcher.is_match(b"aaa"));
            assert_eq!(
                matcher.is_match(b"aaa"),
                matcher.fallback_regex().is_match(b"aaa")
            );
            let enough = vec![b'a'; 4096];
            assert_eq!(
                matcher.is_match(&enough),
                matcher.fallback_regex().is_match(&enough)
            );
            assert_eq!(
                matcher.find_spans(&enough),
                matcher
                    .fallback_regex()
                    .find_iter(&enough)
                    .map(|m| (m.start(), m.end()))
                    .collect::<Vec<_>>()
            );
        }
    }

    #[test]
    fn hyperflex_dfa_prevents_quadratic_backtracking_on_repeated_prefixes() {
        let matcher = HyperflexMatcher::new("a+b", false, false).expect("valid");
        assert!(matcher.uses_hyperflex_dfa());
        let no_match = vec![b'a'; 200_000];
        assert!(!matcher.is_match(&no_match));
        let mut with_match = vec![b'a'; 200_000];
        with_match.push(b'b');
        assert!(matcher.is_match(&with_match));
    }

    #[test]
    fn hyperflex_benchmark_throughput_sanity() {
        let pattern = "ERROR_[0-9]{3}|WARN_[A-Z]{2}|FATAL_PANIC";
        let matcher = HyperflexMatcher::new(pattern, false, false).expect("valid");
        assert!(matcher.uses_hyperflex_dfa());
        assert_eq!(
            matcher.dfa().unwrap().prefilter_kind(),
            HyperflexPrefilterKind::Memchr3
        );

        let block = "2026-11-28 INFO steady state service heartbeat ok\n".repeat(40)
            + "2026-11-28 ERROR_503 upstream timeout\n";
        let corpus = block.repeat(200).into_bytes();

        let started = Instant::now();
        let mut matched_lines = 0usize;
        for line in corpus.split(|&b| b == b'\n') {
            if matcher.is_match(line) {
                matched_lines += 1;
            }
        }
        let elapsed_ns = started.elapsed().as_nanos();
        assert_eq!(matched_lines, 200);
        assert!(elapsed_ns > 0);
    }

    #[test]
    fn hyperflex_cpu_backend_search_and_count_parity() {
        let dir = tempfile::tempdir().expect("tempdir");
        let log_path = dir.path().join("events.log");
        std::fs::write(
            &log_path,
            "INFO boot\nERROR_404 not found\nWARN_IO retry\ninfo lowercase\nerr_07\n",
        )
        .expect("write fixture");
        let path_str = log_path.to_str().expect("utf8 path");
        let backend = crate::backend_cpu::CpuBackend::new();

        let matches = backend
            .search(
                "ERROR_[0-9]{3}|WARN_[A-Z]{2}",
                path_str,
                false,
                false,
                false,
            )
            .expect("cpu search");
        assert_eq!(
            matches,
            vec![
                (2, "ERROR_404 not found".to_string()),
                (3, "WARN_IO retry".to_string()),
            ]
        );
        let count = backend
            .count_matches(
                "ERROR_[0-9]{3}|WARN_[A-Z]{2}",
                path_str,
                false,
                false,
                false,
            )
            .expect("cpu count");
        assert_eq!(count, 2);
    }
}
