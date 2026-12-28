//! Active generation scheduler. Only slot numbers and state transitions travel
//! through the inherited socket. The scoped store retains every claim and fence.
use crate::Result;
use std::time::{Duration, Instant};

pub const CLAIMED: u8 = 0x10;
pub const EMPTY: u8 = 0x20;
const FINISHED: u8 = 0x30;
pub const PULSE: u8 = 0x80;
pub const DRAIN: u8 = 0xff;
const KEEP_WARM: Duration = Duration::from_secs(2);

#[derive(PartialEq)]
enum Phase {
    Waiting,
    Active,
    Quiescing,
    Drain,
    Closing,
}

pub struct Dispatch {
    lanes: u8,
    next: u8,
    polling: Option<u8>,
    busy: u8,
    interval: f64,
    streak: u8,
    after: Instant,
    idle: Option<Instant>,
    phase: Phase,
}

impl Dispatch {
    pub fn new(lanes: u8, interval: f64, now: Instant) -> Self {
        Self {
            lanes,
            next: 0,
            polling: None,
            busy: 0,
            interval,
            streak: 0,
            after: now,
            idle: None,
            phase: Phase::Waiting,
        }
    }

    /// The heartbeat counts actual pending lane tasks in the executor event
    /// loop. A legacy executor reports a plain count and schedules itself.
    pub fn event(&mut self, byte: u8, now: Instant) -> Result<bool> {
        if byte == PULSE + self.lanes {
            if self.phase == Phase::Waiting {
                self.phase = Phase::Active;
            }
            return Ok(true);
        }
        if self.phase == Phase::Waiting && byte == self.lanes {
            return Ok(true);
        }
        let lane = byte & 15;
        if lane >= self.lanes
            || !(self.phase == Phase::Active
                || (self.phase == Phase::Quiescing && byte & 0xf0 == FINISHED))
        {
            return Err("invalid executor state");
        }
        match byte & 0xf0 {
            CLAIMED if self.polling == Some(lane) => {
                self.busy |= 1 << lane;
                self.polling = None;
                self.idle = None;
                self.streak = 0;
            }
            FINISHED if self.busy & (1 << lane) != 0 => {
                self.busy &= !(1 << lane);
                self.after = now;
            }
            EMPTY if self.polling == Some(lane) => {
                self.polling = None;
                self.streak = self.streak.saturating_add(1);
                // Only multi-lane workers can have a busy lane alongside
                // an empty poll. Match the executor's maximum idle interval.
                let mut delay = self.interval;
                if self.interval >= 0.2 && self.streak > 4 {
                    let ceiling = if self.lanes > 1 { delay.max(0.75) } else { 2.5 };
                    delay =
                        (delay * 1.5_f64.powi(i32::from((self.streak - 4).min(6)))).min(ceiling);
                }
                self.after = now + Duration::from_secs_f64(delay);
                if self.busy == 0 {
                    let until = *self.idle.get_or_insert(now + KEEP_WARM);
                    // A final empty poll at the deadline rules out a claim
                    // arriving during the warm window.
                    if now >= until {
                        self.phase = Phase::Drain;
                    }
                    self.after = self.after.min(until);
                }
            }
            _ => return Err("unexpected executor event"),
        }
        Ok(false)
    }

    /// The reserved poll has not reached the executor. Retire that poll
    /// and wait for every *confirmed* claim to finish before sending DRAIN.
    pub fn quiesce(&mut self, lane: u8) -> Result<()> {
        if self.phase != Phase::Active || self.polling != Some(lane) {
            return Err("unmatched queue read");
        }
        self.polling = None;
        self.phase = Phase::Quiescing;
        Ok(())
    }

    pub fn command(&mut self, now: Instant) -> Option<u8> {
        if self.phase == Phase::Drain || (self.phase == Phase::Quiescing && self.busy == 0) {
            self.phase = Phase::Closing;
            return Some(DRAIN);
        }
        if self.phase != Phase::Active || self.polling.is_some() || now < self.after {
            return None;
        }
        for _ in 0..self.lanes {
            let lane = self.next;
            self.next = (self.next + 1) % self.lanes;
            if self.busy & (1 << lane) == 0 {
                self.polling = Some(lane);
                return Some(lane);
            }
        }
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn exclusive_polls_and_parallel_execution() {
        let t = Instant::now();
        for n in 1..=8 {
            let mut d = Dispatch::new(n, 0.25, t);
            assert_eq!(d.command(t), None);
            assert_eq!(d.event(n, t), Ok(true));
            assert_eq!(d.command(t), None);
            assert_eq!(d.event(PULSE + n, t), Ok(true));
            for i in 0..n {
                assert_eq!(d.command(t), Some(i));
                assert_eq!(d.command(t), None);
                assert_eq!(d.event(CLAIMED + i, t), Ok(false));
            }
            assert_eq!(d.command(t + KEEP_WARM), None);
            for i in (0..n).rev() {
                d.event(FINISHED + i, t).unwrap();
            }
            assert_eq!(d.command(t), Some(0));
            d.event(EMPTY, t).unwrap();
            assert_eq!(d.command(t), None);
            let last = d.command(t + KEEP_WARM).unwrap();
            assert_eq!(last, 1 % n);
            d.event(EMPTY + last, t + KEEP_WARM).unwrap();
            assert_eq!(d.command(t + KEEP_WARM), Some(DRAIN));
            assert_eq!(d.command(t + KEEP_WARM), None);
        }
    }
    #[test]
    fn claims_reset_drain_only_after_empty_and_never_while_busy() {
        let t = Instant::now();
        let mut d = Dispatch::new(2, 0.25, t);
        d.event(PULSE + 2, t).unwrap();
        assert_eq!(d.command(t), Some(0));
        d.event(EMPTY, t).unwrap();
        let t = t + Duration::from_millis(300);
        assert_eq!(d.command(t), Some(1));
        assert_eq!(d.command(t + KEEP_WARM), None);
        d.event(CLAIMED + 1, t).unwrap();
        assert_eq!(d.command(t), Some(0));
        d.event(EMPTY, t).unwrap();
        let t = t + KEEP_WARM;
        assert_eq!(d.command(t), Some(0));
        d.event(FINISHED + 1, t).unwrap();
        d.event(EMPTY, t).unwrap();
        assert_eq!(d.command(t), None);
        assert_eq!(d.command(t + KEEP_WARM), Some(1));
        d.event(EMPTY + 1, t + KEEP_WARM).unwrap();
        assert_eq!(d.command(t + KEEP_WARM), Some(DRAIN));
    }
    #[test]
    fn rejects_unexpected_events() {
        let t = Instant::now();
        let mut d = Dispatch::new(2, 0.25, t);
        for b in [0, PULSE + 1, CLAIMED, EMPTY, FINISHED, DRAIN] {
            assert!(d.event(b, t).is_err());
        }
        d.event(PULSE + 2, t).unwrap();
        assert_eq!(d.command(t), Some(0));
        for b in [0, 2, CLAIMED + 1, EMPTY + 1, FINISHED, DRAIN] {
            assert!(d.event(b, t).is_err());
        }
    }
}
