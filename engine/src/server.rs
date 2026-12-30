// SPDX-License-Identifier: AGPL-3.0-only
//! MCP server over stdio: newline-delimited JSON-RPC 2.0 (initialize, ping, tools/list,
//! tools/call), as the Python reference server speaks it. Tool definitions and instructions are
//! the reference's, generated into tools.json (tests check they have not drifted).
//!
//! Tool results are the API's JSON response as text. API errors come back as tool results with
//! isError set; protocol errors (unknown method or tool) are JSON-RPC errors.

use crate::api::{Api, Res};
use crate::key::Key;
use crate::log;
use serde_json::{json, Map, Value};
use std::io::{BufRead, Write};
use std::time::{Instant, SystemTime, UNIX_EPOCH};

pub(crate) const TOOLS_JSON: &str = include_str!("tools.json");

/// Tools whose sandbox argument means "read or write as this sandbox sees the model".
/// Calls that see a sandbox's own names (its Side's meta) while they run: reads, writes, and the
/// structure tools (which leave it before rebuilding).
/// 5b.1 (docs/sandbox-rebuilds.md): structure tools whose rebuild is made beside readers. Each
/// checks its arguments, then changes the sandbox only through one rebuild and after it; tools
/// that change it otherwise first (save_subset applies most subsets directly, load_dimension
/// without a sandbox makes one, apply_model_document rebuilds several times)
/// run as before.
pub(crate) const PLANNED_REBUILDS: [&str; 16] = ["save_rule", "set_metadata", "restructure_cube", "add_elements", "add_dimension", "add_attribute", "add_cube", "rename",
    "move_element", "delete_element", "delete_cube", "delete_dimension", "delete_attribute", "save_link", "delete_link", "undo_structure"];

/// NIISA_CHECK_PLAN=1: a plan pass that changes anything panics (tests).
pub(crate) fn plan_check() -> bool {
    std::env::var("NIISA_CHECK_PLAN").is_ok_and(|v| v == "1")
}

/// NIISA_NO_PLAN=1: structure calls rebuild with the server alone, as before 5b.1.
pub(crate) fn no_plan() -> bool {
    std::env::var("NIISA_NO_PLAN").is_ok_and(|v| v == "1")
}

/// NIISA_PLAN_STDIO=1: the stdio server runs structure calls through plan, build and publish
/// too (tests: the whole suite then goes through the 5b.1 path).
pub(crate) fn plan_stdio() -> bool {
    std::env::var("NIISA_PLAN_STDIO").is_ok_and(|v| v == "1")
}

pub(crate) const READS_IN_SANDBOX: [&str; 26] = ["describe_model", "read_slice", "read_cells", "write_cells", "copy_slice", "explain_cell", "drill_through", "validate_sandbox", "diff_sandbox",
                                      "search_elements", "save_subset", "save_grant", "save_rights", "check_rights", "save_rule", "set_metadata", "restructure_cube", "add_elements", "add_dimension", "add_attribute",
                                      "add_cube", "apply_model_document", "undo_structure",
                                      // Dec 10: they name elements, which a rename taken as a label renames in the sandbox's view
                                      "rename", "move_element", "delete_element"];

/// Calls in one batch.
const BATCH_CALLS: usize = 25;

/// Tools that change nothing, answered beside one another under a shared lock (docs/concurrency.md,
/// step A): in the base, or in a sandbox without structure changes of its own (one with them
/// swaps its meta in while it runs, `Api::enter`, so it takes the lock alone).
/// Writes into a sandbox, taken with the server shared and the sandbox's call lock (docs/concurrency.md
/// Step E): calls on different sandboxes run side by side. NIISA_SANDBOX_WRITES_ALONE=1 takes them alone.
pub(crate) const SHARED_WRITES: [&str; 2] = ["write_cells", "copy_slice"];

fn shared_writes() -> bool {
    !std::env::var("NIISA_SANDBOX_WRITES_ALONE").is_ok_and(|v| v == "1")
}

pub(crate) const SHARED_READS: [&str; 8] = ["describe_model", "search_elements", "read_slice", "read_cells", "explain_cell", "drill_through", "list_functions", "activity"];

pub struct Server<K> {
    pub api: Api<K>,
    spec: Value,
    call_log: Option<String>,
    /// Calls at least this slow are logged as slow_call (NIISA_LOG_SLOW_MS, default 1000).
    slow_ms: f64,
    /// NIISA_CALL_LOG_ARGS=1: the call log records each call's arguments (cut to 10,000 characters).
    call_log_args: bool,
    /// Crash-only writes (docs/roadmap.md, Dec 1): a panic in a call that held this model alone
    /// may have left it half-changed, so it is not served again: the hub reopens it from disk
    /// (`Hub::reopen_broken`). The panic's message.
    pub broken: Option<String>,
    /// As `broken`, for a panic in a sandbox write run with the server shared (it may have left
    /// that sandbox half changed); the next call that takes the server alone reopens the model.
    pub broken_shared: std::sync::Mutex<Option<String>>,
}

/// A caught panic's message.
pub fn panic_message(p: &(dyn std::any::Any + Send)) -> String {
    p.downcast_ref::<String>().cloned().or_else(|| p.downcast_ref::<&str>().map(|s| s.to_string())).unwrap_or_else(|| "panic".into())
}

