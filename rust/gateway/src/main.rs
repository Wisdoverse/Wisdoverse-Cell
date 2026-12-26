use std::env;
use std::net::SocketAddr;

use std::sync::Arc;

use tracing::{info, warn};
use tracing_subscriber::{filter::filter_fn, fmt, prelude::*, EnvFilter};
use wisdoverse_cell_rust_gateway::{
    bitable_forward::{
        BitableActionForwarder, HttpBitableActionForwarder, NoopBitableActionForwarder,
    },
    feishu_forward::{ChatAgent, HttpChatAgent},
    feishu_outbound::{FeishuApiClient, FeishuMessenger, NoopFeishuMessenger},
    pjm_forward::{HttpPjmActionForwarder, NoopPjmActionForwarder, PjmActionForwarder},
    requirement_client::RequirementClient,
    router_with_components,
    routes::MAX_CHAT_TURNS,
    state::{GatewayStateStore, InMemoryStateStore, RedisStateStore},
    wecom_outbound::{NoopWecomMessenger, WecomApiClient, WecomMessenger},
    GatewayComponents, GatewayConfig,
};

#[tokio::main]
async fn main() {
    let config = GatewayConfig::from_env();
    init_tracing(&config);

    let addr = SocketAddr::from(([0, 0, 0, 0], config.server_port));
    let state_store = build_state_store(&config).await;
    let requirement_client = build_requirement_client(&config);
    let bitable_forwarder = build_bitable_forwarder(&config);
    let chat_agent = build_chat_agent(&config);
    let feishu_messenger = build_feishu_messenger(&config);
    let pjm_forwarder = build_pjm_forwarder(&config);
    let wecom_messenger = build_wecom_messenger(&config);
    let components = GatewayComponents {
        requirement_client,
        bitable_forwarder,
        chat_agent,
        feishu_messenger,
        pjm_forwarder,
        wecom_messenger,
        ..GatewayComponents::default()
    };
    let chat_turns = components.chat_turns.clone();
    let app = router_with_components(config.clone(), state_store, components);
    let listener = tokio::net::TcpListener::bind(addr)
        .await
        .unwrap_or_else(|_| panic!("bind rust gateway listener"));

    info!(port = config.server_port, "starting rust gateway");

    let server = axum::serve(listener, app)
        .with_graceful_shutdown(shutdown_signal())
        .await;
    let _drained = chat_turns
        .acquire_many(MAX_CHAT_TURNS)
        .await
        .expect("drain Feishu private chat tasks");
    server.unwrap_or_else(|_| panic!("run rust gateway"));
}

async fn build_state_store(config: &GatewayConfig) -> Arc<dyn GatewayStateStore> {
    match RedisStateStore::from_addr(&config.redis_addr) {
        Ok(store) => {
            if store.ping().await.is_err() {
                warn!("redis unavailable, using in-memory gateway state");
                Arc::new(InMemoryStateStore::new())
            } else {
                info!("redis state store connected");
                Arc::new(store)
            }
        }
        Err(_) => {
            warn!("redis configuration invalid, using in-memory gateway state");
            Arc::new(InMemoryStateStore::new())
        }
    }
}

fn build_requirement_client(config: &GatewayConfig) -> Option<RequirementClient> {
    let timeout = config.grpc_timeout_duration();
    match RequirementClient::connect_lazy(&config.grpc_ai_service_addr, timeout) {
        Ok(client) => Some(client),
        Err(_) => {
            warn!("requirement gRPC client configuration invalid");
            None
        }
    }
}

fn build_feishu_messenger(config: &GatewayConfig) -> Arc<dyn FeishuMessenger> {
    if !has_feishu_app_credentials(config) {
        warn!("feishu outbound client is not configured");
        return Arc::new(NoopFeishuMessenger);
    }

    Arc::new(FeishuApiClient::new(
        config.feishu_app_id.clone(),
        config.feishu_app_secret.clone(),
        config.feishu_open_api_base_url.clone(),
    ))
}

fn has_feishu_app_credentials(config: &GatewayConfig) -> bool {
    !config.feishu_app_id.trim().is_empty() && !config.feishu_app_secret.trim().is_empty()
}

