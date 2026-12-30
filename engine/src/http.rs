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
    /// The REST API's session per token id (it keeps no session of its own: each request names
    /// its tool; sandboxes opened through it are the token's session's).
    rest: Mutex<HashMap<String, u64>>,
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
        rest: Mutex::new(HashMap::new()),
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
    /// What follows '?' in the target (the table's parameters), or empty.
    query: String,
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
    let query = target.split_once('?').map_or(String::new(), |(_, q)| q.to_string());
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
    Ok(Some(Request { method, path, query, headers, length, body: None, keep_alive }))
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
    // REST (docs/rest-api.md): POST /v1/tools/{tool}, GET /v1/openapi.json.
    let rest = req.path.starts_with("/v1/");
    if req.path != "/mcp" && !rest {
        return refused(404, "Not found: MCP is at /mcp, the REST API at /v1/tools/{tool} (described at /v1/openapi.json).", vec![], none);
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
            cors.push(("Access-Control-Allow-Methods".into(), if rest { "GET, POST" } else { "POST, DELETE" }.into()));
            cors.push(("Access-Control-Allow-Headers".into(), "Authorization, Content-Type, Mcp-Session-Id, Mcp-Protocol-Version".into()));
            return (204, Vec::new(), cors, none);
        }
    }
    if rest {
        let bare = req.path.split('?').next().unwrap_or("");
        let allow = if bare == "/v1/openapi.json" || table_route(bare).is_some() { "GET" } else { "POST" };
        if req.method != allow {
            let mut h = cors;
            h.push(("Allow".into(), allow.into()));
            return refused(405, &format!("{} answers {allow}.", req.path), h, none);
        }
    } else if req.method != "POST" && req.method != "DELETE" {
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
    if rest {
        return rest_call(st, req, r, cors, &principal, &token);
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

/// One MCP message through the call pool, for the token's REST session; its answer.
fn run(st: &State, principal: &str, token: &str, message: Value) -> Result<Value, &'static str> {
    let sid = *st.rest.lock().unwrap_or_else(|p| p.into_inner()).entry(token.to_string())
        .or_insert_with(|| crate::sessions::open_with_token("rest", principal.to_string(), token.to_string()));
    let (reply, answer) = mpsc::sync_channel::<Option<String>>(1);
    st.calls.send(crate::socket::Job { line: message.to_string(), sid, reply }).map_err(|_| "The server is stopping.")?;
    match answer.recv() {
        Ok(Some(text)) => serde_json::from_str(&text).map_err(|_| "The answer was not JSON."),
        _ => Err("The call failed inside niisa; the model is opened again from disk."),
    }
}

/// A niisa error's HTTP status: the caller's rights 403, a model not ready 503, the server's own
/// trouble 500, anything else the request's (400).
fn status_of(kind: &str) -> u16 {
    match kind {
        "AccessDenied" | "TokenInvalid" => 403,
        "ModelOpening" | "ModelUnavailable" => 503,
        "Internal" | "InternalError" | "IOError" | "NotSaved" | "DiskFull" => 500,
        _ => 400,
    }
}

/// The REST API: each tool at POST /v1/tools/{tool}, its arguments the JSON body and its answer
/// the tool's own; GET /v1/openapi.json, the tools this token may call, from the same list
/// tools/list gives, so it never drifts from them.
fn rest_call<S: Read>(st: &State, req: &mut Request, r: &mut BufReader<S>, cors: Vec<(String, String)>, principal: &str, token: &str) -> Answer {
    let who = || (Some(principal.to_string()), Some(token.to_string()), None);
    if let Some((model, cube)) = table_route(req.path.split('?').next().unwrap_or("")) {
        return rest_table(st, req, cors, principal, token, &model, &cube);
    }
    if req.path == "/v1/openapi.json" {
        return match run(st, principal, token, json!({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})) {
            Ok(m) => (200, openapi(&m["result"]["tools"]).to_string().into_bytes(), cors, who()),
            Err(e) => refused(503, e, cors, who()),
        };
    }
    let Some(tool) = req.path.strip_prefix("/v1/tools/").map(|t| t.split('?').next().unwrap_or(t).to_string()).filter(|t| !t.is_empty() && !t.contains('/')) else {
        return refused(404, "Not found: tools are at /v1/tools/{tool}.", cors, who());
    };
    if req.length > 0 && !req.headers.get("content-type").is_some_and(|c| c.to_ascii_lowercase().starts_with("application/json")) {
        return refused(415, "Send JSON (Content-Type: application/json).", cors, who());
    }
    if !read_body(r, req) {
        return refused(400, "The body is shorter than its Content-Length.", cors, who());
    }
    let raw = req.body.as_deref().unwrap_or_default();
    let args: Value = if raw.iter().all(u8::is_ascii_whitespace) {
        json!({})
    } else {
        match serde_json::from_slice(raw) {
            Ok(v @ Value::Object(_)) => v,
            Ok(_) => return refused(400, "Send the tool's arguments as one JSON object.", cors, who()),
            Err(e) => return refused(400, &format!("The body is not JSON: {e}."), cors, who()),
        }
    };
    let message = json!({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}});
    let answer = match run(st, principal, token, message) {
        Ok(m) => m,
        Err(e) => return refused(500, e, cors, who()),
    };
    if let Some(e) = answer.get("error") {
        // a JSON-RPC error: no such tool, or arguments the call could not take
        let status = if e["message"].as_str().is_some_and(|m| m.contains("nknown tool") || m.contains("not found")) { 404 } else { 400 };
        return (status, json!({"error": "RequestError", "problem": e["message"]}).to_string().into_bytes(), cors, who());
    }
    let text = answer["result"]["content"][0]["text"].as_str().unwrap_or("null");
    let body: Value = serde_json::from_str(text).unwrap_or_else(|_| json!({"text": text}));
    let status = if answer["result"]["isError"] == true || body.get("error").is_some() {
        status_of(body["error"].as_str().unwrap_or(""))
    } else {
        200
    };
    (status, body.to_string().into_bytes(), cors, who())
}

