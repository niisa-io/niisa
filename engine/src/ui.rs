// SPDX-License-Identifier: AGPL-3.0-only
//! Niisa Explorer (stage plan 4c, first slice): a browser view for people, read-only.
//!
//! `niisa ui DIR [--models] [--port N]`, or `--ui N` on `niisa serve`, answers on
//! 127.0.0.1:N: `GET /` is one page built into the binary (ui.html), and `POST /call` runs one
//! read-only tool through the same code agents use (the hub), so the page shows exactly what an
//! agent sees. A token printed at start (in the URL) guards every call until milestone 10 brings
//! logins; the server never listens beyond this machine.

use crate::hub::Hub;
use crate::log;
use serde_json::{json, Value};
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::sync::Arc;

const PAGE: &str = include_str!("ui.html");
const SCRIPT: &str = include_str!("ui.js");
const STYLE: &str = include_str!("ui.css");

/// What the Explorer knows of this server beyond its models (explorer-design.md).
pub struct UiConfig {
    /// The server's display name (`--name`), shown in the Explorer's server list.
    pub name: String,
    /// Origins (scheme://host:port) of Explorers on other servers allowed to call this one.
    pub origins: Vec<String>,
    pub started: std::time::Instant,
}
/// The tools the page may call: reads only. Writes come later, in a sandbox, on request.
pub const READ_TOOLS: [&str; 8] = ["describe_model", "search_elements", "read_slice", "read_cells", "explain_cell", "drill_through", "server_log", "check_rights"];
const MAX_BODY: usize = 64 << 20; // an imported CSV file travels in the body

