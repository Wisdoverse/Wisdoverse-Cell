use axum::{
    body::{Bytes, HttpBody},
    extract::{Extension, MatchedPath, Query, State},
    http::{
        header::{HeaderName, HeaderValue, CONTENT_LENGTH},
        HeaderMap, Method, Request, StatusCode,
    },
    middleware::{self, Next},
    response::{IntoResponse, Response},
    routing::{get, post},
    Json, Router,
};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, HashMap},
    sync::{
        atomic::{AtomicU64, Ordering},
        Arc,
    },
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};
use tokio::{sync::Semaphore, time::timeout};
use tracing::{event, info, warn, Level};

pub use crate::RequestContext;

use crate::{
    bitable_forward::{BitableActionForwarder, BitableError, NoopBitableActionForwarder},
    config::GatewayConfig,
    feishu,
    feishu_forward::ChatAgent,
    feishu_outbound::{
        build_bitable_duplicate_card, build_bitable_error_card, build_bitable_uncertain_card,
        build_decomposition_action_result_card, build_decomposition_error_card, build_help_card,
        build_operation_result_card, build_private_chat_reply_card, build_requirements_list_card,
        build_requirements_search_card, CardRequirement, FeishuMessenger, NoopFeishuMessenger,
    },
    matcher::{is_command, MatchType, Matcher, SkillMatch},
    pjm_forward::{NoopPjmActionForwarder, PjmActionForwarder, PjmForwardError},
    rate_limit::RateLimiter,
    requirement_client::RequirementClient,
    state::{Deduplicator, GatewayStateStore, InMemoryStateStore, SessionManager},
    wecom::WecomCrypto,
    wecom_outbound::{
        build_error_text, build_help_markdown as build_wecom_help_markdown,
        build_operation_text as build_wecom_operation_text,
        build_requirements_markdown as build_wecom_requirements_markdown,
        build_requirements_search_markdown as build_wecom_requirements_search_markdown,
        build_template_card_result as build_wecom_template_card_result, NoopWecomMessenger,
        WecomMessenger, WecomRequirement,
    },
};

pub const VERSION: &str = "0.1.0-rust";
pub const MAX_CHAT_TURNS: u32 = 16;
static REQUEST_COUNTER: AtomicU64 = AtomicU64::new(1);
static X_REQUEST_ID: HeaderName = HeaderName::from_static("x-request-id");
static X_TRACE_ID: HeaderName = HeaderName::from_static("x-trace-id");

#[derive(Clone)]
pub struct AppState {
    pub config: Arc<GatewayConfig>,
    pub state_store: Arc<dyn GatewayStateStore>,
    pub requirement_client: Option<RequirementClient>,
    pub matcher: Matcher,
    pub deduplicator: Deduplicator,
    pub session_manager: SessionManager,
    pub bitable_forwarder: Arc<dyn BitableActionForwarder>,
    pub chat_agent: Option<Arc<dyn ChatAgent>>,
    pub chat_turns: Arc<Semaphore>,
    pub feishu_messenger: Arc<dyn FeishuMessenger>,
    pub pjm_forwarder: Arc<dyn PjmActionForwarder>,
    pub wecom_messenger: Arc<dyn WecomMessenger>,
}

pub struct GatewayComponents {
    pub requirement_client: Option<RequirementClient>,
    pub bitable_forwarder: Arc<dyn BitableActionForwarder>,
    pub chat_agent: Option<Arc<dyn ChatAgent>>,
    pub chat_turns: Arc<Semaphore>,
    pub feishu_messenger: Arc<dyn FeishuMessenger>,
    pub pjm_forwarder: Arc<dyn PjmActionForwarder>,
    pub wecom_messenger: Arc<dyn WecomMessenger>,
}

impl Default for GatewayComponents {
    fn default() -> Self {
        Self {
            requirement_client: None,
            bitable_forwarder: Arc::new(NoopBitableActionForwarder),
            chat_agent: None,
            chat_turns: Arc::new(Semaphore::new(MAX_CHAT_TURNS as usize)),
            feishu_messenger: Arc::new(NoopFeishuMessenger),
            pjm_forwarder: Arc::new(NoopPjmActionForwarder),
            wecom_messenger: Arc::new(NoopWecomMessenger),
        }
    }
}

#[derive(Debug, Serialize)]
struct HealthResponse {
    status: &'static str,
    version: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    services: Option<BTreeMap<&'static str, String>>,
}

#[derive(Debug, Deserialize)]
struct FeishuWebhookRequest {
    #[serde(default)]
    r#type: String,
    #[serde(default)]
    challenge: String,
    #[serde(default)]
    action: Value,
    #[serde(default)]
    event: Value,
    #[serde(default)]
    header: Option<FeishuEventHeader>,
}

#[derive(Debug, Deserialize)]
struct FeishuEventHeader {
    #[serde(default)]
    event_id: String,
    #[serde(default)]
    event_type: String,
}

#[derive(Debug, Deserialize)]
struct FeishuCardActionTriggerEvent {
    operator: FeishuCardActionOperator,
    action: FeishuCardActionDetail,
}

#[derive(Debug, Deserialize)]
struct FeishuCardActionOperator {
    #[serde(default)]
    open_id: String,
}

#[derive(Debug, Deserialize)]
struct FeishuLegacyCardAction {
    #[serde(default)]
    open_id: String,
    action: FeishuCardActionDetail,
}

#[derive(Debug, Deserialize)]
struct FeishuCardActionDetail {
    #[serde(default)]
    value: Value,
    #[serde(default)]
    form_value: Value,
}

#[derive(Debug)]
struct FeishuCardActionContext {
    action_type: String,
    requirement_id: String,
    operator_id: String,
    action_value: Value,
    form_value: Value,
}

#[derive(Debug, Deserialize)]
struct EncryptedWebhookRequest {
    #[serde(default)]
    encrypt: String,
}

pub fn router(config: GatewayConfig) -> Router {
    router_with_state_store(config, Arc::new(InMemoryStateStore::new()))
}

pub fn router_with_state_store(
    config: GatewayConfig,
    state_store: Arc<dyn GatewayStateStore>,
) -> Router {
    router_with_services(config, state_store, None)
}

pub fn router_with_services(
    config: GatewayConfig,
    state_store: Arc<dyn GatewayStateStore>,
    requirement_client: Option<RequirementClient>,
) -> Router {
    router_with_components(
        config,
        state_store,
        GatewayComponents {
            requirement_client,
            ..GatewayComponents::default()
        },
    )
}

pub fn router_with_components(
    config: GatewayConfig,
    state_store: Arc<dyn GatewayStateStore>,
    components: GatewayComponents,
) -> Router {
    let GatewayComponents {
        requirement_client,
        bitable_forwarder,
        chat_agent,
        chat_turns,
        feishu_messenger,
        pjm_forwarder,
        wecom_messenger,
    } = components;
    let deduplicator = Deduplicator::new(state_store.clone(), Duration::from_secs(10));
    let session_manager = SessionManager::new(state_store.clone(), Duration::from_secs(5 * 60));
    let state = AppState {
        config: Arc::new(config),
        state_store,
        requirement_client,
        matcher: Matcher::new(),
        deduplicator,
        session_manager,
        bitable_forwarder,
        chat_agent,
        chat_turns,
        feishu_messenger,
        pjm_forwarder,
        wecom_messenger,
    };

    let rate_limiter = RateLimiter::from_config(&state.config);

    Router::new()
        .route("/health", get(health))
        .route("/ready", get(ready))
        .route("/api/feishu/webhook", post(feishu_webhook))
        .route("/api/wecom/webhook", get(wecom_verify).post(wecom_webhook))
        .route("/webhook/feishu", post(feishu_webhook))
        .route("/webhook/wecom", get(wecom_verify).post(wecom_webhook))
        .with_state(state)
        .layer(middleware::from_fn_with_state(
            rate_limiter,
            rate_limit_middleware,
        ))
        .layer(middleware::from_fn(request_context_middleware))
}

async fn request_context_middleware(
    mut request: Request<axum::body::Body>,
    next: Next,
) -> Response {
    let started_at = Instant::now();
    let method = match *request.method() {
        Method::GET => "GET",
        Method::HEAD => "HEAD",
        Method::POST => "POST",
        Method::PUT => "PUT",
        Method::DELETE => "DELETE",
        Method::CONNECT => "CONNECT",
        Method::OPTIONS => "OPTIONS",
        Method::TRACE => "TRACE",
        Method::PATCH => "PATCH",
        _ => "OTHER",
    };
    let matched_path = request.extensions().get::<MatchedPath>().cloned();
    let path = matched_path
        .as_ref()
        .map_or("unmatched", MatchedPath::as_str);
    let (context, log_id) = request_context_from_headers(request.headers());

    request.extensions_mut().insert(context.clone());

    let mut response = next.run(request).await;
    insert_header(response.headers_mut(), &X_REQUEST_ID, &context.request_id);
    insert_header(response.headers_mut(), &X_TRACE_ID, &context.trace_id);

    let status = response.status().as_u16();
    let latency_ms = u64::try_from(started_at.elapsed().as_millis()).unwrap_or(u64::MAX);
    let body_size = response
        .headers()
        .get(CONTENT_LENGTH)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.parse::<u64>().ok())
        .or_else(|| response.body().size_hint().exact())
        .unwrap_or_default();

    macro_rules! completed {
        ($level:expr) => {
            event!(
                $level,
                status,
                method,
                path,
                body_size,
                latency_ms,
                request_id = log_id.as_str(),
                trace_id = log_id.as_str(),
                "request completed"
            )
        };
    }

    match status {
        500..=599 => completed!(Level::ERROR),
        400..=499 => completed!(Level::WARN),
        _ => completed!(Level::INFO),
    }

    response
}

async fn rate_limit_middleware(
    State(rate_limiter): State<RateLimiter>,
    request: Request<axum::body::Body>,
    next: Next,
) -> Response {
    rate_limiter.acquire().await;
    next.run(request).await
}

fn request_context_from_headers(headers: &HeaderMap) -> (RequestContext, String) {
    let log_id = generate_request_id();
    let request_id = header_string(headers, &X_REQUEST_ID).unwrap_or_else(|| log_id.clone());
    let trace_id = header_string(headers, &X_TRACE_ID).unwrap_or_else(|| request_id.clone());

    (
        RequestContext {
            request_id,
            trace_id,
        },
        log_id,
    )
}

fn header_string(headers: &HeaderMap, name: &HeaderName) -> Option<String> {
    headers
        .get(name)
        .and_then(|value| value.to_str().ok())
        .map(str::trim)
        .filter(|value| !value.is_empty())
        .map(ToOwned::to_owned)
}

fn insert_header(headers: &mut HeaderMap, name: &HeaderName, value: &str) {
    if let Ok(value) = HeaderValue::from_str(value) {
        headers.insert(name, value);
    }
}

fn generate_request_id() -> String {
    let millis = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_millis())
        .unwrap_or_default();
    let counter = REQUEST_COUNTER.fetch_add(1, Ordering::Relaxed);
    format!("req_{millis:x}_{counter:x}")
}

async fn health() -> Json<HealthResponse> {
    Json(HealthResponse {
        status: "ok",
        version: VERSION,
        services: None,
    })
}

async fn ready(State(state): State<AppState>) -> Json<HealthResponse> {
    let mut services = BTreeMap::new();
    services.insert(
        "ai_service",
        format!("configured: {}", state.config.grpc_ai_service_addr),
    );
    services.insert("redis", format!("configured: {}", state.config.redis_addr));

    let mut status = "ok";
    if let Some(client) = state.requirement_client {
        match client.health_check().await {
            Ok(response) if response.healthy => {
                services.insert(
                    "requirement_service",
                    format!("healthy: {}", response.version),
                );
            }
            Ok(response) => {
                status = "degraded";
                services.insert(
                    "requirement_service",
                    format!("unhealthy: {}", response.version),
                );
            }
            Err(err) => {
                status = "degraded";
                services.insert("requirement_service", format!("error: {}", err.code()));
            }
        }
    }

    Json(HealthResponse {
        status,
        version: VERSION,
        services: Some(services),
    })
}

async fn feishu_webhook(
    State(state): State<AppState>,
    Extension(context): Extension<RequestContext>,
    headers: HeaderMap,
    body: Bytes,
) -> Response {
    let (parse_body, encrypted_body) = match decrypt_feishu_body(&body, &state.config) {
        Ok(result) => result,
        Err(response) => return *response,
    };

    let payload: FeishuWebhookRequest = match serde_json::from_slice(&parse_body) {
        Ok(payload) => payload,
        Err(_) => {
            return (
                StatusCode::BAD_REQUEST,
                Json(json!({ "code": -1, "msg": "invalid json" })),
            )
                .into_response();
        }
    };

    if let Err(response) =
        verify_feishu_request(&headers, &body, &state.config, &payload, encrypted_body)
    {
        return *response;
    }

    if payload.r#type == "url_verification" {
        return Json(json!({ "challenge": payload.challenge })).into_response();
    }

    if let Some(header) = payload.header.as_ref() {
        if header.event_type == "im.message.receive_v1" && state.config.feishu_verify_signature {
            handle_feishu_message_event(&state, header, &payload.event, context).await;
        } else if header.event_type == "card.action.trigger" {
            return handle_feishu_card_action_trigger(&state, &payload.event).await;
        }
        return Json(json!({ "code": 0 })).into_response();
    }

    if payload.r#type == "card_action" || !payload.action.is_null() {
        return handle_feishu_legacy_card_action(&state, &parse_body).await;
    }

    if payload.r#type == "event_callback" {
        return Json(json!({ "code": 0 })).into_response();
    }

    Json(json!({ "code": 0 })).into_response()
}

async fn handle_feishu_message_event(
    state: &AppState,
    header: &FeishuEventHeader,
    payload: &Value,
    context: RequestContext,
) {
    let Ok(event) = serde_json::from_value::<feishu::MessageEvent>(payload.clone()) else {
        return;
    };
    let content =
        feishu::parse_message_content(&event.message.message_type, &event.message.content);
    let skill_match = state.matcher.match_message(&content);
    let has_user_actor = payload["sender"]["sender_type"] == "user"
        && is_valid_feishu_id(&event.sender.sender_id.open_id);
    if !has_user_actor && skill_match.is_some() {
        return;
    }

    if skill_match.is_none()
        && has_user_actor
        && payload["message"]["chat_type"] == "p2p"
        && event.message.message_type == "text"
        && is_valid_feishu_id(&event.message.chat_id)
        && is_valid_feishu_id(&event.message.message_id)
    {
        if let (Some(chat_agent), Some(message)) = (
            state.chat_agent.clone(),
            feishu::private_chat_text(&event.message.content).filter(|message| {
                !is_command(message) && state.matcher.match_message(message).is_none()
            }),
        ) {
            let Ok(permit) = state.chat_turns.clone().try_acquire_owned() else {
                warn!("Feishu private chat capacity exhausted");
                return;
            };
            let state = state.clone();
            let event_id = header.event_id.clone();
            tokio::spawn(async move {
                let _permit = permit;
                if timeout(Duration::from_secs(40), async {
                    if record_feishu_message(&state, &event_id, &event, &content, true).await {
                        run_private_chat(&state, chat_agent.as_ref(), &event, &message, &context)
                            .await;
                    }
                })
                .await
                .is_err()
                {
                    warn!("Feishu private chat timed out");
                }
            });
            return;
        }
    }

    if record_feishu_message(state, &header.event_id, &event, &content, false).await {
        if let Some(skill_match) = skill_match {
            execute_feishu_requirement_skill(
                state,
                &skill_match,
                &event.message.chat_id,
                &event.sender.sender_id.open_id,
                &event.message.message_id,
            )
            .await;
        }
    }
}

