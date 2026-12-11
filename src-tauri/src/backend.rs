//! The bridge owns a fixed Python entry point, not a general command runner.
use serde::{Deserialize, Serialize};
use std::fs::{self, File, OpenOptions};
use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::mpsc::{self, Receiver};
use std::time::{Duration, Instant};

const STARTUP_TIMEOUT: Duration = Duration::from_secs(30);
// The server gets 20s to checkpoint, the guardian 25s + 2s to reap orphans.
const SHUTDOWN_GRACE: Duration = Duration::from_secs(30);
const READY_PREFIX: &str = "DREAMLOOP_BACKEND_READY ";

#[derive(Clone, Debug, Deserialize, PartialEq, Eq)]
#[serde(default, deny_unknown_fields)]
pub struct BackendConfig {
    pub workspace_id: String,
    pub config_path: String,
    pub port: Option<u16>,
}

impl Default for BackendConfig {
    fn default() -> Self {
        Self {
            workspace_id: "default".into(),
            config_path: "config.yaml".into(),
            port: None,
        }
    }
}

impl BackendConfig {
    fn validate(&self) -> Result<(), String> {
        validate_id(&self.workspace_id)?;
        // An identifier, never an absolute, nested, user-chosen or executable path.
        if self.config_path != "config.yaml" {
            return Err("config_path must be exactly config.yaml".into());
        }
        if self.port.is_some_and(|port| port < 1024) {
            return Err("explicit backend port must be between 1024 and 65535".into());
        }
        Ok(())
    }
}

#[derive(Clone, Debug, Serialize)]
pub struct BackendHandle {
    pub base_url: String,
    pub running: bool,
    // Returned only to the local main window, never logged or persisted.
    pub token: Option<String>,
    pub state: &'static str,
    pub workspace_id: String,
    pub pid: Option<u32>,
    pub last_error: Option<String>,
    pub log_path: Option<String>,
}

#[derive(Clone, Debug)]
pub struct Layout {
    pub bundle_root: PathBuf,
    pub launcher: PathBuf,
    pub data_root: PathBuf,
}

impl Layout {
    pub fn resolve(
        resources: &Path,
        data: &Path,
        development_root: Option<&Path>,
    ) -> Result<Self, String> {
        let packaged = resources.join("backend");
        let (bundle_root, launcher) = if packaged.join("desktop_backend.py").is_file() {
            (packaged.clone(), packaged.join("desktop_backend.py"))
        } else if let Some(repo) = development_root {
            (
                repo.to_path_buf(),
                repo.join("src-tauri/python/desktop_backend.py"),
            )
        } else {
            return Err(
                "bundled backend/desktop_backend.py is missing; reinstall the application".into(),
            );
        };
        let bundle_root = bundle_root
            .canonicalize()
            .map_err(|e| format!("resolve bundled Python: {e}"))?;
        for relative in [
            "dreamloop/__init__.py",
            "dreamloop/workbench/server.py",
            "config.yaml",
        ] {
            if !bundle_root.join(relative).is_file() {
                return Err(format!("bundled backend is incomplete: {relative}"));
            }
        }
        let launcher = launcher
            .canonicalize()
            .map_err(|e| format!("resolve desktop launcher: {e}"))?;
        if !launcher.starts_with(&bundle_root) {
            return Err("desktop launcher must remain inside the bundled Python package".into());
        }
        private_dir(data)?;
        let data_root = data
            .canonicalize()
            .map_err(|e| format!("resolve app data: {e}"))?;
        if data_root.starts_with(&bundle_root) {
            return Err("app data must be outside read-only backend resources".into());
        }
        Ok(Self {
            bundle_root,
            launcher,
            data_root,
        })
    }

    fn workspace(&self, id: &str) -> Result<PathBuf, String> {
        validate_id(id)?;
        let workspaces = self.data_root.join("workspaces");
        private_dir(&workspaces)?;
        let workspace = workspaces.join(id);
        private_dir(&workspace)?;
        for name in ["runtime", "tmp", "logs", "cache"] {
            private_dir(&workspace.join(name))?;
        }
        copy_initial_file(
            &self.bundle_root.join("config.yaml"),
            &workspace.join("config.yaml"),
        )?;
        Ok(workspace)
    }
}