/// `/v1/models/{model}/cubes/{cube}/table`: the model and cube, percent-decoded.
fn table_route(path: &str) -> Option<(String, String)> {
    let rest = path.strip_prefix("/v1/models/")?;
    let parts: Vec<&str> = rest.split('/').collect();
    match parts.as_slice() {
        [m, "cubes", c, "table"] if !m.is_empty() && !c.is_empty() => Some((decode(m, false)?, decode(c, false)?)),
        _ => None,
    }
}

/// Percent-decoding of a path segment or query value ('+' is a space in a query).
fn decode(s: &str, plus: bool) -> Option<String> {
    let b = s.as_bytes();
    let mut out = Vec::with_capacity(b.len());
    let mut i = 0;
    while i < b.len() {
        match b[i] {
            b'%' => {
                let h = std::str::from_utf8(b.get(i + 1..i + 3)?).ok()?;
                out.push(u8::from_str_radix(h, 16).ok()?);
                i += 3;
            }
            b'+' if plus => {
                out.push(b' ');
                i += 1;
            }
            c => {
                out.push(c);
                i += 1;
            }
        }
    }
    String::from_utf8(out).ok()
}

/// The query string's pairs, decoded, in order.
fn query(q: &str) -> Vec<(String, String)> {
    q.split('&').filter(|p| !p.is_empty()).filter_map(|p| {
        let (k, v) = p.split_once('=').unwrap_or((p, ""));
        Some((decode(k, true)?, decode(v, true)?))
    }).collect()
}

fn csv_field(v: &str) -> String {
    if v.contains([',', '"', '\n', '\r']) || v.starts_with(' ') || v.ends_with(' ') {
        format!("\"{}\"", v.replace('"', "\"\""))
    } else {
        v.to_string()
    }
}