fn is_valid_feishu_id(id: &str) -> bool {
    !id.is_empty()
        && id == id.trim()
        && !id.eq_ignore_ascii_case("anonymous")
        && !id.eq_ignore_ascii_case("unknown")
}

async fn record_feishu_message(
    state: &AppState,
    event_id: &str,
    event: &feishu::MessageEvent,
    content: &str,
    fail_closed: bool,
) -> bool {
    for id in [event_id, event.message.message_id.as_str()] {
        if id.is_empty() {
            continue;
        }
        match state.deduplicator.is_duplicate(id).await {
            Ok(true) => return false,
            Err(_) if fail_closed => {
                warn!("Feishu private chat callback claim failed");
                return false;
            }
            _ => {}
        }
    }

    let _ = state
        .session_manager
        .add_message(
            &event.message.chat_id,
            &event.sender.sender_id.open_id,
            "user",
            content,
        )
        .await;
    true
}

async fn run_private_chat(
    state: &AppState,
    chat_agent: &dyn ChatAgent,
    event: &feishu::MessageEvent,
    message: &str,
    context: &RequestContext,
) {
    let message_id = event.message.message_id.as_str();
    let claim = format!("dedup:feishu:chat:{message_id}");
    match state
        .state_store
        .set_nx_with_ttl(&claim, b"1", Duration::from_secs(300))
        .await
    {
        Ok(true) => {}
        Ok(false) => return,
        Err(_) => {
            warn!("Feishu private chat message claim failed");
            return;
        }
    }

    let user_id = event.sender.sender_id.open_id.as_str();
    let chat_id = event.message.chat_id.as_str();
    match chat_agent.reply(message, user_id, chat_id, context).await {
        Ok(reply) if !reply.trim().is_empty() => {
            if state
                .feishu_messenger
                .send_card("open_id", user_id, &build_private_chat_reply_card(&reply))
                .await
                .is_err()
            {
                warn!("Feishu private chat reply delivery failed");
            }
        }
        Ok(_) => {}
        Err(error) => warn!(?error, "Feishu private chat request failed"),
    }
}

async fn handle_feishu_card_action_trigger(state: &AppState, event: &Value) -> Response {
    let Ok(event) = serde_json::from_value::<FeishuCardActionTriggerEvent>(event.clone()) else {
        return Json(json!({ "code": 0 })).into_response();
    };

    let action_context = feishu_card_action_context(event.operator.open_id, event.action);
    let Some(card) = dispatch_feishu_card_action(state, &action_context).await else {
        return Json(json!({ "code": 0 })).into_response();
    };

    Json(json!({
        "card": {
            "type": "raw",
            "data": card,
        }
    }))
    .into_response()
}

async fn handle_feishu_legacy_card_action(state: &AppState, body: &[u8]) -> Response {
    let Ok(action) = serde_json::from_slice::<FeishuLegacyCardAction>(body) else {
        return Json(json!({ "code": 0 })).into_response();
    };

    let action_context = feishu_card_action_context(action.open_id, action.action);
    let Some(card) = dispatch_feishu_card_action(state, &action_context).await else {
        return Json(json!({ "code": 0 })).into_response();
    };

    Json(card).into_response()
}

fn feishu_card_action_context(
    operator_id: String,
    action: FeishuCardActionDetail,
) -> FeishuCardActionContext {
    let FeishuCardActionDetail {
        value: action_value,
        form_value,
    } = action;
    let action_type = action_value
        .get("action")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .to_string();
    let requirement_id = action_value
        .get("requirement_id")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .to_string();

    FeishuCardActionContext {
        action_type,
        requirement_id,
        operator_id,
        action_value,
        form_value,
    }
}

async fn dispatch_feishu_card_action(
    state: &AppState,
    action_context: &FeishuCardActionContext,
) -> Option<crate::feishu_outbound::Card> {
    if !state.config.feishu_verify_signature {
        return Some(build_bitable_error_card("无法验证操作请求。"));
    }

    let operator = action_context.operator_id.as_str();
    if !is_valid_feishu_id(operator) {
        return Some(build_decomposition_error_card("缺少操作人标识"));
    }

    match action_context.action_type.as_str() {
        "confirm" => {
            if action_context.requirement_id.is_empty() {
                return None;
            }
            let card = match state.requirement_client.as_ref() {
                Some(client) => match client
                    .confirm_requirement(&action_context.requirement_id, operator)
                    .await
                {
                    Ok(response) if response.success => {
                        let requirement = response
                            .requirement
                            .as_ref()
                            .map(card_requirement_from_proto);
                        build_operation_result_card("confirm", true, requirement.as_ref(), "")
                    }
                    Ok(response) => {
                        build_operation_result_card("confirm", false, None, &response.error)
                    }
                    Err(err) => {
                        build_operation_result_card("confirm", false, None, &err.to_string())
                    }
                },
                None => return None,
            };
            Some(card)
        }
        "reject" => {
            if action_context.requirement_id.is_empty() {
                return None;
            }
            let reason = action_context
                .action_value
                .get("reason")
                .and_then(Value::as_str)
                .unwrap_or_default();
            let card = match state.requirement_client.as_ref() {
                Some(client) => match client
                    .reject_requirement(&action_context.requirement_id, reason, operator)
                    .await
                {
                    Ok(response) if response.success => {
                        let requirement = response
                            .requirement
                            .as_ref()
                            .map(card_requirement_from_proto);
                        build_operation_result_card("reject", true, requirement.as_ref(), "")
                    }
                    Ok(response) => {
                        build_operation_result_card("reject", false, None, &response.error)
                    }
                    Err(err) => {
                        build_operation_result_card("reject", false, None, &err.to_string())
                    }
                },
                None => return None,
            };
            Some(card)
        }
        "list_page" => {
            let client = state.requirement_client.as_ref()?;
            let page = parse_page_action_value(action_context.action_value.get("page"));
            let Ok(response) = client.list_requirements("PENDING", page, 5).await else {
                return None;
            };
            let requirements = response
                .requirements
                .iter()
                .map(card_requirement_from_proto)
                .collect::<Vec<_>>();
            Some(build_requirements_list_card(
                &requirements,
                page,
                response.total_pages,
                response.total,
            ))
        }
        action @ ("confirm_bitable_update"
        | "confirm_bitable_create"
        | "reject_bitable_update"
        | "reject_bitable_create") => {
            let action_id = action_context
                .action_value
                .get("action_id")
                .and_then(Value::as_str)
                .filter(|value| !value.trim().is_empty());
            let Some(action_id) = action_id else {
                return Some(build_bitable_error_card("缺少审批标识或操作人标识。"));
            };
            if matches!(action, "confirm_bitable_update" | "confirm_bitable_create")
                && dedup_bitable_action(state, action, action_id, operator).await
            {
                return Some(build_bitable_duplicate_card());
            }
            let forwarder = &state.bitable_forwarder;
            let result = match action {
                "confirm_bitable_update" => forwarder.confirm_update(action_id, operator).await,
                "confirm_bitable_create" => forwarder.create_record(action_id, operator).await,
                "reject_bitable_update" => {
                    forwarder
                        .reject_operation(action_id, operator, "update")
                        .await
                }
                "reject_bitable_create" => {
                    forwarder
                        .reject_operation(action_id, operator, "create")
                        .await
                }
                _ => return None,
            };
            Some(match result {
                Ok(card) => card,
                Err(BitableError::NotConfigured) => build_bitable_error_card("聊天服务暂不可用。"),
                Err(BitableError::Status(_)) => {
                    build_bitable_error_card("无法确认表格操作结果，请检查当前状态。")
                }
                Err(BitableError::Timeout | BitableError::Http | BitableError::EmptyCard) => {
                    build_bitable_uncertain_card()
                }
            })
        }
        "approve_decomposition" | "reject_decomposition" => {
            let wp_id = parse_i64_action_value(action_context.action_value.get("wp_id"))?;
            let proposal_id = match action_context.action_value.get("proposal_id") {
                None | Some(Value::Null) => None,
                Some(Value::String(proposal_id)) => Some(proposal_id.as_str()),
                Some(_) => return Some(build_decomposition_error_card("拆解方案标识无效")),
            };
            let (action, reason) = if action_context.action_type == "approve_decomposition" {
                ("approve", None)
            } else {
                let reason = [
                    action_context.form_value.get("reject_reason"),
                    action_context.action_value.get("reject_reason"),
                    action_context.form_value.get("reason"),
                    action_context.action_value.get("reason"),
                ]
                .into_iter()
                .flatten()
                .filter_map(Value::as_str)
                .find(|reason| !reason.is_empty());
                ("reject", reason)
            };
            let card = match state
                .pjm_forwarder
                .forward_decomposition_action(wp_id, action, operator, proposal_id, reason)
                .await
            {
                Ok(result)
                    if result.success && result.wp_id == wp_id && result.action == action =>
                {
                    build_decomposition_action_result_card(
                        action,
                        wp_id,
                        &result.subject,
                        result.story_count,
                        result.task_count,
                    )
                }
                Err(PjmForwardError::NotConfigured) => {
                    build_decomposition_error_card("PJM Agent 服务未配置")
                }
                Ok(_) | Err(_) => build_decomposition_error_card(
                    "无法确认拆解操作结果，请检查 PJM 和 OpenProject。",
                ),
            };
            Some(card)
        }
        _ => None,
    }
}

async fn dedup_bitable_action(
    state: &AppState,
    action: &str,
    action_id: &str,
    operator: &str,
) -> bool {
    let raw = json!([action, action_id, operator]).to_string();
    let hash = hex::encode(Sha256::digest(raw));
    let key = format!("dedup:bitable:{hash}");

    match state
        .state_store
        .set_nx_with_ttl(&key, b"1", Duration::from_secs(30))
        .await
    {
        Ok(inserted) => !inserted,
        Err(_) => false,
    }
}

async fn execute_feishu_requirement_skill(
    state: &AppState,
    skill_match: &SkillMatch,
    chat_id: &str,
    user_id: &str,
    message_id: &str,
) {
    match skill_match.skill_name.as_str() {
        "list" => {
            let Some(client) = state.requirement_client.as_ref() else {
                return;
            };
            let page = skill_match
                .parameters
                .get("page")
                .map(String::as_str)
                .map(parse_page_param)
                .unwrap_or(1);
            let Ok(response) = client.list_requirements("PENDING", page, 5).await else {
                return;
            };
            let requirements = response
                .requirements
                .iter()
                .map(card_requirement_from_proto)
                .collect::<Vec<_>>();
            let card = build_requirements_list_card(
                &requirements,
                page,
                response.total_pages,
                response.total,
            );
            let _ = state
                .feishu_messenger
                .send_card("chat_id", chat_id, &card)
                .await;
        }
        "confirm" => {
            let Some(requirement_id) = skill_match.parameters.get("requirement_id") else {
                return;
            };
            let card = match state.requirement_client.as_ref() {
                Some(client) => match client.confirm_requirement(requirement_id, user_id).await {
                    Ok(response) if response.success => {
                        let requirement = response
                            .requirement
                            .as_ref()
                            .map(card_requirement_from_proto);
                        build_operation_result_card("confirm", true, requirement.as_ref(), "")
                    }
                    Ok(response) => {
                        build_operation_result_card("confirm", false, None, &response.error)
                    }
                    Err(err) => {
                        build_operation_result_card("confirm", false, None, &err.to_string())
                    }
                },
                None => build_operation_result_card(
                    "confirm",
                    false,
                    None,
                    "requirement service is not configured",
                ),
            };
            let _ = state.feishu_messenger.reply_card(message_id, &card).await;
        }
        "reject" => {
            let Some(requirement_id) = skill_match.parameters.get("requirement_id") else {
                return;
            };
            let reason = skill_match
                .parameters
                .get("reason")
                .map(String::as_str)
                .unwrap_or_default();
            let card = match state.requirement_client.as_ref() {
                Some(client) => match client
                    .reject_requirement(requirement_id, reason, user_id)
                    .await
                {
                    Ok(response) if response.success => {
                        let requirement = response
                            .requirement
                            .as_ref()
                            .map(card_requirement_from_proto);
                        build_operation_result_card("reject", true, requirement.as_ref(), "")
                    }
                    Ok(response) => {
                        build_operation_result_card("reject", false, None, &response.error)
                    }
                    Err(err) => {
                        build_operation_result_card("reject", false, None, &err.to_string())
                    }
                },
                None => build_operation_result_card(
                    "reject",
                    false,
                    None,
                    "requirement service is not configured",
                ),
            };
            let _ = state.feishu_messenger.reply_card(message_id, &card).await;
        }
        "search" => {
            let keyword = skill_match
                .parameters
                .get("keyword")
                .map(|value| value.trim())
                .unwrap_or_default();
            if keyword.is_empty() {
                let card = build_operation_result_card(
                    "search",
                    false,
                    None,
                    "请输入 /search <关键词> 搜索需求。",
                );
                let _ = state.feishu_messenger.reply_card(message_id, &card).await;
                return;
            }
            let Some(client) = state.requirement_client.as_ref() else {
                return;
            };
            let Ok(response) = client.search_requirements(keyword, chat_id, 1, 5).await else {
                return;
            };
            let requirements = response
                .requirements
                .iter()
                .map(card_requirement_from_proto)
                .collect::<Vec<_>>();
            let card = build_requirements_search_card(keyword, &requirements, response.total);
            let _ = state.feishu_messenger.reply_card(message_id, &card).await;
        }
        "help" => {
            let card = build_help_card();
            let _ = state.feishu_messenger.reply_card(message_id, &card).await;
        }
        _ => {}
    }
}

fn card_requirement_from_proto(
    requirement: &crate::requirement_client::proto::Requirement,
) -> CardRequirement {
    CardRequirement {
        id: requirement.id.clone(),
        title: requirement.title.clone(),
        description: requirement.description.clone(),
        status: requirement.status.clone(),
        priority: requirement.priority.clone(),
        category: requirement.category.clone(),
    }
}

