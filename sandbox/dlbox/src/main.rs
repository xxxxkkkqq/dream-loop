//! Rootless, allowlisted filesystem and network isolation for dream-loop.
//!
//! Candidates see a fresh root, read-only system/runtime dependencies, their
//! workspace, private /tmp and /dev/shm, and a fresh proc. Host home directories,
//! other /tmp files and devices are absent. GPU devices require --allow-gpu.
//! All capabilities are dropped, root privilege regain is disabled, and an
//! inherited seccomp filter prevents undoing mounts or creating namespaces.
//! Requires Linux mount_setattr (5.12+) and seccomp; failures are closed (125).
use std::collections::BTreeMap;
use std::ffi::CString;
use std::fs;
use std::path::{Path, PathBuf};

fn die(msg: String) -> ! {
    eprintln!("dlbox: {}", msg);
    std::process::exit(125);
}
fn check(ret: i64, what: &str) {
    if ret != 0 { die(format!("{}: {}", what, std::io::Error::last_os_error())); }
}
fn cstr(s: &str) -> CString {
    CString::new(s).unwrap_or_else(|_| die("NUL in path/argument".into()))
}
fn write_file(path: &str, content: &str) {
    fs::write(path, content).unwrap_or_else(|e| die(format!("write {}: {}", path, e)));
}
fn absolute(path: &str) -> PathBuf {
    let p = Path::new(path);
    if !p.is_absolute() || p.components().any(|c| matches!(c, std::path::Component::ParentDir)) {
        die(format!("expected a normalized absolute path: {}", path));
    }
    p.to_owned()
}
fn mkdir(path: &Path) {
    fs::create_dir_all(path).unwrap_or_else(|e| die(format!("mkdir {}: {}", path.display(), e)));
}
fn guest(root: &Path, path: &str) -> PathBuf {
    root.join(absolute(path).strip_prefix("/").unwrap())
}
unsafe fn bind(src: &Path, dst: &Path) {
    if src.is_dir() { mkdir(dst); } else {
        mkdir(dst.parent().unwrap());
        fs::File::create(dst).unwrap_or_else(|e| die(format!("create mountpoint: {}", e)));
    }
    check(libc::mount(cstr(&src.to_string_lossy()).as_ptr(), cstr(&dst.to_string_lossy()).as_ptr(),
                      std::ptr::null(), libc::MS_BIND | libc::MS_REC, std::ptr::null()) as i64, "bind mount");
}
#[repr(C)]
struct MountAttr { set: u64, clear: u64, propagation: u64, userns_fd: u64 }
unsafe fn readonly(path: &Path) {
    // Unlike MS_REMOUNT|MS_REC, mount_setattr actually applies to child mounts.
    let attr = MountAttr { set: 1 | 2, clear: 0, propagation: 0, userns_fd: 0 }; // RDONLY | NOSUID
    check(libc::syscall(libc::SYS_mount_setattr, libc::AT_FDCWD,
                        cstr(&path.to_string_lossy()).as_ptr(), 0x8000u32, // AT_RECURSIVE
                        &attr, std::mem::size_of::<MountAttr>()) as i64, "recursive read-only mount_setattr");
}
unsafe fn tmpfs(path: &Path, size: &str) {
    mkdir(path);
    check(libc::mount(cstr("tmpfs").as_ptr(), cstr(&path.to_string_lossy()).as_ptr(), cstr("tmpfs").as_ptr(),
                      libc::MS_NOSUID | libc::MS_NODEV, cstr(size).as_ptr() as *const _) as i64, "private tmpfs");
}