fn private_dir(path: &Path) -> Result<(), String> {
    match fs::symlink_metadata(path) {
        Ok(meta) if meta.file_type().is_symlink() || !meta.is_dir() => {
            return Err(format!(
                "refusing non-directory or symlink: {}",
                path.display()
            ));
        }
        Ok(_) => {}
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
            fs::create_dir_all(path).map_err(|e| format!("create app data: {e}"))?;
        }
        Err(error) => return Err(format!("inspect app data: {error}")),
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(path, fs::Permissions::from_mode(0o700))
            .map_err(|e| format!("secure app data: {e}"))?;
    }
    Ok(())
}

fn private_file(path: &Path) -> Result<File, String> {
    if let Ok(meta) = fs::symlink_metadata(path) {
        if !meta.is_file() || meta.file_type().is_symlink() {
            return Err("refusing a non-regular backend file".into());
        }
    }
    let mut options = OpenOptions::new();
    options.create(true).append(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600).custom_flags(libc::O_NOFOLLOW);
    }
    options
        .open(path)
        .map_err(|e| format!("open backend log: {e}"))
}

fn copy_initial_file(source: &Path, target: &Path) -> Result<(), String> {
    match fs::symlink_metadata(target) {
        Ok(meta) if !meta.is_file() || meta.file_type().is_symlink() => {
            return Err("refusing symlink or non-regular workspace config".into())
        }
        Ok(_) => return Ok(()), // User settings survive restarts and upgrades.
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
        Err(error) => return Err(format!("inspect workspace config: {error}")),
    }
    let contents = fs::read(source).map_err(|e| format!("read bundled config: {e}"))?;
    let mut options = OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let mut target = options
        .open(target)
        .map_err(|e| format!("create workspace config: {e}"))?;
    target
        .write_all(&contents)
        .and_then(|_| target.sync_all())
        .map_err(|e| format!("persist workspace config: {e}"))
}

pub fn validate_id(value: &str) -> Result<(), String> {
    if value.is_empty()
        || value.len() > 64
        || !value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
    {
        return Err(
            "workspace_id must be 1-64 ASCII letters, digits, hyphens or underscores".into(),
        );
    }
    Ok(())
}

