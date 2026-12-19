pub struct Point {
    pub x: i32,
}

#[must_use]
pub fn origin(x: i32) -> Point {
    Point { x }
}
