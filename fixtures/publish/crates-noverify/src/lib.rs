// Stands in for a crate whose default build needs a target toolchain (esp-idf): a verified
// `cargo publish` fails here, and `no-verify: true` packages it without building.
compile_error!("ciwf-pubfix-c builds only with a target toolchain; publish it with no-verify");