struct RpcError(i64, String);

impl<K: Key> Server<K> {
    /// The tool descriptions this server keeps (resources.rs), estimated.
    pub fn spec_bytes(&self) -> usize {
        crate::resources::json_bytes(&self.spec)
    }

    pub fn new(api: Api<K>, call_log: Option<String>) -> Server<K> {
        let slow_ms = std::env::var("NIISA_LOG_SLOW_MS").ok().and_then(|v| v.parse().ok()).unwrap_or(1000.0);
        let call_log_args = std::env::var("NIISA_CALL_LOG_ARGS").is_ok_and(|v| v == "1" || v.eq_ignore_ascii_case("true"));
        Server { api, spec: serde_json::from_str(TOOLS_JSON).expect("tools.json"), call_log, slow_ms, call_log_args, broken: None, broken_shared: Default::default() }
    }

    fn tool(&self, name: &str) -> Option<&Value> {
        self.spec["tools"].as_array().unwrap().iter().find(|t| t["name"] == name)
    }

    fn initialize(&self, params: &Value) -> Value {
        let versions = self.spec["protocol_versions"].as_array().unwrap();
        let asked = &params["protocolVersion"];
        let version = if versions.contains(asked) { asked.clone() } else { versions[0].clone() };
        json!({"protocolVersion": version, "capabilities": {"tools": {"listChanged": false}},
               "serverInfo": crate::about::server_info(&self.spec["server_info"]), "instructions": self.spec["instructions"]})
    }

    fn test_hooks(name: &str) {
        if std::env::var("NIISA_TEST_PANIC").is_ok_and(|t| t == name) {
            panic!("NIISA_TEST_PANIC: {name}"); // tests: how a bug inside a call is answered
        }
        if std::env::var("NIISA_TEST_HANG").is_ok_and(|t| t == name) {
            loop {
                std::thread::sleep(std::time::Duration::from_secs(1)); // tests: a call that never ends, and a stop signal
            }
        }
        if std::env::var("NIISA_TEST_SLOW").is_ok_and(|t| t == name) {
            std::thread::sleep(std::time::Duration::from_millis(1500)); // tests: a call that takes a known time
        }
    }

    /// The SHARED_READS tools, as `dispatch` answers them, taking the server shared.
    fn dispatch_read(&self, name: &str, args: &Map<String, Value>) -> Res<Value> {
        Self::test_hooks(name);
        let a = &self.api;
        if SHARED_WRITES.contains(&name) {
            return a.write_shared(name, args);
        }
        if name == "create_sandbox" {
            return a.create_sandbox_shared(args);
        }
        // A read in a sandbox waits for a write into it to finish (Sandbox::call).
        let sb = args.get("sandbox").and_then(|s| s.as_str()).and_then(|sid| a.sandbox(sid).ok());
        let _turn = sb.map(|s| s.call.lock().unwrap_or_else(|e| e.into_inner()));
        match name {
            "describe_model" => a.describe_model(args),
            "search_elements" => a.search_elements(args.get("query").unwrap_or(&Value::Null), args.get("dimension"), args.get("limit"), args.get("sandbox")),
            "read_slice" => a.read_slice(args),
            "read_cells" => a.read_cells(args),
            "activity" => a.activity_tool(args),
            "explain_cell" => a.explain_cell(args),
            "drill_through" => a.drill_through(args),
            "list_functions" => Ok(json!({"functions": crate::functions::agent_table(),
                                          "note": "Write a function as name(arguments) and an operator between its operands; [references] read cells, Cube![...] another cube."})),
            other => Err(crate::write::internal(format!("{other} is not a shared read"))),
        }
    }

