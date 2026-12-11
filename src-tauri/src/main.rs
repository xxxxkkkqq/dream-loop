//! Thin desktop bridge. Only fixed local backend operations cross IPC.
mod backend;

use backend::{BackendConfig, BackendHandle, BackendProcess, Layout};
use std::sync::{
    atomic::{AtomicBool, Ordering},
    Arc, Mutex,
};
use tauri::{Manager, Runtime};

type BackendState = Arc<Mutex<BackendProcess>>;

#[derive(Default)]
struct ExitState {
    pending: AtomicBool,
    complete: AtomicBool,
}

#[tauri::command]
async fn start_backend(
    config: Option<BackendConfig>,
    state: tauri::State<'_, BackendState>,
) -> Result<BackendHandle, String> {
    let state = state.inner().clone();
    tauri::async_runtime::spawn_blocking(move || {
        state
            .lock()
            .map_err(|_| "backend state poisoned".to_string())?
            .start(config.unwrap_or_default())
    })
    .await
    .map_err(|e| format!("start backend task: {e}"))?
}

fn stop_managed(state: &BackendState) -> Result<(), String> {
    let child = {
        let mut process = state
            .lock()
            .map_err(|_| "backend state poisoned".to_string())?;
        if process.stopping {
            return Err("backend is already stopping".into());
        }
        process.take_for_stop()
    };
    // Do not hold the mutex during the checkpoint grace period: the frontend
    // must still be able to read state=stopping and cannot start a second child.
    let result = child.map_or(Ok(()), |mut child| backend::stop_child(&mut child));
    state
        .lock()
        .map_err(|_| "backend state poisoned".to_string())?
        .finish_stop(&result);
    result
}

#[tauri::command]
async fn stop_backend(state: tauri::State<'_, BackendState>) -> Result<(), String> {
    let state = state.inner().clone();
    tauri::async_runtime::spawn_blocking(move || stop_managed(&state))
        .await
        .map_err(|e| format!("stop backend task: {e}"))?
}

#[tauri::command]
fn backend_status(state: tauri::State<'_, BackendState>) -> Result<BackendHandle, String> {
    Ok(state
        .lock()
        .map_err(|_| "backend state poisoned".to_string())?
        .status())
}

fn autostart_backend(
    state: &BackendState,
    resources: &std::path::Path,
    app_data: &std::path::Path,
    development_root: Option<&std::path::Path>,
) -> Result<BackendHandle, String> {
    let layout = Layout::resolve(resources, app_data, development_root)?;
    let mut process = state
        .lock()
        .map_err(|_| "backend state poisoned".to_string())?;
    process.layout = Some(layout);
    process.start(BackendConfig::default())
}

fn bridge<R: Runtime>(builder: tauri::Builder<R>, state: BackendState) -> tauri::Builder<R> {
    builder
        .manage(state)
        .manage(ExitState::default())
        .invoke_handler(tauri::generate_handler![
            start_backend,
            stop_backend,
            backend_status
        ])
}

