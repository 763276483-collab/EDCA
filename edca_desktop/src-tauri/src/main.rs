#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use serde::Serialize;
use std::net::{SocketAddr, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Child, Command};
use std::sync::Mutex;
use std::time::{Duration, Instant};
use tauri::{menu::{Menu, MenuItem}, tray::{MouseButton, TrayIconBuilder, TrayIconEvent}, AppHandle, Manager, State, WindowEvent};

#[cfg(target_os = "windows")]
use std::os::windows::process::CommandExt;

#[derive(Serialize, Clone)]
struct CoreEndpoint { url: String, token_ready: bool }

struct CoreSidecarState {
    child: Mutex<Option<Child>>,
    port: Mutex<u16>,
    data_dir: PathBuf,
}

fn data_dir_path() -> PathBuf {
    if let Ok(custom) = std::env::var("EDCA_DATA_DIR") {
        let p = custom.trim();
        if !p.is_empty() { return PathBuf::from(p); }
    }
    #[cfg(target_os = "windows")]
    {
        // Keep aligned with scripts/start_edca_desktop.ps1 so desktop shell & web/MCP share one DB.
        let d_drive_data = PathBuf::from(r"D:\EDCA_Desktop_Data");
        if d_drive_data.exists() || Path::new(r"D:\").exists() {
            return d_drive_data;
        }
        return PathBuf::from(std::env::var("LOCALAPPDATA").unwrap_or_else(|_| ".".into())).join("EDCA");
    }
    #[cfg(not(target_os = "windows"))]
    { return PathBuf::from(std::env::var("HOME").unwrap_or_else(|_| ".".into())).join(".local/share/edca"); }
}

fn resolve_app_root(app: &AppHandle) -> PathBuf {
    if let Ok(custom) = std::env::var("EDCA_APP_ROOT") {
        let p = PathBuf::from(custom);
        if p.join("core").join("daemon.py").exists() { return p; }
    }
    if let Ok(exe) = std::env::current_exe() {
        for anc in exe.ancestors() {
            if anc.join("core").join("daemon.py").exists() { return anc.to_path_buf(); }
        }
    }
    if let Ok(res) = app.path().resource_dir() {
        if res.join("core").join("daemon.py").exists() { return res; }
    }
    std::env::current_dir().unwrap_or_else(|_| PathBuf::from("."))
}

fn resolve_python_exe(app_root: &Path) -> PathBuf {
    #[cfg(target_os = "windows")]
    {
        let candidates = [
            app_root.join("runtime").join("python").join("pythonw.exe"),
            app_root.join("runtime").join("python").join("python.exe"),
            app_root.join(".venv").join("Scripts").join("pythonw.exe"),
            app_root.join(".venv").join("Scripts").join("python.exe"),
            PathBuf::from(r"D:\edca_v08_venv\Scripts\pythonw.exe"),
            PathBuf::from(r"D:\edca_v08_venv\Scripts\python.exe"),
        ];
        for c in candidates {
            if c.exists() { return c; }
        }
        return PathBuf::from("pythonw");
    }
    #[cfg(not(target_os = "windows"))]
    {
        let venv = app_root.join(".venv").join("bin").join("python");
        if venv.exists() { return venv; }
        PathBuf::from("python3")
    }
}

fn is_port_alive(port: u16) -> bool {
    let addr = SocketAddr::from(([127, 0, 0, 1], port));
    TcpStream::connect_timeout(&addr, Duration::from_millis(80)).is_ok()
}

fn read_existing_endpoint_port(data_dir: &Path) -> Option<u16> {
    let raw = std::fs::read_to_string(data_dir.join("runtime_endpoint.json")).ok()?;
    let val: serde_json::Value = serde_json::from_str(&raw).ok()?;
    let port = val.get("port")?.as_u64()? as u16;
    if port > 0 && is_port_alive(port) { Some(port) } else { None }
}

