use crate::{
    eval::{file, material, rank, sign, value},
    resources::{child, env_bool, env_int, uci, Resources},
};
use rand::{seq::SliceRandom, Rng};
use shakmaty::{
    zobrist::{Zobrist64, ZobristHash},
    Chess, EnPassantMode, Move, Position, Role, Square,
};
use std::{
    collections::HashMap,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    },
    time::{Duration, Instant},
};
const INF: i32 = 1_000_000;
const MATE: i32 = 100_000;
const MAXPLY: usize = 64;
/// Zobrist keys are already random, so they need no further hashing.
#[derive(Default, Clone, Copy)]
pub struct KeyHasher(u64);
impl std::hash::Hasher for KeyHasher {
    fn finish(&self) -> u64 {
        self.0
    }
    fn write(&mut self, _: &[u8]) {
        unreachable!("only u64 keys")
    }
    fn write_u64(&mut self, k: u64) {
        self.0 = k;
    }
}
pub type Repetitions = HashMap<u64, u16, std::hash::BuildHasherDefault<KeyHasher>>;
/// Index for "no previous move" in the follow-up history.
const NO_PT: usize = 768;
fn piece_to(p: &Chess, m: Move) -> usize {
    let side = if p.turn().is_white() { 0 } else { 6 };
    (side + crate::eval::idx(m.role())) * 64 + u32::from(m.to()) as usize
}
pub fn key(p: &Chess) -> u64 {
    p.zobrist_hash::<Zobrist64>(EnPassantMode::Legal).0
}
fn rep_inc(r: &mut Repetitions, k: u64) {
    *r.entry(k).or_default() += 1;
}
fn rep_dec(r: &mut Repetitions, k: u64) {
    if let Some(n) = r.get_mut(&k) {
        *n -= 1;
        if *n == 0 {
            r.remove(&k);
        }
    }
}
fn count(r: &Repetitions, k: u64) -> u16 {
    *r.get(&k).unwrap_or(&0)
}
fn piece_value(role: Role) -> i32 {
    if role == Role::King {
        20_000
    } else {
        value(role)
    }
}
fn promotion_gain(m: Move) -> i32 {
    m.promotion().map(|r| value(r) - 100).unwrap_or(0)
}
// Exchange sequence with x-rays updated as attackers leave their squares.
pub fn see(p: &Chess, m: Move) -> i32 {
    if !m.is_capture() && m.promotion().is_none() {
        return 0;
    }
    let Some(from) = m.from() else {
        return 0;
    };
    let target = m.to();
    let b = p.board();
    let mut occ = b.occupied();
    occ.discard(from);
    if m.is_en_passant() {
        let sq = Square::from_coords(target.file(), from.rank());
        occ.discard(sq);
    }
    let mut gain = [0; 32];
    gain[0] = m.capture().map(piece_value).unwrap_or(0) + promotion_gain(m);
    let mut on_target = piece_value(m.promotion().unwrap_or(m.role()));
    let mut d = 0;
    let mut side = !p.turn();
    loop {
        let attackers = b.attacks_to(target, side, occ) & occ;
        let mut a = None;
        for role in [
            Role::Pawn,
            Role::Knight,
            Role::Bishop,
            Role::Rook,
            Role::Queen,
            Role::King,
        ] {
            if let Some(s) = (attackers & b.by_piece(role.of(side))).first() {
                a = Some((s, role));
                break;
            }
        }
        let Some((sq, role)) = a else {
            break;
        };
        if d >= 30 {
            break;
        }
        d += 1;
        gain[d] = on_target - gain[d - 1];
        occ.discard(sq);
        on_target = piece_value(role);
        side = !side;
    }
    while d > 0 {
        gain[d - 1] = -(-gain[d - 1]).max(gain[d]);
        d -= 1;
    }
    gain[0]
}
fn pawn_storm(p: &Chess, m: Move, depth: i32) -> i32 {
    if depth < 2 || m.role() != Role::Pawn || m.is_capture() || m.promotion().is_some() {
        return 0;
    }
    let Some(k) = p.board().king_of(!p.turn()) else {
        return 0;
    };
    match (file(k) - file(m.to())).abs() + (rank(k) - rank(m.to())).abs() {
        0 | 1 => 650_000,
        2 => 350_000,
        _ => 0,
    }
}
fn deflection(p: &Chess, m: Move, depth: i32) -> i32 {
    if depth < 3 || m.role() != Role::Pawn || m.is_capture() || m.promotion().is_some() {
        return 0;
    }
    let (f, r) = (file(m.to()), rank(m.to()));
    if !(2..=5).contains(&f) || (p.turn().is_white() && r < 4) || (p.turn().is_black() && r > 3) {
        return 0;
    }
    let q = child(p, m);
    let mut best = 0;
    for reply in q
        .legal_moves()
        .into_iter()
        .filter(|r| r.is_capture() && r.role() == Role::Pawn && r.to() == m.to())
    {
        let z = child(&q, reply);
        for cap in z
            .legal_moves()
            .into_iter()
            .filter(|c| c.is_capture() && c.role() != Role::King)
        {
            best = best.max(see(&z, cap));
        }
    }
    if best >= 150 {
        300_000 + best.min(1200) * 300
    } else {
        0
    }
}
fn comfortable(p: &Chess) -> bool {
    !p.is_check()
        && p.board()
            .king_of(p.turn())
            .map(|k| {
                rank(k) == if p.turn().is_white() { 0 } else { 7 } && (file(k) <= 2 || file(k) >= 5)
            })
            .unwrap_or(false)
}
fn capture_bonus(p: &Chess, m: Move, bal: i32, s: i32) -> i32 {
    if m.is_en_passant() || !m.is_capture() || bal < 200 || !comfortable(p) {
        return 0;
    }
    let victim = m.capture().unwrap();
    let v = value(victim);
    let a = value(m.role());
    let mut bonus = 0;
    if victim == Role::Queen && m.role() == Role::Queen && s >= 0 {
        bonus += 220_000;
    }
    if bal >= 600 && v >= 200 && a >= 200 && v >= a {
        bonus += 20_000
            + if v >= 900 {
                40_000
            } else if v >= 500 {
                25_000
            } else {
                10_000
            }
            + s.max(0).saturating_mul(50).min(30_000);
    }
    if bal >= 450 && p.board().occupied().count() == 6 {
        let c = child(p, m);
        let mover = p.turn();
        if !c.has_insufficient_material(mover) {
            bonus += 340_000;
        }
    }
    bonus
}
fn trade_offer(p: &Chess, m: Move, bal: i32) -> i32 {
    if bal < 600
        || !comfortable(p)
        || m.is_capture()
        || m.is_castle()
        || m.promotion().is_some()
        || value(m.role()) < 200
    {
        return 0;
    }
    let q = child(p, m);
    let mut best = 0;
    for r in q
        .legal_moves()
        .into_iter()
        .filter(|x| x.is_capture() && x.to() == m.to() && value(x.role()) + 50 >= value(m.role()))
    {
        let z = child(&q, r);
        if let Some(s) = z
            .legal_moves()
            .into_iter()
            .filter(|x| x.is_capture() && x.to() == m.to())
            .map(|x| see(&z, x))
            .max()
        {
            if s >= -50 {
                let a = value(r.role());
                best = best.max(
                    12000
                        + if a >= 900 {
                            35000
                        } else if a >= 500 {
                            20000
                        } else {
                            8000
                        }
                        + s.max(0).saturating_mul(40).min(15000),
                );
            }
        }
    }
    best
}
#[derive(Clone, Copy)]
enum Flag {
    Exact,
    Lower,
    Upper,
}
#[derive(Clone, Copy)]
struct Entry {
    key: u64,
    depth: i32,
    score: i32,
    eval: i32,
    flag: Flag,
    best: Option<Move>,
    age: u8,
}
const NO_EVAL: i32 = i32::MIN;
const TB_WIN: i32 = 20_000;
fn encode_score(s: i32, ply: usize) -> i32 {
    if s > MATE - 1000 {
        s + ply as i32
    } else if s < -MATE + 1000 {
        s - ply as i32
    } else {
        s
    }
}
fn decode_score(s: i32, ply: usize) -> i32 {
    if s > MATE - 1000 {
        s - ply as i32
    } else if s < -MATE + 1000 {
        s + ply as i32
    } else {
        s
    }
}
pub struct Limits {
    /// Hard limit: the search is aborted here.
    pub time: Option<Duration>,
    /// Target for clock games: no new iteration starts beyond it.
    pub soft: Option<Duration>,
    pub depth: i32,
    pub nodes: Option<u64>,
    pub infinite: bool,
    pub searchmoves: Vec<Move>,
}
pub struct Control {
    pub stop: Arc<AtomicBool>,
    pub ponder: Arc<AtomicBool>,
}
impl Control {
    pub fn stopped(&self) -> bool {
        self.stop.load(Ordering::Relaxed)
    }
}
pub struct Engine {
    pub resources: Resources,
    tt: Vec<Option<Entry>>,
    lmr: Vec<i32>,
    /// Counts searches, so results from older moves are replaced first.
    age: u8,
    /// How well quiet moves worked: by squares, and as a follow-up to an earlier
    /// move. Kept between the moves of one game.
    history: Box<[[[i32; 64]; 64]; 2]>,
    cont: Vec<i16>,
}
impl Engine {
    pub fn new() -> Self {
        Self {
            resources: Resources::new(),
            tt: vec![None; 1 << 21],
            age: 0,
            history: Box::new([[[0; 64]; 64]; 2]),
            cont: vec![0; 769 * 768],
            lmr: (0..64 * 64)
                .map(|i| {
                    let (d, n) = ((i / 64).max(1) as f64, (i % 64).max(1) as f64);
                    (0.75 + d.ln() * n.ln() / 2.25) as i32
                })
                .collect(),
        }
    }
    pub fn clear(&mut self) {
        self.tt.fill(None);
        self.forget();
    }
    fn forget(&mut self) {
        self.history = Box::new([[[0; 64]; 64]; 2]);
        self.cont.fill(0);
    }
    pub fn search(
        &mut self,
        p: &Chess,
        history: Repetitions,
        level: u8,
        limits: Limits,
        ctl: &Control,
    ) -> Option<Move> {
        let all: Vec<_> = p
            .legal_moves()
            .into_iter()
            .filter(|m| limits.searchmoves.is_empty() || limits.searchmoves.contains(m))
            .collect();
        if all.is_empty() {
            return None;
        }
        let mut moves = all.clone();
        if level == 1 {
            return moves.choose(&mut rand::thread_rng()).copied();
        }
        if moves.len() == 1 {
            return Some(moves[0]);
        }
        let start = Instant::now();
        let pondering = ctl.ponder.load(Ordering::Relaxed);
        let mut rep = history;
        rep.entry(key(p)).or_insert(1);
        // Suppress direct draw by repetition when materially ahead, if alternatives exist.
        if material(p) * sign(p.turn()) >= env_int("V4_ROOT_REP_AVOID_MIN_CP", 200) {
            let keep: Vec<_> = moves
                .iter()
                .copied()
                .filter(|m| count(&rep, key(&child(p, *m))) < 2)
                .collect();
            if !keep.is_empty() {
                moves = keep;
            }
        }
        if level != 9 && !pondering {
            if let Some(m) = self.resources.book_move(p, &moves) {
                println!("info string opening book");
                return Some(m);
            }
            if let Some(m) = self.resources.experience(p, &moves) {
                println!("info string experience book");
                return Some(m);
            }
            if let Some(m) = self.resources.conversion(p, &moves) {
                println!("info string endgame_tb {}", uci(m));
                return Some(m);
            }
            if env_bool("V4_SYZYGY_FORCE", true) {
                if let Some(m) = self.resources.tablebase(p, &moves) {
                    println!("info string syzygy best {}", uci(m));
                    return Some(m);
                }
            } else {
                let tb = self.resources.tablebase_candidates(p, &moves);
                if !tb.is_empty() {
                    println!("info string syzygy tie n={}", tb.len());
                    moves = tb;
                }
                if moves.len() == 1 {
                    return Some(moves[0]);
                }
            }
        }
        if !pondering && env_bool("V4_MATE_MODE", false) {
            let budget = limits
                .time
                .map(|x| x.mul_f64(0.35).min(Duration::from_millis(2500)))
                .unwrap_or(Duration::from_millis(300));
            if let Some(m) = prove_root_mate(p, &moves, &mut rep, start + budget, ctl) {
                println!("info string mate-mode {}", uci(m));
                return Some(m);
            }
        }
        let nnue = !matches!(level, 2 | 5 | 6);
        self.resources.prepare_nnue(nnue);
        println!(
            "info string {}",
            if nnue {
                self.resources.nnue_status()
            } else {
                "sf_nnue=disabled by level"
            }
        );
        let mut rng = rand::thread_rng();
        let second = matches!(level, 2 | 3) || (level == 7 && rng.gen_bool(0.10));
        let mut maxdepth = limits.depth.clamp(1, 63);
        if matches!(level, 4 | 5) {
            maxdepth = maxdepth.min(3);
        }
        if level == 8 && rng.gen_bool(0.5) {
            maxdepth = 1;
        }
        let in_line = nnue && self.resources.line_root(p);
        // Copies of a position that are already on the board before the search.
        let mut played = rep.clone();
        rep_dec(&mut played, key(p));
        self.age = self.age.wrapping_add(1);
        self.history
            .iter_mut()
            .flatten()
            .flatten()
            .for_each(|h| *h /= 2);
        let mut s = Search {
            engine: self,
            iteration: 0,
            moved: [NO_PT; MAXPLY + 1],
            excluded: [None; MAXPLY + 1],
            rep,
            played,
            ctl,
            limits,
            deadline: None,
            start,
            nodes: 0,
            nnue,
            in_line,
            use_tb: level != 9,
            contempt_cap: env_int("V4_DRAW_CONTEMPT_CAP", 50).max(0),
            contempt_div: env_int("V4_DRAW_CONTEMPT_DIV", 20).max(1),
            killers: [[None; 2]; MAXPLY + 1],
            evals: [NO_EVAL; MAXPLY + 1],
            partial: None,
        };
        if !pondering {
            s.deadline = s.limits.time.map(|t| start + t);
        } else {
            s.update_deadline();
        }
        // Always retain a legal fallback, even when stop arrives before depth 1 finishes.
        let mut initial: Vec<_> = moves
            .iter()
            .map(|&m| {
                (
                    -s.engine.resources.eval(&child(p, m), nnue, false)
                        + capture_bonus(p, m, material(p) * sign(p.turn()), see(p, m)) / 6000,
                    m,
                )
            })
            .collect();
        initial.sort_by_key(|x| std::cmp::Reverse(x.0));
        let mut chosen = initial[0].1;
        let mut previous = 0;
        let mut stable = 0;
        for d in 1..=maxdepth {
            if s.timed_out() {
                break;
            }
            s.iteration = d;
            let result = if second {
                s.root_exact(p, &moves, d)
            } else {
                let asp = d >= 5;
                let mut window = if asp { 18 } else { 50 };
                let (mut lo, mut hi) = (previous - window, previous + window);
                loop {
                    let a = if d == 1 {
                        -INF
                    } else {
                        if asp {
                            lo.max(-INF)
                        } else {
                            (previous - window).max(-INF)
                        }
                    };
                    let b = if d == 1 {
                        INF
                    } else {
                        if asp {
                            hi.min(INF)
                        } else {
                            (previous + window).min(INF)
                        }
                    };
                    match s.root(p, &moves, d, a, b, chosen) {
                        Ok((sc, _m)) if (sc <= a && a > -INF) || (sc >= b && b < INF) => {
                            if asp {
                                window *= 3;
                                if sc <= a {
                                    hi = (a + b) / 2;
                                    lo = sc - window;
                                } else {
                                    hi = sc + window;
                                    chosen = _m;
                                }
                                if window > 1500 {
                                    lo = -INF;
                                    hi = INF;
                                }
                            } else {
                                window = (window * 4).min(INF * 2);
                            }
                            continue;
                        }
                        Ok((sc, m)) => break Ok((sc, m)),
                        Err(()) => break Err(()),
                    }
                }
            };
            let Ok((score, m)) = result else {
                // A better move already proven in the unfinished iteration is kept.
                if let Some(m) = s.partial.filter(|_| !second) {
                    chosen = m;
                }
                break;
            };
            let dropped = d > 4 && score < previous - 30;
            let old = chosen;
            chosen = m;
            if old == chosen && (score - previous).abs() <= 15 {
                stable += 1;
            } else {
                stable = 0;
            }
            previous = score;
            let ms = s.start.elapsed().as_millis().max(1);
            let score_str = if score.abs() >= MATE - 1000 {
                format!("mate {}", score.signum() * ((MATE - score.abs() + 1) / 2))
            } else {
                format!("cp {score}")
            };
            println!(
                "info depth {d} score {score_str} nodes {} nps {} time {ms} pv {}",
                s.nodes,
                s.nodes as u128 * 1000 / ms,
                uci(chosen)
            );
            if score.abs() >= MATE - 1000 && !second {
                break;
            }
            if let Some(soft) = s.limits.soft {
                if !s.limits.infinite && !s.ctl.ponder.load(Ordering::Relaxed) && d >= 4 {
                    // Settled move: stop early. Changed move or falling score: use more.
                    let f = if dropped || old != chosen {
                        1.3
                    } else if stable >= 4 {
                        0.4
                    } else if stable >= 2 {
                        0.55
                    } else {
                        0.75
                    };
                    if s.start.elapsed() >= soft.mul_f64(f) {
                        break;
                    }
                }
            }
        }
        Some(chosen)
    }
}
struct Search<'a> {
    engine: &'a mut Engine,
    rep: Repetitions,
    played: Repetitions,
    ctl: &'a Control,
    limits: Limits,
    deadline: Option<Instant>,
    start: Instant,
    nodes: u64,
    nnue: bool,
    in_line: bool,
    use_tb: bool,
    contempt_cap: i32,
    contempt_div: i32,
    killers: [[Option<Move>; 2]; MAXPLY + 1],
    iteration: i32,
    moved: [usize; MAXPLY + 1],
    excluded: [Option<Move>; MAXPLY + 1],
    evals: [i32; MAXPLY + 1],
    partial: Option<Move>,
}
fn squares(m: Move) -> (usize, usize) {
    let from = m.from().unwrap_or(m.to());
    (u32::from(from) as usize, u32::from(m.to()) as usize)
}
fn has_pieces(p: &Chess) -> bool {
    let b = p.board();
    !(b.by_color(p.turn()) & !(b.by_role(Role::Pawn) | b.by_role(Role::King))).is_empty()
}
impl Search<'_> {
    fn update_deadline(&mut self) {
        if self.deadline.is_none() && !self.ctl.ponder.load(Ordering::Relaxed) {
            if let Some(t) = self.limits.time {
                self.deadline = Some(Instant::now() + t);
            }
        }
    }
    fn timed_out(&mut self) -> bool {
        self.update_deadline();
        self.ctl.stopped()
            || self.deadline.is_some_and(|x| Instant::now() >= x)
            || self.limits.nodes.is_some_and(|x| self.nodes >= x)
    }
    fn visit(&mut self) -> Result<(), ()> {
        self.nodes += 1;
        if self.ctl.stopped()
            || self.limits.nodes.is_some_and(|x| self.nodes >= x)
            || ((self.nodes & 63) == 0 && self.timed_out())
        {
            Err(())
        } else {
            Ok(())
        }
    }
    fn eval(&self, p: &Chess) -> i32 {
        self.engine.resources.eval(p, self.nnue, self.in_line)
    }
    /// Play `m`, keeping repetition counts and the NNUE line in step.
    fn make(&mut self, p: &Chess, m: Move) -> (Chess, u64) {
        let q = child(p, m);
        let k = key(&q);
        rep_inc(&mut self.rep, k);
        if self.in_line {
            self.engine.resources.line_push(m);
        }
        (q, k)
    }
    fn unmake(&mut self, k: u64) {
        rep_dec(&mut self.rep, k);
        if self.in_line {
            self.engine.resources.line_pop();
        }
    }
    fn draw_score(&self, p: &Chess) -> i32 {
        let bal = material(p) * sign(p.turn());
        -bal.signum() * (bal.abs() / self.contempt_div).min(self.contempt_cap)
    }
    /// Threefold, or a second visit inside the search itself.
    fn repeated(&self, k: u64) -> bool {
        let n = count(&self.rep, k);
        n >= 3 || (n >= 2 && n - count(&self.played, k).min(n) >= 2)
    }
    fn is_draw(&self, p: &Chess, k: u64) -> bool {
        self.repeated(k)
            || p.is_insufficient_material()
            || (p.halfmoves() >= 100 && !(p.is_check() && p.legal_moves().is_empty()))
    }
    fn tt_key(&self, p: &Chess, k: u64) -> u64 {
        // Near the fifty-move limit scores depend on the clock; the hand-written
        // evaluation also has opening terms that depend on the move number.
        let clock = if p.halfmoves() >= 70 {
            p.halfmoves() as u64
        } else {
            0
        };
        let opening = if self.nnue {
            0
        } else {
            p.fullmoves().get().min(11) as u64
        };
        k ^ clock.wrapping_mul(0x9e3779b97f4a7c15) ^ opening.wrapping_mul(0xa0761d6478bd642f)
    }
    fn tt_get(&self, k: u64) -> Option<Entry> {
        let t = &self.engine.tt;
        let i = k as usize & (t.len() - 1) & !3;
        t[i..i + 4].iter().flatten().find(|e| e.key == k).copied()
    }
    fn tt_put(&mut self, mut e: Entry) {
        let age = self.engine.age;
        e.age = age;
        let base = e.key as usize & (self.engine.tt.len() - 1) & !3;
        let t = &self.engine.tt[base..base + 4];
        // Same position, else the slot worth least: shallow or from an older move.
        let slot = t
            .iter()
            .position(|o| o.is_some_and(|o| o.key == e.key))
            .or_else(|| {
                (0..4).min_by_key(|&j| {
                    t[j].map_or(i32::MIN, |o| o.depth - 6 * age.wrapping_sub(o.age) as i32)
                })
            })
            .unwrap_or(0);
        let i = base + slot;
        if self.engine.tt[i].is_none_or(|old| {
            old.key != e.key || matches!(e.flag, Flag::Exact) || e.depth + 2 >= old.depth
        }) {
            self.engine.tt[i] = Some(e);
        }
    }
    fn cont_index(&self, p: &Chess, m: Move, ply: usize, back: usize) -> Option<usize> {
        if ply < back {
            return None;
        }
        Some(self.moved[ply - back] * 768 + piece_to(p, m))
    }
    fn quiet_history(&self, p: &Chess, m: Move, ply: usize) -> i32 {
        let (f, t) = squares(m);
        let mut h = self.engine.history[p.turn().is_white() as usize][f][t];
        for back in [1, 2] {
            if let Some(i) = self.cont_index(p, m, ply, back) {
                h += self.engine.cont[i] as i32;
            }
        }
        h
    }
    fn learn(&mut self, p: &Chess, m: Move, bonus: i32, ply: usize) {
        let (f, t) = squares(m);
        let h = &mut self.engine.history[p.turn().is_white() as usize][f][t];
        *h += bonus - *h * bonus.abs() / 16_384;
        for back in [1, 2] {
            if let Some(i) = self.cont_index(p, m, ply, back) {
                let h = &mut self.engine.cont[i];
                *h += (bonus - *h as i32 * bonus.abs() / 16_384) as i16;
            }
        }
    }
    fn order(
        &self,
        p: &Chess,
        moves: impl IntoIterator<Item = Move>,
        depth: i32,
        ply: usize,
        tt: Option<Move>,
    ) -> Vec<(i32, Move)> {
        let bal = material(p) * sign(p.turn());
        let mut sorted: Vec<_> = moves
            .into_iter()
            .map(|m| {
                let v = if Some(m) == tt {
                    10_000_000
                } else if m.is_capture() || m.promotion().is_some() {
                    let s = see(p, m);
                    if s >= 0 {
                        5_000_000 + s * 16 + capture_bonus(p, m, bal, s)
                    } else {
                        -1_000_000 + s
                    }
                } else {
                    let storm = pawn_storm(p, m, depth);
                    let defl = deflection(p, m, depth);
                    let offer = if depth >= 3 {
                        trade_offer(p, m, bal)
                    } else {
                        0
                    };
                    if defl > 0 {
                        4_900_000 + defl.min(95_000)
                    } else if storm > 0 {
                        4_200_000 + storm
                    } else if offer > 0 {
                        4_150_000 + offer.min(90_000)
                    } else if self.killers[ply][0] == Some(m) {
                        4_000_000
                    } else if self.killers[ply][1] == Some(m) {
                        3_900_000
                    } else {
                        self.quiet_history(p, m, ply)
                    }
                };
                (v, m)
            })
            .collect();
        sorted.sort_by_key(|x| std::cmp::Reverse(x.0));
        sorted
    }
    fn root(
        &mut self,
        p: &Chess,
        allowed: &[Move],
        depth: i32,
        mut a: i32,
        b: i32,
        previous: Move,
    ) -> Result<(i32, Move), ()> {
        self.partial = None;
        self.evals[0] = if p.is_check() { NO_EVAL } else { self.eval(p) };
        let moves = self.order(p, allowed.iter().copied(), depth, 0, Some(previous));
        let mut best = -INF;
        let mut bm = moves[0].1;
        for (i, (_, m)) in moves.into_iter().enumerate() {
            if self.timed_out() {
                return Err(());
            }
            let (q, k) = self.make(p, m);
            self.moved[0] = piece_to(p, m);
            let nd = (depth - 1 + (q.is_check() && depth > 1) as i32).max(0);
            let res = if i == 0 {
                self.ab(&q, k, nd, -b, -a, 1, true, false, 4, true)
                    .map(|x| -x)
            } else {
                let quiet = !m.is_capture() && m.promotion().is_none() && !q.is_check();
                let red = if depth >= 3 && i >= 3 && quiet && !p.is_check() {
                    (self.engine.lmr[(depth.min(63) as usize) * 64 + i.min(63)] - 1)
                        .clamp(0, nd - 1)
                } else if depth >= 4 && i >= 6 && quiet {
                    1
                } else {
                    0
                };
                let mut v = self
                    .ab(&q, k, nd - red, -a - 1, -a, 1, false, true, 4, true)
                    .map(|x| -x);
                if red > 0 && matches!(v, Ok(v) if v > a) {
                    v = self
                        .ab(&q, k, nd, -a - 1, -a, 1, false, true, 4, true)
                        .map(|x| -x);
                }
                match v {
                    Ok(v) if v > a && v < b => self
                        .ab(&q, k, nd, -b, -a, 1, true, false, 4, true)
                        .map(|x| -x),
                    _ => v,
                }
            };
            self.unmake(k);
            let sc = res?;
            if sc > best {
                best = sc;
                bm = m;
                if sc > a {
                    self.partial = Some(m);
                }
            }
            a = a.max(sc);
            if a >= b {
                break;
            }
        }
        Ok((best, bm))
    }
    fn root_exact(&mut self, p: &Chess, allowed: &[Move], depth: i32) -> Result<(i32, Move), ()> {
        let mut scores = Vec::new();
        for &m in allowed {
            if self.timed_out() {
                return Err(());
            }
            let (q, k) = self.make(p, m);
            let result = self.ab(&q, k, depth - 1, -INF, INF, 1, true, false, 4, true);
            self.unmake(k);
            scores.push((-result?, m));
        }
        scores.sort_by_key(|x| std::cmp::Reverse(x.0));
        Ok(scores.get(1).copied().unwrap_or(scores[0]))
    }
    #[allow(clippy::too_many_arguments)]
    fn ab(
        &mut self,
        p: &Chess,
        k: u64,
        mut d: i32,
        mut a: i32,
        mut b: i32,
        ply: usize,
        pv: bool,
        cut: bool,
        extensions: u8,
        null_ok: bool,
    ) -> Result<i32, ()> {
        if d <= 0 {
            return self.qs(p, k, a, b, ply);
        }
        self.visit()?;
        if self.is_draw(p, k) {
            return Ok(self.draw_score(p));
        }
        if ply >= MAXPLY - 1 {
            return Ok(self.eval(p));
        }
        // No line from here can beat a mate already found closer to the root.
        a = a.max(-MATE + ply as i32);
        b = b.min(MATE - ply as i32 - 1);
        if a >= b {
            return Ok(a);
        }
        let check = p.is_check();
        let skip = self.excluded[ply];
        // Path-dependent draw results should not become unconditional TT hits.
        let first_visit = count(&self.rep, k) <= 1;
        let tk = self.tt_key(p, k);
        let e = self.tt_get(tk);
        if let Some(e) = e.filter(|e| first_visit && !pv && skip.is_none() && e.depth >= d) {
            let v = decode_score(e.score, ply);
            if matches!(e.flag, Flag::Exact)
                || (matches!(e.flag, Flag::Lower) && v >= b)
                || (matches!(e.flag, Flag::Upper) && v <= a)
            {
                return Ok(v);
            }
        }
        if self.use_tb {
            if let Some(w) = self.engine.resources.probe_wdl(p) {
                return Ok(match w {
                    2 => TB_WIN - ply as i32,
                    -2 => -TB_WIN + ply as i32,
                    _ => self.draw_score(p),
                });
            }
        }
        let stand = if check {
            NO_EVAL
        } else {
            e.map(|e| e.eval)
                .filter(|&v| v != NO_EVAL)
                .unwrap_or_else(|| self.eval(p))
        };
        self.evals[ply] = stand;
        let improving = !check && ply >= 2 && stand > self.evals[ply - 2];
        let calm = !pv && !check && skip.is_none() && b.abs() < TB_WIN - 1000;
        if calm && d <= 7 && stand - 75 * (d - improving as i32) >= b {
            return Ok(stand);
        }
        if calm && null_ok && d >= 3 && stand >= b && has_pieces(p) {
            if let Ok(q) = p.clone().swap_turn() {
                if !self.in_line || self.engine.resources.line_push_null() {
                    let r = 4 + d / 4 + ((stand - b) / 200).min(3);
                    // Leave a real ply, or a quiet mate threat goes unseen.
                    let r = if d >= 6 { r.min(d - 2) } else { r };
                    self.moved[ply] = NO_PT;
                    let qk = key(&q);
                    let v = self
                        .ab(
                            &q,
                            qk,
                            d - 1 - r,
                            -b,
                            -b + 1,
                            ply + 1,
                            false,
                            !cut,
                            extensions,
                            false,
                        )
                        .map(|v| -v);
                    if self.in_line {
                        self.engine.resources.line_pop();
                    }
                    let v = v?;
                    if v >= b {
                        return Ok(if v > TB_WIN - 1000 { b } else { v });
                    }
                }
            }
        }
        let tt_move = e.and_then(|x| x.best);
        if d >= 4 && skip.is_none() && tt_move.is_none() {
            d -= 1;
        }
        let legal = p.legal_moves();
        if legal.is_empty() {
            return Ok(if check { -MATE + ply as i32 } else { 0 });
        }
        // Is the cached move the only good one? Then it deserves a deeper look.
        let mut single = 0;
        if let (Some(e), Some(m)) = (e, tt_move) {
            if d >= 7
                && skip.is_none()
                && first_visit
                && e.depth >= d - 3
                && !matches!(e.flag, Flag::Upper)
                && e.score.abs() < TB_WIN - 1000
                && ply < 2 * self.iteration as usize
                && legal.contains(&m)
            {
                let sb = e.score - 2 * d;
                self.excluded[ply] = Some(m);
                let v = self.ab(
                    p,
                    k,
                    (d - 1) / 2,
                    sb - 1,
                    sb,
                    ply,
                    false,
                    cut,
                    extensions,
                    false,
                );
                self.excluded[ply] = None;
                let v = v?;
                self.evals[ply] = stand;
                if v < sb {
                    single = 1 + (!pv && v < sb - 20 && extensions > 0) as i32;
                } else if sb >= b && !pv {
                    return Ok(sb);
                } else if e.score >= b {
                    single = -1;
                }
            }
        }
        let moves = self.order(p, legal, d, ply, tt_move);
        let orig = a;
        let mut best = -INF;
        let mut bm = None;
        let mut quiets: Vec<Move> = Vec::new();
        let mut i = 0;
        for (_, m) in moves {
            if Some(m) == skip {
                continue;
            }
            let quiet = !m.is_capture() && m.promotion().is_none();
            if best > -TB_WIN + 1000 && !check && !pv {
                if quiet {
                    if (d <= 4 && quiets.len() as i32 >= (4 + d * d) / (2 - improving as i32))
                        || (d <= 6 && stand + 90 + 90 * d <= a)
                    {
                        // Late or hopeless quiet moves matter only when they give check.
                        if !child(p, m).is_check() {
                            i += 1;
                            continue;
                        }
                    }
                } else if d <= 5 && i > 0 && see(p, m) < -90 * d {
                    i += 1;
                    continue;
                }
            }
            let hist = if quiet {
                self.quiet_history(p, m, ply)
            } else {
                0
            };
            let (q, qk) = self.make(p, m);
            self.moved[ply] = piece_to(p, m);
            let gives = q.is_check();
            let mut ext = (extensions > 0 && gives) as i32;
            let mut spent = ext;
            if single != 0 && Some(m) == tt_move {
                spent = (ext > 0 || single > 1) as i32;
                ext = if single < 0 { ext - 1 } else { single.max(ext) };
            }
            let nd = d - 1 + ext;
            let ex = extensions - spent as u8;
            let result = if i == 0 {
                self.ab(&q, qk, nd, -b, -a, ply + 1, pv, !pv && !cut, ex, true)
                    .map(|v| -v)
            } else {
                let mut red = 0;
                if d >= 3 && i >= 1 + pv as usize && !check {
                    red = self.engine.lmr[(d.min(63) as usize) * 64 + i.min(63)];
                    if quiet {
                        red -= hist / 7000;
                        red -= self.killers[ply].contains(&Some(m)) as i32;
                        red += tt_move.is_some_and(|t| t.is_capture()) as i32;
                    } else {
                        red = if see(p, m) < 0 { red - 1 } else { red / 2 - 1 };
                    }
                    red += cut as i32 + !improving as i32;
                    red -= pv as i32 + gives as i32;
                    red = red.clamp(0, (nd - 1).max(0));
                }
                let mut r = self
                    .ab(
                        &q,
                        qk,
                        nd - red,
                        -a - 1,
                        -a,
                        ply + 1,
                        false,
                        red > 0 || !cut,
                        ex,
                        true,
                    )
                    .map(|v| -v);
                if red > 0 && matches!(r, Ok(v) if v > a) {
                    r = self
                        .ab(&q, qk, nd, -a - 1, -a, ply + 1, false, !cut, ex, true)
                        .map(|v| -v);
                }
                match r {
                    Ok(v) if pv && v > a && v < b => self
                        .ab(&q, qk, nd, -b, -a, ply + 1, true, false, ex, true)
                        .map(|v| -v),
                    _ => r,
                }
            };
            self.unmake(qk);
            i += 1;
            let v = result?;
            if v > best {
                best = v;
                if v > a {
                    bm = Some(m);
                }
            }
            a = a.max(v);
            if a >= b {
                if quiet {
                    if self.killers[ply][0] != Some(m) {
                        self.killers[ply][1] = self.killers[ply][0];
                        self.killers[ply][0] = Some(m);
                    }
                    let bonus = (16 * d * d + 32 * d).min(1600);
                    self.learn(p, m, bonus, ply);
                    for &other in &quiets {
                        self.learn(p, other, -bonus, ply);
                    }
                }
                break;
            }
            if quiet {
                quiets.push(m);
            }
        }
        if skip.is_some() {
            // Every other move was missing: the excluded one is forced.
            return Ok(if i == 0 { a.min(orig) } else { best });
        }
        if first_visit {
            self.tt_put(Entry {
                key: tk,
                depth: d,
                score: encode_score(best, ply),
                eval: stand,
                flag: if best >= b {
                    Flag::Lower
                } else if best <= orig {
                    Flag::Upper
                } else {
                    Flag::Exact
                },
                best: bm.or(tt_move),
                age: 0,
            });
        }
        Ok(best)
    }
    /// Captures and promotions only, but every evasion when in check.
    fn qs(&mut self, p: &Chess, k: u64, mut a: i32, b: i32, ply: usize) -> Result<i32, ()> {
        self.visit()?;
        if self.is_draw(p, k) {
            return Ok(self.draw_score(p));
        }
        let check = p.is_check();
        if ply >= MAXPLY - 1 {
            return Ok(self.eval(p));
        }
        let tk = self.tt_key(p, k);
        let first_visit = count(&self.rep, k) <= 1;
        let orig = a;
        let mut bm = None;
        let e = self.tt_get(tk);
        if let Some(e) = e.filter(|_| b - a == 1 && count(&self.rep, k) <= 1) {
            let v = decode_score(e.score, ply);
            if matches!(e.flag, Flag::Exact)
                || (matches!(e.flag, Flag::Lower) && v >= b)
                || (matches!(e.flag, Flag::Upper) && v <= a)
            {
                return Ok(v);
            }
        }
        let mut best = -MATE + ply as i32;
        let mut stand = 0;
        let mut raw = NO_EVAL;
        let moves = if check {
            let legal = p.legal_moves();
            if legal.is_empty() {
                return Ok(best);
            }
            legal
        } else {
            raw = e
                .map(|e| e.eval)
                .filter(|&v| v != NO_EVAL)
                .unwrap_or_else(|| self.eval(p));
            stand = raw;
            best = stand;
            if stand >= b {
                if first_visit && e.is_none() {
                    self.tt_put(Entry {
                        key: tk,
                        depth: 0,
                        score: encode_score(stand, ply),
                        eval: raw,
                        flag: Flag::Lower,
                        best: None,
                        age: 0,
                    });
                }
                return Ok(stand);
            }
            a = a.max(stand);
            let mut ms = p.capture_moves();
            ms.extend(p.promotion_moves().into_iter().filter(|m| !m.is_capture()));
            ms
        };
        let mut sorted: Vec<_> = moves
            .into_iter()
            .map(|m| {
                let quiet = !m.is_capture() && m.promotion().is_none();
                let s = if quiet { 0 } else { see(p, m) };
                (
                    s,
                    if quiet {
                        self.quiet_history(p, m, ply)
                    } else {
                        1 << 20
                    },
                    m,
                )
            })
            .collect();
        sorted.sort_by_key(|x| std::cmp::Reverse((x.0, x.1)));
        for (s, _, m) in sorted {
            if !check && (s < 0 || stand + s + 150 <= a) {
                // Sorted by exchange value: nothing later can do better.
                break;
            }
            if check && s < 0 && best > -TB_WIN {
                continue;
            }
            let (q, k) = self.make(p, m);
            self.moved[ply] = piece_to(p, m);
            let r = self.qs(&q, k, -b, -a, ply + 1);
            self.unmake(k);
            let v = -r?;
            if v > best {
                best = v;
                if v > a {
                    bm = Some(m);
                }
            }
            if v >= b {
                break;
            }
            a = a.max(v);
        }
        if first_visit && e.is_none_or(|e| e.depth <= 0) {
            self.tt_put(Entry {
                key: tk,
                depth: 0,
                score: encode_score(best, ply),
                eval: raw,
                flag: if best >= b {
                    Flag::Lower
                } else if best > orig {
                    Flag::Exact
                } else {
                    Flag::Upper
                },
                best: bm,
                age: 0,
            });
        }
        Ok(best)
    }
}

