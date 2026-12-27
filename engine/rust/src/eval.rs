use crate::pst::*;
use shakmaty::{Chess, Color, Position, Role, Square};
pub const VALUES: [i32; 6] = [100, 320, 330, 500, 900, 0];
pub fn idx(r: Role) -> usize {
    match r {
        Role::Pawn => 0,
        Role::Knight => 1,
        Role::Bishop => 2,
        Role::Rook => 3,
        Role::Queen => 4,
        Role::King => 5,
    }
}
pub fn value(r: Role) -> i32 {
    VALUES[idx(r)]
}
pub fn file(s: Square) -> i32 {
    u32::from(s.file()) as i32
}
pub fn rank(s: Square) -> i32 {
    u32::from(s.rank()) as i32
}
pub fn sign(c: Color) -> i32 {
    if c == Color::White {
        1
    } else {
        -1
    }
}
pub fn material(p: &Chess) -> i32 {
    let b = p.board();
    let mut score = 0;
    for c in [Color::White, Color::Black] {
        for r in [
            Role::Pawn,
            Role::Knight,
            Role::Bishop,
            Role::Rook,
            Role::Queen,
        ] {
            score += sign(c) * value(r) * (b.by_piece(r.of(c)).count() as i32);
        }
    }
    score
}
pub fn evaluate(p: &Chess) -> i32 {
    let b = p.board();
    let mut nonpawn = [0; 2];
    for c in [Color::White, Color::Black] {
        for r in [Role::Knight, Role::Bishop, Role::Rook, Role::Queen] {
            nonpawn[if c.is_white() { 0 } else { 1 }] +=
                value(r) * b.by_piece(r.of(c)).count() as i32;
        }
    }
    let et = 1.0 - (nonpawn[0].max(nonpawn[1]) as f64 / 3200.0).min(1.0);
    let mut score = 0;
    for (sq, pc) in b.iter() {
        let (r, f) = (rank(sq), file(sq));
        let i = if pc.color.is_white() { 7 - r } else { r } as usize;
        let j = f as usize;
        let pst = match pc.role {
            Role::Pawn => {
                (PAWN_MID_PST[i][j] as f64 * (1. - et) + PAWN_END_PST[i][j] as f64 * et) as i32
            }
            Role::King => {
                (KING_MID_PST[i][j] as f64 * (1. - et) + KING_END_PST[i][j] as f64 * et) as i32
            }
            Role::Knight => KNIGHT_PST[i][j],
            Role::Bishop => BISHOP_PST[i][j],
            Role::Rook => ROOK_PST[i][j],
            Role::Queen => QUEEN_PST[i][j],
        };
        score += sign(pc.color) * (value(pc.role) + pst);
        if p.fullmoves().get() <= 10 {
            if pc.role == Role::Pawn {
                if (r == 3 && (2..=5).contains(&f)) || (r == 4 && (3..=4).contains(&f)) {
                    score += sign(pc.color) * 45;
                }
                if (r == 3 || r == 4) && (f == 3 || f == 4) {
                    score += sign(pc.color) * 25;
                }
                if (r == 2 || r == 5) && [0, 2, 5, 7].contains(&f) {
                    score -= sign(pc.color) * 35;
                }
            } else if matches!(pc.role, Role::Knight | Role::Bishop)
                && r != if pc.color.is_white() { 0 } else { 7 }
            {
                score += sign(pc.color) * 8;
            }
        }
    }
    let passed = [0, 10, 15, 25, 40, 60, 90, 0];
    for c in [Color::White, Color::Black] {
        let s = sign(c);
        let own = b.by_piece(Role::Pawn.of(c));
        let opp = b.by_piece(Role::Pawn.of(!c));
        for sq in own {
            let (r, f) = (rank(sq), file(sq));
            if !opp
                .into_iter()
                .any(|t| (file(t) - f).abs() <= 1 && (rank(t) - r) * s > 0)
            {
                score += s * passed[if c.is_white() { r } else { 7 - r } as usize];
            }
        }
        if b.by_piece(Role::Bishop.of(c)).count() >= 2 {
            score += s * 30;
        }
        for sq in b.by_piece(Role::Rook.of(c)) {
            let f = file(sq);
            if !own.into_iter().any(|x| file(x) == f) {
                score += s * 10;
                if !opp.into_iter().any(|x| file(x) == f) {
                    score += s * 10;
                }
            }
        }
        for sq in b.by_piece(Role::Knight.of(c)) {
            let (r, f) = (rank(sq), file(sq));
            if (if c.is_white() { r >= 3 } else { r <= 4 })
                && own
                    .into_iter()
                    .any(|x| rank(x) == r - s && (file(x) - f).abs() == 1)
                && !opp
                    .into_iter()
                    .any(|x| rank(x) == r - s && (file(x) - f).abs() == 1)
            {
                score += s * 15;
            }
        }
        if let Some(k) = b.king_of(c) {
            score += s
                * 8
                * own
                    .into_iter()
                    .filter(|x| rank(*x) == rank(k) + s && (file(*x) - file(k)).abs() <= 1)
                    .count() as i32;
        }
    }
    score
}