async fn execute_wecom_requirement_skill(
    state: &AppState,
    skill_match: &SkillMatch,
    chat_id: &str,
    user_id: &str,
) {
    match skill_match.skill_name.as_str() {
        "list" => {
            let Some(client) = state.requirement_client.as_ref() else {
                send_wecom_error(state, user_id, "需求服务未配置").await;
                return;
            };
            let page = skill_match
                .parameters
                .get("page")
                .map(String::as_str)
                .map(parse_page_param)
                .unwrap_or(1);
            match client.list_requirements("PENDING", page, 5).await {
                Ok(response) => {
                    let requirements = response
                        .requirements
                        .iter()
                        .map(wecom_requirement_from_proto)
                        .collect::<Vec<_>>();
                    let markdown = build_wecom_requirements_markdown(
                        &requirements,
                        page,
                        response.total_pages,
                        response.total,
                    );
                    let _ = state
                        .wecom_messenger
                        .send_markdown(user_id, &markdown)
                        .await;
                }
                Err(_) => send_wecom_error(state, user_id, "获取需求列表失败").await,
            }
        }
        "confirm" => {
            let Some(requirement_id) = skill_match.parameters.get("requirement_id") else {
                send_wecom_error(state, user_id, "请提供需求ID").await;
                return;
            };
            let Some(client) = state.requirement_client.as_ref() else {
                send_wecom_error(state, user_id, "需求服务未配置").await;
                return;
            };
            match client.confirm_requirement(requirement_id, user_id).await {
                Ok(response) if response.success => {
                    let text = build_wecom_operation_text("confirm", requirement_id);
                    let _ = state.wecom_messenger.send_text(user_id, &text).await;
                }
                Ok(response) => {
                    let message = format!("确认失败: {}", response.error);
                    send_wecom_error(state, user_id, &message).await;
                }
                Err(err) => {
                    let message = format!("确认失败: {err}");
                    send_wecom_error(state, user_id, &message).await;
                }
            }
        }
        "reject" => {
            let Some(requirement_id) = skill_match.parameters.get("requirement_id") else {
                send_wecom_error(state, user_id, "请提供需求ID").await;
                return;
            };
            let reason = skill_match
                .parameters
                .get("reason")
                .map(String::as_str)
                .unwrap_or_default();
            let Some(client) = state.requirement_client.as_ref() else {
                send_wecom_error(state, user_id, "需求服务未配置").await;
                return;
            };
            match client
                .reject_requirement(requirement_id, reason, user_id)
                .await
            {
                Ok(response) if response.success => {
                    let text = build_wecom_operation_text("reject", requirement_id);
                    let _ = state.wecom_messenger.send_text(user_id, &text).await;
                }
                Ok(response) => {
                    let message = format!("拒绝失败: {}", response.error);
                    send_wecom_error(state, user_id, &message).await;
                }
                Err(err) => {
                    let message = format!("拒绝失败: {err}");
                    send_wecom_error(state, user_id, &message).await;
                }
            }
        }
        "search" => {
            let keyword = skill_match
                .parameters
                .get("keyword")
                .map(|value| value.trim())
                .unwrap_or_default();
            if keyword.is_empty() {
                send_wecom_error(state, user_id, "请输入 /search <关键词> 搜索需求").await;
                return;
            }
            let Some(client) = state.requirement_client.as_ref() else {
                send_wecom_error(state, user_id, "需求服务未配置").await;
                return;
            };
            match client.search_requirements(keyword, chat_id, 1, 5).await {
                Ok(response) => {
                    let requirements = response
                        .requirements
                        .iter()
                        .map(wecom_requirement_from_proto)
                        .collect::<Vec<_>>();
                    let markdown = build_wecom_requirements_search_markdown(
                        keyword,
                        &requirements,
                        response.total,
                    );
                    let _ = state
                        .wecom_messenger
                        .send_markdown(user_id, &markdown)
                        .await;
                }
                Err(_) => send_wecom_error(state, user_id, "搜索需求失败").await,
            }
        }
        "help" => {
            let _ = state
                .wecom_messenger
                .send_markdown(user_id, build_wecom_help_markdown())
                .await;
        }
        _ => {}
    }
}

fn wecom_requirement_from_proto(
    requirement: &crate::requirement_client::proto::Requirement,
) -> WecomRequirement {
    WecomRequirement {
        id: requirement.id.clone(),
        title: requirement.title.clone(),
        description: requirement.description.clone(),
        priority: requirement.priority.clone(),
    }
}

async fn send_wecom_error(state: &AppState, user_id: &str, message: &str) {
    let text = build_error_text(message);
    let _ = state.wecom_messenger.send_text(user_id, &text).await;
}

fn parse_page_param(value: &str) -> i32 {
    value
        .parse::<i32>()
        .ok()
        .filter(|page| *page > 0)
        .unwrap_or(1)
}

fn parse_page_action_value(value: Option<&Value>) -> i32 {
    match value {
        Some(Value::Number(number)) => {
            if let Some(page) = number.as_i64() {
                i32::try_from(page)
                    .ok()
                    .filter(|page| *page > 0)
                    .unwrap_or(1)
            } else if let Some(page) = number.as_u64() {
                i32::try_from(page)
                    .ok()
                    .filter(|page| *page > 0)
                    .unwrap_or(1)
            } else {
                1
            }
        }
        Some(Value::String(value)) => parse_page_param(value),
        _ => 1,
    }
}

fn parse_i64_action_value(value: Option<&Value>) -> Option<i64> {
    match value {
        Some(Value::Number(number)) => number
            .as_i64()
            .or_else(|| number.as_u64().and_then(|value| i64::try_from(value).ok())),
        Some(Value::String(value)) => value.parse::<i64>().ok(),
        _ => None,
    }
    .filter(|value| *value > 0)
}

fn decrypt_feishu_body(
    body: &[u8],
    config: &GatewayConfig,
) -> Result<(Vec<u8>, bool), Box<Response>> {
    let wrapper = serde_json::from_slice::<EncryptedWebhookRequest>(body).ok();
    let Some(wrapper) = wrapper.filter(|wrapper| !wrapper.encrypt.is_empty()) else {
        return Ok((body.to_vec(), false));
    };

    if config.feishu_encrypt_key.is_empty() {
        return Err(Box::new(
            (
                StatusCode::BAD_REQUEST,
                Json(json!({ "code": -1, "msg": "invalid encrypted body" })),
            )
                .into_response(),
        ));
    }

    feishu::decrypt_message(&wrapper.encrypt, &config.feishu_encrypt_key)
        .map(|body| (body, true))
        .map_err(|_| {
            Box::new(
                (
                    StatusCode::BAD_REQUEST,
                    Json(json!({ "code": -1, "msg": "invalid encrypted body" })),
                )
                    .into_response(),
            )
        })
}

fn verify_feishu_request(
    headers: &HeaderMap,
    raw_body: &[u8],
    config: &GatewayConfig,
    payload: &FeishuWebhookRequest,
    encrypted_body: bool,
) -> Result<(), Box<Response>> {
    if !config.feishu_verify_signature {
        return Ok(());
    }

    let timestamp = required_header(headers, "x-lark-request-timestamp");
    let nonce = required_header(headers, "x-lark-request-nonce");
    let signature = required_header(headers, "x-lark-signature");

    let unsigned_encrypted_challenge = encrypted_body
        && payload.r#type == "url_verification"
        && timestamp.is_none()
        && nonce.is_none()
        && signature.is_none();
    if unsigned_encrypted_challenge {
        return Ok(());
    }

    let (Some(timestamp), Some(nonce), Some(signature)) = (timestamp, nonce, signature) else {
        return Err(invalid_feishu_signature_response());
    };

    if config.feishu_encrypt_key.is_empty() {
        return Err(Box::new(
            (
                StatusCode::SERVICE_UNAVAILABLE,
                Json(json!({ "code": -1, "msg": "signature verification is not configured" })),
            )
                .into_response(),
        ));
    }

    if !feishu::verify_signature(
        timestamp,
        nonce,
        &config.feishu_encrypt_key,
        raw_body,
        signature,
    ) {
        return Err(invalid_feishu_signature_response());
    }

    Ok(())
}

fn required_header<'a>(headers: &'a HeaderMap, name: &str) -> Option<&'a str> {
    headers
        .get(name)
        .and_then(|value| value.to_str().ok())
        .filter(|value| !value.is_empty())
}

fn invalid_feishu_signature_response() -> Box<Response> {
    Box::new(
        (
            StatusCode::UNAUTHORIZED,
            Json(json!({ "code": -1, "msg": "invalid signature" })),
        )
            .into_response(),
    )
}

fn required_query<'a>(params: &'a HashMap<String, String>, key: &str) -> Option<&'a str> {
    params
        .get(key)
        .map(String::as_str)
        .filter(|value| !value.is_empty())
}

async fn wecom_verify(
    State(state): State<AppState>,
    Query(params): Query<HashMap<String, String>>,
) -> Response {
    let crypt = match wecom_crypto(&state.config) {
        Ok(crypt) => crypt,
        Err(response) => return *response,
    };

    let (Some(msg_signature), Some(timestamp), Some(nonce), Some(echo_str)) = (
        required_query(&params, "msg_signature"),
        required_query(&params, "timestamp"),
        required_query(&params, "nonce"),
        required_query(&params, "echostr"),
    ) else {
        return (StatusCode::FORBIDDEN, "verification failed").into_response();
    };

    match crypt.verify_url(msg_signature, timestamp, nonce, echo_str) {
        Ok(echo) => (StatusCode::OK, echo).into_response(),
        Err(_) => (StatusCode::FORBIDDEN, "verification failed").into_response(),
    }
}

async fn wecom_webhook(
    State(state): State<AppState>,
    Query(params): Query<HashMap<String, String>>,
    body: Bytes,
) -> Response {
    let crypt = match wecom_crypto(&state.config) {
        Ok(crypt) => crypt,
        Err(response) => return *response,
    };

    let (Some(msg_signature), Some(timestamp), Some(nonce)) = (
        required_query(&params, "msg_signature"),
        required_query(&params, "timestamp"),
        required_query(&params, "nonce"),
    ) else {
        return (StatusCode::FORBIDDEN, "decrypt failed").into_response();
    };

    match crypt.decrypt_msg(msg_signature, timestamp, nonce, &body) {
        Ok(plain) => {
            handle_wecom_message(&state, &plain).await;
            (StatusCode::OK, "success").into_response()
        }
        Err(_) => (StatusCode::FORBIDDEN, "decrypt failed").into_response(),
    }
}

async fn handle_wecom_message(state: &AppState, plain: &[u8]) {
    let Ok(message) = crate::wecom::parse_received_message(plain) else {
        return;
    };

    if !message.msg_id.is_empty()
        && matches!(
            state.deduplicator.is_duplicate(&message.msg_id).await,
            Ok(true)
        )
    {
        return;
    }

    match message.msg_type.as_str() {
        "text" | "voice" => {
            let content = crate::wecom::parse_message_content(&message);
            let _ = state
                .session_manager
                .add_message("", &message.from_user_name, "user", &content)
                .await;

            if let Some(skill_match) = state.matcher.match_message(&content) {
                execute_wecom_requirement_skill(state, &skill_match, "", &message.from_user_name)
                    .await;
            }
        }
        "event" if message.event == "click" && message.event_key == "list_requirements" => {
            let skill_match = SkillMatch {
                skill_name: "list".to_string(),
                confidence: 1.0,
                parameters: HashMap::new(),
                match_type: MatchType::Command,
            };
            execute_wecom_requirement_skill(state, &skill_match, "", &message.from_user_name).await;
        }
        "event" if message.event == "click" && message.event_key == "help" => {
            let _ = state
                .wecom_messenger
                .send_markdown(&message.from_user_name, build_wecom_help_markdown())
                .await;
        }
        "event" if message.event == "template_card_event" => {
            handle_wecom_template_card_event(state, &message).await;
        }
        _ => {}
    }
}

async fn handle_wecom_template_card_event(
    state: &AppState,
    message: &crate::wecom::ReceivedMessage,
) {
    let Some(action) = crate::wecom::parse_template_action(&message.event_key) else {
        return;
    };

    info!("wecom template card action received");

    match action.action_id.as_str() {
        "confirm" | "confirm_requirement" => {
            let requirement_id =
                first_string_value(&action.value, &["requirement_id", "req_id", "id", "value"]);
            if requirement_id.is_empty() {
                send_wecom_error(state, &message.from_user_name, "请提供需求ID").await;
                return;
            }
            confirm_wecom_template_requirement(
                state,
                &message.from_user_name,
                &message.response_code,
                &requirement_id,
            )
            .await;
        }
        "reject" | "reject_requirement" => {
            let requirement_id =
                first_string_value(&action.value, &["requirement_id", "req_id", "id", "value"]);
            if requirement_id.is_empty() {
                send_wecom_error(state, &message.from_user_name, "请提供需求ID").await;
                return;
            }
            let reason = first_string_value(&action.value, &["reason"]);
            reject_wecom_template_requirement(
                state,
                &message.from_user_name,
                &message.response_code,
                &requirement_id,
                &reason,
            )
            .await;
        }
        "list" | "list_requirements" => {
            let skill_match = SkillMatch {
                skill_name: "list".to_string(),
                confidence: 1.0,
                parameters: HashMap::new(),
                match_type: MatchType::Command,
            };
            execute_wecom_requirement_skill(state, &skill_match, "", &message.from_user_name).await;
        }
        "help" => {
            let _ = state
                .wecom_messenger
                .send_markdown(&message.from_user_name, build_wecom_help_markdown())
                .await;
        }
        _ => {}
    }
}

async fn confirm_wecom_template_requirement(
    state: &AppState,
    user_id: &str,
    response_code: &str,
    requirement_id: &str,
) {
    let Some(client) = state.requirement_client.as_ref() else {
        send_wecom_error(state, user_id, "需求服务未配置").await;
        return;
    };

    match client.confirm_requirement(requirement_id, user_id).await {
        Ok(response) if response.success => {
            let text = build_wecom_operation_text("confirm", requirement_id);
            update_wecom_template_card_or_text(state, user_id, response_code, "需求已确认", &text)
                .await;
        }
        Ok(response) => {
            let message = format!("确认失败: {}", response.error);
            send_wecom_error(state, user_id, &message).await;
        }
        Err(err) => {
            let message = format!("确认失败: {err}");
            send_wecom_error(state, user_id, &message).await;
        }
    }
}

async fn reject_wecom_template_requirement(
    state: &AppState,
    user_id: &str,
    response_code: &str,
    requirement_id: &str,
    reason: &str,
) {
    let Some(client) = state.requirement_client.as_ref() else {
        send_wecom_error(state, user_id, "需求服务未配置").await;
        return;
    };

    match client
        .reject_requirement(requirement_id, reason, user_id)
        .await
    {
        Ok(response) if response.success => {
            let text = build_wecom_operation_text("reject", requirement_id);
            update_wecom_template_card_or_text(state, user_id, response_code, "需求已拒绝", &text)
                .await;
        }
        Ok(response) => {
            let message = format!("拒绝失败: {}", response.error);
            send_wecom_error(state, user_id, &message).await;
        }
        Err(err) => {
            let message = format!("拒绝失败: {err}");
            send_wecom_error(state, user_id, &message).await;
        }
    }
}

async fn update_wecom_template_card_or_text(
    state: &AppState,
    user_id: &str,
    response_code: &str,
    title: &str,
    fallback_text: &str,
) {
    if response_code.is_empty() {
        let _ = state
            .wecom_messenger
            .send_text(user_id, fallback_text)
            .await;
        return;
    }

    let card = build_wecom_template_card_result(title, fallback_text);
    if state
        .wecom_messenger
        .update_template_card(response_code, &card)
        .await
        .is_err()
    {
        let _ = state
            .wecom_messenger
            .send_text(user_id, fallback_text)
            .await;
    }
}

fn first_string_value(value: &Value, keys: &[&str]) -> String {
    keys.iter()
        .find_map(|key| value.get(*key).and_then(Value::as_str))
        .unwrap_or_default()
        .to_string()
}

fn wecom_crypto(config: &GatewayConfig) -> Result<WecomCrypto, Box<Response>> {
    if config.wecom_corp_id.is_empty()
        || config.wecom_token.is_empty()
        || config.wecom_encoding_aes_key.is_empty()
    {
        return Err(Box::new(
            (StatusCode::SERVICE_UNAVAILABLE, "wecom is not configured").into_response(),
        ));
    }

    WecomCrypto::new(
        config.wecom_token.clone(),
        &config.wecom_encoding_aes_key,
        config.wecom_corp_id.clone(),
    )
    .map_err(|_| {
        Box::new(
            (
                StatusCode::SERVICE_UNAVAILABLE,
                "wecom crypto is not configured",
            )
                .into_response(),
        )
    })
}