fn main() {
    // Non-service smoke path; do not initialize a webview or start the sidecar.
    let arguments: Vec<_> = std::env::args_os().skip(1).collect();
    if !arguments.is_empty() {
        if arguments.len() == 1 && (arguments[0] == "--help" || arguments[0] == "-h") {
            println!("Dream loop Workbench {}\nUsage: dream-loop-workbench [--help | --version]\nThe desktop automatically manages its authenticated local Python backend.", env!("CARGO_PKG_VERSION"));
            return;
        }
        if arguments.len() == 1 && (arguments[0] == "--version" || arguments[0] == "-V") {
            println!("dream-loop-workbench {}", env!("CARGO_PKG_VERSION"));
            return;
        }
        eprintln!("unknown desktop arguments; use --help");
        std::process::exit(2);
    }
    let state = Arc::new(Mutex::new(BackendProcess::default()));
    bridge(tauri::Builder::default(), state)
        .setup(|app| {
            let state = app.state::<BackendState>().inner().clone();
            let result = (|| {
                let resources = app
                    .path()
                    .resource_dir()
                    .map_err(|e| format!("resolve resources: {e}"))?;
                let data = app
                    .path()
                    .app_data_dir()
                    .map_err(|e| format!("resolve writable app data: {e}"))?;
                // Source fallback is development-only. Release builds must use
                // shipped resources, never the developer's checkout or cwd.
                let development_root = if cfg!(debug_assertions) {
                    std::path::Path::new(env!("CARGO_MANIFEST_DIR")).parent()
                } else {
                    None
                };
                autostart_backend(&state, &resources, &data, development_root)
            })();
            if let Err(error) = result {
                if let Ok(mut process) = state.lock() {
                    process.record_error(error);
                }
            }
            // Reap exits and apply the bounded startup timeout even if the
            // frontend has not yet connected or temporarily stops polling.
            let state = Arc::downgrade(&state);
            std::thread::spawn(move || loop {
                let Some(state) = state.upgrade() else {
                    break;
                };
                if let Ok(mut process) = state.lock() {
                    process.status();
                }
                drop(state);
                std::thread::sleep(std::time::Duration::from_millis(100));
            });
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("error while building Tauri application")
        .run(|app, event| match event {
            tauri::RunEvent::ExitRequested { api, code, .. } => {
                let exit = app.state::<ExitState>();
                if !exit.complete.load(Ordering::SeqCst) {
                    api.prevent_exit();
                    if !exit.pending.swap(true, Ordering::SeqCst) {
                        let state = app.state::<BackendState>().inner().clone();
                        let app = app.clone();
                        std::thread::spawn(move || {
                            // A stop command may already own the child. Wait
                            // for it instead of racing an early app exit.
                            loop {
                                match stop_managed(&state) {
                                    Err(error) if error == "backend is already stopping" => {
                                        std::thread::sleep(std::time::Duration::from_millis(50));
                                    }
                                    Err(error) => {
                                        eprintln!("backend shutdown: {error}");
                                        break;
                                    }
                                    Ok(()) => break,
                                }
                            }
                            app.state::<ExitState>()
                                .complete
                                .store(true, Ordering::SeqCst);
                            app.exit(code.unwrap_or(0));
                        });
                    }
                }
            }
            tauri::RunEvent::Exit => {
                // Covers forced application exit paths that skip ExitRequested.
                if let Some(state) = app.try_state::<BackendState>() {
                    let _ = stop_managed(&state);
                }
            }
            _ => {}
        });
}

#[cfg(test)]
mod ipc_tests {
    use super::*;
    use tauri::ipc::{CallbackFn, InvokeBody};
    use tauri::test::{get_ipc_response, mock_builder, INVOKE_KEY};
    use tauri::webview::InvokeRequest;

    fn invoke(
        webview: &tauri::WebviewWindow<tauri::test::MockRuntime>,
        cmd: &str,
        body: serde_json::Value,
        url: &str,
    ) -> Result<serde_json::Value, serde_json::Value> {
        get_ipc_response(
            webview,
            InvokeRequest {
                cmd: cmd.into(),
                callback: CallbackFn(0),
                error: CallbackFn(1),
                url: url.parse().unwrap(),
                body: InvokeBody::Json(body),
                headers: Default::default(),
                invoke_key: INVOKE_KEY.into(),
            },
        )
        .map(|body| body.deserialize().unwrap())
    }

    #[test]
    fn compiled_commands_are_callable_only_by_local_main_window() {
        let app = bridge(
            mock_builder(),
            Arc::new(Mutex::new(BackendProcess::default())),
        )
        .build(tauri::generate_context!())
        .unwrap();
        let main = tauri::WebviewWindowBuilder::new(&app, "main", Default::default())
            .build()
            .unwrap();
        let status = invoke(
            &main,
            "backend_status",
            serde_json::json!({}),
            "tauri://localhost",
        )
        .unwrap();
        assert_eq!(status["running"], false);
        assert_eq!(status["token"], serde_json::Value::Null);
        invoke(
            &main,
            "stop_backend",
            serde_json::json!({}),
            "tauri://localhost",
        )
        .unwrap();
        let error = invoke(
            &main,
            "start_backend",
            serde_json::json!({"config": {"workspace_id": "../escape"}}),
            "tauri://localhost",
        )
        .unwrap_err();
        assert!(error.as_str().unwrap().contains("workspace_id"));
        assert!(invoke(
            &main,
            "backend_status",
            serde_json::json!({}),
            "https://untrusted.example"
        )
        .is_err());
        let other = tauri::WebviewWindowBuilder::new(&app, "unprivileged", Default::default())
            .build()
            .unwrap();
        assert!(invoke(
            &other,
            "backend_status",
            serde_json::json!({}),
            "tauri://localhost"
        )
        .is_err());
        assert!(invoke(
            &main,
            "execute",
            serde_json::json!({"command": "id"}),
            "tauri://localhost"
        )
        .is_err());
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn setup_autostarts_from_development_resources_with_data_only_in_appdata() {
        use std::{
            fs,
            path::PathBuf,
            time::{Duration, Instant, SystemTime, UNIX_EPOCH},
        };
        let root: PathBuf = std::env::temp_dir().join(format!(
            "dreamloop-tauri-autostart-{}-{}",
            std::process::id(),
            SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let repo = root.join("checkout");
        let module = repo.join("dreamloop/workbench");
        fs::create_dir_all(&module).unwrap();
        fs::create_dir_all(repo.join("src-tauri/python")).unwrap();
        for path in [
            repo.join("dreamloop/__init__.py"),
            repo.join("dreamloop/workbench/__init__.py"),
        ] {
            fs::write(path, "").unwrap();
        }
        fs::write(repo.join("config.yaml"), "paths: {}\\n").unwrap();
        fs::write(
            repo.join("dreamloop/workbench/server.py"),
            r#"
import signal, time
stopping = False
def stop(sig, frame):
    global stopping
    stopping = True
def main(argv):
    signal.signal(signal.SIGTERM, stop)
    print('DREAMLOOP_BACKEND_READY {\"port\":48293}', flush=True)
    while not stopping: time.sleep(.02)
    return 0
"#,
        )
        .unwrap();
        fs::write(
            repo.join("src-tauri/python/desktop_backend.py"),
            include_bytes!("../python/desktop_backend.py"),
        )
        .unwrap();

        let state = Arc::new(Mutex::new(BackendProcess::default()));
        let starting = autostart_backend(
            &state,
            &root.join("missing-resources"),
            &root.join("user-data"),
            Some(&repo),
        )
        .unwrap();
        assert_eq!(starting.state, "starting");
        assert!(starting.token.is_none());
        let deadline = Instant::now() + Duration::from_secs(5);
        let ready = loop {
            let status = state.lock().unwrap().status();
            if status.running {
                break status;
            }
            assert!(Instant::now() < deadline, "autostart failed: {status:?}");
            std::thread::sleep(Duration::from_millis(20));
        };
        assert_eq!(ready.base_url, "http://127.0.0.1:48293");
        assert!(ready
            .token
            .as_deref()
            .is_some_and(|token| token.len() == 64));
        let workspace = root.join("user-data/workspaces/default");
        assert!(workspace.join("config.yaml").is_file());
        assert!(workspace.join("runtime").is_dir());
        assert!(!repo.join("data").exists());
        stop_managed(&state).unwrap();
        fs::remove_dir_all(root).unwrap();
    }
}
