use crate::{
    eval::{evaluate, file, idx},
    legacy_keys::Z,
};
use libloading::Library;
use rand::seq::SliceRandom;
use rusqlite::{Connection, OpenFlags};
use shakmaty::{
    fen::Fen, uci::UciMove, CastlingMode, CastlingSide, Chess, Color, EnPassantMode, Move,
    Position, Role,
};
use shakmaty_syzygy::Tablebase;
use std::{
    collections::HashMap,
    env,
    ffi::CString,
    fs,
    io::Write,
    path::{Path, PathBuf},
};

pub fn env_int(name: &str, default: i32) -> i32 {
    env::var(name)
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(default)
}
pub fn env_bool(name: &str, default: bool) -> bool {
    env::var(name)
        .ok()
        .map(|v| {
            matches!(
                v.trim().to_lowercase().as_str(),
                "1" | "true" | "yes" | "on"
            )
        })
        .unwrap_or(default)
}
pub fn env_path(name: &str, default: PathBuf) -> PathBuf {
    env::var_os(name)
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .unwrap_or(default)
}
pub fn from_fen(s: &str) -> Result<Chess, String> {
    s.parse::<Fen>()
        .map_err(|e| e.to_string())?
        .into_position(CastlingMode::Standard)
        .map_err(|e| e.to_string())
}
pub fn fen(p: &Chess) -> String {
    Fen::from_position(p, EnPassantMode::Always).to_string()
}
pub fn uci(m: Move) -> String {
    UciMove::from_move(m, CastlingMode::Standard).to_string()
}
pub fn parse_move(p: &Chess, s: &str) -> Option<Move> {
    s.parse::<UciMove>().ok()?.to_move(p).ok()
}
pub fn child(p: &Chess, m: Move) -> Chess {
    let mut c = p.clone();
    c.play_unchecked(m);
    c
}
pub fn root_dir() -> PathBuf {
    if let Some(p) = env::var_os("CHESS_BOT_ROOT") {
        return p.into();
    }
    let mut candidates = Vec::new();
    if let Ok(c) = env::current_dir() {
        candidates.push(c);
    }
    if let Ok(c) = env::current_exe() {
        if let Some(p) = c.parent() {
            candidates.push(p.to_owned());
        }
    }
    candidates.push(PathBuf::from(env!("CARGO_MANIFEST_DIR")));
    for c in candidates {
        for p in c.ancestors() {
            if p.join("data").is_dir() && p.join("engine").is_dir() {
                return p.to_owned();
            }
        }
    }
    PathBuf::from(".")
}
// Original Python MT19937 constants: preserve keys for existing experience_book.sqlite3.
pub fn legacy_key(p: &Chess, ep: EnPassantMode) -> u64 {
    let mut k = 0;
    for (sq, pc) in p.board().iter() {
        let t = idx(pc.role) + if pc.color.is_white() { 0 } else { 6 };
        k ^= Z[t * 64 + u32::from(sq) as usize];
    }
    if p.turn() == Color::Black {
        k ^= Z[768];
    }
    let mut castle = 0;
    for (c, s, bit) in [
        (Color::White, CastlingSide::KingSide, 1),
        (Color::White, CastlingSide::QueenSide, 2),
        (Color::Black, CastlingSide::KingSide, 4),
        (Color::Black, CastlingSide::QueenSide, 8),
    ] {
        if p.castles().has(c, s) {
            castle |= bit;
        }
    }
    k ^= Z[769 + castle];
    k ^= Z[785
        + p.ep_square(ep)
            .map(|s| file(s) as usize)
            .unwrap_or(8)];
    k
}
fn book_key(p: &Chess) -> String {
    fen(p)
        .split_whitespace()
        .take(3)
        .collect::<Vec<_>>()
        .join(" ")
}
type Book = HashMap<String, Vec<String>>;
fn add_lines(map: &mut Book, lines: &str) {
    for l in lines.lines() {
        let mut p = Chess::default();
        for u in l.split_whitespace() {
            if let Some(m) = parse_move(&p, u) {
                let item = map.entry(book_key(&p)).or_default();
                if !item.iter().any(|x| x == u) {
                    item.push(u.to_string());
                }
                p.play_unchecked(m);
            } else {
                break;
            }
        }
    }
}
fn read_connection(p: &Path) -> Option<Connection> {
    if !p.is_file() {
        return None;
    }
    let c = Connection::open_with_flags(p, OpenFlags::SQLITE_OPEN_READ_ONLY).ok()?;
    let _ = c.busy_timeout(std::time::Duration::from_millis(100));
    Some(c)
}
/// Incremental evaluation along one search line (newer bridges only).
struct LineApi {
    root: unsafe extern "C" fn(*const std::ffi::c_char) -> i32,
    push: unsafe extern "C" fn(i32, i32, i32, i32) -> i32,
    push_null: unsafe extern "C" fn() -> i32,
    pop: unsafe extern "C" fn(),
    eval: unsafe extern "C" fn() -> i32,
}
impl LineApi {
    unsafe fn load(l: &Library) -> Option<Self> {
        Some(Self {
            root: *l.get(b"sf_nnue_root\0").ok()?,
            push: *l.get(b"sf_nnue_push\0").ok()?,
            push_null: *l.get(b"sf_nnue_push_null\0").ok()?,
            pop: *l.get(b"sf_nnue_pop\0").ok()?,
            eval: *l.get(b"sf_nnue_eval_inc\0").ok()?,
        })
    }
}
pub struct Nnue {
    line: Option<LineApi>,
    _lib: Library,
    eval: unsafe extern "C" fn(*const std::ffi::c_char) -> i32,
    close: unsafe extern "C" fn(),
    blend: f64,
}
impl Nnue {
    fn load(root: &Path) -> Option<Self> {
        if !env_bool("SF_NNUE", true) || env_bool("NNUE_OFF", false) {
            return None;
        }
        let lib = env_path(
            "SF_NNUE_LIBRARY",
            root.join("engine/sf_nnue_bridge").join(if cfg!(windows) {
                "sf_nnue_bridge.dll"
            } else {
                "sf_nnue_bridge.so"
            }),
        );
        let net = env_path("SF_NNUE_FILE", root.join("data/nnue/nn-c288c895ea92.nnue"));
        if !lib.is_file() || fs::metadata(&net).map(|m| m.len() < 1024).unwrap_or(true) {
            return None;
        }
        let blend = env::var("SF_NNUE_BLEND")
            .ok()
            .and_then(|x| x.parse::<f64>().ok())
            .filter(|x| x.is_finite())
            .unwrap_or(1.0)
            .clamp(0., 1.);
        if blend == 0. {
            return None;
        }
        // Existing repository's C ABI, loaded only from an explicitly installed local bridge.
        unsafe {
            let l = Library::new(lib).ok()?;
            let init = *l
                .get::<unsafe extern "C" fn(*const std::ffi::c_char) -> i32>(b"sf_nnue_init\0")
                .ok()?;
            let eval = *l
                .get::<unsafe extern "C" fn(*const std::ffi::c_char) -> i32>(
                    b"sf_nnue_eval_cp_fen\0",
                )
                .ok()?;
            let close = *l.get::<unsafe extern "C" fn()>(b"sf_nnue_close\0").ok()?;
            let s = CString::new(net.to_str()?).ok()?;
            if init(s.as_ptr()) != 0 {
                return None;
            }
            Some(Self {
                line: LineApi::load(&l),
                _lib: l,
                eval,
                close,
                blend,
            })
        }
    }
    /// White-centric score of `p`. `in_line` means the incremental line is at `p`.
    fn eval(&self, p: &Chess, in_line: bool) -> i32 {
        let cp = match (&self.line, in_line) {
            (Some(l), true) => unsafe { (l.eval)() },
            _ => match CString::new(fen(p)) {
                Ok(f) => unsafe { (self.eval)(f.as_ptr()) },
                Err(_) => return evaluate(p),
            },
        }
        .clamp(-30_000, 30_000);
        if self.blend >= 1. {
            return cp;
        }
        ((1. - self.blend) * evaluate(p) as f64 + self.blend * cp as f64) as i32
    }
}
impl Drop for Nnue {
    fn drop(&mut self) {
        unsafe { (self.close)() }
    }
}
fn add_tables(tb: &mut Tablebase<Chess>, path: &Path, depth: u8) {
    if depth == 0 || !path.is_dir() {
        return;
    }
    let _ = tb.add_directory(path);
    if let Ok(items) = fs::read_dir(path) {
        for e in items.flatten() {
            if e.path().is_dir() {
                add_tables(tb, &e.path(), depth - 1);
            }
        }
    }
}
pub struct Resources {
    root: PathBuf,
    static_book: Book,
    black_book: Book,
    merged: Book,
    book_mtime: Option<std::time::SystemTime>,
    book_loaded: bool,
    tb: Tablebase<Chess>,
    nnue: Option<Nnue>,
    nnue_tried: bool,
    tb_pieces: usize,
}
impl Resources {
    pub fn new() -> Self {
        let root = root_dir();
        let mut static_book = Book::new();
        add_lines(&mut static_book, include_str!("book.txt"));
        let mut black_book = Book::new();
        add_lines(&mut black_book, include_str!("black_book.txt"));
        let mut tb = Tablebase::new();
        let path = env_path(
            "SYZYGY_PATH",
            env_path("SYZYGY", root.join("data/3-4-5_pieces_Syzygy")),
        );
        add_tables(&mut tb, &path, 5);
        Self {
            root,
            merged: static_book.clone(),
            static_book,
            black_book,
            book_mtime: None,
            book_loaded: false,
            tb,
            nnue: None,
            nnue_tried: false,
            tb_pieces: env_int("SYZYGY_MAX_PIECES", 5).clamp(3, 7) as usize,
        }
    }
    pub fn refresh_book(&mut self) {
        let path = self.root.join("data/opening_lines.sqlite3");
        let mtime = fs::metadata(&path).and_then(|x| x.modified()).ok();
        if self.book_loaded && self.book_mtime == mtime {
            return;
        }
        self.merged = self.static_book.clone();
        if let Some(c) = read_connection(&path) {
            if let Ok(mut q) = c.prepare("SELECT uci_space FROM book_lines ORDER BY id") {
                if let Ok(rows) = q.query_map([], |r| r.get::<_, String>(0)) {
                    for line in rows.flatten() {
                        add_lines(&mut self.merged, &line);
                    }
                }
            }
        }
        self.book_loaded = true;
        self.book_mtime = mtime;
    }
    pub fn book_move(&mut self, p: &Chess, moves: &[Move]) -> Option<Move> {
        if p.fullmoves().get() > 6 {
            return None;
        }
        self.refresh_book();
        let k = book_key(p);
        let pick = |book: &Book, random: bool| -> Option<Move> {
            let cand: Vec<Move> = book
                .get(&k)?
                .iter()
                .filter_map(|s| parse_move(p, s))
                .filter(|m| moves.contains(m))
                .collect();
            if random {
                cand.choose(&mut rand::thread_rng()).copied()
            } else {
                cand.first().copied()
            }
        };
        if p.turn().is_black() {
            pick(&self.black_book, false).or_else(|| pick(&self.merged, false))
        } else {
            pick(&self.merged, true)
        }
    }
    pub fn experience(&self, p: &Chess, moves: &[Move]) -> Option<Move> {
        if !env_bool("V4_EXPERIENCE_BOOK", false) {
            return None;
        }
        let c = read_connection(&env_path(
            "V4_EXPERIENCE_BOOK_PATH",
            self.root.join("data/experience_book.sqlite3"),
        ))?;
        // Training stores the en passant square only when a capture is possible;
        // older entries may contain it after every double pawn push.
        let (k, s) = [EnPassantMode::Legal, EnPassantMode::Always]
            .into_iter()
            .map(|ep| format!("{:016x}", legacy_key(p, ep)))
            .find_map(|k| {
                c.query_row("SELECT uci FROM book WHERE key=?", [&k], |r| {
                    r.get::<_, String>(0)
                })
                .ok()
                .map(|s| (k, s))
            })?;
        let m = parse_move(p, s.trim()).filter(|m| moves.contains(m))?;
        if let Ok(path) = env::var("V4_EXPERIENCE_USAGE_LOG") {
            if !path.is_empty() {
                if let Ok(mut f) = fs::OpenOptions::new().create(true).append(true).open(path) {
                    let _ = writeln!(
                        f,
                        "{}\t{}\t{}",
                        env::var("V4_GAME_ID").unwrap_or_default(),
                        k,
                        s.trim()
                    );
                }
            }
        }
        Some(m)
    }
    fn tablebase_eligible(&self, p: &Chess) -> bool {
        p.board().occupied().count() <= self.tb_pieces
            && !p.castles().has_color(Color::White)
            && !p.castles().has_color(Color::Black)
    }
    pub fn tablebase_candidates(&self, p: &Chess, moves: &[Move]) -> Vec<Move> {
        if !self.tablebase_eligible(p) {
            return Vec::new();
        }
        let pawnless = p.board().by_role(Role::Pawn).is_empty();
        let mut out = Vec::new();
        let mut best = (-3, i32::MIN);
        for &m in moves {
            let q = child(p, m);
            let Ok(w) = self.tb.probe_wdl_after_zeroing(&q) else {
                return Vec::new();
            };
            let w = -(w as i32);
            let d = -self
                .tb
                .probe_dtz(&q)
                .map(|x| x.ignore_rounding().0)
                .unwrap_or(0);
            let k = (
                w,
                if pawnless && w != 0 {
                    if w > 0 {
                        -d
                    } else {
                        d
                    }
                } else {
                    0
                },
            );
            if k > best {
                best = k;
                out.clear();
            }
            if k == best {
                out.push(m);
            }
        }
        out.sort_by_key(|m| uci(*m));
        out
    }
    pub fn tablebase(&self, p: &Chess, moves: &[Move]) -> Option<Move> {
        if !self.tablebase_eligible(p) {
            return None;
        }
        // Native Syzygy DTZ choice respects the fifty-move rule; WDL fallback if DTZ is absent.
        self.tb
            .best_move(p)
            .ok()
            .flatten()
            .map(|(m, _)| m)
            .filter(|m| moves.contains(m))
            .or_else(|| self.tablebase_candidates(p, moves).first().copied())
    }
    pub fn conversion(&self, p: &Chess, moves: &[Move]) -> Option<Move> {
        if !env_bool("V4_ENDGAME_TB_MATE_MODE", true) {
            return None;
        }
        let n = p.board().occupied().count();
        let max = env_int("SYZYGY_MAX_PIECES", 5).clamp(3, 7) as usize;
        let b = p.board();
        let us = p.turn();
        let other = !us;
        if n <= max
            || n > max + 3
            || (b.by_color(us) & (b.by_role(Role::Queen) | b.by_role(Role::Rook))).is_empty()
            || (b.by_piece(Role::Pawn.of(other))).is_empty()
            || !(b.by_color(other) & !(b.by_role(Role::Pawn) | b.by_role(Role::King))).is_empty()
        {
            return None;
        }
        moves
            .iter()
            .copied()
            .filter_map(|m| {
                let q = child(p, m);
                if !self.tablebase_eligible(&q) {
                    return None;
                }
                let w = -(self.tb.probe_wdl_after_zeroing(&q).ok()? as i32);
                if w <= 0 {
                    return None;
                }
                Some((
                    (
                        w,
                        m.capture() == Some(Role::Pawn),
                        m.role() == Role::King,
                        uci(m),
                    ),
                    m,
                ))
            })
            .max_by_key(|x| x.0.clone())
            .map(|x| x.1)
    }
    pub fn prepare_nnue(&mut self, enabled: bool) {
        if enabled && !self.nnue_tried {
            self.nnue = Nnue::load(&self.root);
            self.nnue_tried = true;
        }
    }
    /// Static score from the side to move.
    pub fn eval(&self, p: &Chess, enabled: bool, in_line: bool) -> i32 {
        let white = match self.nnue.as_ref().filter(|_| enabled) {
            Some(n) => n.eval(p, in_line),
            None => evaluate(p),
        };
        if p.turn().is_white() {
            white
        } else {
            -white
        }
    }
    fn line(&self) -> Option<&LineApi> {
        self.nnue.as_ref()?.line.as_ref()
    }
    /// Start incremental evaluation at `p`; false if unavailable.
    pub fn line_root(&self, p: &Chess) -> bool {
        match (self.line(), CString::new(fen(p))) {
            (Some(l), Ok(f)) => unsafe { (l.root)(f.as_ptr()) == 0 },
            _ => false,
        }
    }
    pub fn line_push(&self, m: Move) -> bool {
        let Some(l) = self.line() else { return false };
        let (from, to, kind, promo) = match m {
            Move::Castle { king, rook } => (king, rook, 3, 0),
            Move::EnPassant { from, to } => (from, to, 2, 0),
            Move::Normal {
                from,
                to,
                promotion: Some(r),
                ..
            } => (from, to, 1, idx(r) as i32 + 1),
            Move::Normal { from, to, .. } => (from, to, 0, 0),
            Move::Put { .. } => return false,
        };
        unsafe { (l.push)(u32::from(from) as i32, u32::from(to) as i32, kind, promo) == 0 }
    }
    pub fn line_push_null(&self) -> bool {
        self.line().is_some_and(|l| unsafe { (l.push_null)() == 0 })
    }
    pub fn line_pop(&self) {
        if let Some(l) = self.line() {
            unsafe { (l.pop)() }
        }
    }
    /// Win/draw/loss (2..-2) from the side to move, for exact in-search scores.
    pub fn probe_wdl(&self, p: &Chess) -> Option<i32> {
        if p.halfmoves() != 0 || !self.tablebase_eligible(p) {
            return None;
        }
        self.tb.probe_wdl_after_zeroing(p).ok().map(|w| w as i32)
    }
    pub fn nnue_status(&self) -> &str {
        if self.nnue.is_some() {
            "sf_nnue=on"
        } else {
            "sf_nnue=off/unavailable"
        }
    }
}