#[cfg(test)]
mod tests {
    use super::{
        request_context_from_headers, router, router_with_components, router_with_services,
        GatewayComponents, MAX_CHAT_TURNS, X_REQUEST_ID, X_TRACE_ID,
    };
    use crate::bitable_forward::{BitableActionForwarder, BitableError};
    use crate::config::GatewayConfig;
    use crate::feishu::verify_signature;
    use crate::feishu_forward::HttpChatAgent;
    use crate::feishu_outbound::{Card, FeishuError, FeishuMessenger};
    use crate::pjm_forward::{PjmActionForwarder, PjmDecompositionResult, PjmForwardError};
    use crate::requirement_client::{
        proto::{
            requirement_service_server::{RequirementService, RequirementServiceServer},
            ConfirmRequest, ExtractRequest, ExtractResponse, GetRequest, HealthRequest,
            HealthResponse as RequirementHealthResponse, ListRequest, ListResponse,
            OperationResponse, RejectRequest, Requirement, SearchRequest, SearchResponse,
        },
        RequirementClient,
    };
    use crate::state::{dedup_key, session_key, GatewayStateStore, InMemoryStateStore};
    use crate::wecom::{decode_encoding_aes_key, WecomCrypto};
    use crate::wecom_outbound::{WecomError, WecomMessenger};
    use aes::Aes256;
    use axum::{
        body::{to_bytes, Body},
        http::{HeaderMap, HeaderValue, Method, Request, StatusCode, Uri},
        Json, Router,
    };
    use base64::{engine::general_purpose, Engine as _};
    use cbc::cipher::{block_padding::Pkcs7, BlockModeEncrypt, KeyIvInit};
    use serde_json::Value;
    use std::{
        net::SocketAddr,
        sync::{
            atomic::{AtomicU64, Ordering},
            Arc, Mutex,
        },
        time::{Duration, Instant, SystemTime, UNIX_EPOCH},
    };
    use tokio::{
        net::TcpListener,
        sync::{mpsc, Notify, Semaphore},
        time::timeout,
    };
    use tokio_stream::wrappers::TcpListenerStream;
    use tonic::{Response as TonicResponse, Status};
    use tower::ServiceExt;

    type Aes256CbcEnc = cbc::Encryptor<Aes256>;

    const FEISHU_ENCRYPT_KEY: &str = "test-feishu-encrypt-key";
    const FEISHU_PATHS: [&str; 2] = ["/api/feishu/webhook", "/webhook/feishu"];
    const FAILED_RECEIPT_DETAIL: &str = "synthetic_requirement_receipt_failure";
    const BACKEND_STATUS_DETAIL: &str = "synthetic_requirement_backend_status";
    const INVALID_FEISHU_ACTORS: [Option<&str>; 7] = [
        None,
        Some(""),
        Some(" \t"),
        Some(" ou_Reviewer"),
        Some("ou_Reviewer "),
        Some("AnOnYmOuS"),
        Some("UnKnOwN"),
    ];
    const FEISHU_CHAT_INTERNAL_KEY: &str = "test-chat-internal-key";
    const CHAT_REQUEST_PATH: &str = "/api/v1/chat-agent/requests";
    const WECOM_TOKEN: &str = "test-token";
    const WECOM_KEY: &str = "abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG";
    const WECOM_CORP_ID: &str = "corp123";

