use super::*;

struct Scratch(PathBuf);
impl Scratch {
    fn new() -> Self {
        let root = std::env::temp_dir().join(format!(
            "dreamloop-desktop-test-{}-{}",
            std::process::id(),
            new_token().unwrap()
        ));
        fs::create_dir_all(&root).unwrap();
        Self(root)
    }
    fn bundle(&self) -> PathBuf {
        let root = self.0.join("resources/backend");
        fs::create_dir_all(root.join("dreamloop/workbench")).unwrap();
        fs::write(root.join("dreamloop/__init__.py"), "").unwrap();
        fs::write(root.join("dreamloop/workbench/__init__.py"), "").unwrap();
        fs::write(root.join("dreamloop/workbench/server.py"), "").unwrap();
        fs::write(root.join("config.yaml"), "paths: {}\n").unwrap();
        fs::write(
            root.join("desktop_backend.py"),
            include_bytes!("../python/desktop_backend.py"),
        )
        .unwrap();
        root
    }
    fn layout(&self) -> Layout {
        Layout::resolve(&self.0.join("resources"), &self.0.join("app-data"), None).unwrap()
    }
}
impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

#[test]
fn validates_ids_config_identifiers_and_ports() {
    for value in [
        "",
        "../repo",
        "a/b",
        "a\\b",
        ".",
        "a b",
        "工作区",
        "a\0b",
        &"a".repeat(65),
    ] {
        assert!(validate_id(value).is_err(), "{value:?}");
    }
    for value in ["default", "A-b_09", &"a".repeat(64)] {
        validate_id(value).unwrap();
    }
    for path in [
        "",
        "./config.yaml",
        "../config.yaml",
        "/tmp/config.yaml",
        "nested/config.yaml",
        "config.yaml\0",
    ] {
        let config = BackendConfig {
            config_path: path.into(),
            ..Default::default()
        };
        assert!(config.validate().is_err());
    }
    for port in [0, 1, 1023] {
        assert!(BackendConfig {
            port: Some(port),
            ..Default::default()
        }
        .validate()
        .is_err());
    }
    for port in [1024, 65535] {
        BackendConfig {
            port: Some(port),
            ..Default::default()
        }
        .validate()
        .unwrap();
    }
    assert!(serde_json::from_str::<BackendConfig>(r#"{"port":65536}"#).is_err());
    assert!(serde_json::from_str::<BackendConfig>(r#"{"command":"sh"}"#).is_err());
}

#[test]
fn packaged_and_development_layouts_do_not_depend_on_cwd() {
    let scratch = Scratch::new();
    let bundle = scratch.bundle();
    let layout = scratch.layout();
    assert_eq!(layout.bundle_root, bundle.canonicalize().unwrap());
    assert_eq!(
        layout.launcher,
        bundle.join("desktop_backend.py").canonicalize().unwrap()
    );
    assert!(!layout.data_root.starts_with(&layout.bundle_root));
    let repo = scratch.0.join("checkout");
    fs::create_dir_all(repo.join("src-tauri/python")).unwrap();
    fs::create_dir_all(repo.join("dreamloop/workbench")).unwrap();
    for relative in [
        "dreamloop/__init__.py",
        "dreamloop/workbench/server.py",
        "config.yaml",
        "src-tauri/python/desktop_backend.py",
    ] {
        fs::write(repo.join(relative), "").unwrap();
    }
    let dev = Layout::resolve(
        &scratch.0.join("missing"),
        &scratch.0.join("dev-data"),
        Some(&repo),
    )
    .unwrap();
    assert_eq!(dev.bundle_root, repo.canonicalize().unwrap());
    assert!(Layout::resolve(&scratch.0.join("missing"), &scratch.0.join("no-data"), None).is_err());
    assert!(Layout::resolve(&scratch.0.join("resources"), &bundle.join("data"), None).is_err());
}

#[test]
fn workspace_config_is_private_preserved_and_separate_from_resources() {
    let scratch = Scratch::new();
    let bundle = scratch.bundle();
    let layout = scratch.layout();
    let workspace = layout.workspace("default").unwrap();
    assert_eq!(
        fs::read(workspace.join("config.yaml")).unwrap(),
        fs::read(bundle.join("config.yaml")).unwrap()
    );
    fs::write(workspace.join("config.yaml"), "custom: true\n").unwrap();
    layout.workspace("default").unwrap();
    assert_eq!(
        fs::read_to_string(workspace.join("config.yaml")).unwrap(),
        "custom: true\n"
    );
    assert!(!bundle.join("data").exists());
    assert!(!bundle.join("__pycache__").exists());
    assert!(workspace.join("runtime").is_dir());
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        assert_eq!(
            fs::metadata(workspace).unwrap().permissions().mode() & 0o777,
            0o700
        );
    }
}

#[cfg(unix)]
#[test]
fn resource_launcher_cannot_escape_the_bundled_package() {
    use std::os::unix::fs::symlink;
    let scratch = Scratch::new();
    let bundle = scratch.bundle();
    let external = scratch.0.join("external.py");
    fs::write(&external, "raise SystemExit(1)\\n").unwrap();
    fs::remove_file(bundle.join("desktop_backend.py")).unwrap();
    symlink(&external, bundle.join("desktop_backend.py")).unwrap();
    assert!(Layout::resolve(
        &scratch.0.join("resources"),
        &scratch.0.join("app-data"),
        None
    )
    .is_err());
}

#[cfg(unix)]
#[test]
fn workspace_directory_config_and_logs_reject_symlinks() {
    use std::os::unix::fs::symlink;
    let scratch = Scratch::new();
    scratch.bundle();
    let layout = scratch.layout();
    fs::create_dir(layout.data_root.join("workspaces")).unwrap();
    symlink(&scratch.0, layout.data_root.join("workspaces/unsafe")).unwrap();
    assert!(layout.workspace("unsafe").is_err());
    let workspace = layout.workspace("normal").unwrap();
    fs::remove_file(workspace.join("config.yaml")).unwrap();
    symlink(
        layout.bundle_root.join("config.yaml"),
        workspace.join("config.yaml"),
    )
    .unwrap();
    assert!(layout.workspace("normal").is_err());
    symlink(
        layout.bundle_root.join("config.yaml"),
        workspace.join("logs/backend.log"),
    )
    .unwrap();
    assert!(private_file(&workspace.join("logs/backend.log")).is_err());
}

#[test]
fn credentials_are_independent_256_bit_secrets() {
    let first = new_token().unwrap();
    let second = new_token().unwrap();
    assert_ne!(first, second);
    assert_eq!(first.len(), 64);
    assert!(first.bytes().all(|byte| byte.is_ascii_hexdigit()));
}

#[cfg(target_os = "linux")]
fn fake_backend(scratch: &Scratch, body: &str) -> BackendProcess {
    let bundle = scratch.bundle();
    fs::write(bundle.join("dreamloop/workbench/server.py"), body).unwrap();
    let mut process = BackendProcess::default();
    process.layout = Some(scratch.layout());
    process
}

#[cfg(target_os = "linux")]
fn wait_until(
    process: &mut BackendProcess,
    predicate: impl Fn(&BackendHandle) -> bool,
) -> BackendHandle {
    let deadline = Instant::now() + Duration::from_secs(5);
    loop {
        let handle = process.status();
        if predicate(&handle) {
            return handle;
        }
        assert!(
            Instant::now() < deadline,
            "status never arrived: {handle:?}"
        );
        std::thread::sleep(Duration::from_millis(25));
    }
}

#[cfg(target_os = "linux")]
const IDLE_SERVER: &str = r#"
import time, signal, os
from pathlib import Path
def main(argv):
    assert '--repo-root' in argv and '--runtime-root' in argv
    assert len(os.environ['WORKBENCH_ADMIN_TOKEN']) == 64
    assert 'ANTHROPIC_API_KEY' not in os.environ and 'OPENAI_API_KEY' not in os.environ
    assert 'PYTHONPATH' not in os.environ and 'PYTHONHOME' not in os.environ
    assert os.getcwd() == str(Path(argv[argv.index('--config') + 1]).parent)
    done = False
    def stop(sig, frame):
        nonlocal done
        time.sleep(0.6)
        Path('checkpoint.done').write_text('saved')
        done = True
    signal.signal(signal.SIGTERM, stop)
    print('DREAMLOOP_BACKEND_READY {"port":48293}', flush=True)
    while not done: time.sleep(0.025)
    return 0
"#;

#[cfg(target_os = "linux")]
#[test]
fn lifecycle_is_readiness_based_idempotent_restartable_and_waits_for_checkpoint() {
    let scratch = Scratch::new();
    let mut process = fake_backend(&scratch, IDLE_SERVER);
    let first = process.start(BackendConfig::default()).unwrap();
    assert_eq!(first.state, "starting");
    assert!(!first.running);
    assert!(first.token.is_none());
    let ready = wait_until(&mut process, |handle| handle.running);
    assert_eq!(ready.base_url, "http://127.0.0.1:48293");
    assert!(ready.token.is_some());
    let duplicate = process.start(BackendConfig::default()).unwrap();
    assert_eq!(ready.pid, duplicate.pid);
    assert!(process
        .start(BackendConfig {
            workspace_id: "other".into(),
            ..Default::default()
        })
        .is_err());
    let mut child = process.take_for_stop().unwrap();
    assert_eq!(process.status().state, "stopping");
    assert!(process.start(BackendConfig::default()).is_err());
    let stopped_at = Instant::now();
    let result = stop_child(&mut child);
    process.finish_stop(&result);
    result.unwrap();
    assert!(stopped_at.elapsed() >= Duration::from_millis(500));
    assert!(scratch
        .layout()
        .data_root
        .join("workspaces/default/checkpoint.done")
        .is_file());
    assert_eq!(process.status().state, "stopped");
    assert!(process.status().token.is_none());
    process.start(BackendConfig::default()).unwrap();
    let restarted = wait_until(&mut process, |handle| handle.running);
    assert_ne!(restarted.pid, ready.pid);
    assert_ne!(restarted.token, ready.token);
    let log = fs::read_to_string(restarted.log_path.as_ref().unwrap()).unwrap();
    assert!(!log.contains(ready.token.as_ref().unwrap()));
    let mut child = process.take_for_stop().unwrap();
    let result = stop_child(&mut child);
    process.finish_stop(&result);
    result.unwrap();
}

#[cfg(target_os = "linux")]
#[test]
fn server_exit_clears_readiness_and_allows_a_fresh_start() {
    let scratch = Scratch::new();
    let mut process = fake_backend(
        &scratch,
        "def main(argv):\n    raise RuntimeError('intentional startup failure')\n",
    );
    process.start(BackendConfig::default()).unwrap();
    let failed = wait_until(&mut process, |handle| handle.state == "failed");
    assert!(!failed.running);
    assert!(failed.token.is_none());
    assert!(process.process.is_none());
    fs::write(
        process
            .layout
            .as_ref()
            .unwrap()
            .bundle_root
            .join("dreamloop/workbench/server.py"),
        IDLE_SERVER,
    )
    .unwrap();
    process.start(BackendConfig::default()).unwrap();
    wait_until(&mut process, |handle| handle.running);
}

#[cfg(target_os = "linux")]
#[test]
fn invalid_readiness_and_startup_timeout_fail_closed() {
    let scratch = Scratch::new();
    let mut process = fake_backend(&scratch, "import time\ndef main(argv):\n    print('DREAMLOOP_BACKEND_READY {\"port\":1}', flush=True)\n    time.sleep(60)\n");
    process.start(BackendConfig::default()).unwrap();
    let failed = wait_until(&mut process, |handle| handle.state == "failed");
    assert!(!failed.running);
    assert!(failed.last_error.unwrap().contains("port"));
    fs::write(
        process
            .layout
            .as_ref()
            .unwrap()
            .bundle_root
            .join("dreamloop/workbench/server.py"),
        "import time\ndef main(argv): time.sleep(60)\n",
    )
    .unwrap();
    process.start(BackendConfig::default()).unwrap();
    process.process.as_mut().unwrap().started = Instant::now() - STARTUP_TIMEOUT;
    let failed = process.status();
    assert!(!failed.running);
    assert!(failed.last_error.unwrap().contains("timed out"));
}

#[cfg(unix)]
#[test]
fn kill_escalation_waits_the_whole_grace_period() {
    let mut command = Command::new("python3");
    command.args(["-I", "-B", "-u", "-c", "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready',flush=True); time.sleep(60)"])
        .stdout(Stdio::piped());
    configure_process_group(&mut command);
    let mut child = command.spawn().unwrap();
    let mut line = String::new();
    BufReader::new(child.stdout.take().unwrap())
        .read_line(&mut line)
        .unwrap();
    assert_eq!(line.trim(), "ready");
    let start = Instant::now();
    terminate_process_tree(&mut child, Duration::from_millis(650)).unwrap();
    assert!(start.elapsed() >= Duration::from_millis(650));
    assert!(child.try_wait().unwrap().is_some());
}