struct Config {
    cwd: String, cpu: Option<u64>, mem_mb: Option<u64>, nproc: u64,
    readonly_mounts: Vec<(String, String)>, hidden_paths: Vec<String>,
    env: BTreeMap<String, String>, cmd: Vec<String>, allow_gpu: bool,
}
fn parse(args: &[String]) -> Config {
    let mut it = args.iter();
    let (mut cwd, mut cpu, mut mem_mb, mut nproc) = (None, None, None, 512u64);
    let (mut readonly_mounts, mut hidden_paths, mut env, mut cmd) = (Vec::new(), Vec::new(), BTreeMap::new(), Vec::new());
    let (mut after_dd, mut allow_gpu) = (false, false);
    while let Some(a) = it.next() {
        if after_dd { cmd.push(a.clone()); continue; }
        if let Some(pair) = a.strip_prefix("--env=") {
            let (k, v) = pair.split_once('=').unwrap_or_else(|| die("--env needs K=V".into()));
            env.insert(k.to_string(), v.to_string()); continue;
        }
        let next = |it: &mut std::slice::Iter<String>| it.next().unwrap_or_else(|| die(format!("{} needs an argument", a))).clone();
        match a.as_str() {
            "run" => {}, "--" => after_dd = true,
            "--isolation-version" => { if next(&mut it) != "2" { die("unsupported isolation version".into()); } },
            "--cwd" => cwd = Some(next(&mut it)),
            "--cpu" => cpu = Some(next(&mut it).parse().unwrap_or_else(|_| die("invalid CPU limit".into()))),
            "--mem-mb" => { let v = next(&mut it); mem_mb = if v == "none" { None } else { Some(v.parse().unwrap_or_else(|_| die("invalid memory limit".into()))) }; },
            "--nproc" => nproc = next(&mut it).parse().unwrap_or_else(|_| die("invalid process limit".into())),
            "--mask-home" => {}, // retained for caller compatibility; home is always absent
            "--allow-gpu" => allow_gpu = true,
            "--hide" => { let path = next(&mut it); absolute(&path); if path == "/" { die("cannot hide /".into()); } hidden_paths.push(path); },
            "--ro-bind" => { let pair = next(&mut it); let (src, dst) = pair.split_once('=').unwrap_or_else(|| die("--ro-bind needs SOURCE=TARGET".into())); absolute(src); absolute(dst); readonly_mounts.push((src.into(), dst.into())); },
            "--env" => { let pair = next(&mut it); let (k, v) = pair.split_once('=').unwrap_or_else(|| die("--env needs K=V".into())); env.insert(k.to_string(), v.to_string()); },
            other => die(format!("unknown argument {}", other)),
        }
    }
    if cmd.is_empty() { die("missing command after --".into()); }
    let cwd = cwd.unwrap_or_else(|| die("missing --cwd".into()));
    absolute(&cwd);
    if cwd == "/" || !Path::new(&cwd).is_dir() { die("workspace must be an existing non-root directory".into()); }
    Config { cwd, cpu, mem_mb, nproc, readonly_mounts, hidden_paths, env, cmd, allow_gpu }
}

unsafe fn revoke_privileges() {
    // Prevent UID 0's special exec behavior from regaining capabilities.
    check(libc::prctl(libc::PR_SET_SECUREBITS, 1 | 2 | 4 | 8, 0, 0, 0) as i64, "lock securebits");
    for cap in 0..64 {
        let rc = libc::prctl(libc::PR_CAPBSET_DROP, cap, 0, 0, 0);
        if rc != 0 && std::io::Error::last_os_error().raw_os_error() != Some(libc::EINVAL) { check(rc as i64, "drop capability bounding set"); }
    }
    check(libc::prctl(libc::PR_CAP_AMBIENT, 4, 0, 0, 0) as i64, "clear ambient capabilities");
    #[repr(C)] struct Header { version: u32, pid: i32 }
    #[repr(C)] struct Data { effective: u32, permitted: u32, inheritable: u32 }
    let header = Header { version: 0x20080522, pid: 0 };
    let data = [Data { effective: 0, permitted: 0, inheritable: 0 }, Data { effective: 0, permitted: 0, inheritable: 0 }];
    check(libc::syscall(libc::SYS_capset, &header, data.as_ptr()) as i64, "clear capabilities");
    check(libc::prctl(libc::PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) as i64, "no_new_privs");
}
unsafe fn syscall_filter() {
    let instruction = |code, jt, jf, k| libc::sock_filter { code, jt, jf, k };
    #[cfg(target_arch = "x86_64")] let arch: u32 = 0xc000003e;
    #[cfg(target_arch = "aarch64")] let arch: u32 = 0xc00000b7;
    #[cfg(not(any(target_arch = "x86_64", target_arch = "aarch64")))] compile_error!("dlbox seccomp supports x86_64/aarch64 only");
    let mut rules = vec![instruction(0x20, 0, 0, 4), instruction(0x15, 1, 0, arch),
                         instruction(0x06, 0, 0, 0x80000000), instruction(0x20, 0, 0, 0),
                         instruction(0x35, 0, 1, 0x40000000), instruction(0x06, 0, 0, 0x80000000)];
    let denied = [libc::SYS_mount, libc::SYS_umount2, libc::SYS_pivot_root, libc::SYS_chroot,
                  libc::SYS_unshare, libc::SYS_setns, libc::SYS_mount_setattr,
                  libc::SYS_open_tree, libc::SYS_move_mount, libc::SYS_fsopen,
                  libc::SYS_fsconfig, libc::SYS_fsmount, libc::SYS_fspick,
                  libc::SYS_ptrace, libc::SYS_process_vm_readv, libc::SYS_process_vm_writev,
                  libc::SYS_bpf, libc::SYS_perf_event_open, libc::SYS_userfaultfd,
                  libc::SYS_keyctl, libc::SYS_add_key, libc::SYS_request_key,
                  libc::SYS_mknodat, libc::SYS_capset, libc::SYS_reboot];
    for nr in denied { rules.push(instruction(0x15, 0, 1, nr as u32)); rules.push(instruction(0x06, 0, 0, 0x00050000 | libc::EPERM as u32)); }
    // glibc falls back to clone() when clone3 returns ENOSYS.
    rules.push(instruction(0x15, 0, 1, libc::SYS_clone3 as u32));
    rules.push(instruction(0x06, 0, 0, 0x00050000 | libc::ENOSYS as u32));
    // Ordinary forks/threads work; namespace creation does not.
    rules.push(instruction(0x15, 0, 3, libc::SYS_clone as u32));
    rules.push(instruction(0x20, 0, 0, 16));
    rules.push(instruction(0x45, 0, 1, 0x7e020000));
    rules.push(instruction(0x06, 0, 0, 0x00050000 | libc::EPERM as u32));
    rules.push(instruction(0x06, 0, 0, 0x7fff0000));
    let program = libc::sock_fprog { len: rules.len() as u16, filter: rules.as_mut_ptr() };
    check(libc::prctl(libc::PR_SET_SECCOMP, 2, &program as *const _, 0, 0) as i64, "install seccomp");
}