    /// Step B (docs/concurrency.md): for a call that can plan beside readers (load_data), plan
    /// it now, with the server taken shared; `handle` then takes the plan. Anything else: nothing.
    pub fn prepare(&self, message: &Value) {
        if message["method"] != "tools/call" || message["params"]["name"] != "load_data" {
            return;
        }
        let args = message["params"]["arguments"].as_object().cloned().unwrap_or_default();
        if self.check_args("load_data", &args).is_some() {
            return;
        }
        let mut resolved = args;
        if self.api.resolve_sandbox_names(&mut resolved).is_err() {
            return;
        }
        if std::env::var("NIISA_TEST_SLOW_PREPARE").is_ok_and(|t| t == "load_data") {
            std::thread::sleep(std::time::Duration::from_millis(1500)); // tests: planning that takes a known time
        }
        // A panic here is planned again in `handle`, which reports it as that call does.
        let _ = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| self.api.prepare_load(&resolved)));
    }

    /// 5b.1 (docs/sandbox-rebuilds.md), with the server alone: run a structure call in plan mode
    /// up to its rebuild, changing nothing, and record that rebuild. True when one was recorded
    /// (`build_planned` then makes it beside readers); false for anything else (the call then
    /// runs as before).
    pub fn plan_rebuild(&mut self, message: &Value) -> bool {
        if message["method"] != "tools/call" {
            return false;
        }
        let name = message["params"]["name"].as_str().unwrap_or("");
        if !PLANNED_REBUILDS.contains(&name) {
            return false;
        }
        let args = message["params"]["arguments"].as_object().cloned().unwrap_or_default();
        if self.check_args(name, &args).is_some() {
            return false;
        }
        let check = plan_check().then(|| self.api.plan_fingerprint());
        self.api.planning = true;
        let r = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            let mut resolved = args.clone();
            self.api.resolve_sandbox_names(&mut resolved).and_then(|_| {
                if READS_IN_SANDBOX.contains(&name) {
                    if let Some(sid) = resolved.get("sandbox").and_then(|s| s.as_str()) {
                        self.api.enter(sid);
                    }
                }
                self.dispatch(name, &resolved)
            })
        }));
        self.api.planning = false;
        self.api.leave();
        if let Err(p) = &r {
            self.broken = Some(panic_message(p.as_ref())); // a plan should change nothing, but this ran with the model alone
            return false;
        }
        if let Some(before) = check {
            let after = self.api.plan_fingerprint();
            if before != after {
                log::event(log::Level::Error, "plan_changed_state", json!({"tool": name}));
                panic!("5b.1: the plan pass of {name} changed the model or a sandbox");
            }
        }
        let deferred = matches!(&r, Ok(Err(e)) if e.kind == crate::structure::DEFERRED);
        let mut slot = self.api.rebuild_slot.lock().unwrap_or_else(|p| p.into_inner());
        if !deferred || !matches!(*slot, Some(crate::structure::RebuildSlot::Pending { .. })) {
            *slot = None;
            return false;
        }
        true
    }

    /// 5b.1, beside readers: make the rebuild `plan_rebuild` recorded.
    pub fn build_planned(&self) {
        self.api.build_planned();
    }

    /// Drop a plan its call did not take (it is for that call only).
    pub fn clear_prepared(&self) {
        self.api.rebuild_slot.lock().unwrap_or_else(|p| p.into_inner()).take();
        self.api.prepared.lock().unwrap_or_else(|p| p.into_inner()).take();
    }

    /// Why this model must be reopened before it is served again (a panic part way through a
    /// call that may have changed it), if it must.
    pub fn is_broken(&self) -> Option<String> {
        self.broken.clone().or_else(|| self.broken_shared.lock().unwrap_or_else(|e| e.into_inner()).clone())
    }

    /// Whether this message can be answered with the server taken shared (`handle_read`).
    pub fn can_share(&self, message: &Value) -> bool {
        if self.is_broken().is_some() {
            return false; // taken alone, so the hub reopens it first
        }
        match message["method"].as_str() {
            Some("initialize" | "ping" | "tools/list") => true,
            Some("tools/call") => {
                let name = message["params"]["name"].as_str().unwrap_or("");
                let write = SHARED_WRITES.contains(&name);
                let mut args = message["params"]["arguments"].as_object().cloned().unwrap_or_default();
                if name == "create_sandbox" {
                    // A plain one opens beside other calls (docs/create-sandbox-alongside.md).
                    return shared_writes() && !self.api.loading && self.api.can_create_shared(&args);
                }
                if !SHARED_READS.contains(&name) && !(write && shared_writes() && !self.api.loading) {
                    return false;
                }
                if self.api.resolve_sandbox_names(&mut args).is_err() {
                    return true; // answered as a refusal, changing nothing
                }
                match args.get("sandbox").and_then(|s| s.as_str()) {
                    Some(sid) => self.api.sandboxes.iter().find(|s| s.id == sid).is_none_or(|s| s.side.is_none() && !crate::api::Api::<K>::has_entered_labels(s)),
                    None => !write, // a write without a sandbox commits: alone
                }
            }
            _ => false,
        }
    }

    fn dispatch(&mut self, name: &str, args: &Map<String, Value>) -> Res<Value> {
        Self::test_hooks(name);
        let a = &mut self.api;
        let sandbox = args.get("sandbox").unwrap_or(&Value::Null);
        match name {
            "describe_model" => a.describe_model(args),
            "search_elements" => a.search_elements(args.get("query").unwrap_or(&Value::Null), args.get("dimension"), args.get("limit"), args.get("sandbox")),
            "read_slice" => a.read_slice(args),
            "read_cells" => a.read_cells(args),
            "create_sandbox" => a.create_sandbox(args),
            "write_cells" => a.write_cells(args),
            "copy_slice" => a.copy_slice(args),
            "load_data" => a.load_data(args),
            "load_cube" => a.load_cube(args),
            "export" => a.export(args),
            "load_dimension" => a.load_dimension(args),
            "diff_sandbox" => a.diff_sandbox(args),
            "refresh_sandbox" => a.refresh_sandbox(sandbox),
            "validate_sandbox" => a.validate_sandbox(sandbox),
            "commit_sandbox" => a.commit_sandbox_tool(args),
            "activity" => a.activity_tool(args),
            "discard_sandbox" => a.discard_sandbox(sandbox),
            "explain_cell" => a.explain_cell(args),
            "drill_through" => a.drill_through(args),
            "save_subset" => a.save_subset(args),
            "save_rule" => a.save_rule(args),
            "set_metadata" => a.set_metadata(args),
            "save_grant" => a.save_grant(args),
            "save_rights" => a.save_rights(args),
            "check_rights" => a.check_rights(args),
            "restructure_cube" => a.restructure_cube(args),
            "add_elements" => a.add_elements(args),
            "add_dimension" => a.add_dimension(args),
            "add_attribute" => a.add_attribute(args),
            "rename" => a.rename_object(args),
            "move_element" => a.move_element(args),
            "delete_element" => a.delete_element(args),
            "delete_cube" => a.delete_cube(args),
            "delete_dimension" => a.delete_dimension(args),
            "delete_attribute" => a.delete_attribute(args),
            "save_link" => a.save_link(args),
            "list_functions" => Ok(json!({"functions": crate::functions::agent_table(),
                                          "note": "Write a function as name(arguments) and an operator between its operands; [references] read cells, Cube![...] another cube."})),
            "delete_link" => a.delete_link(args),
            "add_cube" => a.add_cube(args),
            "apply_model_document" => a.apply_model_document(args),
            "undo_structure" => a.undo_structure(args),
            other => Err(crate::write::internal(format!("unknown tool {other}"))),
        }
    }

    /// Arguments checked against the tool's schema, as Python checks a call's keywords.
    /// What the caller may see in this call (security step 1c): none for a tool that needs model
    /// admin, which works on the whole model.
    fn viewer_for(&self, name: &str, args: &Map<String, Value>) -> Res<Option<crate::rights::Viewer>> {
        if self.spec["access"][name].as_str() == Some("admin") && !self.maintain_call(name, args) && !crate::rights::private_save(name, args) {
            return Ok(None);
        }
        self.api.viewer(args.get("sandbox"))
    }

    /// Security step 5b: a model writer let in by a right of maintain, on a call maintain covers.
    fn maintain_call(&self, name: &str, args: &Map<String, Value>) -> bool {
        self.spec["access"][name].as_str() == Some("admin") && crate::rights::roles().is_some() && !crate::rights::is_model_admin()
            && crate::rights::maintain_dimension(name, args).is_some()
    }

    fn check_args(&self, name: &str, args: &Map<String, Value>) -> Option<Value> {
        check_args(&self.spec, name, args)
    }

    /// One tool call: (answer, is_error, the error's kind and problem).
    fn one(&mut self, name: &str, args: &Map<String, Value>) -> (Value, bool, Option<(String, String)>) {
        let start = Instant::now();
        if let Some(err) = self.check_args(name, args) {
            let problem = err["problem"].as_str().unwrap_or_default().to_string();
            return (err, true, Some(("ArgumentError".into(), problem)));
        }
        if let Some(p) = &self.broken {
            // The rest of a batch after a panic: nothing more runs on a model that may be part changed.
            let e = crate::write::internal(format!("not run: an earlier call failed inside niisa ({p}), so the model is opened again from disk first"));
            return self.outcome(name, args, start, Err(e));
        }
        // Its own work budget when the call is not part of one (a batch over stdio).
        let _budget = crate::engine::budget::start(name);
        // A panic is a bug, answered as an internal error. This call held the model alone and may
        // have changed part of it, so the model is marked broken and the hub reopens it from disk
        // before anything reads it (crash-only writes): its open sandboxes are lost, a model
        // that is part changed is never served.
        let r = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            let mut resolved = args.clone();
            self.api.resolve_sandbox_names(&mut resolved).and_then(|_| {
                // Calls that read or write in a sandbox see its own model and labels (8a.3).
                if READS_IN_SANDBOX.contains(&name) {
                    if let Some(sid) = resolved.get("sandbox").and_then(|s| s.as_str()) {
                        self.api.enter(sid);
                    }
                }
                let _seen = crate::rights::enter(self.viewer_for(name, &resolved)?);
                if self.maintain_call(name, &resolved) {
                    self.api.maintain_check(name, &resolved)?;
                }
                self.dispatch(name, &resolved)
            })
        }))
        .unwrap_or_else(|p| {
            let msg = panic_message(p.as_ref());
            self.broken = Some(msg.clone());
            Err(broken_error(msg))
        });
        self.api.leave(); // even after a panic: the base's meta goes back in place
        if self.broken.is_none() {
            self.api.save_sandboxes(); // durable sandboxes: their files, before the answer
        }
        self.outcome(name, args, start, r)
    }

    /// `one` for a SHARED_READS tool, with the server taken shared: no sandbox is entered (only
    /// sandboxes without a Side of their own come here, `can_share`).
    fn one_read(&self, name: &str, args: &Map<String, Value>) -> (Value, bool, Option<(String, String)>) {
        let start = Instant::now();
        if let Some(err) = self.check_args(name, args) {
            let problem = err["problem"].as_str().unwrap_or_default().to_string();
            return (err, true, Some(("ArgumentError".into(), problem)));
        }
        // A sandbox write has its own work budget (its thread's; reads start none).
        let _budget = crate::engine::budget::start(name);
        let r = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            let mut resolved = args.clone();
            self.api.resolve_sandbox_names(&mut resolved).and_then(|_| {
                let _seen = crate::rights::enter(self.viewer_for(name, &resolved)?);
                let r = self.dispatch_read(name, &resolved)?;
                // durable sandboxes: the sandbox's file, before the answer
                let changed = if name == "create_sandbox" { r["sandbox"].as_str() } else if SHARED_WRITES.contains(&name) { resolved.get("sandbox").and_then(|s| s.as_str()) } else { None };
                if let Some(sid) = changed {
                    self.api.save_sandbox(sid);
                }
                Ok(r)
            })
        }))
        .unwrap_or_else(|p| {
            let msg = panic_message(p.as_ref());
            if SHARED_WRITES.contains(&name) || name == "create_sandbox" {
                // Crash-only, as `one`: the sandbox may be half changed, so the model is reopened.
                *self.broken_shared.lock().unwrap_or_else(|e| e.into_inner()) = Some(msg.clone());
            }
            Err(crate::write::internal(msg))
        });
        self.outcome(name, args, start, r)
    }

    /// A call's result as its answer: (text, is_error, (kind, problem) of an error).
    fn outcome(&self, name: &str, args: &Map<String, Value>, start: Instant, r: Res<Value>) -> (Value, bool, Option<(String, String)>) {
        match r {
            Ok(v) => {
                self.log_success(name, args, &v, start.elapsed().as_secs_f64());
                (v, false, None)
            }
            // A bug inside the call: answered as a tool error, not a protocol error, so the
            // client keeps this server (and its open sandboxes) and the agent can go on.
            Err(e) if e.kind == "Internal" => {
                log::event(log::Level::Error, "internal_error", json!({"model": self.api.meta.name, "tool": name, "problem": e.problem,
                                                                        "arguments": log::capped(&Value::Object(args.clone()), 2000)}));
                let problem = e.problem.clone();
                (internal_error_json(&e.problem), true, Some(("InternalError".into(), problem)))
            }
            Err(e) => {
                let err = Some((e.kind.to_string(), e.problem.clone()));
                (e.to_json(), true, err)
            }
        }
    }

    /// server.py _batch (8a.5c): several calls in order, as if made one by one; stops at the first refused call.
    fn batch(&mut self, args: &Map<String, Value>) -> (Value, bool, Option<(String, String)>) {
        let names = self.batch_tools();
        let own = self.api.meta.name.clone();
        run_batch(args, &names, &own, |t, a| self.one(t, &a))
    }

    /// The tools a batch may call: every tool but batch and guide.
    pub(crate) fn batch_tools(&self) -> Vec<String> {
        self.spec["tools"].as_array().unwrap().iter().filter_map(|t| t["name"].as_str()).filter(|n| !matches!(*n, "batch" | "guide")).map(String::from).collect()
    }

    fn call(&mut self, params: &Value) -> Result<Value, RpcError> {
        let start = Instant::now();
        let ts = SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs_f64()).unwrap_or(0.0);
        let name = params["name"].as_str().unwrap_or("").to_string();
        if self.tool(&name).is_none() {
            return Err(RpcError(-32602, format!("Unknown tool '{name}'.")));
        }
        let mut args = params["arguments"].as_object().cloned().unwrap_or_default();
        let _roles = crate::rights::take_roles(&mut args); // security step 1c: the hub's, for this call
        let (answer, is_error, error) = if name == "batch" { self.batch(&args) } else { self.one(&name, &args) };
        Ok(self.finish(&name, &args, start, ts, answer, is_error, error))
    }

    /// `call` for a SHARED_READS tool, with the server taken shared.
    fn call_read(&self, params: &Value) -> Result<Value, RpcError> {
        let start = Instant::now();
        let ts = SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs_f64()).unwrap_or(0.0);
        let name = params["name"].as_str().unwrap_or("").to_string();
        if self.tool(&name).is_none() {
            return Err(RpcError(-32602, format!("Unknown tool '{name}'.")));
        }
        let mut args = params["arguments"].as_object().cloned().unwrap_or_default();
        let _roles = crate::rights::take_roles(&mut args);
        let (answer, is_error, error) = self.one_read(&name, &args);
        Ok(self.finish(&name, &args, start, ts, answer, is_error, error))
    }

    /// A call's answer as MCP content, with its log records.
    #[allow(clippy::too_many_arguments)]
    pub(crate) fn finish(&self, name: &str, args: &Map<String, Value>, start: Instant, ts: f64, answer: Value, is_error: bool, error: Option<(String, String)>) -> Value {
        let (name, args) = (name.to_string(), args.clone());
        let text = answer.to_string();
        let ms = (start.elapsed().as_secs_f64() * 1e5).round() / 100.0;
        if ms >= self.slow_ms {
            log::event(log::Level::Warn, "slow_call", json!({"model": self.api.meta.name, "tool": name, "ms": ms, "request_chars": Value::Object(args.clone()).to_string().len(),
                                                              "response_chars": text.len(), "error": is_error,
                                                              "sandbox": args.get("sandbox").cloned().unwrap_or(Value::Null)}));
        }
        if log::enabled(log::Level::Debug) {
            log::event(log::Level::Debug, "call", json!({"model": self.api.meta.name, "tool": name, "ms": ms, "error": is_error,
                                                         "arguments": log::capped(&Value::Object(args.clone()), 2000),
                                                         "response_chars": text.len()}));
        }
        if let Some((kind, problem)) = &error {
            log::event(log::Level::Info, "refused", json!({"model": self.api.meta.name, "tool": name, "error": kind, "problem": problem,
                                                           "sandbox": args.get("sandbox").cloned().unwrap_or(Value::Null)}));
        }
        if let Some(path) = &self.call_log {
            let mut record = json!({"ts": ts, "tool": name, "server_ms": (start.elapsed().as_secs_f64() * 1e5).round() / 100.0,
                                "request_chars": Value::Object(args.clone()).to_string().len(), "response_chars": text.len(),
                                "error": is_error, "pid": std::process::id(), "server": "rust"});
            if let Some((kind, problem)) = error {
                record["error_kind"] = json!(kind);
                record["problem"] = json!(problem);
            }
            if self.call_log_args {
                record["arguments"] = log::capped(&Value::Object(args.clone()), 10_000);
            }
            // One write of the whole record, one call at a time: calls answered side by side
            // (shared reads) would otherwise interleave their records.
            static CALL_LOG: std::sync::Mutex<()> = std::sync::Mutex::new(());
            let line = format!("{record}\n");
            let _one = CALL_LOG.lock().unwrap_or_else(|p| p.into_inner());
            let written = std::fs::OpenOptions::new().create(true).append(true).open(path).and_then(|mut f| f.write_all(line.as_bytes()));
            if let Err(e) = written {
                eprintln!("call log not written: {e}");
            }
        }
        json!({"content": [{"type": "text", "text": text}], "isError": is_error})
    }

    /// Events for calls that changed the committed model: commit_sandbox and direct writes.
    fn log_success(&self, name: &str, args: &Map<String, Value>, v: &Value, seconds: f64) {
        let ms = (seconds * 1e5).round() / 100.0;
        let direct = name == "write_cells" && !args.get("sandbox").is_some_and(|s| !s.is_null() && s != "");
        match name {
            "create_sandbox" => log::event(log::Level::Debug, "sandbox_created", json!({"sandbox": v["sandbox"], "name": args.get("name"),
                "from_sandbox": args.get("from_sandbox"), "revert_version": args.get("revert_version"), "base_version": v["context"]["base_version"]})),
            "discard_sandbox" => log::event(log::Level::Debug, "sandbox_discarded", json!({"sandbox": v["discarded"], "writes_dropped": v["writes_dropped"]})),
            "refresh_sandbox" => log::event(log::Level::Debug, "sandbox_refreshed", json!({"sandbox": args.get("sandbox"), "base_version": v["context"]["base_version"],
                "conflicts": v.get("conflicts").map(|c| c.as_array().map_or(0, |a| a.len()))})),
            _ => {}
        }
        if name == "load_cube" && v.get("cube_version").is_some() && !v.get("replayed").is_some_and(|r| r == true) {
            log::event(log::Level::Info, "commit", json!({"model": self.api.meta.name, "version": v["committed_version"], "cube_version": v["cube_version"],
                                                          "sandbox": Value::Null, "load_cube": true, "cube": v["cube"], "files": v["files"], "rows": v["rows"],
                                                          "refused": v["refused"], "cells_changed": v["cells_changed"], "ms": ms}));
        }
        if name == "load_data" && v.get("committed_version").is_some() && !v.get("replayed").is_some_and(|r| r == true) {
            log::event(log::Level::Info, "commit", json!({"model": self.api.meta.name, "version": v["committed_version"], "sandbox": Value::Null, "load_data": true,
                                                          "cube": args.get("cube"), "files": v["files"], "rows": v["rows"],
                                                          "refused": v["refused"], "cells_changed": v["cells_changed"], "ms": ms}));
        }
        if name == "commit_sandbox" {
            log::event(log::Level::Info, "commit", json!({"model": self.api.meta.name, "version": v["version"], "sandbox": v["committed"], "cells_changed": v["cells_changed"],
                                                          "structure_changes": v.get("structure_changes").cloned().unwrap_or(json!(0)), "ms": ms}));
        } else if direct && v.get("committed_version").is_some() && !v.get("replayed").is_some_and(|r| r == true) {
            log::event(log::Level::Info, "commit", json!({"model": self.api.meta.name, "version": v["committed_version"], "sandbox": Value::Null, "direct_write": true,
                                                          "cube": args.get("cube"), "cells_changed": v["cells_changed"], "ms": ms}));
        }
    }

    /// One JSON-RPC message in, the response out (None for notifications).
    pub fn handle(&mut self, message: &Value) -> Option<Value> {
        self.api.absorb_fresh(); // held alone: sandboxes opened beside other calls join first
        let id = message.get("id").filter(|i| !i.is_null())?.clone();
        let method = message["method"].as_str().unwrap_or("");
        let params = message.get("params").cloned().unwrap_or(json!({}));
        let result = match method {
            "initialize" => Ok(self.initialize(&params)),
            "ping" => Ok(json!({})),
            "tools/list" => Ok(json!({"tools": self.spec["tools"]})),
            "tools/call" => self.call(&params),
            other => Err(RpcError(-32601, format!("Method not found: {other}"))),
        };
        Some(match result {
            Ok(r) => json!({"jsonrpc": "2.0", "id": id, "result": r}),
            Err(RpcError(code, msg)) => json!({"jsonrpc": "2.0", "id": id, "error": {"code": code, "message": msg}}),
        })
    }

    /// `handle` for a message `can_share` allows, with the server taken shared.
    pub fn handle_read(&self, message: &Value) -> Option<Value> {
        let id = message.get("id").filter(|i| !i.is_null())?.clone();
        let method = message["method"].as_str().unwrap_or("");
        let params = message.get("params").cloned().unwrap_or(json!({}));
        let result = match method {
            "initialize" => Ok(self.initialize(&params)),
            "ping" => Ok(json!({})),
            "tools/list" => Ok(json!({"tools": self.spec["tools"]})),
            "tools/call" => self.call_read(&params),
            other => Err(RpcError(-32601, format!("Method not found: {other}"))),
        };
        Some(match result {
            Ok(r) => json!({"jsonrpc": "2.0", "id": id, "result": r}),
            Err(RpcError(code, msg)) => json!({"jsonrpc": "2.0", "id": id, "error": {"code": code, "message": msg}}),
        })
    }

    /// The same server with wider cell keys (8a.5).
    pub fn widen<K2: Key>(self) -> Result<Server<K2>, String> {
        Ok(Server { api: self.api.widen::<K2>()?, spec: self.spec, call_log: self.call_log, slow_ms: self.slow_ms, call_log_args: self.call_log_args, broken: self.broken,
                    broken_shared: self.broken_shared })
    }

    /// Answer calls from stdin until it closes. Returns early with a call that needs wider
    /// cell keys than this server's (it changed nothing): the caller widens the server and
    /// answers it, then serves on (main.rs).
    pub fn serve(&mut self) -> Option<Value> {
        let stdin = std::io::stdin();
        for line in stdin.lock().lines() {
            let Ok(line) = line else { break };
            if line.trim().is_empty() {
                continue;
            }
            // Held until the answer is written, so a stop signal waits for this call (log.rs).
            let _busy = log::IN_CALL.read().unwrap_or_else(|p| p.into_inner());
            let response = match serde_json::from_str::<Value>(&line) {
                Ok(message) => {
                    if plan_stdio() && !no_plan() && self.plan_rebuild(&message) {
                        self.build_planned();
                    }
                    let r = self.handle(&message);
                    self.clear_prepared();
                    if self.api.wants_wider.swap(false, std::sync::atomic::Ordering::Relaxed) {
                        return Some(message);
                    }
                    r
                }
                Err(e) => Some(json!({"jsonrpc": "2.0", "id": null, "error": {"code": -32700, "message": format!("Parse error: {e}")}})),
            };
            if let Some(r) = response {
                Self::answer(&r);
            }
        }
        None
    }

    pub fn answer(r: &Value) {
        let stdout = std::io::stdout();
        let mut out = stdout.lock();
        writeln!(out, "{r}").unwrap();
        out.flush().unwrap();
    }
}

