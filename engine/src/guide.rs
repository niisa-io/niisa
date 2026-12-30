// SPDX-License-Identifier: AGPL-3.0-only
//! The `guide` tool (Dec 14): what an agent needs to know to use niisa well, by topic. The topics
//! are Markdown files in src/guide/, the same files the reference server reads; topics.json lists
//! them in order with a line on each.

use serde_json::{json, Map, Value};

const TOPICS: &str = include_str!("guide/topics.json");
const TEXTS: [(&str, &str); 7] = [
    ("start", include_str!("guide/start.md")),
    ("design", include_str!("guide/design.md")),
    ("rules", include_str!("guide/rules.md")),
    ("performance", include_str!("guide/performance.md")),
    ("building", include_str!("guide/building.md")),
    ("swarm", include_str!("guide/swarm.md")),
    ("rights", include_str!("guide/rights.md")),
];

/// The answer to `guide`: the topic's text (start when none is named) and the list of topics;
/// Err for a topic there is not.
pub fn answer(args: &Map<String, Value>) -> Result<Value, Value> {
    let topics: Value = serde_json::from_str(TOPICS).expect("guide/topics.json is JSON");
    let topic = match args.get("topic") {
        None | Some(Value::Null) => "start",
        Some(t) => t.as_str().unwrap_or(""),
    };
    match TEXTS.iter().find(|(n, _)| *n == topic) {
        Some((_, text)) => Ok(json!({"topic": topic, "markdown": text, "topics": topics})),
        None => Err(json!({"error": "ArgumentError", "problem": format!("There is no guide topic {}.", crate::write::py_repr(&args["topic"])),
                           "valid_options": TEXTS.iter().map(|(n, _)| *n).collect::<Vec<_>>(),
                           "suggestion": "Call guide without topic to start, or with one of these topics."})),
    }
}

#[cfg(test)]
mod tests {
    #[test]
    fn every_listed_topic_has_a_text() {
        let topics: serde_json::Value = serde_json::from_str(super::TOPICS).unwrap();
        let names: Vec<&str> = topics.as_array().unwrap().iter().map(|t| t["name"].as_str().unwrap()).collect();
        assert_eq!(names, super::TEXTS.iter().map(|(n, _)| *n).collect::<Vec<_>>());
    }
}
