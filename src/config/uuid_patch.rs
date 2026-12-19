use std::collections::HashMap;

use anyhow::{Result, bail};
use uuid::Uuid;

/// Parses a `- name: <value>` line (the list item marker for a job entry),
/// returning the indentation before the dash, the indentation of the item's
/// keys (the column `name` starts at), and the unquoted name value. Returns
/// `None` for any other line.
fn parse_dash_name_line(line: &str) -> Option<(usize, usize, String)> {
    let trimmed = line.trim_start();
    let dash_indent = line.len() - trimmed.len();
    let after_dash = trimmed.strip_prefix('-')?;
    let after_dash_trimmed = after_dash.trim_start();
    if after_dash_trimmed.len() == after_dash.len() {
        // `-name: x` is not a list item.
        return None;
    }
    let key_indent = line.len() - after_dash_trimmed.len();
    let value = after_dash_trimmed.strip_prefix("name:")?.trim();
    let value = value.trim_matches(|ch| ch == '"' || ch == '\'');
    Some((dash_indent, key_indent, value.to_string()))
}

/// Returns the key of a top-level mapping entry (`jobs:`, `job_files: ...`),
/// or `None` if the line is not one.
fn top_level_key(line: &str) -> Option<&str> {
    if line.starts_with([' ', '\t', '#', '-']) {
        return None;
    }
    let (key, _) = line.split_once(':')?;
    Some(key.trim().trim_matches(|ch| ch == '"' || ch == '\''))
}

/// Inserts a `uuid: <uuid>` line right after each runnable's `- name:` line for
/// the entries listed in `missing`, matched by name. Only list items directly
/// under the top-level `jobs:` and `services:` keys are considered, so a
/// `job_files` entry with the same name, or a `- name:` line inside a job's
/// multi-line command, is never patched. This assumes block-style YAML with
/// `name` as each entry's first key; if a name can't be located, this fails
/// loudly rather than silently writing a partial or incorrect patch over the
/// user's file.
pub(crate) fn insert_missing_job_uuids(raw: &str, missing: &[(String, Uuid)]) -> Result<String> {
    let mut remaining: HashMap<&str, Uuid> = missing
        .iter()
        .map(|(name, uuid)| (name.as_str(), *uuid))
        .collect();

    let mut in_runnables = false;
    let mut item_indent: Option<usize> = None;
    let mut output = Vec::with_capacity(raw.lines().count() + missing.len());
    for line in raw.lines() {
        output.push(line.to_string());
        if let Some(key) = top_level_key(line) {
            in_runnables = matches!(key, "jobs" | "services");
            item_indent = None;
            continue;
        }
        if !in_runnables {
            continue;
        }
        let trimmed = line.trim_start();
        if trimmed.starts_with('-') && item_indent.is_none() {
            item_indent = Some(line.len() - trimmed.len());
        }
        if let Some((dash_indent, key_indent, name)) = parse_dash_name_line(line)
            && Some(dash_indent) == item_indent
            && let Some(uuid) = remaining.remove(name.as_str())
        {
            output.push(format!("{}uuid: {uuid}", " ".repeat(key_indent)));
        }
    }

    if !remaining.is_empty() {
        let mut names: Vec<&str> = remaining.keys().copied().collect();
        names.sort_unstable();
        bail!(
            "could not locate runnable(s) {} in the config text to persist their generated uuid; \
             add `uuid: <uuid>` under each by hand",
            names.join(", ")
        );
    }

    let mut result = output.join("\n");
    if raw.ends_with('\n') {
        result.push('\n');
    }
    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn inserts_uuid_after_name_line_preserving_comments_and_indentation() {
        let raw = "jobs:\n  - name: heartbeat\n    # a comment that must survive\n    command: \"true\"\n";
        let id = Uuid::new_v4();

        let patched = insert_missing_job_uuids(raw, &[("heartbeat".to_string(), id)]).unwrap();

        assert_eq!(
            patched,
            format!(
                "jobs:\n  - name: heartbeat\n    uuid: {id}\n    # a comment that must survive\n    command: \"true\"\n"
            )
        );
    }

    #[test]
    fn only_patches_jobs_missing_a_uuid() {
        let raw = "jobs:\n  - name: alpha\n  - name: beta\n";
        let id = Uuid::new_v4();

        let patched = insert_missing_job_uuids(raw, &[("beta".to_string(), id)]).unwrap();

        assert_eq!(
            patched,
            format!("jobs:\n  - name: alpha\n  - name: beta\n    uuid: {id}\n")
        );
    }

    #[test]
    fn errors_without_writing_a_partial_patch_when_a_name_is_not_found() {
        let raw = "jobs:\n  - name: alpha\n";
        let id = Uuid::new_v4();

        let error = insert_missing_job_uuids(raw, &[("missing-job".to_string(), id)]).unwrap_err();

        assert!(error.to_string().contains("missing-job"));
    }

    #[test]
    fn skips_a_job_files_entry_with_the_same_name() {
        let raw = "job_files:\n  - name: backup\n    path: backup.yaml\njobs:\n  - name: backup\n    command: \"true\"\n";
        let id = Uuid::new_v4();

        let patched = insert_missing_job_uuids(raw, &[("backup".to_string(), id)]).unwrap();

        assert_eq!(
            patched,
            format!(
                "job_files:\n  - name: backup\n    path: backup.yaml\njobs:\n  - name: backup\n    uuid: {id}\n    command: \"true\"\n"
            )
        );
    }

    #[test]
    fn skips_name_lines_inside_a_block_scalar_command() {
        let raw = "jobs:\n  - name: writer\n    uuid: 00000000-0000-0000-0000-000000000001\n    command: |\n      cat <<EOF\n      - name: target\n      EOF\n  - name: target\n    command: \"true\"\n";
        let id = Uuid::new_v4();

        let patched = insert_missing_job_uuids(raw, &[("target".to_string(), id)]).unwrap();

        assert_eq!(
            patched,
            format!(
                "jobs:\n  - name: writer\n    uuid: 00000000-0000-0000-0000-000000000001\n    command: |\n      cat <<EOF\n      - name: target\n      EOF\n  - name: target\n    uuid: {id}\n    command: \"true\"\n"
            )
        );
    }

    #[test]
    fn patches_services_and_unindented_list_items() {
        let raw = "services:\n- name: web\n  command: \"serve\"\n";
        let id = Uuid::new_v4();

        let patched = insert_missing_job_uuids(raw, &[("web".to_string(), id)]).unwrap();

        assert_eq!(
            patched,
            format!("services:\n- name: web\n  uuid: {id}\n  command: \"serve\"\n")
        );
    }
}