/// A report tool's flat table (the user, Dec 29): read_slice over the query's rows, columns and
/// filter, under the token's rights, one record per cell (shape=long, the default) or per row
/// (shape=wide), as JSON or CSV (format=csv), a page of rows at a time (offset; next names the
/// next page).
fn rest_table(st: &State, req: &Request, cors: Vec<(String, String)>, principal: &str, token: &str, model: &str, cube: &str) -> Answer {
    let who = || (Some(principal.to_string()), Some(token.to_string()), None);
    let q = query(&req.query);
    let get = |k: &str| q.iter().find(|(n, _)| n == k).map(|(_, v)| v.clone());
    let truthy = |k: &str| get(k).is_some_and(|v| matches!(v.to_ascii_lowercase().as_str(), "true" | "1" | "yes"));
    let known = ["rows", "rows.parent", "rows.leaves", "rows.subset", "columns", "columns.parent", "columns.leaves", "columns.subset",
                 "sandbox", "offset", "limit", "include_empty", "formatted", "locale", "format", "shape"];
    if let Some((k, _)) = q.iter().find(|(k, _)| !known.contains(&k.as_str()) && !k.starts_with("filter.")) {
        return refused(400, &format!("Unknown query parameter '{k}': the table takes rows, columns, filter.<dimension>, sandbox, offset, limit, include_empty, formatted, locale, format (json or csv) and shape (long or wide)."), cors, who());
    }
    let Some(rows_dim) = get("rows").filter(|r| !r.is_empty()) else {
        return refused(400, "Name the dimension on rows: ?rows=<dimension> (and optionally columns=<dimension>, filter.<dimension>=<element>).", cors, who());
    };
    let format = get("format").unwrap_or_else(|| "json".into());
    let shape = get("shape").unwrap_or_else(|| "long".into());
    if format != "json" && format != "csv" {
        return refused(400, "format is json or csv.", cors, who());
    }
    if shape != "long" && shape != "wide" {
        return refused(400, "shape is long (one record per cell) or wide (one record per row).", cors, who());
    }
    let axis = |dim: &str, prefix: &str| {
        let mut a = json!({"dimension": dim});
        if let Some(p) = get(&format!("{prefix}.parent")) { a["parent"] = json!(p); }
        if let Some(s) = get(&format!("{prefix}.subset")) { a["subset"] = json!(s); }
        if truthy(&format!("{prefix}.leaves")) { a["leaves"] = json!(true); }
        a
    };
    let mut args = json!({"model": model, "cube": cube, "rows": axis(&rows_dim, "rows"), "limit": crate::api::MAX_ROWS});
    if let Some(c) = get("columns").filter(|c| !c.is_empty()) {
        args["columns"] = axis(&c, "columns");
    }
    let filter: serde_json::Map<String, Value> = q.iter().filter_map(|(k, v)| k.strip_prefix("filter.").map(|d| (d.to_string(), json!(v)))).collect();
    if !filter.is_empty() {
        args["filter"] = Value::Object(filter);
    }
    for k in ["sandbox", "locale"] {
        if let Some(v) = get(k) { args[k] = json!(v); }
    }
    for k in ["offset", "limit"] {
        if let Some(v) = get(k) {
            match v.parse::<i64>() {
                Ok(n) => args[k] = json!(n),
                Err(_) => return refused(400, &format!("{k} is a whole number, not '{v}'."), cors, who()),
            }
        }
    }
    if truthy("include_empty") { args["include_empty"] = json!(true); }
    if truthy("formatted") { args["formatted"] = json!(true); }
    let message = json!({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "read_slice", "arguments": args}});
    let answer = match run(st, principal, token, message) {
        Ok(m) => m,
        Err(e) => return refused(500, e, cors, who()),
    };
    if let Some(e) = answer.get("error") {
        return (400, json!({"error": "RequestError", "problem": e["message"]}).to_string().into_bytes(), cors, who());
    }
    let text = answer["result"]["content"][0]["text"].as_str().unwrap_or("null");
    let s: Value = serde_json::from_str(text).unwrap_or(Value::Null);
    if answer["result"]["isError"] == true || s.get("error").is_some() {
        return (status_of(s["error"].as_str().unwrap_or("")), s.to_string().into_bytes(), cors, who());
    }
    // the slice as flat records
    let fixed = s["fixed"].as_object().cloned().unwrap_or_default();
    let rdim = s["rows_dimension"].as_str().unwrap_or(&rows_dim).to_string();
    let cdim = s["columns_dimension"].as_str().map(String::from);
    let cols: Vec<String> = s["columns"].as_array().map(|a| a.iter().filter_map(|c| c.as_str().map(String::from)).collect()).unwrap_or_default();
    let include_empty = truthy("include_empty");
    let mut header: Vec<String> = fixed.keys().cloned().collect();
    header.push(rdim.clone());
    let mut hidden = 0usize;
    let mut records: Vec<serde_json::Map<String, Value>> = Vec::new();
    let cell = |v: &Value| -> Option<Value> { if v.get("access").is_some() { None } else { Some(v.clone()) } };
    for row in s["rows"].as_array().into_iter().flatten() {
        let mut base = fixed.clone();
        base.insert(rdim.clone(), row["row"].clone());
        let values: Vec<Value> = match row.get("values") {
            Some(Value::Array(v)) => v.clone(),
            _ => vec![row.get("value").cloned().unwrap_or(Value::Null)],
        };
        let texts: Vec<Value> = match (row.get("texts"), row.get("text")) {
            (Some(Value::Array(t)), _) => t.clone(),
            (_, Some(t)) => vec![t.clone()],
            _ => Vec::new(),
        };
        if shape == "wide" {
            let mut rec = base;
            for (i, v) in values.iter().enumerate() {
                let name = cdim.as_ref().map_or("value".to_string(), |_| cols.get(i).cloned().unwrap_or_default());
                match cell(v) {
                    Some(v) => { rec.insert(name, v); }
                    None => { hidden += 1; rec.insert(name, Value::Null); }
                }
            }
            records.push(rec);
        } else {
            for (i, v) in values.iter().enumerate() {
                let Some(v) = cell(v) else { hidden += 1; continue };
                if v.is_null() && !include_empty {
                    continue;
                }
                let mut rec = base.clone();
                if let Some(d) = &cdim {
                    rec.insert(d.clone(), json!(cols.get(i).cloned().unwrap_or_default()));
                }
                rec.insert("value".into(), v);
                if let Some(t) = texts.get(i) {
                    rec.insert("text".into(), t.clone());
                }
                records.push(rec);
            }
        }
    }
    if shape == "wide" {
        match &cdim {
            Some(_) => header.extend(cols.iter().cloned()),
            None => header.push("value".into()),
        }
    } else {
        if let Some(d) = &cdim {
            header.push(d.clone());
        }
        header.push("value".into());
        if truthy("formatted") {
            header.push("text".into());
        }
    }
    let next = s["next_offset"].as_u64().map(|n| {
        let kept: Vec<String> = req.query.split('&').filter(|p| !p.is_empty() && !p.starts_with("offset=")).map(String::from).collect();
        format!("{}?{}{}offset={n}", req.path, kept.join("&"), if kept.is_empty() { "" } else { "&" })
    });
    let mut notes: Vec<Value> = Vec::new();
    if hidden > 0 {
        notes.push(json!(format!("{hidden} cells you may not read are left out.")));
    }
    for k in ["truncated", "notes"] {
        match &s[k] {
            Value::String(t) => notes.push(json!(t)),
            Value::Array(a) => notes.extend(a.iter().cloned()),
            _ => {}
        }
    }
    let total = s["total_rows"].as_u64().unwrap_or_else(|| s["rows"].as_array().map_or(0, |a| a.len() as u64));
    if format == "csv" {
        let mut out = header.iter().map(|h| csv_field(h)).collect::<Vec<_>>().join(",");
        out.push_str("\r\n");
        for r in &records {
            let line: Vec<String> = header.iter().map(|h| match r.get(h) {
                None | Some(Value::Null) => String::new(),
                Some(Value::String(t)) => csv_field(t),
                Some(v) => csv_field(&v.to_string()),
            }).collect();
            out.push_str(&line.join(","));
            out.push_str("\r\n");
        }
        let mut h = cors;
        h.push(("Content-Type".into(), "text/csv; charset=utf-8".into()));
        h.push(("X-Total-Rows".into(), total.to_string()));
        if let Some(n) = &next {
            h.push(("Link".into(), format!("<{n}>; rel=\"next\"")));
        }
        return (200, out.into_bytes(), h, who());
    }
    let body = json!({"context": s["context"], "columns": header, "data": records, "total_rows": total, "next": next, "notes": notes});
    (200, body.to_string().into_bytes(), cors, who())
}

