pub mod bitable_forward;
pub mod config;
pub mod feishu;
pub mod feishu_forward;
pub mod feishu_outbound;
pub mod matcher;
pub mod pjm_forward;
pub mod rate_limit;
pub mod requirement_client;
pub mod routes;
pub mod state;
pub mod wecom;
pub mod wecom_outbound;

pub use config::GatewayConfig;
pub use routes::{
    router, router_with_components, router_with_services, router_with_state_store,
    GatewayComponents,
};

#[derive(Clone, Debug, Eq, PartialEq)]
pub struct RequestContext {
    pub request_id: String,
    pub trace_id: String,
}

#[cfg(test)]
pub(crate) fn test_fixture_id() -> String {
    use std::sync::atomic::{AtomicU64, Ordering};

    static NEXT_ID: AtomicU64 = AtomicU64::new(1);
    let id = NEXT_ID.fetch_add(1, Ordering::Relaxed);
    format!("{id:016x}")
}

#[cfg(test)]
mod tests {
    use super::test_fixture_id;
    use std::{collections::HashSet, sync::Barrier, thread};

    #[test]
    fn test_fixture_ids_are_distinct_across_threads() {
        const CALLERS: usize = 4;
        const IDS_PER_CALLER: usize = 32;
        let start = Barrier::new(CALLERS);

        let ids = thread::scope(|scope| {
            let callers: Vec<_> = (0..CALLERS)
                .map(|_| {
                    scope.spawn(|| -> [String; IDS_PER_CALLER] {
                        start.wait();
                        std::array::from_fn(|_| test_fixture_id())
                    })
                })
                .collect();

            callers
                .into_iter()
                .flat_map(|caller| caller.join().unwrap())
                .collect::<HashSet<_>>()
        });

        assert_eq!(ids.len(), CALLERS * IDS_PER_CALLER);
        assert!(ids
            .iter()
            .all(|id| !id.is_empty() && id.bytes().all(|byte| byte.is_ascii_hexdigit())));
    }
}
