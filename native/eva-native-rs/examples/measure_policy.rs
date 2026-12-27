//! Same hot-path inputs as development/tools/measure_rust_calls.py, with typed values.
//! Measure the compiled rules directly, without calling through Python or the C ABI.
use eva_native_rs::{
    decide_access, decide_background_budget, AccessContext, BudgetConfig, BudgetRequest,
    BudgetState, Decision, PrincipalRole, ResourceKind,
};
use std::hint::black_box;
use std::time::Instant;

fn measure(label: &str, check: impl Fn() -> Decision) {
    const COUNT: usize = 10_000_000;
    let mut samples = [0; 5];
    for ns in &mut samples {
        let start = Instant::now();
        let mut allowed = 0;
        for _ in 0..COUNT {
            allowed += usize::from(black_box(check()) == Decision::Allow);
        }
        *ns = start.elapsed().as_nanos();
        assert_eq!(allowed, COUNT);
    }
    samples.sort_unstable();
    println!("{label}: {:.2} ns/call", samples[2] as f64 / COUNT as f64);
}

fn main() {
    let ctx = AccessContext {
        role: PrincipalRole::Family,
        person_id: 7,
        guest_shield: false,
        mandate_valid: false,
    };
    let resource = ResourceKind::PersonMemory(7);
    let cfg = BudgetConfig {
        max_tokens: 1024,
        max_steps: 3,
        min_cooldown_sec: 10,
    };
    let state = BudgetState {
        tokens_spent: 128,
        steps_taken: 1,
    };
    let request = BudgetRequest {
        requested_tokens: 256,
        elapsed_cooldown_sec: 12,
        duplicate_payload: false,
    };
    measure("core/access", || {
        decide_access(black_box(ctx), black_box(resource))
    });
    measure("background/budget", || {
        decide_background_budget(black_box(cfg), black_box(state), black_box(request))
    });
}