fn spawn_edca_core(app: &AppHandle, port: u16, data_dir: &Path) -> Option<Child> {
    let app_root = resolve_app_root(app);
    let _ = std::fs::create_dir_all(data_dir);
    let res_dir = app.path().resource_dir().ok().unwrap_or_else(|| PathBuf::from("."));
    let sidecar = res_dir.join("binaries").join(if cfg!(target_os = "windows") { "edca-bridge-x86_64-pc-windows-msvc.exe" } else { "edca-bridge" });
    let data_dir_str = data_dir.to_string_lossy().to_string();
    let ppnlp_home = data_dir.join("paddlenlp_cache").to_string_lossy().to_string();

    let mut cmd = if sidecar.exists() {
        let mut c = Command::new(sidecar);
        c.args(["daemon", "--port", &port.to_string(), "--data-dir", &data_dir_str]);
        c
    } else {
        let py = resolve_python_exe(&app_root);
        let mut c = Command::new(py);
        c.args(["-m", "core.daemon", "--port", &port.to_string(), "--data-dir", &data_dir_str]);
        c
    };
    cmd.current_dir(&app_root)
        .env("EDCA_DATA_DIR", &data_dir_str)
        .env("PPNLP_HOME", &ppnlp_home);
    #[cfg(target_os = "windows")]
    { cmd.creation_flags(0x08000000); } // CREATE_NO_WINDOW
    cmd.spawn().ok()
}

fn stop_edca_core(state: &State<'_, CoreSidecarState>) {
    // Only stop the daemon process if this shell spawned it (avoid killing a shared MCP/CLI daemon).
    let stopped_ours = if let Ok(mut guard) = state.child.lock() {
        if let Some(mut child) = guard.take() {
            let _ = child.kill();
            let _ = child.wait();
            true
        } else {
            false
        }
    } else {
        false
    };
    if stopped_ours {
        let _ = std::fs::remove_file(state.data_dir.join("runtime_endpoint.json"));
    }
}

#[tauri::command]
async fn get_core_endpoint(state: State<'_, CoreSidecarState>) -> Result<CoreEndpoint, String> {
    let data_dir = state.data_dir.clone();
    let initial_port = state.port.lock().map(|p| *p).unwrap_or(47821);
    let (resolved_port, ready) = tauri::async_runtime::spawn_blocking(move || {
        let deadline = Instant::now() + Duration::from_secs(12);
        loop {
            if let Some(existing) = read_existing_endpoint_port(&data_dir) {
                return (existing, true);
            }
            if is_port_alive(initial_port) {
                return (initial_port, true);
            }
            if Instant::now() >= deadline {
                return (initial_port, false);
            }
            std::thread::sleep(Duration::from_millis(50));
        }
    })
    .await
    .unwrap_or((initial_port, false));

    if ready {
        if let Ok(mut p) = state.port.lock() {
            *p = resolved_port;
        }
    }
    Ok(CoreEndpoint {
        url: format!("http://127.0.0.1:{}", resolved_port),
        token_ready: ready,
    })
}

fn caption(window: &tauri::WebviewWindow, light: bool) {
    #[cfg(windows)]
    if let Ok(hwnd) = window.hwnd() {
        #[link(name = "dwmapi")]
        extern "system" {
            fn DwmSetWindowAttribute(hwnd: *mut std::ffi::c_void, attr: u32, value: *const u32, size: u32) -> i32;
        }
        // DWM uses COLORREF (0x00BBGGRR). Keep native resizing and caption buttons.
        let (bg, fg) = if light { (0xfffbf9, 0x302010) } else { (0x130b07, 0xf8f1ea) };
        for (attribute, value) in [(20, u32::from(!light)), (34, bg), (35, bg), (36, fg)] {
            unsafe { DwmSetWindowAttribute(hwnd.0, attribute, &value, 4); }
        }
    }
}

