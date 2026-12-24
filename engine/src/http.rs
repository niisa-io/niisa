// SPDX-License-Identifier: AGPL-3.0-only
//! MCP over HTTP (milestone 10 step 4, docs/identity-and-access.md): `niisa serve FOLDER --models
//! --http ADDR:PORT`, MCP's Streamable HTTP transport.
//!
//! `POST /mcp` takes one JSON-RPC message and answers it as JSON (no event stream: niisa sends
//! nothing unasked); `DELETE /mcp` ends a session; `GET /mcp` answers 405. `initialize` starts a
//! session, named by the `Mcp-Session-Id` header the answer carries and every later request
//! sends. Calls run on the same pool of call threads as socket sessions (socket.rs), so reads go
//! side by side and writes one at a time, and nothing in the engine changes for HTTP.
//!
//! Every request carries `Authorization: Bearer <token>` (a token from `niisa token create`);
//! without a valid one the answer is a bare 401. The session acts for the token's principal, cut
//! to its models and ceiling, and a session is used only with the token that started it. A
//! request from a browser (an `Origin` header) is refused unless that origin is allowed. Each
//! token may make so many requests a minute. Off 127.0.0.1 niisa answers only over TLS (rustls,
//! from `--tls-cert` and `--tls-key`); it does not start without an access store with a server
//! admin. The token and the `Authorization` header are never logged.

use crate::hub::Hub;
use crate::log;
use parking_lot::RwLock;
use serde_json::{json, Value};
use std::collections::HashMap;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{SocketAddr, TcpListener, TcpStream};
use std::path::Path;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{mpsc, Arc, Mutex};
use std::time::{Duration, Instant};

pub struct HttpConfig {
    pub addr: SocketAddr,
    pub tls: Option<Arc<rustls::ServerConfig>>,
    /// Origins (scheme://host:port) of browser pages allowed to call; any other is refused.
    pub origins: Vec<String>,
    /// Requests a minute per token.
    pub rate: u32,
}

/// The default address (`--http` with no value given is not accepted; this is what the docs suggest).
pub const DEFAULT_ADDR: &str = "127.0.0.1:8770";
/// Requests a minute per token when `--http-rate` does not say.
pub const DEFAULT_RATE: u32 = 3000;
const MAX_BODY: usize = 64 << 20; // load_data and import calls carry data
const MAX_HEAD: u64 = 16 << 10;
const MAX_CONNECTIONS: usize = 256;
const MAX_SESSIONS: usize = 1000;
/// A session unused this long is closed (its client initializes again).
const IDLE: Duration = Duration::from_secs(3600);
/// A connection that sends nothing this long is closed.
const KEEP_ALIVE: Duration = Duration::from_secs(60);
/// A request's head must arrive within this, however slowly it trickles in.
const HEAD_DEADLINE: Duration = Duration::from_secs(30);

struct HttpSession {
    sid: u64,
    token: String,
    last: Instant,
}

struct State {
    calls: mpsc::Sender<crate::socket::Job>,
    sessions: Mutex<HashMap<String, HttpSession>>,
    /// Per token id: requests left, and when that was counted.
    buckets: Mutex<HashMap<String, (f64, Instant)>>,
    config: HttpConfig,
    open: AtomicUsize,
}

/// The TLS configuration from PEM files: a certificate chain and its private key.
pub fn load_tls(cert: &Path, key: &Path) -> Result<Arc<rustls::ServerConfig>, String> {
    use rustls_pki_types::pem::PemObject;
    use rustls_pki_types::{CertificateDer, PrivateKeyDer};
    let certs = CertificateDer::pem_file_iter(cert)
        .and_then(|i| i.collect::<Result<Vec<_>, _>>())
        .map_err(|e| format!("--tls-cert {}: {e}", cert.display()))?;
    if certs.is_empty() {
        return Err(format!("--tls-cert {}: no certificate in it", cert.display()));
    }
    let key = PrivateKeyDer::from_pem_file(key).map_err(|e| format!("--tls-key {}: {e}", key.display()))?;
    let config = rustls::ServerConfig::builder_with_provider(Arc::new(rustls::crypto::ring::default_provider()))
        .with_safe_default_protocol_versions()
        .map_err(|e| format!("TLS: {e}"))?
        .with_no_client_auth()
        .with_single_cert(certs, key)
        .map_err(|e| format!("--tls-cert and --tls-key: {e}"))?;
    Ok(Arc::new(config))
}

