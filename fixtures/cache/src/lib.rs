//! Cache fixture: formatted and clippy-clean, with a derive to compile.
use serde::Serialize;

#[derive(Serialize)]
pub struct Point {
    pub x: i32,
    pub y: i32,
}
