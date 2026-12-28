//! Run read-only hints outside the heartbeat loop. One SELECT is in flight at
//! most; its connection returns to the standby pool only after the child exits.
use crate::dispatch::{Dispatch, CLAIMED, DRAIN, EMPTY, PULSE};
use crate::select::Selection;
use crate::Result;
use std::sync::mpsc::{self, TryRecvError};
use std::time::Instant;

const SELECTOR_PULSE: u8 = 0x90;

pub struct Active {
    schedule: Dispatch,
    lanes: u8,
    selector: Selection,
    handshake: Option<bool>,
    waiting: Option<u8>,
    pub hint_lost: bool,
    retry: Option<u8>,
    request: mpsc::SyncSender<()>,
    response: mpsc::Receiver<Result<u8>>,
}

impl Active {
    pub fn new(
        lanes: u8,
        interval: f64,
        profiles: u8,
        request: mpsc::SyncSender<()>,
        response: mpsc::Receiver<Result<u8>>,
    ) -> Self {
        Self {
            schedule: Dispatch::new(lanes, interval, Instant::now()),
            lanes,
            selector: Selection::new(profiles),
            handshake: None,
            waiting: None,
            hint_lost: false,
            retry: None,
            request,
            response,
        }
    }

    pub fn event(&mut self, byte: u8, now: Instant) -> Result<bool> {
        if byte == SELECTOR_PULSE + self.lanes || byte == PULSE + self.lanes || byte == self.lanes {
            let selected = byte == SELECTOR_PULSE + self.lanes;
            if self.handshake.is_some_and(|prior| prior != selected) {
                return Err("executor protocol changed");
            }
            self.handshake = Some(selected);
            return self
                .schedule
                .event(if selected { PULSE + self.lanes } else { byte }, now);
        }
        if self.handshake == Some(true) {
            let lane = byte & 15;
            match byte & 0xf0 {
                EMPTY | CLAIMED if self.waiting.is_some() || self.retry.is_some() => {
                    return Err("executor responded before dispatch")
                }
                EMPTY => {
                    self.retry = self.selector.attempt(lane)?;
                    if self.retry.is_some() {
                        return Ok(false);
                    }
                }
                CLAIMED => self.selector.claim(lane)?,
                _ => {}
            }
        }
        self.schedule.event(byte, now)
    }

    pub fn command(&mut self, now: Instant) -> Result<Option<u8>> {
        if let Some(retry) = self.retry.take() {
            return Ok(Some(retry));
        }
        if let Some(lane) = self.waiting {
            let mask = match self.response.try_recv() {
                Ok(Err(crate::queue::HINT_LOST)) => {
                    self.waiting = None;
                    self.hint_lost = true;
                    self.schedule.quiesce(lane)?;
                    return Ok(self.schedule.command(now));
                }
                Ok(result) => result?,
                Err(TryRecvError::Empty) => return Ok(None),
                Err(TryRecvError::Disconnected) => return Err("active queue lane stopped"),
            };
            self.waiting = None;
            let command = self.selector.start(lane, mask)?;
            if command.is_none() {
                self.schedule.event(EMPTY + lane, now)?;
            } else {
                return Ok(command);
            }
        }
        match self.schedule.command(now) {
            Some(lane) if lane != DRAIN && self.handshake == Some(true) => {
                self.request
                    .try_send(())
                    .map_err(|_| "active queue lane unavailable")?;
                self.waiting = Some(lane);
                Ok(None)
            }
            command => Ok(command),
        }
    }

    pub fn waiting(&self) -> bool {
        self.waiting.is_some()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;

    #[test]
    fn empty_queue_never_reaches_executor_and_new_work_interrupts_drain() {
        let (send, turn) = mpsc::sync_channel(1);
        let (result, receive) = mpsc::sync_channel(1);
        let mut a = Active::new(2, 0.25, 4, send, receive);
        let t = Instant::now();
        assert_eq!(a.event(0x92, t), Ok(true));
        assert_eq!(a.command(t), Ok(None));
        turn.try_recv().unwrap();
        assert_eq!(a.command(t), Ok(None));
        result.send(Ok(0)).unwrap();
        assert_eq!(a.command(t), Ok(None));
        let t = t + Duration::from_secs(2);
        assert_eq!(a.command(t), Ok(None));
        turn.try_recv().unwrap();
        assert!(a.event(CLAIMED + 1, t).is_err());
        result.send(Ok(0b1010)).unwrap();
        assert_eq!(a.command(t), Ok(Some(0x49)));
        assert_eq!(a.event(EMPTY + 1, t), Ok(false));
        assert_eq!(a.command(t), Ok(Some(0x59)));
        assert_eq!(a.event(CLAIMED + 1, t), Ok(false));
        assert_eq!(a.command(t), Ok(None));
        turn.try_recv().unwrap();
        assert!(a.event(PULSE + 2, t).is_err());
        assert_eq!(a.event(0x31, t), Ok(false));
        result.send(Ok(0)).unwrap();
        assert_eq!(a.command(t), Ok(None));
        let t = t + Duration::from_secs(2);
        assert_eq!(a.command(t), Ok(None));
        turn.try_recv().unwrap();
        result.send(Ok(0)).unwrap();
        assert_eq!(a.command(t), Ok(Some(DRAIN)));
    }

    #[test]
    fn hint_loss_blocks_dispatch_until_every_claim_finishes() {
        for failure in [
            crate::queue::HINT_LOST,
            "scope rejected",
            "restore activation required",
        ] {
            let (send, turn) = mpsc::sync_channel(1);
            let (result, receive) = mpsc::sync_channel(1);
            let mut active = Active::new(3, 0.25, 1, send, receive);
            let now = Instant::now();
            active.event(0x93, now).unwrap();
            for lane in 0..2 {
                assert_eq!(active.command(now), Ok(None));
                turn.try_recv().unwrap();
                result.send(Ok(1)).unwrap();
                assert_eq!(active.command(now), Ok(Some(0x40 + lane)));
                active.event(CLAIMED + lane, now).unwrap();
            }
            assert_eq!(active.command(now), Ok(None));
            turn.try_recv().unwrap();
            result.send(Err(failure)).unwrap();
            if failure != crate::queue::HINT_LOST {
                assert_eq!(active.command(now), Err(failure));
                assert!(!active.hint_lost);
                continue;
            }
            assert_eq!(active.command(now), Ok(None));
            assert!(active.hint_lost);
            let later = now + Duration::from_secs(60);
            active.event(0x31, later).unwrap();
            assert_eq!(active.command(later), Ok(None));
            assert_eq!(active.event(0x93, later), Ok(true));
            active.event(0x30, later).unwrap();
            assert_eq!(active.command(later), Ok(Some(DRAIN)));
            assert_eq!(active.command(later), Ok(None));
            assert!(turn.try_recv().is_err());
        }
    }

    #[test]
    fn legacy_executor_never_receives_profile_commands() {
        let (send, _) = mpsc::sync_channel(1);
        let (_, receive) = mpsc::sync_channel(1);
        let mut a = Active::new(6, 0.25, 1, send, receive);
        let now = Instant::now();
        assert_eq!(a.event(0x86, now), Ok(true));
        assert_eq!(a.command(now), Ok(Some(0)));
        assert_eq!(a.event(0x10, now), Ok(false));
        assert_eq!(a.command(now), Ok(Some(1)));
    }
}
