use async_trait::async_trait;
use serde::{Deserialize, Serialize};
use std::{error::Error, fmt, time::Duration};

#[derive(Clone, Debug, Deserialize, Eq, PartialEq)]
pub struct PjmDecompositionResult {
    pub success: bool,
    pub wp_id: i64,
    pub action: String,
    #[serde(default)]
    pub message: String,
    #[serde(default)]
    pub subject: String,
    #[serde(default)]
    pub story_count: i32,
    #[serde(default)]
    pub task_count: i32,
}

#[async_trait]
pub trait PjmActionForwarder: Send + Sync {
    async fn forward_decomposition_action(
        &self,
        wp_id: i64,
        action: &str,
        operator: &str,
        proposal_id: Option<&str>,
        reason: Option<&str>,
    ) -> Result<PjmDecompositionResult, PjmForwardError>;
}

#[derive(Clone, Default)]
pub struct NoopPjmActionForwarder;

#[async_trait]
impl PjmActionForwarder for NoopPjmActionForwarder {
    async fn forward_decomposition_action(
        &self,
        _wp_id: i64,
        _action: &str,
        _operator: &str,
        _proposal_id: Option<&str>,
        _reason: Option<&str>,
    ) -> Result<PjmDecompositionResult, PjmForwardError> {
        Err(PjmForwardError::NotConfigured)
    }
}

#[derive(Clone)]
pub struct HttpPjmActionForwarder {
    base_url: String,
    internal_key: String,
    api_key: String,
    http: reqwest::Client,
}

impl HttpPjmActionForwarder {
    pub fn new(pjm_agent_addr: impl Into<String>, internal_key: impl Into<String>) -> Self {
        Self::with_api_key(pjm_agent_addr, internal_key, "")
    }

    pub fn with_api_key(
        pjm_agent_addr: impl Into<String>,
        internal_key: impl Into<String>,
        api_key: impl Into<String>,
    ) -> Self {
        let pjm_agent_addr = pjm_agent_addr.into();
        let base_url =
            if pjm_agent_addr.starts_with("http://") || pjm_agent_addr.starts_with("https://") {
                pjm_agent_addr.trim_end_matches('/').to_string()
            } else {
                format!("http://{}", pjm_agent_addr.trim_end_matches('/'))
            };

        Self {
            base_url,
            internal_key: internal_key.into(),
            api_key: api_key.into(),
            http: reqwest::Client::builder()
                .redirect(reqwest::redirect::Policy::none())
                .timeout(Duration::from_secs(12))
                .build()
                .expect("build PJM forward HTTP client"),
        }
    }
}

#[async_trait]
impl PjmActionForwarder for HttpPjmActionForwarder {
    async fn forward_decomposition_action(
        &self,
        wp_id: i64,
        action: &str,
        operator: &str,
        proposal_id: Option<&str>,
        reason: Option<&str>,
    ) -> Result<PjmDecompositionResult, PjmForwardError> {
        let mut request = self
            .http
            .post(format!(
                "{}/api/v1/pm/decompose/{}/{}",
                self.base_url, wp_id, action
            ))
            .header("content-type", "application/json")
            .json(&DecompositionActionRequest {
                operator,
                proposal_id,
                reason,
            });

        let credentials = [
            ("x-internal-key", self.internal_key.as_str()),
            ("x-api-key", self.api_key.as_str()),
        ];
        for (name, value) in credentials {
            if !value.is_empty() {
                request = request.header(name, value);
            }
        }

        let mut request = request.build()?;
        for (name, _) in credentials {
            if let Some(value) = request.headers_mut().get_mut(name) {
                value.set_sensitive(true);
            }
        }
        let response = self.http.execute(request).await?;
        let status = response.status();
        if !status.is_success() {
            return Err(PjmForwardError::Status(status.as_u16()));
        }

        Ok(response.json::<PjmDecompositionResult>().await?)
    }
}

#[derive(Debug)]
pub enum PjmForwardError {
    NotConfigured,
    Http(reqwest::Error),
    Status(u16),
}

impl fmt::Display for PjmForwardError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::NotConfigured => write!(f, "pjm-agent forwarding is not configured"),
            Self::Http(err) => write!(f, "pjm forward http error: {err}"),
            Self::Status(status) => write!(f, "pjm-agent returned HTTP {status}"),
        }
    }
}

impl Error for PjmForwardError {}

impl From<reqwest::Error> for PjmForwardError {
    fn from(value: reqwest::Error) -> Self {
        Self::Http(value)
    }
}

#[derive(Debug, Serialize)]
struct DecompositionActionRequest<'a> {
    operator: &'a str,
    #[serde(skip_serializing_if = "Option::is_none")]
    proposal_id: Option<&'a str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    reason: Option<&'a str>,
}

#[cfg(test)]
mod tests {
    use super::{HttpPjmActionForwarder, PjmActionForwarder, PjmForwardError};
    use axum::{extract::State, http::HeaderMap, response::Redirect, routing::post, Json, Router};
    use serde_json::{json, Value};
    use std::{
        net::SocketAddr,
        sync::{Arc, Mutex},
    };
    use tokio::net::TcpListener;

