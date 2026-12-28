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