/// `--http VALUE`: ADDR:PORT, or a port alone (on 127.0.0.1).
pub fn parse_addr(v: &str) -> Result<SocketAddr, String> {
    let full = if v.chars().all(|c| c.is_ascii_digit()) { format!("127.0.0.1:{v}") } else { v.to_string() };
    full.parse::<SocketAddr>().map_err(|_| format!("--http takes ADDR:PORT (for example {DEFAULT_ADDR}) or a port, not '{v}'"))
}

/// Start answering on the configured address; the URL clients use. Refuses when the folder has
/// no access store with a server admin, or when the address is off this machine and there is no TLS.
pub fn start(hub: Arc<RwLock<Hub>>, config: HttpConfig) -> Result<String, String> {
    let folder = crate::access::folder().ok_or("--http serves a models folder: niisa serve FOLDER --models --http ADDR:PORT")?;
    if let Some(problem) = crate::access::http_problem(&folder) {
        return Err(problem);
    }
    if !config.addr.ip().is_loopback() && config.tls.is_none() {
        return Err(format!(
            "--http {}: off this machine niisa answers only over TLS. Give --tls-cert and --tls-key, or listen on 127.0.0.1 behind a reverse proxy that does TLS.",
            config.addr
        ));
    }
    let listener = TcpListener::bind(config.addr).map_err(|e| format!("--http {}: {e}", config.addr))?;
    let addr = listener.local_addr().map_err(|e| e.to_string())?;
    let url = format!("{}://{addr}/mcp", if config.tls.is_some() { "https" } else { "http" });
    let state = Arc::new(State {
        calls: crate::socket::call_pool(hub, crate::socket::call_threads()),
        sessions: Mutex::new(HashMap::new()),
        buckets: Mutex::new(HashMap::new()),
        config,
        open: AtomicUsize::new(0),
    });
    log::event(log::Level::Info, "listening", json!({"http": url, "tls": state.config.tls.is_some(), "rate_per_minute": state.config.rate}));
    crate::sessions::start_sampler();
    std::thread::Builder::new()
        .name("niisa-http".into())
        .spawn(move || {
            for stream in listener.incoming() {
                let Ok(stream) = stream else { continue };
                if state.open.load(Ordering::Relaxed) >= MAX_CONNECTIONS {
                    let mut s = stream;
                    let _ = respond(&mut s, 503, b"{\"error\":\"Too many connections.\"}", &[], false);
                    continue;
                }
                state.open.fetch_add(1, Ordering::Relaxed);
                let st = state.clone();
                let spawned = std::thread::Builder::new().name("niisa-http-conn".into()).spawn(move || {
                    connection(&st, stream);
                    st.open.fetch_sub(1, Ordering::Relaxed);
                });
                if spawned.is_err() {
                    state.open.fetch_sub(1, Ordering::Relaxed);
                }
            }
        })
        .map_err(|e| e.to_string())?;
    Ok(url)
}

fn connection(st: &State, tcp: TcpStream) {
    let peer = tcp.peer_addr().map(|a| a.ip().to_string()).unwrap_or_default();
    let _ = tcp.set_read_timeout(Some(KEEP_ALIVE));
    let _ = tcp.set_nodelay(true);
    match &st.config.tls {
        Some(tls) => {
            let Ok(conn) = rustls::ServerConnection::new(tls.clone()) else { return };
            requests(st, rustls::StreamOwned::new(conn, tcp), &peer);
        }
        None => requests(st, tcp, &peer),
    }
}

struct Request {
    method: String,
    path: String,
    headers: HashMap<String, String>,
    /// Content-Length; the body is read only once the token is good (`body`).
    length: usize,
    body: Option<Vec<u8>>,
    keep_alive: bool,
}

