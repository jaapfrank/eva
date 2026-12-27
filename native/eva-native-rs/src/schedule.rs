//! Compile the cyclic release order and bounded idle delays once per worker.
//! PostgreSQL remains the authority for leases and the call fence.
#[no_mangle]
pub extern "C" fn eva_release_order_v1(count: u8, first: u8) -> u32 {
    if !(1..=4).contains(&count) || first >= count {
        return 0;
    }
    let mut order = 0;
    for offset in 0..count {
        order |= u32::from((first + offset) % count + 1) << (offset * 8);
    }
    order
}

#[no_mangle]
pub extern "C" fn eva_worker_wait_v1(interval: f64, multi: u8, streak: u8) -> f64 {
    if !(0.05..=5.0).contains(&interval) || multi > 1 {
        return -1.0;
    }
    if interval < 0.2 || streak <= 4 {
        return interval;
    }
    let ceiling = if multi == 1 { interval.max(0.75) } else { 2.5 };
    let steps = i32::from((streak - 4).min(6));
    ceiling.min(interval * 1.5_f64.powi(steps))
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn rotate_and_back_off() {
        assert_eq!(eva_release_order_v1(4, 2), 0x02010403);
        assert_eq!(eva_release_order_v1(1, 1), 0);
        assert_eq!(eva_worker_wait_v1(0.5, 1, 6), 0.75);
        assert_eq!(eva_worker_wait_v1(0.2, 0, 10), 0.2 * 1.5_f64.powi(6));
        assert_eq!(eva_worker_wait_v1(0.1, 1, 100), 0.1);
    }
}
