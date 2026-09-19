//! dlbox — a minimal rootless sandbox hand-built for dream-loop (enough for this
//! project, not a general container).
//!
//! Isolation mechanisms (all rootless, no sudo needed):
//! - CLONE_NEWUSER: user namespace; the process is "root" inside (mapped to the
//!   host uid), gets capabilities like mounting, but only within this namespace;
//! - CLONE_NEWNS + whole-root read-only: the host filesystem (incl. /usr, /dev) is
//!   visible READ-ONLY — CUDA/numpy therefore work directly (GPU needs no
//!   nvidia-container-toolkit), but nothing can be written out;
//! - CLONE_NEWNET: only lo; no external network;
//! - CLONE_NEWPID/IPC/UTS + fresh proc: clean process view;
//! - the writable surface narrows to: the workspace (self-bind of --cwd) +
//!   /dev/shm (fresh tmpfs);
//! - --mask-home: cover /home and /root with empty tmpfs (for verifiers; user
//!   files invisible). The policy worker must import repo code, so it omits this
//!   flag (/home stays visible read-only; env has secrets stripped);
//! - rlimits (CPU/memory/process count) + PR_SET_NO_NEW_PRIVS + environment
//!   whitelist (passed in by the caller).
//!
//! Known boundaries (v1, all deliberate trade-offs): no seccomp filter; /home is
//! readable when not masked; timing/side channels are not isolated. Usage:
//!   dlbox run --cwd DIR [--cpu S] [--mem-mb N|none] [--nproc N]
//!             [--mask-home] [--env K=V]... -- CMD [ARGS]...
//! Exit codes: 125 = a dlbox error of its own; otherwise the executed program's
//! exit code (signal = 128+sig).
use std::collections::BTreeMap;
use std::ffi::CString;
use std::fs;
use std::os::unix::ffi::OsStrExt;

fn die(msg: String) -> ! {
    eprintln!("dlbox: {}", msg);
    std::process::exit(125);
}

fn check(ret: i64, what: &str) {
    if ret != 0 {
        die(format!("{}: {}", what, std::io::Error::last_os_error()));
    }
}

fn cstr(s: &str) -> CString {
    CString::new(s).unwrap_or_else(|_| die(format!("bad path/arg: {}", s)))
}

unsafe fn mount_bind(src: &str, dst: &str, rec: bool) {
    let (s, d) = (cstr(src), cstr(dst));
    check(
        libc::mount(
            s.as_ptr(), d.as_ptr(), std::ptr::null(),
            libc::MS_BIND | if rec { libc::MS_REC } else { 0 },
            std::ptr::null(),
        ) as i64,
        &format!("bind {} -> {}", src, dst),
    );
}

unsafe fn mount_ro(src: &str, dst: &str) {
    let (s, d) = (cstr(src), cstr(dst));
    check(
        libc::mount(
            s.as_ptr(), d.as_ptr(), std::ptr::null(),
            libc::MS_BIND | libc::MS_REC | libc::MS_REMOUNT | libc::MS_RDONLY,
            std::ptr::null(),
        ) as i64,
        &format!("remount ro {} -> {}", src, dst),
    );
}

unsafe fn mount_tmpfs(dst: &str) {
    let d = cstr(dst);
    check(
        libc::mount(
            cstr("tmpfs").as_ptr(), d.as_ptr(), cstr("tmpfs").as_ptr(),
            (libc::MS_NOSUID | libc::MS_NODEV) as u64,
            std::ptr::null(),
        ) as i64,
        &format!("tmpfs {}", dst),
    );
}

unsafe fn mount_proc() {
    check(
        libc::mount(
            cstr("proc").as_ptr(), cstr("/proc").as_ptr(), cstr("proc").as_ptr(),
            (libc::MS_NOSUID | libc::MS_NODEV | libc::MS_NOEXEC) as u64,
            std::ptr::null(),
        ) as i64,
        "mount /proc",
    );
}

