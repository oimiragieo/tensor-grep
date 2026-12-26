pub(crate) mod args;
pub(crate) mod ast_cmd;
pub(crate) mod audit_key;
pub(crate) mod checkpoint_audit;
#[cfg(windows)]
pub(crate) mod checkpoint_git;
pub(crate) mod dispatch;
pub(crate) mod early_rg;
pub(crate) mod gpu_sidecar_cmd;
pub(crate) mod help;
pub(crate) mod json_types;
pub(crate) mod mcp_primary_path;
pub(crate) mod output;
pub(crate) mod plain_text;
pub(crate) mod search_cmd;
pub(crate) mod search_request;
#[cfg(test)]
mod tests_a;
#[cfg(test)]
mod tests_b;
#[cfg(test)]
mod tests_c;
#[cfg(test)]
mod tests_c16;
#[cfg(test)]
mod tests_d;

pub(crate) use args::*;
pub(crate) use ast_cmd::*;
pub(crate) use audit_key::*;
pub(crate) use checkpoint_audit::*;
pub(crate) use dispatch::*;
pub(crate) use early_rg::*;
pub(crate) use gpu_sidecar_cmd::*;
pub(crate) use json_types::*;
pub(crate) use mcp_primary_path::{prepare_mcp_primary_path_pin, MCP_PRIMARY_PATH_AUTH_ENV};
pub(crate) use output::*;
pub(crate) use plain_text::*;
pub(crate) use search_cmd::*;
pub(crate) use search_request::*;