fn main() {
    let cfg = parse(&std::env::args().skip(1).collect::<Vec<_>>());
    // A private host mountpoint; no candidate data is interpreted here.
    let template = format!("/tmp/dlbox-root-{}-XXXXXX", std::process::id());
    let mut bytes = cstr(&template).into_bytes_with_nul();
    let pointer = unsafe { libc::mkdtemp(bytes.as_mut_ptr() as *mut _) };
    if pointer.is_null() { die("could not create root mountpoint".into()); }
    let root = PathBuf::from(unsafe { std::ffi::CStr::from_ptr(pointer) }.to_string_lossy().into_owned());
    let (uid, gid) = unsafe { (libc::getuid(), libc::getgid()) };
    check(unsafe { libc::unshare(libc::CLONE_NEWUSER) } as i64, "unshare user");
    let _ = fs::write("/proc/self/setgroups", "deny");
    write_file("/proc/self/uid_map", &format!("0 {} 1\n", uid));
    write_file("/proc/self/gid_map", &format!("0 {} 1\n", gid));
    check(unsafe { libc::unshare(libc::CLONE_NEWNS | libc::CLONE_NEWNET | libc::CLONE_NEWIPC | libc::CLONE_NEWUTS | libc::CLONE_NEWPID) } as i64, "unshare namespaces");
    let pid = unsafe { libc::fork() };
    if pid < 0 { die("fork failed".into()); }
    if pid > 0 {
        let mut status = 0;
        if unsafe { libc::waitpid(pid, &mut status, 0) } < 0 { die("waitpid failed".into()); }
        // The waiting parent shares the private mount namespace; detach before
        // removing the host mountpoint so normal runs leave no empty roots.
        unsafe { libc::umount2(cstr(&root.to_string_lossy()).as_ptr(), libc::MNT_DETACH); }
        let _ = fs::remove_dir(&root);
        std::process::exit(if libc::WIFEXITED(status) { libc::WEXITSTATUS(status) } else if libc::WIFSIGNALED(status) { 128 + libc::WTERMSIG(status) } else { 125 });
    }
    unsafe {
        check(libc::mount(std::ptr::null(), cstr("/").as_ptr(), std::ptr::null(), libc::MS_REC | libc::MS_PRIVATE, std::ptr::null()) as i64, "private mounts");
        tmpfs(&root, "size=32m,mode=755");
        for path in ["/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc/ld.so.cache", "/etc/alternatives", "/etc/localtime"] {
            if Path::new(path).exists() { let dst = guest(&root, path); bind(Path::new(path), &dst); readonly(&dst); }
        }
        // Create private scratch mounts before binding a workspace under /tmp.
        tmpfs(&root.join("tmp"), "size=64m,mode=1777");
        // Only explicitly declared dependency roots and workspace are exposed.
        let workspace = guest(&root, &cfg.cwd);
        bind(Path::new(&cfg.cwd), &workspace);
        for (src, dst) in &cfg.readonly_mounts {
            let target = guest(&root, dst);
            bind(Path::new(src), &target); readonly(&target);
        }
        for path in &cfg.hidden_paths {
            let target = guest(&root, path);
            if target.exists() {
                if Path::new(&cfg.cwd).starts_with(path) { die("hidden path covers workspace".into()); }
                if target.is_dir() { tmpfs(&target, "size=4k,mode=000"); readonly(&target); }
                else { bind(Path::new("/dev/null"), &target); readonly(&target); }
            }
        }
        let dev = root.join("dev"); mkdir(&dev);
        for name in ["null", "zero", "random", "urandom", "full"] { bind(&Path::new("/dev").join(name), &dev.join(name)); }
        if cfg.allow_gpu {
            for entry in fs::read_dir("/dev").unwrap_or_else(|e| die(e.to_string())).flatten() {
                if entry.file_name().to_string_lossy().starts_with("nvidia") { bind(&entry.path(), &dev.join(entry.file_name())); }
            }
            if Path::new("/sys").exists() { let dst = root.join("sys"); bind(Path::new("/sys"), &dst); readonly(&dst); }
        }
        for (name, value) in [("fd", "/proc/self/fd"), ("stdin", "/proc/self/fd/0"), ("stdout", "/proc/self/fd/1"), ("stderr", "/proc/self/fd/2")] {
            std::os::unix::fs::symlink(value, dev.join(name)).unwrap_or_else(|e| die(e.to_string()));
        }
        mkdir(&root.join("proc")); mkdir(&root.join("tmp")); mkdir(&dev.join("shm"));
        // Freeze the fresh root without freezing the independently bound workspace.
        let attr = MountAttr { set: 1 | 2, clear: 0, propagation: 0, userns_fd: 0 };
        check(libc::syscall(libc::SYS_mount_setattr, libc::AT_FDCWD, cstr(&root.to_string_lossy()).as_ptr(), 0u32, &attr, std::mem::size_of::<MountAttr>()) as i64, "read-only root");
        tmpfs(&dev.join("shm"), "size=64m,mode=1777");
        check(libc::mount(cstr("proc").as_ptr(), cstr(&root.join("proc").to_string_lossy()).as_ptr(), cstr("proc").as_ptr(), libc::MS_NOSUID | libc::MS_NODEV | libc::MS_NOEXEC, std::ptr::null()) as i64, "fresh proc");
        check(libc::chroot(cstr(&root.to_string_lossy()).as_ptr()) as i64, "chroot");
        check(libc::chdir(cstr(&cfg.cwd).as_ptr()) as i64, "workspace cwd");
        if let Some(cpu) = cfg.cpu { let r = libc::rlimit { rlim_cur: cpu, rlim_max: cpu }; check(libc::setrlimit(libc::RLIMIT_CPU, &r) as i64, "CPU limit"); }
        if let Some(mem) = cfg.mem_mb { let r = libc::rlimit { rlim_cur: mem * 1024 * 1024, rlim_max: mem * 1024 * 1024 }; check(libc::setrlimit(libc::RLIMIT_AS, &r) as i64, "memory limit"); }
        let r = libc::rlimit { rlim_cur: cfg.nproc, rlim_max: cfg.nproc }; check(libc::setrlimit(libc::RLIMIT_NPROC, &r) as i64, "process limit");
        let r = libc::rlimit { rlim_cur: 0, rlim_max: 0 }; check(libc::setrlimit(libc::RLIMIT_CORE, &r) as i64, "disable core dumps");
        revoke_privileges(); syscall_filter();
        let args: Vec<CString> = cfg.cmd.iter().map(|x| cstr(x)).collect();
        let mut argv: Vec<*const i8> = args.iter().map(|x| x.as_ptr()).collect(); argv.push(std::ptr::null());
        let env: Vec<CString> = cfg.env.iter().map(|(k, v)| cstr(&format!("{}={}", k, v))).collect();
        let mut envp: Vec<*const i8> = env.iter().map(|x| x.as_ptr()).collect(); envp.push(std::ptr::null());
        libc::execvpe(args[0].as_ptr(), argv.as_ptr(), envp.as_ptr());
        die(format!("exec: {}", std::io::Error::last_os_error()));
    }
}
