// SPDX-License-Identifier: AGPL-3.0-only
//! niisa: performance spike CLI.
//!
//!   niisa info   DIR            load, build, report timings and memory
//!   niisa verify DIR OPS.jsonl  replay writes and reads, print results as JSON lines
//!   niisa bench  DIR [--writes N] [--reads N] [--seed S]
//!   niisa serve  DIR [--memory-only]   MCP server for agents over stdio (NIISA_CALL_LOG logs calls);
//!                commits are durable (persist.rs) unless --memory-only
//!   niisa checkpoint DIR        fold the commit log into the data files
//!   niisa load   DIR CUBE FILE.csv [--replace] [--strict] [--round]   bulk load cells (see load.rs)
//!   niisa dump   DIR CUBE OUT.csv [--rules] [--where Dim=Element ...]   stored cells as CSV (load's format)
//!   niisa compile MODEL_DIR [--out DIR] [--discard-commits]   model.json (and data/*.csv) into an engine directory
//!   niisa model  DIR --out MODEL_DIR [--force]   the current model and its inputs as a model directory
//!   niisa init   DIR [--name NAME]   an empty model, compiled
//!   niisa export DIR VIEW.json OUT.csv   the cells of a view, with rule results and totals (see export.rs)
//!
//! DIR is an engine export directory (python -m niisa_ref export ...).

mod about;
mod access;
mod checkpointer;
mod report;
mod guide;
mod http;
mod append;
mod check;
mod plain;
mod repair;
mod control;
mod control_ui;
mod activity;
mod api;
mod compile;
mod dates;
mod dec;
mod dimload;
mod disk;
mod document;
mod engine;
mod explain;
mod functions;
mod export;
mod export_tool;
mod formats;
mod locale;
mod hll;
mod hub;
mod integrity;
mod key;
mod links;
mod load;
mod load_data;
mod loadhist;
mod manifest;
mod memory;
mod socket;
mod startup;
mod theme;
mod rights;
mod ui;
mod log;
mod meta;
mod model;
mod num;
mod opening;
mod package;
mod persist;
mod sandbox_files;
mod procs;
mod renames;
mod resources;
mod segments;
#[cfg(feature = "count-alloc")]
#[global_allocator]
static ALLOC: resources::Counting = resources::Counting;
// mimalloc, not the system's malloc: glibc keeps memory freed after big loads and rule
// calculations (the scale test's half-size build: 10 GB resident, 4.3 GB in use)
#[cfg(not(feature = "count-alloc"))]
#[global_allocator]
static ALLOC: mimalloc::MiMalloc = mimalloc::MiMalloc;
mod server;
mod setup;
mod sessions;
mod store;
mod structure;
mod subsets;
mod text;
mod upgrade;
mod versions;
mod write;

use engine::{max_rss_bytes, AdaptPolicy, Engine};
use key::{Key, Packer};
use model::{Level, Model, MAXD};
use num::{Fixed, Q};
use serde_json::{json, Value};
use std::io::{BufRead, Write};
use std::path::{Path, PathBuf};
use std::time::Instant;

/// Whether standard input is a pipe or a socket, as when an MCP client starts niisa; not a
/// terminal, /dev/null or a file.
fn stdin_is_pipe() -> bool {
    use std::os::unix::fs::FileTypeExt;
    use std::os::unix::io::FromRawFd;
    // Borrowed, never closed: ManuallyDrop keeps fd 0 open.
    let stdin = std::mem::ManuallyDrop::new(unsafe { std::fs::File::from_raw_fd(0) });
    stdin.metadata().map(|m| m.file_type().is_fifo() || m.file_type().is_socket()).unwrap_or(false)
}

fn main() {
    let mut args: Vec<String> = std::env::args().collect();
    // No command, started by an MCP client (input a pipe or socket): serve the default models
    // folder as `niisa connect --start` does. Directories that build `uvx niisa` from the PyPI
    // name alone, without the registry entry's arguments, then work. In a terminal, or with input
    // from /dev/null or a file, the usage text as before.
    if args.len() == 1 && stdin_is_pipe() {
        eprintln!("niisa: no command and input from a pipe: serving MCP as `niisa connect --start` (niisa --help lists the commands)");
        args.extend(["connect".to_string(), "--start".to_string()]);
    }
    if args.get(1).map(String::as_str) == Some("serve") {
        log::block_stop_signals(); // before any thread exists
    }
    // Testing only: NIISA_ENUM_LIMIT finds rule cells by scan above this fan-out, in every command.
    if let Some(limit) = std::env::var("NIISA_ENUM_LIMIT").ok().and_then(|v| v.parse::<usize>().ok()) {
        engine::ENUM_LIMIT_OVERRIDE.store(limit, std::sync::atomic::Ordering::Relaxed);
    }
    if args.get(1).map(String::as_str) == Some("check") {
        check::main(&args);
    }
    if args.get(1).map(String::as_str) == Some("repair") {
        repair::main(&args);
    }
    if matches!(args.get(1).map(String::as_str), Some("start" | "stop" | "restart" | "status")) {
        control::main(&args);
    }
    if args.get(1).map(String::as_str) == Some("control") && !matches!(args.get(2).map(String::as_str), Some("-h" | "--help")) {
        control_ui::main(&args);
    }
    if args.get(1).map(String::as_str) == Some("functions") {
        println!("{}", serde_json::to_string_pretty(&functions::table()).unwrap());
        return;
    }
    if args.get(1).map(String::as_str) == Some("apply-ops") {
        apply_ops();
        return;
    }
    if args.get(1).map(String::as_str) == Some("check-patterns") {
        check_patterns();
        return;
    }
    // Milestone 10 step 2: the access store (access.rs).
    // 0.2 item 10: a ready-to-file issue from the running server (control.rs report)
    if args.get(1).map(String::as_str) == Some("report") {
        match control::report(&args) {
            Ok(text) => print!("{text}"),
            Err(e) => fail(&e),
        }
        return;
    }
    if matches!(args.get(1).map(String::as_str), Some("access" | "principal" | "grant" | "revoke" | "token")) {
        match access_command(&args) {
            Ok(v) => println!("{}", serde_json::to_string_pretty(&v).unwrap()),
            Err(e) => fail(&e),
        }
        return;
    }
    // Getting started (setup.rs): `niisa init` with no DIR sets up a models folder.
    if args.get(1).map(String::as_str) == Some("init") && args.len() == 2 {
        match setup::default_folder().and_then(|f| setup::init_folder(&f)) {
            Ok(report) => println!("{}", serde_json::to_string_pretty(&report).unwrap()),
            Err(e) => fail(&e),
        }
        return;
    }
    if args.get(1).map(String::as_str) == Some("mcp-config") && args.get(2).is_some_and(|a| !a.starts_with('-')) {
        let opt = |flag: &str| args.windows(2).find(|w| w[0] == flag).map(|w| w[1].clone());
        let folder = match args.get(3).filter(|a| !a.starts_with('-')) {
            Some(f) => Ok(std::path::absolute(f).unwrap_or_else(|_| PathBuf::from(f))),
            None => setup::default_folder(),
        };
        match folder.and_then(|f| setup::mcp_config(&args[2], &f, args.iter().any(|a| a == "--print"), opt("--command").as_deref())) {
            Ok(report) => println!("{}", serde_json::to_string_pretty(&report).unwrap()),
            Err(e) => fail(&e),
        }
        return;
    }
    match args.get(1).map(String::as_str) {
        None => {
            eprint!("{USAGE}");
            std::process::exit(2);
        }
        Some("-h" | "--help" | "help") => {
            print!("{USAGE}");
            return;
        }
        Some("-V" | "--version" | "version") => {
            print!("{}", about::version_text());
            return;
        }
        Some(cmd) if !COMMANDS.contains(&cmd) => {
            eprint!("error: unknown command '{cmd}'\n\n{USAGE}");
            std::process::exit(2);
        }
        Some(cmd) if args.len() < 3 || args[2] == "--help" || args[2] == "-h" => {
            let line = USAGE.lines().find(|l| l.trim_start().starts_with(&format!("niisa {cmd} "))).unwrap_or(USAGE);
            if args.len() < 3 {
                eprintln!("usage: {}", line.trim());
                std::process::exit(2);
            }
            println!("usage: {}", line.trim());
            return;
        }
        _ => {}
    }
    if args[1] == "connect" && args[2] == "--start" {
        // `niisa connect --start [DIR] [serve options]`: the server for DIR, started first when none
        // runs (as niisa start), then this session passed through. Nothing but MCP on stdout.
        // With no DIR (as an MCP registry's `uvx niisa connect --start` runs it): the default models
        // folder, NIISA_MODELS or ~/.local/niisa/models, set up with the sample model on first use.
        let named = args.get(3).filter(|a| !a.starts_with("--")).map(PathBuf::from);
        let first_option = if named.is_some() { 4 } else { 3 };
        let dir = match named {
            Some(d) => d,
            None => match setup::default_folder().and_then(|f| setup::ensure_folder(&f).map(|_| f)) {
                Ok(f) => f,
                Err(e) => fail(&e),
            },
        };
        let wait = args.windows(2).find(|w| w[0] == "--wait").and_then(|w| w[1].parse().ok()).unwrap_or(600.0);
        let mut serve_args: Vec<String> = Vec::new();
        let mut i = first_option;
        while i < args.len() {
            if matches!(args[i].as_str(), "--wait" | "--principal" | "--token" | "--token-file") { i += 2; continue; }
            serve_args.push(args[i].clone());
            i += 1;
        }
        let socket = args.windows(2).find(|w| w[0] == "--socket").map(|w| PathBuf::from(&w[1])).unwrap_or_else(|| dir.join("niisa.sock"));
        let principal = connect_principal(&args);
        let token = connect_token(&args);
        if socket::connect(&socket, 0.0, true, None, None) != 0 {
            // start_server takes the folder's start lock, so a session starting it at the same
            // moment is waited for there; an error here is final (a socket path too long, a folder
            // that is not one), and is said at once rather than after waiting.
            if let Err(e) = control::start_server(&dir, &serve_args, std::time::Duration::from_secs_f64(wait)) {
                fail(&e);
            }
        }
        std::process::exit(socket::connect(&socket, 60.0, false, principal.as_deref(), token.as_deref()));
    }
    if args[1] == "connect" {
        let wait = args.windows(2).find(|w| w[0] == "--wait").and_then(|w| w[1].parse().ok()).unwrap_or(0.0);
        let principal = connect_principal(&args);
        let token = connect_token(&args);
        std::process::exit(socket::connect(Path::new(&args[2]), wait, args.iter().any(|a| a == "--probe"), principal.as_deref(), token.as_deref()));
    }
    if args[1] == "verify" && args.len() < 4 {
        fail("usage: niisa verify DIR OPS.jsonl");
    }
    let dir = PathBuf::from(&args[2]);
    if args[1] == "compile" {
        let out = args.windows(2).find(|w| w[0] == "--out").map(|w| PathBuf::from(&w[1]));
        let engine_dir = out.clone().unwrap_or_else(|| dir.join("engine"));
        let discard = args.iter().any(|a| a == "--discard-commits");
        if engine_dir.is_dir() {
            start_log(&args, &engine_dir, json!({"command": "compile", "model_dir": dir.display().to_string(), "discard_commits": discard}));
        }
        match compile::compile_dir(&dir, out, discard) {
            Ok(report) => {
                if !log::started() {
                    start_log(&args, &engine_dir, json!({"command": "compile", "model_dir": dir.display().to_string(), "discard_commits": discard}));
                }
                done(json!({"cubes": report.get("data").map(|d| d.as_array().map_or(0, |a| a.len()))}));
                println!("{}", serde_json::to_string_pretty(&report).unwrap())
            }
            Err(e) => {
                log::event(log::Level::Error, "fatal", json!({"problem": e.get("problem").cloned().unwrap_or(e.clone()), "exit_code": 1}));
                eprintln!("{}", e);
                std::process::exit(1);
            }
        }
        return;
    }
    if args[1] == "model" || args[1] == "init" {
        let opt = |flag: &str| args.windows(2).find(|w| w[0] == flag).map(|w| w[1].clone());
        let result = if args[1] == "model" {
            match opt("--out") {
                Some(out) => document::write_model(&dir, Path::new(&out), args.iter().any(|a| a == "--force")),
                None => fail("usage: niisa model DIR --out MODEL_DIR [--force]"),
            }
        } else {
            document::init(&dir, opt("--name").as_deref())
        };
        match result {
            Ok(report) => println!("{}", serde_json::to_string_pretty(&report).unwrap()),
            Err(e) => {
                eprintln!("{}", e);
                std::process::exit(1);
            }
        }
        return;
    }
    if args[1] == "upgrade" {
        match upgrade::upgrade_dir(&dir, args.iter().any(|a| a == "--dry-run")) {
            Ok(report) => println!("{}", serde_json::to_string_pretty(&report).unwrap()),
            Err(e) => {
                eprintln!("{}", e);
                std::process::exit(1);
            }
        }
        return;
    }
    if args[1] == "load" {
        if args.len() < 5 {
            fail("usage: niisa load DIR CUBE FILE.csv [--replace] [--strict] [--round]");
        }
        let flag = |f: &str| args.iter().any(|a| a == f);
        start_log(&args, &dir, json!({"command": "load", "cube": args[3], "file": args[4], "replace": flag("--replace"), "strict": flag("--strict"), "round": flag("--round")}));
        // Commits first, so the file's rows land on top of them and replay cannot undo them.
        let _lock = persist::lock(&dir).unwrap_or_else(|e| fail(&e));
        let model = persist::load_model(&dir).unwrap_or_else(|e| fail(&e));
        if persist::pending_commits(&dir).1 > 0 {
            let r = persist::checkpoint_dir(&dir, &model).unwrap_or_else(|e| fail(&e));
            eprintln!("checkpoint before loading: {r}");
            log::event(log::Level::Info, "checkpoint", r);
        }
        let decimal = match args.windows(2).find(|w| w[0] == "--decimal").map(|w| w[1].as_str()) {
            None => None,
            Some(".") => Some('.'),
            Some(",") => Some(','),
            Some(other) => fail(&format!("--decimal takes '.' or ',', not '{other}'")),
        };
        match load::load(&dir, &args[3], Path::new(&args[4]), flag("--replace"), flag("--strict"), flag("--round"), decimal) {
            Ok(report) => {
                log::event(log::Level::Info, "loaded", report.clone());
                done(Value::Null);
                println!("{}", serde_json::to_string_pretty(&report).unwrap())
            }
            Err(e) => fail(&e),
        }
        return;
    }
    if args[1] == "checkpoint" {
        start_log(&args, &dir, json!({"command": "checkpoint"}));
        let _lock = persist::lock(&dir).unwrap_or_else(|e| fail(&e));
        let model = persist::load_model(&dir).unwrap_or_else(|e| fail(&e));
        let r = persist::checkpoint_dir(&dir, &model).unwrap_or_else(|e| fail(&e));
        log::event(log::Level::Info, "checkpoint", r.clone());
        done(Value::Null);
        println!("{}", serde_json::to_string_pretty(&r).unwrap());
        return;
    }
    // dump without --rules reads the data file directly; with --rules it builds the engine.
    // Either way commits still in the log are included.
    let filters: Vec<String> = args.windows(2).filter(|w| w[0] == "--where").map(|w| w[1].clone()).collect();
    if args[1] == "dump" && !args.iter().any(|a| a == "--rules") {
        if args.len() < 5 {
            fail("usage: niisa dump DIR CUBE OUT.csv [--rules] [--where Dim=Element ...]");
        }
        let t = Instant::now();
        let model = persist::load_model(&dir).unwrap_or_else(|e| fail(&e));
        let meta = meta::Meta::load(&dir.join("api.json")).unwrap_or_else(|e| fail(&e));
        let ci = model.cube_index(&args[3]).unwrap_or_else(|| fail(&format!("no cube '{}'", args[3])));
        let keep = load::keep_from(&model, &meta, ci, &filters).unwrap_or_else(|e| fail(&e));
        let mut cells = load::stored_cells(&dir, &model, ci, &keep).unwrap_or_else(|e| fail(&e));
        let recovered = persist::recover(&dir).unwrap_or_else(|e| fail(&e));
        let (changes, text_changes) = persist::overrides(&dir, &model, &recovered.records).unwrap_or_else(|e| fail(&e));
        let texts = load::stored_text(&dir, &model, ci, &keep, &text_changes[ci]).unwrap_or_else(|e| fail(&e));
        if !changes[ci].is_empty() {
            let mut map: std::collections::BTreeMap<Vec<u32>, i64> = cells.into_iter().collect();
            for (c, v) in &changes[ci] {
                if *v == 0 {
                    map.remove(c);
                } else if c.iter().enumerate().all(|(p, &e)| keep[p][e as usize]) {
                    map.insert(c.clone(), *v);
                }
            }
            cells = map.into_iter().collect();
        }
        let n = load::write_csv(Path::new(&args[4]), &model, ci, &cells, &texts, false, &|_| true).unwrap_or_else(|e| fail(&e));
        println!("{}", json!({"cube": model.cubes[ci].name, "cells": n, "rules_included": false, "seconds": t.elapsed().as_secs_f64()}));
        return;
    }
    if args[1] == "serve" || args[1] == "ui" {
        serve(&args, &dir);
        return;
    }
    let (model, current) = persist::load_current(&dir).unwrap_or_else(|e| fail(&e));
    let bits = model
        .cubes
        .iter()
        .map(|c| Packer::new(&c.dims.iter().map(|&d| model.dims[d].n()).collect::<Vec<_>>()).bits)
        .max()
        .unwrap_or(0);
    if bits <= 64 {
        run::<u64>(&args, &dir, model, current);
    } else {
        run::<u128>(&args, &dir, model, current);
    }
}