/// A token for this run: 128 bits from the system's random source.
pub fn new_token() -> String {
    let mut bytes = [0u8; 16];
    if let Ok(mut f) = std::fs::File::open("/dev/urandom") {
        let _ = f.read_exact(&mut bytes);
    }
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

fn respond(out: &mut TcpStream, status: &str, kind: &str, body: &[u8]) {
    respond_with(out, status, kind, body, "");
}

fn respond_with(out: &mut TcpStream, status: &str, kind: &str, body: &[u8], extra: &str) {
    let head = format!(
        "HTTP/1.1 {status}\r\nContent-Type: {kind}\r\nContent-Length: {}\r\nCache-Control: no-store\r\nX-Content-Type-Options: nosniff\r\n{extra}Connection: close\r\n\r\n",
        body.len()
    );
    let _ = out.write_all(head.as_bytes()).and_then(|_| out.write_all(body)).and_then(|_| out.flush());
}

/// One call from the page: {"tool", "arguments"} in, the tool's answer (as an agent gets it) out.
fn call(hub: &Arc<parking_lot::RwLock<Hub>>, config: &UiConfig, body: &[u8]) -> Value {
    let Ok(req) = serde_json::from_slice::<Value>(body) else {
        return json!({"error": "The request is not JSON."});
    };
    let tool = req["tool"].as_str().unwrap_or("");
    // The Engine view: never takes the hub's lock, so it answers while a call runs.
    if tool == "engine_info" {
        crate::sessions::start_sampler();
        let mut v = crate::sessions::engine();
        v["instance"] = json!(instance());
        v["uptime_seconds"] = json!(config.started.elapsed().as_secs());
        return json!({"ok": true, "result": v});
    }
    // A model still opening is worth a moment; the server page itself shows what is opening.
    if !matches!(tool, "access_info" | "access_on" | "restart" | "open_model") {
        crate::opening::wait(hub, tool, req["arguments"]["model"].as_str(), std::time::Duration::from_secs(1));
    }
    if tool == "server_info" {
        let hub = crate::sessions::hold_read(hub, None, tool, req["arguments"]["model"].as_str());
        let models = hub.listings();
        let open: u64 = models.iter().map(|m| m["open_sandboxes"].as_u64().unwrap_or(0)).sum();
        crate::sessions::start_sampler();
        return json!({"name": config.name, "engine": crate::about::version_line(), "license": crate::about::LICENSE, "source": crate::about::source_url(), "instance": instance(),
                      "uptime_seconds": config.started.elapsed().as_secs(), "memory_mb": crate::memory::mb(crate::memory::footprint_bytes()),
                      "open_sandboxes": open, "models": models, "details": hub.details(),
                      "safe": hub.safe(), "unavailable": hub.unavailable_list(), "trash": if hub.has_trash() { json!(hub.trash_names().len()) } else { Value::Null },
                      "sessions": crate::sessions::list(&hub.open_pairs()), "series": crate::sessions::series()});
    }
    if tool == "rights_grid" {
        let hub = crate::sessions::hold_read(hub, None, tool, req["arguments"]["model"].as_str());
        return match hub.rights_grid(&req["arguments"]) {
            Ok(v) => json!({"ok": true, "result": v}),
            Err(e) => json!({"ok": false, "result": e}),
        };
    }
    if tool == "dimension_children" {
        let a = &req["arguments"];
        let hub = crate::sessions::hold_read(hub, None, tool, req["arguments"]["model"].as_str());
        let offset = a["offset"].as_u64().unwrap_or(0) as usize;
        let limit = a["limit"].as_u64().unwrap_or(100).clamp(1, 500) as usize;
        let names = a["elements"].as_array().map(|v| v.as_slice());
        return match hub.children(a.get("model"), a["dimension"].as_str().unwrap_or(""), a["parent"].as_str(), names, offset, limit) {
            Ok(v) => json!({"ok": true, "result": v}),
            Err(e) => json!({"ok": false, "result": e}),
        };
    }
    if tool == "filter_elements" {
        let a = &req["arguments"];
        let hub = crate::sessions::hold_read(hub, None, tool, a["model"].as_str());
        let offset = a["offset"].as_u64().unwrap_or(0) as usize;
        let limit = a["limit"].as_u64().unwrap_or(100).clamp(1, 500) as usize;
        return match hub.filter_elements(a.get("model"), a["dimension"].as_str().unwrap_or(""), a, offset, limit) {
            Ok(v) => json!({"ok": true, "result": v}),
            Err(e) => json!({"ok": false, "result": e}),
        };
    }
    if tool == "subset_elements" {
        let a = &req["arguments"];
        let hub = crate::sessions::hold_read(hub, None, tool, a["model"].as_str());
        let offset = a["offset"].as_u64().unwrap_or(0) as usize;
        let limit = a["limit"].as_u64().unwrap_or(100).clamp(1, 500) as usize;
        return match hub.subset_elements(a.get("model"), a["dimension"].as_str().unwrap_or(""), a["subset"].as_str().unwrap_or(""), offset, limit) {
            Ok(v) => json!({"ok": true, "result": v}),
            Err(e) => json!({"ok": false, "result": e}),
        };
    }
    if tool == "column_values" {
        let a = &req["arguments"];
        let hub = crate::sessions::hold_read(hub, None, tool, a["model"].as_str());
        let limit = a["limit"].as_u64().unwrap_or(1000).clamp(1, 5000) as usize;
        return match hub.column_values(a.get("model"), a["dimension"].as_str().unwrap_or(""), a["column"].as_str().unwrap_or(""), a, a["search"].as_str().unwrap_or(""), limit) {
            Ok(v) => json!({"ok": true, "result": v}),
            Err(e) => json!({"ok": false, "result": e}),
        };
    }
    if tool == "read_grid" {
        let a = &req["arguments"];
        let cells = a["cells"].as_array().cloned().unwrap_or_default();
        if cells.is_empty() || cells.len() > 500 {
            return json!({"ok": false, "result": {"problem": format!("read_grid takes 1 to 500 cells, not {}.", cells.len())}});
        }
        // Display formats (step 3): with a locale, each value's display text too.
        let locale = match a.get("locale").filter(|l| !l.is_null()) {
            None => None,
            Some(l) => match l.as_str().and_then(crate::locale::known_or_none) {
                Some(crate::locale::NONE) => None, // values exactly as stored
                Some(k) => Some(k),
                None => return json!({"ok": false, "result": {"problem": format!("{l} is not a locale niisa shows."), "valid_options": crate::formats::locale_names()}}),
            },
        };
        let hub = crate::sessions::hold_read(hub, None, tool, req["arguments"]["model"].as_str());
        return match hub.read_grid(a.get("model"), a["cube"].as_str().unwrap_or(""), &cells, locale) {
            Ok(v) => json!({"ok": true, "result": v}),
            Err(e) => json!({"ok": false, "result": e}),
        };
    }
    if tool == "link_map" {
        let a = &req["arguments"];
        let hub = crate::sessions::hold_read(hub, None, tool, req["arguments"]["model"].as_str());
        let limit = a["limit"].as_u64().unwrap_or(100).clamp(1, 500) as usize;
        let offset = a["offset"].as_u64().unwrap_or(0) as usize;
        return match hub.link_map(a.get("model"), a["link"].as_str().unwrap_or(""), offset, limit) {
            Ok(v) => json!({"ok": true, "result": v}),
            Err(e) => json!({"ok": false, "result": e}),
        };
    }
    if tool == "dimension_info" {
        let a = &req["arguments"];
        let hub = crate::sessions::hold_read(hub, None, tool, req["arguments"]["model"].as_str());
        return match hub.dimension_info(a.get("model"), a["dimension"].as_str().unwrap_or("")) {
            Ok(v) => json!({"ok": true, "result": v}),
            Err(e) => json!({"ok": false, "result": e}),
        };
    }
    if tool == "activity" || tool == "activity_cells" {
        let a = &req["arguments"];
        let hub = crate::sessions::hold_read(hub, None, tool, a["model"].as_str());
        return match hub.activity(a, tool == "activity_cells") {
            Ok(v) => json!({"ok": true, "result": v}),
            Err(e) => json!({"ok": false, "result": e}),
        };
    }
    if tool == "memory_info" {
        let a = &req["arguments"];
        let hub = crate::sessions::hold_read(hub, None, tool, a["model"].as_str());
        return match hub.memory(a.get("model")) {
            Ok(v) => json!({"ok": true, "result": v}),
            Err(e) => json!({"ok": false, "result": e}),
        };
    }
    if tool == "cube_info" {
        let a = &req["arguments"];
        let hub = crate::sessions::hold_read(hub, None, tool, req["arguments"]["model"].as_str());
        return match hub.cube_cells(a.get("model"), a["cube"].as_str().unwrap_or("")) {
            Ok(v) => json!({"ok": true, "result": v}),
            Err(e) => json!({"ok": false, "result": e}),
        };
    }
    // server actions (Explorer step 5): reload from disk, export, import through load_data
    if tool == "reload_models" {
        let mut hub = crate::sessions::hold(hub, None, tool, req["arguments"]["model"].as_str());
        let _busy = log::IN_CALL.read().unwrap_or_else(|p| p.into_inner());
        return match hub.reload() {
            Ok(v) => json!({"ok": true, "result": v}),
            Err(e) => json!({"ok": false, "result": e}),
        };
    }
    // Open a model that is down again, beside the ones served (Dec 20).
    if tool == "open_model" {
        let mut hub = crate::sessions::hold(hub, None, tool, None);
        return match hub.open_again(req["arguments"]["model"].as_str().unwrap_or_default()) {
            Ok(v) => json!({"ok": true, "result": v}),
            Err(e) => json!({"ok": false, "result": e}),
        };
    }
    // Restart: the server runs its binary again, as it was started (a newer installed build takes
    // over). Open sandboxes come back (durable sandboxes): refused only while one is open that
    // would not (Api::lost_on_restart); waits for a busy call.
    // Agents' `niisa connect` sessions reconnect by themselves; the page waits and reconnects.
    if tool == "restart" {
        let hub_guard = crate::sessions::hold_read(hub, None, tool, None);
        let open = hub_guard.lost_list();
        if !open.is_empty() {
            return json!({"ok": false, "result": {"problem": format!("Restart refused: {} open sandbox(es) would not come back ({}).", open.len(), open.join(", ")),
                                                  "valid_options": open, "suggestion": "Commit or discard them, then restart."}});
        }
        drop(hub_guard);
        let exe = std::env::current_exe().ok();
        let built = exe.as_ref().and_then(|p| std::fs::metadata(p).ok()).and_then(|m| m.modified().ok())
            .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok()).map(|d| d.as_secs());
        log::event(log::Level::Info, "restart", json!({"binary": exe.as_ref().map(|p| p.display().to_string()), "built": built}));
        restart_soon(hub.clone(), req["arguments"]["normal"].as_bool() == Some(true));
        return json!({"ok": true, "result": {"restarting": true, "instance": instance(), "binary": exe.map(|p| p.display().to_string()), "built": built}});
    }
    if tool == "export" {
        let a = &req["arguments"];
        let hub = crate::sessions::hold_read(hub, None, tool, req["arguments"]["model"].as_str());
        return match hub.export(a.get("model"), a["what"].as_str().unwrap_or(""), a["name"].as_str().unwrap_or(""), a["rules"].as_bool().unwrap_or(false)) {
            Ok(v) => json!({"ok": true, "result": v}),
            Err(e) => json!({"ok": false, "result": e}),
        };
    }
    if tool == "import_dimension" {
        let a = &req["arguments"];
        let mut hub = crate::sessions::hold(hub, None, tool, req["arguments"]["model"].as_str());
        let _busy = log::IN_CALL.read().unwrap_or_else(|p| p.into_inner());
        return match hub.import_dimension(a.get("model"), a) {
            Ok(v) => json!({"ok": true, "result": v}),
            Err(e) => json!({"ok": false, "result": e}),
        };
    }
    if tool == "import_cube" {
        let a = &req["arguments"];
        let mut hub = crate::sessions::hold(hub, None, tool, req["arguments"]["model"].as_str());
        let _busy = log::IN_CALL.read().unwrap_or_else(|p| p.into_inner());
        return match hub.import_cube(a.get("model"), a) {
            Ok(v) => json!({"ok": true, "result": v}),
            Err(e) => json!({"ok": false, "result": e}),
        };
    }
    if tool == "import" {
        let a = &req["arguments"];
        let mut hub = crate::sessions::hold(hub, None, tool, req["arguments"]["model"].as_str());
        let _busy = log::IN_CALL.read().unwrap_or_else(|p| p.into_inner());
        return match hub.import(a.get("model"), a) {
            Ok(v) => json!({"ok": true, "result": v}),
            Err(e) => json!({"ok": false, "result": e}),
        };
    }
    // Model packages (Nov 30): the server page's Package button and Import package dialog run the
    // tools agents use, as does a model's Delete (to the Trash, Dec 3); the file itself travels through /package/download and /package/upload.
    if tool == "export_model" || tool == "import_model" || tool == "delete_model" {
        let a = &req["arguments"];
        let mut hub = crate::sessions::hold(hub, None, tool, a["model"].as_str());
        let _busy = log::IN_CALL.read().unwrap_or_else(|p| p.into_inner());
        let message = json!({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": a.clone()}});
        let answer = hub.handle(&message).unwrap_or(Value::Null);
        let result = &answer["result"];
        let value: Value = serde_json::from_str(result["content"][0]["text"].as_str().unwrap_or("null")).unwrap_or(Value::Null);
        return json!({"ok": !result["isError"].as_bool().unwrap_or(true), "result": value});
    }
    // The server page's Access tab (Dec 14): who may do what, each token with its expiry and last
    // use, and the latest changes to the store. Read straight from the store, without the hub's lock.
    if tool == "access_info" {
        let Some(folder) = crate::access::folder() else {
            return json!({"ok": true, "result": {"folder": false}});
        };
        let has = crate::access::store_path(&folder).exists();
        let store = match crate::access::load_for_change(&folder) {
            Ok(st) => st.shown(&crate::access::last_used(&folder)),
            Err(problem) => return json!({"ok": false, "result": {"problem": problem}}),
        };
        let lines = std::fs::read_to_string(crate::access::log_path(&folder)).unwrap_or_default();
        let log: Vec<Value> = lines.lines().rev().take(30).filter_map(|l| serde_json::from_str::<Value>(l).ok())
            .map(|e| json!({"ts": e["ts"], "by": e["by"], "what": e["what"]})).collect();
        return json!({"ok": true, "result": {"folder": true, "store": has, "access": store, "log": log, "server_principal": crate::sessions::server_principal()}});
    }
    // Turn access control on from the Access tab (the user, Dec 29): a store with the principal
    // the server runs as (the one local sessions act for) as server admin, as niisa access on.
    if tool == "access_on" {
        let Some(folder) = crate::access::folder() else {
            return json!({"ok": false, "result": {"error": "ApiError", "problem": "This server serves one model, so it has no access store."}});
        };
        let admin = crate::sessions::server_principal();
        return match crate::access::turn_on(&folder, &admin) {
            Ok(what) => {
                crate::log::event(crate::log::Level::Info, "access_turned_on", json!({"by": "explorer", "server_admin": admin}));
                json!({"ok": true, "result": {"done": what}})
            }
            Err(problem) => json!({"ok": false, "result": {"error": "ApiError", "problem": problem}}),
        };
    }
    // Revoke a token from the Access tab: the revoke_token tool, as a server admin calls it.
    if tool == "revoke_token" {
        let a = &req["arguments"];
        let mut hub = crate::sessions::hold(hub, None, tool, None);
        let message = json!({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": {"id": a["id"]}}});
        let answer = hub.handle(&message).unwrap_or(Value::Null);
        let result = &answer["result"];
        let value: Value = serde_json::from_str(result["content"][0]["text"].as_str().unwrap_or("null")).unwrap_or(Value::Null);
        return json!({"ok": !result["isError"].as_bool().unwrap_or(true), "result": value});
    }
    // Open sandboxes on the server page, with their changes, commit and discard (Nov 30).
    if tool == "sandboxes" {
        let hub = crate::sessions::hold_read(hub, None, tool, None);
        return json!({"ok": true, "result": hub.sandboxes()});
    }
    if tool == "sandbox_action" {
        let a = &req["arguments"];
        let mut hub = crate::sessions::hold(hub, None, tool, a["model"].as_str());
        let _busy = log::IN_CALL.read().unwrap_or_else(|p| p.into_inner());
        return match hub.sandbox_action(a.get("model"), a) {
            Ok(v) => json!({"ok": true, "result": v}),
            Err(e) => json!({"ok": false, "result": e}),
        };
    }
    // A dimension's description from its Properties (Hub::set_description).
    if tool == "set_description" {
        let a = &req["arguments"];
        let mut hub = crate::sessions::hold(hub, None, tool, a["model"].as_str());
        let _busy = log::IN_CALL.read().unwrap_or_else(|p| p.into_inner());
        return match hub.set_description(a.get("model"), a) {
            Ok(v) => json!({"ok": true, "result": v}),
            Err(e) => json!({"ok": false, "result": e}),
        };
    }
    // Undo a commit from Activity (preview, then confirm): Hub::undo_commit.
    if tool == "undo_commit" {
        let a = &req["arguments"];
        let mut hub = crate::sessions::hold(hub, None, tool, a["model"].as_str());
        let _busy = log::IN_CALL.read().unwrap_or_else(|p| p.into_inner());
        return match hub.undo_commit(a.get("model"), a) {
            Ok(v) => json!({"ok": true, "result": v}),
            Err(e) => json!({"ok": false, "result": e}),
        };
    }
    // The Trash at the foot of the tree (the user, Dec 3): deleted models, restored or deleted for good.
    if tool == "trash" {
        let hub = crate::sessions::hold_read(hub, None, tool, None);
        return json!({"ok": true, "result": hub.trash_list()});
    }
    if tool == "trash_action" {
        let a = &req["arguments"];
        let mut hub = crate::sessions::hold(hub, None, tool, a["model"].as_str());
        let _busy = log::IN_CALL.read().unwrap_or_else(|p| p.into_inner());
        return match hub.trash_action(a.as_object().unwrap_or(&serde_json::Map::new())) {
            Ok(v) => json!({"ok": true, "result": v}),
            Err(e) => json!({"ok": false, "result": e}),
        };
    }
    if tool == "list_models" {
        let hub = crate::sessions::hold_read(hub, None, tool, req["arguments"]["model"].as_str());
        return json!({"models": hub.model_names()});
    }
    if !READ_TOOLS.contains(&tool) {
        return json!({"error": format!("The UI is read-only; '{tool}' is not one of its tools."), "valid_options": READ_TOOLS});
    }
    let message = json!({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                         "params": {"name": tool, "arguments": req.get("arguments").cloned().unwrap_or(json!({}))}});
    // A read shares the hub with other reads (docs/concurrency.md, step A); if it turns out to
    // need the hub alone (a sandbox with structure changes of its own), it takes it alone.
    let shared = {
        let held = crate::sessions::hold_read(hub, None, tool, req["arguments"]["model"].as_str());
        if held.can_share(&message) {
            let _busy = log::IN_CALL.read().unwrap_or_else(|p| p.into_inner());
            Some(held.handle_read(&message).unwrap_or(Value::Null))
        } else {
            None
        }
    };
    let answer = match shared {
        Some(a) => a,
        None => {
            let mut hub = crate::sessions::hold(hub, None, tool, req["arguments"]["model"].as_str());
            let _busy = log::IN_CALL.read().unwrap_or_else(|p| p.into_inner());
            hub.handle(&message).unwrap_or(Value::Null)
        }
    };
    let result = &answer["result"];
    let text = result["content"][0]["text"].as_str().unwrap_or("null");
    let value: Value = serde_json::from_str(text).unwrap_or_else(|_| json!(text));
    json!({"ok": !result["isError"].as_bool().unwrap_or(true), "result": value})
}

fn session(hub: Arc<parking_lot::RwLock<Hub>>, config: &UiConfig, stream: TcpStream, token: &str) {
    let Ok(reader) = stream.try_clone() else { return };
    let mut out = stream;
    let mut reader = BufReader::new(reader);
    let mut line = String::new();
    if reader.read_line(&mut line).is_err() {
        return;
    }
    let mut parts = line.split_whitespace();
    let (method, target) = (parts.next().unwrap_or(""), parts.next().unwrap_or(""));
    let mut length = 0usize;
    let mut given = String::new();
    let mut origin = String::new();
    loop {
        let mut h = String::new();
        if reader.read_line(&mut h).is_err() || h.trim().is_empty() {
            break;
        }
        if let Some((k, v)) = h.split_once(':') {
            match k.trim().to_ascii_lowercase().as_str() {
                "content-length" => length = v.trim().parse().unwrap_or(0),
                "x-niisa-token" => given = v.trim().to_string(),
                "origin" => origin = v.trim().to_string(),
                _ => {}
            }
        }
    }
    let path = target.split('?').next().unwrap_or("");
    // An Explorer served by another server may call this one when its origin is allowed.
    let cors = if !origin.is_empty() && config.origins.iter().any(|o| o.trim_end_matches('/') == origin) {
        format!("Access-Control-Allow-Origin: {origin}\r\nVary: Origin\r\n")
    } else {
        String::new()
    };
    match (method, path) {
        ("GET", "/") => respond(&mut out, "200 OK", "text/html; charset=utf-8", crate::theme::page(PAGE).as_bytes()),
        // The colour theme (theme.rs): anyone may read it; choosing one needs the token.
        ("GET", "/theme") => respond(&mut out, "200 OK", "application/json",
            json!({"theme": crate::theme::current(), "themes": crate::theme::THEMES}).to_string().as_bytes()),
        ("POST", "/theme") => {
            if length > 4096 {
                return respond(&mut out, "413 Payload Too Large", "application/json", br#"{"error": "The request is too large."}"#);
            }
            let mut body = vec![0u8; length];
            if reader.read_exact(&mut body).is_err() {
                return;
            }
            if given != token {
                return respond(&mut out, "403 Forbidden", "application/json", br#"{"error": "Open the UI with the link niisa printed (it carries the token)."}"#);
            }
            let req: Value = serde_json::from_slice(&body).unwrap_or(Value::Null);
            match crate::theme::set(req["theme"].as_str().unwrap_or("")) {
                Ok(t) => respond(&mut out, "200 OK", "application/json", json!({"theme": t}).to_string().as_bytes()),
                Err(e) => respond(&mut out, "400 Bad Request", "application/json", json!({"error": e}).to_string().as_bytes()),
            }
        }
        // The server's default locale (locale.rs): the Explorer shows it until a person chooses
        // their own (kept in their browser); it is chosen in Niisa Control.
        ("GET", "/locale") => respond(&mut out, "200 OK", "application/json", crate::locale::json().to_string().as_bytes()),
        ("GET", "/ui.js") => respond(&mut out, "200 OK", "text/javascript; charset=utf-8", SCRIPT.as_bytes()),
        ("GET", "/ui.css") => respond(&mut out, "200 OK", "text/css; charset=utf-8", STYLE.as_bytes()),
        ("OPTIONS", "/call") if !cors.is_empty() => respond_with(&mut out, "204 No Content", "text/plain", b"",
            &format!("{cors}Access-Control-Allow-Methods: POST\r\nAccess-Control-Allow-Headers: Content-Type, X-Niisa-Token\r\nAccess-Control-Max-Age: 600\r\n")),
        ("POST", "/call") => {
            if length > MAX_BODY {
                return respond(&mut out, "413 Payload Too Large", "application/json", br#"{"error": "The request is too large."}"#);
            }
            // Read the body first, so the client sees the answer rather than a reset.
            let mut body = vec![0u8; length];
            if reader.read_exact(&mut body).is_err() {
                return;
            }
            if given != token {
                return respond_with(&mut out, "403 Forbidden", "application/json", br#"{"error": "Open the UI with the link niisa printed (it carries the token)."}"#, &cors);
            }
            let t = std::time::Instant::now();
            let answer = call(&hub, config, &body);
            crate::sessions::ui_call(t.elapsed());
            respond_with(&mut out, "200 OK", "application/json", answer.to_string().as_bytes(), &cors);
        }
        ("POST", "/package/download") | ("POST", "/package/upload") => {
            // A refused upload's body is read first (up to MAX_BODY), so the client sees the
            // answer rather than a reset while it is still sending.
            let drain = |reader: &mut BufReader<TcpStream>| {
                let _ = std::io::copy(&mut reader.take(length.min(MAX_BODY) as u64), &mut std::io::sink());
            };
            if given != token {
                drain(&mut reader);
                return respond_with(&mut out, "403 Forbidden", "application/json", br#"{"error": "Open the UI with the link niisa printed (it carries the token)."}"#, &cors);
            }
            let (dir, refusal) = hub.read().packages_dir();
            let fail = |out: &mut TcpStream, status: &str, problem: String| {
                respond_with(out, status, "application/json", json!({"error": problem}).to_string().as_bytes(), &cors)
            };
            let Some(dir) = dir else {
                drain(&mut reader);
                return fail(&mut out, "409 Conflict", "This server serves one model, so it has no packages folder.".into());
            };
            if path == "/package/download" {
                if length > 4096 {
                    return fail(&mut out, "413 Payload Too Large", "The request is too large.".into());
                }
                let mut body = vec![0u8; length];
                if reader.read_exact(&mut body).is_err() {
                    return;
                }
                let file = serde_json::from_slice::<Value>(&body).ok().and_then(|v| v["file"].as_str().map(String::from)).unwrap_or_default();
                if !crate::package::good_file(&file) {
                    return fail(&mut out, "400 Bad Request", format!("'{file}' cannot name a model package."));
                }
                return send_file(&mut out, &dir.join(&file), &cors);
            }
            if let Some(r) = refusal {
                drain(&mut reader);
                return fail(&mut out, "409 Conflict", r["problem"].as_str().unwrap_or("Refused.").to_string());
            }
            let file = query(target, "file").unwrap_or_default();
            if !crate::package::good_file(&file) {
                drain(&mut reader);
                return fail(&mut out, "400 Bad Request", format!("'{file}' is not a model package: its name must end in {}.", crate::package::SUFFIX));
            }
            if length as u64 > MAX_PACKAGE {
                return fail(&mut out, "413 Payload Too Large", format!("A package of more than {} GB cannot be uploaded here; put it in the packages folder by hand.", MAX_PACKAGE >> 30));
            }
            match receive_file(&mut reader, length as u64, &dir, &file) {
                Ok(saved) => respond_with(&mut out, "200 OK", "application/json", json!({"file": saved, "bytes": length}).to_string().as_bytes(), &cors),
                Err(e) => fail(&mut out, "500 Internal Server Error", e),
            }
        }
        _ => respond(&mut out, "404 Not Found", "text/plain", b"Not found"),
    }
}

/// The largest package the Explorer uploads.
const MAX_PACKAGE: u64 = 16 << 30;

/// A query parameter of the request target, percent-decoded.
fn query(target: &str, key: &str) -> Option<String> {
    let q = target.split_once('?')?.1;
    let raw = q.split('&').find_map(|kv| kv.split_once('=').filter(|(k, _)| *k == key).map(|(_, v)| v))?;
    let b = raw.as_bytes();
    let mut out = Vec::with_capacity(b.len());
    let mut i = 0;
    while i < b.len() {
        match b[i] {
            b'%' if i + 2 < b.len() => {
                let h = std::str::from_utf8(&b[i + 1..i + 3]).ok().and_then(|h| u8::from_str_radix(h, 16).ok())?;
                out.push(h);
                i += 3;
            }
            b'+' => { out.push(b' '); i += 1; }
            c => { out.push(c); i += 1; }
        }
    }
    String::from_utf8(out).ok()
}

/// A package file from the packages folder, streamed.
fn send_file(out: &mut TcpStream, path: &std::path::Path, cors: &str) {
    let Ok(mut f) = std::fs::File::open(path) else {
        let name = path.file_name().map(|n| n.to_string_lossy().to_string()).unwrap_or_default();
        return respond_with(out, "404 Not Found", "application/json", json!({"error": format!("The packages folder holds no '{name}'.")}).to_string().as_bytes(), cors);
    };
    let len = f.metadata().map(|m| m.len()).unwrap_or(0);
    let head = format!("HTTP/1.1 200 OK\r\nContent-Type: application/gzip\r\nContent-Length: {len}\r\nCache-Control: no-store\r\nX-Content-Type-Options: nosniff\r\n{cors}Connection: close\r\n\r\n");
    let _ = out.write_all(head.as_bytes()).and_then(|_| std::io::copy(&mut f, out).map(|_| ())).and_then(|_| out.flush());
}

/// An uploaded package written into the packages folder, first to a temporary file: under its
/// own name, or "name (2).niisa.tar.gz" and so on when that is taken, so nothing is replaced.
fn receive_file(reader: &mut impl Read, length: u64, dir: &std::path::Path, file: &str) -> Result<String, String> {
    std::fs::create_dir_all(dir).map_err(|e| e.to_string())?;
    let tmp = dir.join(format!(".upload-{}", new_token()));
    let copied = (|| -> Result<(), String> {
        let mut w = std::io::BufWriter::new(std::fs::File::create(&tmp).map_err(|e| e.to_string())?);
        let n = std::io::copy(&mut reader.take(length), &mut w).map_err(|e| e.to_string())?;
        if n != length {
            return Err(format!("the upload stopped after {n} of {length} bytes"));
        }
        w.into_inner().map_err(|e| e.to_string())?.sync_all().map_err(|e| e.to_string())
    })();
    if let Err(e) = copied {
        let _ = std::fs::remove_file(&tmp);
        return Err(e);
    }
    let stem = &file[..file.len() - crate::package::SUFFIX.len()];
    for n in 1..1000 {
        let name = if n == 1 { file.to_string() } else { format!("{stem} ({n}){}", crate::package::SUFFIX) };
        let to = dir.join(&name);
        // hard_link refuses an existing name, so two uploads at once cannot take the same one
        if std::fs::hard_link(&tmp, &to).is_ok() {
            let _ = std::fs::remove_file(&tmp);
            return Ok(name);
        }
    }
    let _ = std::fs::remove_file(&tmp);
    Err("the packages folder has too many files of that name".into())
}

/// Listen on bind:port (127.0.0.1 unless a container maps the port to its host's) in the
/// background; returns the URL with its token (NIISA_UI_TOKEN fixes the token, else a new one).
pub fn start(hub: Arc<parking_lot::RwLock<Hub>>, bind: &str, port: u16, config: UiConfig) -> Result<String, String> {
    let config = Arc::new(config);
    let listener = TcpListener::bind((bind, port)).map_err(|e| format!("UI port {port}: {e}"))?;
    let port = listener.local_addr().map_err(|e| e.to_string())?.port();
    let token = std::env::var("NIISA_UI_TOKEN").ok().filter(|t| t.len() >= 16).unwrap_or_else(new_token);
    // A restart runs this binary again with this environment: the page's token stays valid.
    std::env::set_var("NIISA_UI_TOKEN", &token);
    let url = format!("http://127.0.0.1:{port}/?token={token}");
    log::event(log::Level::Info, "ui_listening", json!({"port": port}));
    std::thread::spawn(move || {
        for stream in listener.incoming() {
            let Ok(stream) = stream else { continue };
            let (hub, token, config) = (hub.clone(), token.clone(), config.clone());
            std::thread::spawn(move || session(hub, &config, stream, &token));
        }
    });
    Ok(url)
}


/// Run this binary again with the same arguments and environment, once the answer has gone out
/// and no call is busy (the call lock is held to the end). Files, sockets and the models' locks
/// close on exec, so the new process takes them over; committed data is already in the log.
/// `normal`: start again without --safe, --only and --skip (the Explorer's "Restart normally").
fn restart_soon(hub: Arc<parking_lot::RwLock<Hub>>, normal: bool) {
    std::thread::spawn(move || {
        std::thread::sleep(std::time::Duration::from_millis(300));
        let held = crate::sessions::write_absorbed(&hub);
        let _busy = log::IN_CALL.read().unwrap_or_else(|p| p.into_inner());
        let open = held.lost_list();
        if !open.is_empty() {
            log::event(log::Level::Warn, "restart_cancelled", json!({"open_sandboxes": open}));
            return; // a sandbox meanwhile became one a restart would lose
        }
        // Answers of calls that just finished are written after their locks are released: let
        // them go out, so a session reconnecting resends only calls that never ran.
        std::thread::sleep(std::time::Duration::from_millis(200));
        let Ok(exe) = std::env::current_exe() else { return };
        use std::os::unix::process::CommandExt;
        let args = without_safe(std::env::args_os().skip(1).map(|a| a.to_string_lossy().into_owned()).collect(), normal);
        let err = std::process::Command::new(&exe).args(args).exec();
        log::event(log::Level::Error, "restart_failed", json!({"binary": exe.display().to_string(), "problem": err.to_string()}));
    });
}

/// The server's arguments, less --safe, --only and --skip when `normal`.
pub(crate) fn without_safe(args: Vec<String>, normal: bool) -> Vec<String> {
    if !normal {
        return args;
    }
    let mut out = Vec::new();
    let mut it = args.into_iter();
    while let Some(a) = it.next() {
        match a.as_str() {
            "--safe" => {}
            "--only" | "--skip" => {
                it.next();
            }
            _ => out.push(a),
        }
    }
    out
}

/// This start of the server (a restart keeps the process id, so the page tells starts apart by this).
fn instance() -> String {
    static ID: std::sync::OnceLock<String> = std::sync::OnceLock::new();
    ID.get_or_init(new_token).clone()
}

#[cfg(test)]
mod tests {
    #[test]
    fn restarting_normally_drops_safe_only_and_skip() {
        let args = |s: &str| s.split(' ').map(String::from).collect::<Vec<_>>();
        let given = args("serve /m --models --safe --only A,B --socket /m/s --skip C --ui 8765");
        assert_eq!(super::without_safe(given.clone(), true), args("serve /m --models --socket /m/s --ui 8765"));
        assert_eq!(super::without_safe(given.clone(), false), given);
    }
}
