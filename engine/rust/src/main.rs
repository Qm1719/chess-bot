mod eval;
mod legacy_keys;
mod pst;
mod resources;
mod search;
use resources::{env_int, from_fen, parse_move, uci};
use search::{key, Control, Engine, Limits, Repetitions};
use shakmaty::{Chess, Position};
use std::{
    io::{self, BufRead, Write},
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc,
    },
    thread,
    time::Duration,
};

fn position(tokens: &[&str]) -> Result<(Chess, Repetitions), String> {
    let (mut p, idx) = match tokens.first().copied() {
        Some("startpos") => (Chess::default(), 1),
        Some("fen") if tokens.len() >= 7 => (from_fen(&tokens[1..7].join(" "))?, 7),
        _ => return Err("expected startpos or six-field FEN".into()),
    };
    let mut hist = Repetitions::default();
    hist.insert(key(&p), 1);
    if idx < tokens.len() {
        if tokens[idx] != "moves" {
            return Err("expected moves".into());
        }
        for u in &tokens[idx + 1..] {
            let m = parse_move(&p, u).ok_or_else(|| format!("illegal move {u}"))?;
            p.play_unchecked(m);
            *hist.entry(key(&p)).or_default() += 1;
        }
    }
    Ok((p, hist))
}
fn number(tokens: &[&str], name: &str) -> Option<u64> {
    tokens
        .iter()
        .position(|x| *x == name)
        .and_then(|i| tokens.get(i + 1))
        .and_then(|v| v.parse().ok())
}
fn limits(p: &Chess, args: &[&str]) -> Limits {
    let infinite = args.contains(&"infinite");
    let remaining = number(
        args,
        if p.turn().is_white() {
            "wtime"
        } else {
            "btime"
        },
    );
    let inc = number(args, if p.turn().is_white() { "winc" } else { "binc" }).unwrap_or(0);
    let overhead = env_int("V4_MOVE_OVERHEAD_MS", 120).clamp(0, 1000) as u64;
    let movetime = number(args, "movetime");
    // (target, hard limit) in milliseconds
    let plan = movetime
        .map(|t| {
            let t = t.saturating_sub(overhead.min(t / 4)).max(1);
            (t, t)
        })
        .or_else(|| {
            remaining.map(|r| {
                let mtg = number(args, "movestogo").unwrap_or(30).clamp(1, 100);
                let left = r.saturating_sub(overhead).max(1);
                let target = (r / mtg + inc.saturating_mul(3) / 4).min(left / 3).max(1);
                (target, (target * 5 / 2).min(left / 3).max(1))
            })
        });
    let timed = plan.is_some();
    let plan = plan.filter(|_| !infinite);
    let time = plan.map(|t| Duration::from_millis(t.1));
    let soft = plan
        .filter(|_| movetime.is_none())
        .map(|t| Duration::from_millis(t.0));
    let depth = number(args, "depth")
        .unwrap_or(if timed || infinite || number(args, "nodes").is_some() {
            63
        } else {
            7
        })
        .clamp(1, 63) as i32;
    let mut searchmoves = Vec::new();
    if let Some(i) = args.iter().position(|x| *x == "searchmoves") {
        for x in &args[i + 1..] {
            if let Some(m) = parse_move(p, x) {
                searchmoves.push(m);
            } else {
                break;
            }
        }
    }
    Limits {
        time,
        soft,
        depth,
        nodes: number(args, "nodes"),
        infinite,
        searchmoves,
    }
}
struct Active {
    ctl: Control,
    worker: thread::JoinHandle<Engine>,
}
fn finish(active: &mut Option<Active>, engine: &mut Option<Engine>) {
    if let Some(a) = active.take() {
        a.ctl.stop.store(true, Ordering::Relaxed);
        a.ctl.ponder.store(false, Ordering::Relaxed);
        *engine = Some(a.worker.join().unwrap_or_else(|_| Engine::new()));
    }
}
fn output(s: &str) {
    println!("{s}");
    let _ = io::stdout().flush();
}
fn perft(p: &Chess, d: u32) -> u64 {
    if d == 0 {
        return 1;
    }
    let ms = p.legal_moves();
    if d == 1 {
        return ms.len() as u64;
    }
    ms.into_iter()
        .map(|m| perft(&resources::child(p, m), d - 1))
        .sum()
}
fn main() {
    if std::env::args().nth(1).as_deref() == Some("--eval") {
        let f = std::env::args().skip(2).collect::<Vec<_>>().join(" ");
        match from_fen(&f) {
            Ok(p) => println!(
                "{} {:016x}",
                eval::evaluate(&p),
                resources::legacy_key(&p, shakmaty::EnPassantMode::Always)
            ),
            Err(e) => {
                eprintln!("{e}");
                std::process::exit(2);
            }
        }
        return;
    }
    let mut engine = Some(Engine::new());
    let mut active: Option<Active> = None;
    let mut p = Chess::default();
    let mut hist = Repetitions::from_iter([(key(&p), 1)]);
    let mut level = 10u8;
    for line in io::stdin().lock().lines() {
        let Ok(line) = line else {
            break;
        };
        let t: Vec<_> = line.split_whitespace().collect();
        let Some(cmd) = t.first().copied() else {
            continue;
        };
        match cmd {
            "uci" => {
                output("id name Chess Bot v4 Rust");
                output("id author Qm1719 (Rust port)");
                output("option name Level type spin default 10 min 1 max 10");
                output("option name Ponder type check default false");
                output("uciok");
            }
            "isready" => {
                if let Some(e) = engine.as_mut() {
                    e.resources.prepare_nnue(!matches!(level, 1 | 2 | 5 | 6));
                }
                output("readyok");
            }
            "setoption" => {
                if t.get(1) == Some(&"name") && t.get(2) == Some(&"Level") {
                    finish(&mut active, &mut engine);
                    if let Some(v) = number(&t, "value") {
                        level = v.clamp(1, 10) as u8;
                        if let Some(e) = engine.as_mut() {
                            e.clear();
                        }
                    }
                }
            }
            "ucinewgame" => {
                finish(&mut active, &mut engine);
                if let Some(e) = engine.as_mut() {
                    e.clear();
                }
                p = Chess::default();
                hist = Repetitions::from_iter([(key(&p), 1)]);
            }
            "position" => {
                finish(&mut active, &mut engine);
                match position(&t[1..]) {
                    Ok((q, h)) => {
                        p = q;
                        hist = h;
                    }
                    Err(e) => output(&format!("info string position rejected: {e}")),
                }
            }
            "go" => {
                finish(&mut active, &mut engine);
                if let Some(d) = number(&t, "perft") {
                    output(&format!(
                        "info string perft {} nodes {}",
                        d,
                        perft(&p, d.min(6) as u32)
                    ));
                    continue;
                }
                let mut e = engine.take().unwrap_or_else(Engine::new);
                let q = p.clone();
                let h = hist.clone();
                let lim = limits(&q, &t[1..]);
                let wait = lim.infinite;
                let ctl = Control {
                    stop: Arc::new(AtomicBool::new(false)),
                    ponder: Arc::new(AtomicBool::new(t.contains(&"ponder"))),
                };
                let c = Control {
                    stop: ctl.stop.clone(),
                    ponder: ctl.ponder.clone(),
                };
                let worker = thread::spawn(move || {
                    let fallback = q.legal_moves().first().copied();
                    let found = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                        e.search(&q, h, level, lim, &c)
                    }));
                    // Whatever goes wrong, the GUI always gets a legal reply.
                    let best = found.unwrap_or_else(|_| {
                        output("info string search failed, playing fallback move");
                        e.clear();
                        fallback
                    });
                    if wait || c.ponder.load(Ordering::Relaxed) {
                        while !c.stopped() && (wait || c.ponder.load(Ordering::Relaxed)) {
                            thread::sleep(Duration::from_millis(5));
                        }
                    }
                    let s = best.map(uci).unwrap_or_else(|| "0000".into());
                    output(&format!("bestmove {s}"));
                    e
                });
                active = Some(Active { ctl, worker });
            }
            "stop" => finish(&mut active, &mut engine),
            "ponderhit" => {
                if let Some(a) = &active {
                    a.ctl.ponder.store(false, Ordering::Relaxed);
                }
            }
            "quit" => {
                finish(&mut active, &mut engine);
                break;
            }
            "d" => output(&format!("info string {}", resources::fen(&p))),
            _ => {}
        }
    }
    finish(&mut active, &mut engine);
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn perft_start() {
        let p = Chess::default();
        assert_eq!(perft(&p, 1), 20);
        assert_eq!(perft(&p, 2), 400);
        assert_eq!(perft(&p, 3), 8902);
    }
    #[test]
    fn history_repetition() {
        let (p, h) = position(
            &"startpos moves g1f3 g8f6 f3g1 f6g8 g1f3 g8f6 f3g1 f6g8"
                .split_whitespace()
                .collect::<Vec<_>>(),
        )
        .unwrap();
        assert_eq!(h[&key(&p)], 3);
    }
    #[test]
    fn special_moves() {
        let (p, _) = position(
            &"fen r3k2r/8/8/8/8/8/8/R3K2R w KQkq - 0 1 moves e1g1"
                .split_whitespace()
                .collect::<Vec<_>>(),
        )
        .unwrap();
        assert_eq!(p.turn(), shakmaty::Color::Black);
        assert!(parse_move(&p, "e8c8").is_some());
        let (p, _) = position(
            &"fen 4k3/8/8/3pP3/8/8/8/4K3 w - d6 0 1 moves e5d6"
                .split_whitespace()
                .collect::<Vec<_>>(),
        )
        .unwrap();
        assert!(p.board().piece_at(shakmaty::Square::D5).is_none());
        let (p, _) = position(
            &"fen 4k3/P7/8/8/8/8/8/4K3 w - - 0 1 moves a7a8n"
                .split_whitespace()
                .collect::<Vec<_>>(),
        )
        .unwrap();
        assert_eq!(
            p.board().piece_at(shakmaty::Square::A8).unwrap().role,
            shakmaty::Role::Knight
        );
    }
    #[test]
    fn standard_eval() {
        assert_eq!(eval::evaluate(&Chess::default()), 0);
    }
    fn think(fen: &str, moves: &str, depth: i32) -> Option<String> {
        let cmd = if moves.is_empty() {
            format!("fen {fen}")
        } else {
            format!("fen {fen} moves {moves}")
        };
        let (p, h) = position(&cmd.split_whitespace().collect::<Vec<_>>()).unwrap();
        let ctl = Control {
            stop: Arc::new(AtomicBool::new(false)),
            ponder: Arc::new(AtomicBool::new(false)),
        };
        let lim = Limits {
            time: Some(Duration::from_secs(5)),
            soft: None,
            depth,
            nodes: None,
            infinite: false,
            searchmoves: Vec::new(),
        };
        // Level 6 has no neural network, so the result needs no large files.
        Engine::new().search(&p, h, 6, lim, &ctl).map(uci)
    }
    #[test]
    fn finds_mates() {
        let one = "6k1/5ppp/8/8/8/8/5PPP/3R2K1 w - - 0 9";
        assert_eq!(think(one, "", 4).as_deref(), Some("d1d8"));
        let two = "2rr3k/pp3pp1/1nnqbN1p/3pN3/2pP4/2P3Q1/PPB4P/R4RK1 w - - 0 9";
        assert_eq!(think(two, "", 10).as_deref(), Some("g3g6"));
    }
    #[test]
    fn finished_games_have_no_move() {
        assert_eq!(think("7k/5Q2/6K1/8/8/8/8/8 b - - 0 9", "", 4), None);
        assert_eq!(think("R5k1/5ppp/8/8/8/8/8/6K1 b - - 0 9", "", 4), None);
    }
    #[test]
    fn survives_the_fifty_move_edge() {
        let f = "4k3/8/8/8/8/3qr3/8/K1R3RB b - - 99 80";
        assert!(think(f, "", 6).is_some());
    }
    #[test]
    fn clock_budget_never_exceeds_the_clock() {
        let p = Chess::default();
        for (ms, inc) in [(50u64, 0u64), (300, 0), (1000, 2000), (180_000, 2000)] {
            let line = format!("wtime {ms} btime {ms} winc {inc} binc {inc}");
            let l = limits(&p, &line.split_whitespace().collect::<Vec<_>>());
            assert!(l.time.unwrap() < Duration::from_millis(ms));
            assert!(l.soft.unwrap() <= l.time.unwrap());
        }
    }
}