/// Requests on one connection, answered in turn, until it closes or asks to.
fn requests<S: Read + Write>(st: &State, stream: S, peer: &str) {
    let mut r = BufReader::new(stream);
    loop {
        let mut req = match read_request(&mut r) {
            Ok(Some(req)) => req,
            Ok(None) => return,
            Err((status, problem)) => {
                let _ = respond(r.get_mut(), status, json!({"error": problem}).to_string().as_bytes(), &[], false);
                return;
            }
        };
        let start = Instant::now();
        let (status, body, headers, who) = handle(st, &mut req, &mut r);
        // A body left unread (a refusal before it) cannot be skipped safely: close.
        let keep = req.keep_alive && (req.length == 0 || req.body.is_some());
        let level = if matches!(status, 401 | 403 | 429) { log::Level::Info } else { log::Level::Debug };
        log::event(level, if status >= 400 { "http_refused" } else { "http" },
                   json!({"peer": peer, "method": req.method, "status": status, "ms": start.elapsed().as_millis() as u64,
                          "principal": who.0, "token": who.1, "why": who.2}));
        if !respond(r.get_mut(), status, &body, &headers, keep) || !keep {
            return;
        }
    }
}

/// One request's head (its body waits for the token). None: the connection closed (or went quiet) between requests.
fn read_request<S: Read>(r: &mut BufReader<S>) -> Result<Option<Request>, (u16, String)> {
    let mut head = r.by_ref().take(MAX_HEAD);
    let mut line = String::new();
    match head.read_line(&mut line) {
        Ok(0) | Err(_) => return Ok(None),
        Ok(_) => {}
    }
    let mut parts = line.split_whitespace();
    let (Some(method), Some(target), Some(version)) = (parts.next(), parts.next(), parts.next()) else {
        return Err((400, "Not an HTTP request.".into()));
    };
    let (method, version) = (method.to_string(), version.to_string());
    let path = target.split('?').next().unwrap_or("").to_string();
    let mut headers: HashMap<String, String> = HashMap::new();
    let started = Instant::now();
    loop {
        if started.elapsed() > HEAD_DEADLINE {
            return Err((408, "The request's headers took too long.".into()));
        }
        let mut h = String::new();
        match head.read_line(&mut h) {
            Ok(0) => return Err((431, "The request's headers are too long.".into())),
            Ok(_) => {}
            Err(_) => return Ok(None),
        }
        let h = h.trim_end();
        if h.is_empty() {
            break;
        }
        if let Some((k, v)) = h.split_once(':') {
            let k = k.trim().to_ascii_lowercase();
            // Two of these could be read one way here and another by a proxy in front (smuggling).
            if headers.contains_key(&k) && matches!(k.as_str(), "content-length" | "transfer-encoding" | "authorization" | "mcp-session-id" | "host") {
                return Err((400, format!("The {k} header is given twice.")));
            }
            headers.insert(k, v.trim().to_string());
        }
    }
    if headers.get("transfer-encoding").is_some_and(|t| !t.eq_ignore_ascii_case("identity")) {
        return Err((411, "Send the body with a Content-Length.".into()));
    }
    let length = match headers.get("content-length") {
        Some(l) => l.parse::<usize>().map_err(|_| (400, "Content-Length is not a number.".to_string()))?,
        None => 0,
    };
    if length > MAX_BODY {
        return Err((413, format!("The body is over {} MB.", MAX_BODY >> 20)));
    }
    let connection = headers.get("connection").map(|c| c.to_ascii_lowercase()).unwrap_or_default();
    let keep_alive = if version == "HTTP/1.0" { connection.contains("keep-alive") } else { !connection.contains("close") };
    Ok(Some(Request { method, path, headers, length, body: None, keep_alive }))
}

type Who = (Option<String>, Option<String>, Option<String>); // principal, token id, why refused
type Answer = (u16, Vec<u8>, Vec<(String, String)>, Who);

fn refused(status: u16, problem: &str, headers: Vec<(String, String)>, who: Who) -> Answer {
    (status, json!({"error": problem}).to_string().into_bytes(), headers, who)
}

/// The body, read as it arrives (never allocated ahead from what Content-Length claims).
fn read_body<S: Read>(r: &mut BufReader<S>, req: &mut Request) -> bool {
    let mut body = Vec::new();
    let ok = r.by_ref().take(req.length as u64).read_to_end(&mut body).is_ok_and(|n| n == req.length);
    if ok {
        req.body = Some(body);
    }
    ok
}

