fn main() {
    tauri_build::try_build(tauri_build::Attributes::new().app_manifest(
        tauri_build::AppManifest::new().commands(&[
            "start_backend",
            "stop_backend",
            "backend_status",
        ]),
    ))
    .expect("build desktop resources and command permissions");
}