/// The answer to a call that failed inside niisa (a bug), as the reference gives it.
pub fn internal_error_json(problem: &str) -> Value {
    json!({"error": "InternalError", "problem": format!("niisa failed inside this call: {problem}"), "valid_options": [],
           "suggestion": "This is a bug in niisa, not in the request, and it is logged. Open sandboxes are kept: check what the call did with diff_sandbox, then try the change another way."})
}

/// The error of a call that left its model to be opened again: a commit that could not be saved
/// (persist.rs `fatal`), or a bug.
fn broken_error(msg: String) -> crate::api::ApiError {
    match msg.strip_prefix(crate::persist::NOT_SAVED) {
        None => crate::write::internal(msg),
        Some(why) => crate::api::ApiError {
            kind: "NotSaved",
            problem: format!("The change could not be saved, so it was not made: {why}."),
            options: vec![],
            suggestion: Some("The model is opened again as its last saved commit left it, without its open sandboxes; the other models are not affected. Tell the person running the server (a full disk is the usual cause); check the model's version before making the change again.".into()),
        },
    }
}

/// Arguments checked against a tool's schema, as Python checks a call's keywords.
pub(crate) fn check_args(spec: &Value, name: &str, args: &Map<String, Value>) -> Option<Value> {
    let schema = &spec["tools"].as_array()?.iter().find(|t| t["name"] == name)?["inputSchema"];
    let props = schema["properties"].as_object().unwrap();
    let required: Vec<&str> = schema["required"].as_array().unwrap().iter().filter_map(|r| r.as_str()).collect();
    let problem = if let Some(bad) = args.keys().find(|k| !props.contains_key(*k) && k.as_str() != crate::rights::VIEWER_KEY && k.as_str() != crate::rights::ADMIN_KEY) {
        Some(format!("{name}() got an unexpected keyword argument '{bad}'"))
    } else {
        let missing: Vec<&str> = required.iter().copied().filter(|r| !args.contains_key(*r)).collect();
        if missing.is_empty() {
            None
        } else {
            let quoted: Vec<String> = missing.iter().map(|m| format!("'{m}'")).collect();
            Some(format!(
                "{name}() missing {} required positional argument{}: {}",
                missing.len(),
                if missing.len() == 1 { "" } else { "s" },
                quoted.join(" and ")
            ))
        }
    }?;
    Some(json!({"error": "ArgumentError", "problem": problem, "valid_options": props.keys().collect::<Vec<_>>(),
                "suggestion": format!("Call {name} with only these arguments; required: {}.",
                                      if required.is_empty() { "none".to_string() } else { required.join(", ") })}))
}