fn handle<S: Read>(st: &State, req: &mut Request, r: &mut BufReader<S>) -> Answer {
    let none: Who = (None, None, None);
    if req.path != "/mcp" {
        return refused(404, "Not found: MCP is at /mcp.", vec![], none);
    }
    // A browser page from another site (or one that rebinds a name to this address) sends an
    // Origin; only the allowed ones may call, and they get CORS headers.
    let mut cors = Vec::new();
    if let Some(origin) = req.headers.get("origin") {
        if !st.config.origins.iter().any(|o| o == origin) {
            return refused(403, "This origin may not call niisa.", vec![], (None, None, Some(format!("origin {origin}"))));
        }
        cors = vec![("Access-Control-Allow-Origin".into(), origin.clone()), ("Vary".into(), "Origin".into()),
                    ("Access-Control-Expose-Headers".into(), "Mcp-Session-Id".into())];
        if req.method == "OPTIONS" {
            cors.push(("Access-Control-Allow-Methods".into(), "POST, DELETE".into()));
            cors.push(("Access-Control-Allow-Headers".into(), "Authorization, Content-Type, Mcp-Session-Id, Mcp-Protocol-Version".into()));
            return (204, Vec::new(), cors, none);
        }
    }
    if req.method != "POST" && req.method != "DELETE" {
        let mut h = cors;
        h.push(("Allow".into(), "POST, DELETE".into()));
        return refused(405, "niisa answers POST (and DELETE to end a session); it sends nothing unasked.", h, none);
    }
    // The token, on every request.
    let bearer = req.headers.get("authorization").and_then(|a| {
        let (scheme, rest) = a.split_once(' ')?;
        scheme.eq_ignore_ascii_case("bearer").then(|| rest.trim().to_string())
    });
    let Some(secret) = bearer.filter(|s| !s.is_empty()) else {
        return refused(401, "Unauthorized.", [cors, vec![("WWW-Authenticate".into(), "Bearer realm=\"niisa\"".into())]].concat(),
                       (None, None, Some("no bearer token".into())));
    };
    let (token, principal) = match crate::access::check_bearer(&secret) {
        Ok(t) => t,
        Err(why) => {
            return refused(401, "Unauthorized.", [cors, vec![("WWW-Authenticate".into(), "Bearer realm=\"niisa\", error=\"invalid_token\"".into())]].concat(),
                           (None, None, Some(why)));
        }
    };
    let who = |why: Option<String>| (Some(principal.clone()), Some(token.clone()), why);
    if !allowed(st, &token) {
        return refused(429, "Too many requests for this token; slow down.", [cors, vec![("Retry-After".into(), "1".into())]].concat(),
                       who(Some("rate".into())));
    }
    let session_id = req.headers.get("mcp-session-id").cloned();
    if req.method == "DELETE" {
        let Some(id) = session_id else { return refused(400, "DELETE needs the Mcp-Session-Id header.", cors, who(None)) };
        let mut all = st.sessions.lock().unwrap_or_else(|p| p.into_inner());
        return match all.get(&id) {
            Some(s) if s.token == token => {
                let s = all.remove(&id).expect("there");
                crate::sessions::close(s.sid);
                (200, Vec::new(), cors, who(None))
            }
            _ => refused(404, "There is no such session.", cors, who(None)),
        };
    }
    if !req.headers.get("content-type").is_some_and(|c| c.to_ascii_lowercase().starts_with("application/json")) {
        return refused(415, "Send JSON (Content-Type: application/json).", cors, who(None));
    }
    if !read_body(r, req) {
        return refused(400, "The body is shorter than its Content-Length.", cors, who(None));
    }
    let raw = req.body.as_deref().unwrap_or_default();
    let message: Value = match serde_json::from_slice(raw) {
        Ok(m) => m,
        Err(e) => {
            let body = json!({"jsonrpc": "2.0", "id": null, "error": {"code": -32700, "message": format!("Parse error: {e}")}});
            return (400, body.to_string().into_bytes(), cors, who(None));
        }
    };
    if !message.is_object() {
        let body = json!({"jsonrpc": "2.0", "id": null, "error": {"code": -32600, "message": "Send one JSON-RPC message per request."}});
        return (400, body.to_string().into_bytes(), cors, who(None));
    }
    let mut headers = cors;
    let sid = if message["method"] == "initialize" {
        let mut all = st.sessions.lock().unwrap_or_else(|p| p.into_inner());
        if all.len() >= MAX_SESSIONS {
            let idle: Vec<String> = all.iter().filter(|(_, s)| s.last.elapsed() > IDLE).map(|(k, _)| k.clone()).collect();
            for k in idle {
                if let Some(s) = all.remove(&k) {
                    crate::sessions::close(s.sid);
                }
            }
        }
        if all.len() >= MAX_SESSIONS {
            return refused(503, "Too many sessions; end some (DELETE /mcp) or try later.", headers, who(None));
        }
        let Ok(id) = crate::access::random_hex(16) else {
            return refused(503, "No random bytes for a session id.", headers, who(None));
        };
        let sid = crate::sessions::open_with_token("http", principal.clone(), token.clone());
        all.insert(id.clone(), HttpSession { sid, token: token.clone(), last: Instant::now() });
        headers.push(("Mcp-Session-Id".into(), id));
        sid
    } else {
        let Some(id) = session_id else {
            return refused(400, "Send the Mcp-Session-Id header that initialize's answer gave.", headers, who(None));
        };
        let mut all = st.sessions.lock().unwrap_or_else(|p| p.into_inner());
        match all.get_mut(&id) {
            Some(s) if s.token == token && s.last.elapsed() <= IDLE => {
                s.last = Instant::now();
                s.sid
            }
            _ => return refused(404, "There is no such session: initialize again.", headers, who(None)),
        }
    };
    let (reply, answer) = mpsc::sync_channel::<Option<String>>(1);
    let line = String::from_utf8_lossy(raw).into_owned();
    if st.calls.send(crate::socket::Job { line, sid, reply }).is_err() {
        return refused(503, "The server is stopping.", headers, who(None));
    }
    match answer.recv() {
        Ok(Some(text)) => (200, text.into_bytes(), headers, who(None)),
        Ok(None) => (202, Vec::new(), headers, who(None)), // a notification
        Err(_) => refused(500, "The call failed inside niisa; the model is opened again from disk.", headers, who(None)),
    }
}

