use pyo3::prelude::*;

#[pymodule]
mod hello_pyo3 {
    use pyo3::prelude::*;

    #[pyfunction]
    fn hello() -> &'static str {
        "hello"
    }
}