const COMMANDS: &[&str] = &["start", "stop", "restart", "status", "control", "check", "repair", "compile", "model", "init", "mcp-config", "upgrade", "serve", "ui", "connect", "load", "dump", "export", "checkpoint", "info", "audit", "verify", "bench", "check-patterns", "apply-ops", "functions", "access", "principal", "grant", "revoke", "token", "report"];

const USAGE: &str = "\
niisa: an in-memory planning engine for AI agents.

A model directory holds model.json (and optionally data/<Cube>.csv). Compile it
into an engine directory, then serve that directory to an agent over MCP.

Usage:
  niisa check DIR
      What is wrong with a model, changing nothing: DIR is a models folder
      (every model, and the links between them), a model's folder or its
      engine directory. Reads its files and commit log, opens it in memory
      as a server would, and lists errors (it cannot be served), warnings and
      notes, each with what to do. Exit status 0 without errors, else 1.
  niisa repair DIR [--to-version N] [--apply]
      Make a model open again, losing as little as possible (for people;
      stop the server first). Says what it would do; --apply does it, after
      copying the model's folder to .repairs/ in the models folder: cuts a
      commit log ending in a record cut short, and when the model does not
      open (or --to-version asks), opens it at the latest version that does,
      keeping the later commits in set_aside_commits.log with the copy.
  niisa compile MODEL_DIR [--out DIR] [--discard-commits]
      Check model.json and its data and write the engine directory (default
      MODEL_DIR/engine). Into one holding commits, a change that only adds
      (elements, totals, dimensions, attributes, cubes, rules over no input)
      keeps them; any other change is refused, naming each change, unless
      --discard-commits, which deletes the commits.
  niisa model DIR --out MODEL_DIR [--force]
      Write the engine directory's current model (with committed subsets) and
      every cube's inputs, commits included, as a model directory to compile.
  niisa init
      Set up a models folder (NIISA_MODELS, else ~/.local/niisa/models) with the
      sample model Hockey Stick, compiled. Models already there are kept.
  niisa init DIR [--name NAME]
      Create an empty format 1 model in DIR and compile it into DIR/engine, to
      build up through MCP or by editing model.json.
  niisa mcp-config CLIENT [FOLDER] [--print] [--command PATH]
      Connect an MCP client (claude-desktop, claude-code, cursor, json) to the
      models folder (default as init's), through niisa connect --start FOLDER.
      Writes Claude Desktop's or Cursor's configuration (the old file kept as
      .bak); prints the claude mcp add command for Claude Code; json and
      --print only print the entry. --command: the niisa to run (default this one).
  niisa upgrade MODEL_DIR [--dry-run]
      Rewrite a format 0 model.json (one with no format key) as format 1, keeping the
      original as model.format0.json. --dry-run prints the result instead.
  niisa start DIR [serve options] [--wait SECONDS]
      Start the server for DIR (a models folder, or one model's engine
      directory) in the background, on the socket DIR/niisa.sock, and return
      once it answers (default wait 600 s), saying how long it took, which
      models it serves and any it could not open. Its output is appended to
      DIR/logs/server.out; DIR/niisa.pid records how it was started. Takes
      serve's options, such as --ui PORT, --safe, --only MODEL, --skip MODEL.
  niisa stop DIR [--wait SECONDS]
      Stop it cleanly (SIGTERM): the call in flight finishes, then it exits
      (default wait 30 s). Works for a server started any other way too.
  niisa restart DIR [serve options | --normal]
      Stop and start again, with the options given, else those it was
      started with: a newly installed build takes over. --normal: as it was
      started, less --safe, --only and --skip.
  niisa control [serve | start | install | uninstall | config]
      Niisa Control, a small page on 127.0.0.1:8764 that is there even when the
      server is not: whether it runs and what it is doing, its start-up options
      (~/.local/niisa/control.json) and its logs; Start, Stop, Restart and Force
      stop. serve (the default) runs the page and starts the server if it is not
      running, again if it stops (at most three times in ten minutes); start
      starts the server with the settings and returns (the Desktop launcher);
      install starts the page at login (a LaunchAgent) and now; uninstall takes
      that out; config prints the settings and the serve options they give.
  niisa status DIR
      Whether it runs (exit status 0) or not (3), since when, with which
      arguments, whether a newer build is installed, and the models it serves.
  niisa serve DIR [--models] [--memory-only] [--socket PATH] [--ui PORT] [--http ADDR:PORT] [--log-dir DIR] [--log-level LEVEL]
      MCP server on stdio for the engine directory DIR, or with --models for every
      model in the models folder DIR (each a folder holding engine/; create_model
      adds more). Commits are saved in
      DIR and survive restarts, unless --memory-only. Events are logged as
      JSON lines to DIR/logs/niisa.log (--log-dir to move it; --log-level
      or NIISA_LOG_LEVEL: debug, info (default), warn, error or off; debug
      adds every call with its arguments, and sandbox events). --socket:
      serve every client that connects to the Unix socket PATH instead of
      stdio, one call at a time, until stopped (SIGTERM). --ui PORT: also
      serve Niisa Explorer on 127.0.0.1:PORT (the link is printed to stderr;
      --ui-url-file PATH writes it there; --ui-token-file PATH keeps its token
      in PATH, made once, so restarts keep the link; --ui-bind ADDR listens on ADDR, for
      a container whose port is mapped to its host's 127.0.0.1). --name NAME:
      the server's display name in the Explorer (default Niisa).
      --http ADDR:PORT (or a port, on 127.0.0.1; suggested 127.0.0.1:8770):
      also serve MCP over HTTP at /mcp (Streamable HTTP), for a models
      folder with an access store and a server admin (niisa init makes
      one). Every request needs Authorization: Bearer TOKEN (niisa token
      create). Off 127.0.0.1 it needs --tls-cert FILE and --tls-key FILE
      (PEM). --http-rate N: requests a minute per token (default 3000).
      --http-allow-origin ORIGIN: a browser page's origin that may call
      (others are refused). --http-url-file PATH writes the URL there.
      --principal NAME: who the stdio session and the Explorer act for,
      recorded on each commit (default: the operating-system user).
      --ui-allow-origin URL (repeatable): let an Explorer served from URL
      (scheme://host:port) on another server call this one.
      With --models, a model that cannot be opened is set aside (logged, and
      listed as unavailable with its problem); the others are served.
      --safe: every model read only (reads, explain and export as text;
      writes refused), nothing written to the model folders, links between
      models not filled, calls logged (debug). --only MODEL / --skip MODEL
      (repeatable, or comma-separated): open just those models, or all but those.
  niisa ui DIR [--models] [--port N] [--open] [--memory-only]
      Niisa Explorer alone, for people: a read-only browser view of the
      model (cubes, dimensions, rules, a pivot grid, explain) on
      127.0.0.1:N (default 8765). Prints the link, with its access token
      (NIISA_UI_TOKEN, 16+ characters, keeps one token across restarts);
      --open opens it in the browser. Stop it with Ctrl-C. Only one process
      may hold a model: to see a model an agent is using, start its server
      with --ui instead.
  niisa report [MODEL] --summary TEXT [--call FILE.json] [--include-elements] [--include-values] [--models FOLDER]
      A ready-to-file issue from the running server: the version, the model's
      shape, the call (FILE: JSON with tool, arguments, answer) and the server's
      latest warnings; element names only as the call names them. Printed, and
      saved in FOLDER/reports/. It sends nothing.
  niisa access on [--admin NAME] [--models FOLDER]
      Turn access control on: an access store with NAME (default: you) as
      server admin. Then add the others with niisa principal and niisa grant.
  niisa access off [--models FOLDER]
      Turn it off: the store and its log are moved aside, kept, and every
      session has every right again.
  niisa access [--models FOLDER]
      The models folder's access store (FOLDER/access/access.json): principals
      with their roles, and grants (role, model, cube, right). With no store,
      a server checks nothing; with one, every session is checked, local ones
      too (a principal it does not hold may do nothing). Changes take effect on
      a running server's next call. FOLDER: NIISA_MODELS, else
      ~/.local/niisa/models.
  niisa principal NAME [--role ROLE]... [--kind agent|person] [--remove] [--models FOLDER]
      Add or change a principal: --role (repeatable) sets its roles
      (server-admin: everything; nobody: nothing); --remove takes it out.
  niisa grant ROLE MODEL[/CUBE] RIGHT [--models FOLDER]
      Give ROLE a right on a model (none, read, write or admin) or on one of
      its cubes (none, read or write: it overrides the model's right).
  niisa revoke ROLE MODEL[/CUBE] [--models FOLDER]
      Take that grant away.
  niisa token create --principal NAME [--only-models A,B] [--read-only | --ceiling write] [--expires 30d|never] [--file PATH] [--models FOLDER]
      A token for a principal, printed once (--file: written to PATH, which
      only you can read): niisa keeps only its hash. --only-models and --read-only
      narrow it; it expires in 90 days unless --expires says otherwise.
  niisa token list [--models FOLDER]
      The tokens: id, principal, models, ceiling, expiry, last use.
  niisa token revoke ID [--models FOLDER]
      Revoke a token: a session using it is refused from its next call.
  niisa connect PATH [--wait SECONDS] [--probe] [--principal NAME] [--token TOKEN | --token-file PATH]
      Pass stdio through to a server's socket, so several MCP clients share
      one server; --wait for it to accept, --probe only checks that it does.
      --principal: who the session acts for, recorded on each commit it
      makes (default: the operating-system user that runs connect).
      --token-file (or NIISA_TOKEN, or --token, which other users of the
      machine can see in its process list): a token from niisa token
      create: the session acts for its principal, cut to its models and
      ceiling; refused once it is revoked or expires.
  niisa connect --start [DIR] [serve options] [--wait SECONDS] [--principal NAME]
      The same for DIR's server (its socket DIR/niisa.sock), started first as
      niisa start does when none runs (default wait 600 s). What mcp-config
      writes: every session of a client then shares one server. With no DIR,
      the default models folder (as init's), set up with the sample model on
      first use: what an MCP registry entry runs (uvx niisa connect --start).
      niisa with no command, its input a pipe (an MCP client starting it), does
      the same; in a terminal it prints this text.
  niisa load DIR CUBE FILE.csv|FILE.parquet [--replace] [--strict] [--round] [--decimal ,]
      Bulk load input cells (one column per dimension, plus value) into the
      cube's data file, merged with what is there (--replace: instead of it).
      Rows that fail write_cells' checks are skipped and counted (--strict:
      load nothing). --decimal ,: values use a decimal comma (1.234,56; the
      default is the model's decimal setting). The next server start reads them.
  niisa dump DIR CUBE OUT.csv [--rules] [--where Dim=Element ...]
      Write a cube's stored cells as CSV in load's format (--rules adds rule
      results).
  niisa export DIR VIEW.json OUT.csv
      Write the cells of a view, totals and rule results included, as CSV.
  niisa checkpoint DIR
      Fold the commit log into the data files.
  niisa info DIR
      Load the model and report build timings and memory.
  niisa audit DIR [--sample N] [--seed S]
      The plain check: every leaf cell and a sample of totals worked out again
      independently and compared (exit 1 on any mismatch; docs/plain-check.md).
  niisa verify DIR OPS.jsonl
      Replay writes and reads, printing results as JSON lines (testing).
  niisa bench DIR [--writes N] [--reads N] [--seed S]
      Time random writes and reads (testing).
  niisa functions
      List the functions rules can call, as JSON.
  niisa check-patterns
      Check subset regular-expression cases, JSON lines on stdin (testing).
  niisa apply-ops
      Apply structure operations to model documents, JSON lines on stdin (testing).
  niisa --help
      Show this help.
  niisa --version
      Show the version.
";

/// `niisa access | principal | grant | revoke | token` (milestone 10 steps 2 and 3): read or
/// change the access store, each change logged in access/log.jsonl.
fn access_command(args: &[String]) -> Result<Value, String> {
    let opt = |flag: &str| args.windows(2).find(|w| w[0] == flag).map(|w| w[1].clone());
    let folder = match opt("--models") {
        Some(f) => PathBuf::from(f),
        None => setup::default_folder()?,
    };
    if !folder.is_dir() {
        return Err(format!("{} is not a models folder.", folder.display()));
    }
    // positional arguments after the command, skipping options and their values
    let mut pos = Vec::new();
    let mut i = 2;
    while i < args.len() {
        if matches!(args[i].as_str(), "--models" | "--role" | "--kind" | "--principal" | "--expires" | "--ceiling" | "--file" | "--only-models" | "--admin") {
            i += 2;
        } else if args[i].starts_with("--") {
            i += 1;
        } else {
            pos.push(args[i].clone());
            i += 1;
        }
    }
    let by = crate::sessions::os_user();
    let target = |t: &str| match t.split_once('/') {
        Some((m, c)) => (m.to_string(), Some(c.to_string())),
        None => (t.to_string(), None),
    };
    let what = match args[1].as_str() {
        // The user, Dec 29: one command to turn access control on (you as server admin first), and off.
        "access" if pos.first().map(String::as_str) == Some("on") => {
            let admin = opt("--admin").unwrap_or_else(|| by.clone());
            let what = access::turn_on(&folder, &admin)?;
            return Ok(json!({"done": what, "access": access::load_for_change(&folder)?.shown(&access::last_used(&folder)),
                             "note": format!("Access control is on: {admin} is server admin. Agents that connect as another principal may do nothing until you add them (niisa principal NAME --role ROLE, niisa grant ROLE MODEL RIGHT). A running server applies it on its next call; niisa access off turns it off again.")}));
        }
        "access" if pos.first().map(String::as_str) == Some("off") => {
            let dir = folder.join("access");
            if !dir.exists() {
                return Err("Access control is already off: this folder has no access store.".into());
            }
            let aside = folder.join(format!("access.off-{}", crate::log::now_iso().replace([':', '.'], "-")));
            std::fs::rename(&dir, &aside).map_err(|e| format!("{}: {e}", dir.display()))?;
            return Ok(json!({"done": {"op": "access_off", "kept": aside.display().to_string()},
                             "note": format!("Access control is off: every session has every right, on every model of this folder. The store and its log are kept in {}; move it back to access to turn it on as it was.", aside.display())}));
        }
        "access" if !pos.is_empty() => return Err("usage: niisa access [on [--admin NAME] | off]".into()),
        "access" => {
            let store = access::load_for_change(&folder)?;
            return Ok(json!({"store": access::store_path(&folder).display().to_string(), "exists": access::store_path(&folder).exists(),
                             "access": store.shown(&access::last_used(&folder))}));
        }
        "principal" => {
            let [name] = pos.as_slice() else { return Err("usage: niisa principal NAME [--role ROLE]... [--kind agent|person] [--remove]".into()) };
            if args.iter().any(|a| a == "--remove") {
                access::change(&folder, &by, |st| st.remove_principal(name))?
            } else {
                let roles: Vec<String> = args.windows(2).filter(|w| w[0] == "--role").map(|w| w[1].clone()).collect();
                let roles = (!roles.is_empty()).then_some(roles);
                let kind = opt("--kind");
                access::change(&folder, &by, |st| st.set_principal(name, roles, kind.as_deref()))?
            }
        }
        "grant" => {
            let [role, t, right] = pos.as_slice() else { return Err("usage: niisa grant ROLE MODEL[/CUBE] RIGHT".into()) };
            let (model, cube) = target(t);
            access::change(&folder, &by, |st| st.set_grant(role, &model, cube.as_deref(), right))?
        }
        "revoke" => {
            let [role, t] = pos.as_slice() else { return Err("usage: niisa revoke ROLE MODEL[/CUBE]".into()) };
            let (model, cube) = target(t);
            access::change(&folder, &by, |st| st.remove_grant(role, &model, cube.as_deref()))?
        }
        _ => match pos.first().map(String::as_str) {
            Some("list") => {
                let store = access::load_for_change(&folder)?;
                return Ok(json!({"tokens": store.shown(&access::last_used(&folder))["tokens"]}));
            }
            Some("revoke") => {
                let Some(id) = pos.get(1) else { return Err("usage: niisa token revoke ID".into()) };
                access::change(&folder, &by, |st| st.revoke_token(id))?
            }
            Some("create") => {
                let principal = opt("--principal").ok_or("usage: niisa token create --principal NAME [--only-models A,B] [--read-only] [--expires 30d|never] [--file PATH]")?;
                let models = opt("--only-models").map(|m| m.split(',').map(|x| x.trim().to_string()).filter(|x| !x.is_empty()).collect::<Vec<_>>());
                let ceiling = if args.iter().any(|a| a == "--read-only") { Some("read".to_string()) } else { opt("--ceiling") };
                let days = access::parse_expiry(opt("--expires").as_deref())?;
                let mut secret = String::new();
                let what = access::change(&folder, &by, |st| {
                    let (s, w) = st.create_token(&principal, models, ceiling.as_deref(), days, &by)?;
                    secret = s;
                    Ok(w)
                })?;
                let mut out = json!({"done": what});
                match opt("--file") {
                    Some(f) => {
                        access::write_private(Path::new(&f), &format!("{secret}\n"))?;
                        out["token_file"] = json!(f);
                    }
                    None => out["token"] = json!(secret),
                }
                out["note"] = json!("Shown once: niisa keeps only its hash. Give it with niisa connect --token-file (or --token), or over HTTP as Authorization: Bearer.");
                return Ok(out);
            }
            _ => return Err("usage: niisa token create|list|revoke".into()),
        },
    };
    Ok(json!({"done": what, "access": access::load_for_change(&folder)?.shown(&access::last_used(&folder))}))
}

/// `--token TOKEN`, `--token-file PATH` or NIISA_TOKEN on `niisa connect` (milestone 10 step 3):
/// given at initialize, it names the principal and narrows it.
fn connect_token(args: &[String]) -> Option<String> {
    let opt = |flag: &str| args.windows(2).find(|w| w[0] == flag).map(|w| w[1].clone());
    let token = match (opt("--token"), opt("--token-file")) {
        (Some(t), _) => t,
        (None, Some(f)) => std::fs::read_to_string(&f).unwrap_or_else(|e| fail(&format!("--token-file {f}: {e}"))).trim().to_string(),
        (None, None) => std::env::var("NIISA_TOKEN").ok().filter(|t| !t.trim().is_empty())?,
    };
    if !token.starts_with(access::TOKEN_PREFIX) {
        fail(&format!("A niisa token starts with {}.", access::TOKEN_PREFIX));
    }
    Some(token.trim().to_string())
}

/// `--principal NAME` on `niisa connect`: who the session acts for (milestone 10 step 1); a name
/// niisa does not take stops it here.
fn connect_principal(args: &[String]) -> Option<String> {
    let p = args.windows(2).find(|w| w[0] == "--principal").map(|w| w[1].clone())?;
    if let Some(problem) = crate::sessions::principal_problem(&p) {
        fail(&problem);
    }
    Some(p)
}

/// `niisa serve DIR` (one model's engine directory) or `niisa serve FOLDER --models` (every model
/// in a models folder, 8a.6b), on stdio or a Unix socket.
fn serve(args: &[String], dir: &Path) {
    let started = Instant::now();
    // Milestone 10 step 1: who the stdio session and the Explorer act for.
    if let Some(w) = args.windows(2).find(|w| w[0] == "--principal") {
        if let Some(p) = crate::sessions::principal_problem(&w[1]) {
            fail(&p);
        }
        crate::sessions::set_server_principal(w[1].clone());
    }
    let durable = !args.iter().any(|a| a == "--memory-only");
    let folder = args.iter().any(|a| a == "--models");
    let list = |flag: &str| -> Vec<String> {
        args.windows(2).filter(|w| w[0] == flag).flat_map(|w| w[1].split(',').map(|s| s.trim().to_string()).filter(|s| !s.is_empty()).collect::<Vec<_>>()).collect()
    };
    let opts = hub::Opts { safe: args.iter().any(|a| a == "--safe"), only: list("--only"), skip: list("--skip") };
    if (opts.safe || !opts.only.is_empty() || !opts.skip.is_empty()) && !folder {
        fail("--safe, --only and --skip need a models folder (--models)");
    }
    // Safe mode logs every call unless told otherwise.
    let mut log_args = args.to_vec();
    if opts.safe && !args.iter().any(|a| a == "--log-level") && std::env::var("NIISA_LOG_LEVEL").map_or(true, |v| v.is_empty()) {
        log_args.extend(["--log-level".to_string(), "debug".to_string()]);
    }
    start_log(&log_args, dir, json!({"command": "serve", "durable": durable, "models": folder, "threads": rayon::current_num_threads(),
                                     "safe": opts.safe, "only": opts.only, "skip": opts.skip}));
    log::watch_stop_signals();
    // A shared server over a folder answers at once and opens its models beside the calls it
    // answers (opening.rs); over stdio alone, or with one model, they are opened first.
    let beside = folder && (args[1] == "ui" || args.iter().any(|a| matches!(a.as_str(), "--socket" | "--ui" | "--http")));
    let mut first = None;
    let mut hub = if beside {
        let (hub, models) = hub::Hub::folder_opening(dir, durable, opts).unwrap_or_else(|e| fail(&e));
        first = Some(models);
        hub
    } else if folder {
        hub::Hub::folder_with(dir, durable, opts).unwrap_or_else(|e| fail(&e))
    } else {
        hub::Hub::single(open_model(dir, durable).unwrap_or_else(|e| fail(&e)), dir.to_path_buf(), durable)
    };
    let say_ready = move |hub: &hub::Hub| {
        let unavailable = hub.unavailable_list();
        let ready = json!({"models": hub.model_names(), "unavailable": unavailable, "safe": hub.safe(),
                           "startup_seconds": started.elapsed().as_secs_f64()});
        eprintln!("{}", json!({"ready": ready}));
        log::event(if unavailable.iter().any(|u| u["left_out"] == false) { log::Level::Warn } else { log::Level::Info }, "ready", ready);
    };
    if !beside {
        say_ready(&hub);
    }
    log::start_memory_events(std::env::var("NIISA_LOG_MEMORY_SECONDS").ok().and_then(|v| v.parse().ok()).unwrap_or(300));
    // Niisa Explorer (4c): `niisa ui DIR [--port N]`, or `--ui N` beside MCP on `niisa serve`.
    let ui_port = if args[1] == "ui" {
        Some(args.windows(2).find(|w| w[0] == "--port").map_or(Ok(8765), |w| w[1].parse::<u16>()).unwrap_or_else(|_| fail("--port takes a number")))
    } else {
        args.windows(2).find(|w| w[0] == "--ui").map(|w| w[1].parse::<u16>().unwrap_or_else(|_| fail("--ui takes a port number")))
    };
    // MCP over HTTP (milestone 10 step 4): `--http ADDR:PORT` beside the other transports.
    let http_addr = args.windows(2).find(|w| w[0] == "--http").map(|w| http::parse_addr(&w[1]).unwrap_or_else(|e| fail(&e)));
    if ui_port.is_none() && http_addr.is_none() && !beside {
        if let Some(w) = args.windows(2).find(|w| w[0] == "--socket") {
            socket::serve(hub, Path::new(&w[1]));
        }
        hub.serve();
        log::event(log::Level::Info, "shutdown", json!({"reason": "input closed"}));
        return;
    }
    let shared = std::sync::Arc::new(parking_lot::RwLock::new(hub));
    checkpointer::start(shared.clone());
    if let Some(models) = first {
        opening::start(shared.clone(), dir.to_path_buf(), models, say_ready);
    }
    if let Some(port) = ui_port {
        // --ui-token-file: the token lives in a file named on the command line, so `niisa restart`
        // (which runs the command line again, not the environment) keeps it. Made once, owner only.
        if let Some(w) = args.windows(2).find(|w| w[0] == "--ui-token-file") {
            let path = Path::new(&w[1]);
            let kept = std::fs::read_to_string(path).ok().and_then(|s| s.lines().next().map(|l| l.trim().to_string())).filter(|t| t.len() >= 16);
            let token = kept.unwrap_or_else(|| {
                use std::os::unix::fs::OpenOptionsExt;
                let token = ui::new_token();
                let made = std::fs::OpenOptions::new().write(true).create(true).truncate(true).mode(0o600).open(path)
                    .and_then(|mut f| std::io::Write::write_all(&mut f, format!("{token}\n").as_bytes()));
                if let Err(e) = made {
                    fail(&format!("--ui-token-file {}: {e}", path.display()));
                }
                token
            });
            std::env::set_var("NIISA_UI_TOKEN", token);
        }
        let bind = args.windows(2).find(|w| w[0] == "--ui-bind").map_or("127.0.0.1", |w| w[1].as_str());
        let config = ui::UiConfig {
            name: args.windows(2).find(|w| w[0] == "--name").map_or_else(|| "Niisa".to_string(), |w| w[1].clone()),
            origins: args.windows(2).filter(|w| w[0] == "--ui-allow-origin").map(|w| w[1].clone()).collect(),
            started: std::time::Instant::now(),
        };
        match ui::start(shared.clone(), bind, port, config) {
            Ok(url) => {
                eprintln!("niisa UI: {url}");
                if let Some(w) = args.windows(2).find(|w| w[0] == "--ui-url-file") {
                    let _ = std::fs::write(&w[1], format!("{url}\n"));
                }
                if args[1] == "ui" {
                    println!("{}", json!({"ui": url}));
                    if args.iter().any(|a| a == "--open") {
                        let _ = std::process::Command::new(if cfg!(target_os = "macos") { "open" } else { "xdg-open" }).arg(&url).spawn();
                    }
                }
            }
            // The UI alone must start; beside MCP, a busy port only costs the UI.
            Err(e) if args[1] == "ui" => fail(&e),
            Err(e) => {
                eprintln!("warning: {e}; serving MCP without the UI");
                log::event(log::Level::Warn, "ui_failed", json!({"problem": e}));
            }
        }
    }
    if let Some(addr) = http_addr {
        let opt = |flag: &str| args.windows(2).find(|w| w[0] == flag).map(|w| w[1].clone());
        let tls = match (opt("--tls-cert"), opt("--tls-key")) {
            (Some(c), Some(k)) => Some(http::load_tls(Path::new(&c), Path::new(&k)).unwrap_or_else(|e| fail(&e))),
            (None, None) => None,
            _ => fail("--tls-cert and --tls-key go together"),
        };
        let rate = opt("--http-rate").map_or(http::DEFAULT_RATE, |r| r.parse::<u32>().ok().filter(|&n| n > 0).unwrap_or_else(|| fail("--http-rate takes requests a minute per token")));
        let config = http::HttpConfig { addr, tls, origins: args.windows(2).filter(|w| w[0] == "--http-allow-origin").map(|w| w[1].clone()).collect(), rate };
        match http::start(shared.clone(), config) {
            Ok(url) => {
                eprintln!("niisa MCP over HTTP: {url}");
                if let Some(f) = opt("--http-url-file") {
                    let _ = std::fs::write(&f, format!("{url}\n"));
                }
            }
            Err(e) => {
                log::event(log::Level::Error, "fatal", json!({"problem": e, "exit_code": 1}));
                fail(&e)
            }
        }
    }
    if let Some(w) = args.windows(2).find(|w| w[0] == "--socket") {
        socket::serve_shared(shared, Path::new(&w[1]));
    }
    if args[1] == "ui" {
        loop {
            std::thread::park(); // the UI alone: answer it until stopped (Ctrl-C or SIGTERM)
        }
    }
    // the process that started the server, on stdin: a session like a socket's, so its calls
    // and commits are named (a call without a session is the Explorer's)
    let stdio = crate::sessions::open("stdio");
    let stdin = std::io::stdin();
    for line in std::io::BufRead::lines(stdin.lock()) {
        let Ok(line) = line else { break };
        if line.trim().is_empty() {
            continue;
        }
        // The answer is written as soon as it is ready: before a checkpoint the call made due.
        let mut write = |r: Option<serde_json::Value>| {
            if let Some(r) = r {
                use std::io::Write;
                let stdout = std::io::stdout();
                let mut out = stdout.lock();
                writeln!(out, "{r}").unwrap();
                out.flush().unwrap();
            }
        };
        let r = socket::answer_with(&shared, &line, Some(stdio), Some(&mut write));
        write(r);
    }
    crate::sessions::close(stdio);
    if http_addr.is_some() {
        // Started without a terminal (niisa start), or its client left: HTTP goes on until stopped.
        log::event(log::Level::Info, "stdin_closed", json!({"serving": "http"}));
        loop {
            std::thread::park();
        }
    }
    log::event(log::Level::Info, "shutdown", json!({"reason": "input closed"}));
}

/// A model's server from its engine directory, with the cell keys its cubes need. A durable one
/// locks the directory and replays its commits.
pub(crate) fn open_model(dir: &Path, durable: bool) -> Result<hub::Slot, String> {
    startup::opening(dir, || open_model_timed(dir, durable))
}

fn open_model_timed(dir: &Path, durable: bool) -> Result<hub::Slot, String> {
    let mut lap = startup::Lap::start();
    if durable {
        persist::finish_rename(dir)?;
    }
    persist::whole(dir)?;
    // compiled once: the engine model, and with committed structure changes the meta and document
    let (model, current) = persist::load_current_with(dir, durable)?;
    lap.phase("structure");
    let bits = model
        .cubes
        .iter()
        .map(|c| Packer::new(&c.dims.iter().map(|&d| model.dims[d].n()).collect::<Vec<_>>()).bits)
        .max()
        .unwrap_or(0);
    if bits <= 64 {
        open::<u64>(dir, model, current, durable).map(hub::Slot::Narrow)
    } else {
        open::<u128>(dir, model, current, durable).map(hub::Slot::Wide)
    }
}

fn open<K: Key>(dir: &Path, model: Model, current: Option<(meta::Meta, Value)>, durable: bool) -> Result<server::Server<K>, String> {
    let t = Instant::now();
    let mut lap = startup::Lap::start();
    // A durable server locks the directory before reading it, so no other writer interleaves.
    let lock = if durable { Some(persist::lock(dir)?) } else { None };
    let recovered = persist::recover(dir)?;
    let (changes, text_changes) = persist::overrides(dir, &model, &recovered.records)?;
    let read_log_secs = t.elapsed().as_secs_f64();
    lap.phase("commit log");
    // Its rules are worked out once it has its text cells (feed_base_texts, below).
    let engine: Engine<K> = Engine::load_waiting(Some(dir), model, &changes)?;
    lap.phase("cells");
    // The model as committed structure changes left it (8a.3), compiled once (open_model), or as
    // compiled. With committed structure changes, the compiled meta's subsets are replaced by
    // api.json's, so restoring the logged subset operations onto them gives the pools in the order
    // they were committed (the rule targets they name come from the compiled meta: rule_subsets).
    let (current_meta, current_doc) = match current {
        Some((m, d)) => (Some(m), Some(d)),
        None => (None, None),
    };
    let rule_subsets: Option<std::collections::HashSet<(String, String)>> = current_meta.as_ref().map(|m| {
        m.dimensions.iter().flat_map(|d| d.subsets.iter().filter(|s| s.in_rules).map(move |s| (d.name.clone(), meta::normalise(&s.name)))).collect()
    });
    let meta = {
        let compiled = meta::Meta::load(&dir.join("api.json"))?;
        match current_meta {
            Some(mut m) => {
                for (d, c) in m.dimensions.iter_mut().zip(compiled.dimensions) {
                    d.subsets = c.subsets;
                }
                m
            }
            None => compiled,
        }
    };
    let build_secs = t.elapsed().as_secs_f64();
    eprintln!("niisa MCP server (Rust): model '{}' from {}, built in {:.2} s", meta.name, dir.display(), build_secs);
    let model_name = meta.name.clone();
    let names: Vec<String> = (0..engine.model.cubes.len()).map(|ci| engine.model.file_stem(ci)).collect(); // the data files' names (8b.1)
    let mut api = api::Api::new(engine, meta);
    api.import_dir = std::fs::canonicalize(dir).ok().and_then(|d| d.parent().map(|p| p.join("import")));
    if let Some(r) = rule_subsets {
        api.rule_subsets = r;
    }
    lap.phase("metadata");
    api.text = text::TextStore::load(dir, &names, &api.engine.model.reshapes.clone())?;
    api.set_aside = crate::write::read_aside(dir)?; // Dec 7: what removes dropped, for a revert or restore
    for (ci, list) in text_changes.iter().enumerate() {
        for (k, v) in list {
            api.text.set_base(ci, k, v.as_deref().map(text::intern));
        }
    }
    lap.phase("text cells");
    api.refresh_all_aliases();
    lap.phase("aliases");
    // The text cells rules read (4b.3a), into the engine.
    api.feed_base_texts()?;
    lap = startup::Lap::start(); // its phases are recorded inside (feed_base_texts, Engine::build)
    // The model document, which structure changes (8a) are checked against.
    api.source = match current_doc {
        Some(doc) => Some(doc),
        None => integrity::read_json(&dir.join("source.json")).ok()
            .map(|d| persist::current_document(&d, &recovered.doc.structure, persist::structure_from(dir))),
    };
    lap.phase("model document");
    api.restore(&recovered.doc, dir)?;
    lap.phase("history");
    if lock.is_some() {
        api.restore_sandboxes(dir); // durable sandboxes (docs/durable-sandboxes.md), before any checkpoint
        lap.phase("sandboxes");
    }
    match lock {
        Some(lock) => {
            let mut p = persist::Persist::open(dir, &recovered, lock)?;
            // One line for operators and recovery tests: what was replayed and what it cost.
            let recovery = json!({
                "version": recovered.doc.version,
                "commits_replayed": recovered.records.iter().filter(|r| r["kind"] == "commit").count(),
                "cells_replayed": persist::logged_cells(dir, &recovered.records),
                "log_bytes": recovered.log_good,
                "read_log_seconds": read_log_secs,
                "start_to_serving_seconds": build_secs});
            eprintln!("{}", json!({"recovery": recovery}));
            log::event(log::Level::Info, "recovery", recovery);
            if p.due() || api.history_due() {
                let r = p.checkpoint(&api.engine.model, persist::Held { history: &api.history, loads: &api.loads, keep_after: api.keep_after() });
                api.adopt_history(dir, &r);
                persist::log_checkpoint(r);
            }
            api.persist = Some(p);
            api.save_sandboxes(); // the restored sandboxes' files, written again whole
            // Sandbox numbers reserved ahead now, so the first plain create_sandbox can open beside
            // other calls instead of waiting to take the model alone (docs/create-sandbox-alongside.md).
            api.absorb_fresh();
            lap.phase("log opened, checkpoint if due");
        }
        None => eprintln!("--memory-only: commits are not saved"),
    }
    log::event(log::Level::Info, "serving", json!({"model": model_name, "version": api.version, "build_seconds": build_secs,
                                                   "max_rss_mb": (max_rss_bytes() as f64 / 1e4).round() / 100.0}));
    Ok(server::Server::new(api, std::env::var("NIISA_CALL_LOG").ok()))
}

fn fail(msg: &str) -> ! {
    log::event(log::Level::Error, "fatal", json!({"problem": msg, "exit_code": 1}));
    eprintln!("error: {}", msg);
    std::process::exit(1);
}

/// A command's run ended normally.
fn done(fields: Value) {
    let mut f = json!({"reason": "done"});
    if let (Value::Object(m), Value::Object(extra)) = (&mut f, fields) {
        m.extend(extra);
    }
    log::event(log::Level::Info, "shutdown", f);
}

/// Start the log: --log-dir (default DIR/logs), --log-level or NIISA_LOG_LEVEL (default info; off
/// for none; the flag wins).
/// `fields` go into the startup event (the command and its arguments).
fn start_log(args: &[String], dir: &Path, fields: Value) {
    let value = |flag: &str| args.iter().position(|a| a == flag).map(|i| args.get(i + 1).cloned().unwrap_or_else(|| fail(&format!("{flag} needs a value"))));
    let level = match value("--log-level").or_else(|| std::env::var("NIISA_LOG_LEVEL").ok().filter(|v| !v.is_empty())) {
        Some(l) if l == "off" => return,
        Some(l) => log::Level::parse(&l).unwrap_or_else(|| fail(&format!("--log-level must be debug, info, warn, error or off, not '{l}'"))),
        None => log::Level::Info,
    };
    let log_dir = value("--log-dir").map(PathBuf::from).unwrap_or_else(|| dir.join("logs"));
    log::init(&log_dir, level);
    let mut startup = json!({"dir": dir.display().to_string(), "niisa_version": env!("CARGO_PKG_VERSION"), "log_schema": log::SCHEMA});
    if let (Value::Object(m), Value::Object(extra)) = (&mut startup, fields) {
        m.extend(extra);
    }
    log::event(log::Level::Info, "startup", startup);
}

fn run<K: Key>(args: &[String], dir: &Path, model: Model, current: Option<(meta::Meta, Value)>) {
    let t = Instant::now();
    let recovered = persist::recover(dir).unwrap_or_else(|e| fail(&e));
    // Opened as the server opens it (Dec 1: the engine was built here without the text cells rules
    // look up, so dump --rules left out every cell of a rule reading attr(...), such as niisa-sales'
    // allocations): the model as committed structure left it, its texts fed, nothing locked.
    let api = open::<K>(dir, model, current, false).unwrap_or_else(|e| fail(&e)).api;
    if args[1] == "audit" {
        // The plain check (docs/plain-check.md): exit 1 on any mismatch.
        let value = |flag: &str, default: u64| args.windows(2).find(|w| w[0] == flag).map_or(default, |w| w[1].parse().unwrap_or_else(|_| fail(&format!("{flag} takes a number"))));
        let report = plain::audit(&api, value("--sample", 1000) as usize, value("--seed", 1));
        println!("{}", serde_json::to_string_pretty(&report).unwrap());
        std::process::exit(if report["ok"] == true { 0 } else { 1 });
    }
    let mut engine: Engine<K> = api.engine;
    let (_, text_changes) = persist::overrides(dir, &engine.model, &recovered.records).unwrap_or_else(|e| fail(&e));
    let mut meta_once = Some(api.meta);
    let mut load_meta = || meta_once.take().expect("the meta, once");
    let build_secs = t.elapsed().as_secs_f64();
    match args[1].as_str() {
        "info" => {
            let report = json!({
                "build_seconds": build_secs,
                "steps": engine.build_log.iter().map(|(s, t)| json!({"step": s, "seconds": t})).collect::<Vec<_>>(),
                "memory": engine.memory_report(),
                "max_rss_mb": max_rss_bytes() as f64 / 1e6,
                "threads": rayon::current_num_threads(),
            });
            println!("{}", serde_json::to_string_pretty(&report).unwrap());
        }
        "verify" => verify(&mut engine, &args[3]),
        "bench" => bench(&mut engine, args, build_secs),
        "export" => {
            if args.len() < 5 {
                fail("usage: niisa export DIR VIEW.json OUT.csv");
            }
            let meta = load_meta();
            let view: Value = std::fs::read_to_string(&args[3])
                .map_err(|e| e.to_string())
                .and_then(|t| serde_json::from_str(&t).map_err(|e| e.to_string()))
                .unwrap_or_else(|e| fail(&format!("{}: {e}", args[3])));
            match export::export(&engine, &meta, &view, Path::new(&args[4])) {
                Ok(mut report) => {
                    report["build_seconds"] = json!(build_secs);
                    println!("{}", serde_json::to_string_pretty(&report).unwrap());
                }
                Err(e) => fail(&e),
            }
        }
        "dump" => {
            let t = Instant::now();
            let meta = load_meta();
            let ci = engine.model.cube_index(&args[3]).unwrap_or_else(|| fail(&format!("no cube '{}'", args[3])));
            let filters: Vec<String> = args.windows(2).filter(|w| w[0] == "--where").map(|w| w[1].clone()).collect();
            let keep = load::keep_from(&engine.model, &meta, ci, &filters).unwrap_or_else(|e| fail(&e));
            let cells = engine.cells_where(None, ci, &keep).unwrap_or_else(|e| fail(&e));
            let texts = load::stored_text(dir, &engine.model, ci, &keep, &text_changes[ci]).unwrap_or_else(|e| fail(&e));
            let stets = |c: &[u32]| engine.model.winning(ci, c, true).is_some_and(|ri| engine.stets(None, ci, ri, c, true)); // an input there (4b.2c)
            let n = load::write_csv(Path::new(&args[4]), &engine.model, ci, &cells, &texts, true, &stets).unwrap_or_else(|e| fail(&e));
            println!("{}", json!({"cube": engine.model.cubes[ci].name, "cells": n, "rules_included": true, "build_seconds": build_secs,
                                  "dump_seconds": t.elapsed().as_secs_f64()}));
        }
        other => fail(&format!("unknown command {}", other)),
    }
}

fn format_value<K: Key>(engine: &Engine<K>, cube: usize, coord: &[u32], v: Option<Q>) -> Value {
    match v {
        None => Value::Null,
        Some(q) => {
            let t = engine.model.cell_type(cube, coord);
            if t.float {
                json!(q.to_f64())
            } else {
                json!(Fixed(q.round_scaled(t.scale), t.scale).to_string())
            }
        }
    }
}

fn verify<K: Key>(engine: &mut Engine<K>, ops: &str) {
    let file = std::fs::File::open(ops).unwrap_or_else(|e| fail(&e.to_string()));
    let out = std::io::stdout();
    let mut out = out.lock();
    // NIISA_ADAPT_EVERY=N re-chooses views every N ops, with a policy that keeps any view
    // that saved anything, so views are dropped, built and used throughout the replay. New
    // views are built in the background, a third of the leaf cells before each op, so writes
    // land while a view is half built. NIISA_VIEW_BUDGET_PCT caps report-view bytes at that percentage of
    // what the model's configured report views hold at load.
    let env = |name: &str| std::env::var(name).ok().and_then(|s| s.parse::<usize>().ok());
    let adapt_every = env("NIISA_ADAPT_EVERY").unwrap_or(0);
    // NIISA_PREFER_VIEWS=1 answers every total a report view can answer from a view.
    if env("NIISA_PREFER_VIEWS") == Some(1) {
        engine::PREFER_VIEWS.store(true, std::sync::atomic::Ordering::Relaxed);
    }
    if let Some(limit) = env("NIISA_ENUM_LIMIT") {
        engine::ENUM_LIMIT_OVERRIDE.store(limit, std::sync::atomic::Ordering::Relaxed);
    }
    let budget = env("NIISA_VIEW_BUDGET_PCT").map_or(usize::MAX, |pct| engine.report_views().1 * pct / 100);
    if budget < usize::MAX {
        eprintln!("budget: {budget} bytes");
    }
    let mut sandboxes: std::collections::HashMap<u64, u32> = std::collections::HashMap::new();
    let mut pins: std::collections::HashMap<u64, u64> = std::collections::HashMap::new();
    // NIISA_CHECK=1 checks views and sandboxes after every op, also without adapting.
    let check_every_op = env("NIISA_CHECK") == Some(1);
    let policy = AdaptPolicy { min_reads: 1.0, write_weight: 0.0, min_windows: 1, view_budget_bytes: budget, ..AdaptPolicy::default() };
    for (i, line) in std::io::BufReader::new(file).lines().enumerate() {
        let line = line.unwrap();
        if line.trim().is_empty() {
            continue;
        }
        if adapt_every > 0 {
            if i % adapt_every == adapt_every - 1 {
                let r = engine.adapt_plan(&policy);
                let budget = r.dropped.iter().chain(&r.rejected).filter(|d| d.note.contains("budget")).count();                eprintln!(
                    "adapt: {} dropped, 0 added, {} report views, {} bytes, {} over budget",
                    r.dropped.len(),
                    r.report_views,
                    r.report_view_bytes,
                    budget
                );
            }
            if engine.pending_builds() > 0 {
                let leaf: usize = engine.cubes.iter().map(|c| c.leaf.len()).sum();
                let s = engine.adapt_step(leaf / 3);
                let budget = s.rejected.iter().filter(|d| d.note.contains("budget")).count();
                if !s.added.is_empty() || budget > 0 {
                    let (reports, bytes) = engine.report_views();
                    eprintln!("adapt: 0 dropped, {} added, {} report views, {} bytes, {} over budget", s.added.len(), reports, bytes, budget);
                }
            }
        }
        if adapt_every > 0 || check_every_op {
            // Views, and sandboxes' delta views, must match a fresh build after every op.
            engine.check_views().unwrap_or_else(|e| fail(&format!("op {i}: {e}")));
        }
        let op: Value = serde_json::from_str(&line).unwrap_or_else(|e| fail(&e.to_string()));
        let result = if let Some(w) = op.get("w") {
            let writes: Vec<(usize, Vec<u32>, String)> = serde_json::from_value(w.clone()).unwrap();
            match engine.write_batch(&writes) {
                Ok(s) => json!({"ok": true, "recomputed": s.rule_cells_recomputed}),
                Err(e) => json!({"error": e}),
            }
        } else if let Some(r) = op.get("r") {
            let (cube, coord): (usize, Vec<u32>) = serde_json::from_value(r.clone()).unwrap();
            let v = engine.read(cube, &coord);
            json!({"v": format_value(engine, cube, &coord, v)})
        } else if let Some(id) = op.get("sb_new") {
            // Sandboxes: the ops file names them; the engine numbers them.
            let sid = engine.create_overlay();
            sandboxes.insert(id.as_u64().unwrap(), sid);
            json!({"ok": true, "version": engine.overlays[&sid].lock().version})
        } else if let Some(id) = op.get("sb_drop") {
            let sid = sandboxes.remove(&id.as_u64().unwrap()).unwrap();
            json!({"ok": engine.drop_overlay(sid)})
        } else if let Some(w) = op.get("sb_w") {
            let (id, writes): (u64, Vec<(usize, Vec<u32>, String)>) = serde_json::from_value(w.clone()).unwrap();
            match engine.write_batch_in(sandboxes[&id], &writes) {
                Ok(s) => json!({"ok": true, "recomputed": s.rule_cells_recomputed}),
                Err(e) => json!({"error": e.why}),
            }
        } else if let Some(r) = op.get("sb_r") {
            let (id, cube, coord): (u64, usize, Vec<u32>) = serde_json::from_value(r.clone()).unwrap();
            let v = engine.read_in(sandboxes[&id], cube, &coord).unwrap_or_else(|e| fail(&e));
            json!({"v": format_value(engine, cube, &coord, v)})
        } else if let Some(id) = op.get("pin_new") {
            // Pinned versions of the base (versions.rs), named by the ops file like sandboxes.
            pins.insert(id.as_u64().unwrap(), engine.pin_version());
            let stored: Vec<String> = (0..engine.cubes.len()).map(|c| fingerprint(engine.leaf_cells_in(None, c).unwrap())).collect();
            json!({"ok": true, "version": pins[&id.as_u64().unwrap()], "stored": stored})
        } else if let Some(id) = op.get("pin_drop") {
            let ok = engine.unpin_version(pins.remove(&id.as_u64().unwrap()).unwrap());
            json!({"ok": ok, "size": engine.versions_size()})
        } else if let Some(r) = op.get("pin_r") {
            let (id, cube, coord): (u64, usize, Vec<u32>) = serde_json::from_value(r.clone()).unwrap();
            let v = engine.read_at(pins[&id], cube, &coord).unwrap_or_else(|e| fail(&e));
            json!({"v": format_value(engine, cube, &coord, v)})
        } else if op.get("dump").is_some() || op.get("sb_dump").is_some() || op.get("pin_dump").is_some() {
            let (sandbox, cube) = match op.get("dump") {
                Some(c) => (None, c.as_u64().unwrap() as usize),
                None if op.get("pin_dump").is_some() => (None, op["pin_dump"][1].as_u64().unwrap() as usize),
                None => {
                    let (id, cube): (u64, usize) = serde_json::from_value(op["sb_dump"].clone()).unwrap();
                    (Some(sandboxes[&id]), cube)
                }
            };
            let n = engine.model.ndims(cube);
            let cs = &engine.cubes[cube];
            let stored = match op.get("pin_dump") {
                Some(x) => engine.leaf_cells_at(pins[&x[0].as_u64().unwrap()], cube),
                None => engine.leaf_cells_in(sandbox, cube),
            };
            let stored = stored.unwrap_or_else(|e| fail(&e));
            let print = op.get("pin_dump").map(|_| fingerprint(stored.clone()));
            let mut cells: Vec<(Vec<u32>, i64)> = stored
                .into_iter()
                .filter(|(_, v)| *v != 0)
                .map(|(k, v)| {
                    let mut c = vec![0u32; n];
                    k.unpack(&cs.packer, &mut c);
                    (c, v)
                })
                .collect();
            cells.sort();
            let rows: Vec<Value> = cells
                .into_iter()
                .map(|(c, v)| {
                    let q = Q::scaled(v as i128, engine.model.store_scale(cube, &c));
                    let val = format_value(engine, cube, &c, Some(q));
                    json!([c, val])
                })
                .collect();
            json!({"cells": rows, "stored": print})
        } else {
            json!({"error": "unknown op"})
        };
        writeln!(out, "{}", result).unwrap();
    }
}

/// Every stored cell, empty ones too, as one value to compare.
fn fingerprint<K: Key>(mut cells: Vec<(K, i64)>) -> String {
    use std::hash::{Hash, Hasher};
    cells.sort_unstable();
    let mut h = rustc_hash::FxHasher::default();
    cells.hash(&mut h);
    format!("{}:{:x}", cells.len(), h.finish())
}

// ----- benchmark ---------------------------------------------------------------------------
struct Rng(u64);
impl Rng {
    fn next(&mut self) -> u64 {
        self.0 ^= self.0 << 13;
        self.0 ^= self.0 >> 7;
        self.0 ^= self.0 << 17;
        self.0
    }
    fn below(&mut self, n: usize) -> usize {
        (self.next() % n as u64) as usize
    }
}

fn pct(mut xs: Vec<f64>) -> Value {
    if xs.is_empty() {
        return Value::Null;
    }
    xs.sort_by(|a, b| a.partial_cmp(b).unwrap());
    let at = |p: f64| xs[((xs.len() - 1) as f64 * p).round() as usize];
    json!({"n": xs.len(), "p50": at(0.5), "p95": at(0.95), "p99": at(0.99), "max": xs[xs.len() - 1]})
}

fn arg(args: &[String], name: &str, default: usize) -> usize {
    args.iter().position(|a| a == name).and_then(|i| args.get(i + 1)).and_then(|v| v.parse().ok()).unwrap_or(default)
}

fn bench<K: Key>(engine: &mut Engine<K>, args: &[String], build_secs: f64) {
    let writes_n = arg(args, "--writes", 2000);
    let reads_n = arg(args, "--reads", 300);
    let mut rng = Rng(arg(args, "--seed", 7) as u64 | 1);
    let fin = engine.model.cube_index("Finance").unwrap_or_else(|| fail("no Finance cube"));
    let fx = engine.model.cube_index("FX").unwrap_or_else(|| fail("no FX cube"));
    let n = engine.model.ndims(fin);
    let pos = |name: &str| engine.model.cubes[fin].dims.iter().position(|&d| engine.model.dims[d].name == name).unwrap();
    let (p_acc, p_meas, p_scen) = (pos("Account"), pos("Measure"), pos("Scenario"));
    let acc = engine.model.dim(fin, p_acc);
    let headcount = acc.find("Headcount").unwrap();
    let pool = acc.find("Shared Services Pool").unwrap();

    // Top-level total: every dimension at the root of its first hierarchy, EBITDA, Reporting Amt, Actual.
    let mut top = vec![0u32; n];
    for (p, slot) in top.iter_mut().enumerate() {
        let d = engine.model.dim(fin, p);
        *slot = if d.roots.is_empty() { d.leaves[0] } else { d.roots[0] };
    }
    top[p_acc] = acc.find("EBITDA").unwrap();
    top[p_meas] = engine.model.dim(fin, p_meas).find("Reporting Amt").unwrap();
    top[p_scen] = engine.model.dim(fin, p_scen).find("Actual").unwrap();
    let top_value = engine.read(fin, &top);
    let (top_source, top_cells) = engine.source_of(fin, &top);

    // ----- single input writes, each followed by a read of the top total -----------------
    let sample = engine.cubes[fin].input_sample.clone();
    let mut by_kind: Vec<(&str, Vec<f64>, Vec<f64>, Vec<f64>)> =
        vec![("pnl", vec![], vec![], vec![]), ("headcount", vec![], vec![], vec![]), ("pool", vec![], vec![], vec![])];
    let quotas = [writes_n * 8 / 10, writes_n / 10, writes_n / 10];
    let mut attempts = 0;
    while by_kind.iter().zip(quotas).any(|(k, q)| k.1.len() < q) && attempts < writes_n * 50 {
        attempts += 1;
        let k = sample[rng.below(sample.len())];
        let mut c = [0u32; MAXD];
        k.unpack(&engine.cubes[fin].packer, &mut c[..n]);
        let a = c[p_acc];
        let kind = if a == headcount { 1 } else if a == pool { 2 } else { 0 };
        if by_kind[kind].1.len() >= quotas[kind] {
            continue;
        }
        let old = engine.cubes[fin].leaf.get(&k).unwrap_or(0);
        let scale = engine.model.store_scale(fin, &c[..n]);
        let step = 10i64.pow(scale - engine.model.cell_type(fin, &c[..n]).scale);
        let new = old + step * (1 + rng.below(500) as i64);
        let text = Fixed(new as i128, scale).to_string();
        let w = vec![(fin, c[..n].to_vec(), text)];
        let s = engine.write_batch(&w).unwrap_or_else(|e| fail(&e));
        let t0 = Instant::now();
        let _ = engine.read(fin, &top);
        let read_us = t0.elapsed().as_secs_f64() * 1e6;
        by_kind[kind].1.push(s.micros as f64);
        by_kind[kind].2.push(read_us);
        by_kind[kind].3.push(s.rule_cells_recomputed as f64);
    }
    let writes: Vec<Value> = by_kind
        .into_iter()
        .map(|(name, w, r, rc)| json!({"kind": name, "write_us": pct(w), "read_top_after_write_us": pct(r), "rule_cells_recomputed": pct(rc)}))
        .collect();

    // ----- driver changes: FX rates ---------------------------------------------------
    let ccy_leaves: Vec<u32> = engine.model.dim(fx, 0).leaves.clone();
    let fx_leaves: Vec<K> = engine.cubes[fx].leaf.iter().map(|(k, _)| k).collect();
    let nfx = engine.model.ndims(fx);
    let mut driver_runs = Vec::new();
    for (label, ccy) in [("reporting currency, all months", ccy_leaves[0]), ("second currency, all months", ccy_leaves[1])] {
        let mut batch = Vec::new();
        for &k in &fx_leaves {
            let mut c = [0u32; MAXD];
            k.unpack(&engine.cubes[fx].packer, &mut c[..nfx]);
            if c[0] != ccy {
                continue;
            }
            let old = engine.cubes[fx].leaf.get(&k).unwrap() as i128;
            let new = Q::new(old * 101, 100).round_scaled(0);
            batch.push((fx, c[..nfx].to_vec(), Fixed(new, engine.model.store_scale(fx, &c[..nfx])).to_string()));
        }
        let s = engine.write_batch(&batch).unwrap_or_else(|e| fail(&e));
        let t0 = Instant::now();
        let after = engine.read(fin, &top);
        driver_runs.push(json!({
            "change": label, "rate_cells_written": batch.len(), "seconds": s.micros as f64 / 1e6,
            "rule_cells_recomputed": s.rule_cells_recomputed, "rule_cells_changed": s.rule_cells_changed,
            "batched_scans": s.scans, "read_top_after_ms": t0.elapsed().as_secs_f64() * 1e3,
            "breakdown_ms": {"find_affected": s.schedule_us as f64 / 1e3, "evaluate": s.eval_us as f64 / 1e3,
                             "update_store": s.store_us as f64 / 1e3, "update_views": s.views_us as f64 / 1e3},
            "top_total_after": format_value(engine, fin, &top, after),
        }));
    }
    {
        // One rate cell: one currency, one month.
        let k = fx_leaves.iter().copied().find(|k| k.get(&engine.cubes[fx].packer, 0) == ccy_leaves[1]).unwrap();
        let mut c = [0u32; MAXD];
        k.unpack(&engine.cubes[fx].packer, &mut c[..nfx]);
        let old = engine.cubes[fx].leaf.get(&k).unwrap() as i128;
        let batch = vec![(fx, c[..nfx].to_vec(), Fixed(Q::new(old * 99, 100).round_scaled(0), engine.model.store_scale(fx, &c[..nfx])).to_string())];
        let s = engine.write_batch(&batch).unwrap_or_else(|e| fail(&e));
        driver_runs.push(json!({"change": "second currency, one month", "rate_cells_written": 1, "seconds": s.micros as f64 / 1e6,
            "rule_cells_recomputed": s.rule_cells_recomputed, "rule_cells_changed": s.rule_cells_changed, "batched_scans": s.scans}));
    }

    // ----- reads -------------------------------------------------------------------------
    let report_views: Vec<Vec<Level>> = engine.cubes[fin].views.iter().filter(|v| v.report).map(|v| v.levels.clone()).collect();
    let reporting = engine.model.dim(fin, p_meas).find("Reporting Amt").unwrap();
    let mut shaped = Vec::new();
    let mut arbitrary = Vec::new();
    for _ in 0..reads_n {
        let levels = &report_views[rng.below(report_views.len())];
        let mut g = vec![0u32; n];
        for p in 0..n {
            let d = engine.model.dim(fin, p);
            g[p] = match &levels[p] {
                Level::Leaf => rng.below(d.n()) as u32,
                Level::Depth(h, lvl) => {
                    let ok: Vec<u32> = (0..d.n() as u32).filter(|&x| matches!(d.depth_in(x, *h), Some(dd) if dd <= *lvl)).collect();
                    ok[rng.below(ok.len())]
                }
            };
        }
        g[p_meas] = reporting;
        shaped.push(g);
        let mut a = vec![0u32; n];
        for (p, slot) in a.iter_mut().enumerate() {
            *slot = rng.below(engine.model.dim(fin, p).n()) as u32;
        }
        a[p_meas] = reporting;
        arbitrary.push(a);
    }
    let timed = |coords: &Vec<Vec<u32>>, cold: bool| -> (Vec<f64>, usize) {
        let mut times = Vec::new();
        let mut from_leaf_store = 0;
        if !cold {
            for g in coords {
                let _ = engine.read(fin, g); // warm the cache, then time the second read
            }
        }
        for g in coords {
            if cold {
                engine.clear_cache();
            }
            let t0 = Instant::now();
            let _ = engine.read(fin, g);
            times.push(t0.elapsed().as_secs_f64() * 1e6);
            if cold && !engine.model.is_leaf_coord(fin, g) && engine.source_of(fin, g).0 == "leaf store" {
                from_leaf_store += 1;
            }
        }
        (times, from_leaf_store)
    };
    let (shaped_cold, shaped_scans) = timed(&shaped, true);
    let (shaped_cached, _) = timed(&shaped, false);
    let (arb_cold, arb_scans) = timed(&arbitrary, true);
    let (arb_cached, _) = timed(&arbitrary, false);

    // ----- adaptive views: a repeated agent workload, before and after adaptation --------
    // Each window reads totals of four fixed shapes (as agents repeat the same kinds of
    // question) and makes one large driver change. Views are re-chosen between windows.
    // Two summary shapes (two dimensions at leaf level, the rest at the top or middle of
    // their hierarchy), which a small view can answer, and two detail shapes (all but two
    // dimensions at leaf level), which no view much smaller than the leaves can.
    let rolls: Vec<usize> = (0..n).filter(|&p| p != p_meas && !engine.model.dim(fin, p).roots.is_empty()).collect();
    let pick_two = |rng: &mut Rng, from: &[usize]| -> Vec<usize> {
        let a = from[rng.below(from.len())];
        let rest: Vec<usize> = from.iter().copied().filter(|&p| p != a).collect();
        vec![a, rest[rng.below(rest.len())]]
    };
    let mut template_kinds = Vec::new();
    let templates: Vec<Vec<Level>> = (0..4)
        .map(|t| {
            let summary = t < 2;
            template_kinds.push(if summary { "summary" } else { "detail" });
            let chosen = pick_two(&mut rng, &rolls);
            (0..n)
                .map(|p| {
                    let d = engine.model.dim(fin, p);
                    if p == p_meas || d.roots.is_empty() {
                        return Level::Leaf;
                    }
                    let deepest = (0..d.n() as u32).filter_map(|x| d.depth_in(x, 0)).max().unwrap_or(0);
                    match (summary, chosen.contains(&p)) {
                        (true, true) => Level::Leaf,
                        (true, false) if rng.below(2) == 0 => Level::Depth(0, 0),
                        (true, false) => Level::Depth(0, deepest / 2),
                        (false, true) => Level::Depth(0, 0),
                        (false, false) => Level::Leaf,
                    }
                })
                .collect()
        })
        .collect();
    let template_reads = arg(args, "--template-reads", 200);
    let window_count = arg(args, "--windows", 4);
    let step_cells = arg(args, "--step-cells", 1_000_000);
    let policy = AdaptPolicy { view_budget_bytes: arg(args, "--view-budget-mb", 256) << 20, ..AdaptPolicy::default() };
    // P&L inputs for single writes made while views are being built and otherwise.
    let pnl: Vec<Vec<u32>> = sample
        .iter()
        .map(|k| {
            let mut c = [0u32; MAXD];
            k.unpack(&engine.cubes[fin].packer, &mut c[..n]);
            c[..n].to_vec()
        })
        .filter(|c| c[p_acc] != headcount && c[p_acc] != pool)
        .take(1000)
        .collect();
    let mut windows = Vec::new();
    let mut adaptations = Vec::new();
    engine.reset_usage();
    for window in 0..window_count {
        if window > 0 {
            adaptations.push(serde_json::to_value(engine.adapt_plan(&policy)).unwrap());
        }
        let mut times = Vec::new();
        let mut by_kind: [Vec<f64>; 2] = [Vec::new(), Vec::new()];
        let mut scans = 0;
        let (mut step_ms, mut finished, mut added, mut rejected) = (Vec::new(), None, Vec::new(), Vec::new());
        let (mut write_building, mut write_idle) = (Vec::new(), Vec::new());
        for i in 0..template_reads {
            // Background adaptation: one build step between reads while views are pending.
            if engine.pending_builds() > 0 {
                let s = engine.adapt_step(step_cells);
                step_ms.push(s.seconds * 1e3);
                added.extend(s.added);
                rejected.extend(s.rejected);
                if s.pending == 0 {
                    finished = Some(i);
                }
            }
            if i % 10 == 9 && !pnl.is_empty() {
                let c = &pnl[rng.below(pnl.len())];
                let k = K::pack(&engine.cubes[fin].packer, c);
                let old = engine.cubes[fin].leaf.get(&k).unwrap_or(0);
                let scale = engine.model.store_scale(fin, c);
                let step = 10i64.pow(scale - engine.model.cell_type(fin, c).scale);
                let w = vec![(fin, c.clone(), Fixed((old + step) as i128, scale).to_string())];
                let s = engine.write_batch(&w).unwrap_or_else(|e| fail(&e));
                if engine.pending_builds() > 0 { &mut write_building } else { &mut write_idle }.push(s.micros as f64);
            }
            let shape = &templates[i % templates.len()];
            let g: Vec<u32> = (0..n)
                .map(|p| {
                    let d = engine.model.dim(fin, p);
                    if p == p_meas {
                        return reporting;
                    }
                    let pick: Vec<u32> = match shape[p] {
                        Level::Leaf => d.leaves.clone(),
                        Level::Depth(h, l) => {
                            (0..d.n() as u32).filter(|&x| !d.is_leaf[x as usize] && d.depth_in(x, h) == Some(l)).collect()
                        }
                    };
                    let pick = if pick.is_empty() { d.leaves.clone() } else { pick };
                    pick[rng.below(pick.len())]
                })
                .collect();
            if !engine.model.is_leaf_coord(fin, &g) && engine.source_of(fin, &g).0 == "leaf store" {
                scans += 1;
            }
            engine.clear_cache();
            let t0 = Instant::now();
            let _ = engine.read(fin, &g);
            let us = t0.elapsed().as_secs_f64() * 1e6;
            times.push(us);
            by_kind[(template_kinds[i % templates.len()] == "detail") as usize].push(us);
        }
        let [summary_us, detail_us] = by_kind;
        let mut batch = Vec::new();
        for &k in &fx_leaves {
            let mut c = [0u32; MAXD];
            k.unpack(&engine.cubes[fx].packer, &mut c[..nfx]);
            if c[0] == ccy_leaves[0] {
                let old = engine.cubes[fx].leaf.get(&k).unwrap() as i128;
                batch.push((fx, c[..nfx].to_vec(), Fixed(Q::new(old * 101, 100).round_scaled(0), engine.model.store_scale(fx, &c[..nfx])).to_string()));
            }
        }
        let s = engine.write_batch(&batch).unwrap_or_else(|e| fail(&e));
        let (report_views, report_bytes) = engine.report_views();
        windows.push(json!({
            "window": window + 1,
            "report_views": report_views,
            "report_view_bytes": report_bytes,
            "views": engine.cubes[fin].views.len(),
            "view_bytes": engine.cubes[fin].views.iter().map(|v| v.data.allocation_size()).sum::<usize>(),
            "template_reads_cold_us": pct(times),
            "summary_reads_cold_us": pct(summary_us),
            "detail_reads_cold_us": pct(detail_us),
            "template_reads_needing_leaf_scan": scans,
            "background_build": {
                "steps": step_ms.len(),
                "step_ms": pct(step_ms),
                "finished_before_read": finished,
                "added": added,
                "rejected": rejected,
            },
            "single_write_us_while_building": pct(write_building),
            "single_write_us_otherwise": pct(write_idle),
            "driver_change_seconds": s.micros as f64 / 1e6,
            "driver_change_update_views_ms": s.views_us as f64 / 1e3,
        }));
    }
    // One more adaptation on the same workload should keep the view set stable.
    adaptations.push(serde_json::to_value(engine.adapt(&policy)).unwrap());
    let adaptive = json!({
        "templates": templates.iter().zip(&template_kinds).map(|(t, k)| format!("{}: {:?}", k, t)).collect::<Vec<_>>(),
        "view_budget_bytes": policy.view_budget_bytes,
        "step_cells": step_cells,
        "windows": windows,
        "adaptations": adaptations,
        "size_check": engine.size_check(),
    });

    let report = json!({
        "build_seconds": build_secs,
        "build_steps": engine.build_log.iter().map(|(s, t)| json!({"step": s, "seconds": t})).collect::<Vec<_>>(),
        "threads": rayon::current_num_threads(),
        "top_total": {"value": format_value(engine, fin, &top, top_value), "served_by": top_source, "cells_scanned": top_cells},
        "single_writes": writes,
        "driver_changes": driver_runs,
        "reads_us": {
            "report_shaped_cold": pct(shaped_cold), "report_shaped_cached": pct(shaped_cached),
            "report_shaped_needing_leaf_scan": shaped_scans,
            "arbitrary_cold": pct(arb_cold), "arbitrary_cached": pct(arb_cached),
            "arbitrary_needing_leaf_scan": arb_scans,
        },
        "adaptive_views": adaptive,
        "memory": engine.memory_report(),
        "max_rss_mb": max_rss_bytes() as f64 / 1e6,
    });
    println!("{}", serde_json::to_string_pretty(&report).unwrap());
}

/// `niisa check-patterns`, for the differential tests of the shared regex syntax: each line of
/// stdin is {"pattern": ..., "texts": [...]}; each line out is {"refused": problem} or
/// {"matches": [true|false per text]}, as a subset's text stage would check and match them.
/// Testing: structure operations on a model document, JSON lines on stdin ({"doc", "ops",
/// "one_by_one"}): the document after them and what each replaced, as apply_all does them (runs
/// of moves in one pass) or one by one.
fn apply_ops() {
    let stdin = std::io::stdin();
    let mut out = std::io::stdout().lock();
    for line in stdin.lock().lines() {
        let line = line.expect("stdin");
        if line.trim().is_empty() {
            continue;
        }
        let case: Value = serde_json::from_str(&line).expect("a JSON object per line");
        let mut doc = case["doc"].clone();
        let ops: Vec<Value> = case["ops"].as_array().cloned().unwrap_or_default();
        let was: Vec<Value> = if case["one_by_one"] == true {
            ops.iter().map(|op| structure::apply_to_document(&mut doc, op)).collect()
        } else {
            structure::apply_all(&mut doc, &ops)
        };
        writeln!(out, "{}", json!({"doc": doc, "was": was})).unwrap();
    }
}

fn check_patterns() {
    let stdin = std::io::stdin();
    let mut out = std::io::stdout().lock();
    for line in stdin.lock().lines() {
        let line = line.expect("stdin");
        if line.trim().is_empty() {
            continue;
        }
        let case: Value = serde_json::from_str(&line).expect("a JSON object per line");
        let result = match subsets::check_pattern(&case["pattern"], "the test") {
            Err((problem, _)) => json!({"refused": problem}),
            Ok(re) => json!({"matches": case["texts"].as_array().map(|ts| ts.iter().map(|t| re.is_match(t.as_str().unwrap_or(""))).collect::<Vec<_>>())}),
        };
        writeln!(out, "{result}").expect("stdout");
    }
}