// Optional bounded mate proof: at attacker nodes choose one move; at defender
// nodes every legal reply must still permit mate. Never labels a partial proof.
fn prove_root_mate(
    p: &Chess,
    moves: &[Move],
    rep: &mut Repetitions,
    deadline: Instant,
    ctl: &Control,
) -> Option<Move> {
    let attacker = p.turn();
    let max = env_int("V4_MATE_MODE_MAX_PLY", 9).clamp(5, 13);
    let mut ordered = moves.to_vec();
    ordered
        .sort_by_key(|&m| std::cmp::Reverse((child(p, m).is_check(), m.is_capture(), see(p, m))));
    for d in (1..=max).step_by(2) {
        for &m in &ordered {
            let q = child(p, m);
            let k = key(&q);
            rep_inc(rep, k);
            let r = mate_proof(&q, d - 1, attacker, rep, deadline, ctl);
            rep_dec(rep, k);
            match r {
                Ok(true) => return Some(m),
                Ok(false) => {}
                Err(()) => return None,
            }
        }
    }
    None
}
fn mate_proof(
    p: &Chess,
    d: i32,
    attacker: shakmaty::Color,
    rep: &mut Repetitions,
    deadline: Instant,
    ctl: &Control,
) -> Result<bool, ()> {
    if ctl.stopped() || Instant::now() >= deadline {
        return Err(());
    }
    let mut moves: Vec<_> = p.legal_moves().into_iter().collect();
    if moves.is_empty() {
        return Ok(p.is_check() && p.turn() != attacker);
    }
    if d <= 0 || p.halfmoves() >= 100 || count(rep, key(p)) >= 3 || p.is_insufficient_material() {
        return Ok(false);
    }
    let attack = p.turn() == attacker;
    if attack {
        moves.sort_by_key(|&m| {
            std::cmp::Reverse((child(p, m).is_check(), m.is_capture(), see(p, m)))
        });
    }
    for m in moves {
        let q = child(p, m);
        let k = key(&q);
        rep_inc(rep, k);
        let r = mate_proof(&q, d - 1, attacker, rep, deadline, ctl);
        rep_dec(rep, k);
        let good = r?;
        if attack && good {
            return Ok(true);
        }
        if !attack && !good {
            return Ok(false);
        }
    }
    Ok(!attack)
}