fn main() {
    let default_port: u16 = 47821;
    let data_dir = data_dir_path();
    let start_minimized = std::env::args().any(|a| a == "--minimized");
    tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, _, _| {
            if let Some(w) = app.get_webview_window("main") { let _ = w.show(); let _ = w.set_focus(); }
        }))
        .plugin(tauri_plugin_autostart::init(tauri_plugin_autostart::MacosLauncher::LaunchAgent, Some(vec!["--minimized"])))
        .plugin(tauri_plugin_global_shortcut::Builder::new().build())
        .manage(CoreSidecarState { child: Mutex::new(None), port: Mutex::new(default_port), data_dir: data_dir.clone() })
        .invoke_handler(tauri::generate_handler![get_core_endpoint])
        .setup(move |app| {
            if let Some(existing_port) = read_existing_endpoint_port(&data_dir) {
                if let Ok(mut p) = app.state::<CoreSidecarState>().port.lock() { *p = existing_port; }
            } else {
                let child = spawn_edca_core(app.handle(), default_port, &data_dir);
                if let Ok(mut guard) = app.state::<CoreSidecarState>().child.lock() { *guard = child; }
            }
            let window = tauri::WebviewWindowBuilder::from_config(app, &app.config().app.windows[0])?
                .visible(false)
                .initialization_script(r#"
                    if (location.hostname === '127.0.0.1') {
                        addEventListener('DOMContentLoaded', () => {
                            const root = document.documentElement;
                            const update = () => { document.title = 'EDCA / ' + (root.dataset.theme === 'light' ? 'light' : 'dark'); };
                            new MutationObserver(update).observe(root, {attributeFilter: ['data-theme']});
                            update();
                        });
                    }
                "#)
                .on_document_title_changed(|window, title| {
                    if title == "EDCA / light" || title == "EDCA / dark" {
                        caption(&window, title == "EDCA / light");
                    }
                })
                .build()?;
            caption(&window, false);
            if !start_minimized { window.show()?; }
            if start_minimized { if let Some(w) = app.get_webview_window("main") { let _ = w.hide(); } }
            let menu = Menu::with_items(app, &[
                &MenuItem::with_id(app, "open", "打开 EDCA 主界面", true, None::<&str>)?,
                &MenuItem::with_id(app, "desktop_longlong", "桌面龙龙（实验性）", true, None::<&str>)?,
                &MenuItem::with_id(app, "pause_15m", "暂停记录 15 分钟", true, None::<&str>)?,
                &MenuItem::with_id(app, "pause_manual", "暂停到手动恢复", true, None::<&str>)?,
                &MenuItem::with_id(app, "private_mode", "进入私密模式（停止读写）", true, None::<&str>)?,
                &MenuItem::with_id(app, "resume", "恢复记录", true, None::<&str>)?,
                &MenuItem::with_id(app, "quit", "彻底退出 EDCA", true, None::<&str>)?,
            ])?;
            let mut tray = TrayIconBuilder::new()
                .menu(&menu)
                .tooltip("EDCA 本地长期记忆 · 正在记录");
            if let Some(icon) = app.default_window_icon() {
                tray = tray.icon(icon.clone());
            }
            tray
                .on_tray_icon_event(|tray, ev| {
                    if let TrayIconEvent::Click { button: MouseButton::Left, .. } = ev {
                        if let Some(w) = tray.app_handle().get_webview_window("main") { let _ = w.show(); let _ = w.set_focus(); }
                    }
                })
                .on_menu_event(|app, ev| match ev.id.as_ref() {
                    "open" => { if let Some(w) = app.get_webview_window("main") { let _ = w.show(); let _ = w.set_focus(); } }
                    "desktop_longlong" => {
                        if let Some(w) = app.get_webview_window("main") {
                            let _ = w.show();
                            let _ = w.set_focus();
                            let _ = w.eval("window.__EDCA_TRAY_ACTION__?.('desktop_longlong')");
                        }
                    }
                    "quit" => { stop_edca_core(&app.state::<CoreSidecarState>()); app.exit(0); }
                    "pause_15m" => { if let Some(w) = app.get_webview_window("main") { let _ = w.eval("window.__EDCA_TRAY_ACTION__?.('15m')"); } }
                    "pause_manual" => { if let Some(w) = app.get_webview_window("main") { let _ = w.eval("window.__EDCA_TRAY_ACTION__?.('manual')"); } }
                    "private_mode" => { if let Some(w) = app.get_webview_window("main") { let _ = w.eval("window.__EDCA_TRAY_ACTION__?.('private')"); } }
                    "resume" => { if let Some(w) = app.get_webview_window("main") { let _ = w.eval("window.__EDCA_TRAY_ACTION__?.('resume')"); } }
                    _ => {}
                })
                .build(app)?;
            Ok(())
        })
        .on_window_event(|win, ev| {
            if let WindowEvent::CloseRequested { api, .. } = ev { let _ = win.hide(); api.prevent_close(); }
        })
        .run(tauri::generate_context!()).expect("error running EDCA Desktop");
}
