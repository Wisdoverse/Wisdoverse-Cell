use async_trait::async_trait;
use serde::Serialize;
use serde_json::Value;
use std::time::Duration;

use crate::RequestContext;

const CHAT_REQUEST_PATH: &str = "/api/v1/chat-agent/requests";
const MAX_RESPONSE_BYTES: usize = 32 * 1024;
const MAX_REPLY_BYTES: usize = 4 * 1024;

#[async_trait]
pub trait ChatAgent: Send + Sync {
    async fn reply(
        &self,
        message: &str,
        user_id: &str,
        chat_id: &str,
        context: &RequestContext,
    ) -> Result<String, ChatError>;
}

pub struct HttpChatAgent {
    url: String,
    internal_key: String,
    api_key: String,
    http: reqwest::Client,
}

impl HttpChatAgent {
    pub fn new(chat_agent_addr: &str, internal_key: String, api_key: String) -> Self {
        let address = chat_agent_addr.trim_end_matches('/');
        let scheme = if address.starts_with("http://") || address.starts_with("https://") {
            ""
        } else {
            "http://"
        };

        Self {
            url: format!("{scheme}{address}{CHAT_REQUEST_PATH}"),
            internal_key,
            api_key,
            http: reqwest::Client::builder()
                .redirect(reqwest::redirect::Policy::none())
                .retry(reqwest::retry::never())
                .timeout(Duration::from_secs(30))
                .build()
                .expect("build Chat Agent HTTP client"),
        }
    }
}

#[async_trait]
impl ChatAgent for HttpChatAgent {
    async fn reply(
        &self,
        message: &str,
        user_id: &str,
        chat_id: &str,
        context: &RequestContext,
    ) -> Result<String, ChatError> {
        let mut request = self
            .http
            .post(&self.url)
            .header("x-request-id", &context.request_id)
            .header("x-trace-id", &context.trace_id)
            .json(&ChatRequest {
                action: "chat_user_assistant",
                message,
                user_id,
                user_name: "",
                chat_id,
                chat_type: "p2p",
            });

        for (name, value) in [
            ("x-internal-key", &self.internal_key),
            ("x-api-key", &self.api_key),
        ] {
            if !value.is_empty() {
                let mut header = reqwest::header::HeaderValue::from_str(value)
                    .map_err(|_| ChatError::InvalidCredentials)?;
                header.set_sensitive(true);
                request = request.header(name, header);
            }
        }

        let mut response = request.send().await.map_err(|_| ChatError::Http)?;
        let status = response.status();
        if !status.is_success() {
            return Err(ChatError::Status(status.as_u16()));
        }

        let mut body = Vec::new();
        while let Some(chunk) = response.chunk().await.map_err(|_| ChatError::Http)? {
            if chunk.len() > MAX_RESPONSE_BYTES - body.len() {
                return Err(ChatError::ResponseTooLarge);
            }
            body.extend_from_slice(&chunk);
        }
        let payload: Value = serde_json::from_slice(&body).map_err(|_| ChatError::InvalidReply)?;
        let reply = payload["reply"].as_str().ok_or(ChatError::InvalidReply)?;
        let reply = reply.trim();
        let mut end = reply.len().min(MAX_REPLY_BYTES);
        while !reply.is_char_boundary(end) {
            end -= 1;
        }
        Ok(reply[..end].to_owned())
    }
}

#[derive(Serialize)]
struct ChatRequest<'a> {
    action: &'static str,
    message: &'a str,
    user_id: &'a str,
    user_name: &'static str,
    chat_id: &'a str,
    chat_type: &'static str,
}

#[derive(Debug, Eq, PartialEq)]
pub enum ChatError {
    InvalidCredentials,
    Http,
    Status(u16),
    ResponseTooLarge,
    InvalidReply,
}

#[cfg(test)]
mod tests {
    use super::{ChatAgent, ChatError, HttpChatAgent, RequestContext, CHAT_REQUEST_PATH};
    use axum::{response::Redirect, routing::post, Router};
    use tokio::{net::TcpListener, sync::mpsc};

    #[tokio::test]
    async fn chat_request_rejects_temporary_redirect() {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let (visited, mut visits) = mpsc::unbounded_channel();
        let app = Router::new()
            .route(
                CHAT_REQUEST_PATH,
                post(|| async { Redirect::temporary("/unexpected") }),
            )
            .route(
                "/unexpected",
                post(move || async move {
                    visited.send(()).unwrap();
                    "{}"
                }),
            );
        tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });

        let agent = HttpChatAgent::new(
            &address.to_string(),
            "test-internal-key".into(),
            "test-api-key".into(),
        );
        let context = RequestContext {
            request_id: "request".into(),
            trace_id: "trace".into(),
        };
        assert_eq!(
            agent.reply("hello", "user", "chat", &context).await,
            Err(ChatError::Status(307))
        );
        assert!(visits.try_recv().is_err());
    }
}
