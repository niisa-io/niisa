// SPDX-License-Identifier: AGPL-3.0-only
//! Getting started (Release 1, docs/release-1.md): `niisa init` sets up a models folder with the
//! sample model, `niisa mcp-config CLIENT` writes an MCP client's configuration, and
//! `niisa connect --start DIR` (main.rs) starts the folder's shared server when none runs, so
//! every client session reaches one server (the user, Dec 9: built in, in place of a launcher).

use serde_json::{json, Map, Value};
use std::path::{Path, PathBuf};

/// The sample model, carried in the binary so an installed niisa needs no repository.
const SAMPLE_NAME: &str = "Hockey Stick";
const SAMPLE_FILES: [(&str, &str); 14] = [
    ("model.json", include_str!("../../examples/hockey-stick/model.json")),
    ("README.md", include_str!("../../examples/hockey-stick/README.md")),
    ("data/Account.attributes.csv", include_str!("../../examples/hockey-stick/data/Account.attributes.csv")),
    ("data/Channel.attributes.csv", include_str!("../../examples/hockey-stick/data/Channel.attributes.csv")),
    ("data/Currency.attributes.csv", include_str!("../../examples/hockey-stick/data/Currency.attributes.csv")),
    ("data/Entity.attributes.csv", include_str!("../../examples/hockey-stick/data/Entity.attributes.csv")),
    ("data/FX Measure.attributes.csv", include_str!("../../examples/hockey-stick/data/FX Measure.attributes.csv")),
    ("data/FX.csv", include_str!("../../examples/hockey-stick/data/FX.csv")),
    ("data/PnL.csv", include_str!("../../examples/hockey-stick/data/PnL.csv")),
    ("data/Product.attributes.csv", include_str!("../../examples/hockey-stick/data/Product.attributes.csv")),
    ("data/Sales Measure.attributes.csv", include_str!("../../examples/hockey-stick/data/Sales Measure.attributes.csv")),
    ("data/Sales.csv", include_str!("../../examples/hockey-stick/data/Sales.csv")),
    ("data/Time.attributes.csv", include_str!("../../examples/hockey-stick/data/Time.attributes.csv")),
    ("data/Version.attributes.csv", include_str!("../../examples/hockey-stick/data/Version.attributes.csv")),
];

fn home() -> Result<PathBuf, String> {
    std::env::var_os("HOME").map(PathBuf::from).ok_or_else(|| "HOME is not set; name the folder.".to_string())
}

/// The models folder when none is named: NIISA_MODELS, else ~/.local/niisa/models.
pub fn default_folder() -> Result<PathBuf, String> {
    let f = match std::env::var_os("NIISA_MODELS") {
        Some(f) if !f.is_empty() => PathBuf::from(f),
        _ => home()?.join(".local/niisa/models"),
    };
    // Absolute, as it goes into clients' configurations.
    std::path::absolute(&f).map_err(|e| format!("{}: {e}", f.display()))
}

