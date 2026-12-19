pub struct Point {
    pub x: i32,
}

// `x: x` passes rustfmt's defaults; the preset's use_field_init_shorthand rewrites it to `x`.
#[must_use]
pub fn origin(x: i32) -> Point {
    Point { x: x }
}