fn write_file(path: &str, content: &str) {
    if let Err(e) = fs::write(path, content) {
        die(format!("write {}: {}", path, e));
    }
}

struct Config {
    cwd: String,
    cpu: Option<u64>,
    mem_mb: Option<u64>,
    nproc: u64,
    mask_home: bool,
    env: BTreeMap<String, String>,
    cmd: Vec<String>,
}

fn parse(args: &[String]) -> Config {
    let mut it = args.iter();
    let (mut cwd, mut cpu, mut mem_mb, mut nproc, mut mask_home) =
        (None, None, None, 512u64, false);
    let mut env = BTreeMap::new();
    let mut cmd: Vec<String> = Vec::new();
    let mut after_dd = false;
    while let Some(a) = it.next() {
        if after_dd {
            cmd.push(a.clone());
            continue;
        }
        let a = if let Some(kv) = a.strip_prefix("--env=") {
            // also accept the combined --env=K=V form
            match kv.split_once('=') {
                Some((k, v)) => {
                    env.insert(k.to_string(), v.to_string());
                }
                None => die(format!("--env needs K=V, got {}", kv)),
            }
            continue;
        } else { a.as_str() };
        match a {
            "run" => {}
            "--" => after_dd = true,
            "--cwd" => cwd = Some(it.next().unwrap_or_else(|| die("--cwd needs an argument".into())).clone()),
            "--cpu" => cpu = Some(it.next().unwrap_or_else(|| die("--cpu needs an argument".into())).parse()
                .unwrap_or_else(|_| die("--cpu needs an integer".into()))),
            "--mem-mb" => {
                let v = it.next().unwrap_or_else(|| die("--mem-mb needs an argument".into())).clone();
                mem_mb = if v == "none" { None } else {
                    Some(v.parse().unwrap_or_else(|_| die("--mem-mb needs an integer or none".into())))
                };
            }
            "--nproc" => nproc = it.next().unwrap_or_else(|| die("--nproc needs an argument".into())).parse()
                .unwrap_or_else(|_| die("--nproc needs an integer".into())),
            "--mask-home" => mask_home = true,
            "--env" => {
                let kv = it.next().unwrap_or_else(|| die("--env needs an argument".into())).clone();
                match kv.split_once('=') {
                    Some((k, v)) => {
                        env.insert(k.to_string(), v.to_string());
                    }
                    None => die(format!("--env needs K=V, got {}", kv)),
                }
            }
            other => die(format!("unknown argument {}", other)),
        }
    }
    if cmd.is_empty() {
        die("missing command after --".into());
    }
    Config {
        cwd: cwd.unwrap_or_else(|| die("missing --cwd".into())),
        cpu, mem_mb, nproc, mask_home, env, cmd,
    }
}