/// The default models folder, set up with the sample model if it does not exist yet. Nothing is
/// printed: it runs inside `niisa connect --start`, whose stdout is MCP only. Two sessions starting
/// at once each build in a folder of their own beside it and rename it into place; the loser's copy
/// is removed, so neither sees a half-made folder.
pub fn ensure_folder(folder: &Path) -> Result<(), String> {
    if folder.exists() {
        return Ok(());
    }
    let parent = folder.parent().ok_or_else(|| format!("{}: no parent folder", folder.display()))?;
    std::fs::create_dir_all(parent).map_err(|e| format!("{}: {e}", parent.display()))?;
    let tmp = parent.join(format!(".niisa-init-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&tmp);
    let made = init_folder(&tmp).and_then(|_| crate::persist::publish(&tmp, folder));
    if made.is_err() {
        let _ = std::fs::remove_dir_all(&tmp);
        if !folder.exists() {
            return made.map_err(|e| format!("setting up {}: {e}", folder.display()));
        }
    }
    Ok(())
}

/// `niisa init` (no DIR): the models folder, with the sample model compiled in it. A sample model
/// already there is kept, with its commits; so is every other model.
pub fn init_folder(folder: &Path) -> Result<Value, String> {
    std::fs::create_dir_all(folder).map_err(|e| format!("{}: {e}", folder.display()))?;
    let model_dir = folder.join(SAMPLE_NAME);
    let sample = if model_dir.join("engine").is_dir() {
        json!({"model": SAMPLE_NAME, "kept": true, "note": "Already there, kept as it is."})
    } else {
        for (rel, text) in SAMPLE_FILES {
            let path = model_dir.join(rel);
            if let Some(parent) = path.parent() {
                std::fs::create_dir_all(parent).map_err(|e| format!("{}: {e}", parent.display()))?;
            }
            std::fs::write(&path, text).map_err(|e| format!("{}: {e}", path.display()))?;
        }
        crate::compile::compile_dir(&model_dir, None, false).map_err(|e| e.to_string())?;
        json!({"model": SAMPLE_NAME, "created": true})
    };
    let models: Vec<String> = std::fs::read_dir(folder).map_err(|e| format!("{}: {e}", folder.display()))?
        .filter_map(|e| e.ok())
        .filter(|e| e.path().join("engine").is_dir())
        .map(|e| e.file_name().to_string_lossy().to_string())
        .collect::<std::collections::BTreeSet<_>>().into_iter().collect();
    let access = init_access(folder)?;
    let shown = folder.display().to_string();
    Ok(json!({
        "folder": shown,
        "sample": sample,
        "models": models,
        "access": access,
        "next": [
            format!("niisa mcp-config claude-desktop{}   (or claude-code, cursor, json): connect an MCP client", folder_arg(folder)),
            format!("niisa start {shown}   then niisa ui ... or niisa status {shown}: run the server yourself"),
        ],
    }))
}

/// Milestone 10 step 3: a new models folder's access store, with the operating-system user as its
/// server admin and a first token (for clients over HTTP) in a file only that user can read. Local
/// sessions of that user need no token (they act for it). A folder that has a store keeps it.
fn init_access(folder: &Path) -> Result<Value, String> {
    use crate::access;
    if access::store_path(folder).exists() {
        return Ok(json!({"kept": true, "note": "The access store was already there, kept as it is (niisa access shows it)."}));
    }
    let user = crate::sessions::os_user();
    let file = folder.join("access").join("admin.token");
    access::change(folder, &user, |st| st.set_principal(&user, Some(vec![access::SERVER_ADMIN.to_string()]), Some("person")))?;
    let mut secret = String::new();
    access::change(folder, &user, |st| {
        let (t, what) = st.create_token(&user, None, None, Some(access::TOKEN_DAYS), &user)?;
        secret = t;
        Ok(what)
    })?;
    access::write_private(&file, &format!("{secret}\n"))?;
    Ok(json!({"admin": user, "token_file": file.display().to_string(),
              "note": "You are this server's admin. Your own local sessions need no token; give agents their own (niisa principal, niisa grant, niisa token create), and use the token file for clients over HTTP."}))
}

/// " FOLDER" when it is not the default, so the printed commands work as given.
fn folder_arg(folder: &Path) -> String {
    match default_folder() {
        Ok(d) if d == folder => String::new(),
        _ => format!(" {}", folder.display()),
    }
}

/// Where a client keeps its MCP configuration, for the clients niisa writes it for.
fn config_path(client: &str) -> Result<PathBuf, String> {
    let home = home()?;
    match client {
        "claude-desktop" if cfg!(target_os = "macos") => Ok(home.join("Library/Application Support/Claude/claude_desktop_config.json")),
        "claude-desktop" => Ok(home.join(".config/Claude/claude_desktop_config.json")),
        "cursor" => Ok(home.join(".cursor/mcp.json")),
        _ => Err(format!("no configuration file for '{client}'")),
    }
}

pub const CLIENTS: [&str; 4] = ["claude-desktop", "claude-code", "cursor", "json"];

/// `niisa mcp-config CLIENT [FOLDER] [--print] [--command PATH]`: the server entry is
/// `niisa connect --start FOLDER`, so every session of the client shares one server. Claude
/// Desktop's and Cursor's files get the entry `niisa` (others kept, the old file copied to
/// .bak first); Claude Code's is printed as a `claude mcp add` command, as Claude Code owns its
/// file; `json`, or --print, prints the entry only.
pub fn mcp_config(client: &str, folder: &Path, print: bool, command: Option<&str>) -> Result<Value, String> {
    if !CLIENTS.contains(&client) {
        return Err(format!("unknown client '{client}'; one of: {}", CLIENTS.join(", ")));
    }
    let exe = match command {
        Some(c) => c.to_string(),
        None => std::env::current_exe().and_then(|p| p.canonicalize()).map_err(|e| e.to_string())?.display().to_string(),
    };
    let folder_s = folder.display().to_string();
    // The folder's server listens on FOLDER/niisa.sock, and a Unix socket's path is short (104
    // bytes on macOS): a configuration that could never connect is refused here, not at the
    // client's first session.
    let socket_len = folder.join("niisa.sock").as_os_str().len();
    if socket_len >= 104 {
        return Err(format!("{folder_s} is too long a path for the server's socket ({socket_len} characters with niisa.sock; at most 103). Use a models folder with a shorter path."));
    }
    let entry = json!({"command": exe, "args": ["connect", "--start", folder_s]});
    let mut out = json!({"client": client, "server": {"niisa": entry}});
    if !folder.is_dir() {
        // `niisa init DIR` makes one empty model, so another folder is named through NIISA_MODELS.
        let init = if folder_arg(folder).is_empty() { "niisa init".to_string() } else { format!("NIISA_MODELS={folder_s} niisa init") };
        out["warning"] = json!(format!("{folder_s} does not exist yet: run {init} first."));
    }
    if exe.contains("/.cache/uv/") || exe.contains("/uv/archive-") {
        out["warning"] = json!("This niisa runs from uv's cache, which can be cleared. Install it (uv tool install niisa) and run mcp-config again, or pass --command.");
    }
    if client == "claude-code" {
        out["run"] = json!(format!("claude mcp add --scope user niisa -- {} connect --start {}", shell_quote(&exe), shell_quote(&folder_s)));
        return Ok(out);
    }
    if client == "json" || print {
        out["mcpServers"] = json!({"niisa": entry});
        return Ok(out);
    }
    let path = config_path(client)?;
    let mut doc = match std::fs::read_to_string(&path) {
        Ok(text) if text.trim().is_empty() => Value::Object(Map::new()),
        Ok(text) => serde_json::from_str::<Value>(&text)
            .map_err(|e| format!("{} is not valid JSON ({e}); fix it, or use --print and add the entry yourself.", path.display()))?,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Value::Object(Map::new()),
        Err(e) => return Err(format!("{}: {e}", path.display())),
    };
    let Some(top) = doc.as_object_mut() else {
        return Err(format!("{} does not hold a JSON object; use --print and add the entry yourself.", path.display()));
    };
    let servers = top.entry("mcpServers").or_insert_with(|| json!({}));
    let Some(servers) = servers.as_object_mut() else {
        return Err(format!("mcpServers in {} is not an object; use --print and add the entry yourself.", path.display()));
    };
    let before = servers.insert("niisa".into(), entry.clone());
    if before.as_ref() == Some(&entry) {
        out["file"] = json!(path.display().to_string());
        out["unchanged"] = json!(true);
        return Ok(out);
    }
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent).map_err(|e| format!("{}: {e}", parent.display()))?;
    }
    if path.exists() {
        let bak = path.with_extension("json.bak");
        std::fs::copy(&path, &bak).map_err(|e| format!("{}: {e}", bak.display()))?;
        out["backup"] = json!(bak.display().to_string());
    }
    let tmp = path.with_extension("json.niisa-tmp");
    std::fs::write(&tmp, serde_json::to_string_pretty(&doc).unwrap() + "\n").map_err(|e| format!("{}: {e}", tmp.display()))?;
    std::fs::rename(&tmp, &path).map_err(|e| format!("{}: {e}", path.display()))?;
    out["file"] = json!(path.display().to_string());
    if let Some(b) = before {
        out["replaced"] = b;
    }
    out["next"] = json!(match client {
        "claude-desktop" => "Quit and reopen Claude Desktop; niisa's tools then appear in a new chat.",
        _ => "Reload Cursor's MCP servers (Settings, MCP) to pick up niisa.",
    });
    Ok(out)
}

fn shell_quote(s: &str) -> String {
    if s.chars().all(|c| c.is_ascii_alphanumeric() || "/._-+:@".contains(c)) {
        s.to_string()
    } else {
        format!("'{}'", s.replace('\'', "'\\''"))
    }
}