/// batch: calls in order, as if made one by one, stopping at the first refused call. `names` are
/// the tools a batch may call, `own` the model it works on, and `run` makes one call (a server's
/// own `one`, or over a socket a separate call that takes the hub only for itself, so readers get
/// in between: the user, Nov 29). The answer is the same either way.
pub(crate) fn run_batch(args: &Map<String, Value>, names: &[String], own: &str,
                    mut run: impl FnMut(&str, Map<String, Value>) -> (Value, bool, Option<(String, String)>)) -> (Value, bool, Option<(String, String)>) {
    let refuse = |kind: &str, problem: String, options: Vec<String>, suggestion: &str| {
        let v = json!({"error": kind, "problem": problem, "valid_options": options, "suggestion": suggestion});
        (v, true, Some((kind.to_string(), problem)))
    };
    let extra: Vec<&String> = args.keys().filter(|k| *k != "calls").collect();
    let calls = match args.get("calls") {
        Some(Value::Array(c)) if extra.is_empty() => c.clone(),
        other => {
            let problem = if let Some(bad) = extra.first() {
                format!("batch() got an unexpected keyword argument '{bad}'")
            } else if other.is_none() {
                "batch() missing 1 required positional argument: 'calls'".to_string()
            } else {
                "batch's calls must be a list of {\"tool\": ..., \"arguments\": {...}}.".to_string()
            };
            return refuse("ArgumentError", problem, vec!["calls".into()], "Call batch with only these arguments; required: calls.");
        }
    };
    if calls.is_empty() || calls.len() > BATCH_CALLS {
        return refuse("ApiError", format!("batch takes 1 to {BATCH_CALLS} calls, not {}.", calls.len()), vec![],
                      "Split the calls into several batches.");
    }
    let mut results = Vec::new();
    let mut last_context: Option<Value> = None;
    for (i, call) in calls.iter().enumerate() {
        let shaped = call.as_object().filter(|c| c.keys().all(|k| k == "tool" || k == "arguments")
            && c.get("arguments").is_none_or(|a| a.is_object()));
        let tool = shaped.and_then(|c| c.get("tool")).cloned().unwrap_or(Value::Null);
        let (mut result, is_error, refused) = match (shaped, tool.as_str()) {
            (Some(c), Some(t)) if names.iter().any(|n| n == t) => {
                let mut a = c.get("arguments").and_then(|a| a.as_object()).cloned().unwrap_or_default();
                // Every call in a batch works on this model (8a.6b).
                match a.shift_remove("model") {
                    None | Some(Value::Null) => run(t, a),
                    Some(Value::String(m)) if m.is_empty() || crate::meta::normalise(&m) == crate::meta::normalise(own) => run(t, a),
                    Some(other) => {
                        let shown = match &other {
                            Value::String(m) => format!("'{m}'"),
                            v => crate::write::py_repr(v),
                        };
                        refuse("ApiError", format!("Call {} names model {shown}; a batch works on one model, '{own}'.", i + 1), vec![own.to_string()],
                               "Put calls for another model in a batch of their own.")
                    }
                }
            }
            _ => {
                let problem = if shaped.is_none() {
                    format!("Call {} is not a {{\"tool\": ..., \"arguments\": {{...}}}} object.", i + 1)
                } else if let Some(t) = tool.as_str() {
                    format!("Call {} names no tool niisa has: '{t}'.", i + 1)
                } else {
                    format!("Call {} has no tool name.", i + 1)
                };
                refuse("ArgumentError", problem, names.to_vec(), "Name one of these tools; batch cannot hold another batch.")
            }
        };
        if !is_error {
            if let Some(m) = result.as_object_mut() {
                if let Some(ctx) = m.get("context").cloned() {
                    if last_context.as_ref() == Some(&ctx) {
                        m.shift_remove("context");
                    } else {
                        last_context = Some(ctx);
                    }
                }
            }
        }
        let mut entry = Map::new();
        let tool_name = tool.as_str().unwrap_or("?").to_string();
        entry.insert("tool".into(), tool);
        entry.insert((if is_error { "error" } else { "result" }).into(), result);
        results.push(Value::Object(entry));
        if is_error {
            let v = json!({"results": results, "completed": i, "not_run": calls.len() - i - 1,
                           "note": format!("Call {} was refused; the calls before it took effect and the rest did not run.", i + 1)});
            // The log says which call was refused and why (Nov 29: Desktop showed a batch as
            // failed, and the log could not say which of its calls).
            let why = refused.map(|(kind, problem)| (kind, format!("call {} of {} ({tool_name}): {problem}", i + 1, calls.len())));
            return (v, true, why);
        }
    }
    (json!({"results": results, "completed": calls.len()}), false, None)
}
