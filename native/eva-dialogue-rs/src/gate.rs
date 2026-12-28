//! Admission of a microphone sample for one wall turn. The caller holds its
//! session lock while applying this decision, including consumption of a sample.
//! A ready sample still needs a fresh identity and privacy check.

const WAIT: i32 = 0;
const READY: i32 = 1;
const OTHER_CLIENT: i32 = 2;
const NO_RESULT: i32 = 3;
const TIMEOUT: i32 = 4;
const EXPIRED: i32 = 5;
const DIFFERENT_TURN: i32 = 6;
const USED: i32 = 7;
const NO_SAMPLE: i32 = 8;

/// No audio, names or handles cross this boundary. Source 0 is absent, 1
/// belongs to the bound microphone, and 2 is a different microphone.
#[no_mangle]
pub extern "C" fn eva_voice_gate_v1(
    latest: f64,
    required: f64,
    claimed: f64,
    source: u8,
    same_turn: u8,
    consume: u8,
    pending: u8,
    unresolved: u8,
    observed: u8,
    expired: u8,
) -> i32 {
    if ![latest, required, claimed].iter().all(|t| t.is_finite())
        || source > 2
        || [same_turn, consume, pending, unresolved, observed, expired]
            .iter()
            .any(|&v| v > 1)
    {
        return NO_RESULT;
    }
    let used = consume != 0 && latest <= claimed;
    let empty = if source == 2 { OTHER_CLIENT } else { NO_RESULT };
    if pending == 0 {
        if source == 1 && latest >= required && unresolved == 0 && same_turn == 1 {
            if !used {
                return READY;
            }
            // A second claim can race ahead of the final measurement.
        } else if observed == 1 {
            return empty;
        }
    }
    if expired == 0 {
        WAIT
    } else if pending == 1 || observed == 1 {
        TIMEOUT
    } else if unresolved == 1 {
        NO_RESULT
    } else if latest < required {
        EXPIRED
    } else if same_turn == 0 {
        DIFFERENT_TURN
    } else if source == 1 && used {
        USED
    } else if source == 2 {
        OTHER_CLIENT
    } else {
        NO_SAMPLE
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_a_current_uncontested_sample_can_be_claimed() {
        for source in 0..=2 {
            for mask in 0..256 {
                let bit = |i: u8| ((mask >> i) & 1_i32) as u8;
                let result = eva_voice_gate_v1(
                    1.,
                    2. * f64::from(bit(6)),
                    f64::from(bit(7)),
                    source,
                    bit(0),
                    bit(1),
                    bit(2),
                    bit(3),
                    bit(4),
                    bit(5),
                );
                let eligible = source == 1
                    && bit(0) == 1
                    && bit(2) + bit(3) + bit(6) == 0
                    && bit(7) * bit(1) == 0;
                assert_eq!(result == READY, eligible);
                assert!(!(result == WAIT && bit(5) == 1));
            }
        }
        for latest in [f64::NAN, f64::INFINITY, f64::NEG_INFINITY] {
            assert_eq!(
                eva_voice_gate_v1(latest, 0., 0., 1, 1, 1, 0, 0, 0, 0),
                NO_RESULT
            );
        }
    }
}

// Compare to the inclusive deadline. Subtraction can turn a 35 s interval
// into 35.000000000000014 on a host with a short uptime.
pub(super) fn fresh(stamp: f64, now: f64, ttl: f64) -> bool {
    stamp.is_finite()
        && now.is_finite()
        && ttl.is_finite()
        && stamp >= 0.
        && ttl >= 0.
        && now >= stamp
        && now <= stamp + ttl
}

/// Decide whether a new observation can replace the display state.
/// 0 = ordinary unknown, 1 = verified household candidate, 2 = household
/// tie, 3 = silence. Only an independent verification can start a window.
/// A hold removes the name and denies the turn. It never grants access.
#[no_mangle]
pub extern "C" fn eva_voice_publication_v1(
    started: f64,
    latest: f64,
    probe: f64,
    now: f64,
    confirmed: f64,
    ttl: f64,
    kind: u8,
    bound: u8,
    continuing: u8,
    same_input: u8,
) -> i32 {
    const IGNORE: i32 = 0;
    const CANCEL_INPUT: i32 = 1;
    const PUBLISH: i32 = 2;
    const CONFIRM: i32 = 3;
    const HOLD: i32 = 4;
    const QUIET: i32 = 5;
    if ![started, latest, probe, now, confirmed, ttl]
        .iter()
        .all(|t| t.is_finite())
        || kind > 3
        || bound > 1
        || continuing > 1
        || same_input > 1
        || (kind == 3 && bound == 0)
    {
        return IGNORE;
    }
    let recent = bound == 1 && continuing == 1 && fresh(confirmed, now, ttl);
    if started < latest.max(probe) {
        return if same_input == 0 && (kind == 3 || (kind == 2 && recent)) {
            CANCEL_INPUT
        } else {
            IGNORE
        };
    }
    match kind {
        1 if bound == 1 => CONFIRM,
        2 | 3 if recent => HOLD,
        3 => QUIET,
        _ => PUBLISH,
    }
}

#[test]
fn only_fresh_evidence_extends_a_display_lease() {
    let next = |kind, now, continuing| {
        eva_voice_publication_v1(now, 0., 0., now, 1., 35., kind, 1, continuing, 0)
    };
    assert_eq!(next(1, 1., 0), 3);
    for kind in [2, 3] {
        assert_eq!(next(kind, 36., 1), 4);
        assert_ne!(next(kind, 36.01, 1), 4);
        assert_ne!(next(kind, 0.99, 1), 4);
        assert_ne!(next(kind, 2., 0), 4);
    }
    assert_eq!(next(0, 2., 1), 2);
    assert_eq!(next(1, f64::NAN, 1), 0);
    assert_eq!(
        eva_voice_publication_v1(1., 2., 0., 3., 1., 35., 2, 1, 1, 0),
        1
    );
    assert_eq!(
        eva_voice_publication_v1(1., 2., 0., 3., 1., 35., 2, 1, 1, 1),
        0
    );
}

#[test]
fn ambiguous_voice_is_held_exactly_through_the_deadline() {
    let confirmed = 111.11_f64;
    let end = confirmed + 35.;
    let check = |now| eva_voice_publication_v1(now, 0., 0., now, confirmed, 35., 2, 1, 1, 0);
    assert_eq!(check(end), 4);
    assert_eq!(check(f64::from_bits(end.to_bits() + 1)), 2);
}