fn build_chat_agent(config: &GatewayConfig) -> Option<Arc<dyn ChatAgent>> {
    if config.feishu_chat_agent_addr.trim().is_empty() {
        warn!("Feishu Chat Agent is not configured");
        return None;
    }
    if !has_feishu_app_credentials(config) {
        return None;
    }

    Some(Arc::new(HttpChatAgent::new(
        &config.feishu_chat_agent_addr,
        config.feishu_internal_service_key.clone(),
        env::var("PM_API_KEY").unwrap_or_default(),
    )))
}

fn build_bitable_forwarder(config: &GatewayConfig) -> Arc<dyn BitableActionForwarder> {
    if config.feishu_chat_agent_addr.is_empty() {
        warn!("feishu bitable action forwarder is not configured");
        return Arc::new(NoopBitableActionForwarder);
    }

    Arc::new(HttpBitableActionForwarder::new(
        config.feishu_chat_agent_addr.clone(),
        config.feishu_internal_service_key.clone(),
        env::var("PM_API_KEY").unwrap_or_default(),
    ))
}

fn build_pjm_forwarder(config: &GatewayConfig) -> Arc<dyn PjmActionForwarder> {
    if config.feishu_pjm_agent_addr.is_empty() {
        warn!("pjm-agent action forwarder is not configured");
        return Arc::new(NoopPjmActionForwarder);
    }

    Arc::new(HttpPjmActionForwarder::with_api_key(
        config.feishu_pjm_agent_addr.clone(),
        config.feishu_internal_service_key.clone(),
        env::var("PM_API_KEY").unwrap_or_default(),
    ))
}

fn build_wecom_messenger(config: &GatewayConfig) -> Arc<dyn WecomMessenger> {
    if config.wecom_corp_id.is_empty()
        || config.wecom_agent_id.is_empty()
        || config.wecom_secret.is_empty()
    {
        warn!("wecom outbound client is not configured");
        return Arc::new(NoopWecomMessenger);
    }

    let Ok(agent_id) = config.wecom_agent_id.parse::<u64>() else {
        warn!("wecom outbound client has invalid agent id");
        return Arc::new(NoopWecomMessenger);
    };

    Arc::new(WecomApiClient::new(
        config.wecom_corp_id.clone(),
        agent_id,
        config.wecom_secret.clone(),
        config.wecom_api_base_url.clone(),
    ))
}

fn init_tracing(config: &GatewayConfig) {
    let filter = EnvFilter::try_from_default_env()
        .or_else(|_| EnvFilter::try_new(&config.log_level))
        .unwrap_or_else(|_| EnvFilter::new("info"));

    // Dependency events may contain request data or credentials.
    let gateway_targets = filter_fn(|metadata| {
        metadata
            .target()
            .strip_prefix(env!("CARGO_CRATE_NAME"))
            .is_some_and(|suffix| suffix.is_empty() || suffix.starts_with("::"))
    });
    let subscriber = tracing_subscriber::registry()
        .with(gateway_targets)
        .with(filter);
    if config.log_format.eq_ignore_ascii_case("json") {
        subscriber.with(fmt::layer().json()).init();
    } else {
        subscriber.with(fmt::layer()).init();
    }
}

async fn shutdown_signal() {
    let ctrl_c = async {
        if tokio::signal::ctrl_c().await.is_err() {
            warn!("failed to install ctrl-c handler");
        }
    };

    #[cfg(unix)]
    let terminate = async {
        match tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate()) {
            Ok(mut signal) => {
                signal.recv().await;
            }
            Err(_) => warn!("failed to install terminate handler"),
        }
    };

    #[cfg(not(unix))]
    let terminate = std::future::pending::<()>();

    tokio::select! {
        _ = ctrl_c => {},
        _ = terminate => {},
    }

    info!("shutting down rust gateway");
}

#[cfg(test)]
mod tests {
    use super::{build_chat_agent, GatewayConfig};

    #[test]
    fn chat_agent_requires_feishu_app_credentials() {
        let mut config = GatewayConfig::from_lookup(|_| None);
        config.feishu_chat_agent_addr = "127.0.0.1:8013".to_owned();
        assert!(build_chat_agent(&config).is_none());

        config.feishu_app_id = "test-app".to_owned();
        assert!(build_chat_agent(&config).is_none());

        config.feishu_app_secret = "test-secret".to_owned();
        assert!(build_chat_agent(&config).is_some());
    }
}
