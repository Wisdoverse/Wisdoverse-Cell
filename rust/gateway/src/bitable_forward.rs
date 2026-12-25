use async_trait::async_trait;
use serde::Serialize;
use std::{error::Error, fmt, time::Duration};

use crate::feishu_outbound::Card;

#[async_trait]
pub trait BitableActionForwarder: Send + Sync {
    async fn confirm_update(&self, action_id: &str, operator: &str) -> Result<Card, BitableError>;
    async fn create_record(&self, action_id: &str, operator: &str) -> Result<Card, BitableError>;
    async fn reject_operation(
        &self,
        action_id: &str,
        operator: &str,
        action_type: &str,
    ) -> Result<Card, BitableError>;
}

#[derive(Clone, Default)]
pub struct NoopBitableActionForwarder;

#[async_trait]
impl BitableActionForwarder for NoopBitableActionForwarder {
    async fn confirm_update(
        &self,
        _action_id: &str,
        _operator: &str,
    ) -> Result<Card, BitableError> {
        Err(BitableError::NotConfigured)
    }

    async fn create_record(&self, _action_id: &str, _operator: &str) -> Result<Card, BitableError> {
        Err(BitableError::NotConfigured)
    }

    async fn reject_operation(
        &self,
        _action_id: &str,
        _operator: &str,
        _action_type: &str,
    ) -> Result<Card, BitableError> {
        Err(BitableError::NotConfigured)
    }
}

#[derive(Clone)]
pub struct HttpBitableActionForwarder {
    base_url: String,
    internal_key: String,
    api_key: String,
    http: reqwest::Client,
}

impl HttpBitableActionForwarder {
    pub fn new(
        chat_agent_addr: impl Into<String>,
        internal_key: impl Into<String>,
        api_key: impl Into<String>,
    ) -> Self {
        let chat_agent_addr = chat_agent_addr.into();
        let base_url =
            if chat_agent_addr.starts_with("http://") || chat_agent_addr.starts_with("https://") {
                chat_agent_addr.trim_end_matches('/').to_string()
            } else {
                format!("http://{}", chat_agent_addr.trim_end_matches('/'))
            };

        Self {
            base_url,
            internal_key: internal_key.into(),
            api_key: api_key.into(),
            http: reqwest::Client::builder()
                .redirect(reqwest::redirect::Policy::none())
                .retry(reqwest::retry::never())
                .timeout(Duration::from_secs(12))
                .build()
                .expect("build Bitable forward HTTP client"),
        }
    }

    async fn post_card(
        &self,
        path: &str,
        action_id: &str,
        operator: &str,
        action_type: Option<&str>,
    ) -> Result<Card, BitableError> {
        let mut request =
            self.http
                .post(format!("{}{}", self.base_url, path))
                .json(&BitableDecisionRequest {
                    action_id,
                    user_id: operator,
                    action_type,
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
            return Err(BitableError::Status(status.as_u16()));
        }

        let card = response.json::<Card>().await?;
        if card.header.is_none() && card.elements.is_empty() {
            return Err(BitableError::EmptyCard);
        }
        Ok(card)
    }
}

#[async_trait]
impl BitableActionForwarder for HttpBitableActionForwarder {
    async fn confirm_update(&self, action_id: &str, operator: &str) -> Result<Card, BitableError> {
        self.post_card("/api/bitable/confirm", action_id, operator, None)
            .await
    }

    async fn create_record(&self, action_id: &str, operator: &str) -> Result<Card, BitableError> {
        self.post_card("/api/bitable/create", action_id, operator, None)
            .await
    }

    async fn reject_operation(
        &self,
        action_id: &str,
        operator: &str,
        action_type: &str,
    ) -> Result<Card, BitableError> {
        self.post_card(
            "/api/bitable/reject",
            action_id,
            operator,
            Some(action_type),
        )
        .await
    }
}

#[derive(Debug)]
pub enum BitableError {
    NotConfigured,
    Http,
    Timeout,
    Status(u16),
    EmptyCard,
}

impl fmt::Display for BitableError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::NotConfigured => write!(f, "chat service is not configured"),
            Self::Http => write!(f, "bitable forward HTTP error"),
            Self::Timeout => write!(f, "bitable forward timed out"),
            Self::Status(status) => write!(f, "bitable service returned HTTP {status}"),
            Self::EmptyCard => write!(f, "bitable service returned an empty card"),
        }
    }
}

impl Error for BitableError {}

impl From<reqwest::Error> for BitableError {
    fn from(value: reqwest::Error) -> Self {
        if value.is_timeout() {
            Self::Timeout
        } else {
            Self::Http
        }
    }
}

#[derive(Serialize)]
struct BitableDecisionRequest<'a> {
    action_id: &'a str,
    user_id: &'a str,
    #[serde(skip_serializing_if = "Option::is_none")]
    action_type: Option<&'a str>,
}

