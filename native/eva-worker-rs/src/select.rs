//! A read-only release hint narrows the next attempt to an existing, sealed
//! runner. The store rechecks the full release and all grants under its lock.
use crate::Result;

const COMMAND: u8 = 0x40;

pub struct Selection {
    count: u8,
    next: [u8; 8],
    turn: Option<Turn>,
}

struct Turn {
    lane: u8,
    remaining: u8,
    offered: Option<u8>,
}

impl Selection {
    pub fn new(count: u8) -> Self {
        Self {
            count,
            next: [0; 8],
            turn: None,
        }
    }

    /// Keep a per-lane cursor. A skipped lock, expired deadline or revoked
    /// grant must not starve other profiles in this same round.
    pub fn start(&mut self, lane: u8, mask: u8) -> Result<Option<u8>> {
        if self.turn.is_some() || lane >= 8 || mask >= 1 << self.count {
            return Err("invalid candidate set");
        }
        self.turn = Some(Turn {
            lane,
            remaining: mask,
            offered: None,
        });
        self.attempt(lane)
    }

    pub fn attempt(&mut self, lane: u8) -> Result<Option<u8>> {
        let turn = self
            .turn
            .as_mut()
            .filter(|t| t.lane == lane)
            .ok_or("unexpected empty lane")?;
        let cursor = self.next[usize::from(lane)];
        for i in 0..self.count {
            let profile = (cursor + i) % self.count;
            let bit = 1 << profile;
            if turn.remaining & bit != 0 {
                turn.remaining &= !bit;
                turn.offered = Some(profile);
                return Ok(Some(COMMAND | (profile << 3) | lane));
            }
        }
        self.turn = None;
        Ok(None)
    }

    pub fn claim(&mut self, lane: u8) -> Result<()> {
        let profile = self
            .turn
            .take()
            .filter(|t| t.lane == lane)
            .and_then(|t| t.offered)
            .ok_or("claim without offer")?;
        self.next[usize::from(lane)] = (profile + 1) % self.count;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn all_masks_follow_round_robin_and_preserve_failed_cursor() {
        for count in 1..=4 {
            for lane in 0..8 {
                for mask in 0..(1 << count) {
                    let mut scheduler = Selection::new(count);
                    for i in 0..count {
                        let mut offered = scheduler.start(lane, mask).unwrap();
                        let available: Vec<u8> = (0..count)
                            .map(|p| (p + i) % count)
                            .filter(|p| mask & (1 << p) != 0)
                            .collect();
                        for p in available {
                            assert_eq!(offered, Some(COMMAND + 8 * p + lane));
                            offered = scheduler.attempt(lane).unwrap();
                        }
                        assert_eq!(offered, None);
                        assert_eq!(
                            scheduler.start(lane, (1 << count) - 1),
                            Ok(Some(COMMAND + 8 * i + lane))
                        );
                        scheduler.claim(lane).unwrap();
                    }
                }
            }
        }
    }

    #[test]
    fn reject_invalid_selections_and_keep_lane_cursors_independent() {
        let mut scheduler = Selection::new(4);
        assert!(scheduler.start(8, 1).is_err());
        assert!(scheduler.start(7, 16).is_err());
        assert!(scheduler.claim(7).is_err());
        assert_eq!(scheduler.start(7, 0b1110), Ok(Some(0x4f)));
        assert!(scheduler.start(6, 1).is_err());
        assert!(scheduler.attempt(6).is_err());
        assert_eq!(scheduler.attempt(7), Ok(Some(0x57)));
        scheduler.claim(7).unwrap();
        assert_eq!(scheduler.start(0, 15), Ok(Some(0x40)));
        scheduler.claim(0).unwrap();
        assert_eq!(scheduler.start(7, 15), Ok(Some(0x5f)));
        scheduler.claim(7).unwrap();
        assert_eq!(scheduler.start(7, 1), Ok(Some(0x47)));
    }
}
