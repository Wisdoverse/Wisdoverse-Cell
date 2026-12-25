use async_trait::async_trait;
use serde_json::{json, Map, Value};
use std::{error::Error, fmt, time::Duration};

use crate::feishu_outbound::Card;

#[async_trait]
pub trait BitableActionForwarder: Send + Sync {
    async fn confirm_update(&self, value: &Value, operator: &str) -> Result<Card, BitableError>;
    async fn create_record(&self, value: &Value, operator: &str) -> Result<Card, BitableError>;
    async fn reject_operation(
        &self,
        value: &Value,
        operator: &str,
        action_type: &str,
    ) -> Result<Card, BitableError>;
}

#[derive(Clone, Default)]
pub struct NoopBitableActionForwarder;

#[async_trait]
impl BitableActionForwarder for NoopBitableActionForwarder {
    async fn confirm_update(&self, _value: &Value, _operator: &str) -> Result<Card, BitableError> {
        Err(BitableError::NotConfigured)
    }

    async fn create_record(&self, _value: &Value, _operator: &str) -> Result<Card, BitableError> {
        Err(BitableError::NotConfigured)
    }

    async fn reject_operation(
        &self,
        _value: &Value,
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
    http: reqwest::Client,
}

impl HttpBitableActionForwarder {
    pub fn new(chat_agent_addr: impl Into<String>, internal_key: impl Into<String>) -> Self {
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
            http: reqwest::Client::builder()
                .timeout(Duration::from_secs(12))
                .build()
                .expect("build Bitable forward HTTP client"),
        }
    }

    async fn post_card(&self, path: &str, payload: Value) -> Result<Card, BitableError> {
        let mut request = self
            .http
            .post(format!("{}{}", self.base_url, path))
            .header("content-type", "application/json")
            .json(&payload);

        if !self.internal_key.is_empty() {
            request = request.header("x-internal-key", self.internal_key.as_str());
        }

        let response = request.send().await?;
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
    async fn confirm_update(&self, value: &Value, operator: &str) -> Result<Card, BitableError> {
        self.post_card(
            "/api/bitable/confirm",
            json!({
                "record_id": string_field(value, "record_id"),
                "fields": object_field(value, "fields"),
                "table_id": string_field(value, "table_id"),
                "user_id": operator,
                "action_id": string_field(value, "action_id"),
            }),
        )
        .await
    }

    async fn create_record(&self, value: &Value, operator: &str) -> Result<Card, BitableError> {
        self.post_card(
            "/api/bitable/create",
            json!({
                "fields": object_field(value, "fields"),
                "table_id": string_field(value, "table_id"),
                "user_id": operator,
                "action_id": string_field(value, "action_id"),
            }),
        )
        .await
    }

    async fn reject_operation(
        &self,
        value: &Value,
        operator: &str,
        action_type: &str,
    ) -> Result<Card, BitableError> {
        self.post_card(
            "/api/bitable/reject",
            json!({
                "action_type": action_type,
                "user_id": operator,
                "fields": object_field(value, "fields"),
                "table_id": string_field(value, "table_id"),
                "record_id": string_field(value, "record_id"),
            }),
        )
        .await
    }
}

#[derive(Debug)]
pub enum BitableError {
    NotConfigured,
    Http(reqwest::Error),
    Status(u16),
    EmptyCard,
}

impl BitableError {
    pub fn is_timeout(&self) -> bool {
        matches!(self, Self::Http(err) if err.is_timeout())
    }
}

impl fmt::Display for BitableError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::NotConfigured => write!(f, "chat service is not configured"),
            Self::Http(err) => write!(f, "bitable forward http error: {err}"),
            Self::Status(status) => write!(f, "bitable service returned HTTP {status}"),
            Self::EmptyCard => write!(f, "bitable service returned an empty card"),
        }
    }
}

impl Error for BitableError {}

impl From<reqwest::Error> for BitableError {
    fn from(value: reqwest::Error) -> Self {
        Self::Http(value)
    }
}

fn string_field(value: &Value, field: &str) -> String {
    value
        .get(field)
        .and_then(Value::as_str)
        .unwrap_or_default()
        .to_string()
}

fn object_field(value: &Value, field: &str) -> Value {
    value
        .get(field)
        .and_then(Value::as_object)
        .cloned()
        .map(Value::Object)
        .unwrap_or_else(|| Value::Object(Map::new()))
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
    const OPERATOR: &str = "ou_operator";

    #[tokio::test]
    async fn bitable_forwarder_sends_only_approval_reference_and_operator() {
        let recorder = Arc::new(Mutex::new(RecordedBitableForward::default()));
        let addr = spawn_bitable_recorder(recorder.clone()).await;
        let forwarder = HttpBitableActionForwarder::new(addr.to_string(), INTERNAL_KEY);
        let value = bitable_card_value();
        let expected = json!({"user_id": OPERATOR, "action_id": ACTION_ID});

        let card = forwarder
            .confirm_update(&value, OPERATOR)
            .await
            .expect("forward update approval");
        assert_eq!(card.header.unwrap()["template"], "green");
        assert_bitable_forward(&recorder, "/api/bitable/confirm", &expected);

        forwarder
            .create_record(&value, OPERATOR)
            .await
            .expect("forward create approval");
        assert_bitable_forward(&recorder, "/api/bitable/create", &expected);
    }

    #[tokio::test]
    async fn bitable_forwarder_sends_only_rejection_reference_operator_and_type() {
        let recorder = Arc::new(Mutex::new(RecordedBitableForward::default()));
        let addr = spawn_bitable_recorder(recorder.clone()).await;
        let forwarder = HttpBitableActionForwarder::new(addr.to_string(), INTERNAL_KEY);
        let value = bitable_card_value();

        for action_type in ["create", "update"] {
            forwarder
                .reject_operation(&value, OPERATOR, action_type)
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
        let forwarder = HttpBitableActionForwarder::new(format!("{addr}/redirect"), INTERNAL_KEY);

        let result = forwarder
            .confirm_update(&bitable_card_value(), OPERATOR)
            .await;

        assert!(recorder.lock().unwrap().path.is_empty());
        assert!(matches!(result, Err(BitableError::Status(307))));
    }

    fn bitable_card_value() -> Value {
        json!({
            "action_id": ACTION_ID,
            "user_id": "ou_card_value",
            "record_id": "rec_card_value",
            "table_id": "tbl_card_value",
            "fields": {"Status": "Done"},
            "action_type": "card_value",
        })
    }

    fn assert_bitable_forward(recorder: &Mutex<RecordedBitableForward>, path: &str, body: &Value) {
        let recorded = recorder.lock().unwrap();
        assert_eq!(recorded.path, path);
        assert_eq!(recorded.internal_key, INTERNAL_KEY);
        assert_eq!(&recorded.body, body);
    }

    #[derive(Default)]
    struct RecordedBitableForward {
        path: String,
        internal_key: String,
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
        recorded.internal_key = headers
            .get("x-internal-key")
            .and_then(|value| value.to_str().ok())
            .unwrap_or_default()
            .to_string();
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
