//! Only a complete plan from the installed composition can feed a selector.
//! The executor independently recomposes and compares every lane before use.
use crate::Result;
use serde::{Deserialize, Serialize};

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Release {
    worker_profile_release_sha256: String,
    model_profile_release_sha256: String,
    worker_program_sha256: String,
    engine_release_sha256: String,
    output_schema_sha256: String,
}

impl Release {
    fn valid(&self) -> bool {
        [
            &self.worker_profile_release_sha256,
            &self.model_profile_release_sha256,
            &self.worker_program_sha256,
            &self.engine_release_sha256,
            &self.output_schema_sha256,
        ]
        .iter()
        .all(|value| {
            value.len() == 64
                && value
                    .bytes()
                    .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
        })
    }
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Plan {
    pub tenant: String,
    pub installation: String,
    profiles: Vec<Release>,
    pub lanes: u8,
    pub interval: f64,
    pub port: u16,
    #[serde(skip)]
    pub selectors: String,
}

impl Plan {
    pub fn parse(bytes: &[u8]) -> Result<Self> {
        let mut plan: Self = serde_json::from_slice(bytes).map_err(|_| "invalid plan")?;
        if !(1..=8).contains(&plan.lanes)
            || !(0.05..=5.).contains(&plan.interval)
            || plan.port == 0
            || !(1..=4).contains(&plan.profiles.len())
            || !plan.profiles.iter().all(Release::valid)
        {
            return Err("invalid plan limits or release");
        }
        // This is the ordered JSON array used as the PG parameter for the
        // entire generation. Never rebuild it in a poll or read it from disk.
        plan.selectors = serde_json::to_string(&plan.profiles).map_err(|_| "invalid profiles")?;
        Ok(plan)
    }

    pub fn count(&self) -> u8 {
        self.profiles.len() as u8
    }

    pub fn same_worker(&self, next: &Self) -> bool {
        self.tenant == next.tenant
            && self.installation == next.installation
            && self.port == next.port
            && self.lanes == next.lanes
            && self.interval == next.interval
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn exact_profile_round_trip_and_worker_identity() {
        let profile = json!({
            "worker_profile_release_sha256": "1".repeat(64),
            "model_profile_release_sha256": "2".repeat(64),
            "worker_program_sha256": "3".repeat(64),
            "engine_release_sha256": "4".repeat(64),
            "output_schema_sha256": "5".repeat(64),
        });
        let mut input = json!({
            "tenant":"one", "installation":"two", "lanes":6,
            "interval":0.5, "port":41000, "profiles":[profile.clone()]
        });
        let plan = Plan::parse(input.to_string().as_bytes()).unwrap();
        assert_eq!(serde_json::to_value(&plan).unwrap(), input);
        assert_eq!(
            plan.selectors.parse::<serde_json::Value>().unwrap(),
            input["profiles"]
        );
        for key in profile.as_object().unwrap().keys() {
            for bad in [json!("a".repeat(65)), json!("A".repeat(64)), json!(0)] {
                let mut changed = input.clone();
                changed["profiles"][0][key] = bad;
                assert!(Plan::parse(changed.to_string().as_bytes()).is_err());
            }
        }
        input["profiles"][0]["worker_program_sha256"] = json!("c".repeat(64));
        assert!(plan.same_worker(&Plan::parse(input.to_string().as_bytes()).unwrap()));
        input["lanes"] = json!(5);
        assert!(!plan.same_worker(&Plan::parse(input.to_string().as_bytes()).unwrap()));
        input["profiles"][0]["extra"] = json!("x");
        assert!(Plan::parse(input.to_string().as_bytes()).is_err());
        input["profiles"] = json!([
            profile.clone(),
            profile.clone(),
            profile.clone(),
            profile.clone(),
            profile
        ]);
        assert!(Plan::parse(input.to_string().as_bytes()).is_err());
    }
}
