#![cfg(unix)]

use std::{
    io::{BufRead, BufReader, Read, Write},
    net::{TcpListener, TcpStream},
    os::{fd::OwnedFd, unix::net::UnixStream},
    process::{Child, Command},
    time::{Duration, Instant},
};

struct Gateway(Child);

impl Drop for Gateway {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

#[test]
fn gateway_logs_omit_credentials_and_untrusted_request_values() {
    const MARKER: &str = "GATEWAYLOGPRIVACYFIXTURE";
    const TIMEOUT: Duration = Duration::from_secs(10);
    const KEY: &str = "abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG";

    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let addr = listener.local_addr().unwrap();
    let (reader, writer) = UnixStream::pair().unwrap();
    reader.set_read_timeout(Some(TIMEOUT)).unwrap();
    let writer: OwnedFd = writer.into();
    drop(listener);
    let gateway = Gateway(
        Command::new(env!("CARGO_BIN_EXE_wisdoverse-cell-rust-gateway"))
            .env_clear()
            .envs([
                ("GATEWAY_SERVER_PORT", addr.port().to_string().as_str()),
                (
                    "GATEWAY_REDIS_ADDR",
                    &format!("redis://fixture:{MARKER}@127.0.0.1:0"),
                ),
                (
                    "GATEWAY_GRPC_AI_SERVICE_ADDR",
                    &format!("fixture:{MARKER}@127.0.0.1:0/invalid path"),
                ),
                ("GATEWAY_WECOM_CORP_ID", "fixture-corp"),
                ("GATEWAY_WECOM_TOKEN", "fixture-token"),
                ("GATEWAY_WECOM_ENCODING_AES_KEY", KEY),
            ])
            .stdout(writer.try_clone().unwrap())
            .stderr(writer)
            .spawn()
            .expect("start the Rust gateway"),
    );
    let mut reader = BufReader::new(reader);
    let mut logs = String::new();
    let started = Instant::now();
    while !logs.contains("starting rust gateway") {
        assert!(started.elapsed() < TIMEOUT, "gateway startup timed out");
        assert!(reader.read_line(&mut logs).expect("read startup log") > 0);
    }

    let webhook = format!(
        "/api/wecom/webhook?msg_signature={MARKER}&echostr={MARKER}&timestamp=1&nonce=fixture"
    );
    let path = format!("/{MARKER}");
    for (method, path, status) in [
        ("GET", "/health", 200),
        ("GET", &webhook, 403),
        (MARKER, &path, 404),
    ] {
        let mut stream = TcpStream::connect_timeout(&addr, TIMEOUT).unwrap();
        stream.set_read_timeout(Some(TIMEOUT)).unwrap();
        stream.set_write_timeout(Some(TIMEOUT)).unwrap();
        write!(
            stream,
            "{method} {path} HTTP/1.1\r\nHost: {addr}\r\nConnection: close\r\nUser-Agent: {MARKER}\r\nX-Request-ID: request-{MARKER}\r\nX-Trace-ID: trace-{MARKER}\r\n\r\n"
        ).expect("send test request");
        let mut response = String::new();
        stream
            .read_to_string(&mut response)
            .expect("read test response");
        let (headers, _) = response
            .split_once("\r\n\r\n")
            .expect("read response headers");
        assert!(headers.starts_with(&format!("HTTP/1.1 {status} ")));
        assert!(headers.contains(&format!("\r\nx-request-id: request-{MARKER}")));
        assert!(headers.contains(&format!("\r\nx-trace-id: trace-{MARKER}")));
    }

    drop(gateway);
    reader
        .read_to_string(&mut logs)
        .expect("collect gateway logs");
    let completions: Vec<_> = logs
        .lines()
        .filter_map(|line| serde_json::from_str::<serde_json::Value>(line).ok())
        .filter(|log| log["fields"]["message"] == "request completed")
        .collect();
    for status in [200, 403, 404] {
        assert!(
            completions
                .iter()
                .any(|log| log["fields"]["status"] == status),
            "missing gateway completion log for status {status}"
        );
    }
    assert!(
        !logs.contains(MARKER),
        "gateway logs contain a private fixture value"
    );
}