    #[tokio::test]
    async fn forwards_decomposition_decisions_to_pjm_api_with_both_keys() {
        let recorder = Arc::new(Mutex::new(RecordedPjmForward::default()));
        let addr = spawn_pjm_recorder(recorder.clone()).await;
        let forwarder = HttpPjmActionForwarder::with_api_key(
            addr.to_string(),
            "fixture-internal-key",
            "fixture-api-key",
        );
        for (decision, proposal_id, reason, expected_body) in [
            (
                "approve",
                Some("Proposal-Mixed_Case"),
                None,
                json!({"operator": "ou_operator", "proposal_id": "Proposal-Mixed_Case"}),
            ),
            (
                "reject",
                Some("Proposal-Mixed_Case"),
                Some("Review reason"),
                json!({
                    "operator": "ou_operator",
                    "proposal_id": "Proposal-Mixed_Case",
                    "reason": "Review reason",
                }),
            ),
            ("approve", None, None, json!({"operator": "ou_operator"})),
            (
                "reject",
                Some(""),
                None,
                json!({"operator": "ou_operator", "proposal_id": ""}),
            ),
        ] {
            let result = forwarder
                .forward_decomposition_action(42, decision, "ou_operator", proposal_id, reason)
                .await
                .expect("forward decomposition decision");

            assert_eq!(result.action, decision);
            assert_eq!(result.wp_id, 42);
            let recorded = recorder.lock().unwrap();
            assert_eq!(recorded.path, format!("/api/v1/pm/decompose/42/{decision}"));
            assert_eq!(recorded.headers["x-internal-key"], "fixture-internal-key");
            assert_eq!(recorded.headers["x-api-key"], "fixture-api-key");
            assert_eq!(recorded.body, expected_body);
        }
    }

    #[tokio::test]
    async fn omits_empty_pjm_credentials() {
        let recorder = Arc::new(Mutex::new(RecordedPjmForward::default()));
        let addr = spawn_pjm_recorder(recorder.clone()).await;
        for internal_key in ["fixture-internal-key", ""] {
            HttpPjmActionForwarder::new(addr.to_string(), internal_key)
                .forward_decomposition_action(42, "approve", "ou_operator", None, None)
                .await
                .expect("forward a development decision");
            let recorded = recorder.lock().unwrap();
            assert!(!recorded.headers.contains_key("x-api-key"));
            assert_eq!(
                recorded.headers.contains_key("x-internal-key"),
                !internal_key.is_empty(),
            );
        }
    }

    #[tokio::test]
    async fn does_not_follow_pjm_decision_redirects() {
        let recorder = Arc::new(Mutex::new(RecordedPjmForward::default()));
        let addr = spawn_pjm_recorder(recorder.clone()).await;
        let forwarder = HttpPjmActionForwarder::with_api_key(
            addr.to_string(),
            "fixture-internal-key",
            "fixture-api-key",
        );

        let result = forwarder
            .forward_decomposition_action(44, "approve", "ou_operator", None, None)
            .await;

        assert!(matches!(result, Err(PjmForwardError::Status(307))));
        assert!(recorder.lock().unwrap().path.is_empty());
    }

    #[tokio::test]
    async fn rejects_incomplete_pjm_success_response() {
        let recorder = Arc::new(Mutex::new(RecordedPjmForward::default()));
        let addr = spawn_pjm_recorder(recorder).await;
        let forwarder = HttpPjmActionForwarder::new(addr.to_string(), "secret-key");

        let result = forwarder
            .forward_decomposition_action(43, "approve", "ou_operator", None, None)
            .await;

        assert!(result.is_err());
    }

    #[derive(Default)]
    struct RecordedPjmForward {
        path: String,
        headers: HeaderMap,
        body: Value,
    }

    async fn spawn_pjm_recorder(recorder: Arc<Mutex<RecordedPjmForward>>) -> SocketAddr {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let app = Router::new()
            .route(
                "/api/v1/pm/decompose/42/{decision}",
                post(record_pjm_forward),
            )
            .route(
                "/api/v1/pm/decompose/43/approve",
                post(|| async { Json(json!({"success": true})) }),
            )
            .route(
                "/api/v1/pm/decompose/44/approve",
                post(|| async { Redirect::temporary("/api/v1/pm/decompose/42/approve") }),
            )
            .with_state(recorder);

        tokio::spawn(async move {
            axum::serve(listener, app)
                .await
                .expect("recording pjm forward server");
        });
        addr
    }

    async fn record_pjm_forward(
        State(recorder): State<Arc<Mutex<RecordedPjmForward>>>,
        headers: HeaderMap,
        uri: axum::http::Uri,
        Json(body): Json<Value>,
    ) -> Json<Value> {
        let mut recorded = recorder.lock().unwrap();
        recorded.path = uri.path().to_string();
        recorded.headers = headers;
        recorded.body = body;
        Json(json!({
            "success": true,
            "wp_id": 42,
            "action": uri.path().rsplit('/').next().unwrap(),
            "message": "Written to OP",
            "subject": "Split feature",
            "story_count": 1,
            "task_count": 3
        }))
    }
}