#[cfg(test)]
mod tests {
    use super::{BitableActionForwarder, BitableError, HttpBitableActionForwarder};
    use axum::{extract::State, http::HeaderMap, response::Redirect, routing::post, Json, Router};
    use serde_json::{json, Value};
    use std::{
        net::SocketAddr,
        sync::{Arc, Mutex},
    };
    use tokio::net::TcpListener;

    const ACTION_ID: &str = "0ceb5272-6afc-47b6-9b71-bcc9f2d03806";
    const INTERNAL_KEY: &str = "fixture-internal-key";
    const API_KEY: &str = "fixture-api-key";
    const OPERATOR: &str = "ou_operator";

    #[tokio::test]
    async fn bitable_forwarder_sends_only_approval_reference_and_operator() {
        let recorder = Arc::new(Mutex::new(RecordedBitableForward::default()));
        let addr = spawn_bitable_recorder(recorder.clone()).await;
        let forwarder = HttpBitableActionForwarder::new(addr.to_string(), INTERNAL_KEY, API_KEY);
        let expected = json!({"user_id": OPERATOR, "action_id": ACTION_ID});

        let card = forwarder
            .confirm_update(ACTION_ID, OPERATOR)
            .await
            .expect("forward update approval");
        assert_eq!(card.header.unwrap()["template"], "green");
        assert_bitable_forward(&recorder, "/api/bitable/confirm", &expected);

        forwarder
            .create_record(ACTION_ID, OPERATOR)
            .await
            .expect("forward create approval");
        assert_bitable_forward(&recorder, "/api/bitable/create", &expected);
    }

    #[tokio::test]
    async fn bitable_forwarder_sends_only_rejection_reference_operator_and_type() {
        let recorder = Arc::new(Mutex::new(RecordedBitableForward::default()));
        let addr = spawn_bitable_recorder(recorder.clone()).await;
        let forwarder = HttpBitableActionForwarder::new(addr.to_string(), INTERNAL_KEY, API_KEY);

        for action_type in ["create", "update"] {
            forwarder
                .reject_operation(ACTION_ID, OPERATOR, action_type)
                .await
                .expect("forward rejection");
            assert_bitable_forward(
                &recorder,
                "/api/bitable/reject",
                &json!({
                    "user_id": OPERATOR,
                    "action_id": ACTION_ID,
                    "action_type": action_type,
                }),
            );
        }
    }

    #[tokio::test]
    async fn bitable_forwarder_does_not_follow_redirects() {
        let recorder = Arc::new(Mutex::new(RecordedBitableForward::default()));
        let addr = spawn_bitable_recorder(recorder.clone()).await;
        let forwarder =
            HttpBitableActionForwarder::new(format!("{addr}/redirect"), INTERNAL_KEY, API_KEY);

        let result = forwarder.confirm_update(ACTION_ID, OPERATOR).await;

        assert!(recorder.lock().unwrap().path.is_empty());
        assert!(matches!(result, Err(BitableError::Status(307))));
    }

    fn assert_bitable_forward(recorder: &Mutex<RecordedBitableForward>, path: &str, body: &Value) {
        let recorded = recorder.lock().unwrap();
        assert_eq!(recorded.path, path);
        assert_eq!(recorded.headers["x-internal-key"], INTERNAL_KEY);
        assert_eq!(recorded.headers["x-api-key"], API_KEY);
        assert_eq!(&recorded.body, body);
    }

    #[derive(Default)]
    struct RecordedBitableForward {
        path: String,
        headers: HeaderMap,
        body: Value,
    }

    async fn spawn_bitable_recorder(recorder: Arc<Mutex<RecordedBitableForward>>) -> SocketAddr {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let app = Router::new()
            .route("/api/bitable/confirm", post(record_bitable_forward))
            .route("/api/bitable/create", post(record_bitable_forward))
            .route("/api/bitable/reject", post(record_bitable_forward))
            .route(
                "/redirect/api/bitable/confirm",
                post(|| async { Redirect::temporary("/api/bitable/confirm") }),
            )
            .with_state(recorder);

        tokio::spawn(async move {
            axum::serve(listener, app)
                .await
                .expect("recording bitable forward server");
        });
        addr
    }

    async fn record_bitable_forward(
        State(recorder): State<Arc<Mutex<RecordedBitableForward>>>,
        headers: HeaderMap,
        uri: axum::http::Uri,
        Json(body): Json<Value>,
    ) -> Json<Value> {
        let mut recorded = recorder.lock().unwrap();
        recorded.path = uri.path().to_string();
        recorded.headers = headers;
        recorded.body = body;
        Json(json!({
            "header": {
                "title": {"tag": "plain_text", "content": "表格操作完成"},
                "template": "green"
            },
            "elements": [{"tag": "markdown", "content": "ok"}]
        }))
    }
}