fn new_token() -> Result<String, String> {
    let mut bytes = [0u8; 32];
    getrandom::fill(&mut bytes).map_err(|e| format!("generate backend credential: {e}"))?;
    Ok(bytes.iter().map(|byte| format!("{byte:02x}")).collect())
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ReadyMessage {
    port: u16,
}

struct RunningProcess {
    child: Child,
    readiness: Receiver<Result<ReadyMessage, String>>,
    started: Instant,
    token: String,
    config: BackendConfig,
    port: Option<u16>,
}

pub struct BackendProcess {
    pub layout: Option<Layout>,
    process: Option<RunningProcess>,
    handle: BackendHandle,
    pub stopping: bool,
}

impl Default for BackendProcess {
    fn default() -> Self {
        Self {
            layout: None,
            process: None,
            stopping: false,
            handle: BackendHandle {
                base_url: String::new(),
                running: false,
                token: None,
                state: "stopped",
                workspace_id: "default".into(),
                pid: None,
                last_error: None,
                log_path: None,
            },
        }
    }
}

impl BackendProcess {
    pub fn record_error(&mut self, message: String) {
        self.handle.last_error = Some(message);
        self.handle.base_url.clear();
        self.handle.state = "failed";
        self.handle.running = false;
        self.handle.token = None;
    }

    pub fn start(&mut self, config: BackendConfig) -> Result<BackendHandle, String> {
        config.validate()?;
        self.refresh();
        if self.stopping {
            return Err("backend is stopping".into());
        }
        if let Some(process) = &self.process {
            return if process.config == config {
                Ok(self.handle.clone())
            } else {
                Err("stop the current backend before changing workspace or port".into())
            };
        }
        if !cfg!(target_os = "linux") {
            return Err("the supervised desktop Python backend currently requires Linux".into());
        }
        let result = self.spawn(config);
        if let Err(error) = &result {
            self.record_error(error.clone());
        }
        result
    }

    fn spawn(&mut self, config: BackendConfig) -> Result<BackendHandle, String> {
        let layout = self
            .layout
            .as_ref()
            .ok_or("backend resource layout is unavailable")?;
        let workspace = layout.workspace(&config.workspace_id)?;
        let log_path = workspace.join("logs/backend.log");
        let log = private_file(&log_path)?;
        let token = new_token()?;
        let mut command = Command::new("python3");
        command
            .env_clear()
            .env("PATH", "/usr/local/bin:/usr/bin:/bin")
            .env("HOME", &workspace)
            .env("LANG", "C.UTF-8")
            .env("XDG_CACHE_HOME", workspace.join("cache"))
            .args(["-I", "-B", "-u"])
            .arg(&layout.launcher)
            .arg("--bundle-root")
            .arg(&layout.bundle_root)
            .arg("--config")
            .arg(workspace.join("config.yaml"))
            .arg("--runtime-root")
            .arg(workspace.join("runtime"))
            .arg("--port")
            .arg(config.port.unwrap_or(0).to_string())
            .env("WORKBENCH_ADMIN_TOKEN", &token)
            .env("TMPDIR", workspace.join("tmp"))
            .env_remove("PYTHONPATH")
            .env_remove("PYTHONHOME")
            .current_dir(&workspace)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(
                log.try_clone()
                    .map_err(|e| format!("clone backend log: {e}"))?,
            );
        configure_process_group(&mut command);
        let mut child = command.spawn().map_err(|e| {
            format!("start Python backend (python3 and requirements.txt must be installed): {e}")
        })?;
        let stdout = child.stdout.take().expect("piped backend stdout");
        let readiness = read_output(stdout, log);
        self.handle = BackendHandle {
            base_url: String::new(),
            running: false,
            token: None,
            state: "starting",
            workspace_id: config.workspace_id.clone(),
            pid: Some(child.id()),
            last_error: None,
            log_path: Some(log_path.to_string_lossy().into()),
        };
        self.process = Some(RunningProcess {
            child,
            readiness,
            started: Instant::now(),
            token,
            config,
            port: None,
        });
        Ok(self.handle.clone())
    }

    fn refresh(&mut self) {
        let Some(process) = &mut self.process else {
            return;
        };
        // Poll and reap before trusting any readiness message from a dead process.
        let mut failure = match process.child.try_wait() {
            Ok(Some(status)) => Some(format!("backend exited ({status}); see backend.log")),
            Err(error) => Some(format!("query backend process: {error}")),
            Ok(None) => None,
        };
        while let Ok(message) = process.readiness.try_recv() {
            match message {
                Ok(ready)
                    if ready.port >= 1024
                        && process.config.port.is_none_or(|port| port == ready.port) =>
                {
                    process.port = Some(ready.port);
                }
                Ok(_) => {
                    failure =
                        Some("backend reported an invalid or unexpected localhost port".into())
                }
                Err(error) => failure = Some(error),
            }
        }
        if process.port.is_none() && process.started.elapsed() >= STARTUP_TIMEOUT {
            failure = Some("backend startup timed out; see backend.log".into());
        }
        if let Some(error) = failure {
            // The guardian normally reaps all descendants before exiting. Also
            // clean its process group if startup/protocol validation failed.
            if let Some(mut process) = self.process.take() {
                if let Err(cleanup) = terminate_process_tree(&mut process.child, SHUTDOWN_GRACE) {
                    self.record_error(format!("{error}; {cleanup}"));
                    self.handle.pid = None;
                    return;
                }
            }
            self.record_error(error);
            self.handle.pid = None;
        } else if let Some(port) = process.port {
            self.handle.base_url = format!("http://127.0.0.1:{port}");
            self.handle.running = true;
            self.handle.state = "running";
            self.handle.token = Some(process.token.clone());
        }
    }

    pub fn status(&mut self) -> BackendHandle {
        self.refresh();
        self.handle.clone()
    }

    pub fn take_for_stop(&mut self) -> Option<Child> {
        self.stopping = true;
        self.handle.state = "stopping";
        self.handle.running = false;
        self.handle.token = None;
        self.process.take().map(|process| process.child)
    }

    pub fn finish_stop(&mut self, result: &Result<(), String>) {
        self.stopping = false;
        self.handle.pid = None;
        self.handle.running = false;
        self.handle.token = None;
        self.handle.state = "stopped";
        self.handle.last_error = None;
        if let Err(error) = result {
            self.record_error(error.clone());
        }
    }
}

fn read_output(
    stdout: impl std::io::Read + Send + 'static,
    mut log: File,
) -> Receiver<Result<ReadyMessage, String>> {
    let (send, receive) = mpsc::channel();
    std::thread::spawn(move || {
        for line in BufReader::new(stdout).lines() {
            let Ok(line) = line else {
                let _ = send.send(Err("read backend stdout failed".into()));
                break;
            };
            if let Some(payload) = line.strip_prefix(READY_PREFIX) {
                let _ = send.send(
                    serde_json::from_str(payload)
                        .map_err(|_| "invalid backend readiness message".into()),
                );
            } else if line.starts_with("DREAMLOOP_BACKEND_EXITED ") {
                let _ = send.send(Err("backend server exited; see backend.log".into()));
            } else {
                let _ = writeln!(log, "{line}");
            }
        }
    });
    receive
}

#[cfg(unix)]
fn configure_process_group(command: &mut Command) {
    use std::os::unix::process::CommandExt;
    let parent = std::process::id();
    unsafe {
        command.pre_exec(move || {
            if libc::setsid() == -1 {
                return Err(std::io::Error::last_os_error());
            }
            #[cfg(target_os = "linux")]
            {
                if libc::prctl(libc::PR_SET_PDEATHSIG, libc::SIGTERM) == -1 {
                    return Err(std::io::Error::last_os_error());
                }
                if libc::getppid() != parent as i32 {
                    return Err(std::io::Error::other("desktop parent exited during spawn"));
                }
            }
            Ok(())
        });
    }
}

#[cfg(not(unix))]
fn configure_process_group(_command: &mut Command) {}

pub fn stop_child(child: &mut Child) -> Result<(), String> {
    terminate_process_tree(child, SHUTDOWN_GRACE)
}

#[cfg(unix)]
fn terminate_process_tree(child: &mut Child, grace: Duration) -> Result<(), String> {
    let group = -(child.id() as i32);
    let signal = |sig| {
        if unsafe { libc::kill(group, sig) } == -1 {
            let error = std::io::Error::last_os_error();
            if error.raw_os_error() != Some(libc::ESRCH) {
                return Err(format!("signal backend process group: {error}"));
            }
        }
        Ok(())
    };
    signal(libc::SIGTERM)?;
    // A paused worker must be able to receive its pending TERM and checkpoint.
    signal(libc::SIGCONT)?;
    let deadline = Instant::now() + grace;
    loop {
        let exited = child
            .try_wait()
            .map_err(|e| format!("wait backend: {e}"))?
            .is_some();
        let group_exists = unsafe { libc::kill(group, 0) } == 0;
        if exited && !group_exists {
            return Ok(());
        }
        if Instant::now() >= deadline {
            break;
        }
        std::thread::sleep(Duration::from_millis(25));
    }
    signal(libc::SIGKILL)?;
    child
        .wait()
        .map(|_| ())
        .map_err(|e| format!("reap backend: {e}"))
}

#[cfg(not(unix))]
fn terminate_process_tree(child: &mut Child, _grace: Duration) -> Result<(), String> {
    child
        .kill()
        .and_then(|_| child.wait())
        .map(|_| ())
        .map_err(|e| format!("reap backend: {e}"))
}

impl Drop for BackendProcess {
    fn drop(&mut self) {
        if let Some(mut process) = self.process.take() {
            let _ = stop_child(&mut process.child);
        }
    }
}

#[cfg(test)]
#[path = "backend_tests.rs"]
mod tests;