/// The token's request budget: `rate` a minute, refilled continuously.
fn allowed(st: &State, token: &str) -> bool {
    let rate = st.config.rate.max(1) as f64;
    let mut all = st.buckets.lock().unwrap_or_else(|p| p.into_inner());
    let now = Instant::now();
    let (left, at) = all.entry(token.to_string()).or_insert((rate, now));
    *left = (*left + at.elapsed().as_secs_f64() * rate / 60.0).min(rate);
    *at = now;
    if *left >= 1.0 {
        *left -= 1.0;
        true
    } else {
        false
    }
}

fn respond<W: Write>(w: &mut W, status: u16, body: &[u8], extra: &[(String, String)], keep: bool) -> bool {
    let reason = match status {
        200 => "OK",
        202 => "Accepted",
        204 => "No Content",
        400 => "Bad Request",
        401 => "Unauthorized",
        403 => "Forbidden",
        404 => "Not Found",
        405 => "Method Not Allowed",
        408 => "Request Timeout",
        411 => "Length Required",
        413 => "Payload Too Large",
        415 => "Unsupported Media Type",
        429 => "Too Many Requests",
        431 => "Request Header Fields Too Large",
        503 => "Service Unavailable",
        _ => "Internal Server Error",
    };
    let mut head = format!("HTTP/1.1 {status} {reason}\r\nContent-Length: {}\r\nCache-Control: no-store\r\nX-Content-Type-Options: nosniff\r\n", body.len());
    if !body.is_empty() {
        head.push_str("Content-Type: application/json\r\n");
    }
    for (k, v) in extra {
        head.push_str(&format!("{k}: {v}\r\n"));
    }
    head.push_str(if keep { "Connection: keep-alive\r\n\r\n" } else { "Connection: close\r\n\r\n" });
    w.write_all(head.as_bytes()).and_then(|_| w.write_all(body)).and_then(|_| w.flush()).is_ok()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_address_or_a_port() {
        assert_eq!(parse_addr("8770").unwrap().to_string(), "127.0.0.1:8770");
        assert_eq!(parse_addr("0.0.0.0:443").unwrap().to_string(), "0.0.0.0:443");
        assert!(parse_addr("localhost").is_err());
    }
}