/// OpenAPI 3.1 for the REST API, from the tools as tools/list gives them.
fn openapi(tools: &Value) -> Value {
    let mut paths = serde_json::Map::new();
    for t in tools.as_array().into_iter().flatten() {
        let name = t["name"].as_str().unwrap_or_default();
        let desc = t["description"].as_str().unwrap_or_default();
        let summary: String = desc.split(". ").next().unwrap_or(desc).chars().take(120).collect();
        let schema = t.get("inputSchema").cloned().unwrap_or_else(|| json!({"type": "object"}));
        paths.insert(format!("/v1/tools/{name}"), json!({"post": {
            "operationId": name, "summary": summary, "description": desc,
            "requestBody": {"required": false, "content": {"application/json": {"schema": schema}}},
            "responses": {
                "200": {"description": "The tool's answer, as the MCP tool gives it.", "content": {"application/json": {"schema": {"type": "object"}}}},
                "400": {"$ref": "#/components/responses/Error"}, "401": {"description": "No valid bearer token."},
                "403": {"$ref": "#/components/responses/Error"}, "404": {"$ref": "#/components/responses/Error"},
                "429": {"description": "Too many requests for this token; Retry-After says when."},
                "500": {"$ref": "#/components/responses/Error"}, "503": {"$ref": "#/components/responses/Error"}}}}));
    }
    let q = |name: &str, desc: &str, schema: Value| json!({"name": name, "in": "query", "required": false, "description": desc, "schema": schema});
    let text = json!({"type": "string"});
    paths.insert("/v1/models/{model}/cubes/{cube}/table".into(), json!({"get": {
        "operationId": "table", "summary": "A cube's cells as a flat table, for report tools",
        "description": "read_slice from query parameters, under the token's rights: one record per cell (shape=long) or per row (shape=wide), as JSON or CSV (format=csv), a page of rows at a time (next, or the Link header for CSV). Cells the token may not read are left out.",
        "parameters": [
            {"name": "model", "in": "path", "required": true, "schema": text}, {"name": "cube", "in": "path", "required": true, "schema": text},
            {"name": "rows", "in": "query", "required": true, "description": "The dimension on rows.", "schema": text},
            q("rows.parent", "Only the elements under this one.", text.clone()), q("rows.leaves", "Every leaf under rows.parent.", json!({"type": "boolean"})),
            q("rows.subset", "A saved subset of the rows dimension.", text.clone()), q("columns", "The dimension on columns (up to 20).", text.clone()),
            q("columns.parent", "", text.clone()), q("columns.leaves", "", json!({"type": "boolean"})), q("columns.subset", "", text.clone()),
            {"name": "filter", "in": "query", "required": false, "style": "deepObject", "explode": true,
             "description": "filter.<dimension>=<element> for each other dimension (its top element when left out).", "schema": {"type": "object", "additionalProperties": text}},
            q("sandbox", "Read through an open sandbox.", text.clone()), q("offset", "Rows to skip: the next page.", json!({"type": "integer"})),
            q("limit", "Rows a page, up to 200.", json!({"type": "integer"})), q("include_empty", "Keep empty cells and rows.", json!({"type": "boolean"})),
            q("formatted", "Add each value's display text.", json!({"type": "boolean"})), q("locale", "The display text's locale.", text.clone()),
            q("format", "json (default) or csv.", json!({"enum": ["json", "csv"]})), q("shape", "long (default): a record per cell; wide: per row.", json!({"enum": ["long", "wide"]}))],
        "responses": {
            "200": {"description": "columns, data (records), total_rows, next, notes; or CSV with X-Total-Rows and Link.",
                    "content": {"application/json": {"schema": {"type": "object"}}, "text/csv": {"schema": {"type": "string"}}}},
            "400": {"$ref": "#/components/responses/Error"}, "401": {"description": "No valid bearer token."},
            "403": {"$ref": "#/components/responses/Error"}, "429": {"description": "Too many requests for this token."},
            "500": {"$ref": "#/components/responses/Error"}, "503": {"$ref": "#/components/responses/Error"}}}}));
    json!({
        "openapi": "3.1.0",
        "info": {"title": "niisa", "version": env!("CARGO_PKG_VERSION"),
                 "description": "Each niisa MCP tool as POST /v1/tools/{tool}: the tool's arguments as the JSON body, its answer as the body back. Errors carry error, problem, valid_options and suggestion, as the tools give them. Every request needs Authorization: Bearer <token> (niisa token create)."},
        "servers": [{"url": "/"}],
        "security": [{"bearer": []}],
        "components": {
            "securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}},
            "schemas": {"Error": {"type": "object", "properties": {"error": {"type": "string"}, "problem": {"type": "string"},
                        "valid_options": {"type": "array", "items": {"type": "string"}}, "suggestion": {"type": "string"}}, "required": ["error"]}},
            "responses": {"Error": {"description": "niisa refused the call; nothing changed.", "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}}}},
        "paths": paths})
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
    if !body.is_empty() && !extra.iter().any(|(k, _)| k.eq_ignore_ascii_case("content-type")) {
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