    #[tokio::test]
    async fn health_contract_matches_gateway_liveness() {
        let app = router(GatewayConfig::from_lookup(|_| None));

        let response = app
            .oneshot(
                Request::builder()
                    .uri("/health")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();

        assert_eq!(response.status(), StatusCode::OK);
        assert!(response.headers().get("x-request-id").is_some());
        assert!(response.headers().get("x-trace-id").is_some());
        let body = response.into_body();
        let body = to_bytes(body, usize::MAX).await.unwrap();
        let json: Value = serde_json::from_slice(&body).unwrap();
        assert_eq!(json["status"], "ok");
        assert_eq!(json["version"], "0.1.0-rust");
    }

    #[tokio::test]
    async fn request_context_preserves_trace_and_request_headers() {
        let app = router(GatewayConfig::from_lookup(|_| None));

        let response = app
            .oneshot(
                Request::builder()
                    .uri("/health")
                    .header("x-request-id", "request-id-123")
                    .header("x-trace-id", "trace-id-123")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();

        assert_eq!(response.status(), StatusCode::OK);
        assert_eq!(
            response.headers().get("x-request-id").unwrap(),
            "request-id-123"
        );
        assert_eq!(
            response.headers().get("x-trace-id").unwrap(),
            "trace-id-123"
        );
    }

    #[test]
    fn request_context_uses_request_id_as_trace_fallback() {
        let mut headers = HeaderMap::new();
        headers.insert(&X_REQUEST_ID, HeaderValue::from_static("request-only"));

        let (context, log_id) = request_context_from_headers(&headers);

        assert_eq!(context.request_id, "request-only");
        assert_eq!(context.trace_id, "request-only");
        assert!(log_id.starts_with("req_"));
    }

    #[test]
    fn request_context_generates_missing_ids() {
        let (context, log_id) = request_context_from_headers(&HeaderMap::new());

        assert!(context.request_id.starts_with("req_"));
        assert_eq!(context.trace_id, context.request_id);
        assert_eq!(log_id, context.request_id);
    }

    #[test]
    fn request_context_preserves_independent_trace_header() {
        let mut headers = HeaderMap::new();
        headers.insert(&X_REQUEST_ID, HeaderValue::from_static("request-id"));
        headers.insert(&X_TRACE_ID, HeaderValue::from_static("trace-id"));

        let (context, log_id) = request_context_from_headers(&headers);

        assert_eq!(context.request_id, "request-id");
        assert_eq!(context.trace_id, "trace-id");
        assert!(log_id.starts_with("req_"));
    }

    #[tokio::test]
    async fn ready_reports_configured_dependencies() {
        let app = router(GatewayConfig::from_lookup(|key| match key {
            "GATEWAY_GRPC_AI_SERVICE_ADDR" => Some("ai-core:50051".to_string()),
            "GATEWAY_REDIS_ADDR" => Some("redis:6379".to_string()),
            _ => None,
        }));

        let response = app
            .oneshot(
                Request::builder()
                    .uri("/ready")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();

        assert_eq!(response.status(), StatusCode::OK);
        let body = to_bytes(response.into_body(), usize::MAX).await.unwrap();
        let json: Value = serde_json::from_slice(&body).unwrap();
        assert_eq!(json["services"]["ai_service"], "configured: ai-core:50051");
        assert_eq!(json["services"]["redis"], "configured: redis:6379");
    }

    #[tokio::test]
    async fn global_rate_limiter_waits_after_burst_is_spent() {
        let app = router(GatewayConfig::from_lookup(|key| match key {
            "GATEWAY_RATELIMIT_ENABLED" => Some("true".to_string()),
            "GATEWAY_RATELIMIT_RPS" => Some("50".to_string()),
            "GATEWAY_RATELIMIT_BURST_SIZE" => Some("1".to_string()),
            _ => None,
        }));

        let first = app
            .clone()
            .oneshot(
                Request::builder()
                    .uri("/health")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(first.status(), StatusCode::OK);

        let start = Instant::now();
        let second = app
            .oneshot(
                Request::builder()
                    .uri("/health")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(second.status(), StatusCode::OK);
        assert!(start.elapsed() >= Duration::from_millis(10));
    }

    #[tokio::test]
    async fn ready_reports_requirement_service_health() {
        let requirement_addr = spawn_requirement_health_server(true).await;
        let client =
            RequirementClient::connect_lazy(&requirement_addr.to_string(), Duration::from_secs(5))
                .expect("build requirement client");
        let app = router_with_services(
            GatewayConfig::from_lookup(|key| match key {
                "GATEWAY_GRPC_AI_SERVICE_ADDR" => Some(requirement_addr.to_string()),
                _ => None,
            }),
            Arc::new(InMemoryStateStore::new()),
            Some(client),
        );

        let response = app
            .oneshot(
                Request::builder()
                    .uri("/ready")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();

        assert_eq!(response.status(), StatusCode::OK);
        let body = to_bytes(response.into_body(), usize::MAX).await.unwrap();
        let json: Value = serde_json::from_slice(&body).unwrap();
        assert_eq!(json["status"], "ok");
        assert_eq!(json["services"]["requirement_service"], "healthy: mock");
    }

    #[tokio::test]
    async fn feishu_text_skill_confirm_calls_requirement_service_once() {
        let (requirement_addr, calls) = spawn_recording_requirement_server().await;
        let feishu = Arc::new(RecordingFeishuMessenger::default());
        let app = router_with_components(
            feishu_test_config(true),
            Arc::new(InMemoryStateStore::new()),
            GatewayComponents {
                requirement_client: Some(test_requirement_client(requirement_addr)),
                feishu_messenger: feishu.clone(),
                ..GatewayComponents::default()
            },
        );
        let body = feishu_chat_event("confirm_1", "/confirm req_123");
        let mut invalid = feishu_callback_request(FEISHU_PATHS[0], &body, true);
        invalid.headers_mut().insert(
            "x-lark-signature",
            HeaderValue::from_static("invalid-signature"),
        );

        let response = app.clone().oneshot(invalid).await.unwrap();
        assert_eq!(response.status(), StatusCode::UNAUTHORIZED);
        assert!(calls.lock().unwrap().confirm.is_empty());
        assert!(feishu.replies.lock().unwrap().is_empty());
        assert!(feishu.sent.lock().unwrap().is_empty());

        for path in FEISHU_PATHS {
            acknowledge_chat_callback(&app, path, &body).await;
        }

        let calls = calls.lock().unwrap();
        assert_eq!(
            calls.confirm,
            vec![("req_123".to_string(), "ou_chat_user".to_string())]
        );
        let replies = feishu.replies.lock().unwrap();
        assert_eq!(replies.len(), 1);
        assert_eq!(replies[0].0, "msg_confirm_1");
        assert_eq!(replies[0].1["header"]["template"], "green");
    }

    #[tokio::test]
    async fn feishu_signed_text_command_hides_failed_receipt() {
        let (requirement_addr, calls) = spawn_recording_requirement_server().await;
        let messenger = Arc::new(RecordingFeishuMessenger::default());
        let app = router_with_components(
            feishu_test_config(true),
            Arc::new(InMemoryStateStore::new()),
            GatewayComponents {
                requirement_client: Some(test_requirement_client(requirement_addr)),
                feishu_messenger: messenger.clone(),
                ..GatewayComponents::default()
            },
        );
        let callback = feishu_chat_event("receipt_failure", "/confirm req_failed_receipt");
        acknowledge_chat_callback(&app, FEISHU_PATHS[0], &callback).await;

        assert_eq!(
            calls.lock().unwrap().confirm,
            [("req_failed_receipt".to_owned(), "ou_chat_user".to_owned())]
        );
        let replies = messenger.replies.lock().unwrap();
        assert_eq!(replies.len(), 1);
        assert_eq!(replies[0].0, "msg_receipt_failure");
        assert_eq!(replies[0].1["header"]["template"], "red");
        assert!(!replies[0].1.to_string().contains(FAILED_RECEIPT_DETAIL));
    }

    #[tokio::test]
    async fn feishu_chat_bridge_sends_one_private_reply_for_duplicate_callbacks() {
        let reply = "Here is your answer.";
        let ChatBridgeFixture {
            app,
            messenger,
            mut requests,
            store,
            ..
        } = feishu_chat_bridge(reply.into(), None).await;
        let mut callback = feishu_chat_event("ordinary", "  @_user_1 hello ordinary question  ");

        acknowledge_chat_callback(&app, "/api/feishu/webhook", &callback).await;
        acknowledge_chat_callback(&app, "/webhook/feishu", &callback).await;
        callback["header"]["event_id"] = serde_json::json!("evt_ordinary_redelivery");
        acknowledge_chat_callback(&app, "/webhook/feishu", &callback).await;

        assert_eq!(
            take_chat_request(&mut requests).await,
            serde_json::json!({
                "action": "chat_user_assistant",
                "message": "hello ordinary question",
                "user_id": "ou_chat_user",
                "user_name": "",
                "chat_id": "oc_chat",
                "chat_type": "p2p"
            })
        );
        timeout(Duration::from_secs(2), messenger.card_sent.notified())
            .await
            .expect("one reply card");
        assert_no_chat_requests(&mut requests).await;
        // Simulate expiration of the ten-second callback claims.
        for id in ["evt_ordinary", "evt_ordinary_redelivery", "msg_ordinary"] {
            store.delete(&dedup_key(id)).await.unwrap();
        }
        acknowledge_chat_callback(&app, "/webhook/feishu", &callback).await;
        assert_no_chat_requests(&mut requests).await;
        let sent = messenger.sent.lock().unwrap();
        assert_eq!(sent.len(), 1);
        assert_eq!((&*sent[0].0, &*sent[0].1), ("open_id", "ou_chat_user"));
        assert!(sent[0].2["elements"].to_string().contains(reply));
        assert_eq!(sent[0].2["config"]["enable_forward"], false);
        assert_eq!(
            sent[0].2["elements"],
            serde_json::json!([{
                "tag": "div",
                "text": { "tag": "plain_text", "content": reply }
            }])
        );
        assert!(messenger.replies.lock().unwrap().is_empty());
    }

    #[tokio::test]
    async fn feishu_chat_bridge_ignores_unsupported_callbacks() {
        let ChatBridgeFixture {
            app,
            messenger,
            mut requests,
            ..
        } = feishu_chat_bridge("Unexpected reply".into(), None).await;
        let mut group = feishu_chat_event("group", "hello group");
        group["event"]["message"]["chat_type"] = serde_json::json!("group");
        let mut missing_chat_type = feishu_chat_event("missing_chat_type", "hello");
        missing_chat_type["event"]["message"]
            .as_object_mut()
            .unwrap()
            .remove("chat_type");
        let mut bot = feishu_chat_event("bot", "hello from an app");
        bot["event"]["sender"]["sender_type"] = serde_json::json!("app");
        let mut malformed = feishu_chat_event("malformed", "hello");
        malformed["event"]["message"]["content"] = serde_json::json!("{invalid");
        let mut image = feishu_chat_event("image", "hello");
        image["event"]["message"]["message_type"] = serde_json::json!("image");
        image["event"]["message"]["content"] = serde_json::json!(r#"{"image_key":"img_test"}"#);

        let mut missing_sender_type = feishu_chat_event("missing_sender_type", "hello");
        missing_sender_type["event"]["sender"]
            .as_object_mut()
            .unwrap()
            .remove("sender_type");
        let mut blank_user_id = feishu_chat_event("blank_user_id", "hello");
        blank_user_id["event"]["sender"]["sender_id"]["open_id"] = serde_json::json!("   ");

        for callback in [
            group,
            missing_chat_type,
            bot,
            malformed,
            image,
            missing_sender_type,
            blank_user_id,
        ] {
            acknowledge_chat_callback(&app, "/api/feishu/webhook", &callback).await;
        }

        assert_no_chat_requests(&mut requests).await;
        assert!(messenger.sent.lock().unwrap().is_empty());
        assert!(messenger.replies.lock().unwrap().is_empty());
    }

    #[tokio::test]
    async fn feishu_chat_bridge_ignores_invalid_private_identifiers() {
        let open_id = "/event/sender/sender_id/open_id";
        let chat_id = "/event/message/chat_id";
        let message_id = "/event/message/message_id";
        let invalid = [
            ("empty_user", open_id, ""),
            ("leading_user_space", open_id, " ou_chat_user"),
            ("trailing_user_space", open_id, "ou_chat_user\t"),
            ("anonymous_user", open_id, "AnOnYmOuS"),
            ("unknown_user", open_id, "UnKnOwN"),
            ("empty_chat", chat_id, ""),
            ("leading_chat_space", chat_id, "\toc_chat"),
            ("trailing_chat_space", chat_id, "oc_chat "),
            ("anonymous_chat", chat_id, "ANONYMOUS"),
            ("unknown_chat", chat_id, "uNkNoWn"),
            ("empty_message", message_id, ""),
            ("leading_message_space", message_id, " msg_leading_space"),
            ("trailing_message_space", message_id, "msg_trailing_space\t"),
            ("anonymous_message", message_id, "aNoNyMoUs"),
            ("unknown_message", message_id, "UnKnOwN"),
        ];
        let mut forwarded = Vec::new();
        let mut deliveries = Vec::new();
        for path in FEISHU_PATHS {
            let ChatBridgeFixture {
                app,
                messenger,
                mut requests,
                chat_turns,
                ..
            } = feishu_chat_bridge("Private reply".into(), None).await;

            let control = feishu_chat_event("valid_ids", "  hello  private chat  ");
            acknowledge_chat_callback(&app, path, &control).await;
            let request = take_chat_request(&mut requests).await;
            assert_eq!(request["message"], "hello  private chat");
            assert_eq!(request["user_id"], "ou_chat_user");
            assert_eq!(request["chat_id"], "oc_chat");
            timeout(Duration::from_secs(2), messenger.card_sent.notified())
                .await
                .expect("deliver the valid private reply");
            assert_eq!(
                messenger.sent.lock().unwrap().pop().unwrap().1,
                "ou_chat_user"
            );

            for (case, field, value) in invalid {
                let mut callback = feishu_chat_event(case, case);
                *callback.pointer_mut(field).unwrap() = serde_json::json!(value);
                acknowledge_chat_callback(&app, path, &callback).await;
            }

            // The webhook acquires a permit before it acknowledges each private chat task.
            let _drained = timeout(
                Duration::from_secs(2),
                chat_turns.acquire_many(MAX_CHAT_TURNS),
            )
            .await
            .expect("finish all private chat tasks")
            .unwrap();
            while let Ok(request) = requests.try_recv() {
                forwarded.push((path, request.body["message"].clone()));
            }
            let sent = messenger.sent.lock().unwrap().len();
            let replies = messenger.replies.lock().unwrap().len();
            if sent + replies > 0 {
                deliveries.push((path, sent, replies));
            }
        }

        assert!(
            forwarded.is_empty() && deliveries.is_empty(),
            "Invalid private turns reached Chat Agent {forwarded:?} or Feishu delivery {deliveries:?}"
        );
    }

    #[tokio::test]
    async fn feishu_chat_bridge_keeps_command_text_out_of_private_chat() {
        let cases = [
            ("mention_confirm", "@_user_1 /confirm req_blocked"),
            ("mention_confirm_zh", "@_user_1 确认 req_blocked"),
            ("mention_reject_zh", "@_user_1 拒绝 req_blocked"),
            ("mention_list_zh", "@_user_1 查看需求"),
            (
                "multiple_mention_confirm",
                "@_user_1 @_user_2 /confirm req_blocked",
            ),
            ("mention_only", "@_user_1"),
            ("multiple_mentions_only", " @_user_1\t@_user_2 "),
            ("unknown_command", "/unregistered"),
            ("mention_unknown_command", "@_user_1 /unregistered"),
        ];
        let mut forwarded = Vec::new();
        let mut deliveries = 0;
        for path in FEISHU_PATHS {
            let (requirement_addr, calls) = spawn_recording_requirement_server().await;
            let client = RequirementClient::connect_lazy(
                &requirement_addr.to_string(),
                Duration::from_secs(5),
            )
            .expect("build requirement client");
            let bitable = Arc::new(RecordingBitableForwarder::default());
            let pjm = Arc::new(RecordingPjmForwarder::default());
            let ChatBridgeFixture {
                app,
                messenger,
                mut requests,
                chat_turns,
                ..
            } = feishu_chat_bridge_with_components(
                "Unexpected reply".into(),
                None,
                true,
                GatewayComponents {
                    requirement_client: Some(client),
                    bitable_forwarder: bitable.clone(),
                    pjm_forwarder: pjm.clone(),
                    ..GatewayComponents::default()
                },
            )
            .await;

            for (id, command) in [
                ("plain_confirm", "/confirm req_confirmed"),
                ("plain_reject", "拒绝 req_rejected"),
            ] {
                acknowledge_chat_callback(&app, path, &feishu_chat_event(id, command)).await;
            }
            for (id, message) in cases {
                acknowledge_chat_callback(&app, path, &feishu_chat_event(id, message)).await;
                let _drained = timeout(
                    Duration::from_secs(2),
                    chat_turns.acquire_many(MAX_CHAT_TURNS),
                )
                .await
                .expect("finish all private chat tasks")
                .unwrap();
                if requests.try_recv().is_ok() {
                    forwarded.push((path, id));
                }
            }

            let calls = calls.lock().unwrap();
            assert_eq!(
                calls.confirm,
                [("req_confirmed".to_owned(), "ou_chat_user".to_owned())]
            );
            assert_eq!(
                calls.reject,
                [(
                    "req_rejected".to_owned(),
                    String::new(),
                    "ou_chat_user".to_owned()
                )]
            );
            assert!(calls.list.is_empty());
            assert!(bitable.calls.lock().unwrap().is_empty());
            assert!(pjm.calls.lock().unwrap().is_empty());
            let replies = messenger.replies.lock().unwrap();
            assert_eq!(
                replies
                    .iter()
                    .map(|(id, _)| id.as_str())
                    .collect::<Vec<_>>(),
                ["msg_plain_confirm", "msg_plain_reject"]
            );
            deliveries += messenger.sent.lock().unwrap().len();
        }

        assert!(
            forwarded.is_empty() && deliveries == 0,
            "Blocked cases reached Chat Agent {forwarded:?} and produced {deliveries} deliveries"
        );
    }

    #[tokio::test]
    async fn feishu_text_commands_require_enabled_signature_verification() {
        assert_feishu_text_commands_denied(
            false,
            &[
                (false, Some("user"), Some("ou_Reviewer")),
                (true, Some("user"), Some("ou_Reviewer")),
            ],
        )
        .await;
    }

    #[tokio::test]
    async fn feishu_signed_text_commands_require_user_sender_and_valid_open_id() {
        let mut cases = INVALID_FEISHU_ACTORS
            .map(|actor| (true, Some("user"), actor))
            .to_vec();
        cases.extend(
            [None, Some("app"), Some("User")].map(|kind| (true, kind, Some("ou_Reviewer"))),
        );
        assert_feishu_text_commands_denied(true, &cases).await;
    }

    async fn assert_feishu_text_commands_denied(
        verify_signature: bool,
        cases: &[(bool, Option<&str>, Option<&str>)],
    ) {
        let (requirement_addr, calls) = spawn_recording_requirement_server().await;
        let ChatBridgeFixture {
            app,
            messenger,
            mut requests,
            chat_turns,
            store,
        } = feishu_chat_bridge_with_components(
            "Unexpected reply".into(),
            None,
            verify_signature,
            GatewayComponents {
                requirement_client: Some(test_requirement_client(requirement_addr)),
                ..GatewayComponents::default()
            },
        )
        .await;

        let mut saved = Vec::new();
        for path in FEISHU_PATHS {
            for command in ["/confirm req_review", "/reject req_review", "/list"] {
                for &(sign, kind, actor) in cases {
                    let id = test_nonce();
                    let mut callback = feishu_chat_event(&id, command);
                    let sender = &mut callback["event"]["sender"];
                    sender["sender_id"] = serde_json::json!({"user_id": "untrusted_user_id"});
                    if let Some(actor) = actor {
                        sender["sender_id"]["open_id"] = serde_json::json!(actor);
                    }
                    if let Some(kind) = kind {
                        sender["sender_type"] = serde_json::json!(kind);
                    } else {
                        sender.as_object_mut().unwrap().remove("sender_type");
                    }
                    let (status, response) =
                        feishu_callback_response(&app, path, &callback, sign).await;
                    let case = (path, command, sign, kind, actor);
                    assert_eq!(status, StatusCode::OK, "{case:?}");
                    assert_eq!(response, serde_json::json!({"code": 0}), "{case:?}");

                    for key in [
                        dedup_key(&format!("evt_{id}")),
                        dedup_key(&format!("msg_{id}")),
                        session_key("oc_chat", actor.unwrap_or_default()),
                    ] {
                        if store.get(&key).await.unwrap().is_some() {
                            saved.push(case);
                        }
                    }
                }
            }
        }

        assert_no_feishu_chat_effects(&chat_turns, &mut requests, &messenger).await;
        let calls = calls.lock().unwrap();
        assert_eq!(
            (calls.confirm.len(), calls.reject.len(), calls.list.len()),
            (0, 0, 0),
            "Denied commands called Requirement Service"
        );
        assert!(messenger.replies.lock().unwrap().is_empty());
        assert!(
            saved.is_empty(),
            "Denied commands stored session or dedup state: {saved:?}"
        );
    }

    #[tokio::test]
    async fn feishu_chat_bridge_skips_send_for_empty_tool_reply() {
        let ChatBridgeFixture {
            app,
            messenger,
            mut requests,
            ..
        } = feishu_chat_bridge("".into(), None).await;
        let callback = feishu_chat_event("tool", "please draft a proposal");
        acknowledge_chat_callback(&app, "/webhook/feishu", &callback).await;

        assert_eq!(
            take_chat_request(&mut requests).await["message"],
            "please draft a proposal"
        );
        assert_no_chat_requests(&mut requests).await;
        assert!(messenger.sent.lock().unwrap().is_empty());
        assert!(messenger.replies.lock().unwrap().is_empty());
    }

    #[tokio::test]
    async fn feishu_chat_bridge_releases_capacity_after_malformed_reply() {
        let finish_reply = Arc::new(Notify::new());
        let ChatBridgeFixture {
            app,
            messenger,
            mut requests,
            chat_turns,
            ..
        } = feishu_chat_bridge(42.into(), Some(finish_reply.clone())).await;
        let occupied = chat_turns.acquire_many(MAX_CHAT_TURNS - 1).await.unwrap();
        let callback = feishu_chat_event("malformed_reply", "@someone hello");
        acknowledge_chat_callback(&app, "/api/feishu/webhook", &callback).await;
        assert_eq!(
            take_chat_request(&mut requests).await["message"],
            "@someone hello"
        );

        let overflow = feishu_chat_event("overflow", "hello overflow");
        acknowledge_chat_callback(&app, "/api/feishu/webhook", &overflow).await;
        assert_no_chat_requests(&mut requests).await;
        finish_reply.notify_one();
        drop(occupied);
        let _drained = timeout(
            Duration::from_secs(2),
            chat_turns.acquire_many(MAX_CHAT_TURNS),
        )
        .await
        .expect("release capacity after an invalid reply")
        .unwrap();
        assert!(messenger.sent.lock().unwrap().is_empty());
        assert!(messenger.replies.lock().unwrap().is_empty());
    }

    #[tokio::test]
    async fn feishu_signed_requirement_decisions_preserve_card_shape_and_reviewer() {
        let (requirement_addr, calls) = spawn_recording_requirement_server().await;
        let app = router_with_components(
            feishu_test_config(true),
            Arc::new(InMemoryStateStore::new()),
            GatewayComponents {
                requirement_client: Some(test_requirement_client(requirement_addr)),
                ..GatewayComponents::default()
            },
        );

        for (path, legacy, action) in [
            (FEISHU_PATHS[0], false, "confirm"),
            (FEISHU_PATHS[1], true, "reject"),
        ] {
            let callback = feishu_card_callback(
                legacy,
                Some("ou_Reviewer_1"),
                serde_json::json!({"value": {
                    "action": action,
                    "requirement_id": "req_card_1",
                    "reason": "needs more detail"
                }}),
            );
            let (status, response) = feishu_callback_response(&app, path, &callback, true).await;
            assert_eq!(status, StatusCode::OK);
            let card = feishu_response_card(&response, legacy);
            assert_eq!(card["header"]["template"], "green");
            assert!(card["elements"].to_string().contains("req_card_1"));
        }

        let calls = calls.lock().unwrap();
        assert_eq!(
            calls.confirm,
            [("req_card_1".to_owned(), "ou_Reviewer_1".to_owned())]
        );
        assert_eq!(
            calls.reject,
            [(
                "req_card_1".to_owned(),
                "needs more detail".to_owned(),
                "ou_Reviewer_1".to_owned()
            )]
        );
    }

    #[tokio::test]
    async fn feishu_signed_requirement_card_hides_backend_status() {
        let (requirement_addr, calls) = spawn_recording_requirement_server().await;
        let app = router_with_components(
            feishu_test_config(true),
            Arc::new(InMemoryStateStore::new()),
            GatewayComponents {
                requirement_client: Some(test_requirement_client(requirement_addr)),
                ..GatewayComponents::default()
            },
        );
        let callback = feishu_card_callback(
            false,
            Some("ou_Reviewer_1"),
            serde_json::json!({"value": {
                "action": "reject",
                "requirement_id": "req_backend_error",
                "reason": "needs more detail"
            }}),
        );
        let (status, response) =
            feishu_callback_response(&app, FEISHU_PATHS[0], &callback, true).await;

        assert_eq!(status, StatusCode::OK);
        assert_eq!(
            calls.lock().unwrap().reject,
            [(
                "req_backend_error".to_owned(),
                "needs more detail".to_owned(),
                "ou_Reviewer_1".to_owned()
            )]
        );
        let card = feishu_response_card(&response, false);
        assert_eq!(card["header"]["template"], "red");
        assert!(!card.to_string().contains(BACKEND_STATUS_DETAIL));
    }

    #[tokio::test]
    async fn feishu_card_actions_require_enabled_signature_verification() {
        assert_feishu_card_actions_denied(
            false,
            &[(false, Some("ou_Reviewer")), (true, Some("ou_Reviewer"))],
        )
        .await;
    }

    #[tokio::test]
    async fn feishu_signed_card_actions_require_valid_open_id() {
        let cases = INVALID_FEISHU_ACTORS.map(|actor| (true, actor));
        assert_feishu_card_actions_denied(true, &cases).await;
    }

    async fn assert_feishu_card_actions_denied(
        verify_signature: bool,
        cases: &[(bool, Option<&str>)],
    ) {
        let (requirement_addr, calls) = spawn_recording_requirement_server().await;
        let pjm = Arc::new(RecordingPjmForwarder::default());
        let bitable = Arc::new(RecordingBitableForwarder::default());
        let ChatBridgeFixture {
            app,
            messenger,
            mut requests,
            chat_turns,
            ..
        } = feishu_chat_bridge_with_components(
            "Unexpected reply".into(),
            None,
            verify_signature,
            GatewayComponents {
                requirement_client: Some(test_requirement_client(requirement_addr)),
                pjm_forwarder: pjm.clone(),
                bitable_forwarder: bitable.clone(),
                ..GatewayComponents::default()
            },
        )
        .await;

        let mut denied = Vec::new();
        for path in FEISHU_PATHS {
            for legacy in [false, true] {
                for action in [
                    "confirm",
                    "reject",
                    "approve_decomposition",
                    "reject_decomposition",
                    "list_page",
                ]
                .into_iter()
                .chain(BITABLE_ACTIONS)
                {
                    for &(sign, actor) in cases {
                        let callback = feishu_card_callback(
                            legacy,
                            actor,
                            serde_json::json!({"value": {
                                "action": action,
                                "user_id": "ou_card_value",
                                "requirement_id": "req_review",
                                "wp_id": 42,
                                "proposal_id": "Proposal-Mixed_Case",
                                "reason": "Review reason",
                                "page": 2,
                                "action_id": BITABLE_ACTION_ID
                            }}),
                        );
                        let (status, response) =
                            feishu_callback_response(&app, path, &callback, sign).await;
                        denied.push(((path, legacy, action, sign, actor), status, response));
                    }
                }
            }
        }

        assert_no_feishu_chat_effects(&chat_turns, &mut requests, &messenger).await;
        let calls = calls.lock().unwrap();
        assert_eq!(
            (
                calls.confirm.len(),
                calls.reject.len(),
                calls.list.len(),
                pjm.calls.lock().unwrap().len(),
                bitable.calls.lock().unwrap().len(),
            ),
            (0, 0, 0, 0, 0),
            "Denied cards called Requirement Service, PJM or Bitable"
        );
        assert!(messenger.replies.lock().unwrap().is_empty());
        for (case, status, response) in denied {
            let (_, legacy, _, _, _) = case;
            assert_eq!(status, StatusCode::OK, "{case:?}");
            assert_eq!(
                feishu_response_card(&response, legacy)["header"]["template"],
                "red",
                "{case:?}"
            );
        }
    }

    #[tokio::test]
    async fn feishu_card_action_list_page_returns_list_card() {
        let (requirement_addr, calls) = spawn_recording_requirement_server().await;
        let app = router_with_components(
            feishu_test_config(true),
            Arc::new(InMemoryStateStore::new()),
            GatewayComponents {
                requirement_client: Some(test_requirement_client(requirement_addr)),
                ..GatewayComponents::default()
            },
        );
        let body = feishu_card_callback(
            true,
            Some("ou_operator_3"),
            serde_json::json!({"value": {"action": "list_page", "page": 2}}),
        );

        let (status, json) = feishu_callback_response(&app, FEISHU_PATHS[0], &body, true).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(json["header"]["template"], "blue");
        assert!(json["elements"].to_string().contains("req_list_1"));
        let calls = calls.lock().unwrap();
        assert_eq!(calls.list, vec![("PENDING".to_string(), 2, 5)]);
    }

    const BITABLE_OPERATOR: &str = "ou_bitable_operator";
    const BITABLE_WRONG_OPERATOR: &str = "ou_other_operator";
    const BITABLE_ACTION_ID: &str = "0ceb5272-6afc-47b6-9b71-bcc9f2d03806";
    const BITABLE_ACTIONS: [&str; 4] = [
        "confirm_bitable_update",
        "confirm_bitable_create",
        "reject_bitable_update",
        "reject_bitable_create",
    ];

    #[tokio::test]
    async fn feishu_bitable_signed_decisions_forward_reference_and_operator() {
        let bitable = Arc::new(RecordingBitableForwarder::default());
        let app = bitable_router(bitable.clone(), true);

        for (action, template) in BITABLE_ACTIONS
            .into_iter()
            .zip(["green", "green", "grey", "grey"])
        {
            let mut callback = bitable_callback(action, BITABLE_OPERATOR);
            let legacy = action == "reject_bitable_create";
            if legacy {
                callback = feishu_card_callback(
                    true,
                    Some(BITABLE_OPERATOR),
                    callback["event"]["action"].take(),
                );
            }
            let path = if legacy {
                FEISHU_PATHS[1]
            } else {
                FEISHU_PATHS[0]
            };
            let (status, response) = feishu_callback_response(&app, path, &callback, true).await;
            assert_eq!(status, StatusCode::OK);
            assert_eq!(
                feishu_response_card(&response, legacy)["header"]["template"],
                template
            );
        }

        let calls = bitable.calls.lock().unwrap();
        assert_eq!(calls.len(), BITABLE_ACTIONS.len());
        for (call, action) in calls.iter().zip(BITABLE_ACTIONS) {
            assert_eq!(call.0, action);
            assert_eq!(call.1, BITABLE_OPERATOR);
            assert_eq!(call.2, BITABLE_ACTION_ID);
        }
    }

    #[tokio::test]
    async fn feishu_bitable_confirm_update_deduplicates_repeat_click() {
        let bitable = Arc::new(RecordingBitableForwarder::default());
        let app = bitable_router(bitable.clone(), true);
        let callback = bitable_callback("confirm_bitable_update", BITABLE_OPERATOR);

        for title in ["表格更新完成", "重复请求"] {
            let (status, response) = bitable_response(&app, callback.clone(), true).await;
            assert_eq!(status, StatusCode::OK);
            assert_eq!(bitable_card(&response)["header"]["title"]["content"], title);
        }

        assert_eq!(bitable.calls.lock().unwrap().len(), 1);
    }

    #[tokio::test]
    async fn feishu_bitable_wrong_operator_does_not_consume_owner_click() {
        let bitable = Arc::new(RecordingBitableForwarder::default());
        let app = bitable_router(bitable.clone(), true);

        for (operator, template, title) in [
            (BITABLE_WRONG_OPERATOR, "red", "操作失败"),
            (BITABLE_OPERATOR, "green", "表格更新完成"),
        ] {
            let callback = bitable_callback("confirm_bitable_update", operator);
            let (status, response) = bitable_response(&app, callback, true).await;
            assert_eq!(status, StatusCode::OK);
            assert_eq!(bitable_card(&response)["header"]["template"], template);
            assert_eq!(bitable_card(&response)["header"]["title"]["content"], title);
        }

        let calls = bitable.calls.lock().unwrap();
        assert_eq!(calls.len(), 2);
        assert_eq!(calls[0].1, BITABLE_WRONG_OPERATOR);
        assert_eq!(calls[1].1, BITABLE_OPERATOR);
    }

    #[tokio::test]
    async fn feishu_bitable_decisions_require_an_operator_and_reference() {
        let bitable = Arc::new(RecordingBitableForwarder::default());
        let app = bitable_router(bitable.clone(), true);

        for action in BITABLE_ACTIONS {
            let mut missing_operator = bitable_callback(action, BITABLE_OPERATOR);
            missing_operator["event"]["operator"] =
                serde_json::json!({"user_id": BITABLE_OPERATOR});

            let mut missing_reference = bitable_callback(action, BITABLE_OPERATOR);
            missing_reference["event"]["action"]["value"]
                .as_object_mut()
                .unwrap()
                .remove("action_id");

            let mut invalid_reference = bitable_callback(action, BITABLE_OPERATOR);
            invalid_reference["event"]["action"]["value"]["action_id"] = serde_json::json!({});
            let mut blank_reference = bitable_callback(action, BITABLE_OPERATOR);
            blank_reference["event"]["action"]["value"]["action_id"] = serde_json::json!(" ");

            for callback in [
                missing_operator,
                bitable_callback(action, " "),
                missing_reference,
                invalid_reference,
                blank_reference,
            ] {
                bitable_response(&app, callback, true).await;
                assert!(bitable.calls.lock().unwrap().is_empty(), "{action}");
            }
        }
    }

    #[tokio::test]
    async fn feishu_bitable_disabled_signature_verification_returns_error_card() {
        let bitable = Arc::new(RecordingBitableForwarder::default());
        let app = bitable_router(bitable.clone(), false);

        for action in BITABLE_ACTIONS {
            for sign in [false, true] {
                let callback = bitable_callback(action, BITABLE_OPERATOR);
                let (status, response) = bitable_response(&app, callback, sign).await;
                assert_eq!(status, StatusCode::OK);
                let card = feishu_response_card(&response, false);
                assert_eq!(card["header"]["template"], "red");
                assert_eq!(card["header"]["title"]["content"], "操作失败");
                assert!(card["elements"].to_string().contains("无法验证操作请求。"));
            }
        }
        assert!(bitable.calls.lock().unwrap().is_empty());
    }

    #[tokio::test]
    async fn feishu_bitable_unsigned_decision_fails_signature_verification() {
        let bitable = Arc::new(RecordingBitableForwarder::default());
        let app = bitable_router(bitable.clone(), true);
        let callback = bitable_callback("confirm_bitable_update", BITABLE_OPERATOR);

        let (status, _) = bitable_response(&app, callback, false).await;

        assert_eq!(status, StatusCode::UNAUTHORIZED);
        assert!(bitable.calls.lock().unwrap().is_empty());
    }

    #[tokio::test]
    async fn feishu_bitable_failed_reject_returns_error_card() {
        let bitable = Arc::new(RecordingBitableForwarder {
            fail_reject: true,
            ..RecordingBitableForwarder::default()
        });
        let app = bitable_router(bitable.clone(), true);

        for action in ["reject_bitable_create", "reject_bitable_update"] {
            let callback = bitable_callback(action, BITABLE_OPERATOR);
            let (status, response) = bitable_response(&app, callback, true).await;
            assert_eq!(status, StatusCode::OK);
            assert_eq!(bitable_card(&response)["header"]["template"], "red");
        }

        assert_eq!(bitable.calls.lock().unwrap().len(), 2);
    }

    fn bitable_router(
        bitable: Arc<RecordingBitableForwarder>,
        verify_signature: bool,
    ) -> axum::Router {
        router_with_components(
            feishu_test_config(verify_signature),
            Arc::new(InMemoryStateStore::new()),
            GatewayComponents {
                bitable_forwarder: bitable,
                ..GatewayComponents::default()
            },
        )
    }

    fn bitable_callback(action: &str, operator: &str) -> Value {
        serde_json::json!({
            "header": {
                "event_id": test_nonce(),
                "event_type": "card.action.trigger"
            },
            "event": {
                "operator": {"open_id": operator},
                "action": {
                    "value": {
                        "action": action,
                        "action_id": BITABLE_ACTION_ID,
                        "user_id": "ou_card_value",
                        "record_id": "rec_card_value",
                        "table_id": "tbl_card_value",
                        "fields": {"Status": "Done"}
                    }
                }
            }
        })
    }

    async fn bitable_response(
        app: &axum::Router,
        callback: Value,
        sign: bool,
    ) -> (StatusCode, Value) {
        feishu_callback_response(app, FEISHU_PATHS[0], &callback, sign).await
    }

    fn bitable_card(response: &Value) -> &Value {
        response.pointer("/card/data").unwrap_or(response)
    }

    #[tokio::test]
    async fn feishu_card_action_approve_decomposition_forwards_to_pjm() {
        let pjm = Arc::new(RecordingPjmForwarder::default());
        let json = feishu_pjm_decision_response(pjm.clone(), feishu_pjm_approval_payload()).await;
        assert_eq!(json["card"]["data"]["header"]["template"], "green");
        assert_eq!(
            json["card"]["data"]["header"]["title"]["content"],
            "任务拆解已批准"
        );
        assert_eq!(
            pjm.calls.lock().unwrap().as_slice(),
            &[serde_json::json!({
                "wp_id": 42, "action": "approve", "operator": "ou_pjm_Reviewer",
                "proposal_id": "Proposal-Mixed_Case", "reason": null
            })]
        );
    }

    #[tokio::test]
    async fn feishu_legacy_pjm_rejection_preserves_review_reason_and_optional_proposal() {
        let pjm = Arc::new(RecordingPjmForwarder::default());
        let proposal_ids = [None, Some("Proposal-Mixed_Case")];
        for proposal_id in proposal_ids {
            let mut action = serde_json::json!({
                "value": {
                    "action": "reject_decomposition",
                    "wp_id": "42",
                    "reject_reason": "Old reason"
                },
                "form_value": {"reject_reason": "Review reason"}
            });
            if let Some(proposal_id) = proposal_id {
                action["value"]["proposal_id"] = serde_json::json!(proposal_id);
            }
            let body = feishu_card_callback(true, Some("ou_pjm_Reviewer"), action);
            let json = feishu_pjm_decision_response(pjm.clone(), body).await;

            assert_eq!(json["header"]["title"]["content"], "任务拆解已拒绝");
        }
        assert_eq!(
            pjm.calls.lock().unwrap().as_slice(),
            &proposal_ids.map(|proposal_id| serde_json::json!({
                "wp_id": 42, "action": "reject", "operator": "ou_pjm_Reviewer",
                "proposal_id": proposal_id, "reason": "Review reason"
            }))
        );
    }

    #[tokio::test]
    async fn feishu_card_action_does_not_confirm_uncertain_pjm_result() {
        for result in [
            serde_json::json!({"success": false, "wp_id": 42, "action": "approve"}),
            serde_json::json!({"success": true, "wp_id": 43, "action": "approve"}),
            serde_json::json!({"success": true, "wp_id": 42, "action": "reject"}),
        ] {
            let pjm = Arc::new(RecordingPjmForwarder {
                result: Some(serde_json::from_value(result).unwrap()),
                ..RecordingPjmForwarder::default()
            });

            let json = feishu_pjm_decision_response(pjm, feishu_pjm_approval_payload()).await;

            assert_eq!(
                json["card"]["data"]["header"]["title"]["content"],
                "操作失败"
            );
            assert!(json.to_string().contains("请检查 PJM 和 OpenProject"));
        }
    }

    fn feishu_pjm_approval_payload() -> Value {
        feishu_card_callback(
            false,
            Some("ou_pjm_Reviewer"),
            serde_json::json!({"value": {
                "action": "approve_decomposition",
                "wp_id": 42,
                "proposal_id": "Proposal-Mixed_Case"
            }}),
        )
    }

    async fn feishu_pjm_decision_response(pjm: Arc<RecordingPjmForwarder>, body: Value) -> Value {
        let app = router_with_components(
            feishu_test_config(true),
            Arc::new(InMemoryStateStore::new()),
            GatewayComponents {
                pjm_forwarder: pjm,
                ..GatewayComponents::default()
            },
        );

        let (status, response) = feishu_callback_response(&app, FEISHU_PATHS[0], &body, true).await;
        assert_eq!(status, StatusCode::OK);
        response
    }

    #[tokio::test]
    async fn feishu_url_verification_returns_challenge() {
        for verify in [false, true] {
            let app = router(feishu_test_config(verify));
            let callback = serde_json::json!({"type": "url_verification", "challenge": "abc"});
            let (status, response) =
                feishu_callback_response(&app, FEISHU_PATHS[0], &callback, verify).await;

            assert_eq!(status, StatusCode::OK);
            assert_eq!(response, serde_json::json!({"challenge": "abc"}));
        }
    }

    #[tokio::test]
    async fn feishu_event_acknowledges_callback() {
        let app = router(GatewayConfig::from_lookup(|key| match key {
            "GATEWAY_FEISHU_VERIFY_SIGNATURE" => Some("false".to_string()),
            _ => None,
        }));

        let response = app
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri("/webhook/feishu")
                    .header("content-type", "application/json")
                    .body(Body::from(r#"{"type":"event_callback"}"#))
                    .unwrap(),
            )
            .await
            .unwrap();

        assert_eq!(response.status(), StatusCode::OK);
        let body = to_bytes(response.into_body(), usize::MAX).await.unwrap();
        let json: Value = serde_json::from_slice(&body).unwrap();
        assert_eq!(json["code"], 0);
    }

    #[tokio::test]
    async fn feishu_rejects_unsigned_request_when_signature_is_enabled() {
        let app = router(GatewayConfig::from_lookup(|key| match key {
            "GATEWAY_FEISHU_ENCRYPT_KEY" => Some("test-encrypt-key".to_string()),
            _ => None,
        }));

        let response = app
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri("/api/feishu/webhook")
                    .header("content-type", "application/json")
                    .body(Body::from(r#"{"type":"event_callback"}"#))
                    .unwrap(),
            )
            .await
            .unwrap();

        assert_eq!(response.status(), StatusCode::UNAUTHORIZED);
    }

    #[tokio::test]
    async fn feishu_accepts_valid_signature() {
        let body = br#"{"type":"event_callback"}"#;
        let timestamp = "1704067200";
        let nonce = test_nonce();
        let encrypt_key = "test-encrypt-key";
        let signature = signature_for(timestamp, &nonce, encrypt_key, body);
        assert!(verify_signature(
            timestamp,
            &nonce,
            encrypt_key,
            body,
            &signature
        ));

        let app = router(GatewayConfig::from_lookup(|key| match key {
            "GATEWAY_FEISHU_ENCRYPT_KEY" => Some(encrypt_key.to_string()),
            _ => None,
        }));

        let response = app
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri("/api/feishu/webhook")
                    .header("content-type", "application/json")
                    .header("x-lark-request-timestamp", timestamp)
                    .header("x-lark-request-nonce", nonce.as_str())
                    .header("x-lark-signature", signature)
                    .body(Body::from(body.as_slice()))
                    .unwrap(),
            )
            .await
            .unwrap();

        assert_eq!(response.status(), StatusCode::OK);
        let body = to_bytes(response.into_body(), usize::MAX).await.unwrap();
        let json: Value = serde_json::from_slice(&body).unwrap();
        assert_eq!(json["code"], 0);
    }

    #[tokio::test]
    async fn wecom_get_verifies_url() {
        let crypt = WecomCrypto::new(WECOM_TOKEN, WECOM_KEY, WECOM_CORP_ID).unwrap();
        let encrypted = encrypt_wecom_for_test("echo-ok", WECOM_KEY, WECOM_CORP_ID);
        let nonce = test_nonce();
        let signature = crypt.generate_signature("1704067200", &nonce, &encrypted);
        let app = router(wecom_test_config());

        let response = app
            .oneshot(
                Request::builder()
                    .method(Method::GET)
                    .uri(format!(
                        "/api/wecom/webhook?msg_signature={}&timestamp=1704067200&nonce={nonce}&echostr={}",
                        signature,
                        encode_query_component(&encrypted)
                    ))
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();

        assert_eq!(response.status(), StatusCode::OK);
        let body = to_bytes(response.into_body(), usize::MAX).await.unwrap();
        assert_eq!(&body[..], b"echo-ok");
    }

    #[tokio::test]
    async fn wecom_post_decrypts_and_acknowledges_callback() {
        let crypt = WecomCrypto::new(WECOM_TOKEN, WECOM_KEY, WECOM_CORP_ID).unwrap();
        let plain =
            "<xml><MsgType><![CDATA[text]]></MsgType><Content><![CDATA[hello]]></Content></xml>";
        let encrypted = encrypt_wecom_for_test(plain, WECOM_KEY, WECOM_CORP_ID);
        let nonce = test_nonce();
        let signature = crypt.generate_signature("1704067200", &nonce, &encrypted);
        let xml = format!(
            "<xml><ToUserName><![CDATA[{WECOM_CORP_ID}]]></ToUserName><Encrypt><![CDATA[{encrypted}]]></Encrypt><AgentID>1</AgentID></xml>"
        );
        let app = router(wecom_test_config());

        let response = app
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri(format!(
                        "/api/wecom/webhook?msg_signature={signature}&timestamp=1704067200&nonce={nonce}"
                    ))
                    .body(Body::from(xml))
                    .unwrap(),
            )
            .await
            .unwrap();

        assert_eq!(response.status(), StatusCode::OK);
        let body = to_bytes(response.into_body(), usize::MAX).await.unwrap();
        assert_eq!(&body[..], b"success");
    }

    #[tokio::test]
    async fn wecom_text_skill_confirm_calls_requirement_service_once() {
        let (requirement_addr, calls) = spawn_recording_requirement_server().await;
        let wecom = Arc::new(RecordingWecomMessenger::default());
        let client =
            RequirementClient::connect_lazy(&requirement_addr.to_string(), Duration::from_secs(5))
                .expect("build requirement client");
        let crypt = WecomCrypto::new(WECOM_TOKEN, WECOM_KEY, WECOM_CORP_ID).unwrap();
        let plain = "<xml><FromUserName><![CDATA[wecom_user_1]]></FromUserName><MsgType><![CDATA[text]]></MsgType><Content><![CDATA[/confirm req_wecom_1]]></Content><MsgId>777</MsgId></xml>";
        let encrypted = encrypt_wecom_for_test(plain, WECOM_KEY, WECOM_CORP_ID);
        let nonce = test_nonce();
        let signature = crypt.generate_signature("1704067200", &nonce, &encrypted);
        let xml = format!(
            "<xml><ToUserName><![CDATA[{WECOM_CORP_ID}]]></ToUserName><Encrypt><![CDATA[{encrypted}]]></Encrypt><AgentID>1</AgentID></xml>"
        );
        let app = router_with_components(
            wecom_test_config(),
            Arc::new(InMemoryStateStore::new()),
            GatewayComponents {
                requirement_client: Some(client),
                wecom_messenger: wecom.clone(),
                ..GatewayComponents::default()
            },
        );

        for _ in 0..2 {
            let response = app
                .clone()
                .oneshot(
                    Request::builder()
                        .method(Method::POST)
                        .uri(format!(
                            "/api/wecom/webhook?msg_signature={signature}&timestamp=1704067200&nonce={nonce}"
                        ))
                        .body(Body::from(xml.clone()))
                        .unwrap(),
                )
                .await
                .unwrap();

            assert_eq!(response.status(), StatusCode::OK);
            let body = to_bytes(response.into_body(), usize::MAX).await.unwrap();
            assert_eq!(&body[..], b"success");
        }

        let calls = calls.lock().unwrap();
        assert_eq!(
            calls.confirm,
            vec![("req_wecom_1".to_string(), "wecom_user_1".to_string())]
        );
        let texts = wecom.texts.lock().unwrap();
        assert_eq!(texts.len(), 1);
        assert_eq!(texts[0].0, "wecom_user_1");
        assert_eq!(texts[0].1, "✅ 需求 req_wecom_1 已确认");
    }

    #[tokio::test]
    async fn wecom_click_list_sends_markdown_response() {
        let (requirement_addr, _calls) = spawn_recording_requirement_server().await;
        let wecom = Arc::new(RecordingWecomMessenger::default());
        let client =
            RequirementClient::connect_lazy(&requirement_addr.to_string(), Duration::from_secs(5))
                .expect("build requirement client");
        let crypt = WecomCrypto::new(WECOM_TOKEN, WECOM_KEY, WECOM_CORP_ID).unwrap();
        let plain = "<xml><FromUserName><![CDATA[wecom_user_2]]></FromUserName><MsgType><![CDATA[event]]></MsgType><Event><![CDATA[click]]></Event><EventKey><![CDATA[list_requirements]]></EventKey><MsgId>778</MsgId></xml>";
        let encrypted = encrypt_wecom_for_test(plain, WECOM_KEY, WECOM_CORP_ID);
        let nonce = test_nonce();
        let signature = crypt.generate_signature("1704067200", &nonce, &encrypted);
        let xml = format!(
            "<xml><ToUserName><![CDATA[{WECOM_CORP_ID}]]></ToUserName><Encrypt><![CDATA[{encrypted}]]></Encrypt><AgentID>1</AgentID></xml>"
        );
        let app = router_with_components(
            wecom_test_config(),
            Arc::new(InMemoryStateStore::new()),
            GatewayComponents {
                requirement_client: Some(client),
                wecom_messenger: wecom.clone(),
                ..GatewayComponents::default()
            },
        );

        let response = app
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri(format!(
                        "/api/wecom/webhook?msg_signature={signature}&timestamp=1704067200&nonce={nonce}"
                    ))
                    .body(Body::from(xml))
                    .unwrap(),
            )
            .await
            .unwrap();

        assert_eq!(response.status(), StatusCode::OK);
        let markdowns = wecom.markdowns.lock().unwrap();
        assert_eq!(markdowns.len(), 1);
        assert_eq!(markdowns[0].0, "wecom_user_2");
        assert!(markdowns[0].1.contains("待确认需求"));
    }

    #[tokio::test]
    async fn wecom_template_card_confirm_event_calls_requirement_service() {
        let (requirement_addr, calls) = spawn_recording_requirement_server().await;
        let wecom = Arc::new(RecordingWecomMessenger::default());
        let client =
            RequirementClient::connect_lazy(&requirement_addr.to_string(), Duration::from_secs(5))
                .expect("build requirement client");
        let crypt = WecomCrypto::new(WECOM_TOKEN, WECOM_KEY, WECOM_CORP_ID).unwrap();
        let plain = r#"<xml><FromUserName><![CDATA[wecom_user_3]]></FromUserName><MsgType><![CDATA[event]]></MsgType><Event><![CDATA[template_card_event]]></Event><EventKey><![CDATA[confirm:{"req_id":"req_wecom_card_1"}]]></EventKey><ResponseCode><![CDATA[resp_card_1]]></ResponseCode><TaskId><![CDATA[task_card_1]]></TaskId><MsgId>779</MsgId></xml>"#;
        let encrypted = encrypt_wecom_for_test(plain, WECOM_KEY, WECOM_CORP_ID);
        let nonce = test_nonce();
        let signature = crypt.generate_signature("1704067200", &nonce, &encrypted);
        let xml = format!(
            "<xml><ToUserName><![CDATA[{WECOM_CORP_ID}]]></ToUserName><Encrypt><![CDATA[{encrypted}]]></Encrypt><AgentID>1</AgentID></xml>"
        );
        let app = router_with_components(
            wecom_test_config(),
            Arc::new(InMemoryStateStore::new()),
            GatewayComponents {
                requirement_client: Some(client),
                wecom_messenger: wecom.clone(),
                ..GatewayComponents::default()
            },
        );

        let response = app
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri(format!(
                        "/api/wecom/webhook?msg_signature={signature}&timestamp=1704067200&nonce={nonce}"
                    ))
                    .body(Body::from(xml))
                    .unwrap(),
            )
            .await
            .unwrap();

        assert_eq!(response.status(), StatusCode::OK);
        let body = to_bytes(response.into_body(), usize::MAX).await.unwrap();
        assert_eq!(&body[..], b"success");
        let calls = calls.lock().unwrap();
        assert_eq!(
            calls.confirm,
            vec![("req_wecom_card_1".to_string(), "wecom_user_3".to_string())]
        );
        let updates = wecom.card_updates.lock().unwrap();
        assert_eq!(updates.len(), 1);
        assert_eq!(updates[0].0, "resp_card_1");
        assert_eq!(updates[0].1["main_title"]["title"], "需求已确认");
        assert_eq!(
            updates[0].1["sub_title_text"],
            "✅ 需求 req_wecom_card_1 已确认"
        );
        let texts = wecom.texts.lock().unwrap();
        assert!(texts.is_empty());
    }

    #[tokio::test]
    async fn wecom_rejects_unconfigured_route() {
        let app = router(GatewayConfig::from_lookup(|_| None));

        let response = app
            .oneshot(
                Request::builder()
                    .method(Method::POST)
                    .uri("/api/wecom/webhook")
                    .body(Body::from("<xml></xml>"))
                    .unwrap(),
            )
            .await
            .unwrap();

        assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
    }

    fn signature_for(timestamp: &str, nonce: &str, encrypt_key: &str, body: &[u8]) -> String {
        use sha2::{Digest, Sha256};

        let mut hasher = Sha256::new();
        hasher.update(timestamp.as_bytes());
        hasher.update(nonce.as_bytes());
        hasher.update(encrypt_key.as_bytes());
        hasher.update(body);
        hex::encode(hasher.finalize())
    }

    fn test_nonce() -> String {
        static NONCE_COUNTER: AtomicU64 = AtomicU64::new(1);
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let counter = NONCE_COUNTER.fetch_add(1, Ordering::Relaxed);
        format!("{nanos:x}{counter:x}")
    }

    fn wecom_test_config() -> GatewayConfig {
        GatewayConfig::from_lookup(|key| match key {
            "GATEWAY_WECOM_CORP_ID" => Some(WECOM_CORP_ID.to_string()),
            "GATEWAY_WECOM_TOKEN" => Some(WECOM_TOKEN.to_string()),
            "GATEWAY_WECOM_ENCODING_AES_KEY" => Some(WECOM_KEY.to_string()),
            _ => None,
        })
    }

    fn encrypt_wecom_for_test(plain_text: &str, encoding_aes_key: &str, corp_id: &str) -> String {
        let aes_key = decode_encoding_aes_key(encoding_aes_key).unwrap();
        let mut plain = Vec::new();
        plain.extend_from_slice(&test_random_prefix());
        plain.extend_from_slice(&(plain_text.len() as u32).to_be_bytes());
        plain.extend_from_slice(plain_text.as_bytes());
        plain.extend_from_slice(corp_id.as_bytes());

        let msg_len = plain.len();
        plain.resize(msg_len + 16, 0);
        let cipher_text = Aes256CbcEnc::new_from_slices(&aes_key, &aes_key[..16])
            .unwrap()
            .encrypt_padded::<Pkcs7>(&mut plain, msg_len)
            .unwrap();

        general_purpose::STANDARD.encode(cipher_text)
    }

    fn test_random_prefix() -> [u8; 16] {
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos()
            .to_be_bytes()
    }

    fn encode_query_component(value: &str) -> String {
        value
            .replace('%', "%25")
            .replace('+', "%2B")
            .replace('/', "%2F")
            .replace('=', "%3D")
    }

    async fn spawn_requirement_health_server(healthy: bool) -> SocketAddr {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let incoming = TcpListenerStream::new(listener);
        tokio::spawn(async move {
            tonic::transport::Server::builder()
                .add_service(RequirementServiceServer::new(
                    HealthOnlyRequirementService { healthy },
                ))
                .serve_with_incoming(incoming)
                .await
                .expect("mock requirement health server");
        });
        addr
    }

    struct HealthOnlyRequirementService {
        healthy: bool,
    }

    #[tonic::async_trait]
    impl RequirementService for HealthOnlyRequirementService {
        async fn extract_requirements(
            &self,
            _request: tonic::Request<ExtractRequest>,
        ) -> Result<TonicResponse<ExtractResponse>, Status> {
            Err(Status::unimplemented("not needed"))
        }

        async fn list_requirements(
            &self,
            _request: tonic::Request<ListRequest>,
        ) -> Result<TonicResponse<ListResponse>, Status> {
            Err(Status::unimplemented("not needed"))
        }

        async fn get_requirement(
            &self,
            _request: tonic::Request<GetRequest>,
        ) -> Result<TonicResponse<Requirement>, Status> {
            Err(Status::unimplemented("not needed"))
        }

        async fn confirm_requirement(
            &self,
            _request: tonic::Request<ConfirmRequest>,
        ) -> Result<TonicResponse<OperationResponse>, Status> {
            Err(Status::unimplemented("not needed"))
        }

        async fn reject_requirement(
            &self,
            _request: tonic::Request<RejectRequest>,
        ) -> Result<TonicResponse<OperationResponse>, Status> {
            Err(Status::unimplemented("not needed"))
        }

        async fn search_requirements(
            &self,
            _request: tonic::Request<SearchRequest>,
        ) -> Result<TonicResponse<SearchResponse>, Status> {
            Err(Status::unimplemented("not needed"))
        }

        async fn health_check(
            &self,
            _request: tonic::Request<HealthRequest>,
        ) -> Result<TonicResponse<RequirementHealthResponse>, Status> {
            Ok(TonicResponse::new(RequirementHealthResponse {
                healthy: self.healthy,
                version: "mock".to_string(),
                services: [("db".to_string(), self.healthy)].into_iter().collect(),
            }))
        }
    }

    #[derive(Default)]
    struct RecordingFeishuMessenger {
        card_sent: Notify,
        sent: Mutex<Vec<(String, String, Value)>>,
        replies: Mutex<Vec<(String, Value)>>,
    }

    #[async_trait::async_trait]
    impl FeishuMessenger for RecordingFeishuMessenger {
        async fn send_card(
            &self,
            receive_id_type: &str,
            receive_id: &str,
            card: &Card,
        ) -> Result<(), FeishuError> {
            self.sent.lock().unwrap().push((
                receive_id_type.to_string(),
                receive_id.to_string(),
                serde_json::to_value(card).unwrap(),
            ));
            self.card_sent.notify_one();
            Ok(())
        }

        async fn reply_card(&self, message_id: &str, card: &Card) -> Result<(), FeishuError> {
            self.replies
                .lock()
                .unwrap()
                .push((message_id.to_string(), serde_json::to_value(card).unwrap()));
            Ok(())
        }
    }

    #[derive(Debug)]
    struct RecordedChatRequest {
        method: Method,
        uri: Uri,
        headers: HeaderMap,
        body: Value,
    }

    struct ChatBridgeFixture {
        app: Router,
        messenger: Arc<RecordingFeishuMessenger>,
        requests: mpsc::UnboundedReceiver<RecordedChatRequest>,
        chat_turns: Arc<Semaphore>,
        store: Arc<InMemoryStateStore>,
    }

    async fn feishu_chat_bridge(
        reply: Value,
        finish_reply: Option<Arc<Notify>>,
    ) -> ChatBridgeFixture {
        feishu_chat_bridge_with_components(reply, finish_reply, true, GatewayComponents::default())
            .await
    }

    async fn feishu_chat_bridge_with_components(
        reply: Value,
        finish_reply: Option<Arc<Notify>>,
        verify_signature: bool,
        components: GatewayComponents,
    ) -> ChatBridgeFixture {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let (sender, receiver) = mpsc::unbounded_channel();
        let chat = Router::new().fallback(
            move |method: Method, uri: Uri, headers: HeaderMap, Json(body): Json<Value>| async move {
                let status = if method == Method::POST && uri.path() == CHAT_REQUEST_PATH {
                    StatusCode::OK
                } else {
                    StatusCode::NOT_FOUND
                };
                sender
                    .send(RecordedChatRequest {
                        method,
                        uri,
                        headers,
                        body,
                    })
                    .expect("record the chat request");
                if let Some(finish_reply) = finish_reply {
                    finish_reply.notified().await;
                }
                (status, Json(serde_json::json!({ "reply": reply })))
            },
        );
        tokio::spawn(async move {
            axum::serve(listener, chat)
                .await
                .expect("serve fake Chat Agent");
        });

        let messenger = Arc::new(RecordingFeishuMessenger::default());
        let chat_turns = components.chat_turns.clone();
        let store = Arc::new(InMemoryStateStore::new());
        let app = router_with_components(
            feishu_test_config(verify_signature),
            store.clone(),
            GatewayComponents {
                chat_agent: Some(Arc::new(HttpChatAgent::new(
                    &addr.to_string(),
                    FEISHU_CHAT_INTERNAL_KEY.to_owned(),
                    "test-chat-api-key".to_owned(),
                ))),
                feishu_messenger: messenger.clone(),
                ..components
            },
        );
        ChatBridgeFixture {
            app,
            messenger,
            requests: receiver,
            chat_turns,
            store,
        }
    }

    fn feishu_chat_event(id: &str, text: &str) -> Value {
        serde_json::json!({
            "header": {
                "event_id": format!("evt_{id}"),
                "event_type": "im.message.receive_v1"
            },
            "event": {
                "sender": {
                    "sender_type": "user",
                    "sender_id": { "open_id": "ou_chat_user" }
                },
                "message": {
                    "message_id": format!("msg_{id}"),
                    "chat_id": "oc_chat",
                    "chat_type": "p2p",
                    "message_type": "text",
                    "content": serde_json::json!({ "text": text }).to_string()
                }
            }
        })
    }

    fn feishu_test_config(verify_signature: bool) -> GatewayConfig {
        GatewayConfig::from_lookup(|key| match key {
            "GATEWAY_FEISHU_ENCRYPT_KEY" => Some(FEISHU_ENCRYPT_KEY.to_owned()),
            "GATEWAY_FEISHU_VERIFY_SIGNATURE" => Some(verify_signature.to_string()),
            _ => None,
        })
    }

    fn feishu_callback_request(path: &str, callback: &Value, sign: bool) -> Request<Body> {
        let body = callback.to_string();
        let mut request = Request::builder()
            .method(Method::POST)
            .uri(path)
            .header("content-type", "application/json");
        if sign {
            let timestamp = "1704067200";
            let nonce = test_nonce();
            let signature = signature_for(timestamp, &nonce, FEISHU_ENCRYPT_KEY, body.as_bytes());
            request = request
                .header("x-lark-request-timestamp", timestamp)
                .header("x-lark-request-nonce", nonce)
                .header("x-lark-signature", signature);
        }
        request.body(Body::from(body)).unwrap()
    }

    async fn feishu_callback_response(
        app: &Router,
        path: &str,
        callback: &Value,
        sign: bool,
    ) -> (StatusCode, Value) {
        let mut request = feishu_callback_request(path, callback, sign);
        request.headers_mut().insert(
            X_REQUEST_ID.clone(),
            HeaderValue::from_static("chat-request-test"),
        );
        request.headers_mut().insert(
            X_TRACE_ID.clone(),
            HeaderValue::from_static("chat-trace-test"),
        );
        let response = timeout(Duration::from_secs(2), app.clone().oneshot(request))
            .await
            .expect("receive callback response")
            .unwrap();
        let status = response.status();
        let body = to_bytes(response.into_body(), usize::MAX).await.unwrap();
        (status, serde_json::from_slice(&body).unwrap())
    }

    async fn acknowledge_chat_callback(app: &Router, path: &str, callback: &Value) {
        let (status, response) = feishu_callback_response(app, path, callback, true).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(response, serde_json::json!({"code": 0}));
    }

    fn feishu_card_callback(legacy: bool, open_id: Option<&str>, action: Value) -> Value {
        let mut operator = serde_json::json!({"user_id": "untrusted_user_id"});
        if let Some(open_id) = open_id {
            operator["open_id"] = serde_json::json!(open_id);
        }
        if legacy {
            operator["type"] = serde_json::json!("card_action");
            operator["action"] = action;
            operator
        } else {
            serde_json::json!({
                "header": {
                    "event_id": test_nonce(),
                    "event_type": "card.action.trigger"
                },
                "event": {"operator": operator, "action": action}
            })
        }
    }

    fn feishu_response_card(response: &Value, legacy: bool) -> &Value {
        if legacy {
            assert!(response.get("card").is_none());
            response
        } else {
            assert_eq!(response["card"]["type"], "raw");
            &response["card"]["data"]
        }
    }

    fn test_requirement_client(addr: SocketAddr) -> RequirementClient {
        RequirementClient::connect_lazy(&addr.to_string(), Duration::from_secs(5))
            .expect("build requirement client")
    }

    async fn take_chat_request(
        requests: &mut mpsc::UnboundedReceiver<RecordedChatRequest>,
    ) -> Value {
        let request = timeout(Duration::from_secs(2), requests.recv())
            .await
            .expect("forward one chat request")
            .expect("recorded chat request");
        assert_eq!(request.method, Method::POST);
        assert_eq!(request.uri, CHAT_REQUEST_PATH);
        assert_eq!(request.headers["x-internal-key"], FEISHU_CHAT_INTERNAL_KEY);
        assert_eq!(request.headers["x-api-key"], "test-chat-api-key");
        assert_eq!(request.headers[X_REQUEST_ID.clone()], "chat-request-test");
        assert_eq!(request.headers[X_TRACE_ID.clone()], "chat-trace-test");
        request.body
    }

    async fn assert_no_chat_requests(requests: &mut mpsc::UnboundedReceiver<RecordedChatRequest>) {
        if let Ok(request) = timeout(Duration::from_millis(100), requests.recv()).await {
            panic!("Unexpected Chat Agent request: {request:?}");
        }
    }

    async fn assert_no_feishu_chat_effects(
        chat_turns: &Semaphore,
        requests: &mut mpsc::UnboundedReceiver<RecordedChatRequest>,
        messenger: &RecordingFeishuMessenger,
    ) {
        let _drained = timeout(
            Duration::from_secs(2),
            chat_turns.acquire_many(MAX_CHAT_TURNS),
        )
        .await
        .expect("finish all private chat tasks")
        .unwrap();
        assert!(
            requests.try_recv().is_err(),
            "Denied callback called Chat Agent"
        );
        assert!(messenger.sent.lock().unwrap().is_empty());
    }

    #[derive(Default)]
    struct RecordingBitableForwarder {
        calls: Mutex<Vec<(String, String, String)>>,
        fail_reject: bool,
    }

    impl RecordingBitableForwarder {
        fn record(&self, action: &str, action_id: &str, operator: &str) {
            self.calls.lock().unwrap().push((
                action.to_string(),
                operator.to_string(),
                action_id.to_string(),
            ));
        }
    }

    #[async_trait::async_trait]
    impl BitableActionForwarder for RecordingBitableForwarder {
        async fn confirm_update(
            &self,
            action_id: &str,
            operator: &str,
        ) -> Result<Card, BitableError> {
            self.record("confirm_bitable_update", action_id, operator);
            if operator == BITABLE_WRONG_OPERATOR {
                return Err(BitableError::Status(403));
            }
            Ok(test_card("表格更新完成", "green"))
        }

        async fn create_record(
            &self,
            action_id: &str,
            operator: &str,
        ) -> Result<Card, BitableError> {
            self.record("confirm_bitable_create", action_id, operator);
            Ok(test_card("表格创建完成", "green"))
        }

        async fn reject_operation(
            &self,
            action_id: &str,
            operator: &str,
            action_type: &str,
        ) -> Result<Card, BitableError> {
            self.record(
                &format!("reject_bitable_{action_type}"),
                action_id,
                operator,
            );
            if self.fail_reject {
                return Err(BitableError::Status(503));
            }
            Ok(test_card("已取消", "grey"))
        }
    }

    fn test_card(title: &str, template: &str) -> Card {
        Card {
            config: None,
            header: Some(serde_json::json!({
                "title": {"tag": "plain_text", "content": title},
                "template": template,
            })),
            elements: vec![serde_json::json!({"tag": "markdown", "content": "ok"})],
        }
    }

    #[derive(Default)]
    struct RecordingPjmForwarder {
        calls: Mutex<Vec<Value>>,
        result: Option<PjmDecompositionResult>,
    }

    #[async_trait::async_trait]
    impl PjmActionForwarder for RecordingPjmForwarder {
        async fn forward_decomposition_action(
            &self,
            wp_id: i64,
            action: &str,
            operator: &str,
            proposal_id: Option<&str>,
            reason: Option<&str>,
        ) -> Result<PjmDecompositionResult, PjmForwardError> {
            self.calls.lock().unwrap().push(serde_json::json!({
                "wp_id": wp_id,
                "action": action,
                "operator": operator,
                "proposal_id": proposal_id,
                "reason": reason,
            }));
            Ok(self
                .result
                .clone()
                .unwrap_or_else(|| PjmDecompositionResult {
                    success: true,
                    wp_id,
                    action: action.to_string(),
                    message: "Written to OP".to_string(),
                    subject: "Split feature".to_string(),
                    story_count: 1,
                    task_count: 3,
                }))
        }
    }

    #[derive(Default)]
    struct RecordingWecomMessenger {
        texts: Mutex<Vec<(String, String)>>,
        markdowns: Mutex<Vec<(String, String)>>,
        card_updates: Mutex<Vec<(String, Value)>>,
    }

    #[async_trait::async_trait]
    impl WecomMessenger for RecordingWecomMessenger {
        async fn send_text(&self, user_id: &str, content: &str) -> Result<(), WecomError> {
            self.texts
                .lock()
                .unwrap()
                .push((user_id.to_string(), content.to_string()));
            Ok(())
        }

        async fn send_markdown(&self, user_id: &str, content: &str) -> Result<(), WecomError> {
            self.markdowns
                .lock()
                .unwrap()
                .push((user_id.to_string(), content.to_string()));
            Ok(())
        }

        async fn update_template_card(
            &self,
            response_code: &str,
            card: &Value,
        ) -> Result<(), WecomError> {
            self.card_updates
                .lock()
                .unwrap()
                .push((response_code.to_string(), card.clone()));
            Ok(())
        }
    }

    #[derive(Default)]
    struct RecordedRequirementCalls {
        confirm: Vec<(String, String)>,
        reject: Vec<(String, String, String)>,
        list: Vec<(String, i32, i32)>,
    }

    async fn spawn_recording_requirement_server(
    ) -> (SocketAddr, Arc<Mutex<RecordedRequirementCalls>>) {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let incoming = TcpListenerStream::new(listener);
        let calls = Arc::new(Mutex::new(RecordedRequirementCalls::default()));
        let service = RecordingRequirementService {
            calls: calls.clone(),
        };

        tokio::spawn(async move {
            tonic::transport::Server::builder()
                .add_service(RequirementServiceServer::new(service))
                .serve_with_incoming(incoming)
                .await
                .expect("recording requirement server");
        });

        (addr, calls)
    }

    struct RecordingRequirementService {
        calls: Arc<Mutex<RecordedRequirementCalls>>,
    }

    #[tonic::async_trait]
    impl RequirementService for RecordingRequirementService {
        async fn extract_requirements(
            &self,
            _request: tonic::Request<ExtractRequest>,
        ) -> Result<TonicResponse<ExtractResponse>, Status> {
            Err(Status::unimplemented("not needed"))
        }

        async fn list_requirements(
            &self,
            request: tonic::Request<ListRequest>,
        ) -> Result<TonicResponse<ListResponse>, Status> {
            let request = request.into_inner();
            self.calls.lock().unwrap().list.push((
                request.status.clone(),
                request.page,
                request.page_size,
            ));
            Ok(TonicResponse::new(ListResponse {
                requirements: vec![test_requirement("req_list_1")],
                total: 6,
                total_pages: 2,
            }))
        }

        async fn get_requirement(
            &self,
            request: tonic::Request<GetRequest>,
        ) -> Result<TonicResponse<Requirement>, Status> {
            Ok(TonicResponse::new(test_requirement(
                &request.into_inner().id,
            )))
        }

        async fn confirm_requirement(
            &self,
            request: tonic::Request<ConfirmRequest>,
        ) -> Result<TonicResponse<OperationResponse>, Status> {
            let request = request.into_inner();
            self.calls
                .lock()
                .unwrap()
                .confirm
                .push((request.id.clone(), request.confirmed_by.clone()));
            if request.id == "req_failed_receipt" {
                return Ok(TonicResponse::new(OperationResponse {
                    success: false,
                    requirement: None,
                    error: FAILED_RECEIPT_DETAIL.to_owned(),
                }));
            }
            Ok(TonicResponse::new(OperationResponse {
                success: true,
                requirement: Some(test_requirement(&request.id)),
                error: String::new(),
            }))
        }

        async fn reject_requirement(
            &self,
            request: tonic::Request<RejectRequest>,
        ) -> Result<TonicResponse<OperationResponse>, Status> {
            let request = request.into_inner();
            self.calls.lock().unwrap().reject.push((
                request.id.clone(),
                request.reason.clone(),
                request.rejected_by.clone(),
            ));
            if request.id == "req_backend_error" {
                return Err(Status::internal(BACKEND_STATUS_DETAIL));
            }
            Ok(TonicResponse::new(OperationResponse {
                success: true,
                requirement: Some(test_requirement(&request.id)),
                error: request.reason,
            }))
        }

        async fn search_requirements(
            &self,
            _request: tonic::Request<SearchRequest>,
        ) -> Result<TonicResponse<SearchResponse>, Status> {
            Ok(TonicResponse::new(SearchResponse {
                requirements: Vec::new(),
                total: 0,
            }))
        }

        async fn health_check(
            &self,
            _request: tonic::Request<HealthRequest>,
        ) -> Result<TonicResponse<RequirementHealthResponse>, Status> {
            Ok(TonicResponse::new(RequirementHealthResponse {
                healthy: true,
                version: "recording".to_string(),
                services: Default::default(),
            }))
        }
    }

    fn test_requirement(id: &str) -> Requirement {
        Requirement {
            id: id.to_string(),
            title: "Requirement".to_string(),
            description: "description".to_string(),
            status: "PENDING".to_string(),
            priority: "MEDIUM".to_string(),
            category: "product".to_string(),
            source_quote: String::new(),
            confirmed_by: String::new(),
            confirmed_at: 0,
            rejection_reason: String::new(),
            created_at: 0,
            updated_at: 0,
        }
    }
}