fn main() {
    let raw: Vec<String> = std::env::args().skip(1).collect();
    let cfg = parse(&raw);

    // 1) user namespace + id mapping (rootless: map to our own uid/gid)
    // note: uid/gid must be read BEFORE unshare: afterwards getuid returns the
    // overflow value 65534
    let (uid, gid) = (unsafe { libc::getuid() } as u32, unsafe { libc::getgid() } as u32);
    check(unsafe { libc::unshare(libc::CLONE_NEWUSER) } as i64, "unshare user");
    let _ = fs::write("/proc/self/setgroups", "deny"); // prerequisite for writing gid_map; not needed for root
    write_file("/proc/self/uid_map", &format!("0 {} 1\n", uid));
    write_file("/proc/self/gid_map", &format!("0 {} 1\n", gid));

    // 2) mount/network/PID/IPC/UTS namespaces
    check(
        unsafe { libc::unshare(libc::CLONE_NEWNS | libc::CLONE_NEWNET | libc::CLONE_NEWIPC
                               | libc::CLONE_NEWUTS | libc::CLONE_NEWPID) } as i64,
        "unshare ns",
    );

    // 3) fork: CLONE_NEWPID only takes effect on children; mounts and exec happen in
    // the child (it is PID 1 of the new namespace)
    let pid = unsafe { libc::fork() };
    if pid < 0 {
        die(format!("fork: {}", std::io::Error::last_os_error()));
    }
    if pid > 0 {
        // parent: wait and forward the exit code (waitpid returns pid on success; do not judge zero with check())
        let mut status: i32 = 0;
        if unsafe { libc::waitpid(pid, &mut status, 0) } < 0 {
            die(format!("waitpid: {}", std::io::Error::last_os_error()));
        }
        unsafe { libc::_exit(if libc::WIFEXITED(status) { libc::WEXITSTATUS(status) }
                             else if libc::WIFSIGNALED(status) { 128 + libc::WTERMSIG(status) }
                             else { 125 }) };
    }

    // ---- everything below runs in the child only ----
    unsafe {
        // sever mount propagation so mounts made inside the sandbox cannot leak back to the host
        check(libc::mount(std::ptr::null(), cstr("/").as_ptr(), std::ptr::null(),
                          libc::MS_REC | libc::MS_PRIVATE, std::ptr::null()) as i64, "private /");
        // critical ordering: first self-bind the workspace as rw (the root is still
        // writable, and binds are not locked by the read-only remount), then flip the
        // whole root read-only — the rw bind sits on top of the read-only view and
        // the workspace stays writable
        mount_bind(&cfg.cwd, &cfg.cwd, false);
        // snapshot and read-only the whole root: /usr /dev (incl. GPU devices) visible but not writable
        mount_bind("/", "/", true);
        mount_ro("/", "/");
        if cfg.mask_home {
            mount_tmpfs("/home");
            mount_tmpfs("/root");
        }
        // fresh proc for the new PID namespace (BLAS/multiprocessing need /proc)
        mount_proc();
        // /dev/shm: the original mount is the host's (locked read-only), swap in our own empty tmpfs
        mount_tmpfs("/dev/shm");
        if libc::chdir(cstr(&cfg.cwd).as_ptr()) != 0 {
            die(format!("chdir {}: {}", cfg.cwd, std::io::Error::last_os_error()));
        }
        // no more privilege gains + rlimits
        check(libc::prctl(libc::PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) as i64, "no_new_privs");
        let mut rl = libc::rlimit { rlim_cur: 0, rlim_max: 0 };
        if let Some(cpu) = cfg.cpu {
            rl.rlim_cur = cpu; rl.rlim_max = cpu;
            check(libc::setrlimit(libc::RLIMIT_CPU, &rl) as i64, "setrlimit cpu");
        }
        if let Some(mb) = cfg.mem_mb {
            let b = mb * 1024 * 1024;
            rl.rlim_cur = b; rl.rlim_max = b;
            check(libc::setrlimit(libc::RLIMIT_AS, &rl) as i64, "setrlimit as");
        }
        rl.rlim_cur = cfg.nproc; rl.rlim_max = cfg.nproc;
        check(libc::setrlimit(libc::RLIMIT_NPROC, &rl) as i64, "setrlimit nproc");
        // exec: the environment comes entirely from the --env whitelist
        let prog = cstr(&cfg.cmd[0]);
        let mut argv: Vec<*const i8> = cfg.cmd.iter()
            .map(|a| cstr(a).into_raw() as *const i8).collect();
        argv.push(std::ptr::null());
        let envp: Vec<CString> = cfg.env.iter()
            .map(|(k, v)| cstr(&format!("{}={}", k, v))).collect();
        let mut envp: Vec<*const i8> = envp.iter().map(|e| e.as_ptr()).collect();
        envp.push(std::ptr::null());
        libc::execvpe(prog.as_ptr(), argv.as_ptr(), envp.as_ptr());
        die(format!("exec {}: {}", cfg.cmd[0], std::io::Error::last_os_error()));
    }
}
